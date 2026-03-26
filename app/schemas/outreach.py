from pydantic import BaseModel
from typing import Optional
from datetime import datetime


class OutreachResponse(BaseModel):
    id: int
    lead_id: int
    tenant_id: int
    subject: str
    body: str
    tone: str
    status: str
    # ── Follow-up chain fields ─────────────────────────────────────────────
    message_type: str = "initial"       # initial | followup_1 | followup_2
    sent_at: Optional[datetime] = None  # Populated when status → "sent"
    parent_message_id: Optional[int] = None  # Links follow-ups to initial msg
    created_at: datetime

    class Config:
        from_attributes = True


class OutreachGenerateRequest(BaseModel):
    lead_id: int
    tenant_id: int
    tone: Optional[str] = "professional"

