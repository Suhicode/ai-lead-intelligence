"""
Autonomous Multi-Agent Orchestrator — v4 (Phase 6)
====================================================
Upgrades from v3:
  1. Parallel Celery group execution:
       - WebsiteIntel  ─┐
       - DecisionMaker ─┤ → Merge → ReasoningGraph → Save
       - RAG retrieval ─┘
  2. Orchestration ID (SHA256 idempotency key) prevents duplicate runs
  3. ReasoningGraph replaces linear ICP→Qualify with multi-source fusion
  4. Full structured scorecard stored in DB
  5. Every log carries: tenant_id, lead_id, agent_name, correlation_id (orchestration_id)

Pipeline (v4):
  embed                  (always, sync — fast)
  ↓
  icp                    (always, sync — cached)
  ↓
  [PARALLEL GROUP]
    website_intel        (async, timeout 30s)
    decision_maker       (async, timeout 45s)
    (rag already done in embed node)
  ↓ (merge results via state)
  reasoning_graph        (always — fuses all signals)
  ↓
  [if score >= QUALIFY_THRESHOLD]
    outreach             (async, timeout 30s)
  ↓
  save

Idempotency:
  orchestration_id = sha256(f"{lead_id}:v4:{tenant_id}")
  Stored in AgentRun. If same hash found → skip.
"""
from __future__ import annotations

import json
import hashlib
import logging
import threading
from datetime import datetime, timedelta
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.agents.state                 import LeadPipelineState
from app.agents.icp_agent             import icp_agent_node
from app.agents.website_intel_agent   import website_intel_agent_node
from app.agents.decision_maker_agent  import decision_maker_agent_node
from app.agents.reasoning_graph       import reasoning_graph_node
from app.agents.outreach_agent        import outreach_agent_node
from app.models.lead                  import Lead
from app.models.outreach              import OutreachMessage
from app.models.agent_run             import AgentRun
from app.services.embedding.factory   import get_embedding_provider
from app.services.similarity_service  import SimilarityService
from app.core.config                   import settings

log = logging.getLogger(__name__)

STUCK_TIMEOUT_MINUTES = 10
PIPELINE_VERSION      = "v4"


# ── Orchestration ID ──────────────────────────────────────────────────────────

def _make_orchestration_id(lead_id: int, tenant_id: int) -> str:
    """
    Deterministic idempotency key for this pipeline run.
    Same lead + same version = same ID → duplicate detection.
    """
    raw = f"{lead_id}:{PIPELINE_VERSION}:{tenant_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


# ── Node timeout runner ───────────────────────────────────────────────────────

def _run_with_timeout(
    node_fn,
    state:   LeadPipelineState,
    db:      Session,
    timeout: int,
    tag:     str,
) -> LeadPipelineState:
    """
    Run `node_fn(state, db)` in a daemon thread with wall-clock timeout.
    Carries full observability context in every log line.
    On timeout: logs warning, appends error to state, returns state as-is.
    """
    result_holder: list[LeadPipelineState] = []
    error_holder:  list[Exception]         = []

    def _target():
        try:
            result_holder.append(node_fn(state, db))
        except Exception as e:
            error_holder.append(e)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout=timeout if timeout > 0 else None)

    if t.is_alive():
        log.warning(
            "pipeline.timeout agent=%s tenant_id=%s lead_id=%s orch_id=%s timeout_s=%d",
            tag, state.get("tenant_id"), state.get("lead_id"),
            state.get("orchestration_id"), timeout,
        )
        state["errors"].append(f"{tag}: timed out after {timeout}s")
        state["step_completed"] = tag
        return state

    if error_holder:
        err = error_holder[0]
        log.error(
            "pipeline.node_error agent=%s tenant_id=%s lead_id=%s err=%s",
            tag, state.get("tenant_id"), state.get("lead_id"), err,
            exc_info=True,
        )
        state["errors"].append(f"{tag}: {err}")
        state["step_completed"] = tag
        return state

    return result_holder[0] if result_holder else state


# Removed _run_parallel (Now handled by Celery Chords)
# ── Embed node ────────────────────────────────────────────────────────────────

