"""
pgvector-Aware Similarity Service — v3
========================================
Dual-mode retrieval:
  - SQLite/dev:  numpy cosine similarity loop (in-memory, accurate)
  - Postgres:    pgvector ANN with IVFFLAT index (O(log n), production)

The mode is detected automatically from DATABASE_URL.

pgvector Migration Path:
  1. pip install pgvector
  2. ALTER embedding column to vector(N) — see migrate_to_pgvector.sql
  3. CREATE INDEX CONCURRENTLY ... USING ivfflat (embedding vector_cosine_ops)
  4. Set PGVECTOR_ENABLED=true in .env
  5. This service auto-uses pgvector when the flag is set

Performance:
  numpy loop:   O(N × D) — fine for N < 100k chunks
  pgvector ANN: O(log N) — required for N > 100k chunks
  Recall@10 for IVFFLAT(lists=100): ~95% at 1M rows

ANN Tuning:
  lists  = rows / 1000        (at creation time)
  probes = lists / 10         (at query time via SET ivfflat.probes)
  For 100k rows: lists=100, probes=10
  For 1M rows:   lists=1000, probes=50
"""
from __future__ import annotations

import json
import logging
import os
from typing import Optional
import random

import numpy as np
from sqlalchemy import and_, text
from sqlalchemy.orm import Session

from app.models.knowledge import KnowledgeBase

log = logging.getLogger(__name__)

# ── Mode detection ────────────────────────────────────────────────────────────
_DATABASE_URL   = os.getenv("DATABASE_URL", "sqlite:///./ai_lead.db")
_IS_POSTGRES    = _DATABASE_URL.startswith("postgresql")
_PGVECTOR_ON    = os.getenv("PGVECTOR_ENABLED", "false").lower() == "true"
USE_PGVECTOR    = _IS_POSTGRES and _PGVECTOR_ON

log.info("similarity_service.mode=%s", "pgvector" if USE_PGVECTOR else "numpy")


# ── Result object ─────────────────────────────────────────────────────────────

class RetrievalResult:
    """Rich retrieval result with full source metadata."""
    def __init__(self, kb: KnowledgeBase, score: float):
        self.id          = kb.id
        self.title       = kb.title
        self.content     = kb.content
        self.source_type = kb.source_type
        self.source_name = kb.source_name
        self.chunk_id    = kb.chunk_id
        self.metadata    = kb.metadata_ or {}
        self.score       = score
        self.kb          = kb

    def to_dict(self) -> dict:
        return {
            "id":          self.id,
            "title":       self.title,
            "content":     self.content,
            "source_type": self.source_type,
            "source_name": self.source_name,
            "chunk_id":    self.chunk_id,
            "score":       round(self.score, 4),
            "metadata":    self.metadata,
        }


# ── Core service ──────────────────────────────────────────────────────────────

