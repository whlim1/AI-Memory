"""
SessionManager - session state management with in-memory history and Qdrant snapshots.

Provides per-session tracking, rolling summarization triggers, and persistence
of session snapshots to a dedicated Qdrant collection.

Design:
  - Active sessions stored in a class-level dict (fast access).
  - Every mutation also snapshots to Qdrant (crash recovery).
  - TTL-based cleanup removes stale sessions.
  - Summarization triggered when total token count exceeds a threshold.
"""

import logging
import os
import time
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Token estimation heuristic - ~4 chars per token for mixed English/text.
# This is fast and good enough for triggering summarization.
# ---------------------------------------------------------------------------
def _estimate_tokens(text: str) -> int:
    """Rough token count: ~4 characters per token."""
    return max(1, len(text) // 4)


class SessionManager:
    """Manage active sessions with in-memory history and Qdrant persistence."""

    # Map internal entry types to OpenAI-compatible message roles for
    # summarization prompts.
    _TYPE_TO_ROLE: Dict[str, str] = {
        "chunk": "user",
        "user": "user",
        "assistant": "assistant",
        "summary": "assistant",
    }

    # Default summarization prompt used when no custom prompt is provided.
    _DEFAULT_SUMMARIZATION_PROMPT = (
        "You are a context summarization assistant. "
        "Your job is to extract key facts, decisions, and context from a conversation "
        "and produce a concise summary that will help future context."
    )

    def __init__(
        self,
        qdrant_manager=None,
        chat_client=None,
        collection: str = "session_snapshots",
        ttl_seconds: int = 86400,       # 24 hours
        summary_threshold: int = 2000,   # tokens before triggering summary
        max_summary_tokens: int = 1024,
    ):
        self.qdrant_manager = qdrant_manager
        self.chat_client = chat_client
        self.collection = collection
        self.ttl_seconds = ttl_seconds
        self.summary_threshold = summary_threshold
        self.max_summary_tokens = max_summary_tokens

        # In-memory session store: session_id -> session_data
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

        # Ensure the collection exists, then load active sessions from Qdrant on startup
        if self.qdrant_manager:
            self._ensure_collection()
            self._load_from_qdrant()

    def _ensure_collection(self) -> None:
        """Create the session collection if it does not exist."""
        try:
            collections = self.qdrant_manager.list_collections()
            if self.collection not in collections:
                self.qdrant_manager.create_collection(
                    self.collection,
                    vector_size=1024,
                    distance="Cosine",
                )
                logger.info("Created collection '%s' for session snapshots", self.collection)
        except Exception as exc:
            logger.warning("Failed to ensure collection '%s': %s", self.collection, exc)

    # ------------------------------------------------------------------
    # Session CRUD
    # ------------------------------------------------------------------

    def get_or_create_session(self, session_id: str) -> Dict[str, Any]:
        """Get an existing session or create a new one."""
        with self._lock:
            if session_id not in self._sessions:
                self._sessions[session_id] = {
                    "session_id": session_id,
                    "history": [],
                    "total_tokens": 0,
                    "last_access": time.time(),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "has_summary": False,
                }
                logger.info("Created new session: %s", session_id)
            else:
                self._sessions[session_id]["last_access"] = time.time()
            return self._sessions[session_id]

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Get a session by ID (returns None if not found)."""
        with self._lock:
            return self._sessions.get(session_id)

    def add_to_session(
        self,
        session_id: str,
        content: str,
        entry_type: str = "chunk",
    ) -> Dict[str, Any]:
        """
        Add a history entry to a session.

        Args:
            session_id: Session identifier.
            content: Text content to add.
            entry_type: "chunk" for document chunks, "summary" for summaries.

        Returns:
            The updated session dict.
        """
        session = self.get_or_create_session(session_id)

        token_count = _estimate_tokens(content)
        entry = {
            "type": entry_type,
            "content": content,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "token_count": token_count,
        }

        with self._lock:
            session["history"].append(entry)
            session["total_tokens"] += token_count
            session["last_access"] = time.time()

        # Persist snapshot to Qdrant
        self._snapshot_to_qdrant(session_id)

        # Check if summarization should be triggered (outside lock to avoid
        # holding it during I/O)
        self._check_summarization(session_id)

        return session

    def get_session_summary(self, session_id: str) -> Optional[str]:
        """
        Retrieve the latest summary for a session (from Qdrant).

        Returns the summary text or None if no summary exists.
        """
        if not self.qdrant_manager:
            return None

        try:
            results = self.qdrant_manager.filter_by_flag(
                self.collection, "is_summary", True, limit=100
            )
            # Filter to this session and sort by creation time descending
            session_summaries = [
                (point.get("payload") or {}).get("summary_created_at", "")
                for point in results
                if (point.get("payload") or {}).get("session_id") == session_id
            ]
            if not session_summaries:
                return None
            # Return the most recent summary
            latest = max(session_summaries)
            for point in results:
                payload = (point.get("payload") or {})
                if payload.get("session_id") == session_id and payload.get("summary_created_at") == latest:
                    return payload.get("summary_content")
        except Exception as exc:
            logger.warning("Failed to fetch session summary from Qdrant: %s", exc)
        return None

    def add_summary_to_session(
        self, session_id: str, summary_content: str
    ) -> None:
        """
        Record that a summary was generated for a session.

        Also stores the summary as a Qdrant point for persistence.
        """
        with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id]["has_summary"] = True

        if self.qdrant_manager:
            try:
                point_id = uuid.uuid5(
                    uuid.NAMESPACE_DNS,
                    f"session-summary:{session_id}:{int(time.time() * 1000)}",
                )
                self.qdrant_manager.upsert_points(
                    self.collection,
                    [
                        {
                            "id": str(point_id),
                            "vector": None,  # metadata-only point; no semantic search
                            "payload": {
                                "session_id": session_id,
                                "is_summary": True,
                                "summary_content": summary_content,
                                "summary_created_at": datetime.now(timezone.utc).isoformat(),
                                "created_at": datetime.now(timezone.utc).isoformat(),
                            },
                        }
                    ],
                )
            except Exception as exc:
                logger.warning("Failed to persist summary to Qdrant: %s", exc)

    # ------------------------------------------------------------------
    # Rolling summarization
    # ------------------------------------------------------------------

    def _check_summarization(self, session_id: str) -> None:
        """Trigger summarization if session exceeds threshold.

        The has_summary check and the flag-setting are done under the lock
        to prevent concurrent requests from both triggering summarization
        (TOCTOU race fix).
        """
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return
            if session.get("has_summary"):
                return  # Already summarized
            if session["total_tokens"] < self.summary_threshold:
                return  # Below threshold
            # Mark as summarizing before releasing the lock so concurrent
            # requests won't also trigger summarization.
            session["has_summary"] = True

        # Trigger summarization outside the lock (I/O)
        self._trigger_summarization(session_id)

    def _trigger_summarization(self, session_id: str) -> Optional[str]:
        """
        Send session history to LM Studio for summarization.

        Returns the summary text or None on failure.
        """
        session = self._sessions.get(session_id)
        if not session or not self.chat_client:
            return None

        # Build conversation history for the summarization prompt
        history_messages = [
            {"role": self._TYPE_TO_ROLE[entry["type"]], "content": entry["content"]}
            for entry in session["history"]
            if entry["type"] in self._TYPE_TO_ROLE
        ]

        if not history_messages:
            return None

        logger.info(
            "Triggering summarization for session %s (%d tokens, %d entries)",
            session_id,
            session["total_tokens"],
            len(history_messages),
        )

        summary = self.chat_client.summarize_session(
            history_messages,
            self.summarization_system_prompt,
            max_tokens=self.max_summary_tokens,
        )

        if summary:
            self.add_summary_to_session(session_id, summary)
            logger.info("Summarization complete for session %s", session_id)
        else:
            logger.warning("Summarization failed for session %s", session_id)
            # Reset has_summary so we can retry next time
            with self._lock:
                if session_id in self._sessions:
                    self._sessions[session_id]["has_summary"] = False

        return summary

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _snapshot_to_qdrant(self, session_id: str) -> None:
        """Persist the full session snapshot to Qdrant."""
        if not self.qdrant_manager:
            return

        session = self._sessions.get(session_id)
        if not session:
            return

        try:
            # Use a deterministic UUID as the point ID (Qdrant requires uint64
            # or canonical UUID strings for point IDs).
            point_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"session-snapshot:{session_id}")
            point = {
                "id": str(point_id),
                "vector": None,  # metadata-only point; no semantic search
                "payload": {
                    "session_id": session_id,
                    "is_snapshot": True,
                    "total_tokens": session["total_tokens"],
                    "last_access": session["last_access"],
                    "created_at": session["created_at"],
                    "has_summary": session.get("has_summary", False),
                    "history_entry_count": len(session["history"]),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            }
            self.qdrant_manager.upsert_points(self.collection, [point])
        except Exception as exc:
            logger.warning("Failed to snapshot session to Qdrant: %s", exc)

    def _load_from_qdrant(self) -> None:
        """Load active sessions from Qdrant on startup."""
        if not self.qdrant_manager:
            return

        try:
            results = self.qdrant_manager.filter_by_flag(
                self.collection, "is_snapshot", True, limit=100
            )
            for point in results:
                payload = point.get("payload") or {}
                if not payload.get("is_snapshot"):
                    continue

                session_id = payload.get("session_id")
                if not session_id:
                    continue

                # Only load sessions accessed within TTL window
                last_access = payload.get("last_access", 0)
                if time.time() - last_access > self.ttl_seconds:
                    continue

                self._sessions[session_id] = {
                    "session_id": session_id,
                    "history": payload.get("history", []),
                    "total_tokens": payload.get("total_tokens", 0),
                    "last_access": last_access,
                    "created_at": payload.get("created_at", ""),
                    "has_summary": payload.get("has_summary", False),
                }

            logger.info("Loaded %d active sessions from Qdrant", len(self._sessions))
        except Exception as exc:
            logger.warning("Failed to load sessions from Qdrant: %s", exc)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def cleanup_stale_sessions(self) -> int:
        """Remove sessions that haven't been accessed within the TTL window.

        Returns the number of sessions removed.
        """
        now = time.time()
        stale_ids: List[str] = []
        with self._lock:
            stale_ids = [
                sid
                for sid, sess in self._sessions.items()
                if now - sess["last_access"] > self.ttl_seconds
            ]
            for sid in stale_ids:
                del self._sessions[sid]
                logger.info("Removed stale session: %s", sid)

        return len(stale_ids)

    def get_active_session_ids(self) -> List[str]:
        """Return list of active session IDs (snapshot under lock)."""
        with self._lock:
            return list(self._sessions.keys())

    def get_session_count(self) -> int:
        """Return number of active sessions (snapshot under lock)."""
        with self._lock:
            return len(self._sessions)
