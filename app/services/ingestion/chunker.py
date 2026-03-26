"""
Text Chunker
=============
Splits long document text into overlapping chunks suitable for embedding.

Strategy:
  - Fixed-size chunking with configurable overlap
  - Respects sentence/paragraph boundaries when possible
  - Returns list of (chunk_text, chunk_index) tuples

Usage:
    chunks = chunk_text(long_text, chunk_size=800, overlap=100)
"""
import re
from typing import Generator


def chunk_text(
    text: str,
    chunk_size: int = 800,
    overlap: int = 100,
) -> Generator[tuple[str, int], None, None]:
    """
    Split text into chunks of ~chunk_size characters with `overlap` char overlap.

    Yields:
        (chunk_text, chunk_index) tuples
    """
    text = text.strip()
    if not text:
        return

    # Normalise whitespace
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)

    # Split on paragraph boundaries first (better semantic coherence)
    paragraphs = re.split(r'\n\n+', text)

    current_chunk = ""
    chunk_index = 0

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        # If paragraph fits in remaining chunk space, add it
        if len(current_chunk) + len(para) + 2 <= chunk_size:
            current_chunk = (current_chunk + "\n\n" + para).strip()
        else:
            # Flush current chunk if it has content
            if current_chunk:
                yield (current_chunk, chunk_index)
                chunk_index += 1
                # Overlap: carry last `overlap` chars into next chunk
                current_chunk = current_chunk[-overlap:] + "\n\n" + para
            else:
                # Paragraph itself is larger than chunk_size — split by sentence
                sentences = re.split(r'(?<=[.!?])\s+', para)
                for sent in sentences:
                    if len(current_chunk) + len(sent) + 1 <= chunk_size:
                        current_chunk = (current_chunk + " " + sent).strip()
                    else:
                        if current_chunk:
                            yield (current_chunk, chunk_index)
                            chunk_index += 1
                            current_chunk = current_chunk[-overlap:] + " " + sent
                        else:
                            # Single sentence exceeds chunk_size — hard split
                            for i in range(0, len(sent), chunk_size - overlap):
                                yield (sent[i:i + chunk_size], chunk_index)
                                chunk_index += 1
                            current_chunk = ""

    # Final remaining chunk
    if current_chunk.strip():
        yield (current_chunk.strip(), chunk_index)
