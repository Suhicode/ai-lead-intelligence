"""
Website Intelligence Agent — Phase 1
======================================
Transforms a company URL into a structured intelligence report via
deep multi-page Playwright crawl.

Responsibilities:
  - Crawl: /, /about, /careers, /blog, /product, /pricing
  - Tech stack fingerprinting (script tags, meta, headers)
  - Hiring signal extraction (careers page role titles)
  - Funding signal detection (press, about page)
  - Intent score computation (0–100)
  - Output: WebsiteIntelOutput persisted to website_intel_cache table

Design constraints:
  - All LLM calls go through call_llm (circuit breaker + budget + rate limiter)
  - No in-memory locks (Celery multi-process safe)
  - RLS: every DB write includes tenant_id
  - Graceful degradation: any crawl failure falls back to partial result
"""
from __future__ import annotations

import re
import json
import time
import hashlib
import logging
from typing import Optional
from datetime import datetime
from sqlalchemy.orm import Session
from sqlalchemy import Column, Integer, String, Text, Float, ForeignKey, DateTime, JSON, Index
from sqlalchemy.orm import relationship

from app.agents.state import LeadPipelineState
from app.services.llm_client import call_llm, LLMError
from app.models.base import Base

log = logging.getLogger(__name__)


# ── Output schema ─────────────────────────────────────────────────────────────

class WebsiteIntelOutput:
    """Typed container matching the spec schema."""

    def __init__(self, **kwargs):
        self.company_summary:         str        = kwargs.get("company_summary", "")
        self.value_proposition:       str        = kwargs.get("value_proposition", "")
        self.industry_keywords:       list[str]  = kwargs.get("industry_keywords", [])
        self.tech_stack:              dict       = kwargs.get("tech_stack", {})
        self.hiring_roles:            list[str]  = kwargs.get("hiring_roles", [])
        self.funding_signals:         list[str]  = kwargs.get("funding_signals", [])
        self.product_keywords:        list[str]  = kwargs.get("product_keywords", [])
        self.integrations_detected:   list[str]  = kwargs.get("integrations_detected", [])
        self.intent_score:            float      = kwargs.get("intent_score", 0.0)

    def to_dict(self) -> dict:
        return {
            "company_summary":       self.company_summary,
            "value_proposition":     self.value_proposition,
            "industry_keywords":     self.industry_keywords,
            "tech_stack":            self.tech_stack,
            "hiring_roles":          self.hiring_roles,
            "funding_signals":       self.funding_signals,
            "product_keywords":      self.product_keywords,
            "integrations_detected": self.integrations_detected,
            "intent_score":          self.intent_score,
        }

    @classmethod
    def fallback(cls) -> "WebsiteIntelOutput":
        return cls(
            company_summary="Could not crawl website",
            intent_score=0.0,
        )


# ── ORM Model ─────────────────────────────────────────────────────────────────

class WebsiteIntelCache(Base):
    """
    Persists structured website intelligence per (tenant_id, lead_id).
    Upserted on re-crawl. Includes TTL so stale intel is refreshed.
    """
    __tablename__ = "website_intel_cache"

    id          = Column(Integer, primary_key=True, index=True)
    tenant_id   = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id     = Column(Integer, ForeignKey("leads.id"),   nullable=False, index=True)

    # Structured output stored as JSON
    intel_json     = Column(JSON,    nullable=False, default=dict)
    intent_score   = Column(Float,   nullable=True)
    cache_key      = Column(String(64), nullable=True, index=True)  # sha256 of url
    crawled_at     = Column(DateTime, default=datetime.utcnow)
    expires_at     = Column(DateTime, nullable=True)

    tenant = relationship("Tenant")
    lead   = relationship("Lead")

    __table_args__ = (
        Index("ix_wit_tenant_lead", "tenant_id", "lead_id"),
    )


# ── Tech Stack Fingerprinting ─────────────────────────────────────────────────