class SimilarityService:

    # ── numpy path (SQLite + Postgres without pgvector) ──────────────────────

    @staticmethod
    def _cosine(vec1: np.ndarray, vec2: np.ndarray) -> float:
        n1, n2 = np.linalg.norm(vec1), np.linalg.norm(vec2)
        return float(np.dot(vec1, vec2) / (n1 * n2)) if n1 and n2 else 0.0

    @staticmethod
    def _parse_emb(raw) -> np.ndarray:
        if raw is None:        return np.zeros(1)
        if isinstance(raw, list): return np.array(raw, dtype=float)
        if isinstance(raw, str):
            try:               return np.array(json.loads(raw), dtype=float)
            except Exception:  return np.zeros(1)
        return np.zeros(1)

    @staticmethod
    def _numpy_search(
        db:          Session,
        query_vec:   np.ndarray,
        filters:     list,
        top_k:       int,
        min_score:   float,
    ) -> list[RetrievalResult]:
        items = db.query(KnowledgeBase).filter(and_(*filters)).all()
        results = []
        for kb in items:
            sv = SimilarityService._parse_emb(kb.embedding)
            if sv.shape != query_vec.shape:
                continue
            score = SimilarityService._cosine(query_vec, sv)
            if score >= min_score:
                results.append(RetrievalResult(kb, score))
        results.sort(key=lambda r: r.score, reverse=True)
        return results[:top_k]

    # ── pgvector path (Postgres + pgvector extension) ─────────────────────────

    @staticmethod
    def _pgvector_search(
        db:          Session,
        query_vec:   list[float],
        tenant_id:   int,
        top_k:       int,
        min_score:   float,
        source_type: Optional[str],
        source_name: Optional[str],
    ) -> list[RetrievalResult]:
        """
        ANN cosine similarity using pgvector <=> operator.

        SQL generated (simplified):
            SET LOCAL ivfflat.probes = 10;
            SELECT *, 1 - (embedding <=> '[...]'::vector) AS score
            FROM knowledge_base
            WHERE tenant_id = :tid
              AND embedding IS NOT NULL
              AND 1 - (embedding <=> '[...]'::vector) >= :min_score
            ORDER BY embedding <=> '[...]'::vector
            LIMIT :top_k;

        The <=> operator computes cosine DISTANCE (0=identical, 2=opposite).
        Score = 1 - distance  (higher = more similar, range 0–1).
        """
        # Tune ANN probe count (probes = lists/10, capped at 50)
        db.execute(text("SET LOCAL ivfflat.probes = 10"))

        vec_str = "[" + ",".join(f"{v:.8f}" for v in query_vec) + "]"

        where_clauses = ["kb.tenant_id = :tenant_id", "kb.embedding IS NOT NULL"]
        params: dict = {"tenant_id": tenant_id, "top_k": top_k, "vec": vec_str}

        if source_type:
            where_clauses.append("kb.source_type = :source_type")
            params["source_type"] = source_type
        if source_name:
            where_clauses.append("kb.source_name = :source_name")
            params["source_name"] = source_name

        where_str = " AND ".join(where_clauses)
        sql = text(f"""
            SELECT kb.id,
                   1 - (kb.embedding::vector <=> CAST(:vec AS vector)) AS score
            FROM knowledge_base kb
            WHERE {where_str}
            ORDER BY kb.embedding::vector <=> CAST(:vec AS vector)
            LIMIT :top_k
        """)

        rows = db.execute(sql, params).fetchall()
        results = []
        for row in rows:
            if row.score < min_score:
                continue
            kb = db.get(KnowledgeBase, row.id)
            if kb:
                results.append(RetrievalResult(kb, float(row.score)))

        log.debug(
            "pgvector.search tenant=%d results=%d top_score=%.3f",
            tenant_id, len(results),
            results[0].score if results else 0.0,
        )
        return results

    # ── Public API ────────────────────────────────────────────────────────────

    @staticmethod
    def find_similar_knowledge(
        db:              Session,
        query_embedding: list[float],
        tenant_id:       int,
        top_k:           int = 5,
        source_type:     Optional[str] = None,
        source_name:     Optional[str] = None,
        min_score:       float = 0.0,
        deterministic:   bool = True,
        seed:            Optional[int] = None,
    ) -> list[RetrievalResult]:
        """
        Cosine similarity retrieval with optional metadata filtering.
        Automatically uses pgvector ANN if PGVECTOR_ENABLED=true, else numpy.

        Args:
            source_type: filter to 'website'|'pdf'|'docx'|'csv'|'manual'
            source_name: filter to a specific filename or URL
            min_score:   discard results below this cosine similarity threshold
            deterministic: if False, fetches top 20 and randomly samples top_k
            seed: random seed for reproducibility per lead when deterministic is False
        """
        fetch_k = top_k if deterministic else max(top_k, 20)
        
        if USE_PGVECTOR:
            results = SimilarityService._pgvector_search(
                db, query_embedding, tenant_id, fetch_k,
                min_score, source_type, source_name,
            )
        else:
            # numpy path
            query_vec = np.array(query_embedding, dtype=float)
            filters = [
                KnowledgeBase.tenant_id == tenant_id,
                KnowledgeBase.embedding.isnot(None),
            ]
            if source_type: filters.append(KnowledgeBase.source_type == source_type)
            if source_name: filters.append(KnowledgeBase.source_name == source_name)
    
            results = SimilarityService._numpy_search(db, query_vec, filters, fetch_k, min_score)
            log.info(
                "similarity.numpy tenant=%d candidates_scanned=all results=%d "
                "source=%s top_score=%.3f",
                tenant_id, len(results), source_type or "all",
                results[0].score if results else 0.0,
            )

        if not deterministic and len(results) > top_k:
            rng = random.Random(seed) if seed is not None else random
            results = rng.sample(results, top_k)
            # Re-sort to put best matches first after random sampling
            results.sort(key=lambda x: x.score, reverse=True)
            
        return results

    @staticmethod
    def get_context_for_rag(
        db:              Session,
        query_embedding: list[float],
        tenant_id:       int,
        top_k:           int = 5,
        source_type:     Optional[str] = None,
        min_score:       float = 0.15,
        deterministic:   bool = True,
        seed:            Optional[int] = None,
    ) -> str:
        """
        Retrieve top-K chunks and format as LLM-ready context string.
        Labels each chunk's source so the LLM can cite provenance.
        """
        results = SimilarityService.find_similar_knowledge(
            db=db, query_embedding=query_embedding, tenant_id=tenant_id,
            top_k=top_k, source_type=source_type, min_score=min_score,
            deterministic=deterministic, seed=seed
        )
        if not results:
            return "No relevant knowledge base context found."

        sections = []
        for r in results:
            label = f"[{r.source_type.upper()}] {r.source_name or r.title}"
            sections.append(
                f"--- {label} (relevance: {r.score:.2f}) ---\n{r.content}"
            )
        return "\n\n".join(sections)


# ── pgvector DDL (copy-paste into Alembic migration) ─────────────────────────
PGVECTOR_MIGRATION_SQL = """
-- Step 1: Enable extension (run once as superuser)
CREATE EXTENSION IF NOT EXISTS vector;

-- Step 2: Add vector column (dimension must match your embedding model)
--   sentence-transformers all-MiniLM-L6-v2 → 384 dims
--   text-embedding-3-small                  → 1536 dims
--   text-embedding-3-large                  → 3072 dims
ALTER TABLE knowledge_base
    ADD COLUMN embedding_vec vector(384);   -- ← change dim to match your model

-- Step 3: Backfill from JSON column
UPDATE knowledge_base
SET embedding_vec = embedding::vector
WHERE embedding IS NOT NULL;

-- Step 4: Create IVFFLAT ANN index
--   lists = sqrt(row_count) — tune for your data size
--   For 100k rows: lists=100 | For 1M rows: lists=1000
CREATE INDEX CONCURRENTLY ix_kb_embedding_ivfflat
ON knowledge_base
USING ivfflat (embedding_vec vector_cosine_ops)
WITH (lists = 100);

-- Step 5: Set probes at query time (in SimilarityService._pgvector_search)
-- SET LOCAL ivfflat.probes = 10;  -- ~10% of lists

-- Step 6: Drop old JSON column (after verifying correctness)
-- ALTER TABLE knowledge_base DROP COLUMN embedding;
-- ALTER TABLE knowledge_base RENAME COLUMN embedding_vec TO embedding;

-- Step 7: Enable PGVECTOR_ENABLED=true in .env
"""
