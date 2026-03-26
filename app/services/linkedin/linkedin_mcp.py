"""
LinkedIn MCP Tool — v2 (Production Hardened)
=============================================
Changes from v1:
  1. Clean Protocol interface (search_profiles, get_profile_posts,
     get_company_basic, health_check)
  2. Exponential backoff retry with jitter on transient failures
  3. Per-operation rate limiter (token bucket, thread-safe)
  4. Proxy support via LINKEDIN_PROXY_URL env var
  5. Request timeout enforcement
  6. Structured error types (rate limited, auth error, not found, timeout)
  7. Mock mode generates realistic LLM-synthesised data
  8. All external calls instrumented with latency + error logging

Rate Limits (mock mode: unlimited; real mode defaults):
  search_profiles  : 60 req/min
  get_profile_posts: 30 req/min
  get_company_basic: 60 req/min

Proxy:
  Set LINKEDIN_PROXY_URL=http://user:pass@proxy:port in .env
  Rotated per request if LINKEDIN_PROXY_ROTATE=true (requires proxy pool)
"""
from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

import httpx

from app.services.llm_client import call_llm

log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
LINKEDIN_MCP_MODE  = os.getenv("LINKEDIN_MCP_MODE",  "mock")
LINKEDIN_MCP_URL   = os.getenv("LINKEDIN_MCP_URL",   "http://localhost:3001")
LINKEDIN_PROXY_URL = os.getenv("LINKEDIN_PROXY_URL", "")
LINKEDIN_TIMEOUT   = float(os.getenv("LINKEDIN_TIMEOUT_S", "20"))
LINKEDIN_MAX_RETRY = int(os.getenv("LINKEDIN_MAX_RETRY",   "3"))


# ── Typed Error Hierarchy ─────────────────────────────────────────────────────

class LinkedInError(Exception):          pass
class LinkedInRateLimited(LinkedInError): pass
class LinkedInAuthError(LinkedInError):   pass
class LinkedInNotFound(LinkedInError):    pass
class LinkedInTimeout(LinkedInError):     pass


# ── Data Classes ──────────────────────────────────────────────────────────────

@dataclass
class LinkedInProfile:
    full_name:       str        = ""
    job_title:       str        = ""
    linkedin_url:    str        = ""
    location:        str        = ""
    company_name:    str        = ""
    years_at_company: Optional[float] = None
    recent_posts:    list       = field(default_factory=list)
    post_topics:     list       = field(default_factory=list)
    engagement_score: float     = 0.0
    raw:             dict       = field(default_factory=dict)


@dataclass
class CompanyBasic:
    company_name:    str        = ""
    industry:        str        = ""
    employee_count:  str        = ""
    headquarters:    str        = ""
    founding_year:   Optional[int] = None
    description:     str        = ""
    recent_news:     list       = field(default_factory=list)
    tech_stack:      list       = field(default_factory=list)
    funding_stage:   str        = ""
    raw:             dict       = field(default_factory=dict)


# ── Token Bucket Rate Limiter ─────────────────────────────────────────────────

