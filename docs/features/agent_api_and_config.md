# Agent FastAPI Service, Fail-Fast Startup & Runtime Configuration Guide

> **Audience:** Written for anyone—including non-technical reviewers, operations teams, and developers. It explains in plain English how the main **`agent`** container boots safely (refusing to start half-broken if any secret, YAML config, or dependency is missing), how it protects uploads and report downloads from path-traversal attacks, how stdout-only logging works cleanly in Docker, and how all 33 REST API endpoints (`http://localhost:8000/docs`) are verified.

---

## 1. What This Service Does (in Plain English)

If PostgreSQL is the vault and Streamlit is the front desk, the **`agent` container** (`agent:v2.3.1`, `main.py`, port `8000`) is the **central operations engine, A2A Protocol Gateway, and MCP Host**. Inside one clean FastAPI process, it runs:
1. **Strict 7-Step Fail-Fast Startup:** Before accepting a single HTTP request or processing an invoice, it validates every secret, YAML rule file, database pool, downstream service (`postgres`, `qdrant`, `redis`, `mock-erp`, `mcp`, `a2a`), LangGraph checkpointer, Qdrant vector dimension, and composed lifespans (`async with mcp_lifespan(), a2a_lifespan():`, which also creates `agent.a2a_*` tables and prunes expired tasks). If *anything* is misconfigured, the container exits non-zero immediately with a crystal-clear message in `docker compose logs agent` instead of failing mysteriously hours later!
2. **Mounted A2A Protocol v1.0+ Gateway (`/.well-known/agent-card.json`, `/a2a/v1/{agents,orchestrator,validation,rag}`):** Hosts all 3 A2A agents (`lg-invoice-auditor`, `adk-validation-agent`, `adk-rag-agent`) with `capabilities.streaming = true`, Bearer HMAC/JWT auth, RBAC, 2 MB payload cap, bounded concurrency, and durable PostgreSQL task persistence—with zero new Docker images or Compose containers (see [A2A Protocol v1.0+ Guide](a2a_protocol.md)).
3. **Mounted FastMCP Streamable HTTP Gateway (`/mcp/v1/{document,validation,rag}`):** Hosts all 3 stateless domain MCP servers (`mcp-document`, `mcp-validation`, `mcp-rag`) exposing 29 typed tools, 4 RBAC-guarded read-only resources, and 22 dynamic prompts/personas (see [FastMCP Tool, Prompt & Resource Plane](mcp_tool_plane.md)).
4. **Background Folder Monitor (`FolderMonitor`):** Watches `/data/incoming` every 3 seconds via `doc.scan_incoming` and feeds stable files into the LangGraph workflow.
5. **All 33 REST Endpoints + `POST /query/stream` SSE:** Serves the Streamlit dashboard and external integrations—handling uploads, invoice details, human decisions, re-validation, rendered PDF page images, HTML/JSON/PDF/CSV reports, Q&A (JSON & live SSE), Qdrant index rebuilds, A2A push webhook management, and multi-account email monitoring/webhooks.

### Fail-Fast 7-Step Startup Sequence (`main.py → lifespan`)

