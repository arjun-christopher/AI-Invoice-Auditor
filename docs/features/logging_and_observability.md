# Logging & Real-Time Observability Guide

> **Audience:** Written for operations teams, reviewers, auditors, and developers. It explains how the **AI Invoice Auditor** generates real-time, structured logs across **all 11 operational categories** (`system`, `docker`, `agent`, `mcp`, `a2a`, `guardrails`, `mock-erp`, `streamlit`, `redis`, `postgres`, `qdrant`), saves them into datetime-named files under `logs/<category>/` from the repository root, stays 100% compliant with Container Spec Section 8.1 (stdout-only inside containers), and filters noise while redacting secrets (including Bearer tokens, AWS keys, `LAKERA_GUARD_API_KEY`, `LANGFUSE_SECRET_KEY`/`sk-lf-*`, and `GRAFANA_ADMIN_PASSWORD`) automatically.
>
> **See also:** For distributed AI/Agent tracing (**Langfuse Cloud**), W3C `traceparent` / `trace_id` log-to-trace correlation, Prometheus `/metrics`, and the opt-in **Prometheus + Grafana** stack (`--profile observability`), see [Real-Time Observability Guide](observability_langfuse_prometheus_grafana.md).

---

## 1. Architecture Overview (Automatic Real-Time Logging on `docker compose up`)

All 6 containers continue emitting clean logs strictly to `stdout`/`stderr` (preserving Container Spec 8.1 and keeping Redis completely volume-less). Whenever the stack starts via **`docker compose up -d`**, the `agent` service automatically launches **`integrations/log_collector.py`** in a fail-safe background thread (`LOG_COLLECTOR_ENABLED=true`):
- Reads live stdout/stderr streams and Docker Engine lifecycle/stats directly over the read-only `/var/run/docker.sock:ro` mount using pure Python stdlib (zero Docker CLI binary or extra packages needed).
- Collects concise, read-only operational health telemetry over the internal `audit-net` bridge (`mock-erp:8000`, `streamlit-ui:8501`, `qdrant:6333`, Redis `INFO`, PostgreSQL `audit.*` counts).
- Streams normalized, noise-filtered, secret-redacted lines immediately (`flush()` per line) into the host bind-mounted `./logs/<category>/<YYYY-MM-DD_HH-MM-SS>.log` files—**with zero manual scripts required**.

```mermaid
flowchart LR
    subgraph STACK["6-Container Docker Compose Stack (Stdout Only — Spec 8.1)"]
        AG["agent\nconfig/logging.json +\nUtcFormatter + api.http"]
        ERP["mock-erp\nmock_erp.http +\n--no-access-log"]
        UI["streamlit-ui\nlib/logging_utils.py +\nUI/API/DB events"]
        PG["postgres:16\nserver + checkpoints"]
        RD["redis:7\nnotices (no volume)"]
        QD["qdrant:v1.17.1\nHTTP + storage"]
    end

    DK["Docker Engine\n/var/run/docker.sock:ro\n(logs, events, stats)"]

    subgraph COL["Automatic Collector: integrations/log_collector.py (Starts on docker compose up)"]
        NORM["Parse & Normalize\nANSI strip · Noise filter\nSecret redaction · UTC ms"]
        TEL["Read-Only Telemetry\n/health · /readyz\nRedis INFO · Postgres stats"]
    end

    subgraph LOGS["./logs/ (Host Bind Mount — Datetime Files YYYY-MM-DD_HH-MM-SS.log)"]
        L1["logs/system/"]
        L2["logs/docker/"]
        L3["logs/agent/"]
        L3M["logs/mcp/"]
        L3A["logs/a2a/"]
        L4["logs/mock-erp/"]
        L5["logs/streamlit/"]
        L6["logs/redis/"]
        L7["logs/postgres/"]
        L8["logs/qdrant/"]
    end

    AG & ERP & UI & PG & RD & QD -->|"stdout/stderr"| DK
    DK -->|"Unix socket HTTP stream"| NORM
    AG & ERP & UI & PG & RD & QD -.->|"internal audit-net probes"| TEL
    NORM & TEL -->|"real-time flushed writes"| L1 & L2 & L3 & L3M & L3A & L4 & L5 & L6 & L7 & L8
```

