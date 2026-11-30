# Logging & Real-Time Observability Guide

> **Audience:** Written for operations teams, reviewers, auditors, and developers. It explains how the **AI Invoice Auditor** generates real-time, corporate-standard logs across **all 8 operational categories** (`system`, `docker`, `agent`, `mock-erp`, `streamlit`, `redis`, `postgres`, `qdrant`), saves them into datetime-named files under `logs/<category>/` from the repository root, stays 100% compliant with Container Spec Section 8.1 (stdout-only inside containers), and filters noise while redacting secrets automatically.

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
        L4["logs/mock-erp/"]
        L5["logs/streamlit/"]
        L6["logs/redis/"]
        L7["logs/postgres/"]
        L8["logs/qdrant/"]
    end

    AG & ERP & UI & PG & RD & QD -->|"stdout/stderr"| DK
    DK -->|"Unix socket HTTP stream"| NORM
    AG & ERP & UI & PG & RD & QD -.->|"internal audit-net probes"| TEL
    NORM & TEL -->|"real-time flushed writes"| L1 & L2 & L3 & L4 & L5 & L6 & L7 & L8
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
├── mock-erp/     YYYY-MM-DD_HH-MM-SS.log   # ERP API lookups, 404 misses, Postgres erp pool events
├── streamlit/    YYYY-MM-DD_HH-MM-SS.log   # Streamlit server, uploads, HITL sign-offs, Q&A & DB reconnects
├── redis/        YYYY-MM-DD_HH-MM-SS.log   # Redis 7 notices/signals + cache memory/hit-rate telemetry
├── postgres/     YYYY-MM-DD_HH-MM-SS.log   # PostgreSQL 16 engine, initdb, checkpoints + DB/audit telemetry
└── qdrant/       YYYY-MM-DD_HH-MM-SS.log   # Qdrant vector HTTP ops, storage ops + shard/point telemetry
```

- **Datetime filename:** Every file is named with its UTC creation/rotation timestamp (`YYYY-MM-DD_HH-MM-SS.log`, e.g., `2026-11-23_10-45-00.log`), making filenames lexicographically sortable and safe across Linux, macOS, and Windows (no `:` characters). Same-second collisions automatically append `_01`, `_02` rather than overwriting.
- **Automatic Rotation & Retention:** Files automatically rotate at **UTC midnight** or when reaching **`--max-file-mb`** (default `25 MB`), and retain up to **`--max-files`** (default `30` files per folder; `0` = unlimited).
- **Git Hygiene:** Each of the 8 subfolders tracks a `.gitkeep` placeholder, while all generated `*.log` files and `logs/.collector.pid` are ignored by `.gitignore`.

---

## 3. Corporate Standard Log Format

Every log file across all 8 categories begins with a compact 6-line session banner followed by uniform pipe-delimited single-line entries (easy to read visually, grep, or ingest into Splunk/ELK/Datadog):

```text
# ==============================================================================
# AI Invoice Auditor — Corporate Standard Runtime Log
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
| **Service** | `system`, `docker`, `agent`, `mock-erp`, `streamlit`, `redis`, `postgres`, `qdrant` | Identifies exact source service in the unified `logs/system/` timeline. |
| **Component** | Logger / subsystem name (e.g., `api.http`, `postgres.checkpoint`, `docker.events`) | Pinpoints the responsible module without verbose stack paths. |
| **Message** | Concise `key=value` structured fields + human-readable detail | Detailed enough for root-cause analysis without dumping bloated payloads. |

### Built-In Signal-to-Noise & Security Safeguards
1. **Healthcheck Spam Filtering:** Routine `200 OK` Docker healthcheck probes (`GET /health`, `GET /health/live`, `GET /_stcore/health`, `GET /readyz`) and Docker `exec_create`/`exec_start`/`exec_die` probe churn are suppressed automatically—while **failing/degraded probes (`503`, `unhealthy`, `oom`, non-zero `die`) are always logged at `WARNING` or `ERROR`**.
2. **ANSI & Banner Cleanup:** Strips ANSI color escape codes and decorative ASCII art (e.g. Qdrant startup art, Streamlit blank spacer lines).
3. **Defensive Secret Redaction:** Both `config/logging_utils.py` (inside `agent`) and `scripts/log_collector.py` redact PostgreSQL/Redis DSN passwords (`postgresql://user:***@`), AWS access keys (`AKIA***REDACTED***`), and `PASSWORD`/`SECRET`/`TOKEN`/`API_KEY` key-value pairs before any line is emitted or saved.
4. **Zero Host Secrets Required:** Read-only PostgreSQL and Redis telemetry execute inside their containers using existing container runtime context—the host collector never reads `.env` or handles database passwords.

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
│   └── {system,docker,agent,mock-erp,streamlit,redis,postgres,qdrant}/.gitkeep
└── tests/unit/
    ├── test_log_collector.py         # 8 unit tests covering all 8 folders, rotation, parsers, framing, noise, redaction & snapshot
    └── test_log_collector.log        # Grouped test verification log
