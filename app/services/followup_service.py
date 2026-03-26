"""
FollowUpService
===============
Core business logic for generating and scheduling follow-up emails.

Architecture:
  - Called exclusively by FollowUpScheduler (never from API threads)
  - Generates follow-ups using the existing call_llm() client
  - Respects per-tenant circuit breakers
  - Respects pipeline semaphore (via asyncio.to_thread wrapping in scheduler)
  - Tracks token usage identically to the main outreach pipeline
  - Idempotent: safe to call multiple times for the same lead/follow-up count

Idempotency contract:
  Before generating a new follow-up, we check whether an OutreachMessage with
  the correct message_type ALREADY EXISTS (and is in "draft" or "sent" state).
  If it does, we skip generation and go straight to record_followup_sent().
  This ensures that if the scheduler crashes mid-run, the next sweep picks up
  cleanly without creating duplicate messages.

Upgrade path to Celery:
  Replace FollowUpScheduler with a Celery beat task that calls
  followup_service.process_lead(lead_id) as a Celery task. The FollowUpService
  itself needs zero changes — it has no scheduler coupling.
"""
import logging
from datetime import datetime
from typing import Optional
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.resilience import tenant_circuit
from app.models.lead import Lead
from app.models.outreach import OutreachMessage
from app.repositories.followup_repository import FollowUpRepository
from app.services.llm_client import call_llm, LLMCircuitOpen, LLMOverloaded, LLMError

log = logging.getLogger(__name__)

# Mapping: follow_up_count BEFORE this call → message_type to create
_FOLLOWUP_TYPE_MAP: dict[int, str] = {
    0: "followup_1",   # 0 follow-ups sent so far → this will be FU#1
    1: "followup_2",   # 1 follow-up sent so far  → this will be FU#2
}

_GENTLE_NUDGE_SYSTEM = (
    "You are a world-class B2B sales professional. "
    "Write follow-up emails that are short (3–4 sentences max), "
    "warm but not pushy, and clearly reference the prior email. "
    "Never repeat the same content as the original email verbatim."
)


