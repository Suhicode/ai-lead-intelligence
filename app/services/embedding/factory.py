import os
from .openai_provider import OpenAIEmbeddingProvider
from .local_provider import LocalEmbeddingProvider
from .openrouter_provider import OpenRouterEmbeddingProvider

_PROVIDER_INSTANCE = None

def get_embedding_provider():
    global _PROVIDER_INSTANCE
    if _PROVIDER_INSTANCE is not None:
        return _PROVIDER_INSTANCE

    provider = os.getenv("EMBEDDING_PROVIDER", "openai")

    if provider == "local":
        _PROVIDER_INSTANCE = LocalEmbeddingProvider()
    elif provider == "openrouter":
        _PROVIDER_INSTANCE = OpenRouterEmbeddingProvider()
    else:
        _PROVIDER_INSTANCE = OpenAIEmbeddingProvider()
        
    return _PROVIDER_INSTANCE
