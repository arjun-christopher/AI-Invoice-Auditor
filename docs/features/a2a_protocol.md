# Agent-to-Agent (A2A) Protocol v1.0+ & Hybrid Multi-Framework Architecture Guide

> **Audience:** Written for everyone—non-technical reviewers, viva evaluators, system architects, security/compliance stakeholders, operations engineers, and developers. This guide explains the **Agent-to-Agent (A2A) Protocol v1.0+** in plain English and provides an end-to-end, in-depth technical walkthrough of **every component** implemented in `agent:v2.3.1`: **Agent Cards & Discovery**, **ASGI Gateway**, **Security & RBAC**, **Durable PostgreSQL Task Store**, **Google ADK Specialists (`adk-validation-agent`, `adk-rag-agent`)**, **ADK ↔ FastMCP Streamable HTTP Bridge**, **LiteLLM Bedrock/Ollama Adapter**, **LangGraph Orchestrator A2A Server & HITL `input-required` Resume**, **A2A Client & Circuit Breaker**, **Reflection-Gated SSE Streaming (`POST /query/stream` → Streamlit UI)**, **Telemetry & `logs/a2a/`**, **Configuration**, and **Testing**.

---

## 1. What Is A2A and Why Does AI Invoice Auditor Combine LangGraph + Google ADK + FastMCP? (in Plain English)

In a modern multi-agent system, two complementary open protocols solve two completely different problems:

| Protocol | Scope | Plain-English Analogy | Implementation in This Project |
|---|---|---|---|
| **MCP (Model Context Protocol)** | **Agent ↔ Tools / Prompts / Resources** *(vertical integration)* | The **standardized power outlets and filing cabinets** inside a workshop that any employee can plug into safely | **3 FastMCP Streamable HTTP servers** (`/mcp/v1/document`, `/mcp/v1/validation`, `/mcp/v1/rag`) exposing 29 typed tools, 4 RBAC-guarded read-only resources, and 22 dynamic personas/prompts |
| **A2A (Agent-to-Agent Protocol v1.0+)** | **Agent ↔ Agent** *(horizontal collaboration across frameworks)* | The **inter-department work-order & live status intercom** that lets a manager built in one framework delegate complex multi-step jobs to specialists built in a completely different framework | **3 A2A Agents** (`/a2a/v1/orchestrator`, `/a2a/v1/validation`, `/a2a/v1/rag`) built across **two genuine agentic frameworks**: **LangGraph (`1.2.22`)** + **Google ADK (`2.16.1`)**, connected via **`a2a-sdk[http-server]==1.4.1`** over JSON-RPC 2.0 + Server-Sent Events (SSE) |

### Why Hybrid Multi-Framework (LangGraph + Google ADK)?

Each framework owns the exact workload it excels at—without duplicating responsibilities or weakening any data/service boundary:

| Agent ID | Framework | Endpoint | Responsibility & Write Boundary | MCP Server(s) Consumed |
|---|---|---|---|---|
| **`lg-invoice-auditor`** | **LangGraph** (`PostgresSaver` + `interrupt()`) | `/a2a/v1/orchestrator` *(and root `/.well-known/agent-card.json`)* | **Master Orchestrator, Ingestion, Atomic DB Commits, HITL `interrupt()`, & Qdrant Indexing.** Sole writer to `audit.*` and sole owner of the bounded 3-cycle Human-in-the-Loop review state machine. | `mcp-document`, `mcp-validation`, `mcp-rag` (via `integrations/mcp_client.py`) |
| **`adk-validation-agent`** | **Google ADK** (`SequentialAgent` + `Runner` + `McpToolset`) | `/a2a/v1/validation` | **Validation & Report Synthesis Specialist.** Runs 4 sequential ADK stages (Corrections Overlay → Data Validation → ERP Business Validation → Report Bundle Synthesis). **Read / Validate / Build ONLY — zero writes to `audit.*` and zero direct SQL to `erp.*`.** | `mcp-validation` (5 read-only/compute tools via ADK `McpToolset` + `audit://config/{rules,pipeline}` MCP resources over Streamable HTTP) |
| **`adk-rag-agent`** | **Google ADK** (`BaseAgent` + `LoopAgent` + `Runner` + `McpToolset`) | `/a2a/v1/rag` | **Audit Assistant Q&A Specialist.** Runs contextualization, 2-layer Redis cache lookup, Query Router, Guarded Text-to-SQL (with automatic RAG fallback), and a 4-sub-agent ADK `LoopAgent` (Retrieval → Augmentation → Generation → RAGAS Reflection) with **reflection-gated SSE streaming**. **Read-only + Redis cache ONLY — zero writes to `audit.*` or Qdrant.** | `mcp-rag` (9 read-only/cache tools via ADK `McpToolset`) + `mcp-validation` (`audit://config/pipeline` & `audit://invoices/{id}[/reports/{v}]` MCP resources) |

### Six Non-Negotiable Architectural Guarantees
1. **Zero New Dockerfiles, Zero New Images, Exact 6 Compose Services:** All 3 A2A endpoints mount directly onto the existing `agent` FastAPI app (`agent:v2.3.1`, `~1.3 GB` `< 1.5 GB`, non-root `USER app`, zero secrets in `docker history --no-trunc`). The 6-container stack (`postgres`, `qdrant`, `redis`, `mock-erp`, `agent`, `streamlit-ui`) is unchanged.
2. **Genuine Google ADK Runtime (Not Thin Wrappers):** `adk-validation-agent` and `adk-rag-agent` run on real `google.adk` primitives (`Runner`, `InMemorySessionService`, `SequentialAgent`, `LoopAgent`, `BaseAgent`, `EventActions(state_delta=...)`, `LiteLlm` with custom `BedrockRouterLiteLLMClient`, and `McpToolset` with `StreamableHTTPConnectionParams` and dynamic `header_provider`).
3. **Zero Gemini Keys Required:** Every ADK model call routes through our existing `integrations/llm.py` LiteLLM Router (**AWS Bedrock primary + cross-model fallbacks + optional local Ollama fallback**).
4. **Streaming Enabled on All 3 Agent Cards (`capabilities.streaming = true`):** Supports both synchronous `SendMessage` (`message/send`) and real-time Server-Sent Events `SendStreamingMessage` (`message/stream`), plus `GetTask` (`tasks/get`), `CancelTask` (`tasks/cancel`), `SubscribeToTask` (`tasks/resubscribe`), and `GetExtendedAgentCard` (`agent/getAuthenticatedExtendedCard`).
5. **Reflection-Gated Streaming (Zero Unverified Draft Leakage):** While `adk-rag-agent` streams live stage progress events (`routing`, `retrieving`, `augmenting`, `generating`, `reflecting`, `rewriting`), **no unverified draft text is ever emitted** before the RAGAS Triad Reflection gate completes.
6. **Zero Regressions & Instant Rollback:** Setting `A2A_ENABLED=false` (or per-agent `A2A_VALIDATION_ENABLED=false` / `A2A_RAG_ENABLED=false`) restores the pre-A2A local LangGraph → FastMCP path immediately; when `A2A_ENABLED=true` and `A2A_FALLBACK_LOCAL=true`, transient A2A transport failures fall back cleanly without ever masking real domain errors (`ErpUnavailableError`, `UnsafeSQLError`, `A2AAuthError`, `A2AScopeError`).

---

## 2. End-to-End Hybrid A2A + MCP System Architecture

*(Vector Diagram: [a2a_architecture.svg](../diagrams/a2a_architecture.svg) · Mermaid Source: [a2a_architecture.mmd](../diagrams/a2a_architecture.mmd) · Full Stack Diagram: [high_level_architecture.svg](../diagrams/high_level_architecture.svg))*

![A2A Protocol v1.0+ & Hybrid LangGraph + Google ADK Architecture](../diagrams/a2a_architecture.svg)

```mermaid
flowchart TB
    subgraph CALLERS["Clients & Frontends"]
        UI["streamlit-ui (:8501)\nDashboard · Review · Documents\nAudit Assistant (SSE POST /query/stream)"]
        EXT["External A2A / MCP Clients\nBearer HMAC/JWT + W3C traceparent\n/.well-known/agent-card.json · /a2a/v1/*"]
    end

    subgraph AGENT["agent:v2.3.1 (FastAPI :8000 · Zero New Docker Images · Non-Root app)"]
        API["FastAPI REST + SSE Layer (api/routes/routes.py)\n16 REST Routes + POST /query/stream (SSE) + GET /health (mcp:true, a2a:true)"]

        subgraph LG["LangGraph Orchestrator (workflows/ + PostgresSaver)"]
            ING["Subgraph 1: Ingestion\nMonitor · Extract · Translate · Parse · Persist"]
            VAL_LG["Subgraph 2: Validation & HITL\nDelegates Read/Validate/Build via A2A SSE\nOwns Atomic DB Commit + interrupt() (<=3 cycles)"]
            IDX["Subgraph 3: RAG Indexing\nAtomic rag.index_invoice via MCP"]
            QRY_LG["Subgraph 4 / runner.ask & ask_stream\nDelegates Q&A via A2A SSE (local fallback on transport error)"]
        end

        A2A_CLI["A2A Client (integrations/a2a_client.py)\nAgentCard Discovery Cache · Per-Target Circuit Breaker (5 / 30s)\nShort-Lived HMAC Bearer Tokens · Dual Send/SSE · W3C traceparent"]

        subgraph A2A_GW["A2A Protocol v1.0+ ASGI Gateway (a2a_servers/gateway.py — Zero 307 Redirects)"]
            A2A_MW["A2A ASGI Middleware (Pure ASGI — Streaming Safe)\nBearer HMAC/JWT Auth (401) · Agent & Skill RBAC (403)\n2 MB Payload Cap (413) · Bounded Concurrency (429) · a2a.audit Logs"]

            ORCH_SRV["lg-invoice-auditor (/a2a/v1/orchestrator)\nOrchestratorA2AExecutor · LangGraph\nSkills: audit_invoice, submit_hitl_decision,\nrevalidate_invoice, ask_audit_assistant\nHITL interrupt() <-> TASK_STATE_INPUT_REQUIRED"]
            VAL_SRV["adk-validation-agent (/a2a/v1/validation)\nValidationA2AExecutor · Google ADK SequentialAgent\nSkills: validate_invoice,\ncheck_invoice_completeness, verify_erp_match"]
            RAG_SRV["adk-rag-agent (/a2a/v1/rag)\nRagA2AExecutor · Google ADK BaseAgent + LoopAgent\nSkills: answer_audit_query,\nexplain_invoice_discrepancies (Reflection-Gated SSE)"]
            TSTORE["PostgresA2ATaskStore & Push Stores\nagent.a2a_tasks · a2a_task_events · a2a_push_configs\na2a_push_subscriptions · a2a_push_deliveries\nSignedPushNotificationSender (SSRF Guard + HMAC Webhook)"]
        end

        ADK_BRIDGE["Google ADK Bridges (a2a_servers/adk/)\n• BedrockRouterLiteLLMClient (integrations/llm.py — zero Gemini keys)\n• McpToolset (Streamable HTTP + tool_filter + dynamic headers + persona sync)"]

        subgraph MCP_GW["FastMCP Streamable HTTP Gateway (/mcp/v1/* — Zero 307 Redirects)"]
            MCP_DOC["mcp-document (/mcp/v1/document)\n9 Tools · 4 Prompts"]
            MCP_VAL["mcp-validation (/mcp/v1/validation)\n7 Tools · 4 Resources · 6 Prompts"]
            MCP_RAG["mcp-rag (/mcp/v1/rag)\n10 Tools · 12 Prompts"]
        end
    end

    subgraph INFRA["Infrastructure Services (Unchanged Service Boundaries on audit-net)"]
        ERP["mock-erp:8000\nHTTP ERP API Only (/po, /vendor, /sku)"]
        PG[("postgres:16 (:5432)\naudit.* | agent.* (checkpoints + a2a_*) | erp.*")]
        QD[("qdrant:v1.17.1 (:6333)\nHybrid Dense + BM25 RRF Index")]
        RD[("redis:7 (:6379)\nEphemeral 2-Layer Q&A/LLM Cache")]
        LLM["AWS Bedrock (Primary)\n+ Local Ollama (Fallback)"]
    end

    UI -->|"REST + POST /query/stream (SSE)"| API
    EXT -->|"JSON-RPC 2.0 / SSE + Bearer"| A2A_MW
    API --> LG
    VAL_LG & QRY_LG --> A2A_CLI
    A2A_CLI -->|"POST /a2a/v1/{validation,rag}\nBearer HMAC + SSE"| A2A_MW
    A2A_MW --> ORCH_SRV & VAL_SRV & RAG_SRV
    ORCH_SRV --> LG
    ORCH_SRV & VAL_SRV & RAG_SRV --> TSTORE
    VAL_SRV & RAG_SRV --> ADK_BRIDGE
    ADK_BRIDGE -->|"Streamable HTTP\nX-Caller-Framework: google-adk"| MCP_VAL & MCP_RAG
    ING & VAL_LG & IDX -->|"integrations/mcp_client.py\nX-Caller-Framework: langgraph"| MCP_DOC & MCP_VAL & MCP_RAG
    TSTORE --> PG
    MCP_DOC --> PG & LLM
    MCP_VAL --> ERP & PG & RD & LLM
    MCP_RAG --> QD & PG & RD & LLM
    ADK_BRIDGE -.->|"BedrockRouterLiteLLMClient"| LLM
```

