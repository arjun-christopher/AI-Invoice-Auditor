# LangGraph Workflow Orchestration & Durable Checkpointing Guide

> **Audience:** Written for anyone—including non-technical reviewers who want a clear mental picture of how the entire invoice pipeline connects together, and engineers who want to understand the graph topology, state contracts, error boundaries, thread IDs, and PostgreSQL checkpoint durability.

---

## 1. Why LangGraph? (in Plain English)

Processing an international invoice is not a simple one-step script—it has **branches** (PDF vs DOCX vs PNG; English vs foreign language; duplicate vs new; SQL vs RAG), **loops** (human manual review up to 3 times; RAG reflection retry), **long pauses** (waiting hours or days for a human auditor to click Approve), and **failure recovery** (corrupt PDFs go to `failed/`; ERP outages pause in `validation_error` for later revalidation).

**LangGraph** turns that complex business process into a visual, deterministic **state machine** composed of **1 Main Graph** driving **4 clean Subgraphs**:
1. **Subgraph 1 — Ingestion:** File checksum → e-mail metadata → duplicate guard → extract → detect language → translate → parse structured JSON → single Postgres write → archive file.
2. **Subgraph 2 — Validation + Human-in-the-Loop:** Apply corrections → data validation (`rules.yaml`) → business validation (`mock-erp`) → generate JSON/HTML report → **pause (`interrupt()`)** → loop on manual review (max 3) or finalize (`approved` / `rejected` / `auto_rejected`).
3. **Subgraph 3 — RAG Indexing:** Load finalized invoice + report from Postgres → chunk & embed → upsert into Qdrant → bump Redis cache generation.
4. **Subgraph 4 — Query (SQL / RAG):** Normalize question → check Redis cache → route SQL vs RAG → guarded SQL or retrieve/augment/generate/reflect → cache verified answer.

**Why PostgreSQL Checkpointing (`PostgresSaver`)?**
Every step saves a snapshot into PostgreSQL's `agent` schema. When Subgraph 2 hits `interrupt()`, the workflow freezes safely on disk—if the `agent` container restarts overnight, the exact paused invoice wakes back up the instant the auditor submits a decision!

---

## 2. Where Everything Lives in the Project

```text
.
├── workflows/
│   ├── main_graph.py               # Master graph connecting all 4 subgraphs + load_for_revalidation
│   ├── runner.py                   # Single facade used by API & monitor (thread IDs, locks, invoke, resume, ask, reindex)
│   ├── state.py                    # JSON-only TypedDict state schemas (Common, Ingestion, Validation, Indexing, Query, Main)
│   ├── common.py                   # @guarded error boundary (re-raises GraphBubbleUp!) & ok_or_fail conditional router
│   ├── checkpointer.py             # PostgresSaver bound to the `agent` schema pool (idempotent setup())
│   ├── ingestion/{graph,nodes}.py  # Subgraph 1 (14 nodes: PDF, DOCX, image, TXT)
│   ├── validation/{graph,nodes}.py # Subgraph 2 (8 nodes; delegates via A2A SSE to ADK adk-validation-agent)
│   ├── indexing/{graph,nodes}.py   # Subgraph 3 (5 nodes; mcp-rag FastMCP)
│   └── query/{graph,nodes}.py      # Subgraph 4 (14 nodes; local fallback to A2A SSE ADK adk-rag-agent)
├── docs/diagrams/
│   ├── langgraph.svg               # Clean vector diagram of Main Graph + all 4 subgraphs (42 nodes)
│   └── langgraph.mmd               # Full auto-generated Mermaid flowchart of all nodes and edges
└── tests/
    └── integration/
        ├── test_graph_wiring.py    # 14 end-to-end compiled graph tests
        ├── test_graph_wiring.log   # Detailed grouped log
        ├── test_persona_pipeline.py# End-to-end real-agent graph tests verifying all 11 personas
        ├── test_postgres_live.py   # Live PostgresSaver interrupt & resume across separate compiled graph instances
        └── test_postgres_live.log  # Detailed grouped log
```

---

## 3. Master Graph Architecture

*(View every individual node and conditional edge in [langgraph.svg](../diagrams/langgraph.svg) or [langgraph.mmd](../diagrams/langgraph.mmd).)*

