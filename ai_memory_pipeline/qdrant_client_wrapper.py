"""
Qdrant client integration for AI Memory Pipeline.

This module provides a wrapper around the Qdrant vector database client
to handle document indexing, retrieval, and management operations.
"""

from typing import List, Dict, Any, Optional, Union
from qdrant_client import QdrantClient
from qdrant_client.models import VectorParams, Filter, FieldCondition, MatchValue, PointStruct, Range
import logging
import os

logger = logging.getLogger(__name__)

# LM Studio endpoint used by upsert_documents() when embedding on the fly.
# Mirrors services/gateway.py: scheme optional, default localhost:1234.
LM_STUDIO_URL = os.getenv("LM_STUDIO_URL") or "http://localhost:1234"


def _lm_studio_host_port():
    """Parse LM_STUDIO_URL ('host:port', optional scheme) into (host, port)."""
    value = LM_STUDIO_URL.split("//", 1)[-1].strip().rstrip("/")
    host, _, port = value.partition(":")
    if not port.isdigit():
        raise ValueError(f"Invalid LM_STUDIO_URL format: {LM_STUDIO_URL!r} (expected 'host:port')")
    return host or "localhost", int(port)


def _coerce_point_id(value):
    """
    Normalize a point id for Qdrant.

    Qdrant point IDs must be a uint64 integer or a canonical UUID string
    (ExtendedPointId). Numeric strings such as '351340049075395100' are
    rejected with 400 "did not match any variant of untagged enum
    PointInsertOperations", so convert them to int when they fit in u64.
    Everything else (UUIDs, other strings) is passed through unchanged.
    """
    if isinstance(value, bool):
        raise ValueError(f"Invalid point id: {value!r}")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit():
        number = int(text)
        if 0 <= number <= 2**64 - 1:
            return number
    return text


