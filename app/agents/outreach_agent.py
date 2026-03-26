"""
Outreach Agent — v2 (LinkedIn-Enriched Personalisation)
=========================================================
Changes from v1:
  1. Uses primary_dm data (name, job title, recent posts) from LinkedIn agent
  2. Uses company_intel (funding, tech_stack, news) for hyper-personalisation
  3. Two-tier prompt strategy:
       - ENRICHED: Full personalisation with DM name, posts, company intel
       - FALLBACK: Generic personalisation using scraped content + ICP only
  4. Post-topic mirroring: references topics the DM cares about on LinkedIn
  5. Personalisation score tracked in logs

Personalisation Prompt Template:
  The prompt follows a structured persuasion framework:
    Line 1: Specific observation about THEIR company/DM (not generic praise)
    Line 2: Bridge to our value proposition (connect their pain to our solution)
    Line 3: Social proof or relevant context
    CTA:    Low-friction ask (20-min call, not a demo request)
"""
from sqlalchemy.orm import Session
from app.agents.state import LeadPipelineState
from app.services.llm_client import call_llm, LLMError
from app.services.outreach_prompt_builder import OutreachPromptBuilder
import logging

log = logging.getLogger(__name__)

_TONE_GUIDANCE = {
    "professional": "formal, respectful, and business-focused",
    "casual":       "friendly, conversational, and warm",
    "technical":    "data-driven, technical, and precise",
}


def outreach_agent_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    icp       = state.get("icp_profile", {}) or {}
    tone      = state.get("outreach_tone", "professional")
    scraped   = (state.get("scraped_content") or "")[:2000]
    tenant_id = state["tenant_id"]
    lead_id   = state["lead_id"]
    enriched  = state.get("linkedin_enriched", False)

    tone_desc = _TONE_GUIDANCE.get(tone, _TONE_GUIDANCE["professional"])

    try:
        builder = OutreachPromptBuilder(db)
        prompt = builder.build_prompt(state, tone_desc)
        personalisation_tier = "hyper_personalized" if enriched else "fallback_generic"

        log.info(
            "outreach_agent.generating lead_id=%s tier=%s",
            lead_id, personalisation_tier
        )

        raw = call_llm(
            prompt=prompt,
            system=(
                f"You are a world-class B2B sales copywriter. "
                f"Write {tone_desc} emails that are highly personalised and concise. "
                f"Every email must start with a SPECIFIC observation, not a generic opener."
            ),
            max_tokens=800,
            temperature=0.7,
            agent_name="outreach",
            tenant_id=tenant_id,
            lead_id=lead_id,
            db=db,
        )

        subject, body = _parse_outreach(raw, state["company_name"])
        state["outreach_subject"] = subject
        state["outreach_body"]    = body

        log.info(
            "outreach_agent.ok lead_id=%s tier=%s subject='%s'",
            lead_id, personalisation_tier, subject[:60]
        )

    except LLMError as e:
        state["errors"].append(f"Outreach LLM error: {e}")
        state["outreach_subject"] = f"Helping {state['company_name']} with AI automation"
        state["outreach_body"]    = _fallback_body(state, icp)

    state["step_completed"] = "outreach"
    return state


# Note: Prompt logic moved to app.services.outreach_prompt_builder


def _parse_outreach(raw: str, company_name: str) -> tuple[str, str]:
    """Parse SUBJECT: / BODY: format from LLM response."""
    lines       = raw.strip().splitlines()
    subject     = ""
    body_lines: list[str] = []
    in_body     = False

    for line in lines:
        upper = line.upper().strip()
        if upper.startswith("SUBJECT:"):
            subject = line.split(":", 1)[1].strip()
        elif upper == "BODY:":
            in_body = True
        elif in_body:
            body_lines.append(line)

    if not subject:
        subject = f"Quick question for {company_name}"
    body = "\n".join(body_lines).strip() or raw

    return subject, body


def _fallback_body(state: LeadPipelineState, icp: dict) -> str:
    dm = state.get("primary_dm")
    greeting = f"Hi {dm['full_name'].split()[0]}," if dm else "Hi,"

    return (
        f"{greeting}\n\n"
        f"I noticed {state['company_name']} is active in the "
        f"{state.get('industry', '')} space.\n\n"
        f"We help companies like yours {icp.get('value_proposition', 'automate key processes')}. "
        f"Based on what I've seen, there could be a strong fit.\n\n"
        f"Worth a 20-min call this week?\n\n"
        f"[Your Name]"
    )