**Zero-crash isolation:** Every socket call, telemetry probe, and file write is wrapped defensively—if `/var/run/docker.sock` is ever unavailable or a container restarts, the collector logs a warning and reconnects automatically without ever crashing `agent` or interrupting invoice processing. On `docker compose down`, `agent`'s lifespan shutdown cleanly closes all streams and flushes closing footers.

---

## 2. Directory Layout & Datetime Naming Convention

All runtime logs are organized under `logs/` from the repository root with one subfolder per category:

```text
logs/
├── system/       YYYY-MM-DD_HH-MM-SS.log   # Unified real-time timeline across all services + Docker lifecycle
├── docker/       YYYY-MM-DD_HH-MM-SS.log   # Docker engine inventory, lifecycle events, CPU/RAM stats
├── agent/        YYYY-MM-DD_HH-MM-SS.log   # FastAPI HTTP middleware, LangGraph pipeline, monitor, RAG
├── mcp/          YYYY-MM-DD_HH-MM-SS.log   # FastMCP tool plane: event=mcp_tool_call, event=mcp_prompt_get, role scoping & errors
├── a2a/          YYYY-MM-DD_HH-MM-SS.log   # A2A Protocol v1.0+ gateway: event=a2a_task_complete, event=a2a_client_call, auth/RBAC denials, task store & ADK lifecycle
├── guardrails/   YYYY-MM-DD_HH-MM-SS.log   # Responsible AI (RAI) guardrails audit trail: event=guardrail_checked|flagged|blocked|redacted|fallback|output_failed (zero raw secrets/PII)
├── mock-erp/     YYYY-MM-DD_HH-MM-SS.log   # ERP API lookups, 404 misses, Postgres erp pool events
├── streamlit/    YYYY-MM-DD_HH-MM-SS.log   # Streamlit server, uploads, HITL sign-offs, Q&A & DB reconnects
├── redis/        YYYY-MM-DD_HH-MM-SS.log   # Redis 7 notices/signals + cache memory/hit-rate telemetry
├── postgres/     YYYY-MM-DD_HH-MM-SS.log   # PostgreSQL 16 engine, initdb, checkpoints + DB/audit telemetry
└── qdrant/       YYYY-MM-DD_HH-MM-SS.log   # Qdrant vector HTTP ops, storage ops + shard/point telemetry
```

- **Datetime filename:** Every file is named with its UTC creation/rotation timestamp (`YYYY-MM-DD_HH-MM-SS.log`, e.g., `2026-11-23_10-45-00.log`), making filenames lexicographically sortable and safe across Linux, macOS, and Windows (no `:` characters). Same-second collisions automatically append `_01`, `_02` rather than overwriting.
- **Automatic Rotation & Retention:** Files automatically rotate at **UTC midnight** or when reaching **`--max-file-mb`** (default `25 MB`), and retain up to **`--max-files`** (default `30` files per folder; `0` = unlimited).
- **Git Hygiene:** Each of the 11 subfolders tracks a `.gitkeep` placeholder, while all generated `*.log` files and `logs/.collector.pid` are ignored by `.gitignore`.

---

## 3. Structured Log Format

Every log file across all 10 categories begins with a compact 6-line session banner followed by uniform pipe-delimited single-line entries (easy to read visually, grep, or ingest into Splunk/ELK/Datadog):

```text
# ==============================================================================
# AI Invoice Auditor — Runtime Log
# Category  : agent
# Source    : Docker container 'agent' (FastAPI, LangGraph workflow, FolderMonitor, RAG)
# Started   : 2026-11-23T10:45:00.120Z (UTC)
# Format    : TIMESTAMP (UTC)          | LEVEL   | SERVICE      | COMPONENT                 | MESSAGE
# ==============================================================================
2026-11-23T10:45:00.214Z | INFO    | agent        | app                       | event=startup_ready service=agent port=8000
2026-11-23T10:45:12.408Z | INFO    | agent        | api.http                  | method=POST path=/upload status=200 duration_ms=14.6 client=172.18.0.6
2026-11-23T10:45:12.410Z | INFO    | agent        | api.routes.routes         | event=file_uploaded stored_as=INV_DE_004.pdf bytes=42190
```