_TECH_PATTERNS: dict[str, dict] = {
    # Frontend Frameworks
    "react":    {"scripts": [r"react(?:\.min)?\.js", r"react-dom"], "meta": [], "category": "frontend"},
    "nextjs":   {"scripts": [r"_next/", r"next\.js"], "meta": [r"next\.js"], "category": "frontend"},
    "angular":  {"scripts": [r"angular(?:\.min)?\.js", r"@angular"], "meta": [], "category": "frontend"},
    "vue":      {"scripts": [r"vue(?:\.min|\.runtime)?\.js"], "meta": [], "category": "frontend"},
    "svelte":   {"scripts": [r"svelte"], "meta": [], "category": "frontend"},
    "jquery":   {"scripts": [r"jquery(?:\.min)?\.js"], "meta": [], "category": "frontend"},
    # Infrastructure / CDN
    "aws":      {"scripts": [r"amazonaws\.com", r"cloudfront\.net"], "meta": [], "category": "infrastructure"},
    "gcp":      {"scripts": [r"googleapis\.com", r"storage\.googleapis"], "meta": [], "category": "infrastructure"},
    "azure":    {"scripts": [r"azureedge\.net", r"microsoft\.com"], "meta": [], "category": "infrastructure"},
    "vercel":   {"scripts": [r"vercel\.app", r"vercel\.com"], "meta": [], "category": "infrastructure"},
    # Analytics
    "ga4":      {"scripts": [r"gtag\(", r"googletagmanager"], "meta": [], "category": "analytics"},
    "segment":  {"scripts": [r"segment\.com", r"analytics\.js"], "meta": [], "category": "analytics"},
    "mixpanel": {"scripts": [r"mixpanel"], "meta": [], "category": "analytics"},
    "hotjar":   {"scripts": [r"hotjar"], "meta": [], "category": "analytics"},
    # Backend Hints
    "django":   {"scripts": [r"csrfmiddlewaretoken", r"django"], "meta": [], "category": "backend"},
    "rails":    {"scripts": [r"rails\.js", r"authenticity_token"], "meta": [], "category": "backend"},
    "laravel":  {"scripts": [r"laravel", r"inertia\.js"], "meta": [], "category": "backend"},
    # SaaS Tools
    "hubspot":  {"scripts": [r"hubspot\.net", r"hs-scripts"], "meta": [], "category": "crm"},
    "intercom": {"scripts": [r"intercom"], "meta": [], "category": "support"},
    "stripe":   {"scripts": [r"stripe\.js\b", r"js\.stripe\.com"], "meta": [], "category": "payments"},
    "zendesk":  {"scripts": [r"zendesk"], "meta": [], "category": "support"},
}


def detect_tech_stack(html_content: str) -> dict:
    """
    Deterministic regex fingerprinting over raw HTML.
    Returns dict keyed by category with list of detected tech.
    """
    detected: dict[str, list[str]] = {}
    lowered = html_content.lower()

    for tech, patterns in _TECH_PATTERNS.items():
        found = False
        for pattern in patterns["scripts"] + patterns["meta"]:
            if re.search(pattern, lowered):
                found = True
                break
        if found:
            cat = patterns["category"]
            detected.setdefault(cat, []).append(tech)

    return detected


def extract_integrations(html_content: str) -> list[str]:
    """Extract third-party integration hints from script src/link href attributes."""
    known = ["zapier", "slack", "salesforce", "hubspot", "pipedrive", "jira",
             "asana", "notion", "airtable", "typeform", "calendly"]
    lowered = html_content.lower()
    return [tool for tool in known if tool in lowered]


# ── Hiring & Funding Signal Extraction ───────────────────────────────────────

_ROLE_PATTERNS = [
    r"(software engineer|swe)",
    r"(senior engineer|staff engineer|principal engineer)",
    r"(product manager|pm\b)",
    r"(data scientist|ml engineer|ai engineer)",
    r"(devops|sre|platform engineer)",
    r"(sales|account executive|ae\b)",
    r"(marketing|growth)",
    r"(cto|vp engineering|head of engineering|director of engineering)",
]

