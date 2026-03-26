"""
KnowledgeBase Model — v2
=========================
Added:
  - source_type:  'website' | 'pdf' | 'docx' | 'csv' | 'manual'
  - source_name:  original filename or URL crawled
  - chunk_id:     position of chunk within the original document (0-indexed)
  - chunk_hash:   SHA-256 of content for deduplication
  - metadata_:    JSON blob for arbitrary key-value metadata
These fields satisfy the "source-aware, metadata-filterable" retrieval requirement.
"""
from sqlalchemy import Column, Integer, String, Text, ForeignKey, DateTime, JSON, Index
from sqlalchemy.orm import relationship
from datetime import datetime
from .base import Base


class KnowledgeBase(Base):
    __tablename__ = "knowledge_base"

    id          = Column(Integer, primary_key=True, index=True)
    tenant_id   = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)

    # Content
    title       = Column(String(500), nullable=False)
    content     = Column(Text, nullable=False)

    # ── Source-awareness (design constraint) ──────────────────────────────────
    # 'website' | 'pdf' | 'docx' | 'csv' | 'manual'
    source_type = Column(String(50), nullable=False, default="manual", index=True)
    # Original filename (e.g. "product_brochure.pdf") or URL crawled
    source_name = Column(String(500), nullable=True, index=True)
    # Position of this chunk within the source document (0-indexed)
    chunk_id    = Column(Integer, nullable=True, default=0)
    # SHA-256 of content — used for deduplication on re-ingestion
    chunk_hash  = Column(String(64), nullable=True, index=True)

    # ── Arbitrary metadata for filtering ──────────────────────────────────────
    # Examples: {"page": 3, "section": "pricing", "crawl_depth": 2}
    metadata_   = Column("metadata", JSON, nullable=True, default=dict)

    # Embedding stored as JSON (compatible with SQLite + Postgres)
    # For Postgres: migrate to pgvector VECTOR column for ANN indexing
    embedding   = Column(JSON, nullable=True)

    created_at  = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at  = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tenant      = relationship("Tenant")

    # Composite index: common retrieval pattern = tenant + source_type filter
    __table_args__ = (
        Index("ix_kb_tenant_source", "tenant_id", "source_type"),
        Index("ix_kb_tenant_chunk",  "tenant_id", "chunk_hash"),
    )

    def __repr__(self):
        return (
            f"<KnowledgeBase id={self.id} tenant={self.tenant_id} "
            f"source={self.source_type}:{self.source_name} chunk={self.chunk_id}>"
        )
