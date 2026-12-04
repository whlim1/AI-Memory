# Implementation Plan: Context-Aware Semantic Memory

## Objective
Transition the AI-Memory Pipeline from a stateless "Simple RAG" system to a stateful, context-aware retrieval system. This will improve the LLM's ability to handle multi-turn conversations, temporal relevance (recency), and high-precision information retrieval.

---

## Phase 1: Observability & Baseline (The "Foundation")
*Goal: Quantify current performance to measure the impact of future changes.*

### 1.1 Retrieval Quality Logging
- [x] **Task:** Modify `gateway.py` to log the "Semantic Distance" of retrieved chunks.
- [ ] **Metric:** Track `score` vs `timestamp` in logs.
- [ ] **Goal:** Identify if "relevant" results are actually "stale" (old) or if they are simply noise.

### 1.2 Latency Profiling
- [x] **Task:** Implement timing decorators for the `LMStudioModelSwitcher`.
- [ ] **Metric:** Measure time spent in `switch_to_embedding_model` vs `switch_to_coding_model`.
-   **Goal:** Quantify the "Context Switching Tax" to optimize model lifecycle management.

---

## Phase 2: Temporal Contextualization (The "Quick Win")
*Goal: Ensure recent information is prioritized during retrieval.*

### 2.1 Metadata Enrichment
- [x] **Task:** Update the ingestion pipeline to include `created_at` (ISO8601) and `session_id` in the Qdrant payload.
- [x] **Task:** Update the `QdrantManager` wrapper to support filtering by time range or session.

### 2.2 Recency-Weighted Retrieval
- [x] **Task:** Implement a "Decay Function" in `gateway.py`.
-   - **Formula:** $FinalScore = SemanticScore \times e^{-\lambda(t_{now} - t_{doc})}$
- [x] **Goal:** Prevent ancient documents from overriding highly relevant recent conversations.
- [x] **E2E Verified (2026-12-04):** Full pipeline test (gateway → chunking → embedding → Qdrant) successful. Decay scores, raw scores, and age_days all present in response. Session filtering confirmed (0 results for non-matching session_id).

### ⚠️ Bug Fix: `filter` → `query_filter`
- **Root cause:** qdrant-client Python API expects `query_filter` kwarg, not `filter`. Using `filter` caused silent empty results.
- **Fix:** `qdrant_client_wrapper.py` line 198 — committed as `6538cbf`, pushed to origin/master.
- **Impact:** `session_id` filter and time range filters now work correctly at payload top level (not nested in `metadata`).

---

## Phase 3: Session-Based Summarization (The "Intelligence") ✅ COMPLETE
*Goal: Provide the LLM with a persistent "Short-Term Memory".*

### 3.1 Session State Management ✅
- [x] **Task:** `SessionManager` implemented in `ai_memory_pipeline/session_manager.py`.
- [x] **Storage:** In-memory dict + Qdrant snapshots (dedicated `session_snapshots` collection). TTL-based cleanup (default 24h).

### 3.2 The "Rolling Summary" Engine ✅
- [x] **Task:** Summarization triggered when session exceeds `SESSION_SUMMARY_THRESHOLD` tokens (default 2000).
- [x] **Process:** 
    1. Session history sent to LM Studio chat completions via `LMStudioChatClient` (`ai_memory_pipeline/lm_studio_chat.py`).
    2. Prompt: *"Summarize the key facts and decisions from this conversation for future context."*
    3. Summary stored as a Qdrant point with `is_summary: true` in the `session_snapshots` collection.

### 3.3 Context Injection ✅
- [x] **Task:** `/api/v1/search` now returns `has_summary` + `summary` fields when `session_id` provided.
- [x] **Response format:** `{summary: "...", has_summary: true, results: [...]}` — caller injects into LLM prompt.
- [x] **Session tracking:** `/api/v1/process` tracks session history when `session_id` provided in request.

---

## Phase 4: Advanced RAG & Re-ranking (The "Gold Standard")
*Goal: Minimize noise and maximize precision.*

### 4.1 Two-Stage Retrieval (Re-ranking)
- [ ] **Task:** Implement a Re-ranker step in `gateway.py`.
-   - **Step A (Candidate Generation):** Fast, cheap vector search (current method).
-   - **Step B (Reranking):** Use the Coding Model to score the top 5 candidates against the user's specific query.
- [ ] **Goal:** Drastically reduce "Hallucinations" caused by semantically similar but contextually irrelevant chunks.

### 4.2 Semantic Chunking Optimization
- [ ] **Task:** Experiment with `semantic_chunking` (splitting text at natural topic shifts) instead of fixed-length character counts.

---

## Resource Requirements & Risks

| Resource | Impact | Mitigation |
| :--- | :--- | :--- |
| **VRAM** | High (requires keeping models loaded longer) | Implement "Graceful Unload" timers. |
| **Latency** | Medium (Re-ranking adds $\approx$ 1-2s) | Make Re-ranking optional via a `high_precision=true` flag. |
| **Complexity** | High (State management is difficult) | Start with Session ID in headers before moving to full DB state. |

---
*Prepared by: AI Agent (OpenCode)*  
*Date: 2026-11-29*
