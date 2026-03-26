from pydantic import BaseModel, ConfigDict
from typing import Optional, Dict, Any
from datetime import datetime

class CampaignCreate(BaseModel):
    name: str
    tenant_id: int

class CampaignUpdate(BaseModel):
    name: Optional[str] = None
    status: Optional[str] = None
    target_filters: Optional[Dict[str, Any]] = None
    email_template: Optional[str] = None
    followup_rules: Optional[Dict[str, Any]] = None
    send_window: Optional[str] = None
    daily_limit: Optional[int] = None
    ai_prompt_override: Optional[str] = None


class CampaignResponse(BaseModel):
    id: int
    name: str
    status: str
    tenant_id: int
    target_filters: Optional[Dict[str, Any]] = None
    email_template: Optional[str] = None
    followup_rules: Optional[Dict[str, Any]] = None
    send_window: Optional[str] = None
    daily_limit: Optional[int] = None
    ai_prompt_override: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
