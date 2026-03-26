from sqlalchemy import Column, Integer, String, Boolean, DateTime, Text
from sqlalchemy.sql import func
from .base import Base

class PromptRegistry(Base):
    """
    Central registry for managing prompts and model versions across all agents.
    Supports easy rollback and A/B testing instead of hardcoded strings in code.
    """
    __tablename__ = "prompt_registry"
    
    id = Column(Integer, primary_key=True, index=True)
    agent_name = Column(String, index=True, nullable=False) # e.g. "outreach", "icp", "qualifier"
    version = Column(String, nullable=False)  # "v1.0.0"
    model_name = Column(String, nullable=False) # e.g. "gpt-4o", "gpt-4o-mini"
    
    system_prompt_template = Column(Text, nullable=False)
    user_prompt_template = Column(Text, nullable=False)
    
    is_active = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime, default=func.now())
