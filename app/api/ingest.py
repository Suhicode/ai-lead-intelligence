"""
Ingestion API
==============
Endpoints for:
  1. POST /ingest/file          — Upload PDF, DOCX, or CSV into knowledge base
  2. POST /ingest/crawl         — Crawl our product website into knowledge base
  3. GET  /ingest/status        — List all ingested sources for a tenant
  4. DELETE /ingest/source      — Remove all chunks from a specific source
"""
import asyncio
import logging
from typing import Optional, Literal
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.db.session import get_db
from app.core.database import SessionLocal
from app.models.knowledge import KnowledgeBase
from app.models.tenant import Tenant
from app.services.ingestion.file_ingestor import FileIngestor
from app.services.ingestion.website_crawler import OurWebsiteCrawler
from app.agents.icp_agent import invalidate_icp_cache

log = logging.getLogger(__name__)
router = APIRouter(prefix="/ingest", tags=["Ingestion"])

# Allowed MIME types → source_type mapping
_ALLOWED_TYPES: dict[str, str] = {
    "application/pdf":                                                          "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/msword":                                                       "docx",
    "text/csv":                                                                 "csv",
    "application/csv":                                                          "csv",
    "text/plain":                                                               "csv",  # plain text treated as CSV
}

_ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc", ".csv", ".txt"}
_MAX_FILE_SIZE      = 10 * 1024 * 1024  # 10 MB


def _infer_source_type(filename: str, content_type: str) -> Optional[str]:
    """Determine source_type from extension (preferred) or MIME type."""
    import os
    ext = os.path.splitext(filename.lower())[1]
    if ext == ".pdf":
        return "pdf"
    if ext in {".docx", ".doc"}:
        return "docx"
    if ext in {".csv", ".txt"}:
        return "csv"
    return _ALLOWED_TYPES.get(content_type)


# ── 1. File upload endpoint ────────────────────────────────────────────────────

@router.post("/file", summary="Upload PDF / DOCX / CSV into knowledge base")
async def ingest_file(
    tenant_id:  int         = Form(..., description="Tenant ID"),
    title:      Optional[str] = Form(None, description="Optional document title"),
    chunk_size: int         = Form(800,  description="Characters per chunk (200–2000)"),
    overlap:    int         = Form(100,  description="Overlap between chunks (0–300)"),
    file:       UploadFile  = File(..., description="PDF, DOCX, or CSV file"),
    db: Session = Depends(get_db),
):
    """
    Upload a document and ingest it into the knowledge base.

    - Validates file type and size
    - Chunks the content
    - Generates embeddings for each chunk
    - Deduplicates: re-uploading the same file skips unchanged chunks
    - Busts the ICP cache so the tenant's ICP is re-extracted with the new knowledge

    Returns a summary of chunks processed/inserted/skipped.
    """
    # Validate tenant
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail=f"Tenant {tenant_id} not found")

    # Validate file type
    source_type = _infer_source_type(file.filename or "", file.content_type or "")
    if not source_type:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported file type '{file.content_type}'. "
                   f"Allowed: PDF, DOCX, CSV. "
                   f"Got filename='{file.filename}'"
        )

    # Validate chunk params
    chunk_size = max(200, min(chunk_size, 2000))
    overlap    = max(0,   min(overlap,    300))

    # Read file bytes
    file_bytes = await file.read()
    if len(file_bytes) > _MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"File too large: {len(file_bytes) // 1024}KB. Max: {_MAX_FILE_SIZE // 1024}KB"
        )
    if not file_bytes:
        raise HTTPException(status_code=422, detail="File is empty")

    log.info(
        "ingest.file tenant_id=%d filename='%s' type=%s size=%dKB",
        tenant_id, file.filename, source_type, len(file_bytes) // 1024
    )

    # Run ingestion in a thread (CPU-bound parsing + embedding)
    def _run_ingestion():
        with SessionLocal() as thread_db:
            ingestor = FileIngestor(thread_db)
            result = ingestor.ingest(
                file_bytes  = file_bytes,
                filename    = file.filename or "upload",
                source_type = source_type,
                tenant_id   = tenant_id,
                title       = title,
                chunk_size  = chunk_size,
                overlap     = overlap,
            )
            return result

    try:
        summary = await asyncio.to_thread(_run_ingestion)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ingestion failed: {e}")

    # Bust ICP cache — new knowledge changes the ICP profile
    if summary["chunks_inserted"] > 0:
        invalidate_icp_cache(tenant_id)

    if summary["errors"]:
        log.warning(
            "ingest.partial tenant_id=%d filename='%s' errors=%s",
            tenant_id, file.filename, summary["errors"]
        )

    return {
        "status":           "success" if not summary["errors"] else "partial",
        "tenant_id":        tenant_id,
        "filename":         file.filename,
        "source_type":      source_type,
        "chunks_processed": summary["chunks_processed"],
        "chunks_inserted":  summary["chunks_inserted"],
        "chunks_skipped":   summary["chunks_skipped"],
        "icp_cache_reset":  summary["chunks_inserted"] > 0,
        "errors":           summary["errors"],
    }


