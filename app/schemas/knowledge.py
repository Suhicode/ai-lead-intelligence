from pydantic import BaseModel
from typing import Optional
from datetime import datetime


class KnowledgeCreate(BaseModel):
    title: str
    content: str
    tenant_id: int


class KnowledgeResponse(BaseModel):
    id: int
    title: str
    content: str
    tenant_id: int
    created_at: datetime

    class Config:
        from_attributes = True


class KnowledgeSearchResult(BaseModel):
    title: str
    content: str
    similarity_score: float
