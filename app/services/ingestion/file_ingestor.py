"""
File Ingestor Service — v2 (Phase 4 Multi-Modal)
==================================================
Supported formats:
  - PDF:  PyMuPDF (fitz)
  - DOCX: python-docx
  - CSV:  pandas
  - TXT:  native
  - HTML: BeautifulSoup

Phase 4 upgrades:
  - TXT + HTML extraction added
  - Rich metadata schema: tenant_id, file_type, file_name,
    embedding_version, uploaded_at, section_title
  - Smart chunking: recursive paragraph → sentence → hard split
  - 100-token overlap preserved across all split levels
  - Deduplication via chunk_hash per tenant
"""
import hashlib
import io
import logging
from datetime import datetime, timezone
from typing import BinaryIO, Literal

from sqlalchemy.orm import Session

from app.models.knowledge import KnowledgeBase
from app.services.embedding.factory import get_embedding_provider
from app.services.ingestion.chunker import chunk_text

log = logging.getLogger(__name__)

# Embedding version — bump when switching embedding models
_EMBEDDING_VERSION = "v1-minilm-384"

SourceType = Literal["pdf", "docx", "csv", "txt", "html"]


# ── Text extractors ───────────────────────────────────────────────────────────

def _extract_pdf(file_bytes: bytes) -> str:
    """Extract text from a PDF using PyMuPDF (fitz)."""
    try:
        import fitz  # PyMuPDF
    except ImportError:
        raise RuntimeError("PyMuPDF not installed — run: pip install pymupdf")

    doc = fitz.open(stream=file_bytes, filetype="pdf")
    pages = []
    for page in doc:
        text = page.get_text("text")
        if text.strip():
            pages.append(text.strip())
    doc.close()
    return "\n\n".join(pages)


def _extract_docx(file_bytes: bytes) -> str:
    """Extract text from a DOCX using python-docx."""
    try:
        from docx import Document
    except ImportError:
        raise RuntimeError("python-docx not installed — run: pip install python-docx")

    doc = Document(io.BytesIO(file_bytes))
    paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    return "\n\n".join(paragraphs)


def _extract_csv(file_bytes: bytes) -> str:
    """
    Convert CSV to readable text for embedding.
    Strategy: each row becomes one knowledge sentence.
    """
    try:
        import pandas as pd
    except ImportError:
        raise RuntimeError("pandas not installed — run: pip install pandas")

    df = pd.read_csv(io.BytesIO(file_bytes))

    rows = []
    for _, row in df.iterrows():
        row_text = " | ".join(f"{col}: {val}" for col, val in row.items() if str(val).strip())
        if row_text:
            rows.append(row_text)

    return "\n".join(rows)


def _extract_txt(file_bytes: bytes) -> str:
    """Extract text from a plain text file."""
    for enc in ("utf-8", "latin-1", "cp1252"):
        try:
            return file_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return file_bytes.decode("utf-8", errors="replace")


