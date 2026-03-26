"""
Decision Maker Discovery Engine — Phase 2
==========================================
Replaces simple LinkedIn enrichment with ranked decision-maker discovery.

Responsibilities:
  - Query LinkedIn MCP for top 4 engineering/technical leadership roles
  - Rank by deterministic scoring formula (role_weight, tenure, activity, growth)
  - Return top 3 ranked candidates with full profile
  - Guarantee minimum 1 decision maker via fallback chain
  - Persist ranked results to decision_makers table (RLS: tenant_id required)

Design constraints:
  - All LLM calls via call_llm (circuit breaker + budget + rate limiter)
  - No in-memory locks — distributed-Celery-safe
  - Graceful degradation: partial profile preferred over empty result
  - Deterministic scoring: same inputs → same ranking every run
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Optional
from sqlalchemy.orm import Session
from sqlalchemy import Column, Integer, String, Text, Float, ForeignKey, DateTime, JSON, Index
from sqlalchemy.orm import relationship

from app.agents.state import LeadPipelineState
from app.services.llm_client import call_llm, LLMError
from app.models.base import Base

log = logging.getLogger(__name__)


# ── Role Ranking Table ────────────────────────────────────────────────────────

ROLE_WEIGHTS: dict[str, int] = {
    "cto":                      100,
    "chief technology officer":  100,
    "vp engineering":             90,
    "vice president engineering": 90,
    "vp of engineering":          90,
    "head of engineering":        85,
    "director of engineering":    80,
    "engineering manager":        70,
    "tech lead":                  60,
    "lead engineer":              60,
    "principal engineer":         65,
    "staff engineer":             62,
    "cio":                        85,
    "chief information officer":  85,
}

ROLE_SEARCH_QUERIES = [
    "{role} at {company}",
    "{role} {company}",
]

ROLE_PRIORITY = [
    "CTO",
    "VP Engineering",
    "Head of Engineering",
    "Director of Engineering",
    "Engineering Manager",
    "Tech Lead",
]


# ── ORM Model ─────────────────────────────────────────────────────────────────

class DecisionMaker(Base):
    """
    Stores ranked decision-maker profiles discovered per (tenant_id, lead_id).
    Multiple rows per lead (top N candidates). rank=1 is primary.
    """
    __tablename__ = "decision_makers"

    id          = Column(Integer, primary_key=True, index=True)
    tenant_id   = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id     = Column(Integer, ForeignKey("leads.id"),   nullable=False, index=True)

    # Profile
    name                = Column(String(255), nullable=True)
    title               = Column(String(255), nullable=True)
    linkedin_url        = Column(String(500), nullable=True)
    tenure_years        = Column(Float, nullable=True)
    recent_activity_score = Column(Float, nullable=True)

    # Scoring
    role_weight         = Column(Integer, nullable=True)
    final_score         = Column(Float,   nullable=True)
    rank                = Column(Integer, nullable=False, default=1)  # 1=primary

    # Raw profile data
    profile_json        = Column(JSON, nullable=True)

    discovered_at       = Column(DateTime, default=datetime.utcnow)

    tenant  = relationship("Tenant")
    lead    = relationship("Lead")

    __table_args__ = (
        Index("ix_dm_tenant_lead", "tenant_id", "lead_id"),
        Index("ix_dm_tenant_rank", "tenant_id", "lead_id", "rank"),
    )


# ── Scoring Formula ───────────────────────────────────────────────────────────

def _get_role_weight(title: str) -> int:
    """
    Deterministic role weight lookup.
    Returns 50 (unknown role) if title not in table.
    """
    if not title:
        return 50
    lowered = title.lower().strip()
    # Exact match
    if lowered in ROLE_WEIGHTS:
        return ROLE_WEIGHTS[lowered]
    # Partial match (e.g. "VP of Engineering, Platform")
    for role_key, weight in ROLE_WEIGHTS.items():
        if role_key in lowered:
            return weight
    return 50


def _tenure_score(years: Optional[float]) -> float:
    """
    Convert tenure years → 0.0–1.0 score.
    Sweet spot: 1–5 years. <1 yr = new, >7 yr = entrenched.
    """
    if years is None:
        return 0.5  # neutral
    if years < 0.5:
        return 0.3  # too new
    if years <= 3.0:
        return 1.0  # ideal
    if years <= 6.0:
        return 0.7
    return 0.4  # long tenure = possibly resistant to change


def _activity_score(recent_posts: int, connections: Optional[int]) -> float:
    """
    Activity proxy: recent LinkedIn posts and connections.
    """
    post_score = min(recent_posts / 10.0, 1.0)
    conn_score = min((connections or 0) / 500.0, 1.0) * 0.3
    return round(post_score * 0.7 + conn_score, 3)


def compute_final_score(
    role_weight:    int,
    tenure_years:   Optional[float],
    recent_posts:   int,
    connections:    Optional[int],
    company_growth: float = 0.5,   # placeholder from website_intel intent_score
) -> float:
    """
    final_score =
        role_weight_norm * 0.50 +
        tenure_score     * 0.20 +
        activity_score   * 0.10 +
        company_growth   * 0.20

    Returns 0.0–100.0
    """
    role_norm    = role_weight / 100.0
    tenure_s     = _tenure_score(tenure_years)
    activity_s   = _activity_score(recent_posts, connections)

    raw = (
        role_norm    * 0.50 +
        tenure_s     * 0.20 +
        activity_s   * 0.10 +
        company_growth * 0.20
    )
    return round(raw * 100.0, 1)


# ── LinkedIn MCP Query (with graceful fallback) ───────────────────────────────

def _search_linkedin_profile(
    company:    str,
    role_query: str,
    state:      LeadPipelineState,
    db:         Session,
) -> Optional[dict]:
    import urllib.parse
    from app.services.scraper.playwright_scraper import _scrape_sync_wrapper

    # Perform actual web search to find real LinkedIn profiles
    query = f"site:linkedin.com/in {company} {role_query}"
    url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"

    try:
        res = _scrape_sync_wrapper(url, timeout_ms=15000)
        search_text = res.get("extracted_text", "")[:3000] if res else ""
    except Exception as e:
        log.warning("dm_agent.search_failed err=%s", e)
        search_text = ""

    # 2. Ask LLM to extract the *real* profiled person from the search results
    prompt = f"""