| Column | Specification | Purpose |
|---|---|---|
| **Timestamp** | `YYYY-MM-DDTHH:MM:SS.mmmZ` (ISO-8601 UTC) | Exact cross-container millisecond correlation across all 6 containers and Docker engine. |
| **Level** | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` (7-char padded) | Instant filtering (`grep "\| ERROR"` / `grep "\| WARNING"`). |
| **Service** | `system`, `docker`, `agent`, `mcp`, `a2a`, `mock-erp`, `streamlit`, `redis`, `postgres`, `qdrant` | Identifies exact source service in the unified `logs/system/` timeline. |
| **Component** | Logger / subsystem name (e.g., `api.http`, `postgres.checkpoint`, `docker.events`) | Pinpoints the responsible module without verbose stack paths. |
| **Message** | Concise `key=value` structured fields + human-readable detail | Detailed enough for root-cause analysis without dumping bloated payloads. |

### Automatic Correlation & Event Coverage
Every `agent` log line formatted by `config/logging_utils.py` (`UtcFormatter`) automatically appends the active `invoice_id`, `request_id`, and `trace_id` whenever an HTTP request, MCP/A2A call, or background workflow is running, so a single `grep trace_id=<id>` traces an entire flow end-to-end across services:

| Layer | Structured Events Logged | Key Fields |
|---|---|---|
| **Workflow Runner (`workflows/runner.py`)** | `ingest_start`/`ingest_complete`, `decision_start`/`decision_complete`, `revalidate_start`/`revalidate_complete`, `reindex_start`/`reindex_complete`, `query_start`/`query_complete` | `invoice_id`, `thread_id`, `status`, `recommendation`, `duration_ms` |
| **LangGraph Nodes (`workflows/common.py`)** | `node_start`, `node_complete`, `node_interrupt`, `node_failed` | `step`, `invoice_id`, `duration_ms`, state outputs |
| **Extraction & OCR (`core_agents/extraction.py`)** | `ocr_fallback`, `extract_complete` | `file`, `method`, `pages`, `ocr_pages`, `ocr_conf`, `chars`, `duration_ms` |
| **Query / SQL / RAG (`workflows/query/nodes.py`)** | `query_prepared`, `query_cache_hit`/`miss`, `query_routed`, `sql_generated`, `sql_executed`, `rag_retrieved`, `rag_augmented`, `rag_generated`, `rag_reflected`, `rag_query_rewritten`, `rag_low_confidence` | `route`, `rows`, `chunks`, `top_score`, `citations`, RAGAS scores |
| **LLM & Embeddings (`integrations/llm.py`)** | `llm_complete`, `llm_embed`, failover warnings | `task`, `requested`, `served`, `failover`, `input_tokens`, `output_tokens`, `cost_usd`, `duration_ms` |
| **ERP Client & Mock-ERP (`integrations/erp_client.py`, `mock_erp/main.py`)** | `erp_lookup`, `erp_lookup_retry`, `erp_lookup_failed`, `erp_po_lookup`, `erp_vendor_lookup`, `erp_sku_lookup`, `erp_list` | `path`, `status`, `found`, `cached`, `line_items`, `duration_ms` |
| **Redis Cache (`integrations/cache.py`)** | `cache_hit`, `cache_miss`, `cache_set`, `cache_generation_bumped` | `namespace` (`query`/`llm`/`translation`), `key`, `ttl_s`, `bytes` |
| **Qdrant Vector Store (`integrations/vector_store.py`)** | `qdrant_upsert`, `qdrant_search` | `collection`, `mode` (`hybrid_rrf`/`dense`/`sparse`), `points`/`hits`, `top_score`, `duration_ms` |
| **PostgreSQL Audit Writes (`integrations/repositories.py`)** | `db_invoice_inserted`, `db_failed_invoice_recorded`, `db_report_saved`, `db_feedback_recorded`, `db_final_decision_saved`, `db_index_status_updated` | `invoice_id`, `version`, `discrepancies`, `decision`, `index_status` |
| **Streamlit UI (`streamlit_ui/lib/{api,db}.py`)** | `http_request`, `http_error`, `query_stream_start`/`complete`, `db_connected`, `db_reconnect`, `db_slow_query` | `method`, `target`, `path`, `status`, `duration_ms`, `trace_id` |

### Built-In Signal-to-Noise & Security Safeguards
1. **Healthcheck & Routine MCP Polling Filtering:** Routine `200 OK` Docker healthcheck probes (`GET /health`, `GET /health/live`, `GET /_stcore/health`, `GET /readyz`), Docker `exec_*` probe churn, empty-folder `doc.scan_incoming` 3s polls, and verbose `httpx2`/`httpcore2` transport debug lines are suppressed automatically—while **failing/degraded probes (`503`, `unhealthy`, `oom`, non-zero `die`) and MCP denials/errors (`ScopeAuthorizationError`, `UnsafeSQLError`, `ErpUnavailableError`) are always logged at `WARNING` or `ERROR`**.
2. **Real-Time `logs/mcp/` & `logs/a2a/` Mirroring:** Any log record emitted by `agent` whose component starts with `mcp.` (`mcp.audit`, `mcp.gateway`, `mcp.client`) or contains `event=mcp_` is automatically mirrored in real time to `logs/mcp/<YYYY-MM-DD_HH-MM-SS>.log`; similarly, any record whose component starts with `a2a.` (`a2a.audit`, `a2a.gateway`, `a2a.task_store`, `a2a.client`, `a2a.adk`, `a2a.langgraph`) or contains `event=a2a_` is mirrored in real time to `logs/a2a/<YYYY-MM-DD_HH-MM-SS>.log` (in addition to `logs/agent/` and `logs/system/`).
3. **ANSI & Banner Cleanup:** Strips ANSI color escape codes and decorative ASCII art (e.g. Qdrant startup art, Streamlit blank spacer lines).
4. **Defensive Secret Redaction:** Both `config/logging_utils.py` (inside `agent`) and `integrations/log_collector.py` redact PostgreSQL/Redis DSN passwords (`postgresql://user:***@`), `Authorization: Bearer <token>` values (`Bearer ***`), AWS access keys (`AKIA***REDACTED***`), and `PASSWORD`/`SECRET`/`TOKEN`/`API_KEY` key-value pairs before any line is emitted or saved.
5. **Zero Host Secrets Required:** Read-only PostgreSQL and Redis telemetry execute inside their containers using existing container runtime context—the host collector never reads `.env` or handles database passwords.