class FollowUpService:
    """
    Generates and persists follow-up emails for a single lead.
    One instance per scheduler run (stateless across leads).
    """

    def __init__(self, db: Session):
        self.db = db
        self.repo = FollowUpRepository(db)

    def process_lead(self, lead: Lead) -> bool:
        """
        Generate the next follow-up email for this lead.

        Returns True  = follow-up successfully created (or already existed).
        Returns False = follow-up skipped (circuit open, LLM overloaded, etc.)

        This method is synchronous and safe to call from asyncio.to_thread().
        """
        tenant_id = lead.tenant_id
        lead_id   = lead.id

        log.info(
            "followup.process_start lead_id=%s tenant_id=%s fu_count=%d",
            lead_id, tenant_id, lead.follow_up_count,
        )

        # ── Guard 1: Replied-at check (race condition safety) ────────────────
        # Re-read the lead from DB to catch any reply recorded between the
        # scheduler's initial SELECT and this function executing.
        db_lead = self.db.query(Lead).filter(Lead.id == lead_id).first()
        if not db_lead:
            log.warning("followup.lead_deleted lead_id=%s", lead_id)
            return False

        if db_lead.replied_at is not None:
            log.info("followup.skip lead_id=%s reason=replied_at_set", lead_id)
            db_lead.next_followup_at = None  # Clean up dangling schedule
            self.db.commit()
            return False

        if db_lead.follow_up_count >= settings.MAX_FOLLOWUPS:
            log.info(
                "followup.skip lead_id=%s reason=max_followups_reached count=%d",
                lead_id, db_lead.follow_up_count,
            )
            db_lead.next_followup_at = None
            self.db.commit()
            return False

        # ── Guard 2: Per-tenant circuit breaker ──────────────────────────────
        if tenant_circuit.is_open(tenant_id):
            log.warning(
                "followup.skip lead_id=%s tenant_id=%s reason=circuit_open",
                lead_id, tenant_id,
            )
            return False   # Scheduler will retry on next sweep

        # ── Guard 3: Idempotency check ───────────────────────────────────────
        # Determine which FU type we NEED to create
        fu_type = _FOLLOWUP_TYPE_MAP.get(db_lead.follow_up_count)
        if fu_type is None:
            log.warning(
                "followup.unknown_state lead_id=%s fu_count=%d",
                lead_id, db_lead.follow_up_count,
            )
            return False

        existing_fu = (
            self.db.query(OutreachMessage)
            .filter(
                OutreachMessage.lead_id == lead_id,
                OutreachMessage.message_type == fu_type,
            )
            .first()
        )

        if existing_fu:
            # Follow-up already generated (scheduler crashed after generation
            # but before record_followup_sent() was called). Skip LLM, go
            # straight to recording so the count is updated.
            log.info(
                "followup.idempotent_skip lead_id=%s fu_type=%s existing_id=%s",
                lead_id, fu_type, existing_fu.id,
            )
            self._record_and_advance(db_lead, existing_fu)
            return True

        # ── Core: Generate the follow-up email via LLM ───────────────────────
        initial_msg = self.repo.get_initial_outreach(lead_id)
        try:
            subject, body = self._generate_followup(
                lead=db_lead,
                fu_type=fu_type,
                initial_msg=initial_msg,
            )
        except LLMCircuitOpen:
            log.warning(
                "followup.circuit_open lead_id=%s tenant_id=%s — retry next sweep",
                lead_id, tenant_id,
            )
            return False
        except LLMOverloaded:
            log.warning(
                "followup.llm_overloaded lead_id=%s — retry next sweep", lead_id,
            )
            return False
        except LLMError as e:
            log.error("followup.llm_error lead_id=%s err=%s", lead_id, e, exc_info=True)
            # Use a safe fallback subject/body so the scheduler doesn't get stuck
            subject, body = self._fallback_followup(db_lead, fu_type, initial_msg)

        # ── Persist the new follow-up message ────────────────────────────────
        parent_id = initial_msg.id if initial_msg else None
        new_msg = OutreachMessage(
            tenant_id         = tenant_id,
            lead_id           = lead_id,
            subject           = subject,
            body              = body,
            tone              = "follow_up",
            status            = "draft",        # Caller sets to 'sent' in record step
            message_type      = fu_type,
            parent_message_id = parent_id,
        )
        self.db.add(new_msg)
        self.db.flush()   # Populate new_msg.id without full commit

        self._record_and_advance(db_lead, new_msg)
        log.info(
            "followup.generated lead_id=%s fu_type=%s outreach_msg_id=%s",
            lead_id, fu_type, new_msg.id,
        )
        return True

    # ── LLM generation ───────────────────────────────────────────────────────

    def _generate_followup(
        self,
        lead: Lead,
        fu_type: str,
        initial_msg: Optional[OutreachMessage],
    ) -> tuple[str, str]:
        """
        Build a contextual follow-up prompt and call the LLM.
        Short outputs (max_tokens=350) to enforce brevity.
        """
        fu_number = 1 if fu_type == "followup_1" else 2

        original_subject = initial_msg.subject if initial_msg else "(unknown)"
        original_body_excerpt = (
            (initial_msg.body or "")[:500] if initial_msg else "Not available"
        )
        scraped_excerpt = (lead.scraped_content or "")[:800]

        prompt = f"""
You are following up on a cold outreach email you sent to {lead.company_name}.

ORIGINAL EMAIL YOU SENT (Follow-up #{fu_number}):
Subject: {original_subject}
Body (excerpt):
{original_body_excerpt}

COMPANY CONTEXT:
- Company: {lead.company_name}
- Industry: {lead.industry or 'N/A'}
- Description: {lead.description or 'N/A'}
- Website content (excerpt): {scraped_excerpt if scraped_excerpt else 'Not available'}

FOLLOW-UP RULES:
- Do NOT repeat the original email content verbatim
- Be shorter than the original (2–3 sentences max for the body)
- Reference that you sent a previous email ("Following up on my note last week...")
- Include ONE specific insight from their company/website to show you did your homework
- Use a gentle nudge tone: curious, not desperate
- CTA: offer a specific time slot or ask a yes/no question
- If this is Follow-up #{fu_number} (and {fu_number} == 2), be even briefer and add a "no worries if not" closing

Respond in exactly this format:
SUBJECT: Re: {original_subject}
BODY:
[follow-up body here]
"""
        raw = call_llm(
            prompt      = prompt,
            system      = _GENTLE_NUDGE_SYSTEM,
            max_tokens  = 350,
            temperature = 0.6,
            agent_name  = f"followup_{fu_number}",
            tenant_id   = lead.tenant_id,
            lead_id     = lead.id,
            db          = self.db,
        )
        return self._parse_followup(raw, initial_msg)

    @staticmethod
    def _parse_followup(
        raw: str,
        initial_msg: Optional[OutreachMessage],
    ) -> tuple[str, str]:
        """Parse SUBJECT:/BODY: format. Mirrors outreach_agent._parse_outreach()."""
        lines     = raw.strip().splitlines()
        subject   = ""
        body_lines: list[str] = []
        in_body   = False

        for line in lines:
            upper = line.upper().strip()
            if upper.startswith("SUBJECT:"):
                subject = line.split(":", 1)[1].strip()
            elif upper == "BODY:":
                in_body = True
            elif in_body:
                body_lines.append(line)

        original_subject = initial_msg.subject if initial_msg else "our previous email"
        if not subject:
            subject = f"Re: {original_subject}"

        body = "\n".join(body_lines).strip() or raw
        return subject, body

    @staticmethod
    def _fallback_followup(
        lead: Lead,
        fu_type: str,
        initial_msg: Optional[OutreachMessage],
    ) -> tuple[str, str]:
        """Safe fallback used when LLM fails entirely."""
        original_subject = initial_msg.subject if initial_msg else "my previous email"
        fu_num = 1 if fu_type == "followup_1" else 2
        closer = "\n\nNo worries at all if the timing isn't right." if fu_num == 2 else ""
        body = (
            f"Hi,\n\n"
            f"Just following up on my previous note regarding {lead.company_name}. "
            f"I wanted to check if you had a chance to review it and if a quick call might make sense.\n\n"
            f"Happy to work around your schedule.{closer}\n\n"
            f"Best,\n[Your Name]"
        )
        return f"Re: {original_subject}", body

    # ── State transition ──────────────────────────────────────────────────────

    def _record_and_advance(self, lead: Lead, message: OutreachMessage) -> None:
        """
        Mark the follow-up message as 'sent' and advance the lead's follow-up
        state atomically. Compute next_followup_at or clear it if we've hit MAX.
        """
        self.repo.record_followup_sent(
            lead    = lead,
            message = message,
            sent_at = datetime.utcnow(),
        )
