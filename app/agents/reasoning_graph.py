"""
Cross-Source Reasoning Graph — Phase 3
========================================
Replaces linear Celery chain with a multi-node signal fusion graph that
merges all intelligence sources into a unified, confidence-calibrated
lead score.

Inputs merged:
  - WebsiteIntelOutput       (website_intel_score)
  - DecisionMaker profiles   (decision_maker_score)
  - KnowledgeBase RAG        (semantic_similarity_score)
  - Conversation Memory      (context richness)
  - ICP profile              (alignment signal)
  - Company growth signals   (intent_score)

Output:
  - lead_score (0.0–100.0)   — weighted fusion of all signals
  - confidence_probability   — LLM self-evaluated (0.0–1.0)
  - qualification_scorecard  — structured per-dimension breakdown
  - reasoning_summary        — human-readable explanation

Design constraints:
  - All LLM calls via call_llm (circuit breaker + budget + rate limiter)
  - Persists to lead_scores table (tenant_id always included)
  - Deterministic inputs → reproducible outputs (no randomness in scoring math)
  - Graceful: any missing dimension defaults to 0.0 (not error)
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Optional
from sqlalchemy.orm import Session
from sqlalchemy import Column, Integer, String, Text, Float, ForeignKey, DateTime, JSON, Index
from sqlalchemy.orm import relationship

from app.agents.state import LeadPipelineState
from app.services.llm_client import call_llm, LLMError
from app.models.base import Base

log = logging.getLogger(__name__)


# ── DB Model: lead_scores ─────────────────────────────────────────────────────

class LeadScore(Base):
    """
    Stores the multi-dimensional reasoning graph output per (tenant_id, lead_id).
    One row per lead (upserted on re-run). Distinct from lead.qualification_score
    which is the legacy single float — this stores the full scorecard.
    """
    __tablename__ = "lead_scores"

    id          = Column(Integer, primary_key=True, index=True)
    tenant_id   = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id     = Column(Integer, ForeignKey("leads.id"),   nullable=False, index=True)

    # Weighted fusion result
    lead_score             = Column(Float, nullable=False, default=0.0)
    confidence_probability = Column(Float, nullable=True)

    # Per-dimension breakdown (0–100 each)
    website_icp_score      = Column(Float, nullable=True)
    decision_maker_score   = Column(Float, nullable=True)
    semantic_similarity    = Column(Float, nullable=True)
    intent_score           = Column(Float, nullable=True)

    # Structured scorecard JSON
    scorecard_json         = Column(JSON, nullable=True)

    # LLM reasoning
    reasoning_summary      = Column(Text, nullable=True)

    computed_at            = Column(DateTime, default=datetime.utcnow)

    tenant = relationship("Tenant")
    lead   = relationship("Lead")

    __table_args__ = (
        Index("ix_ls_tenant_lead", "tenant_id", "lead_id"),
        Index("ix_ls_tenant_score", "tenant_id", "lead_score"),
    )


# ── DB Model: lead_qualification_signals ──────────────────────────────────────

class LeadQualificationSignal(Base):
    """
    Fine-grained qualification signal per (tenant_id, lead_id, signal_type).
    Enables per-signal debugging and A/B analysis of scoring models.
    """
    __tablename__ = "lead_qualification_signals"

    id          = Column(Integer, primary_key=True, index=True)
    tenant_id   = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id     = Column(Integer, ForeignKey("leads.id"),   nullable=False, index=True)

    signal_type  = Column(String(100), nullable=False)   # e.g. "website_icp", "dm_score"
    signal_value = Column(Float,       nullable=True)
    signal_label = Column(String(255), nullable=True)    # human-readable
    source       = Column(String(100), nullable=True)    # "llm" | "regex" | "math"
    recorded_at  = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_lqs_tenant_lead", "tenant_id", "lead_id"),
    )


# ── Signal Fusion Formula ─────────────────────────────────────────────────────

# Weights must sum to 1.0
FUSION_WEIGHTS = {
    "website_icp_score":    0.25,
    "decision_maker_score": 0.25,
    "semantic_similarity":  0.25,
    "intent_score":         0.25,
}


def _normalize_to_100(value: Optional[float], is_fraction: bool = True) -> float:
    """
    Normalize a score to 0–100.
    - If is_fraction=True: input is 0.0–1.0, multiply by 100
    - If is_fraction=False: input is already 0–100
    Returns 0.0 for None inputs (missing dimension = neutral penalty).
    """
    if value is None:
        return 0.0
    if is_fraction:
        return round(min(max(float(value), 0.0), 1.0) * 100.0, 2)
    return round(min(max(float(value), 0.0), 100.0), 2)


def compute_lead_score(
    website_icp_score:    Optional[float],    # 0–100
    decision_maker_score: Optional[float],    # 0–1 (fraction)
    semantic_similarity:  Optional[float],    # 0–1 (fraction)
    intent_score:         Optional[float],    # 0–100
) -> float:
    """
    Weighted signal fusion.

    lead_score =
        website_icp_score * 0.25 +
        decision_maker_score * 0.25 +
        semantic_similarity * 0.25 +
        intent_score * 0.25

    All inputs normalized to 0–100 before fusion.
    Returns 0.0–100.0.
    """
    w_icp  = _normalize_to_100(website_icp_score,    is_fraction=False)
    w_dm   = _normalize_to_100(decision_maker_score, is_fraction=True)
    w_sem  = _normalize_to_100(semantic_similarity,  is_fraction=True)
    w_int  = _normalize_to_100(intent_score,         is_fraction=False)

    score = (
        w_icp  * FUSION_WEIGHTS["website_icp_score"]    +
        w_dm   * FUSION_WEIGHTS["decision_maker_score"] +
        w_sem  * FUSION_WEIGHTS["semantic_similarity"]  +
        w_int  * FUSION_WEIGHTS["intent_score"]
    )
    return round(score, 2)


# ── LLM Self-Evaluation ───────────────────────────────────────────────────────

def _llm_self_evaluate(
    state:       LeadPipelineState,
    lead_score:  float,
    scorecard:   dict,
    db:          Session,
) -> dict:
    """
    LLM self-evaluation for confidence probability and reasoning summary.
    Prompt is deterministic given the same inputs.
    Falls back to math-derived confidence on LLM failure.
    """
    intel   = state.get("website_intel") or {}
    dms     = state.get("decision_makers") or []
    icp     = state.get("icp_profile") or {}
    top_dm  = dms[0] if dms else {}

    prompt = f"""