---

## 3. Where Everything Lives in the Project

```text
.
├── a2a_servers/                                  # Complete A2A Protocol v1.0+ & Google ADK package
│   ├── __init__.py                              # Protocol constants (A2A_PROTOCOL_VERSION="1.0", A2A_AGENT_VERSION="2.3.1")
│   ├── cards.py                                 # Canonical v1.0+ & v0.3-compat Agent Cards + Authenticated Extended Cards
│   ├── gateway.py                               # Zero-redirect ASGI dispatcher, DefaultRequestHandlerV2, a2a_lifespan(),
│   │                                            #   check_a2a_ready(), mount_a2a_servers(app), standalone scale-out `app`
│   ├── common/
│   │   ├── __init__.py                          # Package exports
│   │   ├── auth.py                              # HMAC-SHA256 / OIDC JWT (RS256/ES256/JWKS) / none Bearer auth +
│   │   │                                        #   CALLER_AGENT_RBAC & CALLER_SKILL_RBAC allowlists
│   │   ├── errors.py                            # Typed A2A error hierarchy, secret-safe JSON-RPC error mapping & codec
│   │   ├── middleware.py                        # Pure ASGI A2A middleware (401/403/413/429 + W3C traceparent + audit)
│   │   ├── push.py                              # SSRF-hardened push URL validator + HMAC-SHA256 SignedPushNotificationSender
│   │   ├── schemas.py                           # Strict Pydantic v2 DTOs (extra="forbid", binary/base64 guard, path confinement,
│   │   │                                        #   protobuf DataPart/TextPart helpers & whole-number int normalization)
│   │   ├── task_store.py                        # PostgresA2ATaskStore (agent.a2a_tasks, agent.a2a_task_events),
│   │   │                                        #   PostgresA2APushConfigStore, PostgresA2APushSubscriptionStore,
│   │   │                                        #   PostgresA2APushDeliveryStore, ActiveTaskCancelRegistry,
│   │   │                                        #   idempotent ensure_task_submitted() + offline memory fallback
│   │   └── telemetry.py                         # W3C traceparent parser/generator, ContextVar correlation, a2a_server_span(),
│   │                                            #   a2a_client_span(), structured a2a.audit logging, in-process counters
│   ├── adk/
│   │   ├── __init__.py                          # Package exports
│   │   ├── model_adapter.py                     # BedrockRouterLiteLLMClient(LiteLLMClient) + make_adk_model(tier)
│   │   ├── mcp_bridge.py                        # Streamable HTTP McpToolset builder (tool_filter + dynamic header_provider),
│   │   │                                        #   invoke_adk_mcp_tool(), dynamic FastMCP persona sync (fetch_mcp_persona)
│   │   ├── validation_agent.py                  # Google ADK SequentialAgent (4 stages) + ValidationA2AExecutor (3 skills)
│   │   └── rag_agent.py                         # Google ADK BaseAgent + LoopAgent (4 sub-agents) + RagA2AExecutor (2 skills,
│   │                                            #   reflection-gated SSE streaming, 2-layer Redis cache, SQL->RAG fallback)
│   └── langgraph/
│       ├── __init__.py                          # Package exports
│       └── orchestrator_executor.py             # OrchestratorA2AExecutor (4 skills, interrupt() <-> TASK_STATE_INPUT_REQUIRED)
├── integrations/
│   ├── a2a_client.py                            # A2A client facade (sync/async bridge, card cache, circuit breaker,
│   │                                            #   HMAC signing, send/SSE stream/get/cancel, validate & RAG helpers)
│   └── log_collector.py                         # 10 log categories (adds `a2a` mirroring a2a.* / event=a2a_* to logs/a2a/)
├── workflows/
│   ├── state.py                                 # Adds a2a_validation_bundle to ValidationState
│   ├── validation/nodes.py                      # Delegates read/validate/build to adk-validation-agent over A2A SSE;
│   │                                            #   retains atomic DB commits & HITL interrupt() inside LangGraph
│   └── runner.py                                # Routes ask() via adk-rag-agent over A2A + adds ask_stream() SSE generator
├── api/routes/
│   ├── health.py                                # Reports `dependencies.a2a` via check_a2a_ready() when A2A_ENABLED=true
│   └── routes.py                                # Adds POST /query/stream SSE endpoint alongside unchanged POST /query
├── streamlit_ui/
│   ├── lib/api.py                               # Adds ask_stream() SSE consumer with automatic fallback to ask()
│   ├── lib/views.py                             # Extends QueryJob with live status_text updated from SSE stage events
│   └── pages/3_Audit_Assistant.py               # Displays live ADK stage updates while query runs in background thread
├── config/
│   ├── config.py                                # All 22 A2A_* runtime settings (Pydantic BaseSettings, SecretStr secret)
│   ├── logging.json                             # Keeps a2a.audit / a2a.gateway / a2a.task_store / a2a.client / a2a.adk /
│   │                                            #   a2a.langgraph at INFO; quiets a2a SDK internals & google_adk to WARNING
│   └── logging_utils.py                         # Adds Bearer token secret redaction alongside DSN/AWS/key redaction
├── main.py                                      # Mounts mount_a2a_servers(app), composes mcp_lifespan() + a2a_lifespan(),
│                                                #   suppresses routine 200 /a2a/v1/* access duplicates, version="2.3.1"
├── core_agents/
│   ├── requirements.txt                         # Adds pinned a2a-sdk[http-server]==1.4.1, google-adk==2.16.1, PyJWT[crypto]==2.15.1
│   ├── Dockerfile                               # Builds agent:v2.3.1 (Stage 1 ADK/A2A/JWT smoke test + COPY --link a2a_servers)
│   └── Dockerfile.dockerignore                  # Allowlists !a2a_servers & !a2a_servers/**
├── compose.yaml / .env.example                  # Passes all A2A_* env vars via ${...} interpolation (zero literal secrets)
├── logs/a2a/.gitkeep                            # Dedicated real-time A2A audit log category folder (10th category)
└── tests/
    ├── conftest.py                              # Session-scoped ephemeral Uvicorn mounting both /mcp/v1/* and /a2a/v1/*
    ├── unit/
    │   ├── test_a2a_protocol.py                 # 7 tests: cards, extended cards, auth/RBAC, 413, schemas, SSRF/HMAC, errors
    │   ├── test_a2a_task_store.py               # 4 tests: CRUD/idempotency, event replay/TTL, push/cancel, Postgres DDL/DML
    │   └── test_a2a_agents.py                   # 8 tests: Bedrock/Ollama ADK adapter, ADK McpToolset, ADK Validation, ADK RAG
    │                                            #   reflection-gated SSE, LangGraph HITL input-required, circuit breaker/fallback,
    │                                            #   POST /query/stream, SubscribeToTask/CancelTask/429/signed push/scale-out
    └── integration/
        └── test_a2a_live.py                     # 5 live container tests against agent:v2.3.1 & PostgreSQL agent.a2a_* tables
```

---

## 4. Agent Cards, Agent Registry & Discovery (`a2a_servers/cards.py` & `gateway.py`)

Every A2A agent publishes a machine-readable **Agent Card** describing its identity, protocol version, capabilities, security requirements, and structured skills.

### Complete Discovery Endpoint Map (All Zero-Redirect `200 OK`)

| Endpoint | HTTP Method | Auth Required? | Purpose |
|---|---|---|---|
| `/.well-known/agent-card.json` | `GET` | Public | Canonical A2A v1.0+ root Agent Card (`lg-invoice-auditor`) with `ETag` + `Cache-Control: public, max-age=60` |
| `/.well-known/agent.json` | `GET` | Public | Legacy A2A v0.3 alias returning the **identical** JSON card (zero 307 redirects) |
| `/a2a/v1/agents` *(and `/a2a/v1/agents/`)* | `GET` | Public | A2A Agent Registry listing all 3 agents, frameworks (`langgraph` / `google-adk`), active/disabled status (`A2A_SERVE_AGENTS`), URLs, capabilities, and skill IDs (zero 307 redirects) |
| `/a2a/v1/{agent}/.well-known/agent-card.json` | `GET` | Public | Per-agent canonical v1.0+ card for `orchestrator`, `validation`, or `rag` |
| `/a2a/v1/{agent}/.well-known/agent.json` | `GET` | Public | Per-agent legacy v0.3 card alias (identical JSON, zero redirects) |
| `/a2a/v1/{agent}` *(and `/a2a/v1/{agent}/`)* | `POST` | **Bearer Token** | Authenticated JSON-RPC 2.0 + SSE RPC endpoint (supports both v1.0 `GetExtendedAgentCard` and v0.3 `agent/getAuthenticatedExtendedCard`) |

### Key Card Design Details (`a2a_servers/cards.py`)
- **Dual Protocol Compatibility (`supportedInterfaces`):** Every Agent Card advertises `JSONRPC` interfaces for both `protocolVersion: "1.0"` and `protocolVersion: "0.3"` so modern A2A v1.0 clients (`SendMessage`, `SendStreamingMessage`, `GetTask`, `CancelTask`, `SubscribeToTask`, `GetExtendedAgentCard`) and legacy A2A v0.3 clients (`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`, `tasks/resubscribe`, `agent/getAuthenticatedExtendedCard`) interoperate seamlessly without errors.
- **Universal Streaming & Push Notifications (`capabilities.streaming = true`, `capabilities.pushNotifications = true`):** All 3 cards advertise `streaming: true`, `pushNotifications: true` (enabled by default via `A2A_PUSH_NOTIFICATIONS_ENABLED=true`), `stateTransitionHistory: true`, and `extendedAgentCard: true`.
- **ETag Conditional Caching:** Every `GET` card response emits a weak SHA-256 `ETag` (`W/"<sha256>"`) and returns `304 Not Modified` when `If-None-Match` matches—eliminating redundant JSON parsing for polling clients.
- **Public Origin Safety (`resolve_public_base_url`):** Uses `A2A_PUBLIC_BASE_URL` if configured, else the caller's `X-Forwarded-Proto`/`X-Forwarded-Host`/`Host` header, else `http://agent:8000`—never leaking internal container IPs.
- **Public Card vs. Authenticated Extended Card:** Public cards expose only identity, public URL, capabilities, `bearerAuth` security scheme, and skill descriptions. Calling `GetExtendedAgentCard` (or v0.3 `agent/getAuthenticatedExtendedCard`) with a valid Bearer token returns the **Extended Agent Card** appending internal operational metadata (`mcpDependencies`, `writeBoundary`, timeout limits, `max_request_bytes`, and `max_review_cycles` / RAG reflection thresholds).

### All 9 Published A2A Skills Across the 3 Agents

| Agent | Skill ID | Input Mode | Output Mode | What It Does |
|---|---|---|---|---|
| **`lg-invoice-auditor`** | `audit_invoice` | `application/json` | `application/json` | Runs full ingestion + A2A validation on a confined `/data/incoming` file; pauses at `TASK_STATE_INPUT_REQUIRED` for HITL sign-off |
| **`lg-invoice-auditor`** | `submit_hitl_decision` | `application/json` | `application/json` | Submits `approve`, `reject`, or `manual_review` (+ append-only corrections); returns `input_required` on next cycle or `completed` after Qdrant indexing |
| **`lg-invoice-auditor`** | `revalidate_invoice` | `application/json` | `application/json` | Starts a fresh validation thread on a decided or `validation_error` invoice without re-OCR or re-translation |
| **`lg-invoice-auditor`** | `ask_audit_assistant` | `text/plain`, `application/json` | `text/plain`, `application/json` | Multi-hop A2A query delegating to `adk-rag-agent` over SSE and streaming verified answers back to the caller |
| **`adk-validation-agent`** | `validate_invoice` | `application/json` | `application/json` | Executes full 4-stage Google ADK `SequentialAgent` (Corrections Overlay → Data Validation → ERP Business Validation → Report Bundle Synthesis) |
| **`adk-validation-agent`** | `check_invoice_completeness` | `application/json` | `application/json` | Executes Stage 2 only (`val.check_invoice_data`) against `rules.yaml` / `pipeline.yaml` without calling `mock-erp` |
| **`adk-validation-agent`** | `verify_erp_match` | `application/json` | `application/json` | Executes Stage 3 only (`val.validate_against_erp`) strictly over HTTP to `mock-erp:8000` |
| **`adk-rag-agent`** | `answer_audit_query` | `text/plain`, `application/json` | `text/plain`, `application/json` | Full Audit Assistant pipeline (greetings, 2-layer Redis cache, Query Router, Guarded SQL → RAG fallback, ADK `LoopAgent` with reflection-gated SSE) |
| **`adk-rag-agent`** | `explain_invoice_discrepancies` | `text/plain`, `application/json` | `text/plain`, `application/json` | Scopes the ADK RAG specialist to a specific `invoice_id` to synthesize a grounded discrepancy & audit-report explanation |

