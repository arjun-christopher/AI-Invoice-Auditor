# Agent FastAPI Service, Fail-Fast Startup & Runtime Configuration Guide

> **Audience:** Written for anyone—including non-technical reviewers, operations teams, and developers. It explains in plain English how the main **`agent`** container boots safely (refusing to start half-broken if any secret, YAML config, or dependency is missing), how it protects uploads and report downloads from path-traversal attacks, how stdout-only logging works cleanly in Docker, and how all 16 REST API endpoints (`http://localhost:8000/docs`) are verified.

---

## 1. What This Service Does (in Plain English)

If PostgreSQL is the vault and Streamlit is the front desk, the **`agent` container** (`agent:v2.1.0`, `main.py`, port `8000`) is the **central operations engine**. Inside one clean FastAPI process, it runs:
1. **Strict 7-Step Fail-Fast Startup:** Before accepting a single HTTP request or processing an invoice, it validates every secret, YAML rule file, database pool, downstream service (`postgres`, `qdrant`, `redis`, `mock-erp`), LangGraph checkpointer, and Qdrant vector dimension. If *anything* is misconfigured, the container exits non-zero immediately with a crystal-clear message in `docker compose logs agent` instead of failing mysteriously hours later!
2. **Background Folder Monitor (`FolderMonitor`):** Watches `/data/incoming` every 3 seconds and feeds stable files into the LangGraph workflow.
3. **All 16 REST API Endpoints:** Serves the Streamlit dashboard and external integrations—handling uploads, invoice details, human decisions, re-validation, rendered PDF page images, HTML/JSON reports, Q&A queries, and Qdrant index rebuilds.

### Fail-Fast 7-Step Startup Sequence (`main.py → lifespan`)

```mermaid
flowchart LR
    S1["1. Validate Settings\nrules.yaml & pipeline.yaml"] --> S2["2. Open 3 Postgres Pools\n(agent, checkpointer, reader)"]
    S2 --> S3["3. wait_for_dependencies()\npostgres, qdrant, redis, mock-erp"]
    S3 --> S4["4. create_checkpointer()\nSetup `agent` schema tables"]
    S4 --> S5["5. vector_store.ensure_collection()\nVerify EMBEDDING_DIM"]
    S5 --> S6["6. Compile Main LangGraph\nwith PostgresSaver"]
    S6 --> S7["7. Start FolderMonitor\n& Serve 16 HTTP Routes"]
```

On graceful container shutdown (`SIGTERM`), `lifespan` stops the `FolderMonitor` worker pool cleanly and closes all 3 PostgreSQL connection pools.

---

## 2. Where Everything Lives in the Project

```text
.
├── main.py                           # FastAPI app, 7-step fail-fast lifespan startup & clean shutdown
├── config/
│   ├── config.py                     # Pydantic BaseSettings (SecretStr passwords, fail-fast missing secrets, URL-encoded DSNs)
│   ├── pipeline.yaml                 # Non-business runtime tuning (review cycles, OCR/language/RAG thresholds, TTL)
│   ├── logging_utils.py              # UtcFormatter (ISO-8601 UTC ms timestamps) + defensive credential/token redaction
│   └── logging.json                  # Stdout-only corporate logging config (never writes log files inside containers)
├── api/
│   ├── schemas.py                    # Pydantic models: HealthResponse, RunResult, RevalidateRequest, QueryRequest/Response, ReindexRequest, ScanResponse
│   └── routes/
│       ├── health.py                 # check_dependencies() & wait_for_dependencies() startup wait loop
│       └── routes.py                 # All 16 REST endpoints (sync `def` -> FastAPI threadpool for blocking I/O)
└── tests/
    ├── unit/
    │   ├── test_agent_api.py         # 9 comprehensive unit tests covering all 16 routes, security guards & fail-fast startup
    │   └── test_agent_api.log        # Clean grouped log
    └── integration/
        ├── test_services_live.py     # Live HTTP tests against running agent (:8000) & streamlit-ui (:8501)
        └── test_services_live.log    # Detailed grouped log
```

---

## 3. Complete Agent HTTP API Reference (All 16 Endpoints)

*(All endpoints intentionally use synchronous `def`: FastAPI dispatches them into its bounded threadpool so blocking PostgreSQL, OCR, PDF rendering, and AWS Bedrock calls never freeze the asyncio event loop.)*