_FUNDING_PATTERNS = [
    r"series\s+[a-f]\b",
    r"seed\s+round",
    r"raised\s+\$[\d,.]+[mk]?",
    r"funding\s+round",
    r"announced\s+\$[\d,.]+[mk]?",
    r"backed\s+by",
    r"investors?\s+include",
    r"venture\s+capital",
    r"pre-?seed",
]


def extract_hiring_roles(careers_html: str) -> list[str]:
    """Extract open role titles from careers page HTML."""
    roles: set[str] = set()
    lowered = careers_html.lower()
    for pattern in _ROLE_PATTERNS:
        matches = re.findall(pattern, lowered)
        for m in matches:
            role = m if isinstance(m, str) else m[0]
            roles.add(role.title())
    return list(roles)[:20]  # cap at 20


def extract_funding_signals(html_content: str) -> list[str]:
    """Extract funding mentions from press/about pages."""
    signals: list[str] = []
    for pattern in _FUNDING_PATTERNS:
        matches = re.findall(pattern, html_content, re.IGNORECASE)
        signals.extend(matches)
    return list(set(signals))[:10]


# ── Intent Score Computation ──────────────────────────────────────────────────

def compute_intent_score(
    hiring_roles: list[str],
    funding_signals: list[str],
    blog_post_count: int,
    page_count_crawled: int,
) -> float:
    """
    intent_score = hiring_weight * hiring_velocity
                 + funding_weight * funding_mentions
                 + blog_weight * product_launch_frequency
    Normalized to 0–100.
    """
    hiring_weight  = 0.45
    funding_weight = 0.35
    blog_weight    = 0.20

    # Hiring velocity: 0–1 based on number of open roles (cap at 10+)
    hiring_velocity = min(len(hiring_roles) / 10.0, 1.0)

    # Funding mentions: 0–1 (any mention = strong signal)
    funding_score = min(len(funding_signals) / 3.0, 1.0)

    # Blog/content frequency: 0–1 (proxy for content activity)
    blog_score = min(blog_post_count / 5.0, 1.0)

    raw = (
        hiring_weight  * hiring_velocity +
        funding_weight * funding_score   +
        blog_weight    * blog_score
    )

    return round(raw * 100, 1)


# ── Playwright MCP Crawler (Graceful Degradation) ─────────────────────────────

import httpx

_CRAWL_PATHS = ["/", "/about", "/careers", "/blog", "/product", "/pricing"]


def _static_scrape_sync(url: str, timeout: float = 12.0) -> dict:
    result = {"url": url, "title": "", "raw_html": "", "extracted_text": "", "success": False, "error": None}
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        with httpx.Client(verify=False, timeout=timeout, follow_redirects=True) as client:
            resp = client.get(url, headers=headers)
            resp.raise_for_status()
            html = resp.text
            result["raw_html"] = html
            t_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
            if t_match:
                result["title"] = t_match.group(1).strip()
            extracted = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.IGNORECASE | re.DOTALL)
            extracted = re.sub(r"<style[^>]*>.*?</style>", " ", extracted, flags=re.IGNORECASE | re.DOTALL)
            extracted = re.sub(r"<[^>]+>", " ", extracted)
            extracted = re.sub(r"&[a-zA-Z]+;", " ", extracted)
            clean = re.sub(r'\n{3,}', '\n\n', extracted)
            clean = re.sub(r'[ \t]{2,}', ' ', clean)
            result["extracted_text"] = clean[:8000].strip()
            result["success"] = True
    except Exception as e:
        result["error"] = str(e)
    return result

