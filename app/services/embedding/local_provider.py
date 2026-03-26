"""
Singleton-cached local embedding provider.
sentence-transformers loads a ~90MB model — we load it ONCE at startup
and reuse it for every request (thread-safe, read-only after load).
"""
from typing import List
from .base import BaseEmbeddingProvider

_model_instance = None  # module-level singleton

def _get_model():
    global _model_instance
    if _model_instance is None:
        from sentence_transformers import SentenceTransformer
        _model_instance = SentenceTransformer("all-MiniLM-L6-v2")
    return _model_instance


class LocalEmbeddingProvider(BaseEmbeddingProvider):

    def generate_embedding(self, text: str) -> List[float]:
        model = _get_model()
        embedding = model.encode(text, convert_to_numpy=True)
        return embedding.tolist()