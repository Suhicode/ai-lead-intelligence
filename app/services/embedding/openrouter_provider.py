import os
import httpx
from typing import List
from .base import BaseEmbeddingProvider

class OpenRouterEmbeddingProvider(BaseEmbeddingProvider):

    def __init__(self):
        self.api_key = os.getenv("OPENROUTER_API_KEY")
        self.url = "https://openrouter.ai/api/v1/embeddings"
        print("OPENROUTER KEY:", self.api_key)


    def generate_embedding(self, text: str) -> List[float]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        data = {
            "model": "text-embedding-3-small",  # or any supported embedding model
            "input": text
        }

        response = httpx.post(self.url, json=data, headers=headers, timeout=30)
        response.raise_for_status()

        resp = response.json()
        return resp["data"][0]["embedding"]
        