def _crawl_website(base_url: str) -> dict[str, str]:
    """
    Crawl up to 6 standard paths from a base URL using the Playwright sync API
    via _scrape_sync_wrapper (ThreadPoolExecutor). Avoids Windows nested asyncio
    loop issue that caused page.evaluate() to return empty strings.
    Returns dict: path → html+text content
    """
    if not base_url:
        return {}

    # Normalize
    if not base_url.startswith("http"):
        base_url = "https://" + base_url
    base_url = base_url.rstrip("/")

    urls = [base_url + (path if path != "/" else "") for path in _CRAWL_PATHS]

    from app.services.scraper.playwright_scraper import _scrape_sync_wrapper
    from concurrent.futures import ThreadPoolExecutor, as_completed

    pages: dict[str, str] = {}

    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="crawl")
    try:
        future_to_url = {
            pool.submit(_static_scrape_sync, url, 12.0): (path, url)
            for url, path in zip(urls, _CRAWL_PATHS)
        }
        for future in as_completed(future_to_url, timeout=120):
            path, url = future_to_url[future]
            try:
                res = future.result()
                
                # If static fails or has almost no text (bot protection / JS-heavy), fallback
                if not res.get("success") or len(res.get("extracted_text", "")) < 400:
                    log.debug("crawl.fallback path=%s url=%s (static failed or too short, using Playwright)", path, url)
                    try:
                        res = _scrape_sync_wrapper(url, 25000)
                    except Exception as e:
                        log.debug("crawl.fallback_error path=%s url=%s err=%s", path, url, e)

                if res and res.get("success"):
                    pages[path] = (res.get("raw_html", "") + "\n\n" + res.get("extracted_text", ""))
                    log.debug("crawl.ok path=%s chars=%d", path, len(pages[path]))
                else:
                    log.debug("crawl.skip path=%s err=%s", path, res.get("error") if res else "no result")
            except Exception as e:
                log.debug("crawl.error path=%s err=%s", path, e)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return pages



# ── LLM Extraction ────────────────────────────────────────────────────────────

def _llm_extract_summary(
    combined_text: str,
    state: LeadPipelineState,
    db: Session,
) -> dict:
    """
    Use LLM to extract company_summary, value_proposition, product_keywords.
    All calls go through call_llm → circuit_breaker + budget + rate_limiter.
    """
    snippet = combined_text[:3000]
    prompt = f"""
Analyze this website content and return ONLY valid JSON — no markdown:
{{
    "company_summary": "2-sentence company description",
    "value_proposition": "core value in 1 sentence",
    "product_keywords": ["kw1", "kw2", "kw3"],
    "industry_keywords": ["industry1", "industry2"]
}}

WEBSITE CONTENT:
{snippet}
"""
    try:
        raw = call_llm(
            prompt=prompt,
            system="You are a B2B market intelligence analyst. Extract precise, factual information.",
            max_tokens=400,
            temperature=0.2,
            agent_name="website_intel",
            tenant_id=state["tenant_id"],
            lead_id=state["lead_id"],
            db=db,
        )
        clean = raw.strip()
        if clean.startswith("```"):
            parts = clean.split("```")
            clean = parts[1].lstrip("json").strip() if len(parts) > 1 else clean
        return json.loads(clean)
    except (LLMError, json.JSONDecodeError, Exception) as e:
        log.warning("website_intel.llm_extract_error lead_id=%s err=%s", state.get("lead_id"), e)
        state["errors"].append(f"website_intel_llm: {e}")
        return {}


# ── Main Agent Node ───────────────────────────────────────────────────────────

