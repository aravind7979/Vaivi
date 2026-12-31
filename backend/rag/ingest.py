import os
import json
import time
import uuid
import sys
from dotenv import load_dotenv
from google.genai import types
from google.genai.errors import ClientError
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels

# Allow running directly as `python rag/ingest.py` from `backend/`
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from core.gemini_client import get_gemini_client
from rag.rag_retriever import COLLECTION_NAME, EMBEDDING_DIM, EMBEDDING_MODEL, normalize_vector

load_dotenv()

KNOWLEDGE_DIR = os.path.join(os.path.dirname(__file__), "..", "knowledge")


def chunk_text(text, chunk_size=300, overlap=50):
    words = text.split()
    chunks = []
    for i in range(0, len(words), chunk_size - overlap):
        chunk = " ".join(words[i:i + chunk_size])
        if chunk:
            chunks.append(chunk)
    return chunks


def ingest():
    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")
    gemini = get_gemini_client()

    if not qdrant_url or not gemini:
        print("Error: QDRANT_URL and GEMINI_API_KEY must be set in environment.")
        return

    client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key, timeout=10.0)

    if not client.collection_exists(COLLECTION_NAME):
        client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=qmodels.VectorParams(
                size=EMBEDDING_DIM,
                distance=qmodels.Distance.EUCLID,
            ),
        )
        print(f"Created Qdrant collection: {COLLECTION_NAME}")

    docs = []
    metadata = []

    print(f"Reading from {KNOWLEDGE_DIR}...")
    if not os.path.exists(KNOWLEDGE_DIR):
        print("Knowledge directory not found.")
        return

    for filename in sorted(os.listdir(KNOWLEDGE_DIR)):
        if not filename.endswith(".json"):
            continue
        filepath = os.path.join(KNOWLEDGE_DIR, filename)
        with open(filepath, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
                text_content = ""
                if isinstance(data, dict):
                    for k, v in data.items():
                        if isinstance(v, str):
                            text_content += f"{k}: {v}\n"
                        elif isinstance(v, list):
                            text_content += f"{k}:\n" + "\n".join(str(item) for item in v) + "\n"
                elif isinstance(data, list):
                    for item in data:
                        text_content += json.dumps(item) + "\n"
                else:
                    text_content = str(data)

                for i, chunk in enumerate(chunk_text(text_content)):
                    docs.append(chunk)
                    metadata.append({
                        "source": filename,
                        "chunk_index": i,
                        "text": chunk,
                        "type": "knowledge",
                    })
            except Exception as e:
                print(f"Error parsing {filename}: {e}")

    if not docs:
        print("No documents found to ingest.")
        return

    print(f"Embedding {len(docs)} chunks via {EMBEDDING_MODEL} (rate-limited batches for Free Tier)...")
    batch_size = 15
    total = 0

    for start in range(0, len(docs), batch_size):
        batch_docs = docs[start:start + batch_size]
        batch_meta = metadata[start:start + batch_size]

        # Retry automatically if Gemini Free Tier 30k TPM limit is hit
        res = None
        for attempt in range(4):
            try:
                res = gemini.models.embed_content(
                    model=EMBEDDING_MODEL,
                    contents=batch_docs,
                    config=types.EmbedContentConfig(output_dimensionality=EMBEDDING_DIM),
                )
                break
            except ClientError as e:
                if "429" in str(e) and attempt < 3:
                    wait_sec = 45
                    print(f"Rate limit (429) hit on batch {start // batch_size + 1}; waiting {wait_sec}s...")
                    time.sleep(wait_sec)
                else:
                    raise

        points = [
            qmodels.PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{meta['source']}:{meta['chunk_index']}")),
                vector=normalize_vector(list(res.embeddings[idx].values)),
                payload=meta,
            )
            for idx, meta in enumerate(batch_meta)
        ]
        client.upsert(collection_name=COLLECTION_NAME, points=points)
        total += len(points)
        print(f"Uploaded {total}/{len(docs)} chunks...")

        if start + batch_size < len(docs):
            time.sleep(15)

    print(f"Successfully ingested {total} knowledge chunks into Qdrant Cloud.")


if __name__ == "__main__":
    ingest()