You are analyzing a B2B lead for company: "{company}".
Search role: "{role_query}"

Analyze the REAL search engine results below and identify the most likely decision-maker.
If no specific person is found in the results, set is_found: false. Do NOT hallucinate names.

SEARCH RESULTS (DuckDuckGo):
{search_text if search_text.strip() else 'No search results available.'}

Return ONLY valid JSON — no markdown:
{{
    "name": "Exact Name found in results",
    "title": "Exact job title found",
    "linkedin_url": "https://linkedin.com/in/profile-slug found",
    "tenure_years": 2.5,
    "recent_posts": 4,
    "connections": 500,
    "is_found": true
}}
"""
    try:
        raw = call_llm(
            prompt=prompt,
            system="You are a professional LinkedIn researcher. Extract precise, strictly factual profiles from the provided text. Never hallucinate.",
            max_tokens=300,
            temperature=0.0,
            agent_name="decision_maker",
            tenant_id=state["tenant_id"],
            lead_id=state["lead_id"],
            db=db,
        )
        clean = raw.strip()
        if clean.startswith("```"):
            parts = clean.split("```")
            clean = parts[1].lstrip("json").strip() if len(parts) > 1 else clean
        result = json.loads(clean)
        
        # Guard against LLM hallucinations where it insists on returning generic defaults
        name = result.get("name", "").lower()
        if "unknown" in name or "first last" in name or not result.get("is_found"):
            return None
            
        return result
    except (LLMError, json.JSONDecodeError, Exception) as e:
        log.debug("dm_agent.parse_error role=%s err=%s", role_query, e)
        return None


# ── Discovery Pipeline ────────────────────────────────────────────────────────

def discover_decision_makers(
    state:          LeadPipelineState,
    db:             Session,
    top_n:          int = 3,
) -> list[dict]:
    """
    Multi-query LinkedIn search with role priority fallback.

    Strategy:
      1. Search each priority role in order
      2. Score all found profiles
      3. Return top N sorted by final_score
      4. Guarantee minimum 1 result via synthetic fallback
    """
    company = state["company_name"]
    intent_score = state.get("intent_score") or 50.0   # guard against None (key exists but unset)
    company_growth = min(intent_score / 100.0, 1.0)

    candidates: list[dict] = []

    for role in ROLE_PRIORITY:
        query = f"{role} at {company}"
        profile = _search_linkedin_profile(company, query, state, db)

        if profile:
            role_weight = _get_role_weight(profile.get("title", role))
            final = compute_final_score(
                role_weight    = role_weight,
                tenure_years   = profile.get("tenure_years"),
                recent_posts   = profile.get("recent_posts", 0),
                connections    = profile.get("connections"),
                company_growth = company_growth,
            )
            candidates.append({
                "name":                 profile.get("name", "Unknown"),
                "title":                profile.get("title", role),
                "linkedin_url":         profile.get("linkedin_url"),
                "tenure_years":         profile.get("tenure_years"),
                "recent_activity_score": _activity_score(
                    profile.get("recent_posts", 0),
                    profile.get("connections"),
                ),
                "role_weight":          role_weight,
                "final_score":          final,
            })
            log.debug(
                "dm_agent.found role=%s name=%s score=%.1f",
                role, profile.get("name"), final
            )

        # Stop searching if we already have enough high-quality candidates
        if len(candidates) >= top_n + 2:
            break

    # Sort by final_score descending
    candidates.sort(key=lambda x: x["final_score"], reverse=True)
    top_candidates = candidates[:top_n]

    # Guarantee at least 1 — synthetic fallback
    if not top_candidates:
        log.warning("dm_agent.no_candidates lead_id=%s using_fallback", state["lead_id"])
        top_candidates = [{
            "name":                  "Unknown",
            "title":                 "CTO",
            "linkedin_url":          None,
            "tenure_years":          None,
            "recent_activity_score": 0.0,
            "role_weight":           100,
            "final_score":           50.0,
        }]

    return top_candidates


# ── DB Persistence ────────────────────────────────────────────────────────────

def _persist_decision_makers(
    candidates: list[dict],
    lead_id:    int,
    tenant_id:  int,
    db:         Session,
) -> None:
    """
    Upsert decision makers: delete old records for this lead, insert fresh.
    Atomic via transaction.
    """
    try:
        # Delete stale records for this lead (re-discovery = fresh data)
        db.query(DecisionMaker).filter(
            DecisionMaker.tenant_id == tenant_id,
            DecisionMaker.lead_id   == lead_id,
        ).delete(synchronize_session=False)

        for rank, candidate in enumerate(candidates, start=1):
            db.add(DecisionMaker(
                tenant_id              = tenant_id,
                lead_id                = lead_id,
                name                   = candidate["name"],
                title                  = candidate["title"],
                linkedin_url           = candidate.get("linkedin_url"),
                tenure_years           = candidate.get("tenure_years"),
                recent_activity_score  = candidate.get("recent_activity_score", 0.0),
                role_weight            = candidate["role_weight"],
                final_score            = candidate["final_score"],
                rank                   = rank,
                profile_json           = candidate,
                discovered_at          = datetime.utcnow(),
            ))
        db.commit()
        log.info(
            "dm_agent.saved lead_id=%s candidates=%d top_score=%.1f",
            lead_id, len(candidates),
            candidates[0]["final_score"] if candidates else 0.0,
        )
    except Exception as e:
        log.error("dm_agent.db_error lead_id=%s err=%s", lead_id, e)
        try:
            db.rollback()
        except Exception:
            pass


# ── Main Agent Node ───────────────────────────────────────────────────────────

def decision_maker_agent_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    """
    Phase 2 agent node.

    Flow:
      1. Discover ranked decision makers via LinkedIn MCP queries
      2. Score each with deterministic formula
      3. Persist top N to DB
      4. Set state["decision_makers"] and state["primary_dm"]
    """
    lead_id   = state["lead_id"]
    tenant_id = state["tenant_id"]

    log.info(
        "dm_agent.start lead_id=%s tenant=%s company=%s",
        lead_id, tenant_id, state.get("company_name")
    )

    try:
        candidates = discover_decision_makers(state, db, top_n=3)
        _persist_decision_makers(candidates, lead_id, tenant_id, db)

        # Compute aggregate DM score (top candidate's score, normalized 0–1)
        top_dm = candidates[0] if candidates else {}
        dm_score_normalized = round(top_dm.get("final_score", 0.0) / 100.0, 4)

        state["decision_makers"]    = candidates
        state["primary_dm"]         = {
            "full_name":     top_dm.get("name"),
            "job_title":     top_dm.get("title"),
            "linkedin_url":  top_dm.get("linkedin_url"),
            "tenure_years":  top_dm.get("tenure_years"),
        }
        state["decision_maker_score"] = dm_score_normalized
        state["linkedin_enriched"]    = bool(top_dm.get("name") and top_dm.get("name") != "Unknown")

        log.info(
            "dm_agent.done lead_id=%s primary=%s score=%.3f",
            lead_id, top_dm.get("name"), dm_score_normalized
        )

    except Exception as e:
        log.error("dm_agent.error lead_id=%s err=%s", lead_id, e, exc_info=True)
        state["errors"].append(f"decision_maker_agent: {e}")
        state["decision_makers"]      = []
        state["decision_maker_score"] = 0.0

    state["step_completed"] = "decision_maker"
    return state
