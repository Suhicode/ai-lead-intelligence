"""
Outreach Prompt Builder Service
=================================
Prepares structured, hyper-personalized outreach prompts based on:
- Knowledge base insights (RAG with diversity)
- Prospect LinkedIn posts
- Company intelligence (funding, hiring)
"""
from typing import Optional
from sqlalchemy.orm import Session
from app.services.similarity_service import SimilarityService
from app.agents.state import LeadPipelineState
from app.agents.memory_agent import MemorySummarizer

class OutreachPromptBuilder:
    def __init__(self, db: Session):
        self.db = db

    def build_prompt(self, state: LeadPipelineState, tone_desc: str) -> str:
        icp = state.get("icp_profile", {}) or {}
        scraped = (state.get("scraped_content") or "")[:2000]
        dm = state.get("primary_dm") or {}
        company_intel = state.get("company_intel") or {}
        tenant_id = state.get("tenant_id")
        lead_id = state.get("lead_id")

        # ── 1. RAG Context with Diversity ─────────────────────────────────────
        rag_context = "No relevant knowledge base context found."
        embedding = state.get("embedding")
        if tenant_id and embedding and lead_id:
            # randomized retrieval for diversity, seeded by lead_id
            seed_val = hash(f"{tenant_id}_{lead_id}")
            rag_context = SimilarityService.get_context_for_rag(
                db=self.db,
                query_embedding=embedding,
                tenant_id=tenant_id,
                top_k=5,
                deterministic=False, 
                seed=seed_val,
                min_score=0.10
            )

        # ── 2. Conditional Hook Logic ─────────────────────────────────────────
        hook_instructions = []
        
        # Hook 1: Recent Post
        recent_posts_text = ""
        if dm.get("recent_posts"):
            posts = dm["recent_posts"][:2]
            recent_posts_text = "\n".join(
                f"  - [{p.get('date', '')}] \"{p.get('text', '')}\""
                for p in posts
            )
            hook_instructions.append("- IMPORTANT: Start by referencing their recent LinkedIn post context below. Show you did research.")

        # Hook 2: Hiring Trends / Employee count
        if company_intel.get("is_hiring"):
            hook_instructions.append("- IMPORTANT: Mention their team scaling or hiring, connecting it to operational complexity.")

        # Hook 3: Funding Signals
        if company_intel.get("recently_funded") and company_intel.get("funding_stage"):
            funding = company_intel.get("funding_stage")
            hook_instructions.append(f"- IMPORTANT: Congratulate them on their {funding} status and relate it to achieving efficiency.")

        # Default Hook if no strong signals
        if not hook_instructions:
            hook_instructions.append("- Start with a specific observation about their company's industry or recent moves.")

        hooks_text = "\n".join(hook_instructions)
        
        # ── 3. Memory summarizer ──────────────────────────────────────────────
        history_context = ""
        if tenant_id and lead_id:
            historical_thread = MemorySummarizer.condense_history(self.db, lead_id, tenant_id)
            if historical_thread:
                history_context = f"\nPAST CONVERSATION HISTORY:\n{historical_thread}\n\n- IMPORTANT: You MUST account for and naturally transition from this prior conversation. Do not speak as if this is the very first time we are reaching out if they have history."

        return f"""
Generate an elite B2B outreach email for this prospect.

PROSPECT (DECISION MAKER):
- Name:        {dm.get('full_name', 'there')}
- Job Title:   {dm.get('job_title', 'N/A')}
- LinkedIn:    {dm.get('linkedin_url', '')}

THEIR RECENT LINKEDIN POSTS:
{recent_posts_text or "  None available"}

THEIR COMPANY:
- Name:            {state['company_name']}
- Industry:        {company_intel.get('industry') or state.get('industry', 'Unknown')}
- Team Size:       {company_intel.get('employee_count', 'Unknown')}
- Funding Stage:   {company_intel.get('funding_stage', 'Unknown')}
- Website Content: {scraped if scraped else 'None'}

OUR VALUE PROPOSITION (From Knowledge Base / Context):
{rag_context}

ICP FIT REASON:
{state.get('qualification_reason', '')}
{history_context}
WRITING RULES (STRICT):
1. Length: Under 120 words.
2. Structure: 3 short paragraphs.
3. No generic openers (e.g., "I hope this finds you well", "I came across your profile").
4. No spam tone: Avoid hyperbole, buzzwords, or aggressive selling.
5. Tone: {tone_desc}
6. Call to Action: Low-friction ask (e.g., "Worth an exploratory chat?", "Open to a 20-min call?"). DO NOT ask for a demo.
7. Sign off as: [Your Name], AI Lead Intelligence

CONDITIONAL HOOKS TO USE:
{hooks_text}

FORMAT:
SUBJECT: [3-5 word subject, curiosity-driven, lowercase]
BODY:
[email body here]
"""