def _embed_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    """
    Generate embedding + RAG similarity for this lead.
    Uses deterministic seed = hash(company_name + tenant_id) for MMR diversity.
    """
    try:
        provider  = get_embedding_provider()
        lead_text = (
            f"Company: {state['company_name']}\n"
            f"Industry: {state.get('industry', '')}\n"
            f"Description: {state.get('description', '')}\n"
            f"Website content: {(state.get('scraped_content') or '')[:1000]}"
        )
        embedding = provider.generate_embedding(lead_text)
        state["embedding"] = embedding

        # Deterministic RAG diversity seed (Phase 4.4 spec)
        email   = state.get("description", "")[:20]
        seed    = int(hashlib.sha256(
            f"{email}{state['tenant_id']}".encode()
        ).hexdigest(), 16) % (2 ** 31)

        similar = SimilarityService.find_similar_knowledge(
            db=db,
            query_embedding=embedding,
            tenant_id=state["tenant_id"],
            top_k=5,
            deterministic=False,
            seed=seed,
        )
        state["similarity_score"] = (
            round(sum(r.score for r in similar) / len(similar), 4)
            if similar else 0.0
        )
        log.info(
            "embed_node.ok agent=embed tenant_id=%s lead_id=%s score=%.3f",
            state["tenant_id"], state["lead_id"], state["similarity_score"]
        )
    except Exception as e:
        log.warning(
            "embed_node.error agent=embed tenant_id=%s lead_id=%s err=%s",
            state["tenant_id"], state["lead_id"], e
        )
        state["errors"].append(f"embed_node: {e}")
        state["similarity_score"] = 0.0

    state["step_completed"] = "embed"
    return state


# ── Routing ───────────────────────────────────────────────────────────────────

def _should_generate_outreach(state: LeadPipelineState) -> bool:
    return (state.get("qualification_score") or 0.0) >= settings.QUALIFY_THRESHOLD


# ── Outreach fingerprint ──────────────────────────────────────────────────────