def website_intel_agent_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    """
    Phase 1 agent node.

    Flow:
      1. Crawl up to 6 pages
      2. Detect tech stack deterministically (regex)
      3. Extract hiring roles from /careers
      4. Extract funding signals from combined text
      5. Count blog posts as content-activity proxy
      6. LLM: extract company_summary / value_proposition / keywords
      7. Compute intent_score
      8. Persist to website_intel_cache (upsert by cache_key)
      9. Merge into state
    """
    lead_id   = state["lead_id"]
    tenant_id = state["tenant_id"]
    website   = state.get("website") or ""

    log.info(
        "website_intel.start lead_id=%s tenant=%s website=%s",
        lead_id, tenant_id, website or "none"
    )

    if not website:
        state["website_intel"] = WebsiteIntelOutput.fallback().to_dict()
        state["step_completed"] = "website_intel"
        log.info("website_intel.skip lead_id=%s reason=no_website", lead_id)
        return state

    # ── Step 1: Crawl ─────────────────────────────────────────────────────────
    pages = _crawl_website(website)

    if not pages:
        state["website_intel"] = WebsiteIntelOutput.fallback().to_dict()
        state["errors"].append("website_intel: all crawl attempts failed")
        state["step_completed"] = "website_intel"
        return state

    combined_html = "\n".join(pages.values())
    combined_text = re.sub(r"<[^>]+>", " ", combined_html)  # strip tags

    # ── Step 2: Tech Stack ────────────────────────────────────────────────────
    tech_stack = detect_tech_stack(combined_html)

    # ── Step 3: Integrations ─────────────────────────────────────────────────
    integrations = extract_integrations(combined_html)

    # ── Step 4: Hiring Roles ──────────────────────────────────────────────────
    careers_html = pages.get("/careers", "")
    hiring_roles = extract_hiring_roles(careers_html)

    # ── Step 5: Funding Signals ───────────────────────────────────────────────
    about_html     = pages.get("/about", "")
    funding_signals = extract_funding_signals(about_html + " " + combined_text[:5000])

    # ── Step 6: Blog activity proxy ───────────────────────────────────────────
    blog_html = pages.get("/blog", "")
    # Count likely post headings as proxy for frequency
    blog_post_count = len(re.findall(
        r"<h[123][^>]*>.*?</h[123]>", blog_html, re.IGNORECASE | re.DOTALL
    ))

    # ── Step 7: LLM summary extraction ───────────────────────────────────────
    llm_result = _llm_extract_summary(combined_text, state, db)

    # ── Step 8: Intent Score ──────────────────────────────────────────────────
    intent_score = compute_intent_score(
        hiring_roles=hiring_roles,
        funding_signals=funding_signals,
        blog_post_count=blog_post_count,
        page_count_crawled=len(pages),
    )

    intel = WebsiteIntelOutput(
        company_summary       = llm_result.get("company_summary", ""),
        value_proposition     = llm_result.get("value_proposition", ""),
        industry_keywords     = llm_result.get("industry_keywords", []),
        tech_stack            = tech_stack,
        hiring_roles          = hiring_roles,
        funding_signals       = funding_signals,
        product_keywords      = llm_result.get("product_keywords", []),
        integrations_detected = integrations,
        intent_score          = intent_score,
    )

    # ── Step 9: Persist to DB ─────────────────────────────────────────────────
    try:
        cache_key = hashlib.sha256(website.lower().encode()).hexdigest()[:16]

        existing = db.query(WebsiteIntelCache).filter(
            WebsiteIntelCache.tenant_id == tenant_id,
            WebsiteIntelCache.lead_id   == lead_id,
        ).first()

        if existing:
            existing.intel_json   = intel.to_dict()
            existing.intent_score = intent_score
            existing.cache_key    = cache_key
            existing.crawled_at   = datetime.utcnow()
        else:
            db.add(WebsiteIntelCache(
                tenant_id    = tenant_id,
                lead_id      = lead_id,
                intel_json   = intel.to_dict(),
                intent_score = intent_score,
                cache_key    = cache_key,
                crawled_at   = datetime.utcnow(),
            ))
        db.commit()
        log.info(
            "website_intel.saved lead_id=%s intent=%.1f tech=%s hiring=%d",
            lead_id, intent_score, list(tech_stack.keys()), len(hiring_roles)
        )
    except Exception as e:
        log.error("website_intel.db_error lead_id=%s err=%s", lead_id, e)
        state["errors"].append(f"website_intel_db: {e}")
        try:
            db.rollback()
        except Exception:
            pass

    # ── Merge into state ──────────────────────────────────────────────────────
    state["website_intel"]  = intel.to_dict()
    state["intent_score"]   = intent_score
    state["step_completed"] = "website_intel"

    return state
