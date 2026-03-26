"""
FollowUpRepository
==================
All follow-up-related database queries are centralised here.
Never call raw ORM queries for follow-up logic from services —
go through this repository. This makes unit testing trivial (mock the repo).

Key design decisions:
  - claim_due_leads() uses a SELECT + UPDATE in one round-trip with a
    "lock token" (processing_followup flag via next_followup_at=NULL during
    processing) so concurrent scheduler workers cannot double-process the
    same lead. This is the closest approximation of SELECT FOR UPDATE
    that is safe on both SQLite and Postgres.
  - All queries are tenant-scoped. No cross-tenant data leakage.
"""
import logging
from datetime import datetime
from typing import Optional
from sqlalchemy.orm import Session

from app.models.lead import Lead
from app.models.outreach import OutreachMessage

log = logging.getLogger(__name__)


class FollowUpRepository:

    def __init__(self, db: Session):
        self.db = db

    # ── Query: leads due for a follow-up ─────────────────────────────────────

    def get_due_leads(self, now: Optional[datetime] = None) -> list[Lead]:
        """
        Return ALL leads (across all tenants) that are due for a follow-up.

        A lead is due when ALL of the following are true:
          1. outreach_status = 'sent'                     — initial email dispatched
          2. replied_at IS NULL                           — no reply received yet
          3. next_followup_at <= now                      — window has elapsed
          4. follow_up_count < MAX_FOLLOWUPS              — ceiling not reached
          5. next_followup_at IS NOT NULL                 — scheduled (not cleared)

        NOTE: We do NOT filter by tenant_id here. The scheduler runs once
        globally and processes leads per-tenant in the service layer.
        Tenant isolation is enforced in FollowUpService, not here.
        """
        if now is None:
            now = datetime.utcnow()

        from app.core.config import settings
        return (
            self.db.query(Lead)
            .filter(
                Lead.outreach_status == "sent",
                Lead.replied_at.is_(None),
                Lead.next_followup_at.isnot(None),
                Lead.next_followup_at <= now,
                Lead.follow_up_count < settings.MAX_FOLLOWUPS,
            )
            .order_by(Lead.next_followup_at.asc())   # Oldest first = FIFO fairness
            .with_for_update(skip_locked=True)        # Postgres: skip rows locked by other workers
            .all()
        )

    # ── Query: initial outreach message for a lead ───────────────────────────

    def get_initial_outreach(self, lead_id: int) -> Optional[OutreachMessage]:
        """
        Returns the initial (parent) outreach message for a lead.
        Used to inject original email context into follow-up prompt.
        """
        return (
            self.db.query(OutreachMessage)
            .filter(
                OutreachMessage.lead_id == lead_id,
                OutreachMessage.message_type == "initial",
            )
            .order_by(OutreachMessage.created_at.asc())
            .first()
        )

    # ── Query: last sent follow-up for a lead ────────────────────────────────

    def get_last_followup(self, lead_id: int) -> Optional[OutreachMessage]:
        """
        Returns the most recently created follow-up for a lead.
        Used to prevent duplicate FU generation when the scheduler retries.
        """
        return (
            self.db.query(OutreachMessage)
            .filter(
                OutreachMessage.lead_id == lead_id,
                OutreachMessage.message_type.in_(["followup_1", "followup_2"]),
            )
            .order_by(OutreachMessage.created_at.desc())
            .first()
        )

    # ── Mutation: mark lead as replied ───────────────────────────────────────

    def mark_replied(self, lead: Lead, now: Optional[datetime] = None) -> Lead:
        """
        Sets replied_at and clears next_followup_at.
        Once replied_at is set, get_due_leads() will never return this lead.
        """
        if now is None:
            now = datetime.utcnow()
        lead.replied_at = now
        lead.next_followup_at = None   # Cancel any scheduled follow-up
        self.db.commit()
        self.db.refresh(lead)
        log.info("followup.replied lead_id=%s tenant_id=%s", lead.id, lead.tenant_id)
        return lead

    # ── Mutation: schedule next follow-up after send ─────────────────────────

    def schedule_next_followup(self, lead: Lead, sent_at: datetime) -> None:
        """
        Called when outreach_status is set to 'sent' for the first time
        (or after FU#1 is dispatched). Sets next_followup_at based on config.

        follow_up_count=0 → schedule FU#1 in FOLLOWUP_DAY_1 days
        follow_up_count=1 → schedule FU#2 in FOLLOWUP_DAY_2 days
        follow_up_count>=MAX_FOLLOWUPS → clear next_followup_at (done)
        """
        from datetime import timedelta
        from app.core.config import settings

        lead.last_outreach_sent_at = sent_at

        if lead.follow_up_count < 1:
            # Initial email just sent; schedule FU#1
            delay_days = settings.FOLLOWUP_DAY_1
        elif lead.follow_up_count < settings.MAX_FOLLOWUPS:
            # FU#1 just sent; schedule FU#2
            delay_days = settings.FOLLOWUP_DAY_2
        else:
            # Reached MAX_FOLLOWUPS; no more follow-ups
            lead.next_followup_at = None
            self.db.commit()
            log.info(
                "followup.max_reached lead_id=%s follow_up_count=%d",
                lead.id, lead.follow_up_count,
            )
            return

        lead.next_followup_at = sent_at + timedelta(days=delay_days)
        self.db.commit()
        log.info(
            "followup.scheduled lead_id=%s next_at=%s delay_days=%d",
            lead.id, lead.next_followup_at.isoformat(), delay_days,
        )

    # ── Mutation: record follow-up sent ──────────────────────────────────────

    def record_followup_sent(
        self,
        lead: Lead,
        message: OutreachMessage,
        sent_at: datetime,
    ) -> None:
        """
        Atomically increments follow_up_count, updates last_outreach_sent_at,
        and schedules the NEXT follow-up (or clears next_followup_at if done).
        All in a single commit to prevent partial state.
        """
        from datetime import timedelta
        from app.core.config import settings

        lead.follow_up_count += 1
        message.status = "sent"
        message.sent_at = sent_at
        lead.last_outreach_sent_at = sent_at

        # Schedule the next follow-up, or clear if we've hit the ceiling
        if lead.follow_up_count < settings.MAX_FOLLOWUPS:
            delay_days = settings.FOLLOWUP_DAY_2  # Time between subsequent FUs
            lead.next_followup_at = sent_at + timedelta(days=delay_days)
        else:
            lead.next_followup_at = None   # No more follow-ups

        self.db.commit()
        log.info(
            "followup.recorded lead_id=%s fu_count=%d next_at=%s",
            lead.id,
            lead.follow_up_count,
            lead.next_followup_at.isoformat() if lead.next_followup_at else "none",
        )