```mermaid
flowchart LR
    S1["1. Validate Settings\nrules.yaml & pipeline.yaml"] --> S2["2. Open 3 Postgres Pools\n(agent, checkpointer, reader)"]
    S2 --> S3["3. wait_for_dependencies()\npostgres, qdrant, redis, mock-erp"]
    S3 --> S4["4. create_checkpointer()\nSetup `agent` schema tables"]
    S4 --> S5["5. vector_store.ensure_collection()\nVerify EMBEDDING_DIM"]
    S5 --> S6["6. Compile Main LangGraph\nwith PostgresSaver"]
    S6 --> S7["7. Enter mcp_lifespan() + a2a_lifespan(), Start FolderMonitor\n& Serve 16 REST + /query/stream SSE + 3 A2A + 3 FastMCP Routes"]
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
│   └── logging.json                  # Stdout-only structured logging config (never writes log files inside containers)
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

## 3. Complete Agent HTTP API Reference (All 33 Endpoints)

*(All endpoints intentionally use synchronous `def`: FastAPI dispatches them into its bounded threadpool so blocking PostgreSQL, OCR, PDF rendering, and AWS Bedrock calls never freeze the asyncio event loop.)*

### A. Health & Administration (5 Endpoints)

| Endpoint | Purpose | Success Response | Error / Guard Behavior |
|---|---|---|---|
| `GET /health/live` | Fast liveness probe used by Docker Compose healthcheck | `200 {"status": "ok"}` | Always `200` while Uvicorn is responsive |
| `GET /health` | Deep readiness probe checking `postgres`, `qdrant`, `redis`, `mock_erp`, `mcp` *(when `MCP_ENABLED=true`)*, `a2a` *(when `A2A_ENABLED=true`)*, `monitor_alive`, and non-blocking `guardrails` readiness summary | `200 {"status": "ok", "dependencies": {..., "mcp": true, "a2a": true}, "monitor_alive": true, "guardrails": {"enabled": true, "ready": true, "mode": "..."}}` | Returns **`503 degraded`** if *any* dependency is `false` OR the monitor thread stopped |
| `GET /admin/guardrails-status` | Active Responsible AI (RAI) guardrails policy snapshot, active mode (`lakera+guardrails-ai+local` vs. `local_fallback+guardrails-ai`), and live audit counters | `200 {"enabled": true, "ready": true, "lakera_configured": true, "metrics": {...}}` | Read-only status endpoint (never exposes API keys or raw prompts) |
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
| `GET /invoices/{id}/reports/{v}` | Download report as `?format=json` (`application/json`), `?format=html` (`text/html`), `?format=pdf` (`application/pdf`), or `?format=csv` (`text/csv`), with `&view=review\|document` | `200 Response` / `FileResponse` | **Path-traversal guard:** verifies resolved path lives inside `REPORTS_DIR`, else `404`; HTML/PDF/CSV re-rendered cleanly from `report_json` with live status in `document` view |
| `GET /invoices/{id}/file` | Download original uploaded PDF/DOCX/PNG binary | `200 FileResponse` | `404` unknown invoice or missing file on disk |
| `GET /invoices/{id}/pages/{n}` | Render page `n` of a PDF (`110 DPI` via `pdfplumber`) or PNG as `image/png` + `X-Page-Count` header | `200 image/png` | `404` for DOCX, out-of-range page, or missing file |
| `POST /upload?filename=...` | Raw-body upload into `/data/incoming` (`.pdf`, `.docx`, `.png`, `.txt`, `.json`) | `200 {"stored_as": "...", "bytes": N}` | Sanitizes filename, resolves collisions, writes atomically via temp file + `os.replace`, `422` on bad ext / `0` bytes / `> MAX_FILE_SIZE_MB` |
| `GET /admin/observability-status` | Active Langfuse Cloud & Prometheus observability readiness, capture mode, and trace/score/export counters (zero secrets) | `200 {enabled, mode, ...}` | Fail-open read-only metadata |
| `GET /metrics` | Prometheus text exposition metrics (`invoice_auditor_http_*`, `invoice_auditor_llm_*`, `invoice_auditor_rag_*`, guardrails, HITL) | `200 text/plain; version=0.0.4` | `404` when `METRICS_ENABLED=false` |
| `POST /query` | Natural-language Q&A (`question`, optional `invoice_id`, `vendor`, `history`) — routed via `adk-rag-agent` over A2A when enabled | `200 QueryResponse` *(incl. `trace_id`)* | `422` invalid UUID or empty/oversized question |
| `POST /query/stream` | Real-time **Server-Sent Events (`text/event-stream`)** Audit Assistant streaming live Google ADK stage updates (`event: status`) followed by the reflection-gated `QueryResponse` (`event: result`) | `200 text/event-stream` | `422` invalid UUID or empty/oversized question; `event: error` on runtime failure |

### D. A2A Push Notifications & Lifecycle Webhooks (6 Endpoints)

| Endpoint | Purpose | Success Response | Error / Guard Behavior |
|---|---|---|---|
| `GET /a2a/push/events` | Supported A2A & invoice lifecycle push event catalog + non-sensitive limits (`enabled`, `events`, quotas, rate limit) | `200 {enabled, events, ...}` | Read-only metadata (never exposes URLs/tokens) |
| `GET /a2a/push/subscriptions` | List global project-wide webhook subscriptions (`agent.a2a_push_subscriptions`, tokens redacted) | `200 {subscriptions, count}` | `401` missing/invalid Bearer token |
| `POST /a2a/push/subscriptions` | Register a global webhook subscription (`name`, `url`, `events`, optional `token`, `auth_scheme`) | `201 {subscription}` | `401` unauthenticated, `403` non-admin caller, `400` SSRF/CGNAT/port/CRLF/bad-scheme, `422` unsupported event, `429` quota cap, `503` push disabled |
| `DELETE /a2a/push/subscriptions/{id}` | Remove a global webhook subscription | `200 {"deleted": true, "subscription_id": ...}` | `401` unauthenticated, `403` non-admin caller, `404` unknown subscription |
| `GET /a2a/push/deliveries` | Query recent push delivery audit records (`limit`, optional `invoice_id`, `task_id`, `status`) | `200 {deliveries, count}` | `401` missing/invalid Bearer token |
| `POST /a2a/push/test` | Send an HMAC-SHA256 signed `push.test` verification ping to a `url` or `subscription_id` | `200 {delivery_record}` | `401`/`403` auth/RBAC, `400` SSRF/CRLF/bad-scheme, `404` unknown subscription, `422` missing target; never reflects remote response bodies |

### E. Multi-Account Email Monitoring & Inbound Webhooks (7 Endpoints)

| Endpoint | Purpose | Success Response | Error / Guard Behavior |
|---|---|---|---|
| `POST /email/poll` | Trigger an immediate poll cycle across all enabled IMAP accounts (`?account_id=...` optional) | `200 EmailPollResponse` | `404` unknown `account_id`; safe no-op summary when no accounts configured |
| `GET /email/accounts` | List configured IMAP accounts and live connection health (passwords always redacted) | `200 {accounts, count}` | Read-only status endpoint (zero credentials exposed) |
| `POST /email/accounts` | Dynamically register a new IMAP account at runtime (`email`, `password`, optional custom `host`/`port`/`folder`) | `201 {account}` | `422` invalid config; `409` duplicate account; auto-resolves common IMAP providers |
| `DELETE /email/accounts/{account_id}` | Stop monitoring and remove a runtime-registered IMAP account | `200 {"deleted": true, "account_id": ...}` | `404` unknown `account_id` |
| `GET /email/messages` | Inspect durable `audit.email_messages` audit trail (`?status=...&account_id=...&limit=...`) | `200 {messages, count}` | `422` invalid query params |
| `POST /email/messages/{source_id}/retry` | Reset and re-queue a failed/discarded email message for ingestion | `200 {retried, source_id}` | `404` unknown `source_id` |
| `POST /webhooks/email/{provider}` | Inbound provider webhook (`generic`, `ses`, `sendgrid`, `mailgun`) for real-time email invoice ingestion | `200 EmailWebhookResponse` | HMAC-SHA256 signature verification when `EMAIL_WEBHOOK_SECRET` is configured (`401` on invalid signature) |

---

## 4. Detailed Script & Security Walkthrough

### A. `config/config.py` — Zero Default Secrets & Safe DSN Encoding
- Uses Pydantic `BaseSettings` (`env_file=None` inside containers so values come strictly from Compose runtime environment).
- **Zero default secrets:** `POSTGRES_DB`, `AGENT_DB_USER`, `AGENT_DB_PASSWORD`, `READER_DB_USER`, `READER_DB_PASSWORD`, `AWS_REGION_NAME`, and primary Bedrock model IDs have **no defaults**—forgetting any one immediately raises a Pydantic `ValidationError` at startup.
- **`SecretStr` masking:** Passwords are wrapped in `SecretStr` so printing or logging `Settings` outputs `**********` instead of raw credentials.
- **Safe URL encoding (`_dsn`):** Percent-encodes username and password with `urllib.parse.quote(..., safe="")` so passwords containing `@`, `:`, `/`, or `#` never break PostgreSQL URIs.