### A. Health & Administration (5 Endpoints)

| Endpoint | Purpose | Success Response | Error / Guard Behavior |
|---|---|---|---|
| `GET /health/live` | Fast liveness probe used by Docker Compose healthcheck | `200 {"status": "ok"}` | Always `200` while Uvicorn is responsive |
| `GET /health` | Deep readiness probe checking `postgres`, `qdrant`, `redis`, `mock_erp`, and `monitor_alive` | `200 {"status": "ok", "dependencies": {...}, "monitor_alive": true}` | Returns **`503 degraded`** if *any* dependency is `false` OR the monitor thread stopped |
| `POST /invoices/scan` | Trigger an immediate folder scan (useful in demos & tests) | `200 {"submitted": N}` | `409` if `MONITOR_ENABLED=false` |
| `POST /admin/reindex` | Rebuild Qdrant vectors from Postgres (`{"invoice_id": null}` = all finalized invoices) | `200 {"requested": N, "indexed": M, "failed": [...]}` | `422` invalid UUID |
| `GET /admin/index-stats` | Active Qdrant collection name & exact vector point count | `200 {"collection": "invoices", "points": N}` | — |

### B. Invoices, HITL Review, Decisions & Re-Validation (5 Endpoints)

| Endpoint | Purpose | Success Response | Error / Guard Behavior |
|---|---|---|---|
| `GET /invoices` | Paginated invoice list (`status`, `vendor`, `limit=1..500`, `offset>=0`) | `200 [summary rows...]` | `422` invalid status enum or out-of-range limit |
| `GET /invoices/{id}` | Full detail bundle (`invoice`, `line_items`, `latest_report`, `discrepancies`, `feedback`) | `200 {detail}` | `422` invalid UUID; `404` unknown invoice |
| `GET /invoices/{id}/review` | Active HITL interrupt payload for an awaiting invoice | `200 {type: "invoice_review", ...}` | `404` unknown or not awaiting review |
| `POST /invoices/{id}/decision` | Submit `approve` / `reject` / `manual_review` (+ optional `corrections`) | `200 RunResult` | `422` invalid `HumanDecision`; `404` unknown; `409` not awaiting review or `InvoiceBusyError` |
| `POST /invoices/{id}/revalidate` | Start fresh validation run on a decided or `validation_error` invoice | `200 RunResult` | `404` unknown; `409` disallowed status (e.g. `awaiting_review`) or locked |

### C. Reports, Document Previews, Secure Upload & Q&A (6 Endpoints)

| Endpoint | Purpose | Success Response | Error / Guard Behavior |
|---|---|---|---|
| `GET /invoices/{id}/reports` | List all report versions (`v1`, `v2`, ...) for an invoice | `200 [report meta...]` | `422` invalid UUID |
| `GET /invoices/{id}/reports/{v}` | Download report as `?format=json` (`application/json`), `?format=html` (`text/html`), or `?format=pdf` (`application/pdf`), with `&view=review\|document` | `200 Response` / `FileResponse` | **Path-traversal guard:** verifies resolved path lives inside `REPORTS_DIR`, else `404`; HTML/PDF re-rendered cleanly from `report_json` with live status in `document` view |
| `GET /invoices/{id}/file` | Download original uploaded PDF/DOCX/PNG binary | `200 FileResponse` | `404` unknown invoice or missing file on disk |
| `GET /invoices/{id}/pages/{n}` | Render page `n` of a PDF (`110 DPI` via `pdfplumber`) or PNG as `image/png` + `X-Page-Count` header | `200 image/png` | `404` for DOCX, out-of-range page, or missing file |
| `POST /upload?filename=...` | Raw-body upload into `/data/incoming` (`.pdf`, `.docx`, `.png`, `.json`) | `200 {"stored_as": "...", "bytes": N}` | Sanitizes filename, resolves collisions, writes atomically via temp file + `os.replace`, `422` on bad ext / `0` bytes / `> MAX_FILE_SIZE_MB` |
| `POST /query` | Natural-language Q&A (`question`, optional `invoice_id`, `vendor`) | `200 QueryResponse` | `422` invalid UUID or empty/oversized question |

---

## 4. Detailed Script & Security Walkthrough

