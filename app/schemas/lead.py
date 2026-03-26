from pydantic import BaseModel, computed_field
from typing import Optional
from datetime import datetime


class LeadCreate(BaseModel):
    company_name: str
    website: Optional[str] = None
    contact_email: Optional[str] = None
    linkedin_url: Optional[str] = None
    industry: Optional[str] = None
    description: Optional[str] = None
    tenant_id: int
    campaign_id: Optional[int] = None   # GAP 4 FIX: wire campaign through to DB


class LeadResponse(BaseModel):
    id: int
    company_name: str
    website: Optional[str]
    contact_email: Optional[str]
    linkedin_url: Optional[str]
    industry: Optional[str]
    description: Optional[str]
    pain_points: Optional[str]
    scraped_content: Optional[str]
    similarity_score: Optional[float]
    qualification_score: Optional[float]
    qualification_reason: Optional[str]
    status: str
    outreach_status: str
    tenant_id: int
    created_at: datetime

    # ── Follow-up fields ─────────────────────────────────────────────────────
    follow_up_count: int = 0
    last_outreach_sent_at: Optional[datetime] = None
    replied_at: Optional[datetime] = None
    next_followup_at: Optional[datetime] = None

    @computed_field
    @property
    def follow_up_stage(self) -> str:
        """
        Human-readable follow-up stage for dashboard display.
        Values: 'not_sent' | 'awaiting_reply' | 'followup_1_sent' |
                'followup_2_sent' | 'replied' | 'sequence_complete'
        """
        if self.replied_at is not None:
            return "replied"
        if self.outreach_status != "sent":
            return "not_sent"
        if self.follow_up_count == 0:
            return "awaiting_reply"
        if self.follow_up_count == 1:
            return "followup_1_sent"
        if self.follow_up_count >= 2:
            return "sequence_complete" if self.next_followup_at is None else "followup_2_sent"
        return "awaiting_reply"

    class Config:
        from_attributes = True


class LeadListResponse(BaseModel):
    leads: list[LeadResponse]
    total: int

