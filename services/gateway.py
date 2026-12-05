# =============================================================================
# AI Memory Pipeline - API Gateway
# =============================================================================
# Provides unified entry point for all pipeline services:
#   POST /api/v1/process    chunking (/chunk) -> deduplication (/check) per chunk
#                               -> Qdrant upsert of non-duplicate chunks
#   GET|POST /api/v1/search LM Studio embedding + Qdrant similarity search
#   GET  /api/v1/status     aggregated health of peer services and infrastructure
# =============================================================================

import asyncio
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from urllib.parse import urlparse

# Phase 3: session summarization config
# SUMMARIZATION_MODEL: explicit model id, or "auto"/empty to dynamically use
# whichever chat model is currently loaded in LM Studio (default: auto)
SUMMARIZATION_MODEL = os.getenv("SUMMARIZATION_MODEL", "auto")
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "86400"))   # 24 hours
SESSION_SUMMARY_THRESHOLD = int(os.getenv("SESSION_SUMMARY_THRESHOLD", "2000"))  # tokens
SESSION_SUMMARY_MAX_TOKENS = int(os.getenv("SESSION_SUMMARY_MAX_TOKENS", "1024"))  # max tokens in generated summary
SESSION_CLEANUP_INTERVAL = int(os.getenv("SESSION_CLEANUP_INTERVAL", "300"))  # periodic cleanup every 5 min

# Configure logging
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("gateway")

# Initialize FastAPI app
app = FastAPI(
    title="AI Memory Pipeline API",
    description="Unified entry point for document processing and memory management",
    version="1.0.0"
)


# ---------------------------------------------------------------------------
# Configuration — peer services are addressed by compose service name; Docker
# DNS resolves the names on the shared AI-Memory network. All peers listen on
# port 8001 inside their containers.
# ---------------------------------------------------------------------------
CHUNKING_URL = os.getenv("CHUNKING_URL", "http://chunking:8001").rstrip("/")
DEDUP_URL = os.getenv("DEDUP_URL", "http://deduplication:8001").rstrip("/")
EMBEDDING_URL = os.getenv("EMBEDDING_URL", "http://embedding:8001").rstrip("/")
MODEL_CACHE_URL = os.getenv("MODEL_CACHE_URL", "http://model-cache:8001").rstrip("/")

# Map service names to their base ports for fallback routing.
# In multi-container deployments every peer listens on 8001 inside its own
# container. In single-container / local runs the peers occupy distinct
# local ports; override per service with env vars, e.g. CHUNKING_PORT=8003.
SERVICE_PORTS = {
    "chunking": 8001,
    "deduplication": 8001,
    "embedding": 8001,
    "model-cache": 8001,
}
for _name in SERVICE_PORTS:
    _env_port = os.getenv(f"{_name.upper().replace('-', '_')}_PORT")
    if _env_port and _env_port.isdigit():
        SERVICE_PORTS[_name] = int(_env_port)


def _fallback_url(url: str, service_name: str) -> Optional[str]:
    """Compute the localhost fallback URL for a peer service, or None.

    In single-container / local deployments compose DNS names do not
    resolve, so peers are reached on 127.0.0.1 at their local port
    (per-service port from SERVICE_PORTS). No fallback is needed when the
    primary URL already points at localhost / 127.0.0.1.
    """
    parsed = urlparse(url)
    if parsed.hostname in ("localhost", "127.0.0.1"):
        return None
    port = SERVICE_PORTS.get(service_name) or parsed.port or 8001
    return f"http://127.0.0.1:{port}{parsed.path}"

# Infrastructure endpoints (Qdrant URL with scheme; LM Studio as host:port)
QDRANT_URL = os.getenv("QDRANT_URL", "http://qdrant:6333").rstrip("/")
LM_STUDIO_URL = os.getenv("LM_STUDIO_URL", "localhost:1234")

# Collection that /api/v1/process upserts new chunks into. Overridable via env;
# the request may also name a specific collection (must already exist).
DEFAULT_INDEX_COLLECTION = os.getenv("GATEWAY_INDEX_COLLECTION", "ai_memory_documents")

# Phase 2: recency-weighted retrieval decay rate (λ per day).
# A value of 0.01 means a 1-day-old doc loses ~1% of its semantic score,
# a 30-day-old doc loses ~26%, a 90-day-old doc loses ~60%.
RECENT_DECAY_LAMBDA: float = float(os.getenv("RECENT_DECAY_LAMBDA", "0.01"))

