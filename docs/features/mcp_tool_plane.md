# FastMCP Tool, Prompt & Resource Plane Guide (Streamable HTTP)

> **Audience:** Written for everyone—non-technical reviewers, viva evaluators, finance/security stakeholders, operations engineers, and developers. This guide explains **Model Context Protocol (MCP)** in plain English and documents every **Host**, **Client** (both LangGraph `integrations/mcp_client.py` and Google ADK `McpToolset` via A2A), **Server**, **Agent Role**, **Tool (all 29)**, **RBAC-Guarded Resource (all 4)**, **Dynamic Prompt & Persona (all 22)**, **Security Policy**, **Log Stream**, and **Automated Test** implemented in `agent:v2.3.1`.

---

## 1. What Is MCP and How Does It Fit Into AI Invoice Auditor? (in Plain English)

Before MCP, every AI workflow node had to import internal Python modules directly (file readers, OCR engines, ERP HTTP clients, PostgreSQL repositories, Qdrant search, Redis caches, and prompt templates). That worked inside a single app, but tightly coupled every agent to internal code and gave every agent the same unrestricted access.

**Model Context Protocol (MCP)** introduces a clean, universal **USB-C standard** between AI agents and the capabilities they use:

| MCP Concept | Plain-English Analogy | Concrete Implementation in This Project |
|---|---|---|
| **MCP Host** | The **building** that runs the application and hosts the MCP servers & workflows | The **`agent` container** (`agent:v2.3.1`, FastAPI on port `8000`) running `main.py` + `mcp_servers/gateway.py` (alongside the A2A Protocol v1.0+ gateway) |
| **MCP Client** | The **universal adapter plug** an agent uses to discover and invoke capabilities | **`integrations/mcp_client.py`** (LangGraph callers via FastMCP `StreamableHttpTransport`) **AND** **`a2a_servers/adk/mcp_bridge.py`** (Google ADK `McpToolset` over `StreamableHTTPConnectionParams` for `adk-validation-agent` and `adk-rag-agent`) — plus any external MCP client (e.g. MCP Inspector) |
| **MCP Servers** | **Three specialized service counters**, each owning one business domain | **`mcp-document`** (`/mcp/v1/document`), **`mcp-validation`** (`/mcp/v1/validation`), and **`mcp-rag`** (`/mcp/v1/rag`) built with **FastMCP (`4.2.9`)** + **MCP SDK (`2.3.0`)** |
| **MCP Tools** | **Typed actions** agents can discover (`tools/list`) and run (`tools/call`) | **29 JSON-safe Pydantic v2 tools** (all 11 core spec-named tools + 18 supporting & email-monitoring tools) |
| **MCP Resources** | **Read-only reference binders** any authorized client can inspect (`resources/list`, `resources/read`) | **4 RBAC-guarded JSON resources** (`config:read` / `audit:read`) exposing live `rules.yaml`, `pipeline.yaml`, invoice details, and versioned audit reports, consumed internally via `integrations/mcp_client.py` |
| **MCP Prompts** | **Standardized job descriptions & fill-in-the-blank forms** (`prompts/list`, `prompts/get`) | **22 versioned prompts**: all **11 YAML agent personas** (`persona://*`) and all **11 dynamic Jinja2 templates** (`template://*`), rendered live from `config/personas/*.yaml` and `prompts/*.md` |
| **Transport** | **The communication wire** between clients and servers | **100% Streamable HTTP** (`/mcp/v1/{domain}`, stateless JSON-RPC over HTTP POST — zero in-process bypass, zero 307 redirects) |

### Key Architectural Guarantees
1. **Zero New Docker Images or Containers:** All 3 FastMCP servers mount directly onto the existing `agent` FastAPI app (`agent:v2.3.1`), preserving the exact **6 Docker Compose services / 6 images** (`postgres`, `qdrant`, `redis`, `mock-erp`, `agent`, `streamlit-ui`) and keeping `agent:v2.3.1` well under the `1.5 GB` cap (`~1.3 GB` total with both FastMCP and A2A/Google ADK).
2. **Least-Privilege Security (Per-Agent Allowlists — Shared Across LangGraph & Google ADK):** Every agent identifies itself via `X-Agent-Role` (and `X-Caller-Framework`: `langgraph` or `google-adk`). `AuditMCPMiddleware` hides unauthorized tools during `tools/list` and blocks unauthorized calls during `tools/call` with `ScopeAuthorizationError`. For example, the Extractor Agent can only read documents, and Google ADK's `adk_validation_agent` sees only the 5 read/validate/build tools on `mcp-validation` (zero DB writes), while `adk_rag_agent` sees only the 9 read-only/cache tools on `mcp-rag` (zero Qdrant writes). See [A2A Protocol v1.0+ & Hybrid Architecture](a2a_protocol.md) for the full ADK ↔ MCP bridge walkthrough.
3. **Strict Data & Service Boundaries Preserved:**
   - ERP master data is **only** queried over HTTP (`http://mock-erp:8000`) — never direct `erp.*` SQL.
   - Read-only SQL/RAG queries execute strictly as `audit_reader` inside `SET TRANSACTION READ ONLY` with a 2-layer SQL Guard.
   - Binary files stay on `/data` and `/outputs/reports` (referenced by path, validated by a path-confinement guard—never sent as base64 over JSON).
   - Raw 1024-dimensional embedding arrays stay strictly inside `rag.index_invoice`—never serialized over HTTP.
4. **Zero Regressions:** LangGraph's `PostgresSaver` checkpointing, 3-cycle Human-in-the-Loop `interrupt()`/`Command(resume=...)` pause-and-resume, two-layer Redis caching, and Streamlit UI work seamlessly on top of MCP.

---

## 2. End-to-End MCP Architecture Diagram

```mermaid
flowchart TB
    subgraph HOST["MCP Host — agent:v2.3.1 (FastAPI :8000 · Zero New Docker Images)"]
        subgraph CALLERS["LangGraph Agents & Subsystems (Callers)"]
            MON["FolderMonitor & Ingestion Agents\n(monitor, extractor, language, translation, parsing, ingestion)"]
            VALA["Validation & HITL Agents\n(validation_prep, data_val, business_val, reporting, hitl)"]
            RAGA["Indexing, Query & Admin Agents\n(indexing, cache, router, sql, retrieval, augment, gen, reflect, admin)"]
            PR["config/prompts.py\npersona() & render()"]
        end

        CLIENT["MCP Client Facade — integrations/mcp_client.py\n• StreamableHttpTransport ONLY (no in-process bypass)\n• Headers: X-Agent-Role, X-Invoice-ID, X-Request-ID, X-Thread-ID,\n  X-Caller-Framework, W3C traceparent\n• Timeout tiers (10s/15s/65s/120s) · Idempotent retries · Discovery cache"]

        subgraph GW["FastMCP ASGI Gateway — mcp_servers/gateway.py (/mcp/v1 · Zero 307 Redirects)"]
            MW["AuditMCPMiddleware (attached to all 3 servers)\n• Dynamic tools/list role filtering & tools/call scope checks\n• prompts/get & tools/call audit logs -> logs/mcp/\n• Typed error mapping (no raw traces/secrets) · LangFuse span hook"]

            S1["Server 1: mcp-document\n/mcp/v1/document\n• 9 Tools (doc.*)\n• 4 Prompts (2 personas + 2 dynamic templates)"]
            S2["Server 2: mcp-validation\n/mcp/v1/validation\n• 7 Tools (val.*)\n• 4 Resources (audit://config/*, audit://invoices/*)\n• 6 Prompts (3 personas + 3 dynamic templates)"]
            S3["Server 3: mcp-rag\n/mcp/v1/rag\n• 10 Tools (rag.*)\n• 12 Prompts (6 personas + 6 dynamic templates)"]
        end
    end

    EXT["External & Google ADK MCP Clients (audit-net / Host)\nGoogle ADK McpToolset (adk_validation_agent, adk_rag_agent) · MCP Inspector\nhttp://agent:8000/mcp/v1/{document,validation,rag}"]

    subgraph INFRA["Existing Data & AI Infrastructure (Unchanged Boundaries)"]
        FS["Mounted Volumes\n/data, /outputs/reports\n/app/config:ro, /app/prompts:ro"]
        ERP["mock-erp:8000\n(ERP HTTP Boundary Only)"]
        PG[("postgres:5432\naudit + agent\n(agent_app & audit_reader)")]
        QD[("qdrant:6333\ninvoices hybrid RRF")]
        RD[("redis:6379\n2-layer cache")]
        BR["AWS Bedrock / Ollama\n(via LiteLLM Router)"]
    end

    MON & VALA & RAGA & PR --> CLIENT
    CLIENT -->|"Streamable HTTP POST\nhttp://127.0.0.1:8000/mcp/v1/*"| MW
    EXT -->|"Streamable HTTP POST\nhttp://agent:8000/mcp/v1/*"| MW
    MW --> S1 & S2 & S3
    S1 --> FS & PG & BR
    S2 --> ERP & PG & FS & RD & BR
    S3 --> QD & PG & RD & BR & FS
```

