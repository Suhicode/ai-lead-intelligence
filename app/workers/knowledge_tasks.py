import logging
from app.workers.celery_app import celery_app
from app.core.database import SessionLocal
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_metadata import KnowledgeMetadata
from app.models.notification import Notification
from app.services.embedding.factory import get_embedding_provider
import json
from datetime import datetime

log = logging.getLogger(__name__)

@celery_app.task(bind=True, max_retries=3, acks_late=True)
def rebuild_tenant_embeddings(self, tenant_id: int):
    """
    Background job to completely rebuild embeddings for all docs in a tenant's knowledge base.
    """
    log.info(f"Rebuilding embeddings for tenant {tenant_id}...")
    with SessionLocal() as db:
        metadata = db.query(KnowledgeMetadata).filter(KnowledgeMetadata.tenant_id == tenant_id).first()
        if not metadata:
            metadata = KnowledgeMetadata(tenant_id=tenant_id, status="rebuilding")
            db.add(metadata)
        else:
            metadata.status = "rebuilding"
        db.commit()

        try:
            # Re-generate embeddings for all items
            docs = db.query(KnowledgeBase).filter(KnowledgeBase.tenant_id == tenant_id).all()
            provider = get_embedding_provider()
            for doc in docs:
                embedding = provider.generate_embedding(doc.content)
                doc.embedding = json.dumps(embedding)
            
            # Update metadata
            metadata.status = "idle"
            metadata.last_rebuild_at = datetime.utcnow()

            # Create notification
            notif = Notification(
                tenant_id=tenant_id,
                type="info",
                title="Embeddings Rebuilt",
                message=f"Successfully rebuilt embeddings for {len(docs)} knowledge documents."
            )
            db.add(notif)
            db.commit()

            return {"tenant_id": tenant_id, "status": "success", "docs_rebuilt": len(docs)}
        except Exception as e:
            db.rollback()
            log.error(f"Error rebuilding embeddings for tenant {tenant_id}: {e}")
            
            # Record failure
            metadata.status = "failed"
            notif = Notification(
                tenant_id=tenant_id,
                type="error",
                title="Embedding Rebuild Failed",
                message=f"System error: {str(e)}"
            )
            db.add(notif)
            db.commit()
            raise self.retry(exc=e, countdown=60)
