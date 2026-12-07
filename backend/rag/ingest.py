import os
import json
import uuid
from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels
from sentence_transformers import SentenceTransformer

load_dotenv()

KNOWLEDGE_DIR = os.path.join(os.path.dirname(__file__), "..", "knowledge")
COLLECTION_NAME = "memories"
MODEL_NAME = "all-MiniLM-L6-v2"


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
    if not qdrant_url:
        print("Error: QDRANT_URL is not set in environment.")
        return

    print("Loading embedding model...")
    model = SentenceTransformer(MODEL_NAME)
    client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)

    if not client.collection_exists(COLLECTION_NAME):
        embedding_dim = model.get_sentence_embedding_dimension()
        client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=qmodels.VectorParams(
                size=embedding_dim,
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

    print(f"Computing embeddings for {len(docs)} chunks...")
    embeddings = model.encode(docs, show_progress_bar=True, convert_to_numpy=True)

    # Deterministic UUID5 per (source, chunk_index) makes re-running ingest idempotent
    points = [
        qmodels.PointStruct(
            id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{meta['source']}:{meta['chunk_index']}")),
            vector=embeddings[idx].tolist(),
            payload=meta,
        )
        for idx, meta in enumerate(metadata)
    ]

    batch_size = 100
    for start in range(0, len(points), batch_size):
        client.upsert(collection_name=COLLECTION_NAME, points=points[start:start + batch_size])

    print(f"Successfully ingested {len(points)} knowledge chunks into Qdrant Cloud.")


if __name__ == "__main__":
    ingest()
