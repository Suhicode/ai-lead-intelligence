"""
Fixed LeadIntelligenceService - runs full agent pipeline via LeadOrchestrator.
"""
from sqlalchemy.orm import Session
from app.models.lead import Lead
from app.agents.orchestrator import LeadOrchestrator


class LeadIntelligenceService:

    def __init__(self, db: Session):
        self.db = db
        self.orchestrator = LeadOrchestrator(db)

    async def process_lead(self, lead: Lead, tone: str = "professional") -> dict:
        """
        Run the full LangGraph pipeline:
        embed → icp → qualify → outreach → save
        """
        # LeadOrchestrator.run() is sync (uses sync httpx + sqlalchemy)
        state = self.orchestrator.run(lead, tone=tone)
        return {
            "lead_id": lead.id,
            "similarity_score": state.get("similarity_score"),
            "qualification_score": state.get("qualification_score"),
            "qualification_reason": state.get("qualification_reason"),
            "outreach_generated": bool(state.get("outreach_subject")),
            "errors": state.get("errors", [])
        }
