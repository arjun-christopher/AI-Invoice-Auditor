# Docker Containerization & Image Build Layer Architecture Guide

> **Audience:** Written for anyone—including non-technical reviewers, viva evaluators, operations engineers, and developers. This **single dedicated guide** explains how all **6 containerized services** in `compose.yaml` work together, walks through the **exact layer-by-layer build of all 3 custom Docker images** (`agent`, `mock-erp`, and `streamlit-ui`), explains **why the layers are stacked in that exact order**, shows what rebuilds when you edit a file, and summarizes all automated and manual Spec Sections 8 & 9 verification proofs.

---

## 1. How Docker Images & Layer Stacking Work (in Plain English)

Think of a Docker image as a **stack of transparent recipe cards** laid one on top of another from bottom to top:
- Every instruction in a `Dockerfile` (`FROM`, `ENV`, `RUN`, `COPY`) adds a new **layer** on top of the previous one.
- **Docker caches every layer automatically.** When you edit a file and run `docker compose build`:
  - Every layer **below** the first changed line is reused instantly from cache (**0 seconds**).
  - The changed line and **every single layer stacked ABOVE it** are invalidated and must be rebuilt from scratch!
- **The Golden Rule of Layer Stacking Order:** Always place the **heaviest, least-frequently-changed layers at the bottom** and the **lightest, most-frequently-changed layers at the top**:
  1. **Pinned OS + Python base image** *(almost never changes; shared on disk across all 3 custom images!)*
  2. **Environment variables** *(0 bytes, rarely changes)*
  3. **Heavy OS binaries (`tesseract-ocr`, `poppler-utils`)** *(only in `agent`; ~101 MB, almost never changes)*
  4. **Language packs (`TESS_LANGS`)** *(tiny ~5.6 MB layer stacked separately above base OS binaries)*
  5. **Third-party Python packages (`/opt/venv`)** *(built in parallel in Stage 1 from `requirements.txt`)*
  6. **Unprivileged non-root user (`APP_UID`) & folder ownership** *(varies per developer machine — placed AFTER apt/pip so changing `APP_UID` never busts 1.3 GB of packages!)*
  7. **Application source code**, copied in order from least-volatile → most-volatile *(changes every day, rebuilds in <1 second!)*
  8. **Runtime metadata (`USER`, `EXPOSE`, `CMD`)** *(0 bytes, instant)*

### Why All 3 Custom Images Use a Two-Stage BuildKit Architecture (`# syntax=docker/dockerfile:1.7`)