class _TokenBucket:
    """
    Thread-safe token bucket for rate limiting.
    capacity  = max burst size
    refill_ps = tokens added per second
    """
    def __init__(self, capacity: int, refill_per_second: float):
        self._capacity   = capacity
        self._tokens     = float(capacity)
        self._refill_ps  = refill_per_second
        self._last_refill = time.monotonic()
        self._lock       = threading.Lock()

    def acquire(self, tokens: int = 1, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return True
            time.sleep(0.05)
        return False

    def _refill(self):
        now  = time.monotonic()
        gain = (now - self._last_refill) * self._refill_ps
        self._tokens = min(self._capacity, self._tokens + gain)
        self._last_refill = now


# ── Retry Decorator ───────────────────────────────────────────────────────────

def _with_retry(fn, max_retries: int = LINKEDIN_MAX_RETRY):
    """Full-jitter exponential backoff retry wrapper."""
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except (LinkedInRateLimited, LinkedInTimeout) as e:
            if attempt == max_retries:
                raise
            wait = random.uniform(0, min(30, 1.5 ** attempt))
            log.warning(
                "linkedin.retry attempt=%d/%d err=%s wait=%.1fs",
                attempt + 1, max_retries, type(e).__name__, wait
            )
            time.sleep(wait)
        except (LinkedInAuthError, LinkedInNotFound):
            raise  # never retry auth or 404 errors


# ── HTTP client factory ───────────────────────────────────────────────────────

def _make_client() -> httpx.Client:
    proxy = LINKEDIN_PROXY_URL if LINKEDIN_PROXY_URL else None
    return httpx.Client(
        timeout=httpx.Timeout(connect=5, read=LINKEDIN_TIMEOUT, write=10, pool=5),
        proxy=proxy,
    )

_http_client = _make_client()


# ── Mock Provider ─────────────────────────────────────────────────────────────

class _MockProvider:
    """
    LLM-synthesised data for dev/staging.
    Produces realistic profiles without needing LinkedIn access.
    """

    def search_profiles(
        self, company: str, roles: list[str], limit: int
    ) -> list[LinkedInProfile]:
        roles_str = ", ".join(roles[:4])
        prompt = f"""Generate {min(limit, 3)} realistic LinkedIn profiles for people at {company}.
Focus on roles matching: {roles_str}

Return ONLY a JSON array. Each element:
{{
  "full_name": "First Last",
  "job_title": "exact title",
  "linkedin_url": "https://linkedin.com/in/slug",
  "location": "City, Country",
  "company_name": "{company}",
  "years_at_company": 2.5,
  "recent_posts": [
    {{"text": "Short post description", "date": "2026-01", "likes": 45, "comments": 8}}
  ],
  "post_topics": ["AI", "engineering"],
  "engagement_score": 72.5
}}
No markdown. Only the JSON array."""
        try:
            raw = call_llm(prompt=prompt, system="Return only valid JSON arrays.",
                           max_tokens=1500, temperature=0.7, agent_name="linkedin_mock")
            clean = raw.strip().lstrip("```json").lstrip("```").rstrip("```").strip()
            profiles_data = json.loads(clean)
            return [LinkedInProfile(**{k: v for k, v in p.items()
                                       if k in LinkedInProfile.__dataclass_fields__},
                                   raw=p)
                    for p in profiles_data]
        except Exception as e:
            log.warning("linkedin_mock.search_fail company=%s err=%s", company, e)
            return []

    def get_profile_posts(self, linkedin_url: str) -> list[dict]:
        """Mock: return empty list (posts already embedded in search_profiles result)."""
        return []

    def get_company_basic(
        self, company: str, website: Optional[str]
    ) -> CompanyBasic:
        prompt = f"""Research this company for B2B sales intelligence:
Company: {company}
Website: {website or "unknown"}

Return ONLY valid JSON (no markdown):
{{
  "company_name": "{company}",
  "industry": "...",
  "employee_count": "e.g. 201-500",
  "headquarters": "City, Country",
  "founding_year": 2018,
  "description": "2 sentence description",
  "recent_news": ["news 1", "news 2"],
  "tech_stack": ["React", "Python"],
  "funding_stage": "Series B"
}}"""
        try:
            raw = call_llm(prompt=prompt, system="Return only valid JSON.",
                           max_tokens=600, temperature=0.4, agent_name="linkedin_company_mock")
            clean = raw.strip().lstrip("```json").lstrip("```").rstrip("```").strip()
            data = json.loads(clean)
            return CompanyBasic(**{k: v for k, v in data.items()
                                   if k in CompanyBasic.__dataclass_fields__},
                                raw=data)
        except Exception as e:
            log.warning("linkedin_mock.company_fail company=%s err=%s", company, e)
            return CompanyBasic(company_name=company)

    def health_check(self) -> dict:
        return {"mode": "mock", "status": "ok", "latency_ms": 0}


# ── Real Provider ─────────────────────────────────────────────────────────────

class _RealProvider:
    """
    Calls a LinkedIn MCP server endpoint.
    Wire to: Playwright scraper, Proxycurl, Apollo.io, or custom MCP.
    """

    def _call(self, path: str, payload: dict, rate_limiter: _TokenBucket) -> dict:
        if not rate_limiter.acquire(timeout=10.0):
            raise LinkedInRateLimited(f"Rate limit exceeded for {path}")

        t0 = time.perf_counter()
        try:
            resp = _http_client.post(
                f"{LINKEDIN_MCP_URL}{path}", json=payload
            )
        except httpx.TimeoutException as e:
            raise LinkedInTimeout(str(e)) from e
        except httpx.RequestError as e:
            raise LinkedInError(f"Network: {e}") from e

        latency = int((time.perf_counter() - t0) * 1000)
        log.info("linkedin.real path=%s status=%d latency_ms=%d",
                 path, resp.status_code, latency)

        if resp.status_code == 429:
            raise LinkedInRateLimited(f"429 from MCP server {path}")
        if resp.status_code == 401:
            raise LinkedInAuthError("LinkedIn auth failed")
        if resp.status_code == 404:
            raise LinkedInNotFound(f"Not found: {path}")
        if resp.status_code >= 500:
            raise LinkedInError(f"MCP server error {resp.status_code}")

        return resp.json()

    _search_rl  = _TokenBucket(capacity=60, refill_per_second=1.0)
    _posts_rl   = _TokenBucket(capacity=30, refill_per_second=0.5)
    _company_rl = _TokenBucket(capacity=60, refill_per_second=1.0)

    def search_profiles(
        self, company: str, roles: list[str], limit: int
    ) -> list[LinkedInProfile]:
        def _do():
            data = self._call(
                "/search_people",
                {"company": company, "roles": roles, "limit": limit},
                self._search_rl,
            )
            return [LinkedInProfile(**{k: v for k, v in p.items()
                                       if k in LinkedInProfile.__dataclass_fields__},
                                   raw=p)
                    for p in data.get("profiles", [])]
        return _with_retry(_do)

    def get_profile_posts(self, linkedin_url: str) -> list[dict]:
        def _do():
            data = self._call(
                "/profile_posts",
                {"url": linkedin_url},
                self._posts_rl,
            )
            return data.get("posts", [])
        return _with_retry(_do)

    def get_company_basic(
        self, company: str, website: Optional[str]
    ) -> CompanyBasic:
        def _do():
            data = self._call(
                "/research_company",
                {"company": company, "website": website},
                self._company_rl,
            )
            return CompanyBasic(**{k: v for k, v in data.items()
                                   if k in CompanyBasic.__dataclass_fields__},
                                raw=data)
        return _with_retry(_do)

    def health_check(self) -> dict:
        try:
            t0 = time.perf_counter()
            resp = _http_client.get(f"{LINKEDIN_MCP_URL}/health", timeout=5)
            ms = int((time.perf_counter() - t0) * 1000)
            return {"mode": "real", "status": "ok" if resp.status_code == 200 else "degraded",
                    "latency_ms": ms, "mcp_url": LINKEDIN_MCP_URL}
        except Exception as e:
            return {"mode": "real", "status": "error", "error": str(e)}


# ── Public Tool (singleton) ───────────────────────────────────────────────────

class LinkedInTool:
    """
    Unified LinkedIn intelligence tool.

    Switches between mock and real provider via LINKEDIN_MCP_MODE env var.
    All methods are synchronous (safe for asyncio.to_thread context).

    Usage:
        from app.services.linkedin.linkedin_mcp import linkedin_tool

        profiles = linkedin_tool.search_profiles("Acme Inc", limit=5)
        company  = linkedin_tool.get_company_basic("Acme Inc", "https://acme.com")
        posts    = linkedin_tool.get_profile_posts("https://linkedin.com/in/alice")
        health   = linkedin_tool.health_check()
    """

    TARGET_ROLES = [
        "CTO", "Chief Technology Officer",
        "Founder", "Co-Founder", "CEO",
        "VP Engineering", "VP of Engineering",
        "Head of Engineering", "Head of Product",
        "Technical Manager", "Engineering Manager",
    ]

    def __init__(self):
        self._provider = _RealProvider() if LINKEDIN_MCP_MODE == "real" else _MockProvider()
        log.info("linkedin_tool.init mode=%s", LINKEDIN_MCP_MODE)

    def search_profiles(
        self,
        company_name:  str,
        role_keywords: Optional[list[str]] = None,
        limit:         int = 5,
    ) -> list[LinkedInProfile]:
        """Search for decision makers at `company_name`."""
        roles = role_keywords or self.TARGET_ROLES
        t0 = time.perf_counter()
        result = self._provider.search_profiles(company_name, roles, limit)
        log.info(
            "linkedin_tool.search company=%s found=%d latency_ms=%d",
            company_name, len(result),
            int((time.perf_counter() - t0) * 1000)
        )
        return result

    def get_profile_posts(self, linkedin_url: str) -> list[dict]:
        """Fetch recent posts for a specific LinkedIn profile URL."""
        return self._provider.get_profile_posts(linkedin_url)

    def get_company_basic(
        self, company_name: str, website: Optional[str] = None
    ) -> CompanyBasic:
        """Fetch basic company intelligence."""
        return self._provider.get_company_basic(company_name, website)

    def health_check(self) -> dict:
        """Check connectivity and latency to the LinkedIn MCP server."""
        return self._provider.health_check()


# Module-level singleton
linkedin_tool = LinkedInTool()
