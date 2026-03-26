"""
Lead Qualifier Agent — scores a lead 0.0→1.0 against the tenant's ICP.
Falls back to weighted math formula if LLM call fails.
"""
import json
from sqlalchemy.orm import Session

from app.agents.state import LeadPipelineState
from app.services.llm_client import call_llm, LLMError


def lead_qualifier_agent_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    icp        = state.get("icp_profile", {}) or {}
    similarity = state.get("similarity_score", 0.0) or 0.0
    tenant_id  = state["tenant_id"]
    lead_id    = state["lead_id"]

    try:
        prompt = f"""
Evaluate this lead against the Ideal Customer Profile (ICP) and return a strict, data-driven qualification score.

LEAD:
- Company:     {state['company_name']}
- Industry:    {state.get('industry', 'Unknown')}
- Description: {state.get('description', 'N/A')}
- Website content (excerpt):
{(state.get('scraped_content') or '')[:1200]}
- Semantic similarity to knowledge base: {similarity:.3f} (0=no match, 1=perfect match)

ICP:
- Target industry:    {icp.get('target_industry', 'Technology')}
- Pain points solved: {', '.join(icp.get('pain_points', []))}
- Value proposition:  {icp.get('value_proposition', '')}
- Ideal buyer role:   {icp.get('ideal_role', 'CTO')}
- Signal keywords:    {', '.join(icp.get('keywords', []))}

Score guidelines:
  0.8–1.0  Excellent — strong purchase intent signals and ICP pain point match
  0.6–0.8  Good — worth pursuing, partial ICP match
  0.4–0.6  Moderate — needs nurturing
  0.0–0.4  Poor — do not pursue, out of ICP

Return ONLY valid JSON, no markdown, no explanations outside JSON:
{{
    "qualification_score": 0.85,
    "reason": "one-sentence explanation of exactly why this score was given based strictly on facts",
    "pain_point_matches": ["matched pain points here"],
    "deal_breakers": []
}}
"""
        raw = call_llm(
            prompt=prompt,
            system="You are a precise B2B lead qualification specialist. Always output valid JSON.",
            max_tokens=400,
            temperature=0.0, # 0.0 ensures highly deterministic JSON
            agent_name="qualifier",
            tenant_id=tenant_id,
            lead_id=lead_id,
            db=db,
        )

        clean = raw.strip()
        if clean.startswith("```"):
            parts = clean.split("```")
            clean = parts[1].lstrip("json").strip() if len(parts) > 1 else clean

        result = json.loads(clean)
        
        # Guard against LLM accidentally supplying string instead of float
        qscore = result.get("qualification_score", 0.0)
        try:
            qscore = float(qscore)
        except ValueError:
            qscore = 0.5

        state["qualification_score"]  = round(qscore, 4)
        state["qualification_reason"] = result.get("reason", "No reason provided by LLM.")

    except (json.JSONDecodeError, LLMError, ValueError) as e:
        # Deterministic fallback — only hit if API is completely down
        industry_bonus = 0.2 if state.get("industry") else 0.0
        state["qualification_score"]  = round(
            min((similarity * 0.6) + industry_bonus + 0.2, 1.0), 4
        )
        state["qualification_reason"] = (
            f"Math fallback utilized. (similarity={similarity:.2f}). Reason: {str(e)[:80]}"
        )
        state["errors"].append(f"Qualifier error: {e}")

    state["step_completed"] = "qualify"
    return state