---

## 4. Where Everything Lives in the Project

```text
.
├── config/
│   ├── logging.json                  # Agent stdout dictConfig referencing UtcFormatter (Spec 8.1)
│   └── logging_utils.py              # UtcFormatter + sanitize_log_message() credential redaction
├── main.py                           # Agent startup/shutdown lifecycle logs + api.http request middleware
├── api/routes/routes.py              # Structured business event logs (upload, decision, revalidate, query, reindex)
├── mock_erp/
│   ├── main.py                       # Mock-ERP UTC stdout formatter + mock_erp.http middleware (suppresses 200 /health)
│   ├── db.py                         # ERP pool ready/closed/ping-failure logs
│   └── Dockerfile                    # Uses uvicorn --no-access-log (delegates to mock_erp.http middleware)
├── streamlit_ui/
│   ├── lib/logging_utils.py          # Idempotent UTC stdout logger for Streamlit reruns
│   ├── lib/{api,db}.py               # HTTP latency/error logs & Postgres connect/reconnect logs
│   └── Dashboard.py, pages/*.py      # Upload batch, HITL decision, revalidation, Q&A & reindex events
├── integrations/
│   └── log_collector.py              # Automatic real-time collector (Docker Unix-socket API + telemetry + rotating writers)
├── scripts/
│   └── log_collector.py              # Optional host CLI wrapper (--status, --once, --start, --stop)
├── logs/
│   └── {system,docker,agent,mcp,a2a,mock-erp,streamlit,redis,postgres,qdrant}/.gitkeep
└── tests/unit/
    ├── test_log_collector.py         # 8 unit tests covering all 10 folders, MCP & A2A mirroring, rotation, parsers, framing, noise, redaction & snapshot
    └── test_log_collector.log        # Grouped test verification log
```

---

## 5. Automatic Operation & Optional Host CLI

### Automatic Real-Time Logging (Default — No Manual Script Required)
Simply start the stack normally:
```bash
docker compose up --build -d
```
Fresh datetime-named log files (`YYYY-MM-DD_HH-MM-SS.log`) immediately appear under all 10 subfolders of `logs/` and update live as requests, workflow runs, A2A/MCP events, and Docker events occur. Watch the unified live stream anytime with:
```bash
tail -f logs/system/*.log
```

### `.env` Variables — Sample Values & How to Fill Each

