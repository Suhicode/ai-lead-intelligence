from pydantic import BaseModel, UUID4, ConfigDict
from uuid import UUID
from typing import Optional
from datetime import datetime

class NotificationCreate(BaseModel):
    tenant_id: int
    type: str = "info" # info, warning, error
    title: str
    message: str

class NotificationResponse(BaseModel):
    id: UUID4
    tenant_id: int
    type: str
    title: str
    message: str
    is_read: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
