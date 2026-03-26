import logging
from typing import Optional
from sqlalchemy.orm import Session
from app.models.campaign import Campaign
import uuid

logger = logging.getLogger(__name__)

class CampaignSaga:
    """
    Manages robust state machines for Campaigns to replace basic cron-jobs.
    States: QUEUED -> ENRICHING -> DRAFTING -> PAUSED / SENDING -> COMPLETED
    """
    
    def __init__(self, db: Session):
        self.db = db
        
    def enqueue_campaign(self, campaign: Campaign) -> Campaign:
        if not campaign.idempotency_key:
            campaign.idempotency_key = f"camp_{campaign.id}_{uuid.uuid4().hex[:8]}"
        campaign.status = "QUEUED"
        self.db.commit()
        return campaign
        
    def transition_state(self, campaign_id: int, tenant_id: int, target_state: str) -> Optional[Campaign]:
        """
        Safely transitions a campaign to a new state using row locks to prevent race conditions.
        """
        campaign = self.db.query(Campaign).with_for_update().filter(
            Campaign.id == campaign_id,
            Campaign.tenant_id == tenant_id
        ).first()
        
        if not campaign:
            return None
            
        # Strict state validation to prevent orchestration bugs
        valid_states = ["QUEUED", "ENRICHING", "DRAFTING", "PAUSED", "SENDING", "COMPLETED", "FAILED"]
        if target_state not in valid_states:
            raise ValueError(f"Invalid state: {target_state}")
            
        campaign.status = target_state
        self.db.commit()
        return campaign
        
    def pause_campaign(self, campaign_id: int, tenant_id: int) -> Optional[Campaign]:
        return self.transition_state(campaign_id, tenant_id, "PAUSED")
        
    def is_paused(self, campaign_id: int, tenant_id: int) -> bool:
        campaign = self.db.query(Campaign).filter(
            Campaign.id == campaign_id,
            Campaign.tenant_id == tenant_id
        ).first()
        return campaign.status == "PAUSED" if campaign else False