def _outreach_fingerprint(state: LeadPipelineState) -> str:
    """
    Deterministic fingerprint of all outreach inputs.
    If hash matches existing message → skip expensive LLM call.
    """
    dm     = state.get("primary_dm") or {}
    intel  = state.get("website_intel") or {}
    raw = (
        f"{state.get('description', '')}:"
        f"{json.dumps(state.get('icp_profile', {}), sort_keys=True)}:"
        f"{(state.get('scraped_content') or '')[:200]}:"
        f"{dm.get('linkedin_url', '')}:"
        f"{json.dumps(intel.get('hiring_roles', []))}:"
        f"{json.dumps(intel.get('tech_stack', {}), sort_keys=True)}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()


# ── Save node ─────────────────────────────────────────────────────────────────

def _save_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    """
    Atomic commit of all pipeline outputs.
    Writes full structured AgentRun with scorecard + orchestration_id.
    """
    try:
        lead = db.query(Lead).filter(Lead.id == state["lead_id"]).first()
        if not lead:
            state["errors"].append("save_node: lead not found in DB")
            state["step_completed"] = "save"
            return state

        qualify_score = state.get("qualification_score") or 0.0
        outreach_drafted = bool(state.get("outreach_subject") and state.get("outreach_body"))

        lead.embedding               = json.dumps(state.get("embedding") or [])
        lead.similarity_score        = state.get("similarity_score")
        lead.qualification_score     = qualify_score
        lead.qualification_reason    = state.get("qualification_reason")
        lead.semantic_relevance_score = state.get("semantic_relevance_score")

        # GAP 2 FIX: Final status transitions
        # ready       = outreach drafted (qualified or not — user decides what to send)
        # qualified   = above threshold but no outreach (edge-case fallback)
        # disqualified = below threshold with no draft
        if outreach_drafted:
            lead.status = "ready"
        elif qualify_score >= settings.QUALIFY_THRESHOLD:
            lead.status = "qualified"
        else:
            lead.status = "disqualified"

        subject = state.get("outreach_subject")
        body    = state.get("outreach_body")
        if subject and body:
            lead.outreach_status = "drafted"
            existing_outreach = db.query(OutreachMessage).filter(
                OutreachMessage.lead_id == state["lead_id"]
            ).first()
            if not existing_outreach:
                db.add(OutreachMessage(
                    tenant_id    = state["tenant_id"],
                    lead_id      = lead.id,
                    subject      = subject,
                    body         = body,
                    tone         = state.get("outreach_tone", "professional"),
                    message_type = "initial",
                ))

        # Full AgentRun record with scorecard + orchestration_id for tracing
        scorecard = state.get("qualification_scorecard") or {}
        db.add(AgentRun(
            tenant_id   = state["tenant_id"],
            lead_id     = lead.id,
            agent_name  = f"orchestrator_{PIPELINE_VERSION}",
            status      = "success" if not state.get("errors") else "partial",
            output_data = {
                "orchestration_id":      state.get("orchestration_id"),
                "step_completed":        state.get("step_completed"),
                "similarity_score":      state.get("similarity_score"),
                "qualification_score":   qualify_score,
                "confidence_probability": state.get("confidence_probability"),
                "scorecard":             scorecard,
                "website_intel_score":   scorecard.get("website_match"),
                "decision_maker_score":  scorecard.get("decision_maker_strength"),
                "intent_score":          state.get("intent_score"),
                "linkedin_enriched":     state.get("linkedin_enriched", False),
                "primary_dm":            (state.get("primary_dm") or {}).get("full_name"),
                "outreach_generated":    bool(subject),
                "pipeline_version":      PIPELINE_VERSION,
                "errors":                state.get("errors", []),
            },
            completed_at = datetime.utcnow(),
        ))

        db.commit()
        log.info(
            "pipeline.saved agent=save tenant_id=%s lead_id=%s orch_id=%s status=%s score=%.2f errors=%d",
            state["tenant_id"], lead.id,
            state.get("orchestration_id"), lead.status,
            qualify_score, len(state.get("errors", [])),
        )

    except SQLAlchemyError as e:
        log.error(
            "save_node.db_error agent=save tenant_id=%s lead_id=%s err=%s",
            state["tenant_id"], state["lead_id"], e
        )
        try:
            db.rollback()
            db.query(Lead).filter(Lead.id == state["lead_id"]).update({"status": "failed"})
            db.commit()
        except Exception:
            pass
        state["errors"].append(f"save_node DB error: {e}")

    state["step_completed"] = "save"
    return state


# ── Orchestrator ──────────────────────────────────────────────────────────────

class LeadOrchestrator:
    """
    Pipeline v4 — Autonomous Multi-Agent Swarm

    Stage 1 (sequence): embed → icp
    Stage 2 (parallel): website_intel ∥ decision_maker
    Stage 3 (sequence): reasoning_graph → [outreach] → save

    Idempotency: orchestration_id prevents duplicate runs.
    Observability: every log carries tenant_id, lead_id, agent_name, orchestration_id.
    """

    def __init__(self, db: Session):
        self.db = db

    def run_stage_1(self, lead: Lead, tone: str = "professional") -> LeadPipelineState:
        """
        Runs Embed + ICP sync nodes. Returns state ready for parallel fan-out.
        Auto-scrapes website before embed if scraped_content is missing.
        """
        orchestration_id = _make_orchestration_id(lead.id, lead.tenant_id)

        existing_run = self.db.query(AgentRun).filter(
            AgentRun.lead_id   == lead.id,
            AgentRun.agent_name == f"orchestrator_{PIPELINE_VERSION}",
            AgentRun.status     == "success",
        ).first()
        if existing_run:
            log.info(
                "pipeline.skip_duplicate tenant_id=%s lead_id=%s orch_id=%s",
                lead.tenant_id, lead.id, orchestration_id
            )
            return {
                "lead_id": lead.id, "tenant_id": lead.tenant_id,
                "company_name": lead.company_name, "errors": [],
                "step_completed": "skipped_duplicate",
                "orchestration_id": orchestration_id,
            }

        # ── GAP 1 FIX: Auto-scrape website before embed if content is missing ──
        scraped_content = lead.scraped_content
        if not scraped_content and lead.website:
            log.info(
                "pipeline.auto_scrape lead_id=%s website=%s",
                lead.id, lead.website
            )
            try:
                from app.agents.website_intel_agent import _crawl_website
                import re as _re
                pages = _crawl_website(lead.website)
                if pages:
                    combined = "\n\n".join(pages.values())
                    scraped_content = _re.sub(r"<[^>]+>", " ", combined)[:6000]
                    lead.scraped_content = scraped_content
                    self.db.commit()
                    log.info(
                        "pipeline.auto_scrape_ok lead_id=%s chars=%d",
                        lead.id, len(scraped_content)
                    )
            except Exception as e:
                log.warning("pipeline.auto_scrape_failed lead_id=%s err=%s", lead.id, e)

        # ── GAP 2 FIX: Transition to ENRICHING ───────────────────────────────
        lead.status = "enriching"
        self.db.commit()

        state: LeadPipelineState = {
            "lead_id":             lead.id,
            "tenant_id":           lead.tenant_id,
            "company_name":        lead.company_name,
            "website":             lead.website,
            "industry":            lead.industry,
            "description":         lead.description,
            "scraped_content":     scraped_content,
            "orchestration_id":    orchestration_id,
            "embedding":           None,
            "icp_profile":         None,
            "website_intel":       None,
            "intent_score":        None,
            "decision_makers":     [],
            "decision_maker_score": None,
            "qualification_scorecard": None,
            "confidence_probability":  None,
            "similarity_score":    None,
            "qualification_score": None,
            "qualification_reason": None,
            "semantic_relevance_score": None,
            "linkedin_enriched":   False,
            "primary_dm":          None,
            "company_intel":       None,
            "dm_post_topics":      [],
            "outreach_subject":    None,
            "outreach_body":       None,
            "outreach_tone":       tone,
            "errors":              [],
            "step_completed":      "start",
        }

        log.info(
            "pipeline.start agent=orchestrator tenant_id=%s lead_id=%s orch_id=%s company=%s",
            lead.tenant_id, lead.id, orchestration_id, lead.company_name
        )

        state = _embed_node(state, self.db)
        state = _run_with_timeout(icp_agent_node, state, self.db, timeout=30, tag="icp_agent")
        
        return state

    def run_stage_3_fan_in(self, base_state: LeadPipelineState, parallel_results: list[LeadPipelineState]) -> LeadPipelineState:
        """
        Receives results from parallel group (WebsiteIntel & DecisionMaker).
        Merges them, runs ReasoningGraph -> Outreach -> Save.
        """
        if base_state.get("step_completed") == "skipped_duplicate":
            return base_state

        state = base_state.copy()
        
        # Merge fan-in state
        for result_state in parallel_results:
            if not isinstance(result_state, dict):
                continue
            if result_state.get("errors"):
                state["errors"].extend(result_state["errors"])
            
            # Prefer phase-specific keys
            for key in ("website_intel", "decision_makers", "decision_maker_score",
                        "intent_score", "primary_dm", "linkedin_enriched", "company_intel"):
                if result_state.get(key) is not None:
                    state[key] = result_state[key]

        log.info(
            "pipeline.fan_in_merge agent=orchestrator lead_id=%s intent=%.1f dm_score=%.3f errors=%d",
            state["lead_id"],
            state.get("intent_score") or 0.0,
            state.get("decision_maker_score") or 0.0,
            len(state.get("errors", []))
        )

        # ── GAP 2 FIX: Transition to DRAFTING ────────────────────────────────
        try:
            lead_obj = self.db.query(Lead).filter(Lead.id == state["lead_id"]).first()
            if lead_obj:
                lead_obj.status = "drafting"
                self.db.commit()
        except Exception:
            pass

        state = _run_with_timeout(
            reasoning_graph_node, state, self.db,
            timeout=45, tag="reasoning_graph"
        )

        # ── GAP 3 FIX: Always generate outreach draft (never block on score) ─
        existing = self.db.query(OutreachMessage).filter(
            OutreachMessage.lead_id == state["lead_id"],
        ).first()
        if existing and existing.body:
            # Re-use existing draft (idempotency)
            state["outreach_subject"] = existing.subject
            state["outreach_body"]    = existing.body
        else:
            state = _run_with_timeout(
                outreach_agent_node, state, self.db,
                timeout=settings.OUTREACH_AGENT_TIMEOUT_S,
                tag="outreach_agent"
            )

        qualify_score = state.get("qualification_score") or 0.0
        log.info(
            "pipeline.outreach_drafted lead_id=%s score=%.2f qualified=%s",
            state["lead_id"], qualify_score,
            qualify_score >= settings.QUALIFY_THRESHOLD
        )

        # Save record
        state = _save_node(state, self.db)
        return state


# ── Recovery Jobs ─────────────────────────────────────────────────────────────

def recover_stuck_leads(db: Session) -> int:
    cutoff = datetime.utcnow() - timedelta(minutes=STUCK_TIMEOUT_MINUTES)
    stuck  = db.query(Lead).filter(
        Lead.status == "processing",
        Lead.created_at < cutoff,
    ).all()
    count = 0
    for lead in stuck:
        lead.status = "new"
        log.warning(
            "recovery.reset_stuck agent=recovery tenant_id=%s lead_id=%s company=%s",
            lead.tenant_id, lead.id, lead.company_name
        )
        count += 1
    if count:
        db.commit()
        log.info("recovery.stuck_reset count=%d", count)
    return count


def recover_failed_leads(db: Session, max_retries: int = 3) -> int:
    failed = db.query(Lead).filter(Lead.status == "failed").all()
    count  = 0
    for lead in failed:
        attempts = db.query(AgentRun).filter(
            AgentRun.lead_id    == lead.id,
            AgentRun.agent_name.in_([
                "orchestrator", "orchestrator_v3", f"orchestrator_{PIPELINE_VERSION}"
            ]),
        ).count()
        if attempts < max_retries:
            lead.status = "new"
            log.info(
                "recovery.retry_failed agent=recovery lead_id=%s attempts=%d",
                lead.id, attempts
            )
            count += 1
        else:
            log.warning(
                "recovery.max_retries_exceeded agent=recovery lead_id=%s attempts=%d",
                lead.id, attempts
            )
    if count:
        db.commit()
        log.info("recovery.failed_reset_done count=%d", count)
    return count
