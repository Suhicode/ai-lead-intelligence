import os
from openai import OpenAI
from typing import List
from .base import BaseEmbeddingProvider

class OpenAIEmbeddingProvider(BaseEmbeddingProvider):

    def __init__(self):
        self.client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

    def generate_embedding(self, text: str) -> List[float]:
        response = self.client.embeddings.create(
            model="text-embedding-3-small",
            input=text
        )
        return response.data[0].embedding