---

## 5. A2A Protocol Gateway & Horizontal Scale-Out (`a2a_servers/gateway.py` & `main.py`)

### How the Gateway Mounts Inside `agent:v2.3.1`
1. **Zero-Redirect ASGI Dispatch (`_A2ADomainDispatcher`):**
   - Mounted at `/a2a/v1` via `mount_a2a_servers(app)` in `main.py` (alongside root `/.well-known/agent-card.json` and `/.well-known/agent.json`).
   - Handles `/a2a/v1/agents`, per-agent `.well-known/*` discovery, and both `/a2a/v1/{agent}` and `/a2a/v1/{agent}/` directly by rewriting `sub_scope["path"] = "/"` before invoking the agent's Starlette JSON-RPC app—guaranteeing **zero `307 Temporary Redirect`** responses on POST or SSE streams.
   - Unknown or disabled agents return `404` JSON listing `available_agents` and the `/a2a/v1/agents` registry URL.
2. **SDK v1.4.1 Handler + v0.3 Compatibility:**
   - Each `_AgentRuntime` wires its `AgentExecutor`, `PostgresA2ATaskStore`, optional `PostgresA2APushConfigStore` + `SignedPushNotificationSender` (with `push_url_validator=is_push_url_safe`), public `AgentCard`, and dynamic `extended_card_modifier` into **`DefaultRequestHandlerV2`**.
   - Routes are created via `create_jsonrpc_routes(..., rpc_url="/", context_builder=..., enable_v0_3_compat=True)` using the custom `ServerCallContext` builder in `a2a_servers/gateway.py`.
   - The custom context builder copies the authenticated `caller_subject`, `caller_framework`, `invoice_id`, `request_id`, `trace_id`, `skill_id`, and `request_base_url` from middleware scope state into A2A's `ServerCallContext`, and cleanly defaults missing `A2A-Version` headers to `"1.0"` on v1.0 methods while preserving `"0.3"` compatibility on slash-prefixed legacy methods (`message/*`, `tasks/*`, `agent/*`).
3. **Composed Lifespan & Readiness (`a2a_lifespan()` & `check_a2a_ready()`):**
   - `main.py`'s FastAPI `lifespan` runs `async with mcp_lifespan(), a2a_lifespan():`.
   - On startup, `a2a_lifespan()` runs idempotent `ensure_a2a_tables()` to create all 5 tables (`agent.a2a_tasks`, `agent.a2a_task_events`, `agent.a2a_push_configs`, `agent.a2a_push_subscriptions`, `agent.a2a_push_deliveries`), prunes expired tasks (`A2A_TASK_RETENTION_HOURS`), sets `_A2A_LIFESPAN_STARTED = True`, and logs `event=a2a_server_started` for each active agent.
   - On shutdown (`SIGTERM`), it gracefully closes every `DefaultRequestHandlerV2` via `await handler.aclose()`.
   - `GET /health` (`api/routes/health.py`) calls `check_a2a_ready()`, verifying all 3 runtimes, `capabilities.streaming == True`, and (post-lifespan) that all 3 PostgreSQL `agent.a2a_*` tables exist—reporting `"a2a": true`.
4. **Zero-New-Image Horizontal Scale-Out (`A2A_SERVE_AGENTS`):**
   - `a2a_servers/gateway.py` exposes a standalone ASGI `app` with `/health/live` so production deployments can split specialist agents into independent replicas using the **exact same `agent:v2.3.1` image**:
     ```bash
     # Dedicated validation worker pool (zero new Dockerfile / image)
     A2A_SERVE_AGENTS=validation uvicorn a2a_servers.gateway:app --host 0.0.0.0 --port 8020
     # Dedicated RAG worker pool
     A2A_SERVE_AGENTS=rag uvicorn a2a_servers.gateway:app --host 0.0.0.0 --port 8021
     ```
   - Point `A2A_VALIDATION_URL=http://validation-pod:8020/a2a/v1/validation` and `A2A_RAG_URL=http://rag-pod:8021/a2a/v1/rag` on the orchestrator; inactive agents on a scoped pod automatically return `404` and show `"status": "disabled"` in `/a2a/v1/agents`.

---

## 6. Protocol Security, AuthN/AuthZ, SSRF Push Protection & Error Mapping

A2A implements strict **protocol-level security** (`a2a_servers/common/{auth,middleware,schemas,push,errors}.py`) cleanly separated from application business logic:

### A. Pure ASGI Middleware Pipeline (`a2a_servers/common/middleware.py`)
Why pure ASGI instead of Starlette's `BaseHTTPMiddleware`? Because `BaseHTTPMiddleware` buffers response bodies and breaks long-lived Server-Sent Events (`SendStreamingMessage`, `SubscribeToTask`). The pure ASGI middleware processes every incoming request in strict order:

1. **Public Discovery Bypass:** `GET` requests to `/.well-known/agent-card.json` and `/.well-known/agent.json` pass straight through without requiring a Bearer token.
2. **Bearer Authentication (`verify_bearer_token` → HTTP `401 UNAUTHORIZED`):**
   - `A2A_AUTH_MODE=hmac` *(default)*: Verifies HS256 JWT tokens signed with `A2A_SERVICE_SECRET` (or an auto-generated 32-byte cryptographically secure process-local ephemeral secret when `A2A_SERVICE_SECRET` is unset in dev—so zero-config internal calls work securely out of the box while unauthenticated external calls are still rejected with `401`). Validates `iss`, `aud` (must match target agent ID `lg-invoice-auditor` / `adk-validation-agent` / `adk-rag-agent` or `*`), `sub`, and `exp`.
   - `A2A_AUTH_MODE=jwt`: Verifies external OIDC RS256/ES256 JWTs using `A2A_JWT_PUBLIC_KEY` (PEM) or `A2A_JWT_JWKS_URL` (JWKS endpoint via `PyJWKClient`), validating `iss`, `aud`, and `exp`.
   - `A2A_AUTH_MODE=none`: Local development escape hatch returning an anonymous dev identity (never recommended outside isolated dev).
3. **Agent & Skill RBAC (`authorize_agent_access` & `authorize_skill` → HTTP `403 FORBIDDEN`):**

| Caller Subject (`sub`) | Permitted Agents (`CALLER_AGENT_RBAC`) | Permitted Skills (`CALLER_SKILL_RBAC`) |
|---|---|---|
| `langgraph_orchestrator` | `orchestrator`, `validation`, `rag` | All 9 skills across orchestrator, validation, and RAG |
| `streamlit_ui` | `orchestrator`, `rag` | `ask_audit_assistant`, `submit_hitl_decision`, `revalidate_invoice`, `answer_audit_query`, `explain_invoice_discrepancies` |
| `external_auditor` | `orchestrator`, `validation`, `rag` | All 9 skills |
| `adk_validation_agent` | `validation` | `validate_invoice`, `check_invoice_completeness`, `verify_erp_match` |
| `adk_rag_agent` | `rag` | `answer_audit_query`, `explain_invoice_discrepancies` |
| `readonly_client` | `orchestrator`, `validation`, `rag` | Read-only skills only: `answer_audit_query`, `explain_invoice_discrepancies`, `ask_audit_assistant`, `check_invoice_completeness` |
| `a2a_admin` | `orchestrator`, `validation`, `rag` | `*` (wildcard platform admin) |

   - If a JWT also carries explicit `scope` / `scopes` claims (e.g., `scope: "answer_audit_query"` or `scope: "a2a:rag"`), the middleware enforces the intersection so tokens with narrowed scopes cannot invoke unlisted skills.
4. **Payload Size Guard (`A2A_MAX_REQUEST_BYTES = 2,097,152` → HTTP `413 PAYLOAD_TOO_LARGE`):** Checked both on `Content-Length` header and streaming body accumulation before parsing JSON.
5. **Bounded Concurrency Backpressure (`A2A_MAX_CONCURRENT_TASKS = 8` → HTTP `429 RATE_LIMITED`):** Tracked per agent on `SendMessage` / `SendStreamingMessage` / `message/send` / `message/stream`; releases cleanly in a `finally:` block even if an SSE client disconnects abruptly.
6. **W3C Correlation & Session/Context Normalization:** Parses incoming `traceparent` (`00-<trace_id>-<span_id>-01`), `X-Request-ID`, `X-Caller-Framework`, `X-Invoice-ID`, `X-Thread-ID`, and `X-Session-ID`, binds them into `ContextVar`, and echoes `X-Request-ID`, `traceparent`, and `X-Session-ID` on every response. Also normalizes legacy A2A v0.1/v0.2 `sessionId` fields (`params.sessionId`, `params.message.sessionId`, `params.message.metadata.sessionId`, or `X-Session-ID` header) into canonical A2A v1.0 `contextId` (and `ListTasks` `contextId` filter) before strict protobuf v1.4 validation so both v1.0 and legacy clients interoperate seamlessly.

### B. Strict DTO Validation, Binary Guard & Path Confinement (`a2a_servers/common/schemas.py`)
- Every skill payload uses strict **Pydantic v2 (`extra="forbid"`)** models (`ValidateInvoiceRequest`, `CompletenessCheckRequest`, `VerifyErpMatchRequest`, `AuditQueryRequest`, `ExplainDiscrepanciesRequest`, `AuditInvoiceRequest`, `SubmitHitlDecisionRequest`, `RevalidateInvoiceRequest`).
- **No Raw Binary Blobs Over JSON:** `_reject_binary_payload()` rejects `data:...;base64,` URIs, keys named `file_bytes`/`binary`/`raw_bytes`/`base64`, or giant unbroken base64 strings (`> 20 KB`), preserving the architectural rule that invoice PDFs/DOCX/PNGs remain on `/data` volumes referenced only by path.
- **Path Confinement (`ensure_incoming_file_path`):** Every `file_path` submitted to `audit_invoice` is resolved and verified to reside strictly inside `INCOMING_DIR` (preventing `../../etc/passwd` traversal attacks).
- **Protobuf Whole-Number Normalization:** Because `a2a-sdk` v1.4.1 uses `google.protobuf.Value` (which represents all JSON numbers as IEEE-754 floats like `2.0`), both server (`schemas._normalize_proto_numbers`) and client (`a2a_client._normalize_numbers`) coerce whole-number floats back to exact Python `int` while leaving `Decimal` money values as exact strings.

### C. SSRF-Hardened Push Notifications, Project Lifecycle Webhooks & HMAC Signing (`a2a_servers/common/push.py`)
Enabled by default (`A2A_PUSH_NOTIFICATIONS_ENABLED=true`) across **all 3 A2A agents** (`orchestrator`, `validation`, `rag`) AND project-wide invoice lifecycle events (`workflows/runner.py`):
- **Three Delivery Modes Serving Every Project Use Case:**
  1. **Per-Task A2A Webhooks:** Register via inline `SendMessage` / `SendStreamingMessage` `configuration.taskPushNotificationConfig` (automatically flushed into `agent.a2a_push_configs` as soon as `agent.a2a_tasks` is created) or via JSON-RPC CRUD (`CreateTaskPushNotificationConfig`, `GetTaskPushNotificationConfig`, `ListTaskPushNotificationConfigs`, `DeleteTaskPushNotificationConfig`).
  2. **Global Project-Wide Webhook Subscriptions (`agent.a2a_push_subscriptions` + REST `/a2a/push/subscriptions`):** Subscribe external ERPs, finance Slack/Teams bots, or audit SIEMs to specific lifecycle events (or `"*"` / `"invoice.*"`) without polling:
     - `invoice.awaiting_review` (paused at HITL `interrupt()`, ready for auditor sign-off)
     - `invoice.approved`, `invoice.rejected`, `invoice.auto_rejected` (finalized decision)
     - `invoice.validation_error`, `invoice.failed` (ERP outage or extraction/validation error)
     - `invoice.duplicate`, `invoice.revalidated`, `invoice.indexed`
     - `a2a.task_update` (any A2A task transition) & `push.test` (verification ping)
  3. **Optional Default Webhook via `.env`:** Set `A2A_PUSH_DEFAULT_URL` + `A2A_PUSH_DEFAULT_TOKEN` to deliver all events without extra API calls.