### B. `config/logging.json`, `config/logging_utils.py` & HTTP Middleware — Structured Stdout Logging
- Routes all Python logs strictly to **`ext://sys.stdout`** (satisfying Container Spec 8.1—never writing log files inside container filesystems) using `config.logging_utils.UtcFormatter`:
  `YYYY-MM-DDTHH:MM:SS.mmmZ | LEVEL   | agent        | <component>               | <message>`
- Defensively redacts database DSN passwords, AWS access keys (`AKIA...`), and `PASSWORD`/`SECRET`/`TOKEN` key-value pairs before emission.
- Turns noisy third-party loggers (`uvicorn.access`, `httpx`, `httpcore`, `httpx2`, `httpcore2`, `fastmcp`, `mcp.server.streamable_http`, `a2a`, `google_adk`, `google_genai`, `LiteLLM`, `botocore`, `urllib3`) to `WARNING`, keeps `mcp.audit` and `a2a.{audit,gateway,task_store,client,adk,langgraph}` at `INFO`, while `main.py`'s pure ASGI `_AccessLogMiddleware` logs concise `method`, `path`, `status`, `duration_ms`, and `client` metrics on `api.http` (suppressing routine `200 OK` `/health/live`, `/mcp/v1/*`, and `/a2a/v1/*` lines so `mcp.audit` and `a2a.audit` stay the single structured log sources).
- On `docker compose up -d`, `agent` automatically launches `integrations/log_collector.py` (`LOG_COLLECTOR_ENABLED=true`) to stream normalized real-time logs and health telemetry into datetime-named files under **`logs/{system,docker,agent,mcp,a2a,mock-erp,streamlit,redis,postgres,qdrant}/<YYYY-MM-DD_HH-MM-SS>.log`** with zero manual scripts required (see [Logging & Real-Time Observability](logging_and_observability.md)).

