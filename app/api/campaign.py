from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List

from app.db.session import get_db
from app.models.campaign import Campaign
from app.models.notification import Notification
from app.schemas.campaign import CampaignCreate, CampaignUpdate, CampaignResponse
import logging

log = logging.getLogger(__name__)

router = APIRouter(prefix="/campaigns", tags=["Campaigns"])


@router.post("", response_model=CampaignResponse)
def create_campaign(payload: CampaignCreate, db: Session = Depends(get_db)):
    campaign = Campaign(name=payload.name, tenant_id=payload.tenant_id)
    db.add(campaign)
    db.commit()
    db.refresh(campaign)
    return campaign


@router.get("", response_model=List[CampaignResponse])
def list_campaigns(tenant_id: int, db: Session = Depends(get_db)):
    return db.query(Campaign).filter(Campaign.tenant_id == tenant_id).all()


@router.get("/{campaign_id}", response_model=CampaignResponse)
def get_campaign(campaign_id: int, db: Session = Depends(get_db)):
    c = db.query(Campaign).filter(Campaign.id == campaign_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return c


@router.put("/{campaign_id}", response_model=CampaignResponse)
def update_campaign(campaign_id: int, payload: CampaignUpdate, db: Session = Depends(get_db)):
    c = db.query(Campaign).filter(Campaign.id == campaign_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if payload.name is not None:
        c.name = payload.name
    if payload.status is not None:
        c.status = payload.status
    if payload.target_filters is not None:
        c.target_filters = payload.target_filters
    if payload.email_template is not None:
        c.email_template = payload.email_template
    if payload.followup_rules is not None:
        c.followup_rules = payload.followup_rules
    if payload.send_window is not None:
        c.send_window = payload.send_window
    if payload.daily_limit is not None:
        c.daily_limit = payload.daily_limit
    if payload.ai_prompt_override is not None:
        c.ai_prompt_override = payload.ai_prompt_override
        
    db.commit()
    db.refresh(c)
    return c

@router.post("/{campaign_id}/activate")
def activate_campaign(campaign_id: int, tenant_id: int, db: Session = Depends(get_db)):
    c = db.query(Campaign).filter(Campaign.id == campaign_id, Campaign.tenant_id == tenant_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
        
    if c.status != "draft" and c.status != "paused":
        raise HTTPException(status_code=400, detail=f"Cannot activate campaign in status {c.status}")
        
    c.status = "active"
    
    # Notify
    notif = Notification(
        tenant_id=c.tenant_id,
        type="info",
        title="Campaign Activated",
        message=f"Campaign '{c.name}' has been activated."
    )
    db.add(notif)
    db.commit()
    return {"status": "activated"}


@router.post("/{campaign_id}/pause")
def pause_campaign(campaign_id: int, tenant_id: int, db: Session = Depends(get_db)):
    c = db.query(Campaign).filter(Campaign.id == campaign_id, Campaign.tenant_id == tenant_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
        
    if c.status != "active":
        raise HTTPException(status_code=400, detail=f"Cannot pause campaign in status {c.status}")
        
    c.status = "paused"
    
    # Notify
    notif = Notification(
        tenant_id=c.tenant_id,
        type="warning",
        title="Campaign Paused",
        message=f"Campaign '{c.name}' has been paused."
    )
    db.add(notif)
    db.commit()
    return {"status": "paused"}


@router.delete("/{campaign_id}")
def delete_campaign(campaign_id: int, db: Session = Depends(get_db)):
    c = db.query(Campaign).filter(Campaign.id == campaign_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    db.delete(c)
    db.commit()
    return {"message": "Campaign deleted"}
