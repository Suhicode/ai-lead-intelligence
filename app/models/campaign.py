from sqlalchemy import Column, Integer, String, ForeignKey, DateTime, Text, JSON
from datetime import datetime
from .base import Base

class Campaign(Base):
    __tablename__ = "campaigns"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    name = Column(String, nullable=False)
    status = Column(String, default="draft") # draft, active, paused
    idempotency_key = Column(String, nullable=True, unique=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Settings fields
    target_filters = Column(JSON, nullable=True)
    email_template = Column(Text, nullable=True)
    followup_rules = Column(JSON, nullable=True)
    send_window = Column(String, nullable=True)
    daily_limit = Column(Integer, nullable=True)
    ai_prompt_override = Column(Text, nullable=True)