```mermaid
flowchart LR
    START(["START"]) -->|"mode = ingest"| ING["Subgraph 1:\nIngestion (14 nodes)"]
    START -->|"mode = revalidate"| LOAD["load_for_revalidation\n(Postgres -> fresh cycle=0)"]
    START -->|"mode = query"| QRY["Subgraph 4:\nQuery SQL/RAG (14 nodes)"]

    ING -->|"status == extracted"| VAL["Subgraph 2:\nValidation + HITL (8 nodes)"]
    ING -->|"duplicate / failed"| END(["END"])
    LOAD -->|"status == extracted"| VAL
    LOAD -->|"validation_error"| END

    VAL -->|"approved / rejected /\nauto_rejected"| IDX["Subgraph 3:\nRAG Indexing (5 nodes)"]
    VAL -->|"validation_error"| END
    IDX --> END
    QRY --> END
```

---

## 4. Detailed Script-by-Script Walkthrough

### A. `workflows/state.py` — Clean State Boundaries & Serialization Rules
- Each subgraph owns its own `TypedDict(..., total=False)` (`IngestionState`, `ValidationState`, `IndexingState`, `QueryState`), and `MainState` is their union. LangGraph copies shared keys in and out by exact key name.
- **Rule 1 — JSON-compatible values only:** Every Pydantic model is converted via `model.model_dump(mode="json")` before returning from a node (converting `Decimal` to exact strings and `date` to ISO strings) and re-validated via `Model.model_validate(...)` when read. That guarantees `msgpack`/JSON checkpointing never fails or loses precision.
- **Rule 2 — Zero `operator.add` reducers on shared lists:** Because a compiled subgraph returns its *entire* final state back to the parent, using `operator.add` on `errors` would duplicate every error! Nodes explicitly extend lists (`{"errors": [*state.get("errors", []), new]}`).

### B. `workflows/common.py` — `@guarded` Error Boundary & `ok_or_fail`
- **`@guarded(step, status_key, fail_value, errors_key)`:** Wraps workflow nodes so unexpected runtime errors become structured `ErrorRecord` dicts (`{step, error_type, message, at}`) and route cleanly to the subgraph's failure handler (`handle_failure`, `validation_failed`, `index_failed`, `query_failed`) instead of crashing the worker thread.
- **Crucial `GraphBubbleUp` pass-through:** Line 43 explicitly catches and re-raises `langgraph.errors.GraphBubbleUp` (the base class of `GraphInterrupt`). Without that line, `@guarded` would accidentally swallow `interrupt()` and break Human-in-the-Loop!

### C. `workflows/runner.py` — Single Facade for Thread IDs, Locking & Resuming
Nobody outside `runner.py` ever touches LangGraph thread IDs or `Command(resume=...)`:

| Entrypoint | Mode | Thread ID Pattern | Special Behavior |
|---|---|---|---|
| `ingest_file(path)` | `"ingest"` | `inv-<invoice_id>` | Creates UUID, invokes main graph, stops cleanly at `human_decision` interrupt (or earlier on duplicate/failure). |
| `get_pending_review(invoice_id)` | *(read state)* | Lookup from DB | Inspects `graph.get_state(cfg, subgraphs=True)` including nested subgraph task interrupts for `type == "invoice_review"`. |
| `submit_decision(invoice_id, decision)` | *(resume)* | Existing `thread_id` | Acquires `invoice_lock(invoice_id)`, re-verifies pending interrupt inside lock, resumes with `Command(resume=decision.model_dump(mode="json"))`. |
| `revalidate(invoice_id, ...)` | `"revalidate"` | `inv-<invoice_id>-r<8-hex>` | Checks allowed status (`approved`/`rejected`/`auto_rejected`/`validation_error`), acquires lock, saves new `thread_id` & `revalidate` feedback row, runs fresh validation. |
| `ask(question, ...)` | `"query"` | `q-<uuid>` | When `A2A_ENABLED` and `A2A_RAG_ENABLED` are true, delegates to Google ADK `adk-rag-agent` over A2A SSE (falling back to local LangGraph Subgraph 4 with `durability="exit"` only on `A2ATransportError` or when A2A is disabled). |
| `ask_stream(question, ...)` | `"query"` (SSE) | `q-<uuid>` | Streams live Google ADK stage events (`routing`, `retrieving`, `augmenting`, `generating`, `reflecting`, `completed`) and the final reflection-gated `QueryResponse` to `POST /query/stream`. |
| `reindex(invoice_id)` | *(direct Subgraph 3)* | *(stateless)* | Invokes `build_indexing_graph()` directly from PostgreSQL—no re-extraction, no re-translation. |