```

---

## 5. Automatic Operation & Optional Host CLI

### Automatic Real-Time Logging (Default — No Manual Script Required)
Simply start the stack normally:
```bash
docker compose up --build -d
```
Fresh datetime-named log files (`YYYY-MM-DD_HH-MM-SS.log`) immediately appear under all 8 subfolders of `logs/` and update live as requests, workflow runs, and Docker events occur. Watch the unified live stream anytime with:
```bash
tail -f logs/system/*.log
```

**Environment Controls (`.env` / `compose.yaml`):**
- `LOG_COLLECTOR_ENABLED=true` — Enables automatic collection on `agent` startup (`false` disables it).
- `LOG_METRICS_INTERVAL_SECONDS=60` — Interval between periodic health and Docker resource stat snapshots.
- `DOCKER_GID=988` — Host Docker socket group ID so non-root `USER app` can read `/var/run/docker.sock:ro` (Linux: `stat -c '%g' /var/run/docker.sock`; Windows/macOS Docker Desktop: `0`).

### Optional Host CLI (`scripts/log_collector.py`)
If you also want quick status inspection or a manual on-demand snapshot from the host (pure Python 3.11+ stdlib):

```bash
python3 scripts/log_collector.py --status   # Show latest datetime log file per category
python3 scripts/log_collector.py --once     # Capture an on-demand snapshot across all 8 categories
```

### CLI Options Reference

| Flag | Default | Description |
|---|---|---|
| `--once` | *(off)* | Captures a complete chronological snapshot across all 8 subfolders and exits `0`. |
| `--start` / `--stop` / `--status` | *(off)* | Manages a background collector process using `logs/.collector.pid`. |
| `--logs-dir` | `./logs` | Root output directory for the 8 category subfolders. |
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
| 1 | `test_all_eight_category_subfolders_and_gitkeep_exist` | Confirms all 8 subfolders (`system`, `docker`, `agent`, `mock-erp`, `streamlit`, `redis`, `postgres`, `qdrant`) and `.gitkeep` placeholders exist under `logs/`. |
| 2 | `test_category_log_writer_datetime_naming_rotation_and_retention` | Verifies `YYYY-MM-DD_HH-MM-SS.log` naming, same-second `_01` collision safety, size & UTC midnight rotation, corporate header/footer banners, and `--max-files` pruning. |
| 3 | `test_native_parsers_across_all_six_services` | Verifies native log parsers for `agent`, `mock-erp`, `streamlit`, `redis`, `postgres`, and `qdrant` (including ANSI stripping and Qdrant HTTP latency conversion). |
| 4 | `test_noise_filtering_and_docker_event_normalization` | Confirms routine `200 OK` `/health`, `/health/live`, `/readyz`, and Docker `exec_*` churn are filtered while `503` degraded probes and `unhealthy`/`start` events are preserved. |
| 5 | `test_defensive_secret_redaction_in_agent_and_collector` | Verifies Postgres/Redis DSN passwords, `AKIA...` keys, and `PASSWORD`/`AWS_SECRET_ACCESS_KEY` tokens are redacted in both `config/logging_utils.py` and `scripts/log_collector.py`. |
| 6 | `test_logging_json_config_and_streamlit_logger_idempotency` | Verifies `config/logging.json` (`ext://sys.stdout`, `UtcFormatter`, quiet third-party loggers) and idempotent handler setup in `streamlit_ui/lib/logging_utils.py`. |
| 7 | `test_snapshot_mode_writes_all_eight_categories_and_survives_unreachable_service` | Runs `LogCollector.run_once()` end to end with mocked Docker/HTTP backends (including a degraded service), confirming all 8 datetime log files write cleanly with zero crashes. |
| 8 | `test_docker_multiplexed_stream_decoder_and_api_stats_formatter` | Verifies Docker Engine Unix-socket 8-byte multiplexed log frame decoding (including split frames) and `/stats?stream=0` CPU/memory/PID formatting. |

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_log_collector.py -v
```