# ── 2. Website crawl endpoint ─────────────────────────────────────────────────

@router.post("/crawl", summary="Crawl our product website into knowledge base")
async def crawl_our_website(
    tenant_id:  int           = Form(...,  description="Tenant ID"),
    start_url:  str           = Form(...,  description="URL to start crawling from (our product site)"),
    max_pages:  int           = Form(20,   description="Max pages to crawl (1-50)"),
    chunk_size: int           = Form(800,  description="Characters per chunk"),
    overlap:    int           = Form(100,  description="Overlap between chunks"),
    db: Session = Depends(get_db),
):
    """
    Crawl OUR product website and ingest all pages into the knowledge base.

    This is the primary way to build our knowledge base from our own website.
    The crawler:
    - Uses Playwright (JS-rendered content)
    - BFS traversal within the same domain
    - Skips non-content pages (login, admin, assets)
    - Deduplicates chunks via SHA-256 hash
    - Re-crawling is safe and idempotent

    Returns a summary of pages crawled and chunks inserted.
    """
    # Validate tenant
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail=f"Tenant {tenant_id} not found")

    # Validate inputs
    if not start_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="start_url must begin with http:// or https://")

    max_pages  = max(1,   min(max_pages,  50))
    chunk_size = max(200, min(chunk_size, 2000))
    overlap    = max(0,   min(overlap,    300))

    log.info(
        "ingest.crawl_start tenant_id=%d url='%s' max_pages=%d",
        tenant_id, start_url, max_pages
    )

    # Run in thread (Playwright is async but OurWebsiteCrawler is awaitable)
    async def _run_crawl():
        with SessionLocal() as thread_db:
            crawler = OurWebsiteCrawler(thread_db)
            return await crawler.crawl(
                start_url  = start_url,
                tenant_id  = tenant_id,
                max_pages  = max_pages,
                chunk_size = chunk_size,
                overlap    = overlap,
            )

    try:
        summary = await _run_crawl()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Crawl failed: {e}")

    # Bust ICP cache
    if summary["chunks_inserted"] > 0:
        invalidate_icp_cache(tenant_id)

    return {
        "status":          "success" if not summary["errors"] else "partial",
        "tenant_id":       tenant_id,
        "start_url":       start_url,
        "pages_crawled":   summary["pages_crawled"],
        "pages_skipped":   summary["pages_skipped"],
        "chunks_inserted": summary["chunks_inserted"],
        "icp_cache_reset": summary["chunks_inserted"] > 0,
        "errors":          summary["errors"][:10],  # cap error list in response
    }


# ── 3. Ingestion status (per tenant) ─────────────────────────────────────────

@router.get("/status", summary="List all ingested sources for a tenant")
def ingestion_status(tenant_id: int, db: Session = Depends(get_db)):
    """
    Show all knowledge sources for a tenant grouped by source_type and source_name.
    Useful for the dashboard to show what's been ingested and when.
    """
    rows = (
        db.query(
            KnowledgeBase.source_type,
            KnowledgeBase.source_name,
            func.count(KnowledgeBase.id).label("chunk_count"),
            func.sum(func.length(KnowledgeBase.content)).label("total_chars"),
            func.max(KnowledgeBase.created_at).label("last_updated"),
        )
        .filter(KnowledgeBase.tenant_id == tenant_id)
        .group_by(KnowledgeBase.source_type, KnowledgeBase.source_name)
        .order_by(func.max(KnowledgeBase.created_at).desc())
        .all()
    )

    total_chunks = sum(r.chunk_count for r in rows)

    return {
        "tenant_id":    tenant_id,
        "total_chunks": total_chunks,
        "sources": [
            {
                "source_type":  r.source_type,
                "source_name":  r.source_name,
                "chunk_count":  r.chunk_count,
                "total_chars":  r.total_chars,
                "last_updated": r.last_updated.isoformat() if r.last_updated else None,
            }
            for r in rows
        ],
    }


# ── 4. Delete all chunks from a source ────────────────────────────────────────

@router.delete("/source", summary="Remove all chunks from a specific source")
def delete_source(
    tenant_id:   int,
    source_name: str,
    db: Session = Depends(get_db),
):
    """
    Delete all knowledge chunks derived from a specific source file or URL.
    This allows re-ingesting an updated version of a document cleanly.
    """
    deleted = (
        db.query(KnowledgeBase)
        .filter(
            KnowledgeBase.tenant_id   == tenant_id,
            KnowledgeBase.source_name == source_name,
        )
        .delete(synchronize_session="fetch")
    )
    db.commit()

    if deleted > 0:
        invalidate_icp_cache(tenant_id)

    log.info(
        "ingest.source_deleted tenant_id=%d source='%s' chunks_deleted=%d",
        tenant_id, source_name, deleted
    )

    return {
        "status":         "deleted",
        "tenant_id":      tenant_id,
        "source_name":    source_name,
        "chunks_deleted": deleted,
        "icp_cache_reset": deleted > 0,
    }
