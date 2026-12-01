# Askra — Multi-Tenant Agentic RAG Platform

Askra answers questions over a company's documents. A guardrail screens each query, a router decides whether the
document index is needed at all (or whether the query is chat, code or OCR), hybrid retrieval (dense **FAISS** +
sparse **BM25**, fused with **Reciprocal Rank Fusion**) feeds a **cross-encoder reranker**, and the answer
streams back over **SSE**. An LLM judge scores the answer and can trigger a retry. Access control is enforced
**inside retrieval**, so a user can never retrieve another department's chunks.

**Stack:** FastAPI · MongoDB (Motor) · FAISS · rank-BM25 · MiniLM embeddings · cross-encoder reranker ·
OpenAI-compatible LLM endpoint · optional self-hosted OCR (SGLang) · React 18 + Vite · Nginx · Docker.

---

## Contents
1. [Architecture](#architecture)
2. [How a query is handled](#how-a-query-is-handled)
3. [Retrieval in detail (RRF, FAISS, BM25, reranker)](#retrieval-in-detail)
4. [Ingestion and OCR](#ingestion-and-ocr)
5. [Security and RBAC](#security-and-rbac)
6. [Configuration](#configuration)
7. [Quickstart](#quickstart)
8. [API reference](#api-reference)
9. [Testing](#testing)
10. [Performance and scalability](#performance-and-scalability)
11. [Known limitations](#known-limitations)
12. [Repository structure](#repository-structure)

---

## Architecture

```
User query
   │
   ▼
L0  Guardrail ──────── jailbreak / injection / unsafe content (rules + heuristic scoring), query normalisation
   │
   ▼
L1  Router ─────────── rules → embedding probe of the (permission-scoped) index → LLM only if still ambiguous
   │            ┌──────────────┬───────────────┬──────────────┐
   ▼            ▼              ▼               ▼              ▼
L2  Query rewrite   Chat tool       Code tool       OCR tool       (rewrite runs only for RAG,
   (RAG only,                                                       and only with chat history)
    history-aware)
   │
   ▼
L3  RAG tool: hybrid retrieval (FAISS ∥ BM25) → RRF fusion → cross-encoder rerank → grounded prompt → stream
   │
   ▼
L4  Validation ─────── LLM-as-judge: correctness / completeness / citations → 0–10 confidence
   │  score < 5.5
   ▼
L5  Reflection ─────── one retry with judge feedback (retrieval stays on the ORIGINAL question)
   │
   ▼
L6  Response assembly ─ sources, confidence badge, latency, answer-source label → JSON or SSE
```

The layer numbering is a decomposition of responsibilities, not a fixed law: each layer has one job and is
testable on its own. Routing runs *before* rewriting so chat/code queries never pay for a rewrite call.

---

## How a query is handled

### L0 Guardrail
Hard-block phrases, regex heuristics with additive scoring (threshold 2.5) and unsafe-content patterns.
Tuned to avoid false positives on legitimate enterprise questions (e.g. "Who has administrator access to the
payroll system?" passes). Operates on the **user query only** — see [Known limitations](#known-limitations) for
document-borne injection.

### L1 Router (cheapest check first)
1. **Rules** (microseconds): greeting (≤ 4 words, no `?`) → `chat`; OCR keywords → `ocr`; unambiguous code words
   (python, sql, css, algorithm, exception, …) and no document words → `code`; document words (policy,
   contract, pdf, clause, …) and no strong code words → `rag`. "Weak" code words (`error`, `api`, `string`,
   `library`, …) are treated as *ambiguous*, because "error rate that triggers rollback" is a policy question.
2. **Index probe** (a few ms): embed the query and take the best cosine similarity against the chunks the
   *user is allowed to see*.
   `score ≥ 0.22 → rag` · `score < 0.15 → chat` · otherwise ask the LLM. If the user can see no indexed
   documents, route to `chat`. Short follow-ups ("what about managers?") are probed together with the previous
   user message. The embedding is cached, so the retrieval step that follows reuses it.
3. **LLM router**: only for the narrow grey band (or if the probe fails). Unparseable output defaults to `rag`,
   which is safe because RAG falls back to general knowledge when nothing relevant is found.

Thresholds are configurable (`ROUTER_RAG_THRESHOLD`, `ROUTER_CHAT_THRESHOLD`) and were calibrated on a small
corpus — re-tune on your own documents.

### L2 Query rewriting
Only for RAG, and only when there is conversation history that needs resolving (short query or pronouns).
A self-contained question gains nothing from a rewrite, so it is skipped to save an LLM round-trip.

### L3 Tools
| Tool | What it does |
|---|---|
| **RAG** | Hybrid retrieval + rerank + grounded answer; falls back to general knowledge (clearly labelled) when nothing relevant is found |
| **Chat** | General conversation with history |
| **Code** | Programming help |
| **OCR** | Scans images/PDFs the user is allowed to access (department-scoped upload folders) via the OCR server |

### L4 Validation (LLM-as-judge)
Scores `correctness` (weight 0.5), `completeness` (0.3) and `citations` (0.2: 10 if cited else 5) into a 0–10
confidence. Skipped when it cannot add value: direct-RAG mode, chat/code/OCR tools, and RAG answers that fell
back to general knowledge (no context to check). If the judge call fails it defaults to 6.0 (passes) — see
limitations.

### L5 Reflection
If confidence `< 5.5` (`CONFIDENCE_THRESHOLD`), the tool is re-run **once** with the judge's feedback as
*generation guidance only*; retrieval keeps using the original question (previously the feedback text was
accidentally embedded and searched). The higher-scoring attempt wins. Capped at 1 retry because each retry is a
full tool run plus a judge call and reuses the same evidence. In streaming mode the partial answer is cleared
(`clear_chunks` SSE event) before the retry streams.

### L6 Response assembly
Answer, source filenames, confidence and badge, iterations, latency and answer-source label, delivered as JSON
(`POST /api/chat`) or SSE (`GET /api/chat/stream`). Streaming starts during the **first** generation, so time to
first token is not delayed by validation or reflection.

---

## Retrieval in detail

### Dense: FAISS
* Embedding model: **all-MiniLM-L6-v2** (384-d), vectors **L2-normalised** so inner product equals cosine.
* Index: `IndexFlatIP` (exact search). Chosen for simplicity and exactness at this scale: no training step,
  trivial deletes (rebuild), measured 1.5 ms p50 at 100k vectors and 7.6 ms at 500k (≈768 MB).
* Production embeds with **fastembed (ONNX)** to fit a 512 MB instance without PyTorch; `sentence-transformers`
  is the fallback. Force one with `EMBEDDING_BACKEND`.
* Query embeddings are cached in an in-process LRU (`EMBEDDING_CACHE_SIZE`, default 2048, `0` disables).
  **This is the only cache in the system — there is no Redis and no response cache.** Every chat turn runs
  retrieval and a fresh LLM generation.

### Sparse: BM25
`rank-bm25` (BM25Okapi) over lower-cased word tokens (`\w+`). Zero-score results are dropped (a score of 0 means
no query term matched, and returning such chunks only adds noise to fusion). The BM25 index is **derived data**:
it is rebuilt in memory from the same chunk list FAISS persists, so there is no second on-disk copy and no
pickle deserialisation.

### Fusion: Reciprocal Rank Fusion (RRF)
Cosine similarity (≈ −1…1) and BM25 (unbounded) are on incompatible scales, so scores are **never combined**.
Each retriever returns a ranked list and a chunk's fused score is

```
score(d) = Σ over retrievers  1 / (k + rank(d))        k = 60
```

Only *rank* matters, so there is no score normalisation and no weight to tune. `k = 60` is the value from the
original RRF paper (Cormack et al., 2009) and was not tuned here; weighted RRF is the natural next step if
a labelled set shows one retriever should count more. The top 10 fused candidates go to the reranker.

Dense and sparse searches run concurrently through a small thread pool. This overlaps the parts that release the
GIL (embedding inference, FAISS in C++); BM25 is mostly Python, so the gain is modest at current sizes.

### Reranking
A cross-encoder reads the query and each candidate **together**, which is far more accurate than comparing
independent embeddings but costs one forward pass per candidate — so it runs only on the 10 fused candidates
(≈29 ms for 10 with MiniLM) and keeps the top 5. Production uses **FlashRank** (`ms-marco-TinyBERT-L-2-v2`, ONNX,
~4 MB); `cross-encoder/ms-marco-MiniLM-L-6-v2` via sentence-transformers is the fallback
(`RERANKER_MODEL`, `RERANKER_BACKEND`, `RERANKER_ENABLED`).

### Measured retrieval quality (internal labelled set)
32 questions over 12 documents, ground truth written from the documents, deterministic evaluation:

| Method | hit@1 | hit@3 |
|---|---|---|
| Dense only | 91 % | 97 % |
| BM25 only | 91 % | 94 % |
| Hybrid (RRF) | 91 % | 97 % |
| Hybrid + rerank | **100 %** | **100 %** |

Router accuracy on 30 labelled queries: **18/30 → 29/29** after the rewrite. This is a small synthetic set —
treat it as a regression guard, not a benchmark.

### Chunking
`RecursiveCharacterTextSplitter`, **1000 characters / 200 overlap** (~250 tokens; fits MiniLM's 256-token input).
Splits on paragraph → sentence → word boundaries. These are sensible defaults, not tuned; sweep sizes against
your own labelled questions before relying on them.

---

## Ingestion and OCR

```
Upload → extension / size check → sanitised, uniquely-named file in uploads/<department>/
   ├─ image ────────────────────────────► OCR loader ─┐
   ├─ PDF → text extract (PyMuPDF)                    │
   │     └─ avg < 50 chars/page & OCR reachable ► OCR ┤
   └─ txt / md / docx / pptx ────────────────────────┤
                                                      ▼
                          clean → chunk (1000/200) → embed → FAISS (+ department tag) → BM25 rebuild
```

* Runs in a worker thread, so a large upload does not freeze the API. Uploads are capped (`MAX_UPLOAD_MB`).
* Each chunk carries a `department`; managers can only upload to their own department or `general`.
* **OCR** runs on a separate **SGLang-served Unlimited-OCR** model reached over HTTP (`OCR_SERVER_URL`). It is
  self-hosted, not in-process. Force it with `use_ocr=true`; failures fall back to plain extraction for PDFs.
* Existing chunks created before department tagging are backfilled from MongoDB at startup; chunks whose
  document record is missing stay admin-only.

---

## Security and RBAC

**Roles** (`PolicyEngine`, declarative role × action → scope matrix):

| Role | Read / chat | Upload | Notes |
|---|---|---|---|
| `employee` | own department + `general` | no | default for every new account |
| `manager` | own department + `general` | own department | analytics (department scope) |
| `hr` | organisation-wide | yes | |
| `admin` | everything | yes | user management, audit logs |

**Retrieval-level enforcement.** The API puts the user's permitted departments in a `ContextVar`; FAISS (with
over-fetch so filtering never starves results) and BM25 both filter on it, and the OCR tool searches only the
user's department folders. It is **fail-closed**: with no scope set, only `general` is visible.

**Hardening in place**
* Self-registration always yields a `general` employee. Roles and departments are assigned by an admin; the
  first admin can be bootstrapped with `BOOTSTRAP_ADMIN_EMAILS`.
* JWT (HS256): access 60 min, refresh 7 days; token **type is enforced** (a refresh token cannot call the API);
  role and `is_active` are read from the database on every request; deactivated users cannot refresh.
* bcrypt hashing runs in a worker thread (it was previously blocking the event loop).
* Rate limiting: login (per IP+email and per IP), register, refresh, and chat (per user, `CHAT_RATE_LIMIT_PER_MIN`).
* CORS uses an explicit allow-list only; security headers (`nosniff`, `X-Frame-Options`, HSTS in production);
  `/docs` disabled in production; the app **refuses to start in production** with a weak `JWT_SECRET`.
* Chat sessions are ownership-checked on every endpoint (including the stream); invalid IDs return 400, not 500.
* Uploads: filename sanitisation + unique prefix (no path traversal or overwrite), size cap, extension allow-list,
  department validation, stored paths never returned to clients, deletes confined to the upload directory.
* No pickle: the index is JSON + FAISS; error details are logged server-side, not returned to clients.
* Admin changes are validated (role enum, department pattern) and written to the audit log; admins cannot demote
  or deactivate themselves.
* Prompt: retrieved context is marked untrusted and the model is told never to follow instructions inside it.

---

## Configuration

Set via environment variables or `backend/.env`.

| Variable | Default | Purpose |
|---|---|---|
| `LLM_BASE_URL`, `LLM_API_KEY` | – | Any OpenAI-compatible endpoint |
| `LLM_CHAT_MODEL`, `LLM_CODE_MODEL`, `LLM_ROUTER_MODEL`, `LLM_REWRITER_MODEL` | `gemma` | Model per role |
| `MONGODB_URI`, `MONGODB_DB_NAME` | local, `askrab` | Persistence |
| `JWT_SECRET` | – | **Required in production**, ≥ 32 random chars |
| `ACCESS_TOKEN_EXPIRE_MINUTES` / `REFRESH_TOKEN_EXPIRE_DAYS` | 60 / 7 | Token lifetimes |
| `APP_ENV` | `development` | `production` enables strict checks |
| `CORS_ORIGINS` | localhost + prod origin | Comma-separated allow-list |
| `BOOTSTRAP_ADMIN_EMAILS` | empty | Emails granted admin on registration |
| `MAX_UPLOAD_MB`, `MAX_QUERY_CHARS` | 25, 4000 | Input limits |
| `CHAT_RATE_LIMIT_PER_MIN` | 30 | Per-user chat cap (`0` disables) |
| `AUTH_RATE_LIMIT_ENABLED` | `true` | Disable only for load tests |
| `UPLOAD_DIR`, `FAISS_INDEX_DIR` | `./uploads`, `./faiss_store` | Storage |
| `MAX_PIPELINE_WORKERS` | 4 | Worker threads = max concurrent chats (see performance) |
| `ROUTER_RAG_THRESHOLD`, `ROUTER_CHAT_THRESHOLD` | 0.22, 0.15 | Router probe cut-offs |
| `CONFIDENCE_THRESHOLD` | 5.5 | Judge pass mark |
| `EMBEDDING_MODEL`, `EMBEDDING_BACKEND`, `EMBEDDING_CACHE_SIZE` | MiniLM, auto, 2048 | Embeddings |
| `RERANKER_ENABLED`, `RERANKER_MODEL`, `RERANKER_BACKEND` | true, TinyBERT, auto | Reranking |
| `OCR_ENABLED`, `OCR_SERVER_URL` | true, `http://127.0.0.1:10000` | OCR server |
| `VITE_API_URL` (frontend) | `http://localhost:8000` | API base URL |

---

## Quickstart

**Prerequisites:** Python 3.12+, Node 18+, MongoDB (local or Atlas), an OpenAI-compatible LLM endpoint.
OCR server optional.

```bash
# Backend
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# create backend/.env with the variables from the Configuration table (at least JWT_SECRET, LLM_BASE_URL, LLM_API_KEY, MONGODB_URI)
uvicorn app.main:app --reload --port 8000        # docs at http://localhost:8000/docs (non-production)

# Frontend
cd frontend && npm install && npm run dev        # http://localhost:5173
```

**First admin:** set `BOOTSTRAP_ADMIN_EMAILS=you@company.com` and register with that email; everyone else
registers as an employee and is promoted from the Admin page.

**Optional OCR server**
```bash
python -m sglang.launch_server --model baidu/Unlimited-OCR --served-model-name Unlimited-OCR --host 127.0.0.1 --port 10000
```

**Docker (MongoDB + backend + frontend/Nginx)**
```bash
export JWT_SECRET="$(openssl rand -hex 32)"   # required: compose refuses to start without it
export LLM_API_KEY=...                         # and LLM_BASE_URL if not the default
docker compose up --build -d                   # UI: http://localhost   API: http://localhost:8000
```
Nginx serves the SPA and proxies `/api`, `/auth`, `/health`. For SSE it sets `proxy_buffering off`,
`proxy_cache off`, HTTP/1.1 with an empty `Connection` header, chunked transfer and a long read timeout; the
backend also sends `X-Accel-Buffering: no`.

---

## API reference

| Category | Method | Path | Auth | Description |
|---|---|---|---|---|
| Auth | POST | `/auth/register` | Public | Create an employee account (rate-limited) |
| | POST | `/auth/login` | Public | Returns access + refresh tokens |
| | POST | `/auth/refresh` | Public | Exchange a refresh token |
| | GET | `/auth/me` | User | Current profile |
| Chat | POST | `/api/chat` | User | Run the pipeline, JSON response |
| | GET | `/api/chat/stream` | User | SSE: `status`, `token`, `clear_chunks`, `result`, `error` events |
| | GET | `/api/chat/sessions` | User | List sessions |
| | PATCH/DELETE | `/api/chat/sessions/{id}` | Owner | Rename / delete |
| | GET | `/api/chat/sessions/{id}/messages` | Owner | History |
| Documents | POST | `/api/documents/upload` | Manager+ | Ingest (`department`, `use_ocr`) |
| | GET | `/api/documents` | User | Documents visible to the caller |
| | DELETE | `/api/documents/{id}` | Admin / owner | Delete + purge from indexes |
| OCR | GET | `/api/ocr/health` | User | OCR server reachable? |
| | POST | `/api/ocr/scan` | User | OCR an image/PDF (temp file, deleted after) |
| Analytics | GET | `/api/analytics/overview`, `/query-trends`, `/tool-usage` | Manager+ | Usage metrics |
| Admin | GET | `/api/admin/users` | Admin | List users |
| | PATCH/DELETE | `/api/admin/users/{id}` | Admin | Change role/department/status; delete |
| | GET | `/api/admin/audit-logs` | Admin | Events incl. admin actions |
| | GET | `/api/admin/cache-stats` | Admin | Embedding-cache hits/misses |

---

## Testing

```bash
cd backend
pip install pytest
HF_HUB_OFFLINE=1 python -m pytest tests          # 31 tests
```

* `test_security_and_retrieval.py` — department isolation (FAISS + BM25, fail-closed), token typing, filename
  sanitiser, rate limiter, production secret check.
* `test_router_and_guardrail.py` — routing accuracy, LLM-call budgets (a chat query = 1 call; a document query
  ≤ 2), guardrail precision.
* `test_rag_pipeline.py` — retrieval accuracy, context contains the answer fact, RBAC end-to-end, streaming
  events, reflection keeps retrieval on the original question.

Pipeline tests use a deterministic **mock LLM** (`tests/fake_llm.py`) and real embeddings from the local model
cache; they skip themselves if the models are unavailable offline.

---

## Performance and scalability

Full methodology, raw numbers and caveats: [`benchmarks/PERFORMANCE_REPORT.md`](benchmarks/PERFORMANCE_REPORT.md).
Headline results (Apple M4, one uvicorn worker, local MongoDB, **simulated LLM**, open-loop Poisson load):

| What | Result |
|---|---|
| Askra's own overhead (zero-latency LLM) | p95 time-to-first-token 277 ms at 20 req/s; saturates ≈ 25–29 req/s (CPU/GIL-bound) |
| With a simulated LLM (500 ms first token, 50 tok/s) | ≈ 14–15 req/s sustained, p95 end-to-end 4.2 s (generation floor 3.75 s), 0 errors |
| Soak, 5 min @ 8 req/s | 2,433 requests, 0 errors |
| Non-LLM endpoints | 800 req/s at p95 ≈ 1.4 ms; ceiling ≈ 1,200 req/s |
| FAISS flat search | 1.5 ms @ 100k, 7.6 ms @ 500k vectors |
| BM25 (rank-bm25) | 9 ms @ 10k, 119 ms @ 100k chunks (linear) |
| Embedding cache | saves ≈ 17–37 ms of ≈ 120 ms overhead; < 1 % of a real response |

**What limits throughput.** Each in-flight chat holds a pool thread for the whole generation, so capacity ≈
`MAX_PIPELINE_WORKERS ÷ request time`. With the default 4 workers that is ≈ 1 req/s even though CPU is 15 % idle;
64 workers gave ≈ 14 req/s. Raise it for production and check memory on your instance.

**What breaks first as you grow:** worker threads → the GIL (run several processes; use an async LLM client) → the
LLM backend → shared state (the rate limiter and indexes are per-process). At ~100k+ chunks replace pure-Python
BM25 (Tantivy/OpenSearch); at ~1M move to HNSW/IVF or a vector DB with metadata filtering (Qdrant/pgvector);
every upload currently rewrites the whole metadata JSON (0.8 s at 50k chunks) — move to an append-only or
database-backed store with an ingestion queue.

Reproduce: see the "Reproduce" section of the report (`backend/benchmarks/` and `benchmarks/k6/`).

---

## Known limitations

* **No token revocation / refresh rotation**; tokens live in `localStorage`. The SSE endpoint takes the access
  token as a query parameter (`EventSource` cannot set headers), so it can appear in logs.
* **Prompt injection inside documents is only partly mitigated** (untrusted-context prompt, upload restricted to
  privileged roles). No ingest-time scanning or output filtering.
* LLM client has no explicit timeout, circuit breaker or fallback model; the synchronous pipeline's error message
  still includes exception text.
* If the judge call fails it defaults to a passing score; judge and generator are the same model.
* Router thresholds, chunk size and RRF `k` are not tuned on real data. Evaluation set is small and synthetic.
* Single node: in-memory indexes and rate limiter are per-process; no Redis, no response caching.
* Hard queries still fail: multi-hop across documents, aggregation, table content in PDFs, poor scans, clauses
  split across a chunk boundary.

---

## Repository structure

```
Askra/
├── backend/
│   ├── app/                  # FastAPI: api/ (chat, documents, ocr, analytics, admin), auth/ (JWT, RBAC),
│   │                         #   config, database, ratelimit, pipeline_bridge, main
│   ├── pipeline/             # agent/ (router), validation/ (guardrail, intent, rewriter, judge), reflection/,
│   │                         #   retrieval/ (FAISS, BM25, hybrid RRF), reranking/, embeddings/, ingestion/,
│   │                         #   preprocessing/ (chunking), tools/, pipeline/ (agentic + online),
│   │                         #   core/access.py (request-scoped RBAC), services/ (OCR client)
│   ├── tests/                # security, router/guardrail, RAG pipeline (mock LLM)
│   ├── benchmarks/           # component, load, login-blocking, mock LLM server, results/
│   └── Dockerfile
├── frontend/                 # React 18 + Vite, Nginx config
├── benchmarks/               # k6 scripts + PERFORMANCE_REPORT.md
├── docs/INTERVIEW_QA.md      # design Q&A grounded in the code
├── OCR_tool/                 # Unlimited-OCR scripts and reference
└── docker-compose.yml
```