### A. `config/config.py` — Zero Default Secrets & Safe DSN Encoding
- Uses Pydantic `BaseSettings` (`env_file=None` inside containers so values come strictly from Compose runtime environment).
- **Zero default secrets:** `POSTGRES_DB`, `AGENT_DB_USER`, `AGENT_DB_PASSWORD`, `READER_DB_USER`, `READER_DB_PASSWORD`, `AWS_REGION_NAME`, and primary Bedrock model IDs have **no defaults**—forgetting any one immediately raises a Pydantic `ValidationError` at startup.
- **`SecretStr` masking:** Passwords are wrapped in `SecretStr` so printing or logging `Settings` outputs `**********` instead of raw credentials.
- **Safe URL encoding (`_dsn`):** Percent-encodes username and password with `urllib.parse.quote(..., safe="")` so passwords containing `@`, `:`, `/`, or `#` never break PostgreSQL URIs.

### B. `config/logging.json`, `config/logging_utils.py` & HTTP Middleware — Corporate Stdout Logging
- Routes all Python logs strictly to **`ext://sys.stdout`** (satisfying Container Spec 8.1—never writing log files inside container filesystems) using `config.logging_utils.UtcFormatter`:
  `YYYY-MM-DDTHH:MM:SS.mmmZ | LEVEL   | agent        | <component>               | <message>`
- Defensively redacts database DSN passwords, AWS access keys (`AKIA...`), and `PASSWORD`/`SECRET`/`TOKEN` key-value pairs before emission.
- Turns noisy third-party loggers (`uvicorn.access`, `httpx`, `httpcore`, `LiteLLM`, `botocore`, `urllib3`) to `WARNING`, while `main.py`'s `log_http_requests` middleware logs concise `method`, `path`, `status`, `duration_ms`, and `client` metrics on `api.http` (suppressing routine `200 OK` `/health/live` probes while logging `4xx`/`5xx` and business events like uploads, decisions, revalidations, queries, and reindexing).
- On `docker compose up -d`, `agent` automatically launches `integrations/log_collector.py` (`LOG_COLLECTOR_ENABLED=true`) to stream normalized real-time logs and health telemetry into datetime-named files under **`logs/{system,docker,agent,mock-erp,streamlit,redis,postgres,qdrant}/<YYYY-MM-DD_HH-MM-SS>.log`** with zero manual scripts required (see [Logging & Real-Time Observability](logging_and_observability.md)).

### C. `api/routes/health.py` — Dependency Probing & Fail-Fast Timeout Loop
- **`check_dependencies()`:** Actively probes all 4 infrastructure services (`pool.ping()`, Qdrant `get_collections()`, `cache.ping()`, `ErpClient().health()`).
- **`wait_for_dependencies()`:** Polls `check_dependencies()` every 2 seconds during startup (logging `waiting for dependencies: {...}` with only the failing ones) until all 4 report `True`. If `STARTUP_TIMEOUT_SECONDS` (default `90s`) expires first, raises `RuntimeError("dependencies unreachable after timeout: {...}")` so Uvicorn exits non-zero and the reason is visible in `docker compose logs agent`.

### D. Worked Security Examples (`api/routes/routes.py`)
1. **Upload Sanitization & Atomic Write (`POST /upload`):**
   - Suppose a malicious or sloppy client sends `?filename=../../evil invoice$.pdf`.
   - The handler keeps only the file name (`Path(filename).name`), replaces unsafe characters with `_` (`_SAFE_NAME.sub("_", ...)`), and trims stray spaces/dots → `evil_invoice_.pdf`.
   - If `evil_invoice_.pdf` already exists in `incoming/`, appends a random 6-hex suffix (`uuid.uuid4().hex[:6]`) → `evil_invoice__706150.pdf`.
   - Writes bytes to a hidden `.upload-<uuid hex><ext>` file first (which `FolderMonitor` ignores because it starts with `.`), then atomically renames it via `os.replace()` so the monitor never reads a half-written upload!
2. **Report Path-Traversal Guard (`GET /invoices/{id}/reports/{v}`):**
   - Resolves `Path(row["html_path" or "json_path"]).resolve()` and requires `REPORTS_DIR.resolve()` to be one of its `path.parents` **and** the file to exist (`path.is_file()`). Even if a database row were tampered with to say `../../etc/passwd`, the endpoint returns `404 "report file missing on the reports volume"`!

---

## 5. Runtime Configuration Quick Reference (`config/config.py`)