---

## 3. Where Everything Lives in the Project

```text
.
├── mcp_servers/
│   ├── __init__.py                   # Package docstring & overview
│   ├── gateway.py                    # Zero-redirect ASGI dispatcher (/mcp/v1/{document,validation,rag}),
│   │                                 #   composed mcp_lifespan(), check_mcp_ready(), standalone ASGI `app`
│   ├── document_server.py            # Server 1: FastMCP("mcp-document") — 9 doc.* tools + 4 dynamic prompts
│   ├── validation_server.py          # Server 2: FastMCP("mcp-validation") — 7 val.* tools + 4 resources + 6 dynamic prompts
│   ├── rag_server.py                 # Server 3: FastMCP("mcp-rag") — 10 rag.* tools + 12 dynamic prompts
│   └── common/
│       ├── __init__.py               # Public exports for middleware, scopes, and typed error/DTO helpers
│       ├── middleware.py             # AuditMCPMiddleware, TOOL_SCOPES (26), ROLE_SCOPES (20+), correlation, LangFuse hook
│       └── schemas.py                # Strict Pydantic v2 DTOs, ensure_confined_path(), typed error wire codec
├── integrations/
│   ├── mcp_client.py                 # Streamable HTTP MCP client facade (call_tool, discover_tools, get_prompt, list_prompts)
│   └── log_collector.py              # Mirrors mcp.audit / event=mcp_* logs into logs/mcp/<YYYY-MM-DD_HH-MM-SS>.log
├── config/
│   ├── config.py                     # MCP_ENABLED, MCP_FALLBACK_LOCAL, MCP_*_URL, timeout & retry settings
│   ├── prompts.py                    # Routes persona() & render() to owning MCP server over Streamable HTTP
│   ├── logging.json                  # Keeps mcp.audit at INFO; quiets httpx2/httpcore2/fastmcp transport noise
│   └── personas/*.yaml               # Source of truth for all 11 MCP persona prompts (persona://*)
├── prompts/*.md                      # Source of truth for all 11 dynamic MCP prompt templates (template://*)
├── workflows/
│   ├── ingestion/nodes.py            # Calls mcp-document tools over Streamable HTTP
│   ├── validation/nodes.py           # Calls mcp-validation tools over Streamable HTTP (HITL interrupt() untouched)
│   ├── indexing/nodes.py             # Calls rag.index_invoice atomically over Streamable HTTP
│   └── query/nodes.py                # Calls mcp-rag tools over Streamable HTTP
├── core_agents/watcher.py                 # Calls doc.scan_incoming & doc.archive_file over Streamable HTTP
├── api/routes/
│   ├── health.py                     # Includes `mcp: true` in GET /health when MCP_ENABLED=true
│   └── routes.py                     # GET /admin/index-stats delegates to rag.get_index_stats
├── main.py                           # Mounts /mcp/v1/* via mount_mcp_servers(app) & composes mcp_lifespan()
├── logs/mcp/.gitkeep                 # Dedicated real-time MCP audit log folder
└── tests/
    ├── conftest.py                   # Session-scoped ephemeral Uvicorn MCP gateway for Streamable HTTP unit tests
    ├── unit/test_mcp_servers.py      # 9 comprehensive Streamable HTTP unit tests (tools, prompts, scopes, fallback)
    └── integration/test_mcp_live.py  # 5 live container Streamable HTTP integration tests against agent:8000
```

---

## 4. MCP Host & Gateway Architecture (`main.py` & `mcp_servers/gateway.py`)