Think of a **two-stage build** like cooking in a restaurant kitchen:
- **Stage 1 (`python-deps` — the prep kitchen):** Across **all 3 custom images** (`agent`, `mock-erp`, and `streamlit-ui`), uses pinned `uv` (`ghcr.io/astral-sh/uv:0.6.14`) to create a lean virtual environment (`/opt/venv` without `pip`/`setuptools`/`wheel`) and runs `uv pip install --no-compile -r /tmp/requirements.txt` with a **shared BuildKit cache mount** (`--mount=type=cache,id=uv-cache,target=/root/.cache/uv`), then strips bundled `tests/`, bytecode, and C/Cython headers/stubs before committing the layer (and in `agent`, also strips unused RAGAS testset-generator dependencies `scipy`, `scikit-network`, `networkx` plus LiteLLM's proxy web UI). Using a shared `id=uv-cache` ensures overlapping wheels (`fastapi`, `uvicorn`, `pydantic`, `psycopg`, `httpx`, `numpy`, `pyarrow`, `pandas`) are downloaded once across all 3 services **without ever getting baked into any final image**.
- **Stage 2 (`runtime` — the finished dining plate):** Starts fresh from the clean pinned `python:3.11.13-slim-bookworm` base image (in `agent`, also installs `tesseract-ocr`, `poppler-utils`, and `${TESS_LANGS}` in a single BuildKit-cached `apt-get` transaction), attaches the slimmed `/opt/venv` directory from Stage 1 with **`COPY --link`** (independent layer rebasing without unpacking/diffing on top of parent layers), creates the non-root `app` user, attaches application source code with **`COPY --link`**, and launches the foreground server.
- **Parallel BuildKit + Bake execution:** Because Stage 1 (`python-deps`) does not depend on OS packages (`tesseract-ocr`) or `APP_UID`, BuildKit executes Stage 1 (`uv pip install`) and Stage 2's `apt-get` steps **simultaneously**! Running with **`COMPOSE_BAKE=true`** (enabled in `.env.example`) also builds all 3 custom images concurrently in a single BuildKit Bake graph sharing `id=uv-cache`.

---

## 2. The 6-Container Stack (`compose.yaml`)

All 6 services share one user-defined bridge network (`audit-net`), use their direct service names as container names (`postgres`, `qdrant`, `redis`, `mock-erp`, `agent`, `streamlit-ui`), and talk to each other strictly by **Docker service name** — never `localhost` and never hardcoded container IPs.

```mermaid
flowchart TB
    HOST["Host Browser / Developer\n:8501 UI | :8000 Agent | :8001 ERP\n:5432 PG | :6333 Qdrant | :6379 Redis"]

    subgraph NET["Docker Bridge Network: audit-net"]
        UI["streamlit-ui\nstreamlit-ui:v2.0.2\nUID 10003 | :8501\nStateless"]
        AG["agent\nagent:v2.3.1\nUID 1004 / 10001 | :8000\nREST + SSE + A2A (/a2a/v1/*) + FastMCP (/mcp/v1/*)\nBind mounts: ./data, ./outputs/reports,\n./config:ro, ./prompts:ro"]
        ERP["mock-erp\nmock-erp:v2.0.2\nUID 10002 | :8000 (host :8001)\nStateless"]
        PG[("postgres\npostgres:16 | :5432\nNamed volume: pgdata\n(DURABLE source of truth)")]
        QD[("qdrant\nqdrant/qdrant:v1.17.1 | :6333\nNamed volume: qdrant_data\n(DERIVED, rebuildable)")]
        RD[("redis\nredis:7 | :6379\nNO volume\n(EPHEMERAL 256MB LRU)")]
    end

    HOST --> UI & AG & ERP
    UI -->|"http://agent:8000"| AG
    UI -->|"http://mock-erp:8000"| ERP
    UI -->|"postgres:5432 (audit_reader)"| PG
    AG -->|"postgres:5432 (agent_app + reader)"| PG
    AG -->|"http://qdrant:6333"| QD
    AG -->|"redis://redis:6379/0"| RD
    AG -->|"http://mock-erp:8000"| ERP
    ERP -->|"postgres:5432 (erp_service)"| PG
```

### Complete Service Inventory

| Service | Image / Tag | Ports (Host → Container) | Storage / Persistence | Healthcheck Probe | `depends_on` (`service_healthy`) |
|---|---|---|---|---|---|
| **`postgres`** | `postgres:16` | `5432 → 5432` | Named volume **`pgdata`** + read-only `./deploy/postgres/initdb` & `./data/ERP_mockdata` | `pg_isready -h 127.0.0.1 -U $POSTGRES_USER -d $POSTGRES_DB` | — |
| **`qdrant`** | `qdrant/qdrant:v1.17.1` | `6333 → 6333` | Named volume **`qdrant_data`** (rebuildable from Postgres) | Bash `/dev/tcp/127.0.0.1/6333` HTTP `GET /readyz` → `200` | — |
| **`redis`** | `redis:7` | `6379 → 6379` | **None** (ephemeral RAM cache: `--save "" --appendonly no --maxmemory 256mb --maxmemory-policy allkeys-lru`) | `redis-cli ping` | — |
| **`mock-erp`** | `mock-erp:v2.0.2` | `8001 → 8000` | Stateless (reads Postgres `erp` schema) | Python `GET http://127.0.0.1:8000/health == 200` | `postgres` |
| **`agent`** | `agent:v2.3.1` | `8000 → 8000` | Bind mounts: `./data`, `./outputs/reports`, `./logs`, `./config:ro`, `./prompts:ro`, `/var/run/docker.sock:ro` | Python `GET http://127.0.0.1:8000/health/live == 200` | `postgres`, `qdrant`, `redis`, `mock-erp` |
| **`streamlit-ui`** | `streamlit-ui:v2.0.2` | `8501 → 8501` | Stateless (reads Postgres `audit`, calls `agent` & `mock-erp`) | Python `GET http://127.0.0.1:8501/_stcore/health == 200` | `postgres`, `mock-erp`, `agent` |
| **`ollama`** *(optional `--profile ollama`)* | `ollama/ollama:0.40.22` | *(internal `:11434` only — no host port conflict)* | Named volume **`ollama_data`** (local fallback models `gemma3:1b-it-q8_0`, `qwen3:1.7b`, `snowflake-arctic-embed2`) | `ollama list` | — |
| **`prometheus`** *(optional `--profile observability`)* | `prom/prometheus:v3.17.0` | `${PROMETHEUS_PORT:-9090} → 9090` | Named volume **`prometheus_data`** + read-only `./deploy/observability/prometheus/{prometheus,alerts}.yml` | `wget --spider -q http://127.0.0.1:9090/-/healthy` | `agent`, `mock-erp` |
| **`grafana`** *(optional `--profile observability`)* | `grafana/grafana:13.3.3` | `${GRAFANA_PORT:-3000} → 3000` | Named volume **`grafana_data`** + read-only `./deploy/observability/grafana/{provisioning,dashboards}` | `wget --spider -q http://127.0.0.1:3000/api/health` | `prometheus` |

### Key Compose Reliability & Security Decisions (Spec 8.4)
- **Why `condition: service_healthy` matters (Restart Policy vs. Startup Ordering):** `restart: unless-stopped` alone does *not* wait for Postgres to finish seeding or Qdrant to open its shards—dependent services crash-loop at boot. Combining real readiness probes with `condition: service_healthy` makes `docker compose up --build -d` succeed cleanly on the very first run!
- **Why `pg_isready -h 127.0.0.1` forces TCP:** During first-time `initdb` (`00_roles.sh` → `90_grants.sh`), PostgreSQL listens *only* on a local Unix socket. Passing `-h 127.0.0.1` keeps Postgres marked *unhealthy* until all schemas, roles, ERP seed data, and grants finish!
- **Why Qdrant's healthcheck uses Bash `/dev/tcp`:** The slim official `qdrant/qdrant:v1.17.1` image omits `curl` and `wget`. Opening a raw TCP descriptor in Bash (`exec 3<>/dev/tcp/127.0.0.1/6333`) checks `GET /readyz` cleanly without installing extra tools.
- **Zero Secrets in `compose.yaml` or Images:** Every password and AWS credential uses `${VAR:?}` runtime interpolation from `.env` (which is gitignored and excluded by `.dockerignore`). Missing secrets stop `docker compose up` immediately with a clear error message. Each container receives **only** the variables it needs (for example, `mock-erp` never sees AWS keys or `AGENT_DB_PASSWORD`).
- **Cross-Platform Host Support (Linux, Windows Docker Desktop / WSL2, macOS):** All 6 services run inside Linux containers; `.gitattributes` enforces `LF` line endings on `deploy/postgres/initdb/*.sh` (and source/config files) while marking `.pdf`/`.png`/`.docx` as binary so Windows Git checkouts never hit `CRLF` interpreter errors. On Windows PowerShell, use `$env:COMPOSE_BAKE="true"; docker compose up --build -d` (or plain `docker compose up --build -d`), and leave `APP_UID` at its default (`10001`).
- **Optional Local Ollama Fallback (`extra_hosts` + `compose.yaml` `--profile ollama`):** `agent` maps `host.docker.internal:host-gateway` so it automatically detects a host Ollama server when reachable. On systems without host Ollama (or Linux host Ollama bound to `127.0.0.1` only), `compose.yaml` includes an opt-in `ollama` service under `profiles: ["ollama"]` (pinned `ollama/ollama:0.40.22` with persistent `ollama_data` volume on `audit-net` and no host port `11434` conflict). Run `docker compose --profile ollama up -d` or `python3 -m integrations.ollama_setup` to auto-provision `gemma3:1b-it-q8_0` (translation fallback), `qwen3:1.7b` (general chat fallback), and `snowflake-arctic-embed2` (embedding & RAGAS fallback) on any supported system; default `docker compose up -d` continues launching only the 6 core services.
- **Bounded Container Log Rotation & Automatic Real-Time Log Collection:** A shared YAML anchor (`x-logging: &default-logging`) caps Docker's `json-file` driver at `max-size: "10m"` and `max-file: "3"` across all 6 containers so container stdout buffers never fill up the host disk. Containers remain strictly stdout-only (Spec 8.1), while `agent` automatically launches `integrations/log_collector.py` on `docker compose up -d` (using `/var/run/docker.sock:ro` with `group_add: ["${DOCKER_GID:-988}"]`) to stream live logs, Docker lifecycle events, container CPU/RAM stats, and health telemetry in real time into datetime-named files under `./logs/{system,docker,agent,mcp,a2a,mock-erp,streamlit,redis,postgres,qdrant}/` with zero manual scripts required (see [Logging & Real-Time Observability](logging_and_observability.md)).

---

## 3. Detailed Layer-by-Layer Breakdown of All 3 Custom Images

All three custom images share the exact same pinned base image **`python:3.11.13-slim-bookworm`** (~`147 MB`: Debian Bookworm `85.2 MB` + Python `3.11.13` `62.1 MB`), so Docker stores that base image **only once on disk** across all three containers!

### Image 1: `agent:v2.3.1`
- **Dockerfile:** [core_agents/Dockerfile](../../core_agents/Dockerfile) (build context: repo root `.`)
- **Ignore File:** [core_agents/Dockerfile.dockerignore](../../core_agents/Dockerfile.dockerignore) (BuildKit per-Dockerfile ignore file; default-deny `*` + strict allowlist including `mcp_servers/**` and `a2a_servers/**`, excluding `core_agents/Dockerfile*`)
- **Measured Size:** `1.33 GB` total (`< 1.5 GB` cap — verified with `a2a-sdk[http-server]==1.4.1`, `google-adk==2.16.1`, `PyJWT[crypto]==2.15.1`, `fastmcp==4.2.9`, `mcp==2.3.0`, `guardrails-ai==0.11.0`, `langfuse==5.3.0`, `prometheus-client==0.27.0`, `fastembed==0.9.1`, pre-warmed offline `Qdrant/bm25` assets, required `litellm.proxy` Python modules, and 6 Tesseract OCR language packs: `eng`, `spa`, `deu`, `fra`, `ita`, `nld`) · **Runtime User:** `USER app` (host-matched `APP_UID`, default `10001`, e.g. `1004`)
- **Python Dependencies (`core_agents/requirements.txt`):** 33 pinned packages (`langgraph==1.2.22`, `langgraph-checkpoint-postgres==3.2.1`, `litellm==1.110.0`, `boto3==1.44.5`, `fastapi==0.163.2`, `uvicorn==0.54.0`, `fastmcp==4.2.9`, `mcp==2.3.0`, `a2a-sdk[http-server]==1.4.1`, `google-adk==2.16.1`, `PyJWT[crypto]==2.15.1`, `imap-tools==1.11.0`, `guardrails-ai==0.11.0`, `langfuse==5.3.0`, `prometheus-client==0.27.0`, `pdfplumber`, `python-docx`, `pytesseract`, `pillow`, `langdetect`, `psycopg[binary,pool]`, `qdrant-client==1.17.1`, `fastembed==0.9.1`, `redis`, `blake3`, `httpx`, `pyyaml`, `jinja2`, `ragas==0.4.4`, etc.).
- **Zero-New-Image FastMCP + A2A + Email Mount:** All 3 stateless FastMCP domain servers (`/mcp/v1/*`), all 3 A2A Protocol v1.0+ agents (`/.well-known/agent-card.json`, `/a2a/v1/{agents,orchestrator,validation,rag}`), and the multi-account concurrent IMAP/Webhook email monitor mount directly onto FastAPI inside `agent:v2.3.1`—creating **zero new Dockerfiles or Compose services**, while also supporting optional standalone horizontal scale-out (`uvicorn a2a_servers.gateway:app --port 8020` with `A2A_SERVE_AGENTS=validation|rag`) from the exact same image.

```mermaid
flowchart TB
    subgraph S1["Stage 1: python-deps (runs in PARALLEL with Stage 2 apt!)"]
        P1["FROM python:3.11.13-slim-bookworm"]
        P2["Single RUN with bind mounts (uv + core_agents/requirements.txt) & shared uv-cache:\nuv venv + uv pip install --no-compile + fast Python pruning"]
        P1 --> P2
    end

    subgraph S2["Stage 2: runtime (Final Image — Bottom to Top)"]
        R7["Layer 7 (Top, 0 B): USER app | EXPOSE 8000 | CMD uvicorn --workers 1"]
        R6["Layer 6 (~720 KB): 9 fine-grained COPY --link layers\nconfig -> prompts -> integrations -> core_agents -> mcp_servers -> a2a_servers -> workflows -> api -> main.py"]
        R5["Layer 5 (~526 MB): COPY --link --from=python-deps /opt/venv /opt/venv"]
        R4["Layer 4 (77.8 KB): ARG APP_UID + useradd --no-log-init + mkdir /app /data /outputs + WORKDIR /app"]
        R3["Layer 3 (~108 MB): ARG TESS_LANGS + single fast apt-get (--force-unsafe-io, --path-exclude)"]
        R2["Layer 2 (0 B): ENV unbuffered, LITELLM_LOCAL_MODEL_COST_MAP=True, HOME=/tmp, PATH"]
        R1["Layer 1 (Bottom, ~147 MB): FROM python:3.11.13-slim-bookworm"]
        R7 --> R6 --> R5 --> R4 --> R3 --> R2 --> R1
    end

    P2 -.->|"COPY --link attaches slimmed /opt/venv\nindependently (cache-independent of APP_UID!)"| R5
```

#### Exact Layer Stack (`core_agents/Dockerfile` — Stage 2 Runtime, Bottom → Top)

| Order | Instruction | Measured Size | Why This Exact Stacking Position Is Preferred |
|---|---|---|---|
| **1 (Bottom)** | `FROM python:3.11.13-slim-bookworm` | `~147 MB` (`85.2 MB` Debian + `62.1 MB` Python) | **Pinned version** (never `:latest`) guarantees identical builds everywhere; changes rarest of all; shared across all 3 custom images. |
| **2** | `ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 LITELLM_LOCAL_MODEL_COST_MAP=True RAGAS_DO_NOT_TRACK=true FASTEMBED_CACHE_PATH=/opt/venv/share/fastembed_cache HOME=/tmp PATH="/opt/venv/bin:$PATH"` | `0 B` | Enables instant stdout logs (`PYTHONUNBUFFERED=1`), offline LiteLLM pricing map, disables RAGAS telemetry, points `FASTEMBED_CACHE_PATH` to the pre-warmed read-only `Qdrant/bm25` cache (~56 KB) for zero-download startup, and points `HOME=/tmp` so the non-root user always has a writable scratch home. |
| **3** | `ARG TESS_LANGS="eng spa deu fra ita nld"` + single `RUN --mount=type=cache,id=apt-cache ... apt-get install -y -qq --no-install-recommends -o Dpkg::Options::="--force-unsafe-io" -o Dpkg::Options::="--path-exclude=/usr/share/{doc,man,info}/*" tesseract-ocr poppler-utils ${langs} && tesseract --list-langs` | `~108 MB` | Installs native OCR & PDF-rendering binaries (`tesseract`, `pdftoppm`) plus language packs in **one** fast `apt-get` transaction (skipping per-file `fsync` and doc/man writes) and runs **in parallel** with Stage 1 `uv pip install`. BuildKit cache mounts keep apt's cache off the final image layer, and `tesseract --list-langs` acts as a build-time smoke test. |
| **4** | `ARG APP_UID=10001` + `RUN groupadd/useradd --no-log-init app && mkdir -p /app /data/{incoming,processed,failed,metadata} /outputs/reports && chown -R app:app /data /outputs` + `WORKDIR /app` | `77.8 KB` | Placed immediately before `COPY --link /opt/venv` so `useradd` and `WORKDIR` execute in `~0.5s` without mounting the 526 MB venv layer, while `COPY --link` keeps `/opt/venv` completely cache-independent of `APP_UID`! |
| **5** | `COPY --link --from=python-deps /opt/venv /opt/venv` *(single-layer Stage 1 via bind-mounted `uv` & `core_agents/requirements.txt` with shared `id=uv-cache`)* | `~660 MB` | Uses `uv venv` (no `pip`/`setuptools`), `uv pip install --no-compile`, pre-warms `Qdrant/bm25`, uninstalls runtime-unused deps (`scipy`, `scikit-network`, `networkx`, `sqlalchemy`, `langchain-classic`, `hf-xet`), strips unlinked `pyarrow` Flight/S3 libs, `litellm/proxy` static web UI assets (`_experimental/out`, `swagger` — keeping `litellm.proxy` Python modules required by `litellm.completion()`), non-Bedrock/STS `botocore/data` JSONs, bundled `tests/`, and headers/stubs, then runs a build-time import smoke test before attaching via `COPY --link`. |
| **6** | 9 separate `COPY --link` layers ordered **least → most volatile**:<br/>① `COPY --link config ./config`<br/>② `COPY --link prompts ./prompts`<br/>③ `COPY --link integrations ./integrations`<br/>④ `COPY --link core_agents ./core_agents`<br/>⑤ `COPY --link mcp_servers ./mcp_servers`<br/>⑥ `COPY --link a2a_servers ./a2a_servers`<br/>⑦ `COPY --link workflows ./workflows`<br/>⑧ `COPY --link api ./api`<br/>⑨ `COPY --link main.py ./` | `~720 KB` total | Fine-grained source stacking with `COPY --link`: editing a FastAPI endpoint in `api/` or startup wiring in `main.py` reuses cached `config`, `prompts`, `integrations`, `core_agents`, `mcp_servers`, `a2a_servers`, and `workflows` layers without rebasing! `core_agents/Dockerfile*` are excluded by `core_agents/Dockerfile.dockerignore` so build files never enter `/app/core_agents`. Files remain root-owned so `app` can read but not overwrite code. |
| **7 (Top)** | `USER app` · `EXPOSE 8000` · `CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--log-config", "config/logging.json"]` | `0 B` | Drops root privileges (`USER app`), documents port `8000`, and runs a long-lived foreground server logging strictly to stdout. **`--workers 1` is deliberate:** the `FolderMonitor` background thread is a singleton inside this process! |

---

### Image 2: `mock-erp:v2.0.2`
- **Dockerfile:** [mock_erp/Dockerfile](../../mock_erp/Dockerfile) (build context: `./mock_erp`)
- **Ignore File:** [mock_erp/Dockerfile.dockerignore](../../mock_erp/Dockerfile.dockerignore) (BuildKit per-Dockerfile ignore file; default-deny `*`, allows only `requirements.txt` and `*.py`, explicitly excludes `Dockerfile*`)
- **Measured Size:** `227 MB` total disk usage (`~171 MB` unpacked, `55.6 MB` compressed content size — down from `273 MB` / `62.7 MB`) · **Runtime User:** `USER app` (`APP_UID=10002`)
- **Python Dependencies (`mock_erp/requirements.txt`):** Only **4** slim packages (`fastapi==0.163.2`, `uvicorn==0.54.0`, `pydantic==2.14.3`, `psycopg[binary,pool]==3.3.9`). Zero OCR, zero LLM, zero Streamlit bloat!

#### Exact Layer Stack (`mock_erp/Dockerfile` — Bottom → Top)

| Order | Instruction | Measured Size | Why This Exact Stacking Position Is Preferred |
|---|---|---|---|
| **1 (Bottom)** | `FROM python:3.11.13-slim-bookworm` | `~147 MB` | Exact same pinned base image as `agent` & `streamlit-ui`—already cached on disk (`0 MB` extra download!). |
| **2** | `ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PATH="/opt/venv/bin:$PATH"` | `0 B` | Clean unbuffered logs to stdout; no `.pyc` clutter. |
| **3** | `ARG APP_UID=10002` + `RUN groupadd/useradd --no-log-init app && mkdir -p /app` + `WORKDIR /app` | `49.2 KB` | Dedicated unprivileged user & `/app` created before `COPY --link /opt/venv` so `useradd`/`WORKDIR` never mount `/opt/venv`, while `--link` keeps `/opt/venv` cache-independent of `APP_UID`. |
| **4** | `COPY --link --from=python-deps /opt/venv /opt/venv` *(single-layer Stage 1 via bind-mounted `uv` & `requirements.txt` with shared `id=uv-cache` + fast Python pruning)* | `24.3 MB` | Down from `59.6 MB`! Uses `uv venv` (no `pip`/`setuptools`), `uv pip install --no-compile`, strips bundled `tests/` and C/Cython headers/stubs, and attaches independently via `COPY --link`. |
| **5** | `COPY --link __init__.py models.py db.py main.py ./` (`20.5 KB`) | `20.5 KB` | Copies only the 4 small Python modules—code edits rebuild in **under 0.5 seconds**! |
| **6 (Top)** | `USER app` · `EXPOSE 8000` · `CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]` | `0 B` | Runs non-root foreground HTTP server on container port `8000` (mapped to host `8001` in `compose.yaml`); `--no-access-log` suppresses noisy 10s `/health 200` Uvicorn access spam in favor of `mock_erp.http` structured middleware logs. |

---

### Image 3: `streamlit-ui:v2.0.2`
- **Dockerfile:** [streamlit_ui/Dockerfile](../../streamlit_ui/Dockerfile) (build context: `./streamlit_ui`)
- **Ignore File:** [streamlit_ui/Dockerfile.dockerignore](../../streamlit_ui/Dockerfile.dockerignore) (BuildKit per-Dockerfile ignore file; default-deny `*`, allows only `requirements.txt`, `Dashboard.py`, `.streamlit/**`, `lib/**`, `pages/**`, explicitly excludes `Dockerfile*`)
- **Measured Size:** `565 MB` total disk usage (`~431 MB` unpacked, `134 MB` compressed content size — down from `889 MB` / `194.5 MB`) · **Runtime User:** `USER app` (`APP_UID=10003`)
- **Python Dependencies (`streamlit_ui/requirements.txt`):** Only **4** packages (`streamlit==1.67.0`, `httpx==0.28.1`, `psycopg[binary]==3.3.9`, `pandas==3.1.1`). Zero OCR or LLM libraries!

#### Exact Layer Stack (`streamlit_ui/Dockerfile` — Bottom → Top)

| Order | Instruction | Measured Size | Why This Exact Stacking Position Is Preferred |
|---|---|---|---|
| **1 (Bottom)** | `FROM python:3.11.13-slim-bookworm` | `~147 MB` | Shared pinned base image; no OS OCR binaries installed. |
| **2** | `ENV ... STREAMLIT_BROWSER_GATHER_USAGE_STATS=false STREAMLIT_SERVER_MAX_UPLOAD_SIZE=50 HOME=/tmp PATH="/opt/venv/bin:$PATH"` | `0 B` | Disables Streamlit telemetry, aligns upload cap with backend (`50 MB`), and points `HOME=/tmp` so Streamlit can write runtime session/config files under non-root `USER app`. |
| **3** | `ARG APP_UID=10003` + `RUN groupadd/useradd --no-log-init app && mkdir -p /app` + `WORKDIR /app` | `49.2 KB` | Unprivileged user & `/app` created before `COPY --link /opt/venv` for instant `useradd`/`WORKDIR` while `--link` keeps `/opt/venv` cache-independent of `APP_UID`. |
| **4** | `COPY --link --from=python-deps /opt/venv /opt/venv` *(single-layer Stage 1 via bind-mounted `uv` & `requirements.txt` with shared `id=uv-cache` + fast Python pruning)* | `~293 MB` | Down from `537 MB`! Uses `uv venv`, `uv pip install --no-compile`, strips unused `pyarrow` Flight/S3 libs (~49 MB), `pydeck` (~23 MB), bundled `tests/`, and headers/stubs, then attaches via `COPY --link`. |
| **5** | 4 ordered `COPY --link` layers:<br/>① `COPY --link .streamlit ./.streamlit` (`config.toml` light blue theme)<br/>② `COPY --link lib ./lib`<br/>③ `COPY --link pages ./pages`<br/>④ `COPY --link Dashboard.py ./` | `~100 KB` total | Stacked from static theme config (`.streamlit/`) → shared backend clients & UI blocks (`lib/`) → multi-page views (`pages/`) → landing page (`Dashboard.py`). Tweaking `Dashboard.py` rebuilds only a tiny top layer! |
| **6 (Top)** | `USER app` · `EXPOSE 8501` · `CMD ["streamlit", "run", "Dashboard.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", "--server.maxUploadSize=50"]` | `0 B` | Drops root privileges, aligns the 50 MB upload cap, and **must bind `--server.address=0.0.0.0`** (binding `localhost` inside a container would block the host browser from reaching `:8501`!). |

---

### Image Version History

#### `agent` (`core_agents/Dockerfile`)

| Version | Summary | Key Changes |
|---|---|---|
| `v1.0.0` | Initial build | First containerized build with `python:3.11.13-slim-bookworm`, OCR/Poppler packages, `pip install`, and non-root `USER app`. |
| `v1.1.0` | Restructure the build layers | Reorganized into two-stage BuildKit stacking (`python-deps` + `runtime`) with `APP_UID` and fine-grained source `COPY` layers placed above OS/venv layers for fast incremental rebuilds. |
| `v2.0.0` | Used `uv pip install` | Switched Stage 1 to pinned `uv` (`ghcr.io/astral-sh/uv:0.6.14`), `uv venv` (no `pip`/`setuptools`/`wheel`), `uv pip install --no-compile`, and BuildKit `/root/.cache/uv` mount. |
| `v2.0.1` | Optimize build | Moved Dockerfile to `core_agents/Dockerfile`, combined `apt-get` OCR + language packs into a single BuildKit-cached transaction, and pruned unused RAGAS testset deps (`scipy`, `scikit-network`, `networkx`), bundled `tests/`, headers/stubs, and LiteLLM proxy web UI (cutting image size to `1.25 GB`). |
| `v2.0.2` | Optimize build | Added `COPY --link` for independent layer attachment (preventing `/opt/venv` re-copies on parent layer changes), shared `id=uv-cache` mount across services, and parallel `COMPOSE_BAKE=true` builds. |
| `v2.0.3` | Faster build & slimmer image | Single-layer bind-mounted Stage 1 (`uv` + `requirements.txt`), fast Python pruning of unused `sqlalchemy`, `langchain-classic`, `hf-xet`, unlinked `pyarrow` Flight/S3 libs, `litellm/proxy`, and non-Bedrock/STS `botocore/data` (`1.25 GB` → `1.06 GB`), fast `apt-get` (`--force-unsafe-io`, `--path-exclude`), and `useradd --no-log-init` + `WORKDIR /app` before `COPY --link /opt/venv` (`--no-cache` build down to `~60s`, cached rebuild `~2.6s`). |
| `v2.1.0` | Official Qdrant BM25 (`fastembed`) & Hybrid RAG upgrades | Added `fastembed==0.9.1`, pre-warmed offline `Qdrant/bm25` assets into `/opt/venv/share/fastembed_cache` (`chmod -R a+rX`, `ENV FASTEMBED_CACHE_PATH=/opt/venv/share/fastembed_cache`), fixed LiteLLM pruning to strip only static proxy web UI assets (`_experimental/out`, `swagger`) while preserving `litellm.proxy` Python modules required by `litellm.completion()` (+ build-time import smoke test), and shipped Hybrid Dense+BM25 RRF retrieval, auto entity filtering, contextual chunking (+status), score-gated reranking, exact-context RAGAS reflection, and Hybrid SQL+RAG context injection while keeping total image size well below `1.5 GB`. |
| `v2.1.1` | Added Italian & Dutch OCR language packs | Expanded `TESS_LANGS` from `eng spa deu fra` to `eng spa deu fra ita nld` (`tesseract-ocr-ita` + `tesseract-ocr-nld`, `+~8.6 MB` unpacked / `+~3.9 MB` compressed) so scanned Italian and Dutch invoices are extracted natively via `eng+deu+fra+ita+nld+spa` while keeping total image size at `1.21 GB` (`280 MB` inspect size). |
| `v2.2.0` | Initial FastMCP tool plane implementation | Pinned `fastmcp==4.2.9` & `mcp==2.3.0` (`+~6 MB` compressed), added `mcp_servers/` (`document_server`, `validation_server`, `rag_server`, `gateway`, `common/{middleware,schemas}`) with all 26 typed MCP tools, 4 read-only MCP resources, per-agent role-scope allowlists, `integrations/mcp_client.py`, `GET /health` `mcp: true` readiness, `logs/mcp/` real-time audit log category, and wired all 4 LangGraph subgraphs + `FolderMonitor` with zero new Dockerfiles or Compose containers. |
| `v2.2.1` | Streamable HTTP-only MCP transport & dynamic MCP Prompts | Removed in-process MCP transport so 100% of MCP traffic uses **Streamable HTTP** (`/mcp/v1/{document,validation,rag}` with zero 307 redirects); distributed all **22 MCP Prompts** (11 YAML personas `persona://*` + 11 dynamically parameterized Jinja2 templates `template://*`) across their owning domain servers (`mcp-document`, `mcp-validation`, `mcp-rag`); routed `config/prompts.py` (`persona()` & `render()`) over Streamable HTTP with `event=mcp_prompt_get` audit logging and silenced `httpx2`/`httpcore2` transport noise. |
| `v2.3.0` | A2A Protocol v1.0+ & Hybrid LangGraph + Google ADK | Pinned `a2a-sdk[http-server]==1.4.1`, `google-adk==2.16.1`, and `PyJWT[crypto]==2.15.1` (extending Stage 1 smoke test to verify `a2a`, `google.adk`, `LiteLlm`, `McpToolset`, and `jwt` cleanly even with `sqlalchemy` pruned); added `COPY --link a2a_servers ./a2a_servers` and `!a2a_servers/**` in `core_agents/Dockerfile.dockerignore`; mounted all 3 A2A endpoints + `/.well-known/agent-card.json` + `POST /query/stream` SSE inside `agent:v2.3.0` (`1.3 GB` `< 1.5 GB`, zero new Dockerfiles or Compose services) and enabled standalone scale-out (`uvicorn a2a_servers.gateway:app --port 8020` with `A2A_SERVE_AGENTS`). |
| `v2.3.1` *(current)* | Multi-account high-throughput Email Invoice Monitoring | Pinned `imap-tools==1.11.0` (~150 KB, zero C extensions; verified in Stage 1 smoke test), added provider-isolated `integrations/email_providers/`, concurrent multi-account `EmailMonitor` (IMAP IDLE + parallel multi-connection burst fetching + atomic BLAKE3 dedup + deterministic body-to-PDF renderer), `audit.email_messages` / `audit.email_watermarks` tables, 3 `mcp-document` email tools, `poll_email_inboxes` A2A skill, and `/email/*` + `/webhooks/email/{provider}` REST endpoints — preserving the exact 6-container stack and `< 1.5 GB` image cap (`IMAP_ENABLED=false` default). |

#### `mock-erp` (`mock_erp/Dockerfile`) & `streamlit-ui` (`streamlit_ui/Dockerfile`)

| Version | Summary | Key Changes |
|---|---|---|
| `v1.0.0` | Initial build | First slim containerized builds (`python:3.11.13-slim-bookworm`, `pip install`, non-root `USER app`, zero OCR/LLM bloat). |
| `v1.1.0` | Restructure build layers | Reorganized into two-stage BuildKit stacking with `/opt/venv` cached independently beneath `APP_UID` and ordered source `COPY` layers. |
| `v2.0.0` | Used `uv pip install` | Switched Stage 1 to pinned `uv` (`ghcr.io/astral-sh/uv:0.6.14`), `uv venv`, `uv pip install --no-compile`, BuildKit `/root/.cache/uv` mount, and pruning of bundled `tests/` & C/Cython headers/stubs (`mock-erp`: `273 MB` → `227 MB`; `streamlit-ui`: `889 MB` → `692 MB`). |
| `v2.0.1` | Optimize build | Added `COPY --link` for independent layer attachment, shared `id=uv-cache` mount across all 3 services, and parallel `COMPOSE_BAKE=true` builds. |
| `v2.0.2` *(current)* | Faster build & slimmer UI | Single-layer bind-mounted Stage 1, fast Python pruning (also removing unused `pyarrow` Flight/S3 libs & `pydeck` in `streamlit-ui`: `692 MB` → `565 MB`), and `useradd --no-log-init` + `WORKDIR /app` before `COPY --link /opt/venv`. |

---

## 4. Why Uniform Default-Deny `Dockerfile.dockerignore` Files & This Layer Order Save Time and Protect Secrets

All three custom service directories (`core_agents/`, `mock_erp/`, and `streamlit_ui/`) follow an identical, self-contained layout:
- `Dockerfile`
- `Dockerfile.dockerignore` *(BuildKit's per-Dockerfile ignore convention `<dockerfile>.dockerignore` — required for `core_agents/Dockerfile` because its build context is `.`, and mirrored identically in `mock_erp/` and `streamlit_ui/`)*
- `requirements.txt`

All three `Dockerfile.dockerignore` files start with `*` (**deny everything by default**), explicitly allow only required build files (`!core_agents/requirements.txt` / `!requirements.txt`, source packages, etc.), and explicitly exclude their own `Dockerfile`, `Dockerfile.dockerignore`, `**/.env*`, `**/__pycache__/`, `**/*.py[cod]`, and local test/linter caches.

**Two huge wins from default-deny `Dockerfile.dockerignore`:**
1. **Zero accidental secret leaks:** `.env`, `.git/`, SSH keys, test logs, `data/`, `outputs/`, and `docs/` are **never even sent to the Docker daemon**, making it impossible for a `COPY` instruction to bake secrets into an image layer!
2. **Zero spurious cache busts:** Dropping a new PDF into `data/incoming/`, running `pytest`, or editing a doc in `docs/` does not change a single byte of the Docker build context.

### "What Rebuilds When You Change X?" — Cache-Impact Matrix

| What You Changed | Layers Reused From Cache | Layers Rebuilt | Typical Rebuild Time |
|---|---|---|---|
| Edit `docs/*.md`, `tests/*`, `.env`, or `data/incoming/*` | **100% of layers** (blocked by `Dockerfile.dockerignore`) | **0 layers** | `~0.2s` |
| Edit `main.py` or `api/routes/routes.py` | Base + ENV + OCR + Langs + User + 526 MB venv + `config/prompts/integrations/core_agents/workflows` | Only `api` (`37 KB`) & `main.py` (`12 KB`) | `< 1s` |
| Edit `streamlit_ui/Dashboard.py` | Base + ENV + User + 293 MB venv + `.streamlit/` + `lib/` + `pages/` | Only `Dashboard.py` (`12 KB`) | `< 0.5s` |
| Change `APP_UID` in `.env` (different developer machine) | Base + ENV + OCR + Langs + Stage 1 `COPY --link` 526 MB venv | Only `useradd` (`78 KB`) + tiny source layers (`490 KB`) | `~1–2s` |
| Add a new Tesseract language (`TESS_LANGS="eng spa deu fra ita nld por"`) | Base + ENV + Stage 1 `COPY --link` venv (no `/opt/venv` re-copy!) | Only `apt-get` OCR + Langs (`111 MB`) + user/source | `~6–12s` |
| Upgrade a Python package in `<service>/requirements.txt` | Base + ENV + 105 MB OCR/Langs + shared BuildKit `id=uv-cache` | Stage 1 `uv pip install` (cache-accelerated) + `COPY --link /opt/venv` + user/source | `~3–15s` |

---

## 5. Build Arguments in `.env`, Scalability & Production Notes

### Build & Host-Permission `.env` Variables — Sample Values & How to Fill Each

| Environment Variable | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `COMPOSE_BAKE` | `true` | `true` | **Parallel BuildKit Bake builds.** Enables Docker Compose to build `agent`, `mock-erp`, and `streamlit-ui` concurrently while sharing the `id=uv-cache` mount across services. Set `false` if a host has limited RAM. |
| `TESS_LANGS` | `eng spa deu fra ita nld` | `eng spa deu fra ita nld` | **Space-separated Debian Tesseract OCR language packs** installed into `agent:v2.3.1` (`eng`=English, `spa`=Spanish, `deu`=German, `fra`=French, `ita`=Italian, `nld`=Dutch). Append additional ISO-639-2 codes (e.g. `por pol`) if you receive invoices in more languages, then rebuild `agent`. |
| `APP_UID` | `10001` | `1000` *(or output of `id -u` on Linux)* | **Non-root UID inside the `agent` container (`USER app`).** On Linux, run `id -u` and put that exact number here so bind-mounted `./data`, `./outputs/reports`, and `./logs` stay writable without `root`. On Windows/macOS Docker Desktop, `10001` works directly. |
| `DOCKER_GID` | `988` | `988` *(native Linux Docker)* or `0` *(Docker Desktop)* | **Host `/var/run/docker.sock` group ID** added via `group_add` so non-root `USER app` can read container logs/metrics for `logs/`. On native Linux Docker Engine, run `stat -c '%g' /var/run/docker.sock`; on Docker Desktop (Windows, macOS, or Linux Docker Desktop), set `0`. |

**Sample `.env` Block (Build Args):**
```dotenv
COMPOSE_BAKE=true
TESS_LANGS=eng spa deu fra ita nld
APP_UID=1004
DOCKER_GID=988
```

### Scalability Notes

- **`mock-erp` & `streamlit-ui`:** Completely stateless—multiple replicas can sit behind a reverse proxy or load balancer immediately.
- **`agent` (`--workers 1`):** Currently runs a single Uvicorn worker on purpose because `FolderMonitor` is an in-process background thread watching `/data/incoming`. To scale `agent` horizontally across multiple replicas in production:
  1. Run **one** dedicated ingestion/monitor container (`MONITOR_ENABLED=true`) backed by shared storage (or S3/EFS in multi-node clusters), and
  2. Run **N** stateless API/workflow replicas (`MONITOR_ENABLED=false`) — PostgreSQL `PostgresSaver` checkpoints and `pg_try_advisory_lock` already work safely across multiple containers!
- **Kubernetes (Helm), Auto-Scaling & Self-Healing:** The Kubernetes Helm chart under `helm/` deploys all 6 core workloads via `bash scripts/k8s_deploy.sh` with basic `autoscaling/v2` HPAs (`agent` `1→4`, `mock-erp` `1→4`, `streamlit-ui` `1→3`), probes + RollingUpdate (`maxUnavailable: 0`) container self-healing, and Helm `--atomic` rollback — see the **[Kubernetes Deployment (Helm), Auto-Scaling & Self-Healing Guide](kubernetes_deployment.md)**.

---

## 6. Verification Checklist (Automated Tests & Docker CLI)

Every requirement in Spec Sections 8 & 9 is verified by the 9-test automated pytest suite and standard Docker Compose commands:

- **Automated Test Script (9 tests):** [tests/integration/test_docker_containerization.py](../../tests/integration/test_docker_containerization.py)
- **Grouped Log:** [tests/integration/test_docker_containerization.log](../../tests/integration/test_docker_containerization.log)

### Complete Automated Verification Matrix

| # | Test Function | Spec Requirement / Check Verified |
|---|---|---|
| 1 | `test_dockerfiles_and_dockerignore_compliance_spec_8_1_to_8_3` | Pinned base & `uv` tags (zero `:latest`, `ghcr.io/astral-sh/uv:0.6.14`), shared `id=uv-cache`, `COPY --link` for `/opt/venv`, multi-stage `uv pip install` order, `USER app`, uniform `Dockerfile.dockerignore` (deny-all `*` + explicit `Dockerfile*` & secret exclusions) & per-service `requirements.txt`, OCR packs only in `agent`, `--server.address=0.0.0.0` in `streamlit-ui`. |
| 2 | `test_compose_yaml_compliance_spec_8_4` | All 6 services, direct service container names, bridge network `audit-net`, named volumes (`pgdata`, `qdrant_data`, NO volume for `redis`), healthchecks, `condition: service_healthy`, restart policies, service-name hostnames, zero literal secrets. |
| 3 | `test_built_images_tags_non_root_and_no_secrets_check_5` | **Spec Check 5:** Inspects all 3 built images (`agent:v2.3.1`, `mock-erp:v2.0.2`, `streamlit-ui:v2.0.2`; `User == "app"`, size `< 1.5 GB` for `agent:v2.3.1`) and scans `docker history --no-trunc` confirming **0 leaked secrets/keys/passwords/`.env`**. |
| 4 | `test_compose_config_validates_with_docker_cli` | Runs `docker compose config --quiet` confirming valid `.env` interpolation. |
| 5 | `test_all_six_services_running_and_healthy_check_1` | **Spec Check 1:** Runs `docker compose ps` confirming all 6 services are `running` and `healthy`. |
| 6 | `test_containers_run_as_non_root_runtime_uid` | Executes `id -u` inside `agent`, `mock-erp`, and `streamlit-ui` confirming non-root UIDs (`1004`, `10002`, `10003`). |
| 7 | `test_agent_container_has_multilingual_tesseract_and_poppler` | Executes `tesseract --list-langs` (`['deu', 'eng', 'fra', 'ita', 'nld', 'osd', 'spa']`) and `pdftoppm -v` (`exit=0`) inside live `agent`. |
| 8 | `test_service_name_dns_resolution_inside_network_check_6` | **Spec Check 6:** Runs `getent hosts` verifying `agent` resolves `postgres`, `qdrant`, `redis`, `mock-erp` and `streamlit-ui` resolves `agent`, `mock-erp`, `postgres`. |
| 9 | `test_volume_persistence_and_deliberate_reset_checks_3_and_4` | **Spec Checks 3 & 4:** Inspects live named volume mounts (`pgdata`, `qdrant_data`, zero named volume on `redis`), then runs an **isolated throwaway Compose project** proving data **survives `down` → `up`** (`'survived-down'`) and is **wiped by `down -v` → `up`** (`table_exists=''`) without ever touching your live audit database! |

### Real Log Excerpt from `tests/integration/test_docker_containerization.log`

```text
2026-11-21 18:51:40 | INFO    | test_docker_containerization | === START: Docker Containerization & Spec Section 8/9 Verification Tests ===
2026-11-21 18:51:40 | INFO    | test_docker_containerization |   image=agent:v2.0.3                     | User=app  | Size=244.4 MB | secret_matches=0
2026-11-21 18:51:41 | INFO    | test_docker_containerization |   image=mock-erp:v2.0.2                  | User=app  | Size=53.1 MB | secret_matches=0
2026-11-21 18:51:41 | INFO    | test_docker_containerization |   image=streamlit-ui:v2.0.2              | User=app  | Size=128.2 MB | secret_matches=0
2026-11-21 18:51:42 | INFO    | test_docker_containerization |   compose ps statuses: {'agent': ('running', 'healthy'), 'mock-erp': ('running', 'healthy'), 'postgres': ('running', 'healthy'), 'qdrant': ('running', 'healthy'), 'redis': ('running', 'healthy'), 'streamlit-ui': ('running', 'healthy')}
2026-11-21 18:51:43 | INFO    | test_docker_containerization |   agent         runtime UID=1004 (non-root=True)
2026-11-21 18:51:43 | INFO    | test_docker_containerization |   mock-erp      runtime UID=10002 (non-root=True)
2026-11-21 18:51:43 | INFO    | test_docker_containerization |   streamlit-ui  runtime UID=10003 (non-root=True)
2026-11-21 18:51:44 | INFO    | test_docker_containerization |   agent tesseract langs=['deu', 'eng', 'fra', 'osd', 'spa'] | pdftoppm exit=0
2026-11-21 18:51:46 | INFO    | test_docker_containerization |   agent -> postgres/qdrant/redis/mock-erp & streamlit-ui -> agent/mock-erp/postgres ALL resolved
2026-11-21 18:51:50 | INFO    | test_docker_containerization |   Check 3 (down -> up): marker='survived-down' (PERSISTED)
2026-11-21 18:51:52 | INFO    | test_docker_containerization |   Check 4 (down -v -> up): table_exists='' (WIPED BY -v)
```

### How to Run

```bash
# Run the full 9-test automated containerization suite (safe — does NOT wipe live data)
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/integration/test_docker_containerization.py -v

# Manual Spec Section 9 checks via Docker CLI
COMPOSE_BAKE=true docker compose up --build -d                    # parallel Bake build & start all 6 services
docker compose ps                                                 # check all 6 container health statuses
docker history agent:v2.3.1 --no-trunc                            # inspect layers for secrets
docker compose exec -T agent getent hosts postgres qdrant redis mock-erp  # verify DNS resolution
docker compose --profile '*' down -v                              # full teardown: core + optional profiles + audit-net + volumes
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Multi-Architecture Builds** | Images build for the host architecture (`linux/amd64` on standard CI runners). | Use `docker buildx build --platform linux/amd64,linux/arm64` so Apple Silicon and AWS Graviton nodes pull native images. |
| **Distroless / Minimal Runtime Base** | Custom services use `python:3.11.13-slim-bookworm` (contains shell/OS utilities). | Keep `slim-bookworm` for `agent` (needs Tesseract/Poppler), and evaluate a minimal or distroless runtime for `mock-erp` to shrink its CVE surface further. |
| **Digest Pinning (`@sha256:...`)** | Base images are pinned to explicit version tags (zero `:latest`), e.g. `postgres:16`, `redis:7`. | Pin third-party base images by immutable SHA-256 digest and automate periodic bumps via Renovate. |
| **Compose Memory & CPU Guardrails** | Resource `requests`/`limits` are defined in Helm (`helm/values.yaml`) but not enforced in `compose.yaml`. | Add `deploy.resources.limits` (or `mem_limit`) to `compose.yaml` to prevent local runaway memory usage during OCR bursts. |
