"""
Lead API — v3 (Follow-up Automation)
======================================
New in v3:
  1. POST /leads/{id}/mark-replied — stops all future follow-ups
  2. POST /leads/{id}/mark-sent    — records outreach sent + schedules first FU window
  3. GET  /leads/{id}/followup-status — dashboard summary for follow-up state
"""
import asyncio
import hashlib
import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import Optional, List

from app.db.session import get_db
from app.core.database import SessionLocal
from app.core.resilience import pipeline_gate
from app.models.lead import Lead
from app.models.outreach import OutreachMessage
from app.schemas.lead import LeadCreate, LeadResponse
from app.schemas.outreach import OutreachResponse
from app.agents.orchestrator import LeadOrchestrator
from app.services.scraper.lead_scraper import LeadScraperService
from app.repositories.followup_repository import FollowUpRepository

log = logging.getLogger(__name__)
router = APIRouter(prefix="/leads", tags=["Leads"])


from app.workers.agent_tasks import run_lead_pipeline
from app.workers.local_runner import run_pipeline_in_background
from celery.result import AsyncResult
from app.workers.celery_app import celery_app


@router.post("", response_model=LeadResponse)
async def create_lead(lead_data: LeadCreate, db: Session = Depends(get_db)):
    """
    Create lead, commit to DB, immediately return.
    Pipeline fires in background with bounded concurrency.
    """
    if not lead_data.company_name.strip():
        raise HTTPException(status_code=422, detail="company_name is required")

    # Idempotency check: prevent duplicate lead creation
    idempotency_key = hashlib.sha256(
        f"{lead_data.tenant_id}:{lead_data.company_name.strip().lower()}:"
        f"{(lead_data.website or '').strip().lower()}".encode()
    ).hexdigest()

    existing = db.query(Lead).filter(
        Lead.tenant_id == lead_data.tenant_id,
        Lead.company_name == lead_data.company_name.strip(),
    ).first()
    if existing:
        return existing  # return existing instead of creating duplicate

    new_lead = Lead(
        company_name  = lead_data.company_name.strip(),
        website       = (lead_data.website       or "").strip() or None,
        contact_email = (lead_data.contact_email or "").strip() or None,
        linkedin_url  = (lead_data.linkedin_url  or "").strip() or None,
        industry      = (lead_data.industry      or "").strip() or None,
        description   = (lead_data.description   or "").strip() or None,
        tenant_id     = lead_data.tenant_id,
        campaign_id   = lead_data.campaign_id,    # GAP 4 FIX
        status        = "queued",                  # GAP 2 FIX: correct initial status
    )
    db.add(new_lead)
    db.commit()
    db.refresh(new_lead)

    lead_id   = new_lead.id
    tenant_id = new_lead.tenant_id

    # Try Celery first; fall back to a local thread if Redis is unavailable.
    try:
        task = run_lead_pipeline.apply_async(
            args=[lead_id, tenant_id, "professional"],
            queue="orchestrator_queue",
            ignore_result=True,
        )
        log.info(f"[Celery] Enqueued pipeline for lead {lead_id} (Job: {task.id})")
    except Exception as celery_err:
        log.warning(
            f"[Celery] Broker unavailable ({celery_err}). "
            f"Falling back to local thread runner for lead {lead_id}."
        )
        run_pipeline_in_background(lead_id, tenant_id, "professional")

    return new_lead


@router.get("", response_model=List[LeadResponse])
def get_leads(
    tenant_id: int,
    status:    Optional[str] = None,
    limit:     int = 50,
    offset:    int = 0,
    db: Session = Depends(get_db),
):
    """Paginated lead list filtered by tenant. Max 500 per page."""
    q = db.query(Lead).filter(Lead.tenant_id == tenant_id)
    if status:
        q = q.filter(Lead.status == status)
    return q.order_by(Lead.created_at.desc()).offset(offset).limit(min(limit, 500)).all()


