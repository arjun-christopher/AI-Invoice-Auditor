# Real-Time Observability Guide (Langfuse Cloud + Prometheus + Grafana)

> **Audience:** Written for operations teams, system architects, reviewers, auditors, and developers. It documents the complete real-time observability implementation in the **AI Invoice Auditor** (`agent:v2.3.1`, `mock-erp:v2.0.2`, `streamlit-ui:v2.0.2`), combining **Langfuse Cloud** (OTel-native AI/agent tracing, token/USD cost tracking, and online quality scores), **Prometheus** (RED + AI Golden Signal metrics and SLO alert rules), **Grafana** (auto-provisioned real-time overview & AI dashboards), and **W3C `traceparent` cross-service correlation** linked directly to the 11-category structured log collector ([logging_and_observability.md](logging_and_observability.md)).
>
> **Runtime Scope:** LangFuse Real-Time Tracing & Monitoring, 6-Container Default Stack, `< 1.5 GB` Image Budget, Stdout-Only Logs, Zero Secrets in Images, and Verification Checks 1–6.

---

## Quick Access URLs

| Platform | Direct URL | Key Views / Endpoints | Prerequisite |
|---|---|---|---|
| **Langfuse Cloud** *(AI Tracing & Scores)* | EU: [https://cloud.langfuse.com](https://cloud.langfuse.com)<br/>US: [https://us.cloud.langfuse.com](https://us.cloud.langfuse.com) | Traces, Sessions, Token/USD Cost, RAGAS & HITL Scores · Status: [http://localhost:8000/admin/observability-status](http://localhost:8000/admin/observability-status) | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and regional `LANGFUSE_BASE_URL` set in `.env` |
| **Prometheus** *(Metrics & SLO Alerts)* | [http://localhost:9090](http://localhost:9090) | [Targets](http://localhost:9090/targets) · [Alerts](http://localhost:9090/alerts) · [PromQL Graph](http://localhost:9090/graph) · Raw `/metrics`: [agent](http://localhost:8000/metrics) / [mock-erp](http://localhost:8001/metrics) | `docker compose --profile observability up -d` |
| **Grafana** *(Real-Time Dashboards)* | [http://localhost:3000](http://localhost:3000) | Auto-provisioned **AI Invoice Auditor** home dashboard (default login: `admin` / `admin`) | `docker compose --profile observability up -d` |

---

## 1. Architecture Overview (Three Pillars + AI Observability)

All observability signals across the entire platform are unified around a single **W3C `traceparent` / `trace_id`**:

1. **AI & Distributed Tracing — Langfuse Cloud (`langfuse==5.3.0`, OpenTelemetry-native):**
   - Connects directly from `agent` over async batched HTTPS/OTLP to **Langfuse Cloud** (`https://cloud.langfuse.com` or `https://us.cloud.langfuse.com`) — **zero extra local containers** required for AI tracing.
   - Captures nested end-to-end waterfalls across **LangGraph nodes** → **A2A Protocol calls** → **Google ADK specialists (`adk-validation-agent`, `adk-rag-agent`)** → **FastMCP tools (`mcp-document`, `mcp-validation`, `mcp-rag`)** → **RAI Guardrails** → **mock-erp HTTP lookups** → **LiteLLM (AWS Bedrock / Ollama) generations & embeddings**.
   - Groups multi-day invoice lifecycles (`invoice.ingest`, `invoice.decision`, `invoice.revalidate`, `invoice.reindex`) into a single Langfuse Session (`session_id = invoice_id`).
   - Attaches online evaluation & feedback scores (`rag_faithfulness`, `rag_context_relevance`, `rag_answer_relevancy`, `rag_overall_avg`, `rag_reflection_passed`, `translation_confidence`, `audit_recommendation`, `discrepancies_count`, `guardrail_verdict`, `llm_failover_used`, `hitl_decision`, `hitl_corrections_count`).
2. **Operational Metrics & SLO Alerts — Prometheus (`prom/prometheus:v3.17.0`):**
   - `agent:8000/metrics` and `mock-erp:8000/metrics` expose standard Prometheus text exposition metrics (`prometheus-client==0.27.0`) covering HTTP RED metrics, invoice throughput, stage latency histograms, LLM tokens/cost/failover rates, RAG cache hit rate & RAGAS scores, MCP/A2A calls, RAI guardrail counts, and HITL decisions.
   - Activated cleanly via Docker Compose profile (`--profile observability`), keeping the default 6-container `docker compose up -d` stack 100% untouched.
3. **Real-Time Dashboards — Grafana (`grafana/grafana:13.3.3`):**
   - Auto-provisions the Prometheus datasource (`http://prometheus:9090`) and loads the pre-built overview dashboard (`deploy/observability/grafana/dashboards/ai_invoice_auditor_overview.json`) as the default home dashboard on first boot—zero manual click-setup required.
4. **Correlated Structured Logs — Existing 11-Category Collector:**
   - Every HTTP call across `streamlit-ui` → `agent` → `mock-erp` (and internally into A2A/ADK/FastMCP/Guardrails) propagates `traceparent` + `X-Request-ID`, echoes `X-Trace-ID` on responses, and logs `trace_id=... request_id=...` into `./logs/<category>/*.log`.

```mermaid
flowchart LR
    subgraph CORE["Default 6-Container Core Stack"]
        UI["streamlit-ui (:8501)<br/>Generates W3C traceparent + X-Request-ID<br/>Shows clickable Langfuse Trace link"]
        AG["agent (:8000)<br/>integrations/observability.py<br/>Langfuse OTel SDK + Privacy Mask + /metrics"]
        ERP["mock-erp (:8001 -> :8000)<br/>Echoes X-Trace-ID + /metrics"]
        PG[("postgres:16")]
        QD[("qdrant")]
        RD[("redis:7")]
    end

    subgraph CLOUD["Langfuse Cloud (Zero Local Containers)"]
        LF["Langfuse Cloud (EU / US)<br/>• Agent & Tool Trace Waterfalls<br/>• Token Usage & USD Cost<br/>• RAGAS / Translation / HITL / RAI Scores<br/>• Prompt & Persona Version Lineage"]
    end

    subgraph PROFILE["Opt-In Metrics Stack (--profile observability)"]
        PR["prometheus (:9090)<br/>Scrapes agent & mock-erp /metrics<br/>Evaluates 6 SLO Alerts"]
        GR["grafana (:3000)<br/>Auto-provisioned Prometheus Datasource<br/>Pre-built AI Invoice Auditor Dashboard"]
    end

    UI -->|"HTTP + traceparent"| AG
    AG -->|"HTTP + traceparent"| ERP
    AG -.-> PG & QD & RD
    ERP -.-> PG
    AG -->|"Async batched HTTPS (masked, fail-open)"| LF
    PR -->|"Scrape /metrics (15s)"| AG & ERP
    GR -->|"PromQL"| PR
```

---

## 2. Where Everything Lives in the Codebase

```text
.
├── integrations/
│   ├── observability.py                       # Central Langfuse Cloud OTel facade, privacy mask, scores & Prometheus registry
│   ├── llm.py                                 # LLM & embedding Langfuse generations + token/cost/failover metrics
│   ├── erp_client.py                          # W3C traceparent propagation + http.mock_erp span
│   └── guardrails/telemetry.py                # Emits guardrail spans, guardrail_verdict scores & Prometheus counters
├── a2a_servers/
│   ├── common/telemetry.py                    # A2A server/client spans + protocol metrics
│   └── adk/model_adapter.py                   # Google ADK Bedrock/Ollama LLM generations + metrics
├── mcp_servers/common/middleware.py           # FastMCP open_tool_span() (as_type="tool") + MCP metrics
├── workflows/
│   ├── runner.py                              # Root traces (invoice.ingest/decision/revalidate/reindex, audit_assistant.query) + HITL scores
│   └── common.py                              # @guarded(step) automatic LangGraph node spans + stage latency histograms
├── core_agents/
│   ├── translation.py                         # Emits translation_confidence score
│   ├── reporting.py                           # Emits audit_recommendation & discrepancies_count scores
│   ├── email_ingestion.py                     # Root trace email.ingest
│   └── rag_agents/rag.py                      # Emits RAGAS Triad scores (faithfulness, context_relevance, answer_relevancy, avg, passed)
├── config/
│   ├── config.py                              # LANGFUSE_* & METRICS_ENABLED settings (fail-open defaults)
│   ├── prompts.py                             # Cached 8-char SHA-256 prompt_version() & persona_version() lineage
│   └── logging_utils.py                       # Redacts LANGFUSE_SECRET_KEY, sk-lf-*, GRAFANA_ADMIN_PASSWORD
├── api/
│   ├── schemas.py                             # HealthResponse.observability + QueryResponse.trace_id
│   └── routes/{health,routes}.py              # GET /metrics, GET /admin/observability-status, /health observability block
├── main.py                                    # Lifespan init/flush + _AccessLogMiddleware W3C traceparent & HTTP RED metrics
├── mock_erp/main.py                           # W3C traceparent echo/logging + GET /metrics
├── streamlit_ui/
│   ├── lib/{api,views}.py                     # Generates W3C traceparent/X-Request-ID, trace_url(), QueryJob.trace_id
│   └── pages/3_Audit_Assistant.py             # Displays subtle Trace ID / clickable Langfuse Cloud link
├── deploy/observability/
│   ├── prometheus/
│   │   ├── prometheus.yml                     # Scrape jobs for agent:8000, mock-erp:8000, prometheus:9090
│   │   └── alerts.yml                         # 6 SLO alert rules
│   └── grafana/
│       ├── provisioning/datasources/prometheus.yml
│       ├── provisioning/dashboards/dashboards.yml
│       └── dashboards/ai_invoice_auditor_overview.json
└── tests/
    └── unit/test_observability.py             # 9 unit tests (fail-open, masking, Langfuse v5, OTel context guard, metrics, headers, configs)
    └── integration/test_observability_live.py # Live stack verification for agent, mock-erp, Prometheus & Grafana
```

---

## 3. Environment Variables Reference (`.env`)

Every observability variable is **optional with safe fail-open defaults** so a clean checkout starts cleanly even before configuring Langfuse Cloud. Never commit `.env` with real keys (only `.env.example` belongs in Git).

### 3.1 Langfuse Cloud Variables

| Variable | Default | Sample `.env` Value | What It Controls & How to Set It |
|---|---|---|---|
| `LANGFUSE_ENABLED` | `true` | `true` *(or `false`)* | Master switch for Langfuse tracing. When `true` and keys are blank, automatically degrades to zero-overhead no-op mode without errors. |
| `LANGFUSE_PUBLIC_KEY` | `""` *(empty)* | `pk-lf-...` or project public key | Public API key generated inside your Langfuse Cloud project (**Settings → API Keys → Create new API keys**). Not a secret, but keep in `.env`. |
| `LANGFUSE_SECRET_KEY` | *(none)* | `sk-lf-...` | Secret API key generated alongside the public key in Langfuse Cloud. Stored as `SecretStr`, never logged, and automatically redacted by `sanitize_log_message()`. |
| `LANGFUSE_BASE_URL` | `https://cloud.langfuse.com` | `https://us.cloud.langfuse.com` *(US Cloud)* or `https://cloud.langfuse.com` *(EU Cloud)* | Langfuse Cloud regional endpoint (or your self-hosted Langfuse URL). **Must match the region where your Langfuse Cloud project was created**—using EU URL with US keys (or vice versa) causes `401 Unauthorized`. |
| `LANGFUSE_ENVIRONMENT` | `development` | `development` / `staging` / `production` | Environment tag attached to all traces and scores so you can filter dev vs. prod traffic in the Langfuse UI. |
| `LANGFUSE_CAPTURE_CONTENT` | `masked` | `masked` *(recommended)* \| `metadata_only` \| `full` | Privacy policy applied before spans leave the container:<br>• **`masked`** *(default)*: Redacts secrets (AWS keys, DSNs, Bearer tokens, `sk-lf-*`, Lakera keys) **and** financial PII (IBAN, SSN, personal email/phone) while preserving business IDs (`INV-*`, `PO-*`, `VEND-*`, `SKU-*`), and truncates fields > 16 KB.<br>• **`metadata_only`**: Strips all prompt/document text completely; sends only span timings, models, tokens, costs, and numeric scores (strictest GDPR/FinTech mode).<br>• **`full`**: Captures full prompts/outputs (still redacts secrets and truncates > 16 KB). |
| `LANGFUSE_SAMPLE_RATE` | `1.0` | `1.0` *(dev/staging)* or `0.2` *(high-volume prod)* | Fraction of traces exported (`0.0` to `1.0`). Use `1.0` for full visibility during demos/testing; lower in high-throughput production to manage quota. |
| `LANGFUSE_TIMEOUT_SECONDS` | `5` | `5` | HTTP timeout (seconds) for background Langfuse exporter requests. Keeps export resilient without blocking workflows. |

### 3.2 Prometheus & Grafana Variables

| Variable | Default | Sample `.env` Value | What It Controls & How to Set It |
|---|---|---|---|
| `METRICS_ENABLED` | `true` | `true` *(or `false`)* | Enables or disables the Prometheus `GET /metrics` endpoint on both `agent:8000` and `mock-erp:8000`. |
| `PROMETHEUS_PORT` | `9090` | `9090` | Host port mapped to the Prometheus web UI & PromQL API (`http://localhost:9090`) when `--profile observability` is started. |
| `PROMETHEUS_RETENTION` | `15d` | `15d` *(or `30d`)* | Time-series data retention window stored inside the named `prometheus_data` volume. |
| `GRAFANA_PORT` | `3000` | `3000` | Host port mapped to the Grafana web UI (`http://localhost:3000`) when `--profile observability` is started. |
| `GRAFANA_ADMIN_USER` | `admin` | `admin` | Initial Grafana administrator username (injected into `GF_SECURITY_ADMIN_USER`). |
| `GRAFANA_ADMIN_PASSWORD` | `admin` | `ChangeMeStrongPass!` | Initial Grafana administrator password (injected into `GF_SECURITY_ADMIN_PASSWORD`; automatically redacted from logs). Change from `admin` for shared/production servers. |

---

## 4. Platform-by-Platform Setup Guides

### 4.1 Setting Up Langfuse Cloud (Recommended — 2 Minutes)

1. **Create a Langfuse Cloud Account & Project:**
   - Go to [https://cloud.langfuse.com](https://cloud.langfuse.com) (EU region) or [https://us.cloud.langfuse.com](https://us.cloud.langfuse.com) (US region) and sign in.
   - Create an Organization and a Project (e.g., `AI Invoice Auditor`).
2. **Generate API Keys:**
   - Inside your project, open **Settings → API Keys → Create new API keys**.
   - Copy the **Public Key**, **Secret Key**, and **Host / Base URL** shown on screen.
3. **Add Keys to `.env`:**
   ```dotenv
   LANGFUSE_ENABLED=true
   LANGFUSE_PUBLIC_KEY=<your-public-key>
   LANGFUSE_SECRET_KEY=<your-secret-key>
   LANGFUSE_BASE_URL=https://us.cloud.langfuse.com   # or https://cloud.langfuse.com (EU)
   LANGFUSE_ENVIRONMENT=development
   LANGFUSE_CAPTURE_CONTENT=masked
   LANGFUSE_SAMPLE_RATE=1.0
   ```
4. **Start or Recreate `agent` & `streamlit-ui`:**
   ```bash
   docker compose up --build -d
   ```
5. **Verify Live Langfuse Status:**
   ```bash
   curl -s http://localhost:8000/admin/observability-status | python3 -m json.tool
   ```
   Confirm `"enabled": true`, `"mode": "langfuse_cloud"`, `"langfuse_configured": true`, and `"export_errors": 0`.
6. **View Live Traces in Langfuse Cloud:**
   - Upload an invoice on Streamlit (`http://localhost:8501`) or ask a question in **Audit Assistant** (`http://localhost:8501/Audit_Assistant`).
   - Open **Traces** or **Sessions** in Langfuse Cloud to inspect the full LangGraph → A2A → Google ADK → FastMCP → LiteLLM waterfall, token/USD breakdown, prompt version hashes, and attached RAGAS / translation / guardrail / HITL scores.
   - In **Audit Assistant**, each answer caption also displays a clickable **`Trace <id>`** link pointing directly to that trace in Langfuse Cloud.

---

### 4.2 Setting Up Prometheus & Grafana (One Command, Zero Manual Config)

Prometheus and Grafana are packaged under the opt-in Compose profile `observability` (mirroring `--profile ollama`), so:
- **`docker compose up -d`** runs the exact **6 core services** required by Spec Section 5.
- **`docker compose --profile observability up -d`** runs the **6 core services + Prometheus + Grafana** on `audit-net` with persistent named volumes (`prometheus_data`, `grafana_data`).

#### Startup Commands
```bash
# Start full core stack + Prometheus + Grafana together:
docker compose --profile observability up --build -d

# Check that all 8 services report healthy:
docker compose --profile observability ps
```

#### Accessing Prometheus (`http://localhost:9090`)
1. Open **http://localhost:9090/targets** — confirm `agent` (`agent:8000/metrics`) and `mock-erp` (`mock-erp:8000/metrics`) both show **State: UP**.
2. Open **http://localhost:9090/alerts** — inspect all 6 pre-loaded SLO alert rules (`InvoiceAuditorTargetDown`, `InvoiceAuditorHighHttp5xxRate`, `InvoiceAuditorHighQueryLatencyP95`, `InvoiceAuditorLLMFailoverSpike`, `InvoiceAuditorLowRAGQuality`, `InvoiceAuditorGuardrailBlockSpike`).
3. Run sample PromQL queries on **http://localhost:9090/graph**:
   - Request rate by service: `sum by (service, status_class) (rate(invoice_auditor_http_requests_total[5m]))`
   - LLM tokens consumed: `sum by (model_served, direction) (invoice_auditor_llm_tokens_total)`
   - RAG cache hit rate: `sum(invoice_auditor_rag_queries_total{cache_hit="true"}) / clamp_min(sum(invoice_auditor_rag_queries_total), 1)`
   - RAGAS reflection mean: `sum by (metric) (invoice_auditor_rag_reflection_score_sum) / clamp_min(sum by (metric) (invoice_auditor_rag_reflection_score_count), 1)`

#### Accessing Grafana (`http://localhost:3000`)
1. Open **[http://localhost:3000](http://localhost:3000)**.
2. On the sign-in screen, enter the credentials from `.env`:
   - **Username:** `GRAFANA_ADMIN_USER` (default: `admin`)
   - **Password:** `GRAFANA_ADMIN_PASSWORD` (default: `admin`)
3. On first login with the default `admin` / `admin` password, Grafana prompts **Update your password** — either set a new password or click **Skip** to go directly to the dashboard.
   - *Note:* Grafana applies `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` only on first initialization of an empty `grafana_data` volume. To reset the password on an existing volume, run:
     ```bash
     docker compose exec grafana grafana cli admin reset-admin-password <new-password>
     ```
   - *Optional local dev (skip login screen):* To allow read-only access without signing in during local demos, set `GF_AUTH_ANONYMOUS_ENABLED: "true"` and `GF_AUTH_ANONYMOUS_ORG_ROLE: "Viewer"` on the `grafana` service in `compose.yaml` (disabled by default so credentials are required).
4. The provisioned **AI Invoice Auditor** observability dashboard opens automatically as your home dashboard (also available under **Dashboards → AI Invoice Auditor**), refreshed every 15 seconds with 5 operational rows:
   - **Row 1:** Core API Targets UP, Invoices Processed, Total LLM Calls, Estimated LLM Spend (USD), RAG Cache Hit Rate, RAI Flags / Blocks.
   - **Row 2:** HTTP Request Rate by Service & Status Class, HTTP Latency (p50 & p95) by Route.
   - **Row 3:** LangGraph Stage Latency (p95), Invoices by Status & Recommendation, HITL Reviewer Decisions.
   - **Row 4:** LLM Calls/Min by Provider & Model (Bedrock vs. Ollama), LLM Tokens Consumed (Input vs. Output), LLM Latency (p95) by Task & Model.
   - **Row 5:** RAGAS Triad Mean Scores (SLO ≥ 0.70), FastMCP & A2A Protocol Calls, RAI Guardrail Checks by Stage & Decision.

#### Stopping Only Prometheus & Grafana (Keeping Core Stack Running)
```bash
docker compose --profile observability stop prometheus grafana
```

#### Full Teardown (Core Stack + Optional Profiles + `audit-net`)
Plain `docker compose down -v` only stops the 6 default (unprofiled) services—if `prometheus`/`grafana` (or `ollama`) are still running, they remain attached to `audit-net` and prevent Docker from removing the network. Include `--profile '*'` for a full teardown:
```bash
# Stop and remove core + all profiled containers and audit-net (keeps named volumes):
docker compose --profile '*' down

# Same as above, plus delete all named volumes (clean reset):
docker compose --profile '*' down -v
```

---

### 4.3 Integrating With External Monitoring Platforms (Datadog / Grafana Cloud / AWS Managed Prometheus)

Because `agent:8000/metrics` and `mock-erp:8000/metrics` expose standard OpenMetrics/Prometheus endpoints and `integrations/observability.py` uses OpenTelemetry-native Langfuse SDK v5:
- **Grafana Cloud / AWS Managed Prometheus / Datadog Agent:** Point your scraper at `http://agent:8000/metrics` and `http://mock-erp:8000/metrics` (no local Prometheus container needed).
- **Self-Hosted Langfuse (Air-Gapped VPC):** Simply set `LANGFUSE_BASE_URL=https://langfuse.internal.company.com` in `.env` with zero code changes.

---

## 5. Catalog of Traces, Scores & Prometheus Metrics

### 5.1 Langfuse Traces & Sessions

| Trace Name | `session_id` | Child Spans & Generations | Attached Online Scores |
|---|---|---|---|
| `invoice.ingest` | `invoice_id` | `node.*` (extract, detect_language, translate, parse, validate, report, human_decision), `guardrail.*`, `mcp.*`, `a2a.client.*`, `a2a.server.*`, `http.mock_erp`, `llm.*` | `translation_confidence`, `audit_recommendation`, `discrepancies_count`, `guardrail_verdict`, `llm_failover_used` |
| `invoice.decision` | `invoice_id` | Resumed LangGraph validation/indexing nodes, `mcp.*`, `embed.search_document` | `hitl_decision`, `hitl_corrections_count` |
| `invoice.revalidate` | `invoice_id` | Fresh validation subgraph, `a2a.*`, `mcp.*`, `http.mock_erp`, `llm.*` | `audit_recommendation`, `discrepancies_count` |
| `audit_assistant.query` | `invoice_id` or `thread_id` | `guardrail.query_input`, `a2a.client.adk-rag-agent`, `mcp.rag.*`, `embed.search_query`, `llm.*`, `guardrail.*` | `rag_faithfulness`, `rag_context_relevance`, `rag_answer_relevancy`, `rag_overall_avg`, `rag_reflection_passed`, `guardrail_verdict`, `llm_failover_used` |
| `invoice.reindex` | `invoice_id` | Indexing subgraph + `embed.search_document` | — |
| `email.ingest` | `account_id` | `guardrail.email_input` + optional qualification LLM | `guardrail_verdict` |

### 5.2 Prometheus Metrics Reference

| Metric Name | Type | Labels | Service |
|---|---|---|---|
| `invoice_auditor_http_requests_total` | Counter | `service`, `method`, `route`, `status_class` | `agent`, `mock-erp` |
| `invoice_auditor_http_request_duration_seconds` | Histogram | `service`, `method`, `route` | `agent`, `mock-erp` |
| `invoice_auditor_invoices_processed_total` | Counter | `status`, `recommendation`, `source_language` | `agent` |
| `invoice_auditor_invoice_stage_duration_seconds` | Histogram | `stage` | `agent` |
| `invoice_auditor_llm_calls_total` | Counter | `task`, `model_served`, `provider`, `outcome`, `failover` | `agent` |
| `invoice_auditor_llm_tokens_total` | Counter | `task`, `model_served`, `direction` | `agent` |
| `invoice_auditor_llm_cost_usd_total` | Counter | `task`, `model_served`, `provider` | `agent` |
| `invoice_auditor_llm_duration_seconds` | Histogram | `task`, `model_served` | `agent` |
| `invoice_auditor_rag_queries_total` | Counter | `route`, `answer_source`, `cache_hit`, `low_confidence` | `agent` |
| `invoice_auditor_rag_reflection_score` | Histogram | `metric` | `agent` |
| `invoice_auditor_protocol_calls_total` | Counter | `protocol`, `target`, `status` | `agent` |
| `invoice_auditor_guardrail_checks_total` | Counter | `stage`, `decision`, `detector` | `agent` |
| `invoice_auditor_hitl_decisions_total` | Counter | `action` | `agent` |
| `invoice_auditor_langfuse_exports_total` | Counter | `kind`, `outcome` | `agent` |

---

## 6. Automated Tests & Verification

- **Unit Test Suite (9 tests):** [tests/unit/test_observability.py](../../tests/unit/test_observability.py) → [tests/unit/test_observability.log](../../tests/unit/test_observability.log)
- **Live Integration Suite (3 tests):** [tests/integration/test_observability_live.py](../../tests/integration/test_observability_live.py) → [tests/integration/test_observability_live.log](../../tests/integration/test_observability_live.log)

```bash
# Run offline unit tests
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_observability.py -v

# Run live integration checks (with stack & --profile observability running)
pytest tests/integration/test_observability_live.py -v
```

### Manual Verification & Copy-Paste `curl` Commands

| URL | Method | Purpose |
|---|---|---|
| `http://localhost:8000/admin/observability-status` | `GET` | Live Langfuse Cloud tracing status (`mode`, `host`, `capture_content`, `sample_rate`) & metrics readiness |
| `http://localhost:8000/metrics` | `GET` | Raw Prometheus metrics exposition for `agent` (HTTP, LLM, tokens/USD, pipelines, MCP/A2A, Guardrails, HITL) |
| `http://localhost:8001/metrics` | `GET` | Raw Prometheus metrics exposition for `mock-erp` |
| `http://localhost:9090/-/healthy` · `/api/v1/targets` · `/api/v1/rules` · `/api/v1/alerts` | `GET` | Prometheus health, active scrape target status, 6 loaded SLO rules & firing alerts *(`--profile observability`)* |
| `http://localhost:3000/api/health` · `http://localhost:3000` | `GET` | Grafana health & auto-provisioned 22-panel AI Invoice Auditor overview dashboard *(`--profile observability`)* |

```bash
# 1. Verify Agent observability status & Prometheus metrics endpoints
curl -s http://localhost:8000/admin/observability-status | python3 -m json.tool
curl -s http://localhost:8000/metrics | grep '^invoice_auditor_' | head -n 25
curl -s http://localhost:8001/metrics | grep -E '^(http_|process_)' | head -n 15

# 2. Verify Prometheus health, scrape targets (agent & mock-erp = up) & 6 SLO alert rules
curl -s http://localhost:9090/-/healthy && echo
curl -s http://localhost:9090/api/v1/targets | python3 -c "import sys,json; print([(t['labels'].get('job'), t['health']) for t in json.load(sys.stdin)['data']['activeTargets']])"
curl -s http://localhost:9090/api/v1/rules | python3 -c "import sys,json; print([r['name'] for g in json.load(sys.stdin)['data']['groups'] for r in g['rules']])"
curl -s http://localhost:9090/api/v1/alerts | python3 -m json.tool

# 3. Verify Grafana API health
curl -s http://localhost:3000/api/health | python3 -m json.tool
```

### Troubleshooting Quick Checks

| Symptom | Likely Cause | Fix |
|---|---|---|
| `/admin/observability-status` shows `mode: "noop_unconfigured"` | `LANGFUSE_PUBLIC_KEY` or `LANGFUSE_SECRET_KEY` is blank in `.env` | Add both keys to `.env` and run `docker compose up -d agent` |
| Traces not appearing in Langfuse Cloud | Wrong regional `LANGFUSE_BASE_URL` (US vs. EU) | Match your project region: `https://us.cloud.langfuse.com` (US) or `https://cloud.langfuse.com` (EU) |
| Prometheus target shows `DOWN` | `METRICS_ENABLED=false` or `agent`/`mock-erp` still starting | Confirm `METRICS_ENABLED=true` and `curl http://localhost:8000/metrics` returns `200` |
| Grafana shows empty panels right after start | No invoices or queries have run since container boot | Upload an invoice or ask a question in Audit Assistant; panels populate within 15s |
| Grafana asks for sign-in or rejects updated `.env` password | Default credentials are `admin` / `admin`; Grafana only seeds the password on an empty `grafana_data` volume | Sign in with `admin` / `admin` (click **Skip** on the first-login password prompt), or reset with `docker compose exec grafana grafana cli admin reset-admin-password <new-password>` |
| `audit-net` still exists after `docker compose down -v` | Profiled containers (`prometheus`, `grafana`, or `ollama`) are still attached to `audit-net` | Run `docker compose --profile '*' down -v` to remove all profiled services and `audit-net` cleanly |
| `langfuse \| Context error: No active span in current context` warning | Langfuse SDK v5 logs this warning if `get_current_trace_id()` or `score_current_trace()` is called when no OpenTelemetry span is active (e.g. before a root `start_trace()` opens or from a standalone score call) | Handled automatically in `integrations/observability.py` via `_has_active_span_for()` (checks `opentelemetry.trace.get_current_span()` before invoking context-dependent SDK helpers) and by recording `guardrail_verdict` inside `record_guardrail_span`'s active span; rebuild `agent` if running an older image |

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Alertmanager Notifications** | Prometheus evaluates 6 SLO alert rules (`alerts.yml`), visible in the Prometheus/Grafana UIs without outbound paging. | Add an optional Alertmanager receiver (Slack, Microsoft Teams, Email, or PagerDuty webhook) for firing SLO alerts. |
| **Langfuse Dataset Evaluation Runs** | Online RAGAS, translation, guardrail, and HITL scores stream to Langfuse per live trace. | Add a small script to run offline golden-invoice benchmarks against Langfuse Datasets so prompt/model changes can be compared side by side. |
| **Unified OTel Collector Pipeline** | Langfuse receives traces over OTel while Prometheus scrapes `/metrics` separately. | Route traces, metrics, and structured logs through an OpenTelemetry Collector for vendor-neutral routing (Datadog, Tempo, Loki, or Langfuse). |
| **Kubernetes Prometheus Integration** | Prometheus & Grafana run via Docker Compose `--profile observability` only. | Ship optional Helm `ServiceMonitor` and `PrometheusRule` templates so cluster Prometheus automatically scrapes `agent` and `mock-erp`. |