You are a B2B sales qualification expert. Given these multi-source intelligence signals,
output a precise qualification assessment.

COMPANY: {state.get("company_name")}
INDUSTRY: {state.get("industry", "Unknown")}

SIGNAL SCORECARD:
- Website ICP Match:        {scorecard.get("website_match", 0)}/100
- Decision Maker Strength:  {scorecard.get("decision_maker_strength", 0)}/100
- Semantic Similarity:      {scorecard.get("semantic_similarity", 0)}/100
- Intent Score:             {scorecard.get("intent_signal", 0)}/100
- Overall Computed Score:   {lead_score:.1f}/100

PRIMARY DECISION MAKER: {top_dm.get("name", "Unknown")} ({top_dm.get("title", "Unknown")})
TECH STACK: {list(intel.get("tech_stack", {}).keys())}
HIRING ROLES: {intel.get("hiring_roles", [])}
FUNDING SIGNALS: {intel.get("funding_signals", [])}
ICP TARGET INDUSTRY: {icp.get("target_industry", "Unknown")}

Return ONLY valid JSON — no markdown:
{{
    "qualification_score": 72,
    "confidence_probability": 0.84,
    "reasoning_summary": "2-3 sentence explanation of why this lead scored this way"
}}
"""
    try:
        raw = call_llm(
            prompt=prompt,
            system="You are a precise B2B lead qualification AI. Return accurate confidence estimates.",
            max_tokens=350,
            temperature=0.2,
            agent_name="reasoning_graph",
            tenant_id=state["tenant_id"],
            lead_id=state["lead_id"],
            db=db,
        )
        clean = raw.strip()
        if clean.startswith("```"):
            parts = clean.split("```")
            clean = parts[1].lstrip("json").strip() if len(parts) > 1 else clean
        result = json.loads(clean)
        return {
            "qualification_score":  float(result.get("qualification_score", lead_score)),
            "confidence_probability": float(result.get("confidence_probability", 0.5)),
            "reasoning_summary":    result.get("reasoning_summary", ""),
        }
    except (LLMError, json.JSONDecodeError, Exception) as e:
        log.warning("reasoning_graph.llm_eval_error lead_id=%s err=%s", state.get("lead_id"), e)
        state["errors"].append(f"reasoning_graph_llm: {e}")
        # Math-derived confidence fallback
        conf = round(min(lead_score / 100.0, 1.0) * 0.8 + 0.1, 3)
        return {
            "qualification_score":  lead_score,
            "confidence_probability": conf,
            "reasoning_summary":    f"Math fallback: score={lead_score:.1f}, no LLM reasoning available.",
        }


# ── Scorecard Builder ─────────────────────────────────────────────────────────

def build_scorecard(
    website_icp:    float,
    dm_strength:    float,
    semantic_sim:   float,
    intent:         float,
    overall:        float,
    confidence:     float,
    reasoning:      str,
) -> dict:
    """Structured Phase 5 scorecard (also used in Phase 3 for storage)."""
    return {
        "overall_score":          round(overall, 1),
        "website_match":          round(_normalize_to_100(website_icp, is_fraction=False), 1),
        "decision_maker_strength": round(_normalize_to_100(dm_strength, is_fraction=True), 1),
        "semantic_similarity":    round(_normalize_to_100(semantic_sim, is_fraction=True), 1),
        "intent_signal":          round(_normalize_to_100(intent, is_fraction=False), 1),
        "confidence_probability": round(confidence, 4),
        "reason_summary":         reasoning,
    }


# ── DB Persistence ────────────────────────────────────────────────────────────

def _persist_lead_score(
    state:       LeadPipelineState,
    scorecard:   dict,
    lead_score:  float,
    confidence:  float,
    reasoning:   str,
    db:          Session,
) -> None:
    """Upsert LeadScore and individual qualification signals."""
    tenant_id = state["tenant_id"]
    lead_id   = state["lead_id"]

    try:
        # Upsert LeadScore
        existing = db.query(LeadScore).filter(
            LeadScore.tenant_id == tenant_id,
            LeadScore.lead_id   == lead_id,
        ).first()

        score_data = dict(
            lead_score             = lead_score,
            confidence_probability = confidence,
            website_icp_score      = scorecard.get("website_match"),
            decision_maker_score   = scorecard.get("decision_maker_strength"),
            semantic_similarity    = scorecard.get("semantic_similarity"),
            intent_score           = scorecard.get("intent_signal"),
            scorecard_json         = scorecard,
            reasoning_summary      = reasoning,
            computed_at            = datetime.utcnow(),
        )

        if existing:
            for k, v in score_data.items():
                setattr(existing, k, v)
        else:
            db.add(LeadScore(tenant_id=tenant_id, lead_id=lead_id, **score_data))

        # Individual signals (delete + re-insert for clean slate)
        db.query(LeadQualificationSignal).filter(
            LeadQualificationSignal.tenant_id == tenant_id,
            LeadQualificationSignal.lead_id   == lead_id,
        ).delete(synchronize_session=False)

        signals = [
            ("website_icp",    scorecard.get("website_match"),           "Website ICP Match",        "reasoning_graph"),
            ("decision_maker", scorecard.get("decision_maker_strength"), "DM Strength Score",         "reasoning_graph"),
            ("semantic",       scorecard.get("semantic_similarity"),     "Semantic Similarity",       "embed_node"),
            ("intent",         scorecard.get("intent_signal"),           "Website Intent Signal",     "website_intel"),
            ("confidence",     confidence * 100,                          "LLM Confidence",           "llm"),
            ("overall",        lead_score,                                "Overall Composite Score",  "reasoning_graph"),
        ]
        for sig_type, val, label, source in signals:
            db.add(LeadQualificationSignal(
                tenant_id    = tenant_id,
                lead_id      = lead_id,
                signal_type  = sig_type,
                signal_value = val,
                signal_label = label,
                source       = source,
            ))

        db.commit()
        log.info(
            "reasoning_graph.saved lead_id=%s score=%.1f confidence=%.3f",
            lead_id, lead_score, confidence
        )
    except Exception as e:
        log.error("reasoning_graph.db_error lead_id=%s err=%s", lead_id, e)
        state["errors"].append(f"reasoning_graph_db: {e}")
        try:
            db.rollback()
        except Exception:
            pass


# ── Main Agent Node ───────────────────────────────────────────────────────────

def reasoning_graph_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    """
    Phase 3 agent node — Cross-Source Reasoning Graph.

    Flow:
      1. Collect all signal dimensions from state
      2. Compute weighted fusion score (deterministic math)
      3. LLM self-evaluation for confidence and reasoning
      4. Build structured scorecard
      5. Persist to lead_scores + lead_qualification_signals
      6. Update state with all outputs
    """
    lead_id   = state["lead_id"]
    tenant_id = state["tenant_id"]

    log.info(
        "reasoning_graph.start lead_id=%s tenant=%s",
        lead_id, tenant_id
    )

    # ── Collect dimension inputs ──────────────────────────────────────────────
    intel = state.get("website_intel") or {}
    website_icp_score    = intel.get("intent_score", 0.0)  # 0–100 from website intel
    decision_maker_score = state.get("decision_maker_score", 0.0)  # 0–1 fraction
    semantic_similarity  = state.get("similarity_score", 0.0)      # 0–1 fraction
    intent_score         = state.get("intent_score", 0.0)           # 0–100 from website_intel

    # ── Weighted fusion ───────────────────────────────────────────────────────
    lead_score = compute_lead_score(
        website_icp_score    = website_icp_score,
        decision_maker_score = decision_maker_score,
        semantic_similarity  = semantic_similarity,
        intent_score         = intent_score,
    )

    # Build preliminary scorecard for LLM prompt
    preliminary_scorecard = build_scorecard(
        website_icp  = website_icp_score,
        dm_strength  = decision_maker_score,
        semantic_sim = semantic_similarity,
        intent       = intent_score,
        overall      = lead_score,
        confidence   = 0.5,  # placeholder
        reasoning    = "",
    )

    # ── LLM self-evaluation ───────────────────────────────────────────────────
    eval_result = _llm_self_evaluate(state, lead_score, preliminary_scorecard, db)
    llm_score   = eval_result["qualification_score"]
    confidence  = eval_result["confidence_probability"]
    reasoning   = eval_result["reasoning_summary"]

    # Blend: 70% LLM-adjusted, 30% math — anchored to prevent hallucination drift
    blended_score = round(lead_score * 0.3 + llm_score * 0.7, 2)

    # ── Final scorecard ───────────────────────────────────────────────────────
    scorecard = build_scorecard(
        website_icp  = website_icp_score,
        dm_strength  = decision_maker_score,
        semantic_sim = semantic_similarity,
        intent       = intent_score,
        overall      = blended_score,
        confidence   = confidence,
        reasoning    = reasoning,
    )

    # ── Persist ───────────────────────────────────────────────────────────────
    _persist_lead_score(state, scorecard, blended_score, confidence, reasoning, db)

    # ── Update state ──────────────────────────────────────────────────────────
    state["qualification_scorecard"]  = scorecard
    state["qualification_score"]      = round(blended_score / 100.0, 4)  # normalize to 0–1 for compat
    state["qualification_reason"]     = reasoning
    state["confidence_probability"]   = confidence
    state["semantic_relevance_score"] = semantic_similarity
    state["step_completed"]           = "reasoning_graph"

    log.info(
        "reasoning_graph.done lead_id=%s blended=%.1f confidence=%.3f",
        lead_id, blended_score, confidence
    )
    return state
