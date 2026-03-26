"""
LinkedIn Agent Node
====================
Plugs into the LeadOrchestrator pipeline between qualification and outreach.

Pipeline Position:
  embed → icp → qualify → [linkedin_agent] → outreach → save
                                ↑ NEW

What This Agent Does:
  1. Calls LinkedIn MCP tool to search decision makers at the lead's company
  2. Ranks profiles by role priority (Founder > CTO > VP > Head > Manager)
  3. Extracts recent posts for personalisation signals
  4. Researches the company (funding, tech stack, employee count)
  5. Persists all profiles to linkedin_profiles table
  6. Injects primary DM data + company intel into pipeline state
     so the outreach agent can use it for hyper-personalisation

State Keys Added by This Agent:
  - primary_dm:       dict with full_name, job_title, linkedin_url, recent_posts
  - company_intel:    dict with industry, funding, tech_stack, recent_news
  - dm_post_topics:   list of topics the DM frequently discusses
  - linkedin_enriched: bool flag
"""
import logging
from sqlalchemy.orm import Session

from app.agents.state import LeadPipelineState
from app.services.linkedin.linkedin_mcp import linkedin_tool
from app.services.linkedin.decision_maker import decision_maker_ranker
from app.models.linkedin_profile import rank_role
from app.services.embedding.factory import get_embedding_provider
from app.services.similarity_service import SimilarityService

log = logging.getLogger(__name__)


def linkedin_agent_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    """
    LinkedIn enrichment node.

    Safe to call even if LinkedIn is unavailable — errors are captured in
    state["errors"] and the pipeline continues with reduced personalisation.
    """
    lead_id     = state["lead_id"]
    tenant_id   = state["tenant_id"]
    company     = state.get("company_name", "")
    website     = state.get("website", "")

    # Mark as not enriched by default — outreach agent checks this flag
    state["linkedin_enriched"] = False
    state["primary_dm"]        = None
    state["company_intel"]     = None
    state["dm_post_topics"]    = []
    state["semantic_relevance_score"] = None

    if not company:
        log.warning("linkedin_agent.skip lead_id=%s reason=no_company_name", lead_id)
        state["step_completed"] = "linkedin"
        return state

    try:
        # ── Step 1: Search for decision makers ──────────────────────────────
        profiles = linkedin_tool.search_decision_makers(
            company_name=company,
            limit=5,
        )

        if not profiles:
            log.info("linkedin_agent.no_profiles lead_id=%s company=%s", lead_id, company)
            state["step_completed"] = "linkedin"
            return state

        # ── Step 2: Rank and identify primary DM ────────────────────────────
        primary = decision_maker_ranker.get_primary(profiles)
        ranked  = decision_maker_ranker.rank(profiles)

        # ── Step 3: Compute Semantic Matching Score ─────────────────────────
        semantic_score = 0.0
        if primary.recent_posts:
            # Connect the text of recent posts
            posts_text = "\n".join([p.get('text', '') for p in primary.recent_posts])
            if posts_text.strip():
                try:
                    provider = get_embedding_provider()
                    posts_embedding = provider.generate_embedding(posts_text)
                    similar_chunks = SimilarityService.find_similar_knowledge(
                        db=db,
                        query_embedding=posts_embedding,
                        tenant_id=tenant_id,
                        top_k=5,
                        deterministic=True  # For scoring, we want the most relevant matches
                    )
                    valid_scores = [r.score for r in similar_chunks if r.score > 0.50]
                    if valid_scores:
                        max_score = max(valid_scores)
                        semantic_score = round(max_score ** 1.5, 4)
                except Exception as e:
                    log.warning("linkedin_agent.semantic_match_fail lead_id=%s err=%s", lead_id, e)

        state["semantic_relevance_score"] = semantic_score

        # ── Step 4: Update Ranking Formula ──────────────────────────────────
        # final_score = 0.4 * role_priority + 0.3 * semantic_score + 0.3 * engagement_score
        # Compute this for the lead's final qualification/ranking internally
        role_priority_score = max(0.0, 1.0 - (rank_role(primary.job_title) - 1) * 0.1) # normalized 0-1
        engagement_score_normalized = min((primary.engagement_score or 0.0) / 100.0, 1.0)
        final_score = round(0.4 * role_priority_score + 0.3 * semantic_score + 0.3 * engagement_score_normalized, 4)
        
        # We can update the overall lead's qualification score or save it
        state["qualification_score"] = max(state.get("qualification_score", 0.0), final_score)
        state["qualification_reason"] = f"LinkedIn Data + Semantic Match: final_score={final_score:.2f} (semantic={semantic_score:.2f}, role={role_priority_score:.2f}, engagement={engagement_score_normalized:.2f})"

        # ── Step 5: Persist all profiles to DB ──────────────────────────────
        decision_maker_ranker.persist_to_db(
            profiles  = ranked,
            lead_id   = lead_id,
            tenant_id = tenant_id,
            db        = db,
        )

        # ── Step 4: Company intelligence ────────────────────────────────────
        company_intel = linkedin_tool.research_company(
            company_name = company,
            website      = website,
        )

        # ── Step 5: Inject enrichment into pipeline state ───────────────────
        state["primary_dm"] = {
            "full_name":      primary.full_name,
            "job_title":      primary.job_title,
            "linkedin_url":   primary.linkedin_url,
            "location":       primary.location,
            "recent_posts":   primary.recent_posts[:3],   # top 3 posts
            "post_topics":    primary.post_topics,
            "engagement_score": primary.engagement_score,
            "dm_rank":        rank_role(primary.job_title),
        }

        state["company_intel"] = {
            "industry":       company_intel.industry,
            "employee_count": company_intel.employee_count,
            "headquarters":   company_intel.headquarters,
            "founding_year":  company_intel.founding_year,
            "description":    company_intel.description,
            "recent_news":    company_intel.recent_news[:3],
            "tech_stack":     company_intel.tech_stack,
            "funding_stage":  company_intel.funding_stage,
        }

        state["dm_post_topics"]   = primary.post_topics or []
        state["linkedin_enriched"] = True

        log.info(
            "linkedin_agent.ok lead_id=%s dm='%s' (%s) rank=%d profiles=%d",
            lead_id, primary.full_name, primary.job_title,
            rank_role(primary.job_title), len(ranked),
        )

    except Exception as e:
        # LinkedIn failure never kills the pipeline — outreach continues with less context
        log.warning("linkedin_agent.error lead_id=%s err=%s", lead_id, e, exc_info=True)
        state["errors"].append(f"linkedin_agent: {e}")

    state["step_completed"] = "linkedin"
    return state
