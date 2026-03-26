from typing import TypedDict, Optional, List


class LeadPipelineState(TypedDict):
    # ── Lead info ──────────────────────────────────────────────────────────────
    lead_id:      int
    tenant_id:    int
    company_name: str
    website:      Optional[str]
    industry:     Optional[str]
    description:  Optional[str]

    # ── Orchestration ─────────────────────────────────────────────────────────
    orchestration_id: Optional[str]   # idempotency key (sha256 of lead_id+version)

    # ── Scraped data ───────────────────────────────────────────────────────────
    scraped_content: Optional[str]

    # ── Embedding ──────────────────────────────────────────────────────────────
    embedding: Optional[List[float]]

    # ── ICP ────────────────────────────────────────────────────────────────────
    icp_profile: Optional[dict]

    # ── Phase 1: Website Intelligence ─────────────────────────────────────────
    website_intel:   Optional[dict]   # WebsiteIntelOutput.to_dict()
    intent_score:    Optional[float]  # 0–100 computed by website_intel_agent

    # ── Phase 2: Decision Maker Discovery ─────────────────────────────────────
    decision_makers:       Optional[List[dict]]  # ranked list (top 3)
    decision_maker_score:  Optional[float]        # 0.0–1.0 normalized

    # ── Phase 3: Reasoning Graph ───────────────────────────────────────────────
    qualification_scorecard:  Optional[dict]   # full Phase 5 scorecard
    confidence_probability:   Optional[float]  # LLM self-evaluated 0–1

    # ── Scoring ────────────────────────────────────────────────────────────────
    similarity_score:         Optional[float]
    qualification_score:      Optional[float]
    qualification_reason:     Optional[str]
    semantic_relevance_score: Optional[float]

    # ── LinkedIn enrichment ────────────────────────────────────────────────────
    linkedin_enriched: bool            # True if decision_maker_agent found real DM
    primary_dm:        Optional[dict]  # {full_name, job_title, linkedin_url, ...}
    company_intel:     Optional[dict]  # {industry, funding, tech_stack, news, ...}
    dm_post_topics:    List[str]       # Topics the DM discusses (from LinkedIn)

    # ── Outreach ───────────────────────────────────────────────────────────────
    outreach_subject: Optional[str]
    outreach_body:    Optional[str]
    outreach_tone:    str

    # ── Control ────────────────────────────────────────────────────────────────
    errors:         List[str]
    step_completed: str  # tracks last completed step for recovery/debugging