### How the MCP Host Runs Inside `agent:v2.3.1`
1. **ASGI Mounting (`mount_mcp_servers(app)`):**
   - Registers `_MCPDomainDispatcher` at `/mcp/v1` on the main FastAPI app (`main.py`).
   - Each FastMCP server builds a stateless Streamable HTTP ASGI sub-app via `server.http_app(path="/", stateless_http=True)`.
   - `_MCPDomainDispatcher` strips the `/mcp/v1` prefix (handling Starlette's `root_path`) and routes `/mcp/v1/document`, `/mcp/v1/validation`, and `/mcp/v1/rag` directly to their respective FastMCP sub-app with `path="/"` — guaranteeing **`200 OK` with zero `307 Temporary Redirect`** whether a client calls `/mcp/v1/rag` or `/mcp/v1/rag/`.
   - Unknown domain paths (e.g., `/mcp/v1/unknown`) return a clean `404` JSON payload listing all valid `available_endpoints`.
2. **Composed Lifespan (`mcp_lifespan()`):**
   - `main.py`'s FastAPI `lifespan` wraps server startup inside `async with mcp_lifespan():`, entering all 3 FastMCP `StreamableHTTPSessionManager` lifespans via `AsyncExitStack` and shutting them down cleanly on `SIGTERM`.
   - `FolderMonitor` starts inside `mcp_lifespan()` with a 0.5-second initial grace window (`interval >= 1.0`) so Uvicorn finishes binding port `8000` before the first background `doc.scan_incoming` HTTP request.
3. **Health Check Integration:**
   - `api/routes/health.py → check_dependencies()` calls `gateway.check_mcp_ready()` when `MCP_ENABLED=true`, verifying all 3 domain servers and ASGI apps are registered and reporting `"mcp": true` in `GET /health`.
4. **Zero-New-Image Horizontal Scale-Out Option:**
   - `mcp_servers/gateway.py` also exposes a standalone ASGI `app` (`uvicorn mcp_servers.gateway:app --port 8010`). If a production deployment ever wants dedicated MCP pods separate from the LangGraph orchestrator, it can run replicas from the **exact same `agent:v2.3.1` image** and simply point `MCP_DOCUMENT_URL`, `MCP_VALIDATION_URL`, and `MCP_RAG_URL` to those pods—with zero code or Dockerfile changes.

---

## 5. MCP Client Architecture (`integrations/mcp_client.py`)

Every LangGraph workflow node, `FolderMonitor`, `config/prompts.py`, and `/admin/index-stats` communicates with the MCP servers exclusively through `integrations/mcp_client.py`:

| Capability | Implementation Detail |
|---|---|
| **Transport** | **100% Streamable HTTP** via FastMCP `StreamableHttpTransport(url=..., headers=...)`. No in-process transport bypass exists. |
| **Sync-to-Async Bridge** | `_BackgroundLoop` runs a dedicated daemon `asyncio` event loop thread so synchronous LangGraph nodes, FastAPI threadpool handlers, and `FolderMonitor` worker threads execute async Streamable HTTP calls safely without nested event-loop conflicts. |
| **Public API** | Sync & async pairs: `call_tool` / `acall_tool`, `discover_tools` / `adiscover_tools`, `get_prompt` / `aget_prompt`, `list_prompts` / `alist_prompts`, `list_resources` / `alist_resources`, `list_resource_templates` / `alist_resource_templates`, `read_resource` / `aread_resource`, `read_json_resource` / `aread_json_resource`. |
| **Correlation Headers** | Every HTTP request sends `X-Agent-Role`, `X-Request-ID`, `X-Caller-Framework` (`langgraph` or `google-adk`), W3C `traceparent`, and optional `X-Invoice-ID` + `X-Thread-ID`. |
| **Per-Tool Timeout Tiers** | **Fast (`10s`):** scan, metadata, archive, language detect, index stats, cache lookup/store, persistence.<br>**ERP (`15s`):** corrections overlay + PO lookup, ERP record lookup.<br>**LLM (`65s`):** translation, parsing, data/business validation, report build, router, SQL gen/run, retrieval, rerank, synthesis, RAGAS evaluation.<br>**Heavy (`120s`):** checksum/dedup, PDF/DOCX/PNG OCR extraction, full atomic Qdrant indexing. |
| **Idempotency & Retries** | Automatic exponential backoff (`0.25s`, `0.5s`, ..., capped at `2.0s`, up to `MCP_MAX_RETRIES=2`) **only** on transient HTTP/network transport errors (`502/503/504`, `ConnectError`, `TimeoutError`) and **only** for idempotent tools & prompts. Non-idempotent versioned writes (`val.persist_report_and_invalidate`) **never** auto-retry. |
| **Tool Discovery Cache** | Caches `tools/list` results per `(server, agent_role, url)` in a thread-safe dictionary (`clear_discovery_cache()` available for tests/rotations). |
| **Zero-Regression Fallback** | If `MCP_ENABLED=false`, invokes registered local Python handlers directly (still enforcing role-scope authorization!). If `MCP_ENABLED=true` and `MCP_FALLBACK_LOCAL=true`, falls back locally **only** on transient transport outages—never swallowing domain errors (`ErpUnavailableError`, `UnsafeSQLError`, `ScopeAuthorizationError`, `ToolValidationError`, `DuplicateInvoiceError`, `ExtractionError`). |

### How Nested Tool → Prompt Calls Work Without Deadlocks
Because FastAPI sync endpoints and FastMCP sync `@mcp.tool` handlers run in worker threads while `@mcp.prompt` handlers are lightweight `async def` coroutines running directly on Uvicorn's non-blocking event loop:

```mermaid
sequenceDiagram
    participant API as FastAPI Threadpool (POST /query)
    participant LG as LangGraph Node (generate_sql)
    participant CLI as mcp_client (Streamable HTTP)
    participant UV as Uvicorn Event Loop (/mcp/v1/rag)
    participant TOOL as @mcp.tool rag.generate_and_run_sql (Worker Thread)
    participant PRM as @mcp.prompt template://sql_generation (Async)

    API->>LG: Invoke Query Subgraph
    LG->>CLI: call_tool("rag", "rag.generate_and_run_sql", role="sql_agent")
    CLI->>UV: POST /mcp/v1/rag (tools/call + X-Agent-Role: sql_agent)
    UV->>TOOL: Run sync tool in worker thread
    TOOL->>CLI: prompts.render("sql_generation", schema=..., max_rows=50, ...)
    CLI->>UV: POST /mcp/v1/rag (prompts/get template://sql_generation)
    UV->>PRM: Render prompts/sql_generation.md with dynamic context (<3ms)
    PRM-->>CLI: Rendered SQL prompt text
    TOOL->>CLI: prompts.persona("sql_analyst")
    CLI->>UV: POST /mcp/v1/rag (prompts/get persona://sql_analyst)
    UV-->>CLI: System persona text
    TOOL-->>UV: Generate & return SQL JSON DTO
    UV-->>CLI: Streamable HTTP 200 OK
    CLI-->>LG: {"sql": "SELECT ...", "rows": []}
```

---

## 6. Complete Agent Role & Least-Privilege Scope Matrix (`ROLE_SCOPES`)

Every caller is restricted to the minimum set of scopes required for its job. Both `integrations/mcp_client.py` (client-side defense-in-depth) and `AuditMCPMiddleware` (server-side enforcement on `X-Agent-Role`) enforce these exact rules:

| Agent Role (`X-Agent-Role`) | Calling Module / Node | Allowed Scopes | Visible / Permitted Tools | Explicitly Blocked From |
|---|---|---|---|---|
| `monitor_agent` | `core_agents/watcher.py`, `ingestion/nodes.py` (`compute_checksum`, `attach_metadata`, `check_duplicate`, `record_duplicate`, `archive_file`, `handle_failure`) | `doc:read`, `doc:write`, `audit:write` | `doc.scan_incoming`, `doc.compute_checksum_and_dedup`, `doc.attach_email_metadata`, `doc.archive_file`, `doc.extract_invoice_text`, `doc.detect_language`, `doc.persist_ingested_invoice` | LLM translation/parsing, ERP, reporting, Qdrant, SQL |
| `extractor_agent` | `ingestion/nodes.py` (`extract_pdf/docx/image/text`) | `doc:read` | `doc.scan_incoming`, `doc.attach_email_metadata`, `doc.extract_invoice_text`, `doc.detect_language` | File writes (`doc.archive_file`), DB writes, ERP, Qdrant, LLM |
| `language_agent` | `ingestion/nodes.py` (`detect_language`) | `doc:read` | `doc.scan_incoming`, `doc.attach_email_metadata`, `doc.extract_invoice_text`, `doc.detect_language` | Any writes, translation, ERP, Qdrant |
| `translation_agent` | `ingestion/nodes.py` (`translate`) | `llm:translate` | `doc.translate_to_english` | File reads/writes, DB, ERP, Qdrant |
| `parsing_agent` | `ingestion/nodes.py` (`parse_structured`) | `llm:reason` | `doc.parse_invoice_fields` | File reads/writes, DB, ERP, Qdrant |
| `ingestion_agent` | `ingestion/nodes.py` (`persist_ingestion`) | `audit:write` | `doc.persist_ingested_invoice` | File moves, ERP, Qdrant, validation |
| `validation_prep_agent` | `validation/nodes.py` (`prepare_validation`) | `audit:read`, `erp:read` | `val.apply_human_corrections`, `val.lookup_erp_records` | Any DB writes, reporting, Qdrant |
| `data_validation_agent` | `validation/nodes.py` (`data_validation`) | `val:run`, `llm:fast` | `val.check_invoice_data`, `rag.contextualize_and_route` | ERP lookups, DB writes, report writes, Qdrant |
| `business_validation_agent` | `validation/nodes.py` (`business_validation`) | `erp:read`, `llm:fast` | `val.lookup_erp_records`, `val.validate_against_erp` *(on `mcp-validation`)* | Any `audit.*` writes, `erp.*` SQL, Qdrant |
| `reporting_agent` | `validation/nodes.py` (`generate_report`) | `report:write`, `llm:fast`, `audit:write`, `cache:write` | `val.decide_and_build_report`, `val.persist_report_and_invalidate`, `val.record_human_decision` | ERP lookups, file extraction, Qdrant indexing |
| `hitl_agent` | `validation/nodes.py` (`record_feedback`, `finalize`) | `audit:write`, `cache:write` | `val.persist_report_and_invalidate`, `val.record_human_decision` | Report rendering, ERP lookups, Qdrant |
| `indexing_agent` | `indexing/nodes.py` (`index_invoice`, `build_documents`) | `rag:write`, `audit:read`, `cache:write` | `rag.index_invoice`, `rag.cache_store` | Audit writes, ERP, document extraction |
| `admin_agent` | `api/routes/routes.py` (`/admin/index-stats`) | `rag:read`, `rag:write`, `audit:read`, `cache:write` | `rag.index_invoice`, `rag.get_index_stats`, `rag.rerank_and_augment`, `rag.cache_store` | Audit writes, ERP, document extraction |
| `query_cache_agent` | `query/nodes.py` (`check_cache`, `cache_answer`) | `cache:read`, `cache:write` | `rag.cache_lookup`, `rag.cache_store` | DB writes, SQL, Qdrant, LLM |
| `query_router_agent` | `query/nodes.py` (`prepare_query`, `route_query`) | `llm:fast` | `rag.contextualize_and_route` | DB, Qdrant, ERP, writes |
| `sql_agent` | `query/nodes.py` (`generate_sql`, `execute_sql`) | `sql:read`, `llm:reason` | `rag.generate_and_run_sql` | Any DB writes, ERP, Qdrant |
| `retrieval_agent` | `query/nodes.py` (`retrieve`) | `rag:read`, `sql:read` | `rag.get_index_stats`, `rag.retrieve_chunks`, `rag.rerank_and_augment` | Any writes, LLM generation |
| `augmentation_agent` | `query/nodes.py` (`augment`) | `rag:read` | `rag.get_index_stats`, `rag.rerank_and_augment` | Any writes, SQL, LLM generation |
| `generation_agent` | `query/nodes.py` (`generate`, `answer_from_sql`) | `llm:rag`, `cache:read` | `rag.cache_lookup`, `rag.synthesize_answer` | Any writes, Qdrant indexing, ERP |
| `reflection_agent` | `query/nodes.py` (`reflect`, `rewrite_query`) | `llm:eval` | `rag.evaluate_and_rewrite` | Any writes, DB, Qdrant |
| `rag_agent` / `adk_rag_agent` | Combined Query / Future ADK RAG specialist | `rag:read`, `sql:read`, `cache:read/write`, `llm:rag/fast/reason/eval` | All 9 read/query tools on `mcp-rag` | **Zero** write access to `audit.*` or `rag.index_invoice` |
| `adk_validation_agent` | Future ADK Validation specialist | `audit:read`, `val:run`, `erp:read`, `llm:fast`, `report:write` | Read/validate/build tools on `mcp-validation` | Direct Postgres audit persistence (`val.persist_*`, `val.record_*`) |
| *(Anonymous — no header)* | External MCP Inspector / generic discovery | Read-only safe subset (`ANONYMOUS_READONLY_SCOPES`) | Read-only tools only | **All write tools blocked** (`doc.archive_file`, `doc.persist_*`, `val.persist_*`, `val.record_*`, `rag.index_invoice`) |
| *(Unknown explicit role)* | Any unrecognized `X-Agent-Role` value | `∅` (empty set) | **0 tools** (`tools/list` returns `[]`; every `tools/call` denied) | Everything |

---

## 7. Complete Catalog of All 26 MCP Tools

### 7.1 Server 1: `mcp-document` (`POST /mcp/v1/document` — 9 Tools)

| Spec Tool Name | MCP Tool Name (`v1`) | Calling Role | Backing Modules | Required Scopes | Timeout Tier | Idempotent? | Inputs → Outputs (JSON-Safe Pydantic v2 DTOs) |
|---|---|---|---|---|---|---|---|
| **Invoice-Watcher Tool** | `doc.scan_incoming` | `monitor_agent` | `core_agents/watcher.py` | `doc:read` | Fast (`10s`) | Yes | `{}` → `{stable_files: [{path, name, ext, size_bytes, mtime}]}` *(metadata `.json` sorted first; ignores hidden/temp files)* |
| **Invoice-Watcher Tool** | `doc.compute_checksum_and_dedup` | `monitor_agent` | `core_agents/files.py`, `integrations/repositories.py` | `doc:read`, `audit:write` | Heavy (`120s`) | Yes | `{file_path, file_name?, checksum?, record_event?, check_duplicate?}` → `{file_name, ext, file_type, checksum, size_bytes, is_duplicate, duplicate_of}` *(path-confined; BLAKE3)* |
| **Invoice-Watcher Tool** | `doc.attach_email_metadata` | `monitor_agent` | `core_agents/metadata.py` | `doc:read` | Fast (`10s`) | Yes | `{file_name}` → `{email_metadata: EmailMetadata \| null}` |
| **Invoice-Watcher Tool** | `doc.archive_file` | `monitor_agent` | `core_agents/files.py`, `integrations/repositories.py` | `doc:write`, `audit:write` | Fast (`10s`) | Yes | `{file_path, target: "processed"\|"failed"\|"duplicates"\|"metadata", tag?, invoice_id?, update_invoice_path?, record_duplicate_event?, duplicate_of?, checksum?, file_name?}` → `{new_path}` *(path-confined; collision-safe atomic move)* |
| **Data Harvester Tool** | `doc.extract_invoice_text` | `extractor_agent` | `core_agents/extraction.py` (`pdfplumber`, `pytesseract`, `python-docx`, `PIL`) | `doc:read` | Heavy (`120s`) | Yes | `{file_path, file_type: "pdf"\|"docx"\|"png"\|"txt"}` → `{text, method, ocr_confidence, page_count}` *(path-confined)* |
| **Lang-Bridge Tool** | `doc.detect_language` | `language_agent` | `core_agents/language.py` (`langdetect`) | `doc:read` | Fast (`10s`) | Yes | `{text, metadata_hint?}` → `{source_language, language_confidence}` |
| **Lang-Bridge Tool** | `doc.translate_to_english` | `translation_agent` | `core_agents/translation.py`, `integrations/llm.py` | `llm:translate` | LLM (`65s`) | Yes | `{text, source_language}` → `{translated_text, confidence, model}` *(uses `persona://translator` + `template://translation` via MCP)* |
| *(Structuring Tool)* | `doc.parse_invoice_fields` | `parsing_agent` | `core_agents/parsing.py`, `core_agents/coerce.py`, `integrations/llm.py` | `llm:reason` | LLM (`65s`) | Yes | `{english_text, email_metadata?}` → `{extracted: ExtractedInvoice}` *(uses `persona://invoice_parser` + `template://invoice_parsing` via MCP)* |
| *(Persistence Tool)* | `doc.persist_ingested_invoice` | `ingestion_agent` | `integrations/repositories.py` | `audit:write` | Fast (`10s`) | Yes (by `invoice_id`) | `{invoice_id, file, extracted, graph_thread_id?, email_metadata?, raw_text?, ...}` → `{status: "extracted"\|"duplicate", duplicate_of?}` |

### 7.2 Server 2: `mcp-validation` (`POST /mcp/v1/validation` — 7 Tools)

| Spec Tool Name | MCP Tool Name (`v1`) | Calling Role | Backing Modules | Required Scopes | Timeout Tier | Idempotent? | Inputs → Outputs (JSON-Safe Pydantic v2 DTOs) |
|---|---|---|---|---|---|---|---|
| *(Corrections Tool)* | `val.apply_human_corrections` | `validation_prep_agent` | `config/corrections.py`, `integrations/repositories.py`, `core_agents/business_validation.py`, `integrations/erp_client.py` | `audit:read`, `erp:read` | ERP (`15s`) | Yes | `{invoice_id, extracted, enrich_from_erp?: true}` → `{effective, corrections}` *(never mutates original `extracted`)* |
| **DataCompletenessChecker Tool** | `val.check_invoice_data` | `data_validation_agent` | `core_agents/data_validation.py`, `core_agents/validation_llm.py`, `config/rules.py` | `val:run`, `llm:fast` | LLM (`65s`) | Yes | `{effective, ocr_confidence?, english_text?}` → `{discrepancies: list[Discrepancy]}` *(deterministic Layer 1 + fail-soft Layer 2 LLM via `template://data_validation`)* |
| **Business Validation Tool** | `val.lookup_erp_records` | `business_validation_agent` | `integrations/erp_client.py` | `erp:read` | ERP (`15s`) | Yes | `{po_number?, vendor_id?, sku_codes: list[str]}` → `{po, vendor, skus}` *(strictly `GET http://mock-erp:8000/...` HTTP boundary!)* |
| **Business Validation Tool** | `val.validate_against_erp` | `business_validation_agent` | `core_agents/business_validation.py`, `integrations/erp_client.py`, `core_agents/validation_llm.py` | `erp:read`, `llm:fast` | LLM (`65s`) | Yes | `{effective}` → `{discrepancies, erp_snapshot, enriched_effective}` *(raises typed `ErpUnavailableError` on ERP outage)* |
| **Insight Reporter Tool** | `val.decide_and_build_report` | `reporting_agent` | `core_agents/reporting.py`, `core_agents/report_pdf.py` | `report:write`, `llm:fast` | LLM (`65s`) | Yes (per version) | `{invoice_id, effective, discrepancies, erp_snapshot?, extraction_meta?, version?, review_cycle?}` → `{version, recommendation, reasons, summary, json_path, html_path, report}` |
| **Insight Reporter Tool** | `val.persist_report_and_invalidate` | `reporting_agent` | `integrations/repositories.py`, `integrations/cache.py` | `audit:write`, `cache:write` | Fast (`10s`) | **No** *(never auto-retried)* | `{invoice_id, version, recommendation, report, json_path, html_path, review_cycle?, reasons?, summary?, discrepancies?, derived_vendor_id?}` → `{report_id, status: "awaiting_review"}` *(confines report paths to `REPORTS_DIR`)* |
| *(HITL Audit Tool)* | `val.record_human_decision` | `hitl_agent` | `integrations/repositories.py`, `integrations/cache.py` | `audit:write`, `cache:write` | Fast (`10s`) | Yes (by `decision_id`) | `{decision_id, invoice_id, action, reviewer, report_id?, review_cycle?, comment?, corrections?, effective?, finalize?, final_decision?, final_decision_reason?}` → `{status, final_decision?, final_decision_reason?}` |

### 7.3 Server 3: `mcp-rag` (`POST /mcp/v1/rag` — 10 Tools)

| Spec Tool Name | MCP Tool Name (`v1`) | Calling Role | Backing Modules | Required Scopes | Timeout Tier | Idempotent? | Inputs → Outputs (JSON-Safe Pydantic v2 DTOs) |
|---|---|---|---|---|---|---|---|
| **Vector-Indexer Tool** | `rag.index_invoice` | `indexing_agent` | `repositories.py`, `chunking.py`, `llm.py`, `vector_store.py`, `cache.py` | `rag:write`, `audit:read`, `cache:write` | Heavy (`120s`) | Yes (`uuid5` delete+upsert) | `{invoice_id, update_status?: true}` → `{index_status: "indexed", indexed_points}` *(1024-d embeddings kept strictly internal!)* |
| **Vector-Indexer Tool** | `rag.get_index_stats` | `admin_agent` / `rag_agent` | `integrations/vector_store.py` | `rag:read` | Fast (`10s`) | Yes | `{invoice_id?}` → `{collection, points}` |
| *(Query Cache Tool)* | `rag.cache_lookup` | `query_cache_agent` | `integrations/cache.py` | `cache:read` | Fast (`10s`) | Yes | `{question?, invoice_id?, vendor?, model?, cache_key?}` → `{cache_key, hit, payload?}` |
| *(Query Cache Tool)* | `rag.cache_store` | `query_cache_agent` | `integrations/cache.py` | `cache:write` | Fast (`10s`) | Yes | `{cache_key?, payload?, ttl_seconds?, rag_prompt?, llm_answer?}` → `{stored}` *(writes both `rag:answer:*` and `llm:{sha256(prompt)}`)* |
| *(Query Router & Contextualizer)* | `rag.contextualize_and_route` | `query_router_agent` | `core_agents/rag_agents/rag.py` | `llm:fast` | LLM (`65s`) | Yes | `{question, chat_history?, invoice_id?, contextualize_only?, route_only?}` → `{standalone_question, was_contextualized, default_reply?, route, route_reason}` |
| *(Guarded SQL Tool)* | `rag.generate_and_run_sql` | `sql_agent` | `core_agents/rag_agents/sql_tool.py`, `integrations/pool.py` (`audit_reader`) | `sql:read`, `llm:reason` | LLM (`65s`) | Yes | `{question?, invoice_id?, max_rows?, sql?, mode?: "both"\|"generate"\|"execute"}` → `{sql, rows, error?}` *(2-layer SQL Guard; raises typed `UnsafeSQLError`)* |
| **Semantic-Retriever Tool** | `rag.retrieve_chunks` | `retrieval_agent` | `core_agents/rag_agents/rag.py`, `integrations/vector_store.py`, `sql_tool.py` | `rag:read`, `sql:read` | LLM (`65s`) | Yes | `{query, question?, invoice_id?, vendor?, source_type?, language?, top_k?, include_sql_context?: true}` → `{chunks: list[RetrievedChunk], sql_context?}` |
| **Chunk-Ranker Tool** | `rag.rerank_and_augment` | `augmentation_agent` | `core_agents/rag_agents/rag.py`, `litellm.rerank` | `rag:read` | LLM (`65s`) | Yes | `{question, chunks, sql_context?, top_n?}` → `{context, citations, context_chunks}` *(dedup, optional cross-encoder rerank, diversity cap)* |
| **Response-Synthesizer Tool** | `rag.synthesize_answer` | `generation_agent` | `core_agents/rag_agents/rag.py`, `integrations/cache.py`, `integrations/llm.py` | `llm:rag`, `cache:read` | LLM (`65s`) | Yes | `{mode: "rag"\|"sql", question, context?, sql?, sql_rows?, chat_context?, attempt?, max_rows?}` → `{answer, answer_source, rag_prompt?, llm_cache_hit}` |
| **RAG-Evaluator Tool** | `rag.evaluate_and_rewrite` | `reflection_agent` | `core_agents/rag_agents/rag.py`, `core_agents/rag_agents/ragas_adapter.py` | `llm:eval` | LLM (`65s`) | Yes | `{question, answer?, context_chunks?, previous_query?, reflection_scores?, rewrite_on_fail?, rewrite_only?, llm_cache_hit?}` → `{passed, scores, rewritten_query?}` |

---

## 8. Complete Catalog of All 4 MCP Resources (`resources/list`, `resources/read` & RBAC)

Hosted read-only on **`mcp-validation`** (`/mcp/v1/validation`) with `mime_type="application/json"`, guarded by `AuditMCPMiddleware` (`on_list_resources`, `on_list_resource_templates`, `on_read_resource`) via `RESOURCE_SCOPES`, and actively consumed over Streamable HTTP by internal LangGraph nodes, Google ADK specialists, and FastAPI routes via `integrations/mcp_client.py` (`list_resources`, `list_resource_templates`, `read_resource`, `read_json_resource`) and `config/rules.py` (`load_rules_via_mcp`, `load_pipeline_via_mcp`):

| Resource URI / Template | Kind | Required Scope | Internal Consumers | Backing Source | Returned JSON Contents |
|---|---|---|---|---|---|
| `audit://config/rules` | Static Resource | `config:read` | `adk-validation-agent` (`adk_validation_agent`), `config/rules.py:load_rules_via_mcp()` | `config/rules.yaml` via `load_rules_local()` | Active required fields, accepted currencies, currency symbol map, price/qty/tax tolerances, validation policies, and reporting flags. |
| `audit://config/pipeline` | Static Resource | `config:read` | `workflows/validation/nodes.py` (`hitl_agent`), `adk-validation-agent`, `adk-rag-agent`, `config/rules.py:load_pipeline_via_mcp()` | `config/pipeline.yaml` via `load_pipeline_local()` | Active OCR/vision, language, review cycle cap (`max_review_cycles=3`), validation LLM, and RAG/reflection thresholds. |
| `audit://invoices/{invoice_id}` | Resource Template | `audit:read` | `api/routes/routes.py` (`GET /invoices/{id}` as `admin_agent`), `adk-rag-agent` (`adk_rag_agent`) | `repositories.get_invoice_detail(invoice_id)` | Full invoice detail bundle (header, line items, latest report, discrepancies, and human feedback). |
| `audit://invoices/{invoice_id}/reports/{version}` | Resource Template | `audit:read` | `adk-rag-agent` (`adk_rag_agent`) | `repositories.get_report(invoice_id, version)` | Structured JSON audit report for a specific version (`v1`, `v2`, ...). |

**Least-Privilege Resource RBAC:**
- `data_validation_agent` holds `config:read` (can read `audit://config/*`) but lacks `audit:read` (denied `audit://invoices/*` both client-side and server-side).
- `extractor_agent`, `translation_agent`, `parsing_agent`, and unrecognized explicit roles hold neither `config:read` nor `audit:read` (`resources/list` and `resources/templates/list` return `[]`, and `resources/read` returns typed `[ScopeAuthorizationError]`).
- Every resource discovery and read emits `event=mcp_resources_list`, `event=mcp_resource_templates_list`, or `event=mcp_resource_read` to `mcp.audit` (`logs/mcp/`) and increments Prometheus `protocol="mcp"` counters.

---

## 9. Complete Catalog of All 22 MCP Prompts (`prompts/list` & `prompts/get`)

All **11 YAML agent personas** (`config/personas/*.yaml`) and all **11 Jinja2 prompt templates** (`prompts/*.md`) remain editable plain-text files on disk (mounted read-only into `/app/config` and `/app/prompts`) and are served **dynamically over Streamable HTTP** from the exact domain MCP server that owns them.

When any agent calls `config.prompts.persona(name)` or `config.prompts.render(template, **variables)`, [config/prompts.py](../../config/prompts.py) automatically dispatches `prompts/get` to the owning MCP server over Streamable HTTP with all dynamic runtime context variables (rendered via Jinja2 `StrictUndefined`).

### 9.1 `mcp-document` Prompts (`/mcp/v1/document` — 4 Prompts)

| MCP Prompt Name | Source File | Dynamic Context Parameters |
|---|---|---|
| `persona://translator` | `config/personas/translator.yaml` | *(none — static system persona)* |
| `persona://invoice_parser` | `config/personas/invoice_parser.yaml` | *(none — static system persona)* |
| `template://translation` | `prompts/translation.md` | `source_language` *(required)*, `text` *(required)* |
| `template://invoice_parsing` | `prompts/invoice_parsing.md` | `output_shape` *(required JSON schema string)*, `text` *(required English text)* |

### 9.2 `mcp-validation` Prompts (`/mcp/v1/validation` — 6 Prompts)

| MCP Prompt Name | Source File | Dynamic Context Parameters |
|---|---|---|
| `persona://data_validator` | `config/personas/data_validator.yaml` | *(none — static system persona)* |
| `persona://business_validator` | `config/personas/business_validator.yaml` | *(none — static system persona)* |
| `persona://report_summarizer` | `config/personas/report_summarizer.yaml` | *(none — static system persona)* |
| `template://data_validation` | `prompts/data_validation.md` | `rules_summary`, `deterministic_findings`, `invoice_json`, `english_text`, `allowed_actions`, `max_findings` |
| `template://business_validation` | `prompts/business_validation.md` | `tolerances_summary`, `deterministic_findings`, `invoice_json`, `erp_snapshot_json`, `allowed_actions`, `max_findings` |
| `template://report_summary` | `prompts/report_summary.md` | `invoice_no`, `vendor_name`, `recommendation`, `reasons`, `discrepancies` |

### 9.3 `mcp-rag` Prompts (`/mcp/v1/rag` — 12 Prompts)

| MCP Prompt Name | Source File | Dynamic Context Parameters |
|---|---|---|
| `persona://query_router` | `config/personas/query_router.yaml` | *(none)* |
| `persona://query_rewriter` | `config/personas/query_rewriter.yaml` | *(none)* |
| `persona://sql_analyst` | `config/personas/sql_analyst.yaml` | *(none)* |
| `persona://sql_answer_analyst` | `config/personas/sql_answer_analyst.yaml` | *(none)* |
| `persona://rag_auditor` | `config/personas/rag_auditor.yaml` | *(none)* |
| `persona://reflection_judge` | `config/personas/reflection_judge.yaml` | *(none)* |
| `template://query_contextualize` | `prompts/query_contextualize.md` | `history` *(formatted prior chat turns)*, `question` |
| `template://query_router` | `prompts/query_router.md` | `question` |
| `template://query_rewrite` | `prompts/query_rewrite.md` | `question`, `previous_query`, `reflection_feedback=""` *(optional — conditional block injected only when non-empty)* |
| `template://rag_answer` | `prompts/rag_answer.md` | `context`, `question`, `chat_context=""` *(optional — conditional conversation reference block injected only for contextualized follow-ups)* |
| `template://sql_generation` | `prompts/sql_generation.md` | `schema`, `max_rows`, `today`, `question`, `invoice_id=""` *(optional — injects `Restrict to invoice_id = '...'` only when set)* |
| `template://sql_answer` | `prompts/sql_answer.md` | `sql`, `max_rows`, `rows`, `question` |

---

## 10. Security, Typed Error Mapping & Observability

### Typed Wire Error Codec (`[ErrorCode] sanitized_message`)
`AuditMCPMiddleware` never leaks raw Python tracebacks, PostgreSQL DSNs, or AWS keys over JSON-RPC. Every internal exception is sanitized (`sanitize_log_message`) and mapped to a typed MCP error code, which `integrations/mcp_client.py` reconstructs cleanly on the client side:

| Wire Code | Triggered By | Reconstructed Client Exception |
|---|---|---|
| `[ScopeAuthorizationError]` | Unauthorized `X-Agent-Role` for tool | `ScopeAuthorizationError` *(never falls back locally)* |
| `[ErpUnavailableError]` | `mock-erp` unreachable / 5xx after retries | `integrations.erp_client.ErpUnavailableError` → routes invoice to `validation_error` |
| `[UnsafeSQLError]` | SQL Guard rejects write/comment/`erp.*`/`agent.*` SQL | `core_agents.rag_agents.sql_tool.UnsafeSQLError` → falls back to RAG |
| `[DuplicateInvoiceError]` | Partial unique index conflict on BLAKE3 checksum | `integrations.repositories.DuplicateInvoiceError` |
| `[ExtractionError]` | Corrupt / unreadable / empty PDF, DOCX, or image | `core_agents.extraction.ExtractionError` → moves file to `failed/` |
| `[ToolValidationError]` | Path-traversal attempt, invalid DTO, missing file/param | `ToolValidationError` |
| `[FileNotFoundError]` | Missing YAML persona file | `FileNotFoundError` |
| `[DependencyUnavailableError]` | Transient downstream infrastructure outage | `DependencyUnavailableError` |

### Real-Time MCP Audit Telemetry (`logs/mcp/`)
Every MCP tool invocation, prompt render, and role-scoped discovery emits a concise structured line on `mcp.audit` (automatically mirrored by `integrations/log_collector.py` into `logs/mcp/<YYYY-MM-DD_HH-MM-SS>.log`, `logs/agent/`, and `logs/system/`):

```text
2026-12-15T09:09:44.971Z | INFO    | mcp          | mcp.audit                 | event=mcp_prompt_get server=mcp-rag prompt=template://sql_generation agent=sql_agent framework=langgraph status=ok duration_ms=2.9 invoice_id=- request_id=98c6be4254ae trace_id=24b8597050514687bdfd0a3beefb224d
2026-12-15T09:09:45.022Z | INFO    | mcp          | mcp.audit                 | event=mcp_prompt_get server=mcp-rag prompt=persona://sql_analyst agent=sql_agent framework=langgraph status=ok duration_ms=4.1 invoice_id=- request_id=822630439bff trace_id=fa6e456dc23846fe8e3574df33286439
2026-12-15T09:10:09.715Z | INFO    | mcp          | mcp.audit                 | event=mcp_tool_call server=mcp-rag tool=rag.generate_and_run_sql agent=sql_agent framework=langgraph status=ok duration_ms=24792.5 invoice_id=- request_id=fdb866295d42 trace_id=bcc5a36a22314a76867513888efc6785
2026-12-15T09:10:09.819Z | WARNING | mcp          | mcp.audit                 | event=mcp_tool_call server=mcp-rag tool=rag.generate_and_run_sql agent=sql_agent framework=langgraph status=error error_code=UnsafeSQLError duration_ms=24.7 invoice_id=- request_id=d26520c29a03 trace_id=ff9d317117384c68aef3b9fd3a7a69f1
```

Routine empty-folder `doc.scan_incoming` polling every 3 seconds is logged at `DEBUG` so `logs/mcp/` stays crisp and signal-rich.

---

## 11. Runtime Configuration & Image Version History

### Environment Variables — Sample Values & How to Fill Each (`config/config.py`, `compose.yaml`, `.env`)

| Variable | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `MCP_ENABLED` | `true` | `true` | **Master switch for the FastMCP Tool Plane.** Keep `true` so every agent routes tools & prompts over Streamable HTTP; set `false` only for instant rollback to direct local Python calls. |
| `MCP_FALLBACK_LOCAL` | `true` | `true` | **Transport outage resilience.** When `true`, transient HTTP connection errors fall back to the local Python handler without ever swallowing domain, validation, or RBAC errors. Set `false` in strict distributed deployments to fail fast on transport loss. |
| `MCP_DOCUMENT_URL` | `http://127.0.0.1:8000/mcp/v1/document` | `http://127.0.0.1:8000/mcp/v1/document` | **Streamable HTTP URL for `mcp-document`** (monitor, email, extraction, translation, parsing, persistence). Use `127.0.0.1:8000` inside the co-located `agent` container, or `http://mcp-document:8010/mcp/v1/document` when running dedicated standalone MCP pods. |
| `MCP_VALIDATION_URL` | `http://127.0.0.1:8000/mcp/v1/validation` | `http://127.0.0.1:8000/mcp/v1/validation` | **Streamable HTTP URL for `mcp-validation`** (rules completeness, `mock-erp` lookup, reporting, HITL decisions, MCP resources). |
| `MCP_RAG_URL` | `http://127.0.0.1:8000/mcp/v1/rag` | `http://127.0.0.1:8000/mcp/v1/rag` | **Streamable HTTP URL for `mcp-rag`** (Qdrant indexing, hybrid RRF retrieval, Redis cache, Text-to-SQL, RAGAS reflection). |
| `MCP_TIMEOUT_FAST_SECONDS` | `10.0` | `10` | **Timeout (seconds)** for fast metadata, cache, prompt, and account-list tools. |
| `MCP_TIMEOUT_ERP_SECONDS` | `15.0` | `15` | **Timeout (seconds)** for ERP HTTP lookups (`val.lookup_erp_records`, `val.apply_human_corrections`). |
| `MCP_TIMEOUT_LLM_SECONDS` | `300.0` | `300` | **Timeout (seconds)** for LLM-backed MCP tools (translation, parsing, validation, RAG synthesis, reflection). Sized generously (`300s`) so Bedrock → local Ollama CPU failover completes cleanly without read timeouts. |
| `MCP_TIMEOUT_HEAVY_SECONDS` | `300.0` | `300` | **Timeout (seconds)** for heavy OCR extraction, email inbox burst polling (`doc.poll_email_inboxes`), and atomic Qdrant indexing. |
| `MCP_MAX_RETRIES` | `2` | `2` | **Max exponential-backoff retries** on transient transport errors (`502/503/504`, connection reset) for idempotent MCP calls. Never retries non-idempotent writes (`val.persist_report_and_invalidate`) or read timeouts. |

**Sample `.env` Block (FastMCP Tool Plane):**
```dotenv
MCP_ENABLED=true
MCP_FALLBACK_LOCAL=true
MCP_DOCUMENT_URL=http://127.0.0.1:8000/mcp/v1/document
MCP_VALIDATION_URL=http://127.0.0.1:8000/mcp/v1/validation
MCP_RAG_URL=http://127.0.0.1:8000/mcp/v1/rag
MCP_TIMEOUT_FAST_SECONDS=10
MCP_TIMEOUT_ERP_SECONDS=15
MCP_TIMEOUT_LLM_SECONDS=300
MCP_TIMEOUT_HEAVY_SECONDS=300
MCP_MAX_RETRIES=2
```

### `agent` Image Version Progression (MCP Releases)

| Version | Release Summary | What Changed |
|---|---|---|
| `agent:v2.2.0` | Initial FastMCP implementation | Added `fastmcp==4.2.9` & `mcp==2.3.0` (`+~15 MB`), built all 3 domain servers (`mcp-document`, `mcp-validation`, `mcp-rag`) with 26 typed tools, 4 MCP resources, `AuditMCPMiddleware`, `mcp_servers/gateway.py` ASGI mount inside `main.py`, `integrations/mcp_client.py`, `GET /health` `mcp: true`, `logs/mcp/` real-time category, and wired all 4 LangGraph subgraphs + `FolderMonitor`. |
| `agent:v2.2.1` | Streamable HTTP-only transport & dynamic MCP Prompts | Removed in-process transport so **100% of MCP traffic uses Streamable HTTP**; distributed all **22 MCP Prompts** (11 YAML personas + 11 dynamic Jinja2 templates accepting live runtime variables) across their owning domain servers (`mcp-document`, `mcp-validation`, `mcp-rag`); routed `config/prompts.py` (`persona()` & `render()`) over Streamable HTTP with `event=mcp_prompt_get` audit telemetry; added session-scoped ephemeral Streamable HTTP gateway to `tests/conftest.py`. |
| `agent:v2.3.0` | Google ADK `McpToolset` consumers via A2A Protocol v1.0+ | Mounted the A2A Protocol v1.0+ gateway alongside FastMCP inside `agent:v2.3.0` (`a2a_servers/`). Google ADK specialists (`adk-validation-agent`, `adk-rag-agent`) now actively consume `mcp-validation` and `mcp-rag` over Streamable HTTP using ADK's native `McpToolset` (`a2a_servers/adk/mcp_bridge.py`) with `X-Agent-Role: adk_validation_agent` / `adk_rag_agent`, `X-Caller-Framework: google-adk`, W3C `traceparent`, and live FastMCP persona synchronization (`persona://*`). See [A2A Protocol v1.0+ Guide](a2a_protocol.md). |
| `agent:v2.3.1` *(current)* | Multi-account high-throughput Email Invoice Monitoring tools | Added 3 least-privilege Invoice-Watcher MCP tools on `mcp-document` (`doc.poll_email_inboxes`, `doc.list_email_accounts`, `doc.list_email_messages` — 12 `doc.*` tools, 29 total) scoped to `email:read`/`email:write` for `monitor_agent`, `email_monitor_agent`, and `admin_agent`, plus the `poll_email_inboxes` A2A skill on `lg-invoice-auditor`. See [Email Monitoring Guide](email_ingestion.md). |

---

## 12. Automated Tests & Verification

- **Unit Suite (11 tests — over ephemeral local Streamable HTTP gateway):** [tests/unit/test_mcp_servers.py](../../tests/unit/test_mcp_servers.py)
- **Live Container Suite (5 tests — over live `http://127.0.0.1:8000/mcp/v1/*`):** [tests/integration/test_mcp_live.py](../../tests/integration/test_mcp_live.py)

| Suite | # | Test Function | What It Verifies |
|---|---|---|---|
| Unit | 1 | `test_all_three_servers_expose_complete_tool_resource_and_prompt_catalog` | Verifies all 29 tools, 4 resources, and 22 domain-distributed prompts (`4` doc + `6` val + `12` rag) over Streamable HTTP and confirms anonymous callers cannot see write tools. |
| Unit | 2 | `test_least_privilege_role_discovery_and_enforcement` | Proves `extractor_agent`, `business_validation_agent`, `rag_agent`, and unknown roles discover only authorized tools and get `ScopeAuthorizationError` on forbidden calls (both client-side and server-side via `X-Agent-Role`). |
| Unit | 3 | `test_document_server_tools_path_guard_and_prompts` | Tests `mcp-document` tools, `/etc/passwd` path-confinement rejection (`ToolValidationError`), and dynamic `template://translation` prompt rendering. |
| Unit | 4 | `test_validation_server_tools_erp_boundary_and_resources` | Tests all 7 `mcp-validation` tools, ERP HTTP boundary, `ErpUnavailableError` propagation when ERP is down, and `audit://config/*` resources. |
| Unit | 5 | `test_rag_server_tools_sql_guard_and_no_raw_embeddings` | Tests all 10 `mcp-rag` tools, confirms zero raw embeddings cross MCP JSON, and verifies `UnsafeSQLError` blocks `DROP TABLE` and `SELECT * FROM erp.vendors`. |
| Unit | 6 | `test_prompts_and_personas_route_through_mcp_servers_with_dynamic_context` | Proves `config.prompts.persona()` and `render()` fetch from all 3 MCP servers over Streamable HTTP with dynamic conditional context (`chat_context`, `invoice_id`, `reflection_feedback`) and emit `event=mcp_prompt_get` audit logs. |
| Unit | 7 | `test_feature_flag_disabled_and_transient_transport_fallback` | Verifies Streamable-HTTP-only client (no in-process helpers), `MCP_ENABLED=false` local mode, idempotent retry + fallback on transport failure, and zero retries for non-idempotent `val.persist_report_and_invalidate`. |
| Unit | 8 | `test_structured_audit_log_emits_correlation_and_no_pii` | Verifies `event=mcp_tool_call` logs `server`, `tool`, `agent`, `framework`, `status`, `invoice_id`, and W3C `traceparent` `trace_id`. |
| Unit | 9 | `test_gateway_serves_streamable_http_without_redirects` | Confirms `POST /mcp/v1/{document,validation,rag}` returns `200 OK` directly with zero `307` redirects and `404` for unknown domains. |
| Unit | 10 | `test_timeout_does_not_retry_storm_or_duplicate_fallback` | Verifies read timeouts never trigger retry storms or duplicate local fallback execution, and scale properly for Ollama failover budgets. |
| Unit | 11 | `test_mcp_resources_client_helpers_and_rbac_enforcement` | Verifies `mcp_client` resource helpers (`list_resources`, `list_resource_templates`, `read_resource`, `read_json_resource`), `load_rules_via_mcp` / `load_pipeline_via_mcp`, `config:read` vs `audit:read` RBAC (client + server `AuditMCPMiddleware`), and `MCP_ENABLED=false` fallback. |
| Live | 1 | `test_live_agent_health_reports_mcp_ready` | Verifies live `GET /health` returns `200 OK` with `dependencies.mcp == True` alongside `postgres`, `qdrant`, `redis`, `mock_erp`. |
| Live | 2 | `test_live_streamable_http_role_scoped_discovery_and_denial` | Verifies server-side `X-Agent-Role` scoping and `ScopeAuthorizationError` denial against live `agent:8000`. |
| Live | 3 | `test_live_streamable_http_erp_qdrant_and_sql_guard_tools` | Executes live `val.lookup_erp_records` (`PO-1001`), `rag.get_index_stats`, safe read-only SQL, and `UnsafeSQLError` rejection against live `mock-erp`, `qdrant`, and `postgres`. |
| Live | 4 | `test_live_mcp_resources_and_prompts` | Reads live `audit://config/rules` & `audit://config/pipeline` and dynamically renders `template://translation`, `template://report_summary`, and `template://rag_answer` across all 3 live MCP endpoints. |
| Live | 5 | `test_live_external_client_a2a_contract_smoke` | Simulates an external client (`X-Agent-Role: adk_rag_agent`, `X-Caller-Framework: google-adk`, W3C `traceparent`) discovering schemas and invoking `rag.contextualize_and_route` over Streamable HTTP. |

### Complete MCP URL Directory & Purpose Reference

| URL | Method | Purpose |
|---|---|---|
| `http://localhost:8000/mcp/v1/document` | `POST` | **`mcp-document`** Streamable HTTP server: 12 `doc.*` tools (intake, OCR, language, translation, structuring, email monitoring) + 4 prompts (`persona://translator`, `persona://invoice_parser`, `template://translation`, `template://invoice_parsing`) |
| `http://localhost:8000/mcp/v1/validation` | `POST` | **`mcp-validation`** Streamable HTTP server: 7 `val.*` tools (corrections overlay, data/ERP validation, report synthesis, HITL decision) + 4 resources (`audit://config/rules`, `audit://config/pipeline`, `audit://invoices/{id}`, `audit://invoices/{id}/reports/{v}`) + 6 prompts |
| `http://localhost:8000/mcp/v1/rag` | `POST` | **`mcp-rag`** Streamable HTTP server: 10 `rag.*` tools (Qdrant indexing/stats, Redis cache, query router, guarded SQL, hybrid retrieval, reranking, synthesis, RAGAS reflection) + 12 prompts |
| `http://localhost:8010/health/live` | `GET` | Standalone MCP gateway liveness probe (when running `uvicorn mcp_servers.gateway:app --port 8010`) |

### Copy-Paste Manual Verification Commands (Streamable HTTP)

> Every FastMCP Streamable HTTP request uses `POST` with `Content-Type: application/json`, `Accept: application/json, text/event-stream`, and an optional `X-Agent-Role` header to test least-privilege scope filtering.

```bash
# ==============================================================================
# 1. Dynamic Tool Discovery (tools/list) & Server-Side X-Agent-Role Scoping
# ==============================================================================
# Anonymous read-only discovery (write tools automatically hidden)
curl -s -X POST http://localhost:8000/mcp/v1/document \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# extractor_agent on mcp-document (ONLY 4 doc:read tools visible)
curl -s -X POST http://localhost:8000/mcp/v1/document \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "X-Agent-Role: extractor_agent" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'

# business_validation_agent on mcp-validation (ONLY val.lookup_erp_records & val.validate_against_erp)
curl -s -X POST http://localhost:8000/mcp/v1/validation \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "X-Agent-Role: business_validation_agent" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}'

# rag_agent on mcp-rag (read/query/cache/eval tools only — rag.index_invoice hidden)
curl -s -X POST http://localhost:8000/mcp/v1/rag \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "X-Agent-Role: rag_agent" \
  -d '{"jsonrpc":"2.0","id":4,"method":"tools/list","params":{}}'

# ==============================================================================
# 2. Live Tool Calls (tools/call) & Security Denial Checks
# ==============================================================================
# Live ERP lookup over mcp-validation -> mock-erp:8000
curl -s -X POST http://localhost:8000/mcp/v1/validation \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "X-Agent-Role: business_validation_agent" \
  -d '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"val.lookup_erp_records","arguments":{"po_number":"PO-1004"}}}'

# Live Qdrant index stats over mcp-rag
curl -s -X POST http://localhost:8000/mcp/v1/rag \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "X-Agent-Role: rag_agent" \
  -d '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"rag.get_index_stats","arguments":{}}}'

# Live email account status over mcp-document
curl -s -X POST http://localhost:8000/mcp/v1/document \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "X-Agent-Role: monitor_agent" \
  -d '{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"doc.list_email_accounts","arguments":{}}}'

# Verify ScopeAuthorizationError: extractor_agent denied calling write tool doc.archive_file
curl -s -X POST http://localhost:8000/mcp/v1/document \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "X-Agent-Role: extractor_agent" \
  -d '{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"doc.archive_file","arguments":{"file_path":"/data/incoming/x.pdf","target":"processed"}}}'

# ==============================================================================
# 3. MCP Resources (resources/list & resources/read)
# ==============================================================================
curl -s -X POST http://localhost:8000/mcp/v1/validation \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":9,"method":"resources/list","params":{}}'

curl -s -X POST http://localhost:8000/mcp/v1/validation \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":10,"method":"resources/read","params":{"uri":"audit://config/rules"}}'

curl -s -X POST http://localhost:8000/mcp/v1/validation \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":11,"method":"resources/read","params":{"uri":"audit://config/pipeline"}}'

# ==============================================================================
# 4. MCP Prompts & Personas (prompts/list & prompts/get) Across All 3 Servers
# ==============================================================================
curl -s -X POST http://localhost:8000/mcp/v1/document \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":12,"method":"prompts/list","params":{}}'

curl -s -X POST http://localhost:8000/mcp/v1/validation \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":13,"method":"prompts/list","params":{}}'

curl -s -X POST http://localhost:8000/mcp/v1/rag \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":14,"method":"prompts/list","params":{}}'

# Fetch a rendered specialist persona over MCP
curl -s -X POST http://localhost:8000/mcp/v1/rag \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":15,"method":"prompts/get","params":{"name":"persona://rag_auditor","arguments":{}}}'

# Watch dedicated real-time MCP audit logs
tail -f logs/mcp/*.log
```

### How to Run Automated Tests

```bash
# Offline Streamable HTTP unit tests (auto-starts ephemeral localhost MCP gateway)
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_mcp_servers.py -v

# Live container Streamable HTTP tests (requires running Docker Compose stack)
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/integration/test_mcp_live.py -v
```

---

## 13. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **External MCP Auth Enforcement** | Role allowlists are enforced via `X-Agent-Role` middleware (`ROLE_SCOPES`) inside the trusted container boundary. | Require signed Bearer JWT/HMAC tokens on `/mcp/v1/*` and bind `X-Agent-Role` to the verified token claim when exposed externally. |
| **Per-Tool Rate Limiting & Quotas** | Tool calls have per-tier timeouts and retries (`MCP_TIMEOUT_*`, `MCP_MAX_RETRIES`), without per-role call quotas. | Add lightweight per-role token-bucket limits on heavy LLM/OCR MCP tools to protect shared model budgets. |
| **Independent MCP Server Deployment** | `mcp-document`, `mcp-validation`, and `mcp-rag` run co-hosted on `agent:v2.3.1` ASGI app. | Package optional standalone entrypoints so individual MCP domains can scale or deploy independently in Kubernetes. |
| **Live Tool Discovery & Versioning** | Tools live under `/mcp/v1/{domain}` with static Pydantic schemas. | Add explicit schema version metadata in tool annotations and contract-diff checks in CI to prevent breaking external MCP clients. |