| Group | Key Environment Variables | Defaults |
|---|---|---|
| **Database** | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `AGENT_DB_USER/PASSWORD`, `READER_DB_USER/PASSWORD`, `DB_POOL_MIN/MAX` | `postgres`, `5432`, *(secrets required)*, `1` / `10` |
| **Services** | `QDRANT_URL`, `QDRANT_COLLECTION`, `REDIS_URL`, `ERP_BASE_URL`, `ERP_TIMEOUT_SECONDS` | `http://qdrant:6333`, `invoices`, `redis://redis:6379/0`, `http://mock-erp:8000`, `5.0s` |
| **Bedrock / LiteLLM** | `AWS_REGION_NAME`, `LLM_REASONING_MODEL`, `LLM_TRANSLATION_MODEL`, `LLM_RAG_MODEL`, `LLM_FAST_MODEL`, `LLM_CHAT_FALLBACKS`, `EMBEDDING_MODEL`, `EMBEDDING_DIM`, `EMBEDDING_EVAL_MODEL`, `RERANK_MODEL` | Region & primary models required; `EMBEDDING_DIM=1024`, `LLM_ROUTING_STRATEGY=latency-based-routing`, `LLM_ALLOWED_FAILS=2`, `LLM_COOLDOWN_SECONDS=60` |
| **Intake & Runtime** | `POLL_INTERVAL_SECONDS`, `FILE_STABLE_SECONDS`, `MAX_CONCURRENT_INVOICES`, `MAX_FILE_SIZE_MB`, `STARTUP_TIMEOUT_SECONDS`, `MONITOR_ENABLED`, `LOG_LEVEL` | `3.0s`, `2.0s`, `2`, `50 MB`, `90.0s`, `true`, `INFO` |

### Docker Image Version History (`agent`)

| Version | Summary | Details |
|---|---|---|
| `v1.0.0` | Initial build | Initial containerized build with Tesseract/Poppler OCR, `pip install`, and non-root `USER app`. |
| `v1.1.0` | Restructure the build layers | Two-stage BuildKit stacking with `APP_UID` and fine-grained source `COPY` layers above OS/venv layers. |
| `v2.0.0` | Used `uv pip install` | Migrated Stage 1 to pinned `uv` (`ghcr.io/astral-sh/uv:0.6.14`), `uv venv`, and `--no-compile` with BuildKit cache mount. |
| `v2.0.1` | Optimize build | Moved Dockerfile to `agents/Dockerfile`, merged single-transaction `apt-get`, and pruned unused RAGAS testset deps, tests, headers/stubs, and LiteLLM proxy UI. |
| `v2.0.2` | Optimize build | Added `COPY --link`, shared `id=uv-cache` mount across services, and parallel `COMPOSE_BAKE=true` builds. |
| `v2.0.3` | Faster build & slimmer image | Single-layer bind-mounted Stage 1 (`uv` + `requirements.txt`), fast Python pruning of unused deps/assets (`sqlalchemy`, `langchain-classic`, `hf-xet`, unlinked `pyarrow` Flight/S3 libs, non-Bedrock/STS `botocore/data`), fast `apt-get`, and `useradd --no-log-init` + `WORKDIR /app` before `COPY --link /opt/venv`. |
| `v2.1.0` *(current)* | Official Qdrant BM25 (`fastembed`) & Hybrid RAG upgrades | Added `fastembed==0.9.1`, pre-warmed offline `Qdrant/bm25` assets into `/opt/venv/share/fastembed_cache`, fixed LiteLLM pruning to preserve `litellm.proxy` Python modules with a build-time import smoke test, and shipped Hybrid Dense+BM25 RRF retrieval upgrades (dependencies now live in `agents/requirements.txt`). |

*(See [Docker Containerization & Image Build Layers](docker_and_image_builds.md) for the complete layer-by-layer breakdown.)*

---

## 6. Automated Tests & Grouped Logs

- **Unit Test Script (9 tests):** [tests/unit/test_agent_api.py](../../tests/unit/test_agent_api.py) → [tests/unit/test_agent_api.log](../../tests/unit/test_agent_api.log)
- **Live Container Suite (4 tests):** [tests/integration/test_services_live.py](../../tests/integration/test_services_live.py) → [tests/integration/test_services_live.log](../../tests/integration/test_services_live.log)

### Complete Test Coverage Table