@router.get("/{lead_id}", response_model=LeadResponse)
def get_lead(lead_id: int, db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return lead


@router.delete("/{lead_id}")
def delete_lead(lead_id: int, db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    db.delete(lead)
    db.commit()
    return {"message": "Lead deleted"}


@router.get("/{lead_id}/intelligence")
def get_lead_intelligence(lead_id: int, db: Session = Depends(get_db)):
    """Retrieve the latest AgentRun output for a lead."""
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    from app.models.agent_run import AgentRun
    run = db.query(AgentRun).filter(
        AgentRun.lead_id == lead_id,
    ).order_by(AgentRun.created_at.desc()).first()
    
    if not run:
        # Return 200 OK with null instead of 404 to avoid red console errors in the browser.
        return None
        
    return run.output_data


@router.post("/{lead_id}/scrape")
async def scrape_lead_website(lead_id: int, db: Session = Depends(get_db)):
    """Playwright MCP: scrape lead website and update scraped_content."""
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    if not lead.website:
        raise HTTPException(status_code=400, detail="Lead has no website URL")

    try:
        # 60-second timeout at the API level to allow for browser launch and fallbacks
        result = await asyncio.wait_for(
            LeadScraperService(db).scrape_lead_website(lead),
            timeout=60.0,
        )
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=504,
            detail="Scrape timed out after 60 seconds"
        )
    except Exception as e:
        log.exception(f"Unhandled error in /leads/{{lead_id}}/scrape: {e}")
        raise HTTPException(status_code=500, detail=f"Scrape failed: {e}")

    return {
        "lead_id":         lead_id,
        "url":             result.url,
        "title":           result.page_title,
        "status":          result.status,
        "chars_extracted": len(result.extracted_text or ""),
        "scraped_text":    result.extracted_text or "",
        "preview":         (result.extracted_text or "")[:400],
        "error":           result.error_message,
    }


@router.post("/{lead_id}/process")
async def enqueue_lead_pipeline(
    lead_id: int,
    tone:    str = "professional",
    db: Session = Depends(get_db),
):
    """Enqueue the pipeline execution into Celery background worker."""
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
        
    lead.status = "queued"  # Reset to queued so pipeline transitions correctly
    db.commit()

    # Try Celery first; fall back to local thread runner if Redis is unavailable.
    try:
        task = run_lead_pipeline.apply_async(
            args=[lead.id, lead.tenant_id, tone],
            queue="orchestrator_queue",
            ignore_result=True,
        )
        log.info(f"[Celery] Enqueued pipeline for lead {lead.id} (Job: {task.id})")
        return {
            "status": "queued",
            "job_id": task.id,
            "lead_id": lead.id,
            "runner": "celery",
        }
    except Exception as celery_err:
        log.warning(
            f"[Celery] Broker unavailable ({celery_err}). "
            f"Falling back to local thread runner for lead {lead.id}."
        )
        run_pipeline_in_background(lead.id, lead.tenant_id, tone)
        return {
            "status": "queued",
            "job_id": None,
            "lead_id": lead.id,
            "runner": "local_thread",
        }


@router.get("/jobs/{job_id}")
async def get_job_status(job_id: str):
    """Poll the status of an asynchronous Agent pipeline job."""
    task_result = AsyncResult(job_id, app=celery_app)
    
    if task_result.state == 'PENDING':
        return {"job_id": job_id, "status": "pending"}
    elif task_result.state != 'FAILURE':
        return {
            "job_id": job_id,
            "status": task_result.state.lower(),
            "result": task_result.result,
        }
    else:
        return {
            "job_id": job_id,
            "status": "failed",
            "error": str(task_result.info)
        }


@router.get("/{lead_id}/outreach", response_model=List[OutreachResponse])
def get_lead_outreach(lead_id: int, db: Session = Depends(get_db)):
    return db.query(OutreachMessage).filter(
        OutreachMessage.lead_id == lead_id
    ).order_by(OutreachMessage.created_at.asc()).all()


# ── Follow-up endpoints ───────────────────────────────────────────────────────

@router.post("/{lead_id}/mark-replied")
def mark_lead_replied(lead_id: int, db: Session = Depends(get_db)):
    """
    Record that a lead has replied to the outreach email.

    Effects:
      - Sets lead.replied_at = now (UTC)
      - Clears lead.next_followup_at (cancels any pending follow-up)
      - Idempotent: calling this multiple times is safe

    The follow-up scheduler checks replied_at IS NULL before processing;
    once set here, this lead will NEVER receive another follow-up.
    """
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    if lead.replied_at is not None:
        # Already marked — idempotent success
        return {
            "lead_id":    lead_id,
            "replied_at": lead.replied_at.isoformat(),
            "message":    "Lead was already marked as replied (idempotent)",
        }

    repo = FollowUpRepository(db)
    lead = repo.mark_replied(lead)

    log.info("api.mark_replied lead_id=%s tenant_id=%s", lead_id, lead.tenant_id)
    return {
        "lead_id":            lead_id,
        "replied_at":         lead.replied_at.isoformat(),
        "next_followup_at":   None,
        "follow_up_sequence": "stopped",
        "message":            "Lead marked as replied. No further follow-ups will be sent.",
    }


@router.post("/{lead_id}/mark-sent")
def mark_outreach_sent(
    lead_id: int,
    outreach_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    """
    Record that the initial outreach email has been sent.

    Effects:
      - Sets lead.outreach_status = 'sent'
      - Sets lead.last_outreach_sent_at = now (UTC)
      - Schedules the first follow-up window: next_followup_at = now + FOLLOWUP_DAY_1 days
      - Optionally marks the specific outreach_message as sent (if outreach_id given)
      - Tags the outreach message with message_type = 'initial' if not already set

    This endpoint must be called by your email dispatch system (Sendgrid webhook,
    SMTP callback, etc.) after the email physically leaves the queue.
    """
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    if lead.replied_at is not None:
        raise HTTPException(
            status_code=409,
            detail="Lead has already replied. Cannot transition to 'sent'.",
        )

    now = datetime.utcnow()
    lead.outreach_status = "sent"

    # Optionally mark the specific outreach message as sent
    if outreach_id:
        msg = db.query(OutreachMessage).filter(
            OutreachMessage.id == outreach_id,
            OutreachMessage.lead_id == lead_id,
        ).first()
        if msg:
            msg.status = "sent"
            msg.sent_at = now
            if msg.message_type != "initial":
                msg.message_type = "initial"  # Ensure correct tagging
    else:
        # Mark the most recent draft outreach as sent
        msg = (
            db.query(OutreachMessage)
            .filter(
                OutreachMessage.lead_id == lead_id,
                OutreachMessage.message_type == "initial",
            )
            .order_by(OutreachMessage.created_at.desc())
            .first()
        )
        if msg:
            msg.status = "sent"
            msg.sent_at = now

    # Schedule the first follow-up window
    repo = FollowUpRepository(db)
    repo.schedule_next_followup(lead=lead, sent_at=now)

    log.info(
        "api.mark_sent lead_id=%s tenant_id=%s next_followup=%s",
        lead_id, lead.tenant_id,
        lead.next_followup_at.isoformat() if lead.next_followup_at else "none",
    )
    return {
        "lead_id":          lead_id,
        "outreach_status":  "sent",
        "sent_at":          now.isoformat(),
        "next_followup_at": lead.next_followup_at.isoformat() if lead.next_followup_at else None,
        "message":          "Outreach marked as sent. Follow-up sequence armed.",
    }


@router.get("/{lead_id}/followup-status")
def get_followup_status(lead_id: int, db: Session = Depends(get_db)):
    """
    Dashboard indicator: full follow-up chain status for a lead.

    Returns:
      - Current stage (awaiting_reply, followup_1_sent, etc.)
      - All outreach messages in the chain (initial + follow-ups)
      - Next follow-up scheduled time (or null if none)
      - Reply timestamp (or null)
    """
    lead = db.query(Lead).filter(Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    messages = (
        db.query(OutreachMessage)
        .filter(OutreachMessage.lead_id == lead_id)
        .order_by(OutreachMessage.created_at.asc())
        .all()
    )

    # Compute stage
    if lead.replied_at:
        stage = "replied"
    elif lead.outreach_status != "sent":
        stage = "not_sent"
    elif lead.follow_up_count == 0:
        stage = "awaiting_reply"
    elif lead.follow_up_count == 1:
        stage = "followup_1_sent"
    elif lead.follow_up_count >= 2 and lead.next_followup_at is None:
        stage = "sequence_complete"
    else:
        stage = "followup_2_sent"

    return {
        "lead_id":        lead_id,
        "company_name":   lead.company_name,
        "outreach_status": lead.outreach_status,
        "follow_up_count": lead.follow_up_count,
        "stage":           stage,
        "last_outreach_sent_at": (
            lead.last_outreach_sent_at.isoformat()
            if lead.last_outreach_sent_at else None
        ),
        "next_followup_at": (
            lead.next_followup_at.isoformat()
            if lead.next_followup_at else None
        ),
        "replied_at": (
            lead.replied_at.isoformat() if lead.replied_at else None
        ),
        "messages": [
            {
                "id":           m.id,
                "message_type": m.message_type,
                "subject":      m.subject,
                "status":       m.status,
                "sent_at":      m.sent_at.isoformat() if m.sent_at else None,
                "created_at":   m.created_at.isoformat(),
            }
            for m in messages
        ],
    }

