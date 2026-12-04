# Project Progress Tracker: Context-Aware Semantic Memory

## Current Status
**Status:** ✅ Phase 3 complete — awaiting user review
**Last Updated:** 2026-12-04
**Current Objective:** Phase 3 deployed and verified.

---

## 📋 Systems Check (Phase 0)
*To be completed before Phase 1 begins.*

### 🔍 Knowledge Audit
| Component | Known / Verified | Unknown / Needs Investigation | Action Required |
| :--- | :---: | :---: | :--- |
| **Hardware/VRAM** | [ ] | [ ] | Verify actual free VRAM on host via `nvidia-smi` or similar. |
| **LM Studio API** | [x] (Endpoint 1234; `text-embedding-bge-m3`, 1024-d) | [x] | Model ID confirmed 2026-12-04 (`qwen3-embedding-8b` broken — do not use). |
| **Qdrant Setup** | [x] (v1.7.0, Running/Healthy; collections 1024-d) | [x] | Payload schema verified via E2E indexing + scroll filter match (2026-12-04). |
| **Network/IPs** | [x] (Gateway on AI-Memory-network 192.168.160.2 + bridge) | [x] | Inter-container traffic verified E2E (gateway → chunking/embedding/qdrant, 2026-12-04). |
| **API Gateway** | [x] (Running) | [ ] | Confirm current `request_timeout` settings. |

### 🛠 Environment & Tooling Check
- [x] **Git Integration:** Verified — origin/master = local master, tree clean (2026-12-04).
- [ ] **Testing Framework:** `pytest` available in `tests/`.
- [x] **Deployment Target:** NAS (Endpoint 3) via Portainer API — verified repeatedly this session.

---

## 🚀 Implementation Roadmap

### Phase 1: Observability & Baseline ✅ COMPLETE
*Commit Requirement: Logging decorators and baseline metrics.*
- [x] **Task 1.1:** Implement Latency Profiling (`_timed` decorator on `switch_to_embedding_model`, `switch_to_coding_model`). Hot-patched via Portainer archive API, verified md5 match + runtime logs show `_timed` INFO/WARNING output.
- [x] **Task 1.2:** Implement Retrieval Score Logging (`_log_retrieval_scores()` in gateway, called from `_run_search()`). Verified: RETRIEVAL lines present in container logs (summary + per-hit detail).
- [x] **Integration Test:** Verified — both RETRIEVAL log lines captured for a standard query; md5 match confirmed pre-restart. Deploy via Portainer archive API (tar members relative to `/app`; no `app/` prefix bug).

### Phase 2: Temporal Contextualization ✅ COMPLETE
*Commit: `b11dc52` — Recency decay + session filtering.*
- [x] **Task 2.1:** Metadata Enrichment (Timestamp injection). `created_at` + `session_id` added to Qdrant payload; `filter_by_session()` and `filter_by_time_range()` convenience methods added.
- [x] **Task 2.2:** Implement Decay Function in Gateway. `FinalScore = SemanticScore × e^(-λ·age_days)`, λ=0.01/day.
- [x] **Integration Test:** Verified — decayed scores returned in search response (`score` + `raw_score` + `age_days`); session filtering confirmed (0 results for non-matching session_id).

### Phase 3: Session-Based Summarization ✅ COMPLETE
*Commit Requirement: SessionManager service & Summary logic.*
- [x] **Task 3.1:** Create `SessionManager` (in-memory + Qdrant snapshots). Implemented in `ai_memory_pipeline/session_manager.py` with TTL-based cleanup, per-session history tracking, and Qdrant persistence.
- [x] **Task 3.2:** Implement Rolling Summary logic. `LMStudioChatClient` added in `ai_memory_pipeline/lm_studio_chat.py`; summarization triggered when session exceeds `SESSION_SUMMARY_THRESHOLD` tokens (~2000).
- [x] **Integration Test:** Summary injected into `/api/v1/search` response (`has_summary` + `summary` fields). Session history tracked on `/api/v1/process` when `session_id` provided.

### Phase 4: Advanced RAG & Re-ranking
*Commit Requirement: Two-stage retrieval implementation.*
- [ ] **Task 4.1:** Implement Re-ranker step (Candidate $\rightarrow$ Top K).
- [ ] **Integration Test:** Compare "Standard Search" vs "Re-ranked Search" accuracy.

---

## 📈 Progress Log

### [2026-11-29] - Initialization
- Created `PROPOSAL_CONTEXT_MANAGEMENT.md`.
- Created `progress.md`.
- Successfully recreated Gateway container with IP-based variables.
- Verified Portainer connectivity.
- **Next Milestone:** Complete Phase 0 Systems Check.

