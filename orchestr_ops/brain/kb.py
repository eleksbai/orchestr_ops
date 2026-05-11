from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from pathlib import Path
from typing import Any

from orchestr_ops.llm import ensure_provider_api_key, load_llm_config


class KnowledgeBase:
    def __init__(self, root: str | Path = "data/kb", llm_config_path: str | Path = "config/llm.json") -> None:
        self.root = Path(root)
        self.sources = self.root / "sources"
        self.chroma_path = self.root / "chroma"
        self.llm_config_path = Path(llm_config_path)
        self.sources.mkdir(parents=True, exist_ok=True)
        self.chroma_path.mkdir(parents=True, exist_ok=True)

    def add_markdown(self, filename: str, content: bytes) -> dict[str, Any]:
        clean_name = sanitize_filename(filename)
        if not clean_name.endswith(".md"):
            raise ValueError("only markdown files are supported")
        doc_id = str(uuid.uuid4())
        text = content.decode("utf-8")
        source_path = self.sources / f"{doc_id}.md"
        meta_path = self.sources / f"{doc_id}.json"
        source_path.write_text(text)
        metadata = {
            "doc_id": doc_id,
            "filename": clean_name,
            "created_at": time.time(),
            "size_bytes": len(content),
        }
        meta_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
        chunks = chunk_markdown(text)
        embeddings = self.embed_texts(chunks)
        collection = self.collection()
        ids = [f"{doc_id}:{index}" for index in range(len(chunks))]
        collection.add(
            ids=ids,
            documents=chunks,
            metadatas=[{"doc_id": doc_id, "filename": clean_name, "chunk": index} for index in range(len(chunks))],
            embeddings=embeddings,
        )
        return metadata | {"chunks": len(chunks)}

    def list_documents(self) -> list[dict[str, Any]]:
        docs: list[dict[str, Any]] = []
        for path in sorted(self.sources.glob("*.json")):
            docs.append(json.loads(path.read_text()))
        return docs

    def get_document(self, doc_id: str) -> tuple[dict[str, Any], str]:
        metadata = self.read_metadata(doc_id)
        source = self.source_path(doc_id).read_text()
        return metadata, source

    def delete_document(self, doc_id: str) -> None:
        self.read_metadata(doc_id)
        collection = self.collection()
        collection.delete(where={"doc_id": doc_id})
        self.source_path(doc_id).unlink(missing_ok=True)
        self.metadata_path(doc_id).unlink(missing_ok=True)

    def search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        if not query.strip():
            return []
        docs = self.list_documents()
        if not docs:
            return []
        query_embedding = self.embed_texts([query])[0]
        collection = self.collection()
        result = collection.query(query_embeddings=[query_embedding], n_results=max(1, min(limit, 10)))
        documents = result.get("documents") or [[]]
        metadatas = result.get("metadatas") or [[]]
        distances = result.get("distances") or [[]]
        refs: list[dict[str, Any]] = []
        for document, metadata, distance in zip(documents[0], metadatas[0], distances[0]):
            refs.append(
                {
                    "doc_id": metadata.get("doc_id"),
                    "filename": metadata.get("filename"),
                    "chunk": metadata.get("chunk"),
                    "content": document,
                    "distance": distance,
                }
            )
        return refs

    def collection(self) -> Any:
        try:
            import chromadb
        except ImportError as exc:
            raise RuntimeError("chromadb is required for the knowledge base. Run uv sync first.") from exc

        client = chromadb.PersistentClient(path=str(self.chroma_path))
        return client.get_or_create_collection("orchestr_ops_kb")

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        config = load_llm_config(self.llm_config_path)
        provider_name = str(config.get("default_provider") or "")
        provider_config = (config.get("providers") or {}).get(provider_name) or {}
        platform = str(provider_config.get("platform") or provider_config.get("type") or provider_name)
        if platform == "mock":
            return [hash_embedding(text) for text in texts]
        if platform != "qwen":
            raise ValueError("knowledge base embeddings currently support qwen or mock provider")
        ensure_provider_api_key(provider_name, platform, provider_config)
        from langchain_community.embeddings import DashScopeEmbeddings

        model = str(provider_config.get("embedding_model") or "text-embedding-v2")
        embeddings = DashScopeEmbeddings(model=model)
        return embeddings.embed_documents(texts)

    def read_metadata(self, doc_id: str) -> dict[str, Any]:
        path = self.metadata_path(doc_id)
        if not path.exists():
            raise KeyError(doc_id)
        return json.loads(path.read_text())

    def source_path(self, doc_id: str) -> Path:
        return self.sources / f"{doc_id}.md"

    def metadata_path(self, doc_id: str) -> Path:
        return self.sources / f"{doc_id}.json"


def sanitize_filename(filename: str) -> str:
    name = Path(filename).name.strip()
    return "".join(char for char in name if char.isalnum() or char in "._- ") or "document.md"


def chunk_markdown(text: str, max_chars: int = 1400) -> list[str]:
    paragraphs = [item.strip() for item in text.split("\n\n") if item.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs or [text]:
        if len(current) + len(paragraph) + 2 <= max_chars:
            current = f"{current}\n\n{paragraph}".strip()
        else:
            if current:
                chunks.append(current)
            current = paragraph[:max_chars]
    if current:
        chunks.append(current)
    return chunks or [""]


def hash_embedding(text: str, dimensions: int = 128) -> list[float]:
    values = [0.0] * dimensions
    for token in text.lower().split():
        digest = hashlib.sha256(token.encode()).digest()
        index = int.from_bytes(digest[:2], "big") % dimensions
        values[index] += 1.0
    norm = math.sqrt(sum(value * value for value in values)) or 1.0
    return [value / norm for value in values]
