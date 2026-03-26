import logging
from typing import Dict, Any
from celery.exceptions import SoftTimeLimitExceeded
from celery import chord, group
from sqlalchemy.exc import OperationalError

from app.workers.celery_app import celery_app
from app.workers.task_base import BaseAgentTask  # ✅ USE CORRECT BASE
from app.core.database import SessionLocal
from app.models.lead import Lead
from app.agents.orchestrator import LeadOrchestrator
from app.workers.webhooks import dispatch_webhook

logger = logging.getLogger(__name__)


def log_task_event(task_name: str, lead_id: int, tenant_id: int, status: str, extra_data: dict = None):
    extra = {
        "tenant_id": tenant_id,
        "lead_id": lead_id,
        "task": task_name,
        "lifecycle": status,
    }
    if extra_data:
        extra.update(extra_data)

    logger.info(f"[{status.upper()}] {task_name} | Lead: {lead_id}", extra=extra)


# Retry Strategy
retry_options = {
    "max_retries": 3,
    "interval_start": 2,
    "interval_step": 2,
    "interval_max": 30,
}


@celery_app.task(
    bind=True,
    base=BaseAgentTask,
    retry_backoff=True,
    retry_kwargs=retry_options,
)
def run_lead_pipeline(self, lead_id: int, tenant_id: int, tone: str = "professional") -> Dict[str, Any]:
    """
    Production-grade Celery task with:
    - Row-level locking
    - Idempotency protection
    - Safe retry handling
    - Proper state transitions
    """

    log_task_event("LeadPipelineWorker", lead_id, tenant_id, "start")

    with SessionLocal() as db:
        try:
            # 🔒 ATOMIC ROW LOCK (Prevents duplicate execution)
            lead = (
                db.query(Lead)
                .with_for_update(nowait=True)
                .filter(
                    Lead.id == lead_id,
                    Lead.tenant_id == tenant_id,
                )
                .first()
            )

        except OperationalError:
            # Another worker holds the lock → duplicate execution
            logger.warning(f"Duplicate execution prevented for lead {lead_id}")
            return {"status": "skipped", "reason": "Row locked by another worker"}

        if not lead:
            log_task_event("LeadPipelineWorker", lead_id, tenant_id, "aborted", {"reason": "lead_not_found"})
            return {"status": "error", "error": "Lead not found"}

        # 🛑 Strict idempotency guard
        if lead.status in ["processing", "completed"]:
            log_task_event(
                "LeadPipelineWorker",
                lead_id,
                tenant_id,
                "skipped",
                {"reason": f"already_{lead.status}"},
            )
            return {"status": "skipped", "reason": f"Already {lead.status}"}

        # Move to processing state atomically
        lead.status = "processing"
        db.commit()

        try:
            orchestrator = LeadOrchestrator(db)
            # Phase 1: Embed + ICP
            state = orchestrator.run_stage_1(lead, tone=tone)
            db.commit()

            # Skip if idempotent duplicate
            if state.get("step_completed") == "skipped_duplicate":
                return {"status": "skipped", "reason": "duplicate_orchestration_id"}

            # Phase 2: Parallel Dispatch (Celery Group) -> Phase 3 (Chord Callback)
            stage2_group = group([
                run_website_intel.s(state),
                run_decision_maker.s(state)
            ])
            stage3_callback = run_stage_3.s(base_state=state, tone=tone)

            chord(stage2_group)(stage3_callback)

            log_task_event("LeadPipelineWorker", lead_id, tenant_id, "dispatched_swarm")
            return {
                "status": "dispatched",
                "lead_id": lead_id,
                "orchestration_id": state.get("orchestration_id"),
            }

        except SoftTimeLimitExceeded:
            logger.warning(f"Soft time limit exceeded for lead {lead_id}")
            lead.status = "failed"
            db.commit()
            return {"status": "error", "error": "Soft timeout exceeded"}

        except Exception as e:
            logger.exception(f"Unhandled exception in pipeline setup for lead {lead_id}: {e}")
            lead.status = "failed"
            db.commit()
            raise self.retry(exc=e)


@celery_app.task(bind=True, base=BaseAgentTask, max_retries=2)
def run_website_intel(self, state: Dict[str, Any]) -> Dict[str, Any]:
    try:
        with SessionLocal() as db:
            from app.agents.website_intel_agent import website_intel_agent_node
            return website_intel_agent_node(state, db)
    except Exception as e:
        logger.exception("Website Intel Agent Celery Task Failed")
        state.setdefault("errors", []).append(f"website_intel: {e}")
        return state


@celery_app.task(bind=True, base=BaseAgentTask, max_retries=2)
def run_decision_maker(self, state: Dict[str, Any]) -> Dict[str, Any]:
    try:
        with SessionLocal() as db:
            from app.agents.decision_maker_agent import decision_maker_agent_node
            return decision_maker_agent_node(state, db)
    except Exception as e:
        logger.exception("Decision Maker Agent Celery Task Failed")
        state.setdefault("errors", []).append(f"decision_maker: {e}")
        return state


@celery_app.task(bind=True, base=BaseAgentTask, max_retries=1)
def run_stage_3(self, parallel_results: list[Dict[str, Any]], base_state: Dict[str, Any], tone: str) -> Dict[str, Any]:
    lead_id = base_state["lead_id"]
    tenant_id = base_state["tenant_id"]

    with SessionLocal() as db:
        lead = db.query(Lead).filter(Lead.id == lead_id).first()
        if not lead:
            logger.error(f"Lead {lead_id} perfectly vanished before stage 3.")
            return {"status": "error", "error": "lead_vanished"}

        try:
            orchestrator = LeadOrchestrator(db)
            final_state = orchestrator.run_stage_3_fan_in(base_state, parallel_results)

            lead.status = "completed"
            db.commit()

            result = {
                "status": "success",
                "lead_id": lead_id,
                "orchestration_id": final_state.get("orchestration_id"),
                "similarity_score": final_state.get("similarity_score"),
                "semantic_relevance_score": final_state.get("semantic_relevance_score"),
                "qualification_score": final_state.get("qualification_score"),
                "intent_score": final_state.get("intent_score"),
                "scorecard": final_state.get("qualification_scorecard"),
                "outreach_generated": bool(final_state.get("outreach_subject")),
                "errors": final_state.get("errors", []),
            }

            log_task_event("LeadPipelineWorker", lead_id, tenant_id, "swarm_complete")
            
            # Dispatch Webhook Event (Async)
            dispatch_webhook.delay(
                tenant_id=tenant_id,
                event_name="lead.enriched",
                payload={
                    "lead_id": lead_id,
                    "qualification_score": final_state.get("qualification_score"),
                    "intent_score": final_state.get("intent_score"),
                    "status": "completed"
                }
            )
            
            return result

        except Exception as e:
            logger.exception(f"Stage 3 fan-in failed for {lead_id}: {e}")
            lead.status = "failed"
            db.commit()
            raise self.retry(exc=e)