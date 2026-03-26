from sqlalchemy import Column, Integer, String, Float, ForeignKey, DateTime
from datetime import datetime
from .base import Base


class TokenUsage(Base):
    """
    Tracks LLM token consumption per agent call per tenant.
    Used for usage-based billing and per-tenant cost caps.
    """
    __tablename__ = "token_usage"

    id                = Column(Integer, primary_key=True, index=True)
    tenant_id         = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id           = Column(Integer, ForeignKey("leads.id"), nullable=True, index=True)
    agent_name        = Column(String(50), nullable=False)    # icp | qualifier | outreach
    model             = Column(String(100), nullable=False)   # e.g. openai/gpt-4o
    prompt_tokens     = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    total_tokens      = Column(Integer, default=0)
    cost_usd          = Column(Float, default=0.0)            # computed at insert
    created_at        = Column(DateTime, default=datetime.utcnow)