### C. `api/routes/health.py` — Dependency Probing & Fail-Fast Timeout Loop
- **`check_dependencies()`:** Actively probes all 4 infrastructure services (`pool.ping()`, Qdrant `get_collections()`, `cache.ping()`, `ErpClient().health()`) plus FastMCP gateway readiness (`mcp: check_mcp_ready()` when `MCP_ENABLED=true`) and A2A gateway + PostgreSQL `agent.a2a_*` table readiness (`a2a: check_a2a_ready()` when `A2A_ENABLED=true`).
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

## 5. Runtime Configuration Quick Reference (`config/config.py` & `.env`)

Every subsystem also has a full per-variable `.env` sample & how-to-fill table in its dedicated feature guide:
- **PostgreSQL:** [postgres.md](postgres.md) · **Bedrock / LiteLLM / Ollama:** [llm_routing.md](llm_routing.md) · **Qdrant:** [qdrant_vector_store.md](qdrant_vector_store.md) · **Redis:** [redis_cache.md](redis_cache.md)
- **Folder Monitor:** [monitor_and_ingestion.md](monitor_and_ingestion.md) · **Email Monitoring (IMAP/Webhook):** [email_ingestion.md](email_ingestion.md) · **Docker Build Args:** [docker_and_image_builds.md](docker_and_image_builds.md) · **Logging:** [logging_and_observability.md](logging_and_observability.md)
- **FastMCP Tool Plane:** [mcp_tool_plane.md](mcp_tool_plane.md) · **A2A Protocol v1.0+ & Push:** [a2a_protocol.md](a2a_protocol.md) · **Responsible AI Guardrails (Lakera + Guardrails AI):** [rai_guardrails.md](rai_guardrails.md) · **Observability (Langfuse Cloud + Prometheus + Grafana):** [observability_langfuse_prometheus_grafana.md](observability_langfuse_prometheus_grafana.md) · **CI/CD (GitHub Actions):** [cicd_github.md](cicd_github.md)

### External APIs & Integration Setup Directory

Every external credential, third-party API, or host-specific configuration in this project has a dedicated step-by-step setup guide in its respective feature doc:

| External API / Integration | Required? | Key `.env` Variables | Step-by-Step Setup Guide |
|---|---|---|---|
| **AWS Bedrock** (Claude, Command R+, Nova, Cohere/Titan Embed) | **Required** | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION_NAME`, `LLM_*`, `EMBEDDING_*` | [llm_routing.md — AWS Bedrock Setup](llm_routing.md#setup-steps-aws-bedrock-required) |
| **PostgreSQL 16 Roles & Seed** | **Required** (auto in Compose) | `POSTGRES_*`, `AGENT_DB_*`, `ERP_DB_*`, `READER_DB_*` | [postgres.md — Database Provisioning](postgres.md#setup-steps-first-time-database-provisioning--credential-rotation) |
| **Lakera Guard v2 API** (Perimeter Prompt-Injection & Moderation) | Optional *(auto local fallback)* | `GUARDRAILS_ENABLED`, `LAKERA_GUARD_API_KEY`, `LAKERA_GUARD_PROJECT_ID`, `LAKERA_GUARD_URL` | [rai_guardrails.md — Lakera Guard Setup](rai_guardrails.md#43-lakera-guard-setup-step-by-step) |
| **Langfuse Cloud + Prometheus + Grafana** (OTel AI Tracing, Costs, SLO Alerts & Dashboards) | Optional *(fail-open when unset)* | `LANGFUSE_ENABLED`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL`, `LANGFUSE_CAPTURE_CONTENT`, `METRICS_ENABLED`, `GRAFANA_ADMIN_*` | [observability_langfuse_prometheus_grafana.md — Platform Setup](observability_langfuse_prometheus_grafana.md#4-platform-by-platform-setup-guides) |
| **Local Ollama Fallback** (Offline LLM & Embedding Continuity) | Optional | `OLLAMA_API_BASE`, `LLM_OLLAMA_*`, `OLLAMA_EMBEDDING_MODEL`, `OLLAMA_AUTO_SETUP` | [llm_routing.md — Local Ollama Setup](llm_routing.md#setup-steps-local-ollama-fallback-optional) |
| **Email Mailboxes (IMAP) & Inbound Webhooks** (Gmail, Outlook, Yahoo, Custom IMAP, SES/SendGrid) | Optional *(off by default)* | `IMAP_ENABLED`, `IMAP_USERNAME`, `IMAP_PASSWORD`, `IMAP_ACCOUNTS_JSON`, `EMAIL_WEBHOOK_SECRET` | [email_ingestion.md — Mailboxes & Webhooks Setup](email_ingestion.md#83-setup-steps-connecting-real-mailboxes--webhooks-optional) |
| **A2A Auth (HMAC / OIDC JWT) & Outbound Push Webhooks** | Optional *(dev HMAC auto)* | `A2A_AUTH_MODE`, `A2A_SERVICE_SECRET`, `A2A_JWT_JWKS_URL`, `A2A_PUSH_ALLOWED_HOSTS`, `A2A_PUSH_DEFAULT_URL` | [a2a_protocol.md — A2A Auth & Push Setup](a2a_protocol.md#131-setup-steps-a2a-authentication--outbound-push-webhooks) |
| **Host Docker Socket & UID Permissions** (Real-Time Log Collector) | Recommended on Linux | `APP_UID`, `DOCKER_GID`, `LOG_COLLECTOR_ENABLED` | [logging_and_observability.md — Host Permissions Setup](logging_and_observability.md#setup-steps-host-permissions-app_uid--docker-socket-docker_gid) |

### Agent Runtime & Service-Discovery Variables — Sample Values & How to Fill Each

| Environment Variable | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `LOG_LEVEL` | `INFO` | `INFO` *(or `DEBUG`)* | **Python root log verbosity** for `agent`, `mock-erp`, and `streamlit-ui` (`DEBUG`, `INFO`, `WARNING`, `ERROR`). Keep `INFO` in normal operation; use `DEBUG` while diagnosing OCR/MCP/IMAP issues. |
| `ERP_BASE_URL` | `http://mock-erp:8000` | `http://mock-erp:8000` | **Internal HTTP URL for `mock-erp`** (always container port `8000`, never host port `8001`). Auto-wired in `compose.yaml`. |
| `ERP_TIMEOUT_SECONDS` | `5.0` | `5.0` | **HTTP timeout (seconds)** for `/po/{id}`, `/vendor/{id}`, and `/sku/{id}` lookups against `mock-erp`. |
| `STREAMLIT_URL` | `http://streamlit-ui:8501` | `http://streamlit-ui:8501` | **Internal URL of the Streamlit dashboard** used by the log collector's health probes. Auto-wired in `compose.yaml`. |
| `STARTUP_TIMEOUT_SECONDS` | `90.0` | `90.0` | **Fail-fast dependency wait budget (seconds)** in `wait_for_dependencies()`. If Postgres, Qdrant, Redis, or `mock-erp` stays unreachable past this window, `agent` exits non-zero cleanly (Spec 4). |
| `MONITOR_ENABLED` | `true` | `true` *(or `false` on stateless API replicas)* | **Toggles the in-process `FolderMonitor` background thread.** Keep `true` in single-container Compose; set `false` on extra stateless API replicas when horizontally scaling. |
| `POLL_INTERVAL_SECONDS` | `3.0` | `3` | **Seconds between `FolderMonitor` scans** of `/data/incoming`. Lower (`1`–`2`) for snappier demos; higher (`5`–`10`) on slow network mounts. |
| `FILE_STABLE_SECONDS` | `2.0` | `2.0` | **Quiet period (seconds)** a file's size and mtime must stay unchanged before `FolderMonitor` ingests it (prevents reading half-copied files). |
| `MAX_CONCURRENT_INVOICES` | `2` | `2` *(or `4` on 8+ vCPU hosts)* | **Bounded worker pool size** for simultaneous LangGraph invoice runs (keeps CPU-heavy Tesseract OCR from starving FastAPI HTTP traffic). |
| `MAX_FILE_SIZE_MB` | `50` | `50` | **Hard upload & email attachment size ceiling (MB)** enforced by `POST /upload`, `compute_checksum`, and `EmailIngestionService`. |
| `INCOMING_DIR` / `PROCESSED_DIR` / `FAILED_DIR` / `METADATA_DIR` / `REPORTS_DIR` | `/data/{incoming,processed,failed,metadata}` & `/outputs/reports` | *(container defaults)* | **Container volume paths** mounted from `./data` and `./outputs/reports` in `compose.yaml`. Override only when running outside Docker. |
| `CONFIG_DIR` / `PROMPTS_DIR` / `LOGS_DIR` | `/app/config`, `/app/prompts`, `/logs` | *(container defaults)* | **Read-only config/prompts mounts and writable logs mount.** Override only when running host-side scripts. |

**Sample `.env` Block (Agent Runtime):**
```dotenv
QDRANT_COLLECTION=invoices
POLL_INTERVAL_SECONDS=3
MAX_CONCURRENT_INVOICES=2
LOG_LEVEL=INFO
```

### Docker Image Version History (`agent`)

| Version | Summary | Details |
|---|---|---|
| `v1.0.0` | Initial build | Initial containerized build with Tesseract/Poppler OCR, `pip install`, and non-root `USER app`. |
| `v1.1.0` | Restructure the build layers | Two-stage BuildKit stacking with `APP_UID` and fine-grained source `COPY` layers above OS/venv layers. |
| `v2.0.0` | Used `uv pip install` | Migrated Stage 1 to pinned `uv` (`ghcr.io/astral-sh/uv:0.6.14`), `uv venv`, and `--no-compile` with BuildKit cache mount. |
| `v2.0.1` | Optimize build | Moved Dockerfile to `core_agents/Dockerfile`, merged single-transaction `apt-get`, and pruned unused RAGAS testset deps, tests, headers/stubs, and LiteLLM proxy UI. |
| `v2.0.2` | Optimize build | Added `COPY --link`, shared `id=uv-cache` mount across services, and parallel `COMPOSE_BAKE=true` builds. |
| `v2.0.3` | Faster build & slimmer image | Single-layer bind-mounted Stage 1 (`uv` + `requirements.txt`), fast Python pruning of unused deps/assets (`sqlalchemy`, `langchain-classic`, `hf-xet`, unlinked `pyarrow` Flight/S3 libs, non-Bedrock/STS `botocore/data`), fast `apt-get`, and `useradd --no-log-init` + `WORKDIR /app` before `COPY --link /opt/venv`. |
| `v2.1.0` | Official Qdrant BM25 (`fastembed`) & Hybrid RAG upgrades | Added `fastembed==0.9.1`, pre-warmed offline `Qdrant/bm25` assets into `/opt/venv/share/fastembed_cache`, fixed LiteLLM pruning to preserve `litellm.proxy` Python modules with a build-time import smoke test, and shipped Hybrid Dense+BM25 RRF retrieval upgrades (dependencies now live in `core_agents/requirements.txt`). |
| `v2.1.1` | Added Italian & Dutch OCR language packs | Expanded `TESS_LANGS` from `eng spa deu fra` to `eng spa deu fra ita nld` (`tesseract-ocr-ita` + `tesseract-ocr-nld`) for native OCR extraction of Italian and Dutch scanned invoices. |
| `v2.2.0` | Initial FastMCP implementation | Added `fastmcp==4.2.9` & `mcp==2.3.0`, 3 domain FastMCP servers (`mcp-document`, `mcp-validation`, `mcp-rag`) mounted inside `main.py` at `/mcp/v1/*`, 26 typed tools, 4 MCP resources, least-privilege `AuditMCPMiddleware`, `integrations/mcp_client.py`, `GET /health` `mcp: true`, and `logs/mcp/` real-time audit logs. |
| `v2.2.1` | Streamable HTTP-only transport & dynamic MCP Prompts | Removed in-process MCP transport in favor of 100% Streamable HTTP across all MCP calls; moved all 11 personas & 11 dynamic Jinja2 templates onto their owning domain MCP servers and routed `config/prompts.py` over Streamable HTTP with `event=mcp_prompt_get` logging. |
| `v2.3.0` | A2A Protocol v1.0+ & Hybrid LangGraph + Google ADK | Added `a2a-sdk[http-server]==1.4.1`, `google-adk==2.16.1`, `PyJWT[crypto]==2.15.1`; mounted zero-redirect A2A v1.0+ gateway (`/.well-known/agent-card.json`, `/a2a/v1/{agents,orchestrator,validation,rag}`) with `capabilities.streaming=true`, Bearer HMAC/JWT auth, RBAC, SSRF push guard, durable PostgreSQL `agent.a2a_*` store, Google ADK Validation (`SequentialAgent`) & RAG (`LoopAgent`, reflection-gated SSE) specialists using Bedrock/Ollama & `McpToolset`, LangGraph Orchestrator HITL `input-required` resume, `POST /query/stream` SSE, `GET /health` `a2a: true`, and `logs/a2a/` 10th log category—zero new Docker images (`~1.3 GB`). |
| `v2.3.1` *(current)* | Multi-account high-throughput Email Invoice Monitoring | Added `imap-tools==1.11.0`, provider-isolated IMAP & HMAC webhook adapters (`integrations/email_providers/`), concurrent multi-account `EmailMonitor` (auto-resolving any email provider + custom IMAP, IDLE push, parallel burst fetch, atomic BLAKE3 dedup, deterministic body-to-PDF rendering), REST endpoints (`/email/accounts`, `/email/poll`, `/email/messages`, `/email/messages/{source_id}/retry`, `/webhooks/email/{provider}`), FastMCP `doc.*` email tools, and A2A `poll_email_inboxes` skill (`IMAP_ENABLED=false` default; zero new Docker images). |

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

### Master URL Directory Across All Services

| Service | URL | Purpose |
|---|---|---|
| **Streamlit UI** | `http://localhost:8501` · `/Review` · `/Documents` · `/Audit_Assistant` | Auditor web dashboard (Dashboard, Review Queue, Document Explorer, Audit Assistant) |
| **Streamlit Health** | `http://localhost:8501/_stcore/health` | Streamlit container health probe (`200 ok`) |
| **Agent Swagger UI / ReDoc / OpenAPI** | `http://localhost:8000/docs` · `http://localhost:8000/redoc` · `http://localhost:8000/openapi.json` | Interactive FastAPI Swagger UI, ReDoc & OpenAPI schema for all Agent REST endpoints |
| **Agent Health & Readiness** | `http://localhost:8000/health/live` · `http://localhost:8000/health` | Liveness probe (`200`) & full dependency readiness (`postgres`, `qdrant`, `redis`, `mock_erp`, `mcp`, `a2a`, `guardrails`, `monitor_alive`) |
| **Agent Admin & Metrics** | `http://localhost:8000/admin/index-stats` · `/admin/guardrails-status` · `/admin/observability-status` · `/metrics` | Qdrant index stats, RAI Guardrails policy/counters, Langfuse/OTel status & Prometheus `/metrics` |
| **A2A Protocol Discovery & RPC** | `http://localhost:8000/.well-known/agent-card.json` · `/.well-known/agent.json` · `/a2a/v1/agents` *(and `/a2a/v1/agents/`)* · `/a2a/v1/{orchestrator,validation,rag}` · `/a2a/push/{events,subscriptions,deliveries,test}` | A2A v1.0+/v0.3 Agent Cards, Extended Cards, JSON-RPC 2.0 + SSE & Push Webhooks ([copy-paste playbook](a2a_protocol.md#complete-a2a-url-directory--purpose-reference)) |
| **FastMCP Streamable HTTP** | `http://localhost:8000/mcp/v1/{document,validation,rag}` | 3 domain FastMCP servers (29 tools, 4 RBAC-guarded resources, 22 prompts) ([copy-paste playbook](mcp_tool_plane.md#complete-mcp-url-directory--purpose-reference)) |
| **Email Monitoring & Webhooks** | `http://localhost:8000/email/{accounts,poll,messages}` · `/email/messages/{source_id}/retry` · `/webhooks/email/{provider}` | Multi-account IMAP management, polling & HMAC inbound webhooks ([copy-paste playbook](email_ingestion.md#manual-verification--copy-paste-curl-commands)) |
| **Mock-ERP API & Docs** | `http://localhost:8001/docs` · `/redoc` · `/openapi.json` · `/health` · `/metrics` · `/pos` · `/vendors` · `/skus` · `/po/{po_number}` · `/vendor/{vendor_id}` · `/sku/{item_code}` | Standalone read-only ERP API ([copy-paste playbook](mock_erp.md#manual-verification--copy-paste-curl-commands)) |
| **Qdrant Vector Store** | `http://localhost:6333/dashboard` · `/readyz` · `/collections` · `/collections/invoices` | Qdrant Web UI, readiness & hybrid vector collection ([commands](qdrant_vector_store.md#manual-verification--copy-paste-commands)) |
| **Prometheus** *(`--profile observability`)* | `http://localhost:9090` · `/-/healthy` · `/targets` · `/alerts` · `/api/v1/{targets,rules,alerts}` | Metrics UI, scrape targets & 6 SLO alert rules ([commands](observability_langfuse_prometheus_grafana.md#manual-verification--copy-paste-curl-commands)) |
| **Grafana** *(`--profile observability`)* | `http://localhost:3000` · `/api/health` | Pre-provisioned 22-panel AI Invoice Auditor dashboard |

### Copy-Paste Manual Verification Commands (Agent REST API)

```bash
# 1. Health, liveness, admin status & Prometheus metrics
curl -s http://localhost:8000/health/live | python3 -m json.tool
curl -s http://localhost:8000/health | python3 -m json.tool
curl -s http://localhost:8000/admin/index-stats | python3 -m json.tool
curl -s http://localhost:8000/admin/guardrails-status | python3 -m json.tool
curl -s http://localhost:8000/admin/observability-status | python3 -m json.tool
curl -s http://localhost:8000/metrics | head -n 30

# 2. Trigger folder scan, upload an invoice & list all processed invoices
curl -s -X POST http://localhost:8000/invoices/scan | python3 -m json.tool
# Upload a local invoice file (raw binary body + ?filename=...):
# curl -s -X POST "http://localhost:8000/upload?filename=sample_invoice.pdf" --data-binary @data/sample_invoice.pdf | python3 -m json.tool
curl -s "http://localhost:8000/invoices?limit=10" | python3 -m json.tool

# 3. Inspect a specific invoice, review payload, reports (HTML/JSON/PDF/CSV) & file/page preview
# Grab the latest invoice_id automatically:
INV_ID=$(curl -s "http://localhost:8000/invoices?limit=1" | python3 -c "import sys,json; rows=json.load(sys.stdin); print(rows[0]['invoice_id'] if rows else '')")
echo "INV_ID=$INV_ID"

curl -s "http://localhost:8000/invoices/${INV_ID}" | python3 -m json.tool
curl -s "http://localhost:8000/invoices/${INV_ID}/review" | python3 -m json.tool
curl -s "http://localhost:8000/invoices/${INV_ID}/reports" | python3 -m json.tool
curl -s "http://localhost:8000/invoices/${INV_ID}/reports/1?format=json" | python3 -m json.tool
curl -s "http://localhost:8000/invoices/${INV_ID}/reports/1?format=html" -o /tmp/report_v1.html && head -n 10 /tmp/report_v1.html
curl -s "http://localhost:8000/invoices/${INV_ID}/reports/1?format=pdf" -o /tmp/report_v1.pdf && file /tmp/report_v1.pdf
curl -s "http://localhost:8000/invoices/${INV_ID}/reports/1?format=csv" | head -n 10
curl -sI "http://localhost:8000/invoices/${INV_ID}/file"
curl -sI "http://localhost:8000/invoices/${INV_ID}/pages/1"

# 4. Submit HITL decision or trigger on-demand re-validation (mutating — use on a test invoice)
# curl -s -X POST "http://localhost:8000/invoices/${INV_ID}/decision" \
#   -H "Content-Type: application/json" \
#   -d '{"action":"approve","reviewer":"auditor-cli","comment":"Verified manually","corrections":[]}' | python3 -m json.tool
# curl -s -X POST "http://localhost:8000/invoices/${INV_ID}/revalidate" \
#   -H "Content-Type: application/json" \
#   -d '{"requested_by":"auditor-cli","reason":"ERP master updated"}' | python3 -m json.tool

# 5. Audit Assistant Q&A (standard JSON + live SSE stream) & Qdrant reindex
curl -s -X POST http://localhost:8000/query \
  -H "Content-Type: application/json" \
  -d '{"question":"Summarize all audited invoices and their recommendations."}' | python3 -m json.tool
curl -N -s -X POST http://localhost:8000/query/stream \
  -H "Content-Type: application/json" -H "Accept: text/event-stream" \
  -d '{"question":"How many invoices are awaiting review?"}'
# Rebuild Qdrant index from PostgreSQL (single invoice or full):
# curl -s -X POST http://localhost:8000/admin/reindex -H "Content-Type: application/json" -d '{}' | python3 -m json.tool
```

### How to Run Automated Tests

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_agent_api.py tests/integration/test_services_live.py -v
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **REST API Auth & RBAC** | A2A endpoints enforce HMAC/JWT + role scopes, while core REST routes (`/invoices`, `/upload`, `/query`, `/admin/*`) rely on internal network trust. | Add optional Bearer JWT / API-key middleware and role checks (`auditor` vs. `admin`) on mutating REST and `/admin/*` endpoints. |
| **API Rate Limiting** | Concurrency is capped via `MAX_CONCURRENT_INVOICES`, with no per-client HTTP rate limit on `/upload` or `/query`. | Add lightweight Redis-backed fixed-window rate limiting on `/upload`, `/query`, and `/query/stream`. |
| **Artifact Storage Abstraction** | Uploaded invoices and generated reports live on local filesystem directories (`/data`, `/outputs/reports`). | Introduce a thin storage interface supporting local disk (dev) and S3/MinIO (multi-replica cloud deployments). |
| **Dynamic Config Reload** | Business rules and runtime settings load at process startup (`config/config.py`). | Add an authenticated `POST /admin/reload-rules` endpoint to refresh `config/rules.yaml` without restarting the container. |