### D. `workflows/checkpointer.py` — Working Memory vs Permanent Audit Record
- `create_checkpointer()` binds `PostgresSaver(get_checkpointer_pool())` (pool pinned to `search_path=agent`, `autocommit=True`, `prepare_threshold=0`) and runs idempotent `saver.setup()`, creating `agent.checkpoints`, `agent.checkpoint_blobs`, `agent.checkpoint_writes`, and `agent.checkpoint_migrations`.
- **Important Viva Distinction:** Checkpoints in `agent.*` are serialized working memory for resuming paused workflows (they may be pruned after completion); the queryable business record lives permanently in typed relational tables in `audit.*`.

### E. How LangGraph Collaborates With Google ADK (via A2A v1.0+) & FastMCP (via Streamable HTTP)
- Every subgraph node keeps LangGraph state transitions, conditional routing, `@guarded` error boundaries, `PostgresSaver` checkpoints, atomic `audit.*` writes, and Human-in-the-Loop `interrupt()` strictly inside LangGraph, while combining **A2A Protocol v1.0+ delegation to Google ADK specialists** with **Streamable HTTP FastMCP tool/prompt invocation**:
  - **Subgraph 1 (`workflows/ingestion/nodes.py`)** → `mcp-document` (`/mcp/v1/document`) using least-privilege roles (`monitor_agent`, `extractor_agent`, `language_agent`, `translation_agent`, `parsing_agent`, `ingestion_agent`).
  - **Subgraph 2 (`workflows/validation/nodes.py`)** → When `A2A_ENABLED` and `A2A_VALIDATION_ENABLED` are true, `prepare_validation` delegates the entire read/validate/build phase (corrections overlay → data validation → ERP business validation → report synthesis) to Google ADK **`adk-validation-agent`** (`/a2a/v1/validation`) over A2A SSE via `integrations/a2a_client.py`, caching `a2a_validation_bundle` in `ValidationState` for downstream nodes (falling back to local `mcp-validation` calls only on transient `A2ATransportError`). LangGraph retains **sole ownership** of atomic DB writes (`val.persist_report_and_invalidate`), `human_decision` (`interrupt()`), `record_feedback`, and `finalize`.
  - **Subgraph 3 (`workflows/indexing/nodes.py`)** → `mcp-rag` (`/mcp/v1/rag`, `rag.index_invoice`, role `indexing_agent`) as a single atomic MCP call—zero raw embeddings cross MCP or enter checkpoints.
  - **Subgraph 4 (`workflows/query/nodes.py` & `runner.ask` / `runner.ask_stream`)** → When `A2A_ENABLED` and `A2A_RAG_ENABLED` are true, delegates Audit Assistant queries to Google ADK **`adk-rag-agent`** (`/a2a/v1/rag`) over reflection-gated A2A SSE (which in turn invokes `mcp-rag` via ADK `McpToolset`); falls back cleanly to local LangGraph Subgraph 4 on `A2ATransportError` or when `A2A_ENABLED=false`.
  - **External A2A Orchestrator Exposure (`a2a_servers/langgraph/orchestrator_executor.py`):** Exposes LangGraph itself as `lg-invoice-auditor` (`/a2a/v1/orchestrator`), mapping `interrupt()` directly to A2A `TASK_STATE_INPUT_REQUIRED` so external A2A clients can submit HITL decisions on the paused `taskId`.
- See the **[A2A Protocol v1.0+ & Hybrid Multi-Framework Architecture Guide](a2a_protocol.md)** and **[FastMCP Tool, Prompt & Resource Plane Guide](mcp_tool_plane.md)** for full protocol details.

---

## 5. Automated Tests & Grouped Logs

- **Graph Wiring Suite:** [tests/integration/test_graph_wiring.py](../../tests/integration/test_graph_wiring.py) (14 end-to-end tests) → [tests/integration/test_graph_wiring.log](../../tests/integration/test_graph_wiring.log)
- **Live PostgreSQL Checkpointer Test:** [tests/integration/test_postgres_live.py](../../tests/integration/test_postgres_live.py) (`test_langgraph_postgres_checkpointer_interrupt_and_resume_across_instances`) → [tests/integration/test_postgres_live.log](../../tests/integration/test_postgres_live.log)

