import logging
from typing import List
from sqlalchemy.orm import Session
from app.models.lead import Lead
from app.models.conversation import LeadConversation

logger = logging.getLogger(__name__)

class GDPRService:
    @staticmethod
    def forget_lead_by_email(db: Session, tenant_id: int, email: str) -> dict:
        """
        Executes a Right-to-be-Forgotten request.
        Finds all leads for a tenant with the matching email and physically deletes them.
        SQLAlchemy cascade rules handle child records (intel, outreach, scrapes, runs).
        """
        leads: List[Lead] = db.query(Lead).filter(
            Lead.tenant_id == tenant_id,
            Lead.contact_email == email
        ).all()
        
        if not leads:
            return {"deleted_count": 0, "message": "No matching leads found."}
            
        deleted_count = 0
        for lead in leads:
            # Delete non-cascaded lead conversations explicitly, if any
            db.query(LeadConversation).filter(LeadConversation.lead_id == lead.id).delete()
            
            # Delete the lead (which cascades to outreach_messages, scrape_results, agent_runs, linkedin_profiles, company_intelligence)
            db.delete(lead)
            deleted_count += 1
            
        db.commit()
        logger.info(f"GDPR Right-to-be-forgotten executed for {email} on tenant {tenant_id}. Purged {deleted_count} leads.")
        return {"deleted_count": deleted_count, "message": f"Successfully purged {deleted_count} lead(s) and associated data."}
