from sqlalchemy import Column, Integer, String, DateTime, Text, ForeignKey, JSON
from sqlalchemy.sql import func
from .base import Base

class LeadConversation(Base):
    __tablename__ = "lead_conversations"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), index=True)
    actor_type = Column(String) # 'AI', 'SDR', 'LEAD'
    channel = Column(String) # 'EMAIL', 'LINKEDIN'
    content = Column(Text)
    created_at = Column(DateTime, default=func.now())
    metadata_ = Column("metadata", JSON) # message IDs, tokens used, thread IDs