| Environment Variable | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `LOG_LEVEL` | `INFO` | `INFO` *(or `DEBUG`)* | **Application log level** passed to `agent`, `mock-erp`, and `streamlit-ui` (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `LOG_COLLECTOR_ENABLED` | `false` *(code)* / `true` *(Compose)* | `true` | **Master toggle for automatic real-time log collection** into `./logs/<category>/<datetime>.log` on `docker compose up`. Set `false` to rely strictly on `docker compose logs`. |
| `LOG_METRICS_INTERVAL_SECONDS` | `60` | `60` *(or `0` to disable periodic snapshots)* | **Seconds between periodic health & container resource telemetry snapshots** appended to `logs/{docker,postgres,redis,qdrant}/`. |
| `DOCKER_GID` | `988` | `988` *(native Linux Docker Engine: `stat -c '%g' /var/run/docker.sock`)* / `0` *(Docker Desktop on Windows/macOS/Linux)* | **Host Docker socket group ID** allowing non-root `USER app` to read `/var/run/docker.sock:ro` safely. |
| `LOG_COLLECTOR_PROJECT` | `invoice-auditor` | `invoice-auditor` | **Docker Compose project name filter** matching `name:` in `compose.yaml`. Change only if you rename the Compose project. |
| `LOG_COLLECTOR_TAIL` | `200` | `200` *(or `all`)* | **Initial historical lines** fetched per container when the collector starts. |
| `LOG_MAX_FILE_MB` | `25.0` | `25` | **Max size (MB) per log file** before rotating to a fresh `YYYY-MM-DD_HH-MM-SS.log` filename (`0` disables size rotation). |
| `LOG_MAX_FILES` | `30` | `30` | **Max rotated `.log` files retained per category** (`0` = keep all). Prevents unbounded disk growth on long-running servers. |
| `DOCKER_SOCKET_PATH` | `/var/run/docker.sock` | `/var/run/docker.sock` | **Unix socket path** mounted read-only into `agent` for Docker Engine API streaming. |

**Sample `.env` Block (Logging & Observability):**
```dotenv
LOG_LEVEL=INFO
APP_UID=1000
DOCKER_GID=988
LOG_COLLECTOR_ENABLED=true
LOG_METRICS_INTERVAL_SECONDS=60
```

### Setup Steps: Host Permissions (`APP_UID`) & Docker Socket (`DOCKER_GID`)

To stream live stdout/stderr from all 6 containers into `./logs/<category>/` as non-root `USER app`, set two host-specific IDs in `.env`:

1. **Find your host user ID and Docker socket group ID:**
   - **Native Linux Docker Engine:**
     ```bash
     id -u                                  # -> set APP_UID to this number (e.g., 1000 or 1004)
     stat -c '%g' /var/run/docker.sock      # -> set DOCKER_GID to this number (typically 988 or 999)
     ```
   - **Docker Desktop (Windows / macOS / Linux Docker Desktop):**
     - Set `DOCKER_GID=0`.
     - On Windows/macOS leave `APP_UID=10001`; on Linux Docker Desktop set `APP_UID=$(id -u)`.
2. **Update `.env`** with those two values and rebuild/recreate `agent`:
   ```bash
   docker compose up --build -d agent
   ```
3. **Verify live streaming:**
   ```bash
   head -n 10 "$(ls -t logs/system/*.log | head -n 1)"
   ```
   Confirm `event=collector_started ... transport=docker_unix_socket`.
4. **Hardened / No-Docker-Socket Environments:** If `/var/run/docker.sock` is not mounted or `DOCKER_GID` is restricted by security policy, the collector degrades cleanly to `transport=telemetry_only` (zero crashes) **and** automatically attaches an in-process root-logger bridge so all `agent`, `mcp`, `a2a`, `guardrails`, and `system` logs are still written to `logs/` in real time.

### Optional Host CLI (`scripts/log_collector.py`)
If you also want quick status inspection or a manual on-demand snapshot from the host (pure Python 3.11+ stdlib):

```bash
python3 scripts/log_collector.py --status   # Show latest datetime log file per category
python3 scripts/log_collector.py --once     # Capture an on-demand snapshot across all 10 categories
```

### CLI Options Reference

| Flag | Default | Description |
|---|---|---|
| `--once` | *(off)* | Captures a complete chronological snapshot across all 10 subfolders and exits `0`. |
| `--start` / `--stop` / `--status` | *(off)* | Manages a background collector process using `logs/.collector.pid`. |
| `--logs-dir` | `./logs` | Root output directory for the 10 category subfolders. |
| `--project` | `invoice-auditor` | Docker Compose project label filter for containers, events, and volumes. |
| `--tail` | `200` | Initial lines fetched per container (`all` for full container log buffer). |
| `--since` | *(none)* | Optional Docker time filter (e.g., `1h`, `24h`). |
| `--metrics-interval` | `60` | Seconds between operational health & container stats ticks (`0` = initial snapshot only). |
| `--max-file-mb` | `25` | Size rotation threshold in MB before rolling to a new datetime filename. |
| `--max-files` | `30` | Maximum rotated datetime `.log` files retained per category (`0` = unlimited). |

---

## 6. Automated Tests & Verification

- **Unit Test Suite (8 tests):** [tests/unit/test_log_collector.py](../../tests/unit/test_log_collector.py) → [tests/unit/test_log_collector.log](../../tests/unit/test_log_collector.log)

| # | Test Function | What It Verifies |
|---|---|---|
| 1 | `test_all_eight_category_subfolders_and_gitkeep_exist` | Confirms all 10 subfolders (`system`, `docker`, `agent`, `mcp`, `a2a`, `mock-erp`, `streamlit`, `redis`, `postgres`, `qdrant`) and `.gitkeep` placeholders exist under `logs/`. |
| 2 | `test_category_log_writer_datetime_naming_rotation_and_retention` | Verifies `YYYY-MM-DD_HH-MM-SS.log` naming, same-second `_01` collision safety, size & UTC midnight rotation, session header/footer banners, and `--max-files` pruning. |
| 3 | `test_native_parsers_across_all_six_services` | Verifies native log parsers for `agent`, `mock-erp`, `streamlit`, `redis`, `postgres`, and `qdrant` (including ANSI stripping and Qdrant HTTP latency conversion). |
| 4 | `test_noise_filtering_and_docker_event_normalization` | Confirms routine `200 OK` `/health`, `/health/live`, `/readyz`, and Docker `exec_*` churn are filtered while `503` degraded probes and `unhealthy`/`start` events are preserved. |
| 5 | `test_defensive_secret_redaction_in_agent_and_collector` | Verifies Postgres/Redis DSN passwords, `Bearer <token>` headers, `AKIA...` keys, and `PASSWORD`/`AWS_SECRET_ACCESS_KEY` tokens are redacted in both `config/logging_utils.py` and `integrations/log_collector.py`. |
| 6 | `test_logging_json_config_and_streamlit_logger_idempotency` | Verifies `config/logging.json` (`ext://sys.stdout`, `UtcFormatter`, quiet third-party loggers, `mcp.audit` & `a2a.*` at `INFO`) and idempotent handler setup in `streamlit_ui/lib/logging_utils.py`. |
| 7 | `test_snapshot_mode_writes_all_eight_categories_and_survives_unreachable_service` | Runs `LogCollector.run_once()` end to end with mocked Docker/HTTP backends (including a degraded service + MCP/A2A log lines), confirming all 10 datetime log files write cleanly with zero crashes. |
| 8 | `test_docker_multiplexed_stream_decoder_and_api_stats_formatter` | Verifies Docker Engine Unix-socket 8-byte multiplexed log frame decoding (including split frames) and `/stats?stream=0` CPU/memory/PID formatting. |

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_log_collector.py -v
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Centralized Log Aggregation (Loki / OpenSearch)** | Docker Compose writes per-category datetime `.log` files on local disk (`logs/*/`), while Kubernetes uses `kubectl logs`. | Add an optional Promtail / Fluent Bit shipping config to forward JSON stdout logs into Grafana Loki for cross-pod search. |
| **Retention & Disk Quota Pruning** | Writes new datetime-named files on every restart without automatic age/size pruning of old files. | Add a simple `LOG_RETENTION_DAYS` / max-file-count cleanup check in `integrations/log_collector.py` on startup and daily rotation. |
| **JSON-Structured Output Mode** | Human-readable pipe-delimited log lines are optimized for terminal tailing. | Support an optional `LOG_FORMAT=json` toggle in `config/logging.json` for direct machine ingestion in cloud log platforms. |
| **Trace-ID Correlation Across All Services** | `agent` attaches W3C `traceparent` / trace IDs to A2A and Langfuse logs. | Propagate `X-Request-ID` / `traceparent` headers into `mock-erp` and `streamlit-ui` log lines for one-click cross-service log filtering. |
