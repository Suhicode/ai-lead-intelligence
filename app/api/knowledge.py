from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List, Optional
import json

from app.db.session import get_db
from app.models.knowledge import KnowledgeBase
from app.models.tenant import Tenant
from app.schemas.knowledge import KnowledgeCreate, KnowledgeResponse, KnowledgeSearchResult
from app.services.embedding.factory import get_embedding_provider
from app.services.embedding.factory import get_embedding_provider
from app.services.similarity_service import SimilarityService
from app.agents.icp_agent import invalidate_icp_cache  # bust cache on new knowledge
from app.models.knowledge_metadata import KnowledgeMetadata
from app.workers.knowledge_tasks import rebuild_tenant_embeddings

router = APIRouter(tags=["Knowledge & Tenants"])


# ─── Tenants ───────────────────────────────────────────────────────────────

@router.post("/tenants", summary="Create Tenant")
def create_tenant(name: str, db: Session = Depends(get_db)):
    """Create a new tenant (organisation account)."""
    if not name or not name.strip():
        raise HTTPException(status_code=422, detail="Tenant name cannot be empty")
    tenant = Tenant(name=name.strip())
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return {"tenant_id": tenant.id, "name": tenant.name}


@router.get("/tenants")
def list_tenants(db: Session = Depends(get_db)):
    return db.query(Tenant).order_by(Tenant.id).all()


# ─── Knowledge Base ─────────────────────────────────────────────────────────

@router.post("/knowledge", summary="Add Knowledge (manual text entry)")
def add_knowledge(payload: KnowledgeCreate, db: Session = Depends(get_db)):
    """
    Add a single knowledge entry manually (text input).
    For bulk file upload use POST /ingest/file instead.
    """
    if not payload.title.strip() or not payload.content.strip():
        raise HTTPException(status_code=422, detail="Title and content are required")

    # Check tenant exists
    tenant = db.query(Tenant).filter(Tenant.id == payload.tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail=f"Tenant {payload.tenant_id} not found")

    try:
        provider = get_embedding_provider()
        embedding = provider.generate_embedding(payload.content)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Embedding generation failed: {str(e)}")

    import hashlib
    chunk_hash = hashlib.sha256(payload.content.strip().encode()).hexdigest()

    knowledge = KnowledgeBase(
        tenant_id   = payload.tenant_id,
        title       = payload.title.strip(),
        content     = payload.content.strip(),
        source_type = "manual",
        source_name = payload.title.strip(),
        chunk_id    = 0,
        chunk_hash  = chunk_hash,
        embedding   = json.dumps(embedding),
        metadata_   = {},
    )
    db.add(knowledge)
    db.commit()
    db.refresh(knowledge)

    # Bust ICP cache — tenant's ICP must be re-extracted with new knowledge
    invalidate_icp_cache(payload.tenant_id)

    return {
        "id":      knowledge.id,
        "message": "Knowledge added and ICP cache refreshed",
        "source_type": "manual",
    }


@router.get("/knowledge", response_model=List[KnowledgeResponse])
def list_knowledge(
    tenant_id:   int,
    source_type: Optional[str] = None,
    source_name: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """
    List knowledge items for a tenant.
    Optionally filter by source_type (website|pdf|docx|csv|manual) or source_name.
    """
    q = db.query(KnowledgeBase).filter(KnowledgeBase.tenant_id == tenant_id)
    if source_type:
        q = q.filter(KnowledgeBase.source_type == source_type)
    if source_name:
        q = q.filter(KnowledgeBase.source_name == source_name)
    return q.order_by(KnowledgeBase.created_at.desc()).all()


@router.delete("/knowledge/{knowledge_id}")
def delete_knowledge(knowledge_id: int, db: Session = Depends(get_db)):
    """Delete a knowledge item and reset ICP cache for that tenant."""
    item = db.query(KnowledgeBase).filter(KnowledgeBase.id == knowledge_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Knowledge item not found")
    tenant_id = item.tenant_id
    db.delete(item)
    db.commit()
    invalidate_icp_cache(tenant_id)
    return {"message": "Knowledge item deleted and ICP cache reset"}


@router.post("/knowledge/rebuild")
def rebuild_knowledge_embeddings(tenant_id: int, db: Session = Depends(get_db)):
    """Trigger background job to rebuild embeddings for all docs."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    
    metadata = db.query(KnowledgeMetadata).filter(KnowledgeMetadata.tenant_id == tenant_id).first()
    if metadata and metadata.status == "rebuilding":
        raise HTTPException(status_code=409, detail="Rebuild already in progress")

    if not metadata:
        metadata = KnowledgeMetadata(tenant_id=tenant_id, status="rebuilding")
        db.add(metadata)
    else:
        metadata.status = "rebuilding"
    db.commit()

    task = rebuild_tenant_embeddings.apply_async(
        args=[tenant_id],
        queue="orchestrator_queue"
    )
    return {"status": "rebuild_started", "job_id": task.id}


@router.post("/knowledge/search", response_model=List[KnowledgeSearchResult])
def search_knowledge(
    query:       str,
    tenant_id:   int,
    top_k:       int = 5,
    source_type: Optional[str] = None,
    source_name: Optional[str] = None,
    min_score:   float = 0.0,
    db: Session = Depends(get_db),
):
    """
    Semantic search over the knowledge base using cosine similarity.

    Parameters:
      - source_type: filter to a specific source type (website|pdf|docx|csv|manual)
      - source_name: filter to a specific file or URL
      - min_score:   only return results with similarity >= this value (0.0–1.0)
    """
    if not query.strip():
        raise HTTPException(status_code=422, detail="Query cannot be empty")
    try:
        provider = get_embedding_provider()
        query_embedding = provider.generate_embedding(query)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Embedding failed: {str(e)}")

    results = SimilarityService.find_similar_knowledge(
        db              = db,
        query_embedding = query_embedding,
        tenant_id       = tenant_id,
        top_k           = min(top_k, 20),
        source_type     = source_type,
        source_name     = source_name,
        min_score       = max(0.0, min(min_score, 1.0)),
    )

    return [
        KnowledgeSearchResult(
            title            = r.title,
            content          = r.content,
            similarity_score = r.score,
        )
        for r in results
    ]