PEER_SERVICES: Dict[str, str] = {
    "chunking": CHUNKING_URL,
    "deduplication": DEDUP_URL,
    "embedding": EMBEDDING_URL,
    "model-cache": MODEL_CACHE_URL,
}

REQUEST_TIMEOUT = float(os.getenv("GATEWAY_REQUEST_TIMEOUT", "10"))  # peer API calls
HEALTH_TIMEOUT = float(os.getenv("GATEWAY_HEALTH_TIMEOUT", "3"))     # health probes


class PeerError(Exception):
    """Raised when a downstream service call fails.

    status_code is set when the peer answered with an HTTP error (so the
    gateway can mirror 4xx client errors), and None for connection failures.
    """

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


async def _http_post(
    url: str, payload: Dict[str, Any], service_name: Optional[str] = None
) -> Dict[str, Any]:
    """POST JSON to a peer service and return the parsed response body.

    Implements hybrid routing: attempts the provided URL (compose service
    name), and falls back to 127.0.0.1 for single-container / local
    deployments where DNS names do not resolve.
    """
    def _call(target_url: str):
        response = requests.post(target_url, json=payload, timeout=REQUEST_TIMEOUT)
        if response.status_code >= 400:
            raise PeerError(
                f"{target_url} returned {response.status_code}: {response.text[:200]}",
                status_code=response.status_code,
            )
        return response.json()

    # 1. Try the original target URL (compose service name)
    try:
        return await asyncio.to_thread(_call, url)
    except (requests.RequestException, PeerError) as exc:
        # 2. A 4xx from the peer is a client error — mirror it, no fallback.
        #    A connection failure (DNS / refused) triggers the fallback.
        if isinstance(exc, PeerError) and exc.status_code is not None:
            raise exc
        fallback_url = _fallback_url(url, service_name) if service_name else None
        if fallback_url is not None:
            logger.info("Fallback: %s failed, trying %s", url, fallback_url)
            try:
                return await asyncio.to_thread(_call, fallback_url)
            except (requests.RequestException, PeerError) as fallback_exc:
                raise PeerError(
                    f"Failed to reach {url} (and fallback {fallback_url} failed): {fallback_exc}"
                ) from fallback_exc
        raise PeerError(f"Failed to reach {url}: {exc}")



def _lm_studio_host_port() -> Tuple[str, int]:
    """Parse LM_STUDIO_URL ('host:port', optional scheme) into (host, port)."""
    value = LM_STUDIO_URL.split("//", 1)[-1].strip().rstrip("/")
    host, _, port = value.partition(":")
    if not port.isdigit():
        raise PeerError(f"Invalid LM_STUDIO_URL format: {LM_STUDIO_URL!r} (expected 'host:port')")
    return host or "localhost", int(port)


# ---------------------------------------------------------------------------
# Lazy singletons for the Qdrant / LM Studio clients (created on first use so
# gateway startup never depends on the backing infrastructure).
# ---------------------------------------------------------------------------
_state_lock = threading.RLock()
_qdrant_manager: Optional[Any] = None
_embedder: Optional[Any] = None
_session_manager: Optional[Any] = None
_chat_client: Optional[Any] = None


def get_qdrant_manager():
    """Return a shared QdrantManager (created on first use)."""
    global _qdrant_manager
    if _qdrant_manager is None:
        with _state_lock:
            if _qdrant_manager is None:
                from ai_memory_pipeline.qdrant_client_wrapper import QdrantManager
                _qdrant_manager = QdrantManager(url=QDRANT_URL)
                logger.info("Gateway QdrantManager initialized for %s", QDRANT_URL)
    return _qdrant_manager


def get_embedder():
    """Return a shared LMStudioEmbedder (created on first use)."""
    global _embedder
    if _embedder is None:
        with _state_lock:
            if _embedder is None:
                from ai_memory_pipeline.lm_studio_embeddings import LMStudioEmbedder
                host, port = _lm_studio_host_port()
                _embedder = LMStudioEmbedder(host=host, port=port)
                logger.info("Gateway LMStudioEmbedder initialized at %s:%s", host, port)
    return _embedder


def get_chat_client():
    """Return a shared LMStudioChatClient (created on first use)."""
    global _chat_client
    if _chat_client is None:
        with _state_lock:
            if _chat_client is None:
                from ai_memory_pipeline.lm_studio_chat import LMStudioChatClient
                host, port = _lm_studio_host_port()
                _chat_client = LMStudioChatClient(host=host, port=port, model=SUMMARIZATION_MODEL)
                logger.info(
                    "Gateway LMStudioChatClient initialized at %s:%s (model=%s)",
                    host, port, SUMMARIZATION_MODEL or "auto",
                )
    return _chat_client