- **Management & Audit REST Endpoints (`api/routes/routes.py`):**
  - `GET /a2a/push/events` — read-only discovery catalog of supported event types and non-sensitive limits
  - `GET /a2a/push/subscriptions` · `POST /a2a/push/subscriptions` · `DELETE /a2a/push/subscriptions/{id}` — manage global subscriptions (**Bearer AuthN/RBAC enforced:** `401` unauthenticated, `403` read-only callers on writes; SSRF + CRLF + quota validated; secrets never returned)
  - `GET /a2a/push/deliveries` — inspect durable delivery audit log (**Bearer AuthN required**; `agent.a2a_push_deliveries`: `delivery_id`, `source`, `event_type`, `task_id`, `invoice_id`, `status`, `http_status`, `attempts`, sanitized `error_message`)
  - `POST /a2a/push/test` — send a live HMAC-SHA256 signed `push.test` verification ping (**Bearer admin AuthN/RBAC required**; never reflects remote response bodies)
- **Defense-in-Depth Push Security Controls (`a2a_servers/common/push.py`):**
  - **SSRF, CGNAT, Port & DNS Rebinding Guard (`validate_push_url` / `is_push_url_safe`):**
    - Blocks non-HTTP(S) schemes (`file://`, `ftp://`, `gopher://`), embedded credentials (`user:pass@host`), URLs `> 2048` chars, and non-`https` URLs unless explicitly listed in `A2A_PUSH_ALLOWED_HOSTS`.
    - Blocks dangerous internal infrastructure ports (`22`, `25`, `465`, `587`, `5432`, `6379`, `6333`, `6334`, `11434`) unless host is explicitly allowlisted.
    - Resolves target hostnames via `socket.getaddrinfo` and **always blocks** cloud metadata IPs (`169.254.169.254`, `fd00:ec2::254`, `100.100.100.200`), CGNAT (`100.64.0.0/10`), `0.0.0.0/8`, link-local (`169.254.0.0/16`), multicast, unspecified, and reserved ranges; blocks loopback (`127.0.0.0/8`, `::1`) and RFC-1918 private networks (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) unless explicitly allowlisted in `A2A_PUSH_ALLOWED_HOSTS`.
    - Re-validates DNS before **every retry attempt** (DNS rebinding mitigation), sets `follow_redirects=False` (open-redirect SSRF mitigation), and **never reflects remote webhook response bodies** (blind-SSRF exfiltration defense).
  - **Header Injection & Auth Scheme Allowlist:** Rejects CRLF/control characters in `token` and `auth_credentials` (`validate_push_header_value`) and restricts `auth_scheme` strictly to `Bearer | Basic | ApiKey | Token` (`validate_push_auth_scheme`).
  - **Outbound Secret Redaction & Payload Cap:** Recursively scrubs accidental Bearer tokens, PostgreSQL DSNs, AWS keys, and PEM blocks from outbound JSON payloads via `sanitize_error_text` before signing, and caps payload size at `A2A_PUSH_MAX_PAYLOAD_BYTES` (`256 KB`), degrading oversized payloads to a safe summary envelope pointing callers to `GetTask` / `GET /invoices/{id}`.
  - **Anti-DoS Quotas, Per-Host Rate Limiter & Circuit Breaker (`PUSH_HOST_GUARD`):** Caps subscriptions at `A2A_PUSH_MAX_SUBSCRIPTIONS` (`50` global, `10` per-task), rate-limits outbound traffic per host (`A2A_PUSH_RATE_LIMIT_PER_MIN = 60/min`), and opens a 60-second circuit breaker after `5` consecutive delivery failures to a dead host.
  - **HMAC-SHA256 Signed Delivery & Hashed Storage:** Signs `{timestamp}.{payload}` as `X-A2A-Signature: sha256=<hex>` alongside `X-A2A-Timestamp`, `X-A2A-Event-Type`, `X-A2A-Delivery-ID`, `X-A2A-Task-ID`, and `X-Invoice-ID`, retries up to `A2A_PUSH_MAX_RETRIES` (`3`) with exponential backoff, persists only `SHA-256(token)` in SQL, and verifies signatures with constant-time `hmac.compare_digest` + 5-minute replay window (`verify_webhook_signature`).

### D. Typed JSON-RPC Error Mapping & Secret-Free Wire Contract (`a2a_servers/common/errors.py`)
Raw Python stack traces, database DSNs, Bearer tokens, and AWS keys are stripped via `sanitize_error_text()` before anything touches the wire:

| Internal Exception | JSON-RPC Code | HTTP Status | Domain `data.code` | `retryable` | Client Behavior |
|---|---|---|---|---|---|
| `A2AAuthError` | `-32001` | `401` | `UNAUTHORIZED` | `false` | Never trips circuit breaker; never falls back locally |
| `A2AScopeError` / `ScopeAuthorizationError` | `-32003` | `403` | `FORBIDDEN` | `false` | Never trips circuit breaker; never falls back locally |
| `A2APayloadTooLargeError` | `-32600` | `413` | `PAYLOAD_TOO_LARGE` | `false` | Rejects immediately |
| `A2ABackpressureError` | `-32029` | `429` | `RATE_LIMITED` | `true` | Caller backs off / retries |
| `ErpUnavailableError` | `-32053` | `503` | `ERP_UNAVAILABLE` | `false` | Re-raised as `ErpUnavailableError` → invoice marked `validation_error` (never masked!) |
| `UnsafeSQLError` | `-32040` | `400` | `UNSAFE_SQL` | `false` | Handled internally by ADK RAG SQL→RAG fallback or re-raised cleanly |
| `ToolValidationError` / `ValidationError` / `ValueError` | `-32602` | `400` | `INVALID_PARAMS` | `false` | Re-raised as `ToolValidationError` |
| `TaskNotFoundError` | `-32001` | `404` | `TASK_NOT_FOUND` | `false` | — |
| `TaskNotCancelableError` | `-32002` | `409` | `TASK_NOT_CANCELABLE` | `false` | — |
| `A2ATransportError` / `TimeoutError` / `DependencyUnavailableError` | `-32099` | `503` | `AGENT_UNAVAILABLE` | `true` | Records circuit-breaker failure; falls back locally ONLY if `A2A_FALLBACK_LOCAL=true` |

---

## 7. Durable PostgreSQL Task, Event & Push Store (`a2a_servers/common/task_store.py`)

All A2A task state lives durably in PostgreSQL's existing **`agent` schema** (owned by `agent_app`), using the existing `integrations/pool.py` `checkpointer` pool (`psycopg`, **zero SQLAlchemy**)—so A2A tasks survive `docker compose down && docker compose up -d` alongside LangGraph checkpoints and audit rows, and reset cleanly on `docker compose down -v`.

```mermaid
erDiagram
    A2A_TASKS ||--o{ A2A_TASK_EVENTS : "ordered SSE replay log (ON DELETE CASCADE)"
    A2A_TASKS ||--o{ A2A_PUSH_CONFIGS : "registered webhooks (ON DELETE CASCADE)"

    A2A_TASKS {
        varchar128 task_id PK
        varchar128 context_id
        varchar64 agent_name "lg-invoice-auditor | adk-validation-agent | adk-rag-agent"
        varchar64 skill_id
        varchar32 state "submitted|working|input_required|completed|failed|canceled"
        varchar32 caller_framework "langgraph | google-adk | external"
        varchar64 invoice_id "indexed WHERE NOT NULL"
        varchar128 idempotency_key "UNIQUE (agent_name, idempotency_key) WHERE NOT NULL"
        jsonb task_json "full protobuf-serialized Task snapshot"
        timestamptz created_at
        timestamptz updated_at
        timestamptz expires_at "populated on terminal states (+A2A_TASK_RETENTION_HOURS)"
    }
    A2A_TASK_EVENTS {
        bigserial seq PK
        varchar128 task_id FK
        varchar32 event_type "status | artifact | task"
        jsonb event_json
        timestamptz created_at
    }
    A2A_PUSH_CONFIGS {
        varchar128 task_id PK_FK
        varchar128 config_id PK
        text url
        varchar128 token_hash "SHA-256 hex only — raw webhook token never stored in SQL"
        varchar32 auth_scheme
        timestamptz created_at
    }
    A2A_PUSH_SUBSCRIPTIONS {
        varchar128 subscription_id PK
        varchar128 name
        text url
        jsonb events "['*'] or specific invoice.*/a2a.* event types"
        varchar128 token_hash "SHA-256 hex only"
        varchar32 auth_scheme
        boolean active
        timestamptz created_at
    }
    A2A_PUSH_DELIVERIES {
        varchar128 delivery_id PK
        varchar32 source "a2a_task | invoice_lifecycle | test_ping"
        varchar64 event_type
        varchar128 task_id
        varchar64 invoice_id
        varchar128 subscription_id
        text url
        varchar32 status "delivered | failed | blocked"
        int http_status
        int attempts
        text error_message
        timestamptz created_at
    }
```