| Suite | # | Test Function | What It Verifies |
|---|---|---|---|
| Unit | 1 | `test_health_live_ready_and_wait_for_dependencies_fail_fast` | Verifies `/health/live`, `/health` (`200 ok` vs `503 degraded` when any dependency or monitor fails), and `wait_for_dependencies()` fail-fast `RuntimeError` with deterministic clock. |
| Unit | 2 | `test_scan_list_and_get_invoice_endpoints` | Verifies `POST /invoices/scan` (`200` & `409` when disabled), `GET /invoices` filters/limits, and `GET /invoices/{id}` (`200`, `404`, `422`). |
| Unit | 3 | `test_review_decision_and_revalidate_endpoints` | Verifies `/review` (`200`/`404`), `/decision` (`200`, `404`, `409` busy/state, `422`), and `/revalidate` (`200`, `404`, `409`). |
| Unit | 4 | `test_html_and_json_report_delivery_and_path_traversal_guard` | Verifies `/reports/{v}?format=html` (`text/html; charset=utf-8`), `?format=json`, and proves path-traversal attempt (`../../etc/passwd`) returns `404`. |
| Unit | 5 | `test_file_download_and_page_image_endpoints` | Verifies `/file` binary download and `/pages/{n}` PNG rendering + `X-Page-Count` header + `404` for DOCX/out-of-range page. |
| Unit | 6 | `test_upload_sanitization_collision_rename_and_validation` | Verifies path stripping & sanitization (`evil_invoice_.pdf`), collision suffixing (`evil_invoice__706150.pdf`), and `422` guards for bad extension, 0-byte, and oversized files. |
| Unit | 7 | `test_query_endpoint` | Verifies `POST /query` forwarding, `QueryResponse` schema, and `422` validation on bad UUID or empty question. |
| Unit | 8 | `test_admin_reindex_and_index_stats` | Verifies `POST /admin/reindex` (single & full) and `GET /admin/index-stats`. |
| Unit | 9 | `test_health_check_dependencies_aggregates_all_four_services` | Verifies `check_dependencies()` independently probes `postgres`, `qdrant`, `redis`, and `mock_erp`. |
| Live | 1, 3, 4 | `test_live_agent_health_and_api_endpoints`, `test_live_streamlit_api_client_against_agent_and_mock_erp`, `test_live_html_report_delivery_agent_to_streamlit_client` | Hits live `http://127.0.0.1:8000` verifying `/health == 200` (all 4 deps + `monitor_alive=True`), `/invoices`, `/admin/index-stats`, `/upload` `422` guards, and live HTML report streaming (`2273` bytes). |

### Real Log Excerpt from `tests/unit/test_agent_api.log`

```text
2026-11-20 04:55:34 | INFO    | test_agent_api | === START: Agent FastAPI HTTP API & HTML Report Delivery Unit Tests ===
2026-11-20 04:55:34 | INFO    | test_agent_api | --- [1/9] GET /health/live, GET /health (200 vs 503), and wait_for_dependencies fail-fast ---
2026-11-20 04:55:34 | WARNING | api.routes.health | waiting for dependencies: {'postgres': False}
2026-11-20 04:55:34 | INFO    | test_agent_api | PASS [1/9]: Liveness, readiness (200/503), and fail-fast startup dependency wait verified
2026-11-20 04:55:34 | INFO    | test_agent_api | --- [4/9] Report delivery: GET /reports/{v}?format=html|json & path-traversal protection ---
2026-11-20 04:55:34 | INFO    | test_agent_api |   GET /reports/1?format=html -> status=200 content-type=text/html; charset=utf-8 bytes=2265
2026-11-20 04:55:34 | INFO    | test_agent_api | --- [6/9] POST /upload sanitization, collision suffixing, and 422 guards ---
2026-11-20 04:55:34 | INFO    | test_agent_api |   stored_1=evil_invoice_.pdf | stored_2=evil_invoice__706150.pdf | 422 guards passed
2026-11-20 04:55:38 | INFO    | test_agent_api | --- [9/9] check_dependencies() probes postgres, qdrant, redis, and mock_erp ---
2026-11-20 04:55:38 | INFO    | test_agent_api |   dependency probe result: {'postgres': True, 'qdrant': True, 'redis': False, 'mock_erp': True}
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_agent_api.py tests/integration/test_services_live.py -v
```
