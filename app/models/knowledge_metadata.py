from sqlalchemy import Column, Integer, String, ForeignKey, DateTime
from datetime import datetime
from .base import Base

class KnowledgeMetadata(Base):
    __tablename__ = "knowledge_metadata"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), unique=True, index=True)
    status = Column(String, default="idle") # idle, rebuilding, failed
    last_rebuild_at = Column(DateTime, nullable=True)
