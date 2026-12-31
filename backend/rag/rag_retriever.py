import math
import os
import uuid
from dotenv import load_dotenv
from google.genai import types
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels
from core.gemini_client import get_gemini_client

load_dotenv()

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
COLLECTION_NAME = "memories"
EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIM = 384


def normalize_vector(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    if norm == 0:
        return values
    return [v / norm for v in values]


class RAGRetriever:
    def __init__(self):
        self.client = None
        self._init_qdrant()

    def _init_qdrant(self):
        if not QDRANT_URL:
            print("Warning: QDRANT_URL is not set. Qdrant retriever will be disabled.")
            return

        try:
            self.client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=3.0)
            if not self.client.collection_exists(COLLECTION_NAME):
                self.client.create_collection(
                    collection_name=COLLECTION_NAME,
                    vectors_config=qmodels.VectorParams(
                        size=EMBEDDING_DIM,
                        distance=qmodels.Distance.EUCLID,
                    ),
                )
                print(f"Created Qdrant collection: {COLLECTION_NAME}")

            # Ensure payload indexes exist for fast multi-tenant filtering
            for field, schema in (("type", qmodels.PayloadSchemaType.KEYWORD), ("user_id", qmodels.PayloadSchemaType.INTEGER)):
                try:
                    self.client.create_payload_index(
                        collection_name=COLLECTION_NAME,
                        field_name=field,
                        field_schema=schema,
                    )
                except Exception:
                    pass
        except Exception as e:
            print(f"Failed to initialize Qdrant collection: {e}")
            self.client = None

    def embed_text(self, text: str) -> list[float] | None:
        gemini = get_gemini_client()
        if not gemini or not text or not text.strip():
            return None
        try:
            res = gemini.models.embed_content(
                model=EMBEDDING_MODEL,
                contents=text,
                config=types.EmbedContentConfig(output_dimensionality=EMBEDDING_DIM),
            )
            return normalize_vector(list(res.embeddings[0].values))
        except Exception as e:
            print(f"Gemini embedding error: {e}")
            return None

    def add_to_index(self, text, metadata_dict):
        """Dynamically adds a new document or memory to the Qdrant collection."""
        if self.client is None:
            self._init_qdrant()
            if self.client is None:
                return

        vector = self.embed_text(text)
        if not vector:
            return

        try:
            point_id = str(uuid.uuid4())
            payload = {"text": text, **metadata_dict}
            self.client.upsert(
                collection_name=COLLECTION_NAME,
                points=[
                    qmodels.PointStruct(
                        id=point_id,
                        vector=vector,
                        payload=payload,
                    )
                ],
            )
        except Exception as e:
            print(f"Qdrant add failed: {e}")

    def retrieve(self, query, top_k=3, threshold=1.35, filter_type=None, user_id=None, query_vector=None):
        """
        Retrieves relevant chunks from Qdrant Cloud.
        Using EUCLID distance on normalized vectors: lower score means higher similarity.
        """
        if self.client is None:
            self._init_qdrant()
            if self.client is None:
                return []

        vector = query_vector or self.embed_text(query)
        if not vector:
            return []

        try:
            must_conditions = []
            if filter_type:
                must_conditions.append(
                    qmodels.FieldCondition(
                        key="type",
                        match=qmodels.MatchValue(value=filter_type),
                    )
                )
            if user_id is not None:
                must_conditions.append(
                    qmodels.FieldCondition(
                        key="user_id",
                        match=qmodels.MatchValue(value=user_id),
                    )
                )

            query_filter = qmodels.Filter(must=must_conditions) if must_conditions else None

            if hasattr(self.client, "query_points"):
                response = self.client.query_points(
                    collection_name=COLLECTION_NAME,
                    query=vector,
                    limit=top_k,
                    query_filter=query_filter,
                    with_payload=True,
                )
                search_results = response.points
            else:
                search_results = self.client.search(
                    collection_name=COLLECTION_NAME,
                    query_vector=vector,
                    limit=top_k,
                    query_filter=query_filter,
                    with_payload=True,
                )

            results = []
            for hit in search_results:
                if hit.score < threshold:
                    payload = hit.payload or {}
                    results.append({
                        "text": payload.get("text", ""),
                        "source": payload.get("source", "unknown"),
                        "distance": float(hit.score),
                    })
            return results
        except Exception as e:
            print(f"Qdrant search failed: {e}")
            return []


retriever = RAGRetriever()


def get_retriever():
    return retriever