def _extract_html(file_bytes: bytes) -> str:
    """
    Extract visible text from HTML using BeautifulSoup.
    Strips script, style, nav, footer tags before extraction.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        raise RuntimeError("beautifulsoup4 not installed — run: pip install beautifulsoup4")

    soup = BeautifulSoup(file_bytes, "html.parser")
    # Remove non-content tags
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


def _extract_section_title(chunk_text: str) -> str:
    """
    Heuristic: extract likely section title from the first non-empty line
    if it is short (<= 80 chars) and doesn't end with a period.
    """
    lines = [l.strip() for l in chunk_text.splitlines() if l.strip()]
    if lines and len(lines[0]) <= 80 and not lines[0].endswith("."):
        return lines[0]
    return ""




# ── Ingestion service ─────────────────────────────────────────────────────────

class FileIngestor:
    """
    Ingest a file into the knowledge base for a tenant.

    Usage:
        ingestor = FileIngestor(db)
        result = ingestor.ingest(
            file_bytes  = await file.read(),
            filename    = file.filename,
            source_type = "pdf",
            tenant_id   = 1,
            chunk_size  = 800,
            overlap     = 100,
        )
    """

    def __init__(self, db: Session):
        self.db = db
        self.embedder = get_embedding_provider()

    def ingest(
        self,
        file_bytes:  bytes,
        filename:    str,
        source_type: SourceType,
        tenant_id:   int,
        title:       str | None = None,
        chunk_size:  int = 800,
        overlap:     int = 100,
    ) -> dict:
        """
        Extract, chunk, embed, and store a file into the knowledge base.

        Returns a summary dict:
          {
            "filename": "...",
            "source_type": "...",
            "chunks_processed": N,
            "chunks_inserted":  M,
            "chunks_skipped":   K,   # skipped if identical hash already exists
            "errors": [...]
          }
        """
        summary = {
            "filename":         filename,
            "source_type":      source_type,
            "chunks_processed": 0,
            "chunks_inserted":  0,
            "chunks_skipped":   0,
            "errors":           [],
        }

        # Step 1: Extract raw text
        extractor = _EXTRACTORS.get(source_type)
        if not extractor:
            summary["errors"].append(f"Unsupported source_type: {source_type}")
            return summary

        try:
            raw_text = extractor(file_bytes)
        except Exception as e:
            summary["errors"].append(f"Text extraction failed: {e}")
            log.error("ingest.extract_fail file=%s err=%s", filename, e)
            return summary

        if not raw_text.strip():
            summary["errors"].append("No text content extracted from file")
            return summary

        log.info("ingest.extracted file=%s chars=%d", filename, len(raw_text))

        # Step 2: Chunk the text
        chunks = list(chunk_text(raw_text, chunk_size=chunk_size, overlap=overlap))
        summary["chunks_processed"] = len(chunks)
        log.info("ingest.chunked file=%s chunks=%d", filename, len(chunks))

        # Step 3: For each chunk: hash → dedup check → embed → store
        doc_title = title or filename

        for chunk_content, chunk_idx in chunks:
            chunk_hash = hashlib.sha256(chunk_content.encode()).hexdigest()

            # Deduplication: skip if identical chunk already exists for this tenant
            existing = self.db.query(KnowledgeBase).filter(
                KnowledgeBase.tenant_id == tenant_id,
                KnowledgeBase.chunk_hash == chunk_hash,
            ).first()

            if existing:
                summary["chunks_skipped"] += 1
                log.debug("ingest.chunk_skip hash=%s chunk=%d", chunk_hash[:8], chunk_idx)
                continue

            # Generate embedding
            try:
                embedding = self.embedder.generate_embedding(chunk_content)
            except Exception as e:
                summary["errors"].append(f"Embedding failed for chunk {chunk_idx}: {e}")
                log.warning("ingest.embed_fail chunk=%d err=%s", chunk_idx, e)
                continue

            # Build Phase 4 rich metadata schema
            section_title = _extract_section_title(chunk_content)
            chunk_metadata = {
                "tenant_id":         str(tenant_id),
                "file_type":         source_type,
                "file_name":         filename,
                "embedding_version": _EMBEDDING_VERSION,
                "uploaded_at":       datetime.now(timezone.utc).isoformat(),
                "section_title":     section_title,
                "chunk_index":       chunk_idx,
                "total_chars":       len(chunk_content),
            }

            # Persist to knowledge base
            kb_entry = KnowledgeBase(
                tenant_id=tenant_id,
                title=f"{doc_title} [chunk {chunk_idx + 1}]",
                content=chunk_content,
                source_type=source_type,
                source_name=filename,
                chunk_id=chunk_idx,
                chunk_hash=chunk_hash,
                embedding=embedding,
                metadata_=chunk_metadata,
            )
            self.db.add(kb_entry)
            summary["chunks_inserted"] += 1

        # Single commit for all chunks
        try:
            self.db.commit()
        except Exception as e:
            self.db.rollback()
            summary["errors"].append(f"DB commit failed: {e}")
            log.error("ingest.commit_fail file=%s err=%s", filename, e)

        log.info(
            "ingest.done file=%s inserted=%d skipped=%d errors=%d",
            filename,
            summary["chunks_inserted"],
            summary["chunks_skipped"],
            len(summary["errors"]),
        )
        return summary