class QdrantManager:
    """
    A class for managing interactions with the Qdrant vector database.

    Provides methods for indexing documents, searching vectors,
    and managing collections in Qdrant.
    """

    def __init__(self, host: str = None, port: int = 6333, api_key: Optional[str] = None, url: str = None):
        """
        Initialize the Qdrant client manager.

        Args:
            host (str): Qdrant server hostname (deprecated, use url instead)
            port (int): Qdrant server port
            api_key (Optional[str]): API key for authentication (if required)
            url (Optional[str]): Full URL to Qdrant server (e.g., "http://localhost:6333")
        """
        # Support both url parameter and host/port combination
        if url:
            self.url = url
            self.host = None
            self.port = None
            # Initialize the actual Qdrant client with URL
            if api_key:
                self.client = QdrantClient(url=url, api_key=api_key)
            else:
                self.client = QdrantClient(url=url)
        else:
            self.host = host or "localhost"
            self.port = port
            self.api_key = api_key  # Store for tests
            self.url = f"http://{self.host}:{self.port}"
            # Initialize the actual Qdrant client with host/port
            if api_key:
                self.client = QdrantClient(host=self.host, port=self.port, api_key=api_key)
            else:
                self.client = QdrantClient(host=self.host, port=self.port)

        logger.info(f"Connected to Qdrant at {self.url}")

        # HTTP session for raw API calls (avoids qdrant-client serialization issues)
        self._http = __import__("requests").Session()
        if api_key:
            self._http.headers["Authorization"] = f"Api-key {api_key}"
        # Cache of collection name -> dense vector size (for zero-vector fill)
        self._vector_sizes: Dict[str, int] = {}

    def get_vector_size(self, collection_name: str) -> Optional[int]:
        """Return the dense vector size of a collection (cached, None if unknown)."""
        if collection_name not in self._vector_sizes:
            try:
                resp = self._http.get(f"{self.url}/collections/{collection_name}", timeout=10)
                if resp.status_code == 200:
                    vectors = (
                        resp.json()
                        .get("result", {})
                        .get("config", {})
                        .get("params", {})
                        .get("vectors", {})
                    )
                    size = vectors.get("size") if isinstance(vectors, dict) else None
                    if size:
                        self._vector_sizes[collection_name] = int(size)
                        logger.info(
                            "Cached vector size %d for collection '%s'",
                            size, collection_name,
                        )
            except Exception as exc:
                logger.warning(
                    "Failed to fetch vector size for collection '%s': %s",
                    collection_name, exc,
                )
        return self._vector_sizes.get(collection_name)

    def create_collection(self, collection_name: str, vector_size: int = 1536, distance: str = "Cosine") -> bool:
        """
        Create a new collection in Qdrant.

        Args:
            collection_name (str): Name of the collection to create
            vector_size (int): Size of vectors in the collection (default: 1536 for OpenAI ada-002)
            distance (str): Distance metric for similarity search

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            self.client.recreate_collection(
                collection_name=collection_name,
                vectors_config={"size": vector_size, "distance": distance}
            )
            logger.info(f"Created collection '{collection_name}' with vector size {vector_size}")
            return True
        except Exception as e:
            logger.error(f"Failed to create collection '{collection_name}': {e}")
            return False

    def index_document(self,
                       collection_name: str,
                       document_id: str,
                       content_vector: List[float],
                       metadata: Dict[str, Any] = None) -> bool:
        """
        Index a single document in Qdrant.

        Args:
            collection_name (str): Name of the collection
            document_id (str): Unique identifier for the document
            content_vector (List[float]): Vector representation of the document content
            metadata (Dict[str, Any]): Additional metadata to store with the document

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            point = PointStruct(
                id=_coerce_point_id(document_id),
                vector=content_vector,
                payload=metadata or {}
            )

            self.client.upsert(
                collection_name=collection_name,
                points=[point]
            )

            logger.info(f"Indexed document '{document_id}' in collection '{collection_name}'")
            return True
        except Exception as e:
            logger.error(f"Failed to index document '{document_id}': {e}")
            return False

    def search_similar(self,
                       collection_name: str,
                       query_vector: List[float],
                       limit: int = 10,
                       filter_conditions: Optional[Filter] = None,
                       session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Search for similar documents in Qdrant.

        Args:
            collection_name (str): Name of the collection to search
            query_vector (List[float]): Vector representation of the query
            limit (int): Maximum number of results to return
            filter_conditions (Optional[Filter]): Optional filters to apply
            session_id (Optional[str]): If set, filter results to this session

        Returns:
            List[Dict[str, Any]]: List of matching documents with scores
        """
        try:
            # Build combined filter (session filter + any user-provided filter)
            combined_filter = None
            if session_id is not None:
                session_filter = Filter(
                    must=[
                        FieldCondition(
                            key="session_id",
                            match=MatchValue(value=session_id),
                        )
                    ]
                )
                if filter_conditions is not None:
                    combined_filter = Filter(must=[session_filter, filter_conditions])
                else:
                    combined_filter = session_filter
            elif filter_conditions is not None:
                combined_filter = filter_conditions

            # Use search which is available in qdrant-client 1.0+
            search_kwargs = {
                "collection_name": collection_name,
                "query_vector": query_vector,
                "limit": limit,
                "with_payload": True,
                "with_vectors": False
            }
            if combined_filter is not None:
                search_kwargs["query_filter"] = combined_filter

            results = self.client.search(**search_kwargs)

            # Convert Qdrant results to a more usable format
            return [
                {
                    'id': result.id,
                    'score': result.score,
                    'payload': result.payload or {}
                }
                for result in results
            ]
        except Exception as e:
            logger.error(f"Search failed: {e}")
            return []

    def filter_by_session(self, collection_name: str, session_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Retrieve points filtered by a specific session_id.

        Args:
            collection_name: Qdrant collection to search.
            session_id: Session identifier to match in payload metadata.
            limit: Maximum results to return.

        Returns:
            List of matching points with scores and payloads.
        """
        try:
            session_filter = Filter(
                must=[
                    FieldCondition(
                        key="session_id",
                        match=MatchValue(value=session_id),
                    )
                ]
            )
            # Use a dummy vector for filter-only query — Qdrant requires it.
            results = self.client.scroll(
                collection_name=collection_name,
                scroll_filter=session_filter,
                limit=limit,
                with_payload=True,
                with_vectors=False,
            )
            return [
                {
                    "id": point.id,
                    "score": 0.0,  # filter-only, no semantic score
                    "payload": point.payload or {},
                }
                for point in results[0]
            ]
        except Exception as e:
            logger.error(f"Filter by session failed: {e}")
            return []

    def filter_by_time_range(self, collection_name: str, start: str, end: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Retrieve points filtered by a time range on ``created_at``.

        Args:
            collection_name: Qdrant collection to search.
            start: ISO-8601 start timestamp (inclusive).
            end: ISO-8601 end timestamp (inclusive).
            limit: Maximum results to return.

        Returns:
            List of matching points with payloads.
        """
        try:
            time_filter = Filter(
                must=[
                    FieldCondition(
                        key="created_at",
                        range=Range(
                            gte=start,
                            lte=end,
                        ),
                    )
                ]
            )
            results = self.client.scroll(
                collection_name=collection_name,
                scroll_filter=time_filter,
                limit=limit,
                with_payload=True,
                with_vectors=False,
            )
            return [
                {
                    "id": point.id,
                    "score": 0.0,
                    "payload": point.payload or {},
                }
                for point in results[0]
            ]
        except Exception as e:
            logger.error(f"Filter by time range failed: {e}")
            return []

    def filter_by_flag(
        self,
        collection_name: str,
        flag_key: str,
        flag_value: bool,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Retrieve points where a boolean payload field matches a value.

        Args:
            collection_name: Qdrant collection to search.
            flag_key: Payload field name (e.g. "is_snapshot", "is_summary").
            flag_value: Boolean value to match.
            limit: Maximum results to return.

        Returns:
            List of matching points with payloads.
        """
        try:
            flag_filter = Filter(
                must=[
                    FieldCondition(
                        key=flag_key,
                        match=MatchValue(value=flag_value),
                    )
                ]
            )
            results = self.client.scroll(
                collection_name=collection_name,
                scroll_filter=flag_filter,
                limit=limit,
                with_payload=True,
                with_vectors=False,
            )
            return [
                {
                    "id": point.id,
                    "score": 0.0,
                    "payload": point.payload or {},
                }
                for point in results[0]
            ]
        except Exception as e:
            logger.error(f"Filter by flag '{flag_key}'={flag_value} failed: {e}")
            return []

    def upsert_documents(self, collection_name: str, documents: List[Dict[str, Any]]) -> bool:
        """
        Batch upsert multiple documents into Qdrant.

        Args:
            collection_name (str): Name of the collection
            documents (List[Dict[str, Any]]): List of document dictionaries with 'id', 'text', and 'metadata' keys

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # Import LM Studio embedder
            from ai_memory_pipeline.lm_studio_embeddings import LMStudioEmbedder

            # Initialize LM Studio embedder (env-var driven, see module top)
            host, port = _lm_studio_host_port()
            embedder = LMStudioEmbedder(host=host, port=port)

            ids = []
            vectors = []
            payloads = []

            for doc in documents:
                text = doc.get('text', '')
                metadata = doc.get('metadata', {})

                # Generate embedding for the text using LM Studio
                vector = embedder.generate_single_embedding(text)

                ids.append(doc['id'])
                vectors.append(vector)
                payloads.append({
                    **metadata,
                    'content': text
                })

            # Build a list of PointStruct objects. (A Batch object serializes to a
            # body that Qdrant rejects: "did not match any variant of untagged
            # enum PointInsertOperations" — the server expects {"points": [...]}.)
            points = [
                PointStruct(id=_coerce_point_id(i), vector=v, payload=p)
                for i, v, p in zip(ids, vectors, payloads)
            ]

            self.client.upsert(
                collection_name=collection_name,
                points=points,
                wait=True
            )

            logger.info(f"Upserted {len(documents)} documents to collection '{collection_name}'")
            return True
        except Exception as e:
            logger.error(f"Failed to upsert documents: {e}")
            return False

    def upsert_points(
        self,
        collection_name: str,
        points: List[Dict[str, Any]],
        wait: bool = True,
    ) -> bool:
        """
        Upsert points with pre-built vectors (no embedding generation).

        Uses raw HTTP to avoid qdrant-client PointStruct serialization issues
        that produce 'did not match any variant of untagged enum PointInsertOperations'.

        Args:
            collection_name: Name of the collection.
            points: List of dicts with 'id', 'vector', and 'payload' keys.
            wait: Whether to wait for the upsert to complete.

        Returns:
            True if successful, False otherwise.
        """
        try:
            import json as json_lib

            # Qdrant 1.7 rejects both "vector": null (parse error) and empty
            # vectors (silently declined: "expected dim: N, got 0"). Metadata-only
            # points must carry a real zero vector of the collection's dimension.
            zero_size = None
            if any(p.get("vector") is None for p in points):
                zero_size = self.get_vector_size(collection_name)
                if not zero_size:
                    logger.error(
                        "Cannot upsert points with null vectors into '%s': "
                        "collection vector size unknown",
                        collection_name,
                    )
                    return False

            body = {
                "points": [
                    {
                        "id": p["id"],
                        "vector": p["vector"] if p["vector"] is not None else [0.0] * zero_size,
                        "payload": p.get("payload") or {},
                    }
                    for p in points
                ],
                "wait": wait,
            }

            url = f"{self.url}/collections/{collection_name}/points"
            resp = self._http.put(url, json=body, timeout=30)
            if resp.status_code in (200, 201, 204):
                logger.info("Upserted %d points to collection '%s'", len(points), collection_name)
                return True
            else:
                logger.error("Failed to upsert points: %s", resp.text)
                return False
        except Exception as e:
            logger.error("Failed to upsert points: %s", e)
            return False

    def get_document(self, collection_name: str, document_id: str) -> Optional[Dict[str, Any]]:
        """
        Retrieve a specific document by ID.

        Args:
            collection_name (str): Name of the collection
            document_id (str): Unique identifier for the document

        Returns:
            Optional[Dict[str, Any]]: Document payload or None if not found
        """
        try:
            result = self.client.get_points(
                collection_name=collection_name,
                ids=[document_id]
            )

            if result and len(result) > 0:
                return {
                    'id': document_id,
                    'payload': result[0].payload or {}
                }
            return None
        except Exception as e:
            logger.error(f"Failed to retrieve document '{document_id}': {e}")
            return None

    def delete_document(self, collection_name: str, document_id: str) -> bool:
        """
        Delete a document from the collection.

        Args:
            collection_name (str): Name of the collection
            document_id (str): Unique identifier for the document

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            self.client.delete(
                collection_name=collection_name,
                points_selector=[document_id]
            )
            logger.info(f"Deleted document '{document_id}' from collection '{collection_name}'")
            return True
        except Exception as e:
            logger.error(f"Failed to delete document '{document_id}': {e}")
            return False

    def list_collections(self) -> List[str]:
        """
        Get a list of all collections in Qdrant.

        Returns:
            List[str]: Names of all collections
        """
        try:
            collections = self.client.get_collections()
            return [collection.name for collection in collections.collections]
        except Exception as e:
            logger.error(f"Failed to list collections: {e}")
            return []

    def health_check(self) -> bool:
        """
        Check if the Qdrant client is healthy and responsive.

        Returns:
            bool: True if healthy, False otherwise
        """
        try:
            # Simple check - see if we can get server info
            self.client.get_collections()
            return True
        except Exception as e:
            logger.error(f"Qdrant health check failed: {e}")
            return False

# Example usage and testing
if __name__ == "__main__":
    # Initialize Qdrant manager (this would typically be configured via environment variables)
    qdrant = QdrantManager()

    print("Qdrant Manager initialized successfully")

    # Test health check
    if qdrant.health_check():
        print("Qdrant is healthy and responsive")
    else:
        print("Qdrant connection failed")
