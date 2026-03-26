from sqlalchemy import Column, Integer, String, Boolean, JSON, ForeignKey, DateTime
from datetime import datetime
from .base import Base

class TenantWebhook(Base):
    __tablename__ = "tenant_webhooks"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True)
    endpoint_url = Column(String, nullable=False)
    events = Column(JSON) # e.g. ["lead.replied", "campaign.completed"]
    secret_key = Column(String) # For payload HMAC signing
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