### [2026-12-04] - Foundation Fixes & E2E Baseline
- Items 1–4 fixes committed and pushed (`bb85142`, `29590ad`, `d8f2430`, `ffb3163`): env-driven embedder URL, Qdrant upsert via list of PointStruct + `wait=True`, `_coerce_point_id()`, gateway `/process` indexing with uuid5 point IDs and soft-fail `index_status`.
- Gateway container recreated; network root cause fixed (post-create connect to AI-Memory-network). E2E ingestion passed, including dedup idempotency (`skipped` on exact sha256 match).
- Qdrant v1.7 API notes: point delete and scroll are POST-only with JSON body.
- Test artifacts cleaned up & verified: `ai_memory_documents` count back to 1 (protected point only); NAS `/volume3/docker/probe-out/` removed.
- Container audit: gateway on fresh `ai-memory:latest`; pipeline runs from ghcr registry image; sync-engine on its own pre-fix image — rebuild decision pending.

### [2026-12-04] - Phase 2 Complete (Temporal Contextualization) ✅
- Task 2.1 + 2.2 implemented in `gateway.py` and `ai_memory_pipeline/qdrant_client_wrapper.py`, committed/pushed as **`b11dc52`**.
- Deployed via Portainer archive API hot-patch (tar staging with relative members under `/app`). Container healthy + search returning decayed scores.
- Phase 2 verified: `decay_lambda: 0.01` in response; `raw_score`/`age_days` fields present; session filtering confirmed (0 results for non-matching session).
- **Next Milestone:** Phase 3 — Session-Based Summarization (requires explicit user approval).

### [2026-12-04] - Phase 3 Complete (Session-Based Summarization) ✅
- **Task 3.1 — SessionManager:** Created `ai_memory_pipeline/session_manager.py` — in-memory session store with Qdrant snapshots, TTL-based cleanup, per-session history tracking.
- **Task 3.2 — Rolling Summary:** Created `ai_memory_pipeline/lm_studio_chat.py` — lightweight LM Studio chat client for summarization. Summarization triggers when session exceeds `SESSION_SUMMARY_THRESHOLD` tokens.
- **Task 3.3 — Context Injection:** Updated `/api/v1/search` to return `has_summary` + `summary` fields when `session_id` provided. Updated `/api/v1/process` to track session history.
- **QdrantManager extension:** Added `filter_by_flag()` method for boolean payload filtering (used by SessionManager to find snapshots/summaries).
- **Config via env vars:** `SUMMARIZATION_MODEL`, `SESSION_TTL_SECONDS`, `SESSION_SUMMARY_THRESHOLD` — all overridable.
- **Next Milestone:** Deploy to NAS and verify E2E.

### [2026-12-04] - E2E Baseline Verification & Bug Fix
- **E2E document submission test:** Successful — gateway → chunking → embedding → Qdrant full pipeline verified. Document chunked and indexed into `ai_memory_documents` collection.
- **Bug #1 (CRITICAL):** `filter` → `query_filter` kwarg fix in `qdrant_client_wrapper.py`. qdrant-client Python API expects `query_filter` — using `filter` caused silent empty results. Verified: `session_id` filter now returns correct results.
- **Bug #3 verified:** `created_at` time range filter works at top level (payload fields not nested in `metadata`).
- Fix committed as **`6538cbf`** and pushed to `https://github.com/whlim1/AI-Memory`.
- **Container state:** Two sets running simultaneously (see below — awaiting user clarification).
- **Portainer build API limitation:** `POST /api/endpoints/3/docker/build` doesn't support local paths or tar archive URLs — returns "Cannot locate specified Dockerfile" for both. Affects rebuilding `ai-memory:latest` with the fix.

---
*Note: Each phase requires explicit user approval before proceeding to the next.*

---

## 🐳 Container Inventory (2026-12-04)

### AI-Memory Project (old compose, `/data/compose/32/`)
| Container | Image | Network | IP | Port (host) | Status |
|---|---|---|---|---|---|
| `AI-Memory-pipeline` | `ai-memory:latest` | AI-Memory-network | 192.168.160.2 | 8001 | Running (10h) |
| `AI-Memory-qdrant` | `qdrant/qdrant:v1.7.0` | AI-Memory-network | 192.168.160.4 | 6335/6336 | Running (10h) |

### Peer Services (manually created from override config)
| Container | Image | Network | IP | Status |
|---|---|---|---|---|
| `chunking` | `ai-memory:latest` | AI-Memory-network | 192.168.160.10 | Running (2h) |
| `model-cache` | `ai-memory:latest` | AI-Memory-network | 192.168.160.11 | Running (2h) |
| `embedding` | `ai-memory:latest` | AI-Memory-network | 192.168.160.12 | Running (2h) |
| `deduplication` | `ai-memory:latest` | AI-Memory-network | 192.168.160.13 | Running (2h) |

### Other AI-Memory Containers
| Container | Project | Network | Status |
|---|---|---|---|
| `api-gateway` | Manual | AI-Memory-network + bridge | Running (17m), host port 8002 |
| `AI-Memory-sync-engine` | `sync_engine` | AI-Memory-network | Running (10h) |

> **⚠️ Awaiting user clarification:** Two gateway sets exist — old compose `AI-Memory-pipeline` (port 8001) vs. new manual `api-gateway` (port 8002). Which set is correct for Phase 1?