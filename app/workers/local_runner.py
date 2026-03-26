"""
local_runner.py — Redis-free pipeline executor
================================================
Runs the full 3-stage lead pipeline directly in a Python thread,
with NO dependency on Celery or Redis.  Mirrors exactly what the
Celery chord in agent_tasks.py does:

  Stage 1  →  embed + ICP
  Stage 2  →  website_intel  ∥  decision_maker  (concurrent threads)
  Stage 3  →  fan-in → reasoning → outreach → save

Use this when Redis is unavailable (local dev, restricted environments).
"""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.core.database import SessionLocal
from app.models.lead import Lead
from app.agents.orchestrator import LeadOrchestrator
from app.agents.website_intel_agent import website_intel_agent_node
from app.agents.decision_maker_agent import decision_maker_agent_node

logger = logging.getLogger(__name__)


def _run_pipeline_sync(lead_id: int, tenant_id: int, tone: str = "professional") -> None:
    """
    Full 3-stage pipeline — runs synchronously inside a worker thread.
    Each stage gets its own DB session to avoid cross-thread session sharing.
    """
    logger.info(f"[LOCAL RUNNER] Starting pipeline for lead {lead_id} (tenant {tenant_id})")

    # ── Stage 1: Embed + ICP ──────────────────────────────────────────────────
    try:
        with SessionLocal() as db:
            lead = (
                db.query(Lead)
                .filter(Lead.id == lead_id, Lead.tenant_id == tenant_id)
                .first()
            )
            if not lead:
                logger.error(f"[LOCAL RUNNER] Lead {lead_id} not found — aborting.")
                return

            if lead.status in ("processing", "completed"):
                logger.info(f"[LOCAL RUNNER] Lead {lead_id} already {lead.status} — skipping.")
                return

            lead.status = "processing"
            db.commit()

            orchestrator = LeadOrchestrator(db)
            state = orchestrator.run_stage_1(lead, tone=tone)
            db.commit()

        if state.get("step_completed") == "skipped_duplicate":
            logger.info(f"[LOCAL RUNNER] Lead {lead_id} skipped (duplicate orchestration_id).")
            return

    except Exception as e:
        logger.exception(f"[LOCAL RUNNER] Stage 1 failed for lead {lead_id}: {e}")
        _mark_failed(lead_id)
        return

    # ── Stage 2: Parallel website intel + decision maker ─────────────────────
    parallel_results = []
    try:
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"lead-{lead_id}")
        try:
            futures = {
                pool.submit(_run_website_intel, state): "website_intel",
                pool.submit(_run_decision_maker, state): "decision_maker",
            }
            for future in as_completed(futures, timeout=240):
                agent_name = futures[future]
                try:
                    result = future.result()
                    parallel_results.append(result)
                    logger.info(f"[LOCAL RUNNER] {agent_name} completed for lead {lead_id}")
                except Exception as e:
                    logger.warning(f"[LOCAL RUNNER] {agent_name} error for lead {lead_id}: {e}")
                    state.setdefault("errors", []).append(f"{agent_name}: {e}")
                    parallel_results.append(state)  # pass partial state forward
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    except Exception as e:
        logger.exception(f"[LOCAL RUNNER] Stage 2 parallel execution failed for lead {lead_id}: {e}")
        _mark_failed(lead_id)
        return

    # ── Stage 3: Fan-in → Reasoning → Outreach → Save ────────────────────────
    try:
        with SessionLocal() as db:
            lead = db.query(Lead).filter(Lead.id == lead_id).first()
            if not lead:
                logger.error(f"[LOCAL RUNNER] Lead {lead_id} vanished before stage 3.")
                return

            orchestrator = LeadOrchestrator(db)
            orchestrator.run_stage_3_fan_in(state, parallel_results)

            lead.status = "completed"
            db.commit()

        logger.info(f"[LOCAL RUNNER] Pipeline complete for lead {lead_id} ✓")

    except Exception as e:
        logger.exception(f"[LOCAL RUNNER] Stage 3 failed for lead {lead_id}: {e}")
        _mark_failed(lead_id)


def _run_website_intel(state):
    with SessionLocal() as db:
        return website_intel_agent_node(state, db)


def _run_decision_maker(state):
    with SessionLocal() as db:
        return decision_maker_agent_node(state, db)


def _mark_failed(lead_id: int) -> None:
    try:
        with SessionLocal() as db:
            lead = db.query(Lead).filter(Lead.id == lead_id).first()
            if lead:
                lead.status = "failed"
                db.commit()
    except Exception:
        pass  # best-effort


# ── Public API ────────────────────────────────────────────────────────────────

def run_pipeline_in_background(lead_id: int, tenant_id: int, tone: str = "professional") -> None:
    """
    Fire-and-forget: spawns a daemon thread to run the full pipeline.
    Returns immediately — FastAPI response is not blocked.
    """
    t = threading.Thread(
        target=_run_pipeline_sync,
        args=(lead_id, tenant_id, tone),
        name=f"pipeline-lead-{lead_id}",
        daemon=True,
    )
    t.start()
    logger.info(f"[LOCAL RUNNER] Thread {t.name} launched for lead {lead_id}")
