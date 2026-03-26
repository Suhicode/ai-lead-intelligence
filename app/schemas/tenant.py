from pydantic import BaseModel, HttpUrl
from typing import List, Optional
from datetime import datetime

class WebhookBase(BaseModel):
    endpoint_url: str
    events: List[str]

class WebhookCreate(WebhookBase):
    pass

class WebhookResponse(WebhookBase):
    id: int
    tenant_id: int
    is_active: bool
    created_at: datetime
    # Intentionally excluding secret_key from default response for security

    class Config:
        from_attributes = True
