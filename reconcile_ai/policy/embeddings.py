"""Local Ollama adapter shared by policy ingestion and retrieval."""

import math
import os


MODEL = "qwen3-embedding:0.6b"
DIMENSION = 1024


def validate_vector(vector):
    if not isinstance(vector, list) or len(vector) != DIMENSION:
        raise ValueError("Expected a 1024-dimensional embedding")
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in vector):
        raise ValueError("Embedding contains invalid numeric values")
    if not any(vector):
        raise ValueError("Embedding must be nonzero")
    return vector


class PolicyEmbeddings:
    async def aembed_documents(self, texts):
        if not isinstance(texts, list) or any(not isinstance(text, str) or not text.strip() for text in texts):
            raise ValueError("Embedding inputs must be nonempty text")
        if not texts:
            return []
        import httpx

        endpoint = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/") + "/api/embed"
        result = []
        async with httpx.AsyncClient(timeout=300) as client:
            for start in range(0, len(texts), 8):
                batch = texts[start:start + 8]
                response = await client.post(endpoint, json={"model": MODEL, "input": batch, "truncate": False})
                response.raise_for_status()
                vectors = response.json().get("embeddings")
                if not isinstance(vectors, list) or len(vectors) != len(batch):
                    raise ValueError("Embedding response count differs from input count")
                result.extend(validate_vector(vector) for vector in vectors)
        return result

    async def aembed_query(self, question):
        return (await self.aembed_queries([question]))[0]

    async def aembed_queries(self, questions):
        if any(not isinstance(question, str) or not question.strip() for question in questions):
            raise ValueError("Policy query must be nonempty text")
        prefix = "Instruct: Retrieve relevant demo financial policy sections for the question.\nQuery: "
        return await self.aembed_documents([prefix + question.strip() for question in questions])