### Key Store Behaviors
- **Idempotency (`uq_a2a_tasks_idempotency`):** Repeat calls sharing an `idempotency_key` return the prior completed task/artifact instead of duplicating work (`find_by_idempotency_key`).
- **Ordered Event Log & Replay (`append_event` / `list_events`):** Every status/artifact update appends to `agent.a2a_task_events (task_id, seq ASC)` supporting `SubscribeToTask` / `tasks/resubscribe` and post-mortem audit inspection.
- **TTL Retention Pruning (`prune_expired_tasks`):** Terminal tasks (`completed`, `failed`, `canceled`, `rejected`) set `expires_at = now() + A2A_TASK_RETENTION_HOURS` (default `168h` = 7 days) and are pruned automatically on startup.
- **Hashed Webhook Tokens:** `PostgresA2APushConfigStore` stores only `SHA-256(token)` in `agent.a2a_push_configs.token_hash` (while keeping the runtime outbound delivery token in-memory only) so a DB read never exposes webhook secrets.
- **Cooperative Cancellation (`ActiveTaskCancelRegistry`):** Tracks in-flight `asyncio.Event` cancel flags + `asyncio.Task` handles per `task_id` so `CancelTask` / `tasks/cancel` cancels active runs cleanly and transitions the task to `TASK_STATE_CANCELED`.
- **Initial `Task` Enqueue (`ensure_task_submitted`):** Required by `a2a-sdk` v1.4.1 `DefaultRequestHandlerV2` before emitting status/artifact updates; populates `Task.metadata` (`skill_id`, `invoice_id`, `idempotency_key`, `caller_framework`, `session_id`, and `reference_task_ids` from `Message.referenceTaskIds`) up front so PostgreSQL indexes and multi-task lineage are persisted immediately on `submitted`.
- **Standard A2A Task & Session Primitives:** Supports the full A2A v1.0+ identity and query model end-to-end:
  - `taskId` (`Task.id` / `Message.taskId`) — durable task identity across `SendMessage`, `SendStreamingMessage`, `GetTask`, `CancelTask`, `SubscribeToTask`, and HITL `INPUT_REQUIRED` follow-up resume.
  - `contextId` & `sessionId` — canonical A2A v1.0 `contextId` plus full interoperability with legacy `sessionId` (`params.sessionId`, `params.message.sessionId`, `message.metadata.sessionId`, `X-Session-ID` header); bound directly into Google ADK `InMemorySessionService(session_id=corr.session_id or context_id or task_id)` and logged on every `a2a.audit` line (`session_id=...`).
  - `messageId` — caller-supplied or auto-generated UUID per message preserved in `Task.history`.
  - `referenceTaskIds` — cross-task lineage array on `Message.referenceTaskIds`, preserved in `Task.history` and indexed in `Task.metadata["reference_task_ids"]`.
  - `historyLength` & `acceptedOutputModes` — honored on `SendMessageConfiguration`, `GetTask`, and `ListTasks` (via `DefaultRequestHandlerV2`'s `apply_history_length` and `includeArtifacts` filtering).
  - **Full JSON-RPC Method Coverage:** `SendMessage` (`message/send`), `SendStreamingMessage` (`message/stream`), `GetTask` (`tasks/get`), `ListTasks` (`tasks/list`), `CancelTask` (`tasks/cancel`), `SubscribeToTask` (`tasks/resubscribe`), `GetExtendedAgentCard` (`agent/getAuthenticatedExtendedCard`), and Push Notification Config CRUD (`CreateTaskPushNotificationConfig`, `GetTaskPushNotificationConfig`, `ListTaskPushNotificationConfigs`, `DeleteTaskPushNotificationConfig`).
- **Automatic In-Memory Fallback:** When Postgres pools are not initialized (offline unit tests), the store transparently uses a thread-safe in-memory backend implementing the exact same contract.

---

## 8. Google ADK Specialist Agents & Deep MCP / LLM Integration (`a2a_servers/adk/`)

### A. Bedrock / Ollama Model Adapter (`a2a_servers/adk/model_adapter.py`)
Google ADK's `LlmAgent` defaults to Gemini unless configured with a `LiteLlm` model wrapper. `model_adapter.py` ensures **zero Gemini credentials are ever needed** and **100% of ADK LLM traffic reuses our existing LiteLLM Router (`integrations/llm.py`)**:
- **`BedrockRouterLiteLLMClient(LiteLLMClient)`:** Subclasses ADK's `LiteLLMClient` and overrides both `completion()` and `acompletion()`, resolving the logical tier (`reasoning`, `translation`, `rag`, `fast`) to our configured primary Bedrock model (`get_settings().LLM_*_MODEL`) and delegating directly to `integrations.llm.get_router()` (inheriting AWS Bedrock primary routing, cascading cloud fallbacks, shared cooldowns, AND automatic local Ollama failover!).
- **`make_adk_model(tier)`:** Returns a configured `google.adk.models.lite_llm.LiteLlm(model=..., llm_client=BedrockRouterLiteLLMClient(tier=tier))` ready for any ADK `LlmAgent`.

### B. ADK ↔ FastMCP Streamable HTTP Bridge & Persona Sync (`a2a_servers/adk/mcp_bridge.py`)
How do Google ADK agents invoke our existing FastMCP tools and personas without duplicating any code or bypassing role-based least-privilege security?
- **`build_adk_mcp_toolset(domain, agent_role, tool_filter, ...)`:** Creates a genuine **`google.adk.tools.mcp_tool.McpToolset`** backed by **`StreamableHTTPConnectionParams(url=...)`** pointing at `/mcp/v1/validation` or `/mcp/v1/rag`.
  - **`tool_filter`:** Restricts each ADK specialist to its exact least-privilege allowlist at discovery time (e.g., `adk-validation-agent` sees ONLY the 5 read/validate/build tools—never `val.persist_report_and_invalidate` or `val.record_human_feedback`!).
  - **Dynamic `header_provider`:** Injects `X-Agent-Role` (`adk_validation_agent` or `adk_rag_agent`), `X-Caller-Framework: google-adk`, W3C `traceparent`, `X-Request-ID`, `X-Invoice-ID`, and `X-A2A-Task-ID` onto **every** MCP HTTP request—giving end-to-end trace correlation from `logs/a2a/` straight into `logs/mcp/`!
- **`invoke_adk_mcp_tool(toolset, tool_name, args, ...)`:** Discovers the named ADK `McpTool` via `toolset.get_tools()`, runs `await tool.run_async(args=args, tool_context=None)`, unwraps FastMCP's `structuredContent` / `content` JSON envelope, and decodes any typed wire error (`MCP_ERR:...`) back into real Python domain exceptions (`ErpUnavailableError`, `UnsafeSQLError`, `ToolValidationError`, `ScopeAuthorizationError`)!
- **Dynamic FastMCP Persona Sync (`fetch_mcp_persona` / `make_mcp_instruction_provider`):** Fetches live YAML personas (`persona://data_validator`, `persona://business_validator`, `persona://report_summarizer`, `persona://rag_auditor`, etc.) directly from `mcp-validation` / `mcp-rag` over Streamable HTTP so Google ADK and LangGraph always share the exact same single source of truth (`config/personas/*.yaml`).

### C. Google ADK Validation Specialist (`a2a_servers/adk/validation_agent.py`)
`ValidationA2AExecutor` serves `/a2a/v1/validation` (`adk-validation-agent`) using a 4-stage **`google.adk.agents.SequentialAgent`** executed via `Runner` + `InMemorySessionService`:

```mermaid
flowchart LR
    REQ["A2A Request\n(validate_invoice)"] --> S1["Stage 1: CorrectionsOverlayStage\n(ADK BaseAgent)\nMcpToolset -> val.apply_human_corrections\n(read corrections + HTTP PO vendor enrich)"]
    S1 -->|"SSE: validating_data"| S2["Stage 2: DataValidationStage\n(ADK BaseAgent)\nMcpToolset -> val.check_invoice_data\n(rules.yaml + Layer 2 LLM semantic review)"]
    S2 -->|"SSE: validating_erp"| S3["Stage 3: BusinessValidationStage\n(ADK BaseAgent)\nMcpToolset -> val.validate_against_erp\n(HTTP mock-erp:8000 ONLY + Layer 2 LLM)"]
    S3 -->|"ErpUnavailableError"| ERR["A2A Failed Task\nerror.code = ERP_UNAVAILABLE (-32053)\n(Never masked; LangGraph marks validation_error)"]
    S3 -->|"SSE: building_report"| S4["Stage 4: ReportingSynthesisStage\n(ADK BaseAgent)\nMcpToolset -> val.decide_and_build_report\n(Policy + Summary + JSON/HTML bundle)"]
    S4 -->|"SSE: completed +\nartifact DataPart"| OUT["Returned to LangGraph:\n{effective, corrections, data_discrepancies,\nbusiness_discrepancies, erp_snapshot, report_bundle}\n(ZERO DB writes performed by ADK!)"]
```

- **ADK State Delta Persistence:** Each custom `BaseAgent._run_async_impl` commits its outputs into the ADK session cleanly via `yield Event(..., actions=EventActions(state_delta={...}))`.
- **Single-Stage Skills:** `check_invoice_completeness` executes only Stage 2; `verify_erp_match` executes only Stage 3 (returning `{discrepancies, erp_snapshot}`).
- **Strict Boundary:** Even if compromised, `adk_validation_agent` is denied write tools by `mcp-validation`'s `AuditMCPMiddleware` (`ScopeAuthorizationError`) AND `agent_app` is denied `erp.*` SQL by PostgreSQL (`REVOKE ALL ON SCHEMA erp`).

### D. Google ADK RAG Specialist (`a2a_servers/adk/rag_agent.py`)
`RagA2AExecutor` serves `/a2a/v1/rag` (`adk-rag-agent`) using a custom **`AdkRagSpecialistAgent(BaseAgent)`** driving an internal 4-sub-agent **`google.adk.agents.LoopAgent`**:

```mermaid
flowchart TD
    Q["A2A Request\n(answer_audit_query / explain_invoice_discrepancies)"] --> GREET{"Built-in Greeting\nor Help?"}
    GREET -->|Yes| AST["Emit verified artifact\nroute='assistant' (0 LLM/DB calls)"]
    GREET -->|No| CTX["McpToolset -> rag.contextualize_and_route\n(Resolve follow-up history + compute SHA-256 cache key)"]
    CTX --> CACHE["McpToolset -> rag.cache_lookup\n(Redis Layer 1 rag:answer:<sha256>)"]
    CACHE -->|Hit| HIT["Emit verified artifact\nanswer_source='cache' (0 LLM calls)"]
    CACHE -->|Miss| ROUTE{"Route?"}

    ROUTE -->|"sql"| SQL["SSE: querying_sql\nMcpToolset -> rag.generate_and_run_sql\n(2-layer SQL guard + audit_reader RO)"]
    SQL -->|"UnsafeSQLError / Error"| LOOP
    SQL -->|OK| SQL_ANS["McpToolset -> rag.synthesize_sql_answer\n-> rag.cache_store -> Emit verified artifact"]

    ROUTE -->|"rag"| LOOP
    subgraph LOOP["Google ADK LoopAgent (max_iterations = reflection.max_attempts)"]
        direction TB
        R1["1. AdkRetrievalAgent\nSSE: 'Searching indexed invoices...'\nMcpToolset -> rag.retrieve_hybrid_chunks"]
        R2["2. AdkAugmentationAgent\nSSE: 'Ranking evidence & audit context...'\nMcpToolset -> rag.rerank_and_augment"]
        R3["3. AdkGenerationAgent\nSSE: 'Drafting grounded answer...' (DRAFT HELD INTERNALLY!)\nMcpToolset -> rag.synthesize_rag_answer"]
        R4["4. AdkReflectionAgent\nSSE: 'Verifying faithfulness & groundedness...'\nMcpToolset -> rag.reflect_ragas_triad"]
        R1 --> R2 --> R3 --> R4
        R4 -->|"Passed OR empty context"| ESC["EventActions(escalate=True)\nExit LoopAgent"]
        R4 -->|"Failed & attempts < max"| RW["SSE: 'Refining search query (attempt N)...'\nMcpToolset -> rag.rewrite_query -> Next Loop Iteration"]
    end

    ESC --> GATE{"Reflection Gate"}
    GATE -->|"Passed"| SAVE["McpToolset -> rag.cache_store\nEmit verified artifact (low_confidence=False)"]
    GATE -->|"Failed after max_attempts"| LOW["Skip Redis cache!\nEmit final artifact (low_confidence=True)"]
```

- **Reflection-Gated SSE Streaming Guarantee:** During the entire `LoopAgent`, `RagA2AExecutor` emits only stage progress `TaskStatusUpdateEvent` messages—**never** streaming raw unverified tokens from `AdkGenerationAgent`. The answer text is released **once**, inside the final `TaskArtifactUpdateEvent`, strictly *after* `AdkReflectionAgent` either passes the RAGAS Triad or exhausts `max_attempts` (marking `low_confidence=True` and skipping Redis caching).

---

## 9. LangGraph Orchestrator A2A Server & HITL `input-required` Mapping (`a2a_servers/langgraph/orchestrator_executor.py`)

`OrchestratorA2AExecutor` exposes the entire **LangGraph Invoice Auditor** as an interoperable A2A v1.0+ server at `/a2a/v1/orchestrator` (`lg-invoice-auditor`), cleanly bridging **LangGraph's durable `interrupt()`** to **A2A's standard `TASK_STATE_INPUT_REQUIRED`**:

```mermaid
sequenceDiagram
    participant EXT as External A2A Client
    participant ORCH as lg-invoice-auditor (/a2a/v1/orchestrator)
    participant LG as LangGraph (workflows/runner.py + PostgresSaver)
    participant VAL as adk-validation-agent (/a2a/v1/validation)
    participant PG as PostgreSQL (audit.* + agent.*)

    EXT->>ORCH: SendMessage(skill="audit_invoice", file_path="/data/incoming/inv.pdf")
    ORCH->>LG: runner.ingest_file(file_path)
    LG->>LG: Subgraph 1 (Ingestion via mcp-document) -> status=extracted
    LG->>VAL: A2A SendStreamingMessage(skill="validate_invoice")
    VAL-->>LG: SSE progress + verified validation bundle (zero DB writes)
    LG->>PG: Atomic val.persist_report_and_invalidate -> status=awaiting_review
    LG->>PG: LangGraph interrupt(review_payload) -> saved in agent.checkpoints
    LG-->>ORCH: {invoice_id, awaiting_review: true, review: {review_cycle: 0, report: v1}}
    ORCH->>PG: Save task state = TASK_STATE_INPUT_REQUIRED in agent.a2a_tasks
    ORCH-->>EXT: Task(id=T1, status=INPUT_REQUIRED, artifact={invoice_id, review})

    Note over EXT,PG: Hours later (even after container restart!)

    EXT->>ORCH: SendMessage(taskId=T1, data={action:"manual_review", reviewer:"alice", corrections:[...]})
    ORCH->>LG: runner.submit_decision(invoice_id, HumanDecision)
    LG->>VAL: A2A SendStreamingMessage(validate_invoice, cycle=1)
    VAL-->>LG: Verified validation bundle v2
    LG->>PG: Save report v2 + pause at interrupt(cycle=1)
    ORCH-->>EXT: Task(id=T1, status=INPUT_REQUIRED, artifact={review_cycle: 1, report: v2})

    EXT->>ORCH: SendMessage(taskId=T1, data={action:"approve", reviewer:"alice"})
    ORCH->>LG: runner.submit_decision(invoice_id, HumanDecision(approve))
    LG->>PG: Finalize approved + Subgraph 3 Qdrant indexing
    ORCH->>PG: Save task state = TASK_STATE_COMPLETED in agent.a2a_tasks
    ORCH-->>EXT: Task(id=T1, status=COMPLETED, artifact={final_decision:"approved", index_status:"indexed"})
```

- **Automatic Task Resume Detection:** When an external A2A client sends a follow-up `SendMessage` referencing an existing `taskId` currently in `TASK_STATE_INPUT_REQUIRED`, `OrchestratorA2AExecutor` automatically resolves the linked `invoice_id` from the persisted task metadata and routes the `HumanDecision` payload straight into `runner.submit_decision(...)`—matching the official A2A multi-turn `input-required` protocol!
- **Multi-Hop Query Delegation (`ask_audit_assistant`):** External callers asking `lg-invoice-auditor` a question seamlessly hop `External Client → lg-invoice-auditor → adk-rag-agent (SSE) → mcp-rag`, propagating the same W3C `traceparent` across every hop.

---

## 10. A2A Client Facade (`integrations/a2a_client.py`)

All LangGraph → ADK and FastAPI → ADK A2A invocations flow through one unified client module (`integrations/a2a_client.py`):

| Feature | Implementation Detail |
|---|---|
| **Sync-to-Async Bridge** | `_BackgroundLoop` runs a dedicated daemon `asyncio` event loop thread (`a2a-client-loop`) so synchronous LangGraph nodes and FastAPI sync routes invoke async A2A HTTP/SSE calls cleanly without nested event-loop conflicts. |
| **Agent Card Discovery Cache** | `discover_agent_card(agent_key)` fetches `/.well-known/agent-card.json` (with automatic fallback to `/.well-known/agent.json`), caching cards in a thread-safe TTL cache (`A2A_CARD_CACHE_TTL_SECONDS = 300s`). |
| **Per-Target Circuit Breaker** | `_CircuitBreaker(failure_threshold=5, cooldown_seconds=30.0)` tracks consecutive transport failures per target URL. After 5 failures, the breaker opens for 30s (failing fast with `A2ATransportError`), then allows one half-open probe call. Auth (`401`), RBAC (`403`), validation (`400`), and ERP domain (`-32053`) errors **never** trip the transport breaker. |
| **Bearer Auth & Correlation** | `_build_headers()` mints a short-lived (300s) HS256 service token scoped to the target agent audience (`adk-validation-agent`, `adk-rag-agent`, or `lg-invoice-auditor`) and sends `A2A-Version: 1.0`, `X-Request-ID`, `X-Caller-Framework`, W3C `traceparent`, `X-Invoice-ID`, `X-Thread-ID`, and `X-Session-ID`. |
| **Full Protocol Client Surface** | Supports `send_message` / `asend_message` (`SendMessage`), `stream_message` / `astream_message` (`SendStreamingMessage` with live `on_status(stage, msg)` callback), `aiter_subscribe_to_task` (`SubscribeToTask` SSE resubscribe), `iter_rag_stream_via_a2a` (blocking queue-backed generator for FastAPI `StreamingResponse`), `get_task` / `aget_task` (`GetTask` with `history_length`), `list_tasks` / `alist_tasks` (`ListTasks` filtered by `context_id`/`session_id`/`status` with pagination), `cancel_task` / `acancel_task` (`CancelTask`), `get_extended_agent_card` / `aget_extended_agent_card` (`GetExtendedAgentCard`), and Push Config CRUD (`set`/`get`/`list`/`delete_push_notification_config`). All send/stream calls accept `context_id`, `session_id`, `task_id`, `message_id`, `reference_task_ids`, `history_length`, `accepted_output_modes`, `push_notification_config`, and `blocking`. |
| **Timeout Tiers** | Discovery `5s`, Validation `120s`, RAG `90s`. When optional local Ollama fallback (`OLLAMA_API_BASE`) is configured, `_timeout_for_agent()` automatically scales up to `max(base, OLLAMA_TIMEOUT_SECONDS * 2 + 30)` so slower CPU fallback runs complete cleanly without spurious client timeouts. |
| **Strict Fallback Semantics** | `workflows/validation/nodes.py` and `workflows/runner.py` catch **only** `A2ATransportError` (when `A2A_FALLBACK_LOCAL=true`) to fall back to local LangGraph → FastMCP execution. Domain errors (`ErpUnavailableError`, `UnsafeSQLError`, `A2AAuthError`, `A2AScopeError`, `ToolValidationError`) always propagate unmodified! |

---

## 11. Workflow Wiring, FastAPI `POST /query/stream` SSE & Streamlit Live Progress

### A. Validation Subgraph Delegation (`workflows/validation/nodes.py`)
- In `prepare_validation(state)`: when `A2A_ENABLED and A2A_VALIDATION_ENABLED`, LangGraph calls `a2a_client.validate_invoice_via_a2a(...)` over A2A SSE and stores the returned verified bundle in `state["a2a_validation_bundle"]`.
- `data_validation`, `business_validation`, and `generate_report` consume the ADK-computed discrepancies, ERP snapshot, and report bundle directly (skipping duplicate LLM/ERP calls), while **`generate_report` still executes the sole atomic DB commit (`val.persist_report_and_invalidate`) inside LangGraph**, and **`human_decision` (`interrupt()`) and `record_feedback` / `finalize` remain 100% inside LangGraph** (clearing `a2a_validation_bundle = None` on `manual_review` so the next review cycle triggers a fresh ADK validation!).

### B. Live Streaming Audit Assistant (`POST /query/stream` → Streamlit UI)

```mermaid
sequenceDiagram
    participant UI as Streamlit UI (3_Audit_Assistant.py)
    participant API as FastAPI (POST /query/stream)
    participant RUN as workflows/runner.py (ask_stream)
    participant CLI as integrations/a2a_client.py
    participant RAG as adk-rag-agent (/a2a/v1/rag)
    participant MCP as mcp-rag (/mcp/v1/rag)

    UI->>API: POST /query/stream {question, invoice_id, vendor, history}
    API->>RUN: runner.ask_stream(...)
    RUN->>CLI: iter_rag_stream_via_a2a(...)
    CLI->>RAG: POST /a2a/v1/rag (SendStreamingMessage + Bearer + Accept: text/event-stream)
    RAG-->>CLI: SSE statusUpdate (stage="routing", "Understanding question...")
    CLI-->>API: event: status {"stage":"routing","message":"...","framework":"google-adk"}
    API-->>UI: Updates QueryJob.status_text live in sidebar/chat indicator!
    RAG->>MCP: Streamable HTTP (rag.retrieve_hybrid_chunks -> rag.rerank_and_augment -> rag.synthesize_rag_answer -> rag.reflect_ragas_triad)
    RAG-->>CLI: SSE statusUpdate (retrieving -> augmenting -> generating -> reflecting)
    Note over RAG,UI: Draft answer held inside ADK until RAGAS Triad gate completes!
    RAG-->>CLI: SSE artifactUpdate (verified answer, route, answer_source, scores, sources) + status=completed
    CLI-->>API: event: result {QueryResponse JSON}
    API-->>UI: Renders final verified answer + concise source label
```

- **100% Backwards Compatibility:** `POST /query` continues returning a single JSON `QueryResponse` identically (now backed by `adk-rag-agent` over A2A when `A2A_ENABLED and A2A_RAG_ENABLED`). `streamlit_ui/lib/api.py::ask_stream()` streams `POST /query/stream` and gracefully falls back to `ask()` if an older server or test monkeypatch doesn't expose streaming.

---

## 12. Observability, W3C Trace Propagation & `logs/a2a/`

- **Dedicated 10th Log Category (`logs/a2a/`):** `integrations/log_collector.py` mirrors every `agent` log line whose component starts with `a2a.` (`a2a.audit`, `a2a.gateway`, `a2a.task_store`, `a2a.client`, `a2a.adk`, `a2a.langgraph`) or contains `event=a2a_` in real time into **`logs/a2a/<YYYY-MM-DD_HH-MM-SS>.log`** (in addition to `logs/agent/` and `logs/system/`).
- **End-to-End Trace Correlation:** Every A2A call carries a W3C `traceparent` header from Client → A2A Server → Google ADK `McpToolset` → FastMCP Server, so you can `grep trace_id=<hex> logs/system/*.log` to follow a single invoice or question across LangGraph, A2A, Google ADK, and FastMCP in chronological millisecond order.
- **Bearer Token Secret Redaction:** `config/logging_utils.py` and `integrations/log_collector.py` automatically scrub `Bearer <token>` headers alongside DB DSNs, AWS keys, and `SECRET`/`PASSWORD` values before any line is emitted.
- **Example Real Live `logs/a2a/` Output:**
  ```text
  2026-12-15T11:52:27.466Z | INFO    | a2a | a2a.task_store | event=a2a_tables_ready schema=agent tables=a2a_tasks,a2a_task_events,a2a_push_configs
  2026-12-15T11:52:27.472Z | INFO    | a2a | a2a.gateway    | event=a2a_server_started agent=lg-invoice-auditor framework=langgraph mount=/a2a/v1/orchestrator streaming=true
  2026-12-15T11:52:27.472Z | INFO    | a2a | a2a.gateway    | event=a2a_server_started agent=adk-rag-agent framework=google-adk mount=/a2a/v1/rag streaming=true
  2026-12-15T11:52:27.472Z | INFO    | a2a | a2a.gateway    | event=a2a_server_started agent=adk-validation-agent framework=google-adk mount=/a2a/v1/validation streaming=true
  2026-12-15T12:00:59.744Z | INFO    | a2a | a2a.audit      | event=a2a_task_complete agent=adk-validation-agent skill=validate_invoice task_id=b892d2eb-... caller=langgraph_orchestrator caller_framework=langgraph target_framework=google-adk mode=stream status=completed duration_ms=201811.4 invoice_id=8ea20ae8-... trace_id=362e8f0c...
  ```

---

## 13. Complete Configuration Reference — Sample Values & How to Fill Each (`config/config.py` & `.env`)

| Environment Variable | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `A2A_ENABLED` | `true` | `true` | **Master A2A Protocol switch** and `/health` `a2a` readiness probe. Set `false` for instant rollback to local LangGraph → FastMCP execution. |
| `A2A_VALIDATION_ENABLED` | `true` | `true` | **Delegate validation to Google ADK (`adk-validation-agent`)** over A2A SSE (`false` runs validation subgraph locally). |
| `A2A_RAG_ENABLED` | `true` | `true` | **Delegate Audit Assistant Q&A to Google ADK (`adk-rag-agent`)** over A2A SSE (`false` runs query subgraph locally). |
| `A2A_FALLBACK_LOCAL` | `true` | `true` | **Transport-only fallback.** Falls back to local LangGraph → FastMCP **only** on transient `A2ATransportError` (never hides domain, auth, or ERP errors). |
| `A2A_ORCHESTRATOR_URL` | `http://127.0.0.1:8000/a2a/v1/orchestrator` | `http://127.0.0.1:8000/a2a/v1/orchestrator` | **JSON-RPC/SSE URL for `lg-invoice-auditor`.** Keep `127.0.0.1:8000` in single-container Compose; change to service URL when scaling out. |
| `A2A_VALIDATION_URL` | `http://127.0.0.1:8000/a2a/v1/validation` | `http://127.0.0.1:8000/a2a/v1/validation` | **JSON-RPC/SSE URL for `adk-validation-agent`.** Point to `http://a2a-validation:8020/a2a/v1/validation` when running dedicated validation pods. |
| `A2A_RAG_URL` | `http://127.0.0.1:8000/a2a/v1/rag` | `http://127.0.0.1:8000/a2a/v1/rag` | **JSON-RPC/SSE URL for `adk-rag-agent`.** Point to `http://a2a-rag:8020/a2a/v1/rag` when running dedicated RAG pods. |
| `A2A_PUBLIC_BASE_URL` | `""` | `https://auditor.company.com` *(or empty in dev)* | **Public origin advertised in Agent Cards.** Leave blank locally (auto-derived from incoming `Host` header); set to your external HTTPS ingress URL in production. |
| `A2A_SERVE_AGENTS` | `orchestrator,validation,rag` | `orchestrator,validation,rag` | **Comma-separated list of A2A agents served by this process.** Keep all 3 in Compose; set `validation` or `rag` on dedicated specialist replicas. |
| `A2A_AUTH_MODE` | `hmac` | `hmac` *(dev/single-org)* or `jwt` *(OIDC)* | **Bearer authentication mode:** `hmac` (HS256 signed service tokens), `jwt` (asymmetric RS256/ES256 verified against `JWKS`/`PUBLIC_KEY`), or `none` (local debug only). |
| `A2A_SERVICE_SECRET` | `""` *(SecretStr)* | `replace-with-32-byte-hex-from-openssl-rand-hex-32` | **Shared HMAC-SHA256 signing key.** Leave blank in dev to auto-generate a secure process-local key; **must** be set identically across pods in multi-replica production. |
| `A2A_JWT_JWKS_URL` | `""` | `https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys` | **OIDC JWKS endpoint** used when `A2A_AUTH_MODE=jwt`. Leave blank when using `hmac`. |
| `A2A_JWT_PUBLIC_KEY` | `""` | `""` *(or inline PEM public key)* | **Static RSA/EC PEM public key** alternative to `JWKS_URL` when `A2A_AUTH_MODE=jwt`. |
| `A2A_JWT_ISSUER` | `invoice-auditor` | `invoice-auditor` *(or your IdP issuer URL)* | **Expected `iss` claim** enforced on every HMAC/JWT Bearer token. |
| `A2A_PUSH_NOTIFICATIONS_ENABLED` | `true` | `true` | **Master toggle for SSRF-hardened, HMAC-signed webhook push notifications** (A2A task updates, invoice lifecycle events, and `email.invoice_ingested`). |
| `A2A_PUSH_ALLOWED_HOSTS` | `""` | `webhook-receiver.internal,hooks.company.local` | **Comma-separated host allowlist for non-public/HTTP webhooks.** Public HTTPS endpoints work automatically without allowlisting; private/internal/HTTP hosts require explicit allowlisting here (SSRF protection). |
| `A2A_PUSH_DEFAULT_URL` | `""` | `https://hooks.company.com/invoice-events` | **Optional default global webhook URL** automatically receiving all lifecycle events without calling `POST /a2a/push/subscriptions`. Leave empty to manage subscriptions dynamically. |
| `A2A_PUSH_DEFAULT_TOKEN` | `""` *(SecretStr)* | `wh_tok_secret_value` | **Optional verification token** sent in `X-A2A-Notification-Token` header for `A2A_PUSH_DEFAULT_URL`. |
| `A2A_PUSH_TIMEOUT_SECONDS` | `5.0` | `5` | **HTTP timeout (seconds)** per outbound webhook delivery attempt. |
| `A2A_PUSH_MAX_RETRIES` | `3` | `3` | **Exponential-backoff retry attempts** for transient outbound webhook `5xx`/network failures. |
| `A2A_PUSH_MAX_SUBSCRIPTIONS` | `50` | `50` | **Cap on active global webhook subscriptions** (`429` if exceeded; per-task cap is `10`). |
| `A2A_PUSH_MAX_PAYLOAD_BYTES` | `262144` | `262144` *(256 KB)* | **Maximum signed outbound webhook payload size** before safe summary truncation. |
| `A2A_PUSH_RATE_LIMIT_PER_MIN` | `60` | `60` | **Max outbound deliveries per host per minute** (paired with a 5-failure/60s circuit breaker). |
| `A2A_MAX_REQUEST_BYTES` | `2097152` | `2097152` *(2 MB)* | **Hard inbound JSON-RPC request size ceiling** (`413 PAYLOAD_TOO_LARGE` when exceeded). |
| `A2A_MAX_CONCURRENT_TASKS` | `8` | `8` | **Max simultaneous in-flight A2A tasks per agent** (`429 RATE_LIMITED` backpressure). |
| `A2A_TIMEOUT_DISCOVERY_SECONDS` | `5.0` | `5` | **Timeout (seconds)** when fetching `/.well-known/agent-card.json`. |
| `A2A_TIMEOUT_VALIDATION_SECONDS` | `120.0` | `120` | **Base timeout (seconds)** for `adk-validation-agent` calls (auto-extended when local Ollama fallback is configured). |
| `A2A_TIMEOUT_RAG_SECONDS` | `90.0` | `90` | **Base timeout (seconds)** for `adk-rag-agent` calls (auto-extended when local Ollama fallback is configured). |
| `A2A_STREAM_HEARTBEAT_SECONDS` | `15.0` | `15` | **SSE keep-alive heartbeat interval (seconds)** preventing reverse proxies from closing long-running streams. |
| `A2A_TASK_RETENTION_HOURS` | `168` | `168` *(7 days)* | **Retention window (hours)** for terminal rows in `agent.a2a_tasks` before startup TTL pruning. |
| `A2A_CARD_CACHE_TTL_SECONDS` | `300.0` | `300` *(5 min)* | **In-process Agent Card discovery cache TTL (seconds)** in `integrations/a2a_client.py`. |

**Sample `.env` Block (A2A Protocol v1.0+ & Push Notifications):**
```dotenv
A2A_ENABLED=true
A2A_VALIDATION_ENABLED=true
A2A_RAG_ENABLED=true
A2A_FALLBACK_LOCAL=true
A2A_ORCHESTRATOR_URL=http://127.0.0.1:8000/a2a/v1/orchestrator
A2A_VALIDATION_URL=http://127.0.0.1:8000/a2a/v1/validation
A2A_RAG_URL=http://127.0.0.1:8000/a2a/v1/rag
A2A_PUBLIC_BASE_URL=
A2A_SERVE_AGENTS=orchestrator,validation,rag
A2A_AUTH_MODE=hmac
A2A_SERVICE_SECRET=
A2A_JWT_JWKS_URL=
A2A_JWT_PUBLIC_KEY=
A2A_JWT_ISSUER=invoice-auditor
A2A_PUSH_NOTIFICATIONS_ENABLED=true
A2A_PUSH_ALLOWED_HOSTS=
A2A_PUSH_DEFAULT_URL=
A2A_PUSH_DEFAULT_TOKEN=
A2A_PUSH_TIMEOUT_SECONDS=5
A2A_PUSH_MAX_RETRIES=3
A2A_PUSH_MAX_SUBSCRIPTIONS=50
A2A_PUSH_MAX_PAYLOAD_BYTES=262144
A2A_PUSH_RATE_LIMIT_PER_MIN=60
A2A_MAX_REQUEST_BYTES=2097152
A2A_MAX_CONCURRENT_TASKS=8
A2A_TIMEOUT_DISCOVERY_SECONDS=5
A2A_TIMEOUT_VALIDATION_SECONDS=120
A2A_TIMEOUT_RAG_SECONDS=90
A2A_STREAM_HEARTBEAT_SECONDS=15
A2A_TASK_RETENTION_HOURS=168
A2A_CARD_CACHE_TTL_SECONDS=300
```

### 13.1 Setup Steps: A2A Authentication & Outbound Push Webhooks

Single-container local development works out of the box (`A2A_AUTH_MODE=hmac` with an ephemeral runtime key). Follow the steps below when deploying **multi-replica production**, integrating an **OIDC Identity Provider**, or receiving **real-time outbound push webhooks**.

#### Option A — Shared HMAC-SHA256 Secret (Multi-Replica / Service-to-Service)
1. Generate a 256-bit (32-byte) secret:
   ```bash
   openssl rand -hex 32
   ```
2. Set the exact same secret in `.env` (or your secrets manager) on every replica:
   ```dotenv
   A2A_AUTH_MODE=hmac
   A2A_SERVICE_SECRET=<64-hex-char-secret>
   A2A_JWT_ISSUER=invoice-auditor
   ```
3. Restart `agent`: `docker compose up -d --force-recreate agent`.

#### Option B — OIDC / Asymmetric JWT (`RS256` / `ES256`)
1. Register an application/client in your Identity Provider (Microsoft Entra ID, Okta, Auth0, Keycloak, or AWS Cognito) and note:
   - **JWKS URI** (e.g., `https://login.microsoftonline.com/<tenant-id>/discovery/v2.0/keys` or `https://<domain>/.well-known/jwks.json`)
   - **Issuer (`iss`) URL** (e.g., `https://login.microsoftonline.com/<tenant-id>/v2.0`)
2. Configure scopes/roles on tokens issued to callers (`validation:run`, `rag:query`, `orchestrator:run`, `email:write`, `admin`).
3. Set in `.env`:
   ```dotenv
   A2A_AUTH_MODE=jwt
   A2A_JWT_JWKS_URL=https://<your-idp>/.well-known/jwks.json
   A2A_JWT_ISSUER=https://<your-idp>/
   # Optional: set A2A_JWT_PUBLIC_KEY instead of JWKS_URL for an air-gapped static PEM public key
   ```
4. If exposing Agent Cards behind an external reverse proxy/ingress, also set `A2A_PUBLIC_BASE_URL=https://auditor.yourcompany.com` so `/.well-known/agent-card.json` advertises the public HTTPS origin.
5. Restart `agent` and verify: `curl -s http://localhost:8000/.well-known/agent-card.json | python3 -m json.tool`.

#### Option C — Outbound Push Notifications (SSRF-Hardened Webhooks)
1. **Public HTTPS receiver (e.g., Slack/PagerDuty/ERP gateway):** Works automatically without allowlisting. Either:
   - Set a default global webhook in `.env`:
     ```dotenv
     A2A_PUSH_NOTIFICATIONS_ENABLED=true
     A2A_PUSH_DEFAULT_URL=https://hooks.yourcompany.com/invoice-events
     A2A_PUSH_DEFAULT_TOKEN=<shared-verification-token>
     ```
   - **Or** register subscriptions dynamically at runtime via `POST /a2a/push/subscriptions` (requires an admin Bearer token).
2. **Private / internal / HTTP webhook receiver (e.g., private intranet or local receiver):** Because the SSRF guard blocks loopback, private RFC1918/CGNAT IPs, and plaintext HTTP by default, explicitly allowlist the hostname:
   ```dotenv
   A2A_PUSH_ALLOWED_HOSTS=webhook-receiver.internal,hooks.company.local
   ```
3. **Verify on your receiver:** Inspect the `X-A2A-Notification-Token` header (when configured) and verify the `X-A2A-Signature` HMAC-SHA256 signature over the raw request body. Check supported events anytime via `GET /a2a/push/events`.

---

## 14. Automated Tests, Verification & Quick Commands

### Automated Test Suites (26 Dedicated A2A Tests + Full Regression Parity)

| Suite | File | Tests | What It Verifies |
|---|---|---|---|
| **Protocol & Security Unit** | [tests/unit/test_a2a_protocol.py](../../tests/unit/test_a2a_protocol.py) | **9** | All 9 discovery endpoints (v1.0 + v0.3 legacy, zero redirects, ETag `304`, `streaming=true`, `pushNotifications=true`), Authenticated Extended Cards (v1.0 & v0.3), Bearer auth (HMAC/JWT/expired/wrong-aud/401) & skill/agent RBAC (`403`), `413` payload cap, strict Pydantic schemas + binary/base64 rejection + `INCOMING_DIR` path confinement, SSRF push URL guard + HMAC webhook signing/replay, typed error mapping + secret redaction, `sessionId`↔`contextId` + `referenceTaskIds` + `historyLength` + `ListTasks` + Push CRUD across agents, full inline `SendMessage` push + REST `/a2a/push/*` + invoice lifecycle webhooks + delivery audit log |
| **PostgreSQL Task Store Unit** | [tests/unit/test_a2a_task_store.py](../../tests/unit/test_a2a_task_store.py) | **4** | `TaskStore` CRUD/listing/idempotency keys, ordered `a2a_task_events` replay & TTL pruning, `PushConfigStore` hashed tokens & `ActiveTaskCancelRegistry`, real PostgreSQL DDL/DML queries against stub pool |
| **ADK & Orchestrator Unit** | [tests/unit/test_a2a_agents.py](../../tests/unit/test_a2a_agents.py) | **8** | `BedrockRouterLiteLLMClient` Bedrock primary + Ollama failover (zero Gemini keys), ADK `McpToolset` least-privilege tool discovery + dynamic headers + persona sync, `adk-validation-agent` SSE + 3 skills + `ErpUnavailableError` (`-32053`), `adk-rag-agent` reflection-gated SSE (zero draft leak!) + retry + Redis cache + `low_confidence` no-cache + SQL→RAG fallback, `lg-invoice-auditor` HITL `input-required` → `manual_review` v2 → `approve` → `completed` + multi-hop query, circuit breaker (5 failures → open) + `A2A_FALLBACK_LOCAL` + `A2A_ENABLED=false` parity, FastAPI `POST /query/stream` SSE, `SubscribeToTask` SSE + `CancelTask` + `429` backpressure + real HTTP HMAC-signed push webhook + `A2A_SERVE_AGENTS` scale-out |
| **Live Container Integration** | [tests/integration/test_a2a_live.py](../../tests/integration/test_a2a_live.py) | **5** | Live `GET /health` (`a2a=true`, `mcp=true`), all 9 live discovery paths zero redirects, live `401 UNAUTHORIZED` auth enforcement across all 3 agents, live `POST /query/stream` SSE executing Google ADK RAG over A2A, live PostgreSQL `agent.a2a_tasks` / `agent.a2a_task_events` / `agent.a2a_push_configs` persistence |

### Complete A2A URL Directory & Purpose Reference

| URL | Method | Auth | Purpose |
|---|---|---|---|
| `http://localhost:8000/.well-known/agent-card.json` | `GET` | Public | Canonical A2A v1.0+ root Agent Card (`lg-invoice-auditor`) with `ETag` caching |
| `http://localhost:8000/.well-known/agent.json` | `GET` | Public | Legacy A2A v0.3 root Agent Card alias (identical JSON, zero redirects) |
| `http://localhost:8000/a2a/v1/agents` | `GET` | Public | A2A Agent Registry listing all 3 agents, frameworks, active status, URLs & skill IDs |
| `http://localhost:8000/a2a/v1/orchestrator/.well-known/agent-card.json` *(and `agent.json`)* | `GET` | Public | Public Agent Card for `lg-invoice-auditor` (LangGraph Orchestrator) |
| `http://localhost:8000/a2a/v1/validation/.well-known/agent-card.json` *(and `agent.json`)* | `GET` | Public | Public Agent Card for `adk-validation-agent` (Google ADK Validation Specialist) |
| `http://localhost:8000/a2a/v1/rag/.well-known/agent-card.json` *(and `agent.json`)* | `GET` | Public | Public Agent Card for `adk-rag-agent` (Google ADK RAG Specialist) |
| `http://localhost:8000/a2a/v1/orchestrator` | `POST` | Bearer | Authenticated JSON-RPC 2.0 + SSE endpoint for `lg-invoice-auditor` (`GetExtendedAgentCard`, `SendMessage`, `SendStreamingMessage`, `GetTask`, `ListTasks`, `CancelTask`, `SubscribeToTask` + v0.3 aliases) |
| `http://localhost:8000/a2a/v1/validation` | `POST` | Bearer | Authenticated JSON-RPC 2.0 + SSE endpoint for `adk-validation-agent` |
| `http://localhost:8000/a2a/v1/rag` | `POST` | Bearer | Authenticated JSON-RPC 2.0 + SSE endpoint for `adk-rag-agent` |
| `http://localhost:8000/a2a/push/events` | `GET` | Public | Catalog of supported A2A & invoice lifecycle push event types + non-secret config status |
| `http://localhost:8000/a2a/push/subscriptions` | `GET` | Bearer | List global A2A & invoice lifecycle webhook subscriptions (tokens redacted) |
| `http://localhost:8000/a2a/push/subscriptions` | `POST` | Bearer (Write) | Register an SSRF-validated global webhook subscription |
| `http://localhost:8000/a2a/push/subscriptions/{subscription_id}` | `DELETE` | Bearer (Write) | Delete a global webhook subscription by ID |
| `http://localhost:8000/a2a/push/deliveries` | `GET` | Bearer | Inspect recent outbound push webhook delivery attempts & HTTP status codes |
| `http://localhost:8000/a2a/push/test` | `POST` | Bearer (Write) | Send an HMAC-SHA256 signed `push.test` ping to a webhook URL or subscription ID |
| `http://localhost:8000/query/stream` | `POST` | Internal | FastAPI SSE stream delegating to `adk-rag-agent` over A2A + FastMCP |
| `http://localhost:8020/health/live` | `GET` | Public | Standalone A2A gateway liveness probe (when running `uvicorn a2a_servers.gateway:app --port 8020`) |

### Copy-Paste Manual Verification Commands

> **Prerequisite for Authenticated A2A Calls:** If `A2A_SERVICE_SECRET` is blank in `.env`, the container generates an ephemeral in-memory secret. Set `A2A_AUTH_MODE=hmac` and `A2A_SERVICE_SECRET=$(openssl rand -hex 32)` in `.env` and run `docker compose up -d agent` so tokens minted below are verified identically from your terminal. On success, `GetExtendedAgentCard` (and v0.3 `agent/getAuthenticatedExtendedCard`) returns the card with `[Extended: ...]` operational metadata appended in `result.description`.

```bash
# ==============================================================================
# 1. Public Agent Cards, Registry & ETag 304 Caching (no auth required)
# ==============================================================================
curl -s http://localhost:8000/.well-known/agent-card.json | python3 -m json.tool
curl -s http://localhost:8000/.well-known/agent.json | python3 -m json.tool
curl -s http://localhost:8000/a2a/v1/agents | python3 -m json.tool

# Per-agent public cards (canonical v1.0 + legacy v0.3)
curl -s http://localhost:8000/a2a/v1/orchestrator/.well-known/agent-card.json | python3 -m json.tool
curl -s http://localhost:8000/a2a/v1/validation/.well-known/agent-card.json | python3 -m json.tool
curl -s http://localhost:8000/a2a/v1/rag/.well-known/agent-card.json | python3 -m json.tool

# Verify ETag conditional caching returns HTTP 304 Not Modified
ETAG=$(curl -sI http://localhost:8000/.well-known/agent-card.json | awk -F': ' 'tolower($1)=="etag"{print $2}' | tr -d '\r')
curl -i -s -H "If-None-Match: $ETAG" http://localhost:8000/.well-known/agent-card.json | head -n 6

# ==============================================================================
# 2. Verify Unauthenticated RPC Rejection (401 UNAUTHORIZED)
# ==============================================================================
curl -i -s -X POST http://localhost:8000/a2a/v1/orchestrator \
  -H "Content-Type: application/json" -H "A2A-Version: 1.0" \
  -d '{"jsonrpc":"2.0","id":"unauth-1","method":"GetExtendedAgentCard","params":{}}'

# ==============================================================================
# 3. Authenticated Extended Agent Cards (v1.0 & v0.3) Across All 3 Agents
# ==============================================================================
ORCH_TOKEN=$(docker compose exec -T agent /opt/venv/bin/python -c \
  "from a2a_servers.common.auth import mint_service_token; print(mint_service_token(subject='external_auditor', audience='lg-invoice-auditor'))")
VAL_TOKEN=$(docker compose exec -T agent /opt/venv/bin/python -c \
  "from a2a_servers.common.auth import mint_service_token; print(mint_service_token(subject='external_auditor', audience='adk-validation-agent'))")
RAG_TOKEN=$(docker compose exec -T agent /opt/venv/bin/python -c \
  "from a2a_servers.common.auth import mint_service_token; print(mint_service_token(subject='external_auditor', audience='adk-rag-agent'))")

# Orchestrator Extended Agent Card (A2A v1.0)
curl -s -X POST http://localhost:8000/a2a/v1/orchestrator \
  -H "Content-Type: application/json" -H "A2A-Version: 1.0" \
  -H "Authorization: Bearer $ORCH_TOKEN" \
  -d '{"jsonrpc":"2.0","id":"ext-orch","method":"GetExtendedAgentCard","params":{}}' | python3 -m json.tool

# Validation Extended Agent Card (legacy A2A v0.3 compat method)
curl -s -X POST http://localhost:8000/a2a/v1/validation \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $VAL_TOKEN" \
  -d '{"jsonrpc":"2.0","id":"ext-val","method":"agent/getAuthenticatedExtendedCard","params":{}}' | python3 -m json.tool

# RAG Extended Agent Card (A2A v1.0)
curl -s -X POST http://localhost:8000/a2a/v1/rag \
  -H "Content-Type: application/json" -H "A2A-Version: 1.0" \
  -H "Authorization: Bearer $RAG_TOKEN" \
  -d '{"jsonrpc":"2.0","id":"ext-rag","method":"GetExtendedAgentCard","params":{}}' | python3 -m json.tool

# ==============================================================================
# 4. Authenticated RPC Calls (ListTasks, SendMessage) & 403 RBAC Enforcement
# ==============================================================================
# List durable A2A tasks via JSON-RPC
curl -s -X POST http://localhost:8000/a2a/v1/orchestrator \
  -H "Content-Type: application/json" -H "A2A-Version: 1.0" \
  -H "Authorization: Bearer $ORCH_TOKEN" \
  -d '{"jsonrpc":"2.0","id":"list-1","method":"ListTasks","params":{"pageSize":10}}' | python3 -m json.tool

# Call adk-rag-agent via A2A SendMessage
curl -s -X POST http://localhost:8000/a2a/v1/rag \
  -H "Content-Type: application/json" -H "A2A-Version: 1.0" \
  -H "Authorization: Bearer $RAG_TOKEN" \
  -d '{"jsonrpc":"2.0","id":"ask-1","method":"SendMessage","params":{"message":{"messageId":"msg-1","role":"ROLE_USER","metadata":{"skill":"answer_audit_query"},"parts":[{"text":"How many invoices have been audited?"}]}}}' | python3 -m json.tool

# Verify 403 RBAC denial: readonly_client attempting write skill submit_hitl_decision
RO_TOKEN=$(docker compose exec -T agent /opt/venv/bin/python -c \
  "from a2a_servers.common.auth import mint_service_token; print(mint_service_token(subject='readonly_client', audience='lg-invoice-auditor'))")
curl -i -s -X POST http://localhost:8000/a2a/v1/orchestrator \
  -H "Content-Type: application/json" -H "A2A-Version: 1.0" \
  -H "Authorization: Bearer $RO_TOKEN" \
  -d '{"jsonrpc":"2.0","id":"rbac-1","method":"SendMessage","params":{"message":{"messageId":"msg-2","role":"ROLE_USER","metadata":{"skill":"submit_hitl_decision"},"parts":[{"text":"approve"}]}}}'

# ==============================================================================
# 5. A2A Push Notification Webhook Management (/a2a/push/*)
# ==============================================================================
# Supported push events & status (public)
curl -s http://localhost:8000/a2a/push/events | python3 -m json.tool

# List active webhook subscriptions & recent delivery attempts (Bearer auth)
curl -s -H "Authorization: Bearer $ORCH_TOKEN" http://localhost:8000/a2a/push/subscriptions | python3 -m json.tool
curl -s -H "Authorization: Bearer $ORCH_TOKEN" "http://localhost:8000/a2a/push/deliveries?limit=20" | python3 -m json.tool

# Register, test, and delete a webhook subscription (replace URL with an allowlisted HTTPS receiver)
curl -s -X POST http://localhost:8000/a2a/push/subscriptions \
  -H "Content-Type: application/json" -H "Authorization: Bearer $ORCH_TOKEN" \
  -d '{"name":"finance-ops","url":"https://webhook.example.com/a2a","events":["invoice.awaiting_review","invoice.approved","a2a.task.completed"],"token":"my-webhook-secret"}' | python3 -m json.tool
curl -s -X POST http://localhost:8000/a2a/push/test \
  -H "Content-Type: application/json" -H "Authorization: Bearer $ORCH_TOKEN" \
  -d '{"url":"https://webhook.example.com/a2a","token":"my-webhook-secret"}' | python3 -m json.tool
# Delete by subscription_id returned above:
# curl -s -X DELETE -H "Authorization: Bearer $ORCH_TOKEN" http://localhost:8000/a2a/push/subscriptions/<subscription_id>

# ==============================================================================
# 6. Live SSE Stream, Durable Postgres Tasks, Logs & Automated Test Suites
# ==============================================================================
# Stream live Audit Assistant stage updates + verified answer over SSE
curl -N -s -X POST http://localhost:8000/query/stream \
  -H "Content-Type: application/json" -H "Accept: text/event-stream" \
  -d '{"question":"How many invoices have been audited?"}'

# Inspect durable A2A tasks & events in PostgreSQL
docker compose exec -T postgres psql -U "$AGENT_DB_USER" -d "$POSTGRES_DB" \
  -c "SELECT task_id, agent_name, skill_id, state, invoice_id, updated_at FROM agent.a2a_tasks ORDER BY created_at DESC LIMIT 10;"
docker compose exec -T postgres psql -U "$AGENT_DB_USER" -d "$POSTGRES_DB" \
  -c "SELECT subscription_id, name, url, events, active FROM agent.a2a_push_subscriptions;"

# Watch dedicated real-time A2A audit logs
tail -f logs/a2a/*.log

# Run A2A unit & live integration suites
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_a2a_protocol.py tests/unit/test_a2a_task_store.py tests/unit/test_a2a_agents.py -v
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/integration/test_a2a_live.py -v
```

---

## 15. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Dedicated Specialist Microservices** | All 3 A2A agents (`orchestrator`, `validation`, `rag`) mount inside `agent:v2.3.1` by default (horizontally splittable via `A2A_SERVE_AGENTS`). | Add optional Compose/Helm deployment overrides to run `adk-validation-agent` and `adk-rag-agent` as independently auto-scaled pods. |
| **Dead-Letter Queue for Push Webhooks** | Failed outbound push webhooks retry with exponential backoff up to `A2A_PUSH_MAX_RETRIES`, then log and drop. | Persist permanently failed webhook deliveries in PostgreSQL (`agent.a2a_push_dlq`) with an admin replay endpoint. |
| **Automatic Task & Event Retention Cleanup** | `A2A_TASK_RETENTION_HOURS` is configured, while historical rows remain in `agent.a2a_tasks` / `agent.a2a_events`. | Run a periodic background cleanup sweep to delete terminal A2A tasks/events older than the retention window. |
| **mTLS / Key Rotation for OIDC & HMAC** | Supports single `A2A_SERVICE_SECRET` or OIDC JWKS verification. | Support dual active HMAC secrets (`current` + `previous`) for zero-downtime secret rotation across multi-replica pods. |
