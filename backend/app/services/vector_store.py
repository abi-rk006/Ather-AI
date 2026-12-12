import logging
import os
import uuid
from typing import Optional, List, Dict, Any

from ..config import settings

logger = logging.getLogger("anna_rag.vector_store")


def _chunk_id_to_uuid(chunk_id: str) -> str:
    """Generates a deterministic RFC 4122 UUID from a string chunk ID."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, str(chunk_id)))


class QdrantCollectionAdapter:
    """
    Adapter providing a clean, consistent interface over a Qdrant collection.
    Compatible with the existing indexing and retrieval pipelines.
    """

    def __init__(self, client, collection_name: str):
        self._client = client
        self._collection_name = collection_name

    def upsert(
        self,
        ids: List[str],
        documents: List[str],
        embeddings: List[List[float]],
        metadatas: Optional[List[Dict[str, Any]]] = None,
    ):
        from qdrant_client.http import models

        points = []
        metadatas = metadatas or [{} for _ in ids]

        for chunk_id, doc, vec, meta in zip(ids, documents, embeddings, metadatas):
            payload = dict(meta) if meta else {}
            payload["chunk_id"] = chunk_id
            payload["text"] = doc

            # Sanitize values to ensure JSON/Qdrant compatibility
            sanitized_payload = {}
            for k, v in payload.items():
                if isinstance(v, (str, int, float, bool)):
                    sanitized_payload[k] = v
                elif v is None:
                    continue
                else:
                    sanitized_payload[k] = str(v)

            point_id = _chunk_id_to_uuid(chunk_id)
            points.append(
                models.PointStruct(
                    id=point_id,
                    vector=vec,
                    payload=sanitized_payload,
                )
            )

        self._client.upsert(collection_name=self._collection_name, points=points)

    def _build_filter(self, where: Optional[Dict[str, Any]]):
        from qdrant_client.http import models

        if not where:
            return None

        conditions = []
        if "$and" in where:
            for sub_clause in where["$and"]:
                for key, val in sub_clause.items():
                    conditions.append(
                        models.FieldCondition(key=key, match=models.MatchValue(value=val))
                    )
        else:
            for key, val in where.items():
                if key.startswith("$"):
                    continue
                conditions.append(
                    models.FieldCondition(key=key, match=models.MatchValue(value=val))
                )

        return models.Filter(must=conditions) if conditions else None

    def query(
        self,
        query_embeddings: List[List[float]],
        n_results: int = 10,
        where: Optional[Dict[str, Any]] = None,
        include: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if not query_embeddings or len(query_embeddings[0]) == 0 or n_results <= 0:
            return {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}

        query_vec = query_embeddings[0]
        q_filter = self._build_filter(where)

        try:
            res = self._client.query_points(
                collection_name=self._collection_name,
                query=query_vec,
                query_filter=q_filter,
                limit=n_results,
                with_payload=True,
                with_vectors=False,
            )
            points = res.points
        except Exception as e:
            logger.warning(f"Qdrant filtered query failed ({e}); retrying without filter.")
            try:
                res = self._client.query_points(
                    collection_name=self._collection_name,
                    query=query_vec,
                    limit=n_results,
                    with_payload=True,
                    with_vectors=False,
                )
                points = res.points
            except Exception as e2:
                logger.error(f"Qdrant unfiltered query also failed: {e2}")
                return {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}

        ret_ids = []
        ret_docs = []
        ret_metas = []
        ret_distances = []

        for pt in points:
            payload = pt.payload or {}
            chunk_id = payload.get("chunk_id", str(pt.id))
            text = payload.get("text", "")
            distance = max(0.0, 1.0 - (pt.score or 0.0))

            ret_ids.append(chunk_id)
            ret_docs.append(text)
            ret_metas.append(payload)
            ret_distances.append(distance)

        return {
            "ids": [ret_ids],
            "documents": [ret_docs],
            "metadatas": [ret_metas],
            "distances": [ret_distances],
        }

    def delete(self, where: Dict[str, Any]) -> None:
        from qdrant_client.http import models

        q_filter = self._build_filter(where)
        if q_filter:
            self._client.delete(
                collection_name=self._collection_name,
                points_selector=models.FilterSelector(filter=q_filter),
            )

    def count(self) -> int:
        try:
            info = self._client.get_collection(self._collection_name)
            return info.points_count or 0
        except Exception:
            return 0


class VectorStoreService:
    """
    Primary Qdrant Vector Store Service supporting Qdrant Cloud, Qdrant Docker,
    and embedded local Qdrant storage fallback.
    """

    def __init__(self):
        self._client = None
        self._collection = None
        self._is_cloud: bool = False
        self._provider: str = "qdrant"
        self._initialize_client()

    def _initialize_client(self):
        self._initialize_qdrant()

    def _ensure_collection(self, client, collection_name: str, vector_size: int, is_remote: bool) -> None:
        from qdrant_client.http import models

        if not client.collection_exists(collection_name):
            logger.info(
                f"Creating Qdrant collection '{collection_name}' (vector size={vector_size}, metric=Cosine)..."
            )
            client.create_collection(
                collection_name=collection_name,
                vectors_config=models.VectorParams(
                    size=vector_size,
                    distance=models.Distance.COSINE,
                ),
            )

        if is_remote:
            for field_name in ("document_id", "subject_id", "source_type"):
                try:
                    client.create_payload_index(
                        collection_name=collection_name,
                        field_name=field_name,
                        field_schema=models.PayloadSchemaType.KEYWORD,
                    )
                except Exception:
                    pass

    def _initialize_qdrant(self):
        from qdrant_client import QdrantClient

        collection_name = settings.QDRANT_COLLECTION_NAME
        vector_size = settings.JINA_EMBEDDING_DIMENSIONS

        # Priority 1: Explicit Qdrant Cloud Cluster or Qdrant Docker Server URL
        url = settings.QDRANT_CLUSTER_ENDPOINT or settings.QDRANT_URL or "http://localhost:6333"
        api_key = settings.QDRANT_API_KEY or None

        try:
            logger.info(f"Connecting to Qdrant vector database at {url}...")
            remote_client = QdrantClient(url=url, api_key=api_key, timeout=10)
            self._ensure_collection(remote_client, collection_name, vector_size, is_remote=True)
            self._client = remote_client
            self._is_cloud = bool(settings.QDRANT_CLUSTER_ENDPOINT)
        except Exception as e:
            local_path = getattr(settings, "QDRANT_LOCAL_PATH", "./qdrant_storage") or "./qdrant_storage"
            logger.warning(
                f"Qdrant server at {url} unreachable ({e}). Initializing embedded local Qdrant at '{local_path}'..."
            )
            try:
                os.makedirs(local_path, exist_ok=True)
                local_client = QdrantClient(path=local_path)
                self._ensure_collection(local_client, collection_name, vector_size, is_remote=False)
                self._client = local_client
                self._is_cloud = False
            except Exception as local_err:
                logger.warning(
                    f"Embedded disk Qdrant at '{local_path}' unavailable ({local_err}). Using in-memory Qdrant."
                )
                mem_client = QdrantClient(":memory:")
                self._ensure_collection(mem_client, collection_name, vector_size, is_remote=False)
                self._client = mem_client
                self._is_cloud = False

        self._collection = QdrantCollectionAdapter(self._client, collection_name)
        self._provider = "qdrant"
        logger.info(
            f"Qdrant collection '{collection_name}' active. Total indexed vectors: {self._collection.count()}"
        )

    @property
    def client(self):
        if self._client is None:
            self._initialize_client()
        return self._client

    @property
    def collection(self):
        if self._collection is None:
            self._initialize_client()
        return self._collection

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def is_cloud(self) -> bool:
        return self._is_cloud

    def count(self) -> int:
        """Returns total vector count in the collection."""
        try:
            return self.collection.count()
        except Exception:
            return 0


# Singleton vector store instance
vector_store = VectorStoreService()
collection = vector_store.collection
client = vector_store.client