def get_session_manager():
    """Return a shared SessionManager (created on first use)."""
    global _session_manager
    if _session_manager is None:
        with _state_lock:
            if _session_manager is None:
                from ai_memory_pipeline.session_manager import SessionManager
                qdrant_mgr = get_qdrant_manager()
                chat_cl = get_chat_client()
                _session_manager = SessionManager(
                    qdrant_manager=qdrant_mgr,
                    chat_client=chat_cl,
                    ttl_seconds=SESSION_TTL_SECONDS,
                    summary_threshold=SESSION_SUMMARY_THRESHOLD,
                    max_summary_tokens=SESSION_SUMMARY_MAX_TOKENS,
                )
                logger.info(
                    "Gateway SessionManager initialized (TTL=%ds, threshold=%d tokens)",
                    SESSION_TTL_SECONDS, SESSION_SUMMARY_THRESHOLD,
                )
    return _session_manager


# ---------------------------------------------------------------------------
# Periodic session cleanup (background task)
# ---------------------------------------------------------------------------
_cleanup_task: Optional[asyncio.Task] = None

def _start_periodic_cleanup() -> None:
    """Start a background task that cleans stale sessions at a fixed interval."""
    global _cleanup_task
    loop = asyncio.get_event_loop()
    async def _cleanup_loop() -> None:
        while True:
            await asyncio.sleep(SESSION_CLEANUP_INTERVAL)
            try:
                sm = get_session_manager()
                removed = sm.cleanup_stale_sessions()
                if removed:
                    logger.info("Periodic cleanup removed %d stale sessions", removed)
            except Exception as exc:
                logger.warning("Periodic session cleanup failed: %s", exc)
    _cleanup_task = loop.create_task(_cleanup_loop())
    logger.info(
        "Periodic session cleanup started (interval=%ds)",
        SESSION_CLEANUP_INTERVAL,
    )


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------
class HealthResponse(BaseModel):
    status: str
    service: str
    timestamp: str