### All 14 End-to-End Scenarios Verified in `test_graph_wiring.py`
1. Clean invoice → `approve` recommendation → derives `vendor_id` from PO → approve → Qdrant upsert + Redis cache bump.
2. German overpriced invoice → `manual_review` (`price_mismatch`) → 5 corrections → v2 recommends `approve` (original extracted price untouched!) → approve.
3. Wrong currency (`USD` vs `EUR` PO) → recommends `reject` (`currency_mismatch`).
4. Low translation confidence (`0.80 < 0.95`) → blocks auto-approve (`manual_review`).
5. E-mail metadata `.json` linked automatically to matching attachment.
6. Duplicate file bytes under a renamed filename → skipped (`status="duplicate"`, extractor called only once!).
7. Extraction failure (`corrupt pdf`) → `status="failed"`, moved to `failed/`; retrying exact same bytes later succeeds!
8. Bounded manual review loop (`max_review_cycles=3`) → 4 reports generated, 4th `manual_review` → `auto_rejected`, further decisions rejected (`NotAwaitingReviewError`).
9. `mock-erp` outage → `status="validation_error"` (never approved!) → ERP restored → `runner.revalidate()` succeeds on fresh `thread_id`.
10. Revalidation refused while `awaiting_review` (`NotAwaitingReviewError`).
11. Corrections rejected unless `action="manual_review"` & unknown field paths rejected.
12. Query paths: RAG → Redis cache hit → SQL path → unsafe `DELETE` SQL automatically falls back to RAG.
13. RAGAS reflection fails twice → rewrites query & retrieves twice → returns `low_confidence=True` and **never caches** in Redis.
14. Empty/whitespace question fails politely (`"Sorry, ..."`).

### Real Log Excerpt from `tests/integration/test_graph_wiring.log`

```text
2026-11-20 04:55:27 | INFO    | test_graph_wiring | --- RUN: test_price_deviation_needs_review_and_correction_fixes_it ---
2026-11-20 04:55:27 | INFO    | workflows.ingestion.nodes | language de (0.99, hint=None)
2026-11-20 04:55:27 | INFO    | workflows.ingestion.nodes | translated de -> en (confidence 0.97)
2026-11-20 04:55:27 | INFO    | workflows.validation.nodes | ERP validation: 1 finding(s)
2026-11-20 04:55:27 | INFO    | workflows.validation.nodes | report v1 for 7bfc039b-...: manual_review
2026-11-20 04:55:27 | INFO    | workflows.validation.nodes | manual review by tester with 5 correction(s); re-validating
2026-11-20 04:55:27 | INFO    | workflows.validation.nodes | ERP validation: 0 finding(s)
2026-11-20 04:55:27 | INFO    | workflows.validation.nodes | report v2 for 7bfc039b-...: approve
2026-11-20 04:55:27 | INFO    | workflows.validation.nodes | invoice 7bfc039b-... final decision: approved
2026-11-20 04:55:27 | INFO    | workflows.indexing.nodes | indexed 2 chunks for 7bfc039b-...
2026-11-20 04:55:27 | INFO    | test_graph_wiring | PASS: test_price_deviation_needs_review_and_correction_fixes_it
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/integration/test_graph_wiring.py tests/integration/test_postgres_live.py -v
```

---

## 6. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Dead-Letter & Auto-Retry Worker** | Transient LLM/ERP failures mark an invoice `failed` or `validation_error` for manual re-validation. | Add an optional background retry policy with exponential backoff for transient infrastructure errors before surfacing to reviewers. |
| **Node-Level Latency Budgets** | Nodes run sequentially per invoice with per-tool timeouts and `@guarded` wrappers. | Add configurable per-subgraph wall-clock budgets and Prometheus histograms per LangGraph node name for bottleneck tracking. |
| **Checkpoint Pruning** | `PostgresSaver` stores every state transition indefinitely in `agent.checkpoints`. | Add a scheduled archival/pruning utility to compact checkpoints for finalized (`approved`/`rejected`) invoices older than N days. |
| **Multi-Invoice Batch Fan-Out** | `FolderMonitor` processes up to `MAX_CONCURRENT_INVOICES` via thread pool inside a single `agent` process. | Support an optional queue-backed worker mode (Redis Streams / SQS) so multiple Kubernetes `agent` replicas consume invoices cooperatively. |