class ProcessRequest(BaseModel):
    content: str = Field(..., min_length=1, description="Document text to process")
    filename: Optional[str] = None
    content_type: Optional[str] = None
    force_type: bool = False
    fuzzy_threshold: Optional[float] = Field(None, ge=0.0, le=1.0)
    collection: Optional[str] = Field(
        None, description="Qdrant collection to index into (default: $GATEWAY_INDEX_COLLECTION)"
    )
    session_id: Optional[str] = Field(
        None, description="Session identifier for temporal grouping (optional)"
    )


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, description="Query text to embed and search")
    collection: Optional[str] = None
    limit: int = Field(10, ge=1, le=100)
    session_id: Optional[str] = Field(
        None, description="Filter results to a specific session (optional)"
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/health", response_model=HealthResponse)
async def health_check():
    """Health check endpoint for container orchestration."""
    return HealthResponse(
        status="healthy",
        service="ai-memory-pipeline-gateway",
        timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


@app.get("/")
async def root():
    """Root endpoint with API information."""
    return {
        "name": "AI Memory Pipeline",
        "version": "1.0.0",
        "status": "running",
        "endpoints": {
            "/health": "Health check",
            "/api/v1/process": "Process documents (chunk + dedup + index)",
            "/api/v1/search": "Search memories (embed + Qdrant lookup)",
            "/api/v1/status": "Service status"
        }
    }


@app.post("/api/v1/process")
async def process_document(request: ProcessRequest):
    """Chunk a document, check every chunk for duplicates, then index the new ones.

    Pipeline: chunking (/chunk) -> deduplication (/check) per chunk
    -> Qdrant upsert of non-duplicate chunks. Chunking is a hard dependency
    (no chunks, nothing to dedup); dedup and indexing are soft dependencies —
    their failures degrade gracefully and are reported in the response.
    """
    # Step 1 — chunking (hard dependency)
    try:
        chunk_response = await _http_post(
            f"{CHUNKING_URL}/chunk",
            {
                "content": request.content,
                "filename": request.filename,
                "content_type": request.content_type,
                "force_type": request.force_type,
            },
            service_name="chunking",
        )
    except PeerError as exc:
        if exc.status_code is not None and 400 <= exc.status_code < 500:
            raise HTTPException(status_code=exc.status_code, detail=f"Chunking rejected request: {exc}")
        raise HTTPException(status_code=502, detail=f"Chunking service unavailable: {exc}")

    chunks: List[Dict[str, Any]] = chunk_response.get("chunks", [])
    base_id = (request.filename or "document").rsplit(".", 1)[0] if request.filename else "document"

    # Step 2 — dedup check per chunk (soft dependency)
    results = []
    duplicates_found = 0
    for chunk in chunks:
        doc_id = f"{base_id}#{chunk.get('chunk_index', 0)}"
        try:
            dedup = await _http_post(
                f"{DEDUP_URL}/check",
                {
                    "doc_id": doc_id,
                    "content": chunk["content"],
                    "fuzzy_threshold": request.fuzzy_threshold,
                },
                service_name="deduplication",
            )
            if dedup.get("is_duplicate"):
                duplicates_found += 1
        except PeerError as exc:
            dedup = {"status": "unavailable", "error": str(exc)}
        results.append({"chunk": chunk, "dedup": dedup})

    # Step 3 — index non-duplicate chunks into Qdrant (soft dependency)
    docs_to_index = []
    for entry in results:
        if isinstance(entry["dedup"], dict) and entry["dedup"].get("is_duplicate"):
            continue
        chunk = entry["chunk"]
        doc_id = f"{base_id}#{chunk.get('chunk_index', 0)}"
        docs_to_index.append(
            {
                # Deterministic UUID: idempotent re-upsert on reprocessing, and a
                # valid Qdrant point ID (raw 'doc#0' strings are rejected).
                "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, doc_id)),
                "text": chunk["content"],
                "metadata": {
                    "source_filename": request.filename,
                    "doc_id": doc_id,
                    "chunk_index": chunk.get("chunk_index", 0),
                    "processed_at": datetime.now(timezone.utc).isoformat(),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "session_id": request.session_id,
                },
            }
        )

    collection_name = request.collection or DEFAULT_INDEX_COLLECTION
    index_status = "skipped"
    if docs_to_index:
        try:
            target = await _resolve_collection(collection_name)
            manager = get_qdrant_manager()
            ok = await asyncio.to_thread(manager.upsert_documents, target, docs_to_index)
            index_status = "ok" if ok else "failed"
        except Exception as exc:  # indexing must never fail the request
            logger.warning("Indexing failed for %s: %s", base_id, exc)
            index_status = "failed"

    # Phase 3: track session history (if session_id provided)
    # Always track the original content so duplicate documents still update
    # the session's token count and last_access timestamp.
    session_info = None
    if request.session_id:
        try:
            sm = get_session_manager()
            session = sm.add_to_session(request.session_id, request.content, entry_type="chunk")
            session_info = {
                "session_id": request.session_id,
                "total_tokens": session["total_tokens"],
                "has_summary": session.get("has_summary", False),
            }
        except Exception as exc:
            logger.warning("Failed to track session %s: %s", request.session_id, exc)

    return {
        "chunks": results,
        "total_chunks": len(results),
        "duplicates_found": duplicates_found,
        "indexed_chunks": len(docs_to_index) if index_status == "ok" else 0,
        "collection": collection_name,
        "index_status": index_status,
        "source_filename": request.filename,
        "session": session_info,
    }


async def _resolve_collection(collection: Optional[str]) -> str:
    """Verify Qdrant reachability and resolve the target collection."""
    try:
        response = await asyncio.to_thread(
            requests.get, f"{QDRANT_URL}/collections", timeout=HEALTH_TIMEOUT
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Qdrant unreachable at {QDRANT_URL}: {exc}")

    names = [c.get("name") for c in response.json().get("result", {}).get("collections", [])]
    if collection is None:
        if not names:
            raise HTTPException(status_code=404, detail="No collections found in Qdrant — nothing to search")
        return names[0]
    if collection not in names:
        available = ", ".join(n for n in names if n) if names else "none"
        raise HTTPException(
            status_code=404,
            detail=f"Collection '{collection}' not found. Available: {available}"
        )
    return collection


def _log_retrieval_scores(query: str, collection: str, hits: List[Dict[str, Any]]) -> None:
    """Phase 1 baseline metric: log each retrieved chunk's similarity score
    alongside its index timestamp so relevant-but-stale results can be told
    apart from noise. Emits one summary line plus one line per hit."""
    now = datetime.now(timezone.utc)
    logger.info("RETRIEVAL query=%r collection=%s hits=%d", query, collection, len(hits))
    for rank, hit in enumerate(hits):
        payload = hit.get("payload") or {}
        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        processed_at = (
            payload.get("processed_at")
            or (metadata.get("processed_at") if isinstance(metadata, dict) else None)
        )
        age_days: Optional[float] = None
        if isinstance(processed_at, str):
            try:
                stamped = datetime.fromisoformat(processed_at.replace("Z", "+00:00"))
                age_days = (now - stamped).total_seconds() / 86400.0
            except ValueError:
                logger.debug(
                    "Unparseable processed_at for hit %s: %r", hit.get("id"), processed_at
                )
        logger.info(
            "RETRIEVAL hit rank=%d id=%s score=%.6f processed_at=%s age_days=%s",
            rank + 1,
            hit.get("id"),
            float(hit.get("score") or 0.0),
            processed_at if processed_at is not None else "unknown",
            f"{age_days:.2f}" if age_days is not None else "unknown",
        )


def _apply_recency_decay(hits: List[Dict[str, Any]], decay_lambda: float) -> List[Dict[str, Any]]:
    """Phase 2: apply exponential recency decay to raw semantic scores.

    FinalScore = SemanticScore × e^(-λ × age_days)

    Documents without a parseable ``processed_at`` / ``created_at`` timestamp
    are returned unchanged (decay is skipped so we don't silently penalise
    pre-existing data).
    """
    now = datetime.now(timezone.utc)
    decayed: List[Dict[str, Any]] = []
    for hit in hits:
        payload = hit.get("payload") or {}
        ts_raw = (
            payload.get("created_at")
            or (payload.get("metadata") or {}).get("created_at")
            or payload.get("processed_at")
            or (payload.get("metadata") or {}).get("processed_at")
        )
        if not isinstance(ts_raw, str):
            decayed.append(hit)
            continue
        try:
            doc_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except ValueError:
            decayed.append(hit)
            continue
        age_days = (now - doc_dt).total_seconds() / 86400.0
        if age_days < 0:
            age_days = 0.0
        weight = math.exp(-decay_lambda * age_days)
        score = float(hit.get("score") or 0.0)
        decayed.append({
            "id": hit["id"],
            "score": score * weight,
            "payload": hit.get("payload") or {},
            "_raw_score": score,  # keep original for observability
            "_age_days": age_days,
        })
    return decayed


async def _run_search(query: str, collection: Optional[str], limit: int, session_id: Optional[str] = None):
    """Embed the query with LM Studio and search Qdrant for similar memories."""
    target = await _resolve_collection(collection)

    # Embedding via LM Studio's OpenAI-compatible API (raises RuntimeError if down)
    try:
        embedder = get_embedder()
        vector = await asyncio.to_thread(embedder.generate_single_embedding, query)
    except PeerError as exc:
        raise HTTPException(status_code=502, detail=f"LM Studio misconfigured: {exc}")
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=f"LM Studio embedding failed: {exc}")
    if not vector:
        raise HTTPException(status_code=502, detail="LM Studio returned an empty embedding")

    # Similarity search (Qdrant connectivity already verified above)
    manager = get_qdrant_manager()
    hits = await asyncio.to_thread(manager.search_similar, target, vector, limit, None, session_id)

    # Phase 2: apply recency decay to raw scores
    hits = _apply_recency_decay(hits, RECENT_DECAY_LAMBDA)

    # Phase 2: sort by decayed score (descending) — Qdrant returns by raw score
    hits.sort(key=lambda h: float(h.get("score") or 0.0), reverse=True)

    _log_retrieval_scores(query, target, hits)

    # Phase 3: fetch session summary for context injection (if session_id provided)
    session_summary = None
    has_summary = False
    if session_id:
        try:
            sm = get_session_manager()
            # Fetch the latest summary
            session_summary = sm.get_session_summary(session_id)
            has_summary = bool(session_summary)
        except Exception as exc:
            logger.warning("Failed to fetch session summary for %s: %s", session_id, exc)

    return {
        "query": query,
        "collection": target,
        "total_results": len(hits),
        "decay_lambda": RECENT_DECAY_LAMBDA,
        "session_id": session_id,
        "has_summary": has_summary,
        "summary": session_summary,
        "results": [
            {
                "id": hit["id"],
                "score": round(float(hit["score"]), 6),
                "payload": hit["payload"],
                "raw_score": round(float(hit.get("_raw_score") or 0.0), 6),
                "age_days": round(hit.get("_age_days") or 0.0, 2),
            }
            for hit in hits
        ],
    }


@app.post("/api/v1/search")
async def search_post(request: SearchRequest):
    """Embed the query with LM Studio and search Qdrant for similar memories."""
    return await _run_search(request.query, request.collection, request.limit, request.session_id)


@app.get("/api/v1/search")
async def search_get(
    q: str = Query(..., min_length=1, description="Query text to embed and search"),
    collection: Optional[str] = Query(None),
    limit: int = Query(10, ge=1, le=100),
    session_id: Optional[str] = Query(None, description="Filter results to a specific session"),
):
    """GET variant of /api/v1/search (query text as ?q=...)."""
    return await _run_search(q, collection, limit, session_id)


async def _probe_service(name: str, url: str) -> Dict[str, Any]:
    """Probe a peer service's /health endpoint.

    Tries the configured URL (compose service name) first, then falls back
    to 127.0.0.1 for single-container / local deployments. Returns the
    probe latency in milliseconds for observability.
    """
    def _call(target_url: str):
        response = requests.get(f"{target_url}/health", timeout=HEALTH_TIMEOUT)
        response.raise_for_status()
        try:
            return response.json()
        except ValueError:
            return {}

    last_error: Optional[str] = None
    for target_url in (url, _fallback_url(url, name)):
        if target_url is None:
            continue
        start = time.perf_counter()
        try:
            detail = await asyncio.to_thread(_call, target_url)
        except (requests.RequestException, Exception) as exc:
            last_error = str(exc)
            if target_url == url:
                continue  # primary failed — try the fallback below
            return {
                "service": name,
                "status": "unreachable",
                "url": url,
                "latency_ms": round((time.perf_counter() - start) * 1000, 1),
                "error": last_error,
            }
        return {
            "service": name,
            "status": "healthy",
            "url": target_url,
            "latency_ms": round((time.perf_counter() - start) * 1000, 1),
            "detail": detail,
        }
    return {
        "service": name,
        "status": "unreachable",
        "url": url,
        "error": last_error or "no reachable endpoint",
    }


async def _probe_infrastructure() -> Dict[str, Any]:
    """Check Qdrant and LM Studio directly (not via the peer services)."""

    async def check_qdrant():
        try:
            response = requests.get(f"{QDRANT_URL}/collections", timeout=HEALTH_TIMEOUT)
            response.raise_for_status()
            collections = [c.get("name") for c in response.json().get("result", {}).get("collections", [])]
            return {"status": "healthy", "url": QDRANT_URL, "collections": len(collections)}
        except requests.RequestException as exc:
            return {"status": "unreachable", "url": QDRANT_URL, "error": str(exc)}

    async def check_lm_studio():
        try:
            host, port = _lm_studio_host_port()
        except PeerError as exc:
            return {"status": "misconfigured", "url": LM_STUDIO_URL, "error": str(exc)}
        base = f"http://{host}:{port}"

        def _call():
            response = requests.get(f"{base}/v1/models", timeout=HEALTH_TIMEOUT)
            response.raise_for_status()
            return len(response.json().get("data", []))

        try:
            models = await asyncio.to_thread(_call)
            return {"status": "healthy", "url": base, "models": models}
        except requests.RequestException as exc:
            return {"status": "unreachable", "url": base, "error": str(exc)}

    qdrant, lm_studio = await asyncio.gather(check_qdrant(), check_lm_studio())
    return {"qdrant": qdrant, "lm_studio": lm_studio}


@app.get("/api/v1/status")
async def service_status():
    """Aggregated health of all peer services and backing infrastructure."""
    peers = await asyncio.gather(*[_probe_service(name, url) for name, url in PEER_SERVICES.items()])
    infrastructure = await _probe_infrastructure()

    healthy_peers = [p["service"] for p in peers if p["status"] == "healthy"]
    all_healthy = (
        len(healthy_peers) == len(peers)
        and all(i["status"] == "healthy" for i in infrastructure.values())
    )

    return {
        "status": "healthy" if all_healthy else ("degraded" if healthy_peers else "unhealthy"),
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "services": peers,
        "infrastructure": infrastructure,
    }


@app.on_event("startup")
async def startup_event():
    """Initialize services on startup."""
    logger.info(
        "AI Memory Pipeline Gateway starting up (peers: %s)",
        ", ".join(f"{name}={url}" for name, url in PEER_SERVICES.items()),
    )
    # Start periodic session cleanup in the background
    _start_periodic_cleanup()


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on shutdown."""
    logger.info("AI Memory Pipeline Gateway shutting down")
