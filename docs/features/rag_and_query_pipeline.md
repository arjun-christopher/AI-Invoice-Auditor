# RAG & Natural-Language Q&A Pipeline Guide (All 7 Sub-Agents)

> **Audience:** Written for anyone—including non-technical finance reviewers and AI engineers. It explains how the **Audit Assistant** answers questions about processed invoices accurately and fast without ever re-reading a PDF: common greetings/capability questions return instant built-in Assistant responses, structured questions (counts, totals, lists) run guarded read-only SQL directly on PostgreSQL, and explanatory questions ("why was invoice X flagged?") run a 5-stage RAG pipeline over Qdrant with RAGAS self-evaluation and automatic query rewriting.

---

## 1. Why a Hybrid SQL + RAG Pipeline? (in Plain English)

When a finance manager asks questions about audited invoices, those questions fall into two very different buckets:
- **Numbers, Counts & Lists:** *"How many invoices were rejected this month?"* · *"What is the total EUR spend for HafenLogistik GmbH?"* · *"List all invoices with a price mismatch."*
  - Semantic vector search (RAG) only fetches the top 4–8 text chunks—it **cannot** reliably count 200 invoices or sum exact currency amounts!
  - **Solution:** Route these questions directly to **guarded read-only PostgreSQL SQL** for 100% mathematically exact answers.
- **Explanations, Reasons & Content:** *"Why was invoice RE-2025-004 flagged?"* · *"What did the audit report say about SKU-302?"* · *"Summarize the vendor's discrepancy."*
  - SQL tables cannot easily search narrative report paragraphs or free-text invoice clauses!
  - **Solution:** Route these questions to **Qdrant semantic RAG**, synthesizing a cited `[1]`/`[2]` answer strictly from retrieved invoice and audit-report chunks, then self-grading it with **RAGAS**!

Nothing is ever re-extracted or re-OCR'd at query time—every answer comes strictly from PostgreSQL, Qdrant, Redis, and AWS Bedrock.

---

## 2. Where Everything Lives in the Project

```text
.
├── core_agents/rag_agents/
│   ├── chunking.py                 # Sub-agent 1: contextual headers (with status), enriched invoice+report docs, deterministic uuid5 point_id
│   ├── rag.py                      # Sub-agents 2, 4, 5, 6, 7: match_default_response, classify_question, extract_query_entities,
│   │                               #   retrieve (hybrid RRF + smart filtering), fetch_sql_context, build_augmented_context / rerank_and_build_context,
│   │                               #   answer_from_context, answer_from_rows, rewrite_query (with reflection scores), reflect (RAGAS Triad)
│   ├── sql_tool.py                 # Sub-agent 3: validate_sql (2-layer SQL Guard), run_readonly (5s RO txn), generate_sql,
│   │                               #   resolve_entities & fetch_structured_context (hybrid SQL+RAG context injection)
│   └── ragas_adapter.py            # GatewayRagasLLM (reflection_judge) & GatewayRagasEmbeddings (Titan/Cohere eval)
├── a2a_servers/adk/
│   └── rag_agent.py                # Google ADK BaseAgent + LoopAgent (`adk-rag-agent` at /a2a/v1/rag):
│                                   #   Reflection-gated SSE streaming, 2-layer Redis cache, SQL->RAG fallback, ADK McpToolset -> mcp-rag
├── mcp_servers/
│   └── rag_server.py               # FastMCP("mcp-rag") at /mcp/v1/rag: 10 rag.* tools + 12 dynamic MCP prompts (Streamable HTTP)
├── workflows/
│   ├── indexing/{graph,nodes}.py   # Subgraph 3: atomic Vector-Indexer call (rag.index_invoice via MCP; zero raw embeddings over HTTP)
│   ├── query/{graph,nodes}.py      # Subgraph 4: local LangGraph query fallback path when A2A_ENABLED=false or transient transport error
│   └── runner.py                   # Routes ask() & ask_stream() (POST /query & POST /query/stream) via adk-rag-agent over A2A SSE
├── config/
│   ├── pipeline.yaml               # rag.* tuning (chunk_size=800, overlap=120, top_k=12, rerank_top_n=5, hybrid_search, thresholds, hybrid_sql_context)
│   └── personas/                   # query_router, sql_analyst, sql_answer_analyst, rag_auditor, query_rewriter, reflection_judge (served via MCP)
├── prompts/                        # query_contextualize.md, query_router.md, sql_generation.md, sql_answer.md, rag_answer.md, query_rewrite.md (rendered via MCP)
└── tests/
    ├── unit/
    │   ├── test_rag_agents.py      # 16 comprehensive unit tests covering all 7 sub-agents + hybrid search, entity filtering, SQL context & reflection fix
    │   └── test_rag_agents.log     # Detailed grouped log
    └── integration/
        ├── test_graph_wiring.py    # End-to-end cache, SQL->RAG fallback, reflection retry & low_confidence tests
        └── test_persona_pipeline.py# End-to-end LiteLLM persona verification across SQL + RAG + Reflection retry
```

---

## 3. Complete Query Subgraph Flow

```mermaid
flowchart TD
    Q["User Question\n(+ optional invoice_id / vendor / chat history)"] --> PREP["prepare_query\nValidate non-empty & <= 1000 chars\nCheck built-in Assistant greetings/help\nContextualize follow-ups from FULL chat history\nBuild Redis SHA-256 cache_key"]
    PREP -->|Default greeting/help| AST["Return immediately\nanswer_source = 'assistant'\n(0 LLM / DB / Qdrant calls!)"]
    PREP -->|Audit query| CACHE{"Redis cache hit?"}
    CACHE -->|Yes| HIT["Return immediately\nanswer_source = 'cache'\n(0 LLM calls!)"]
    CACHE -->|No| ROUTE["2. Query Router Agent\nRegex shortcuts -> else LLM (Nova 2 Lite)\nError fallback -> 'rag'"]

    ROUTE -->|"sql"| GSQL["3a. Text-to-SQL (Haiku 4.5)\nsql_analyst persona"]
    GSQL -->|Error| RET
    GSQL --> ESQL["3b. SQL Safety Guard + Read-Only Exec\nLayer 1: regex whitelist + LIMIT 200\nLayer 2: audit_reader RO txn + 5s timeout"]
    ESQL -->|"Unsafe / DB Error"| RET
    ESQL -->|OK| ASQL["3c. SQL Answer (Nova 2 Lite)\nsql_answer_analyst persona"]
    ASQL --> SAVE["cache_answer -> Redis (TTL 24h)\nrag:answer:<sha256> & llm:{sha256(prompt)}"]

    ROUTE -->|"rag"| RET["4. Hybrid Retrieval & Entity Resolution\nAuto-extract INV/PO/VEND/SKU/file/status\nResolve entities via audit_reader (RO)\nQdrant Hybrid Dense + Sparse BM25/IDF RRF (top_k=12, min_dense_score=0.20)\n+ Optional Hybrid SQL Context Injection"]
    RET --> AUG["5. Augmentation Agent\nDedup -> optional litellm.rerank (min_rerank_score=0.15)\nDiversity cap (max 3/invoice) -> Top 5 + [1] SQL context\nStore exact context_chunks for RAGAS"]
    AUG --> GEN["6. Generation Agent\nEmpty ctx -> NOT_FOUND (0 LLM calls)\nCheck llm:{sha256(prompt)} -> else Command R+\nStrict entity separation + <=250 words"]
    GEN --> REF["7a. Reflection Agent (RAGAS Triad)\nGrades EXACT context_chunks passed to generate()\nFaithfulness >= 0.70 | Context Rel >= 0.50 | Answer Rel >= 0.70"]
    REF -->|Passed| SAVE
    REF -->|"Failed & attempts < 2"| RW["7b. Query Rewriter (Nova 2 Lite)\nReceives failed RAGAS scores -> new search_query"]
    RW --> RET
    REF -->|"Failed & attempts >= 2"| LOW["low_confidence = True\nReturn answer + scores (NEVER cached!)"]
```

---

## 4. Detailed Walkthrough of All 7 Sub-Agents

### Multi-Turn Conversation Contextualization (`core_agents/rag_agents/rag.py → contextualize_question`)
- **Why it matters:** Follow-up questions like *"Give me the line items for all of them"*, *"What about the second one?"*, or *"Why was it rejected?"* cannot be answered reliably without resolving pronouns and shorthand against earlier turns.
- **End-to-End History Forwarding:** The Audit Assistant UI (`3_Audit_Assistant.py` → `views.start_query_job` → `api.ask`) forwards up to the last 10 completed chat turns in `POST /query` (`QueryRequest.history`, optional for backwards compatibility).
- **Full-Context Standalone Rewriting + Completeness Guard:** In `prepare_query`, `needs_contextualization()` checks whether the question genuinely depends on earlier turns (pronouns, demonstratives, external back-references, or short fragments). Self-contained queries (explicit IDs, SQL aggregates, or broad multi-invoice questions) bypass rewriting so they hit Redis directly with zero extra LLM calls; immediate verbatim duplicate turns are stripped via `effective_chat_history()` (except iterative prompts like *"tell me more"*). When contextualization runs, `contextualize_question()` uses `LLM_FAST_MODEL` (`prompts/query_contextualize.md` + `query_rewriter` persona) to resolve every pronoun/reference into a complete standalone question before caching, routing, SQL generation, hybrid retrieval, and RAGAS reflection.
  - On plural follow-ups (`"all of them"`, `"those"`, `"both"`, `"each"`), a deterministic completeness guard verifies that every invoice number / filename listed in the prior assistant turn is carried into the standalone question—preventing partial-context answers.
  - If the LLM is unavailable, a deterministic entity carry-over fallback appends all identifiers from recent turns.
- **Multi-Invoice Retrieval & Prompt Context:** Both Qdrant payload filtering (`MatchAny` over multiple `invoice_nos`/`po_numbers`/`file_names`) and `sql_tool.fetch_structured_context()` (up to 10 entities) scale `top_k` and `rerank_top_n` automatically when multiple invoices are referenced. For genuine contextualized follow-ups (`was_contextualized=True`), `prompts/rag_answer.md` also receives the recent `chat_context` reference alongside verified audit blocks (`max_tokens=1200`); standalone questions omit `chat_context` so `llm:{sha256(prompt)}` remains deterministic across turns.

### Sub-Agent 1 — Indexing & Contextual Chunking (`core_agents/rag_agents/chunking.py` + `workflows/indexing/`)
- **Why two enriched documents per invoice (`source_type`)?** A question like *"Why was RE-2025-004 flagged?"* is answered by the **audit report**, not just the original invoice PDF. `build_documents()` creates:
  1. `source_type="invoice"` — structured header block (`invoice_no`, `invoice_id`, `vendor`, `vendor_id`, `PO`, `date`, `subtotal`, `tax`, `total`, `status`, `final_decision`, `file_name`, email sender/subject) + formatted line items + full English text.
  2. `source_type="report"` — invoice/PO/vendor/file header, `status`, recommendation, final decision + reason, executive summary, reasons list, **enriched discrepancies** (including `source`, `field_name`, `line_no`, `invoice_value` vs `erp_value`, `deviation_pct`, `tolerance_pct`), **ERP PO & SKU GST snapshot**, and **human review feedback/corrections**.
- **Contextual Chunk Headers (Including `Status`) & Deterministic IDs:** Uses section-aware `RecursiveCharacterTextSplitter(chunk_size=800, chunk_overlap=120)`. **Every** chunk (including chunks `1, 2, ...`) is prefixed with a compact contextual header:
  `[Invoice <no> | PO <po> | Vendor <name> (<id>) | File <file> | Status <status> | Source <invoice|report>]`
  so downstream chunks never lose entity or status identity. Every chunk gets a deterministic `uuid5(POINT_NAMESPACE, f"{invoice_id}:{source_type}:{chunk_no}")` and stores full metadata (`invoice_no`, `po_number`, `vendor_id`, `file_name`, `status`, `vendor_lower`) in Qdrant payloads.
- **Failure Isolation:** Indexing runs in Subgraph 3 *after* final human decision and uses its own `index_status` (`indexed` | `index_failed`). If Bedrock embeddings fail, the human's `approved`/`rejected` audit decision still stands untouched, and `POST /admin/reindex` rebuilds Qdrant directly from PostgreSQL later.
- **Atomic MCP Indexing (`rag.index_invoice`):** `workflows/indexing/nodes.py` invokes `rag.index_invoice` over Streamable HTTP (`/mcp/v1/rag`, role `indexing_agent`). Loading from PostgreSQL, chunking, 1024-dim embedding generation, Qdrant upsert, and Redis cache invalidation all run atomically inside `mcp-rag`—so raw embedding vectors never cross MCP JSON or enter LangGraph checkpoints.

### Sub-Agent 2 — Query Router (`core_agents/rag_agents/rag.py → classify_question`)
- **Zero-cost fast shortcuts:**
  - `_WHY_HINT` (`why`, `explain`, `reason`, `what does`, `describe`, `summar...`) → `"rag"` immediately (0 LLM calls).
  - `_SQL_HINT` (starts with `how many`, `count`, `total`, `sum`, `list`, `show all`, `average`, `avg`, `which invoices`, `number of`) → `"sql"` immediately (0 LLM calls).
- **LLM Classification:** Ambiguous phrasings (e.g., *"Invoices from HafenLogistik in May 2025"*) call `LLM_FAST_MODEL` (`query_router.yaml` persona). Any LLM failure safely falls back to `"rag"`.

### Sub-Agent 3 — Text-to-SQL, 2-Layer Safety Guard & Hybrid SQL Context Injection (`core_agents/rag_agents/sql_tool.py`)
- **Whitelisted Audit Relations (`ALLOWED_RELATIONS`):** Only 4 curated audit relations are exposed to the LLM:
  - `audit.v_invoice_summary` (one row per invoice with status, totals, latest report version/summary, discrepancy counts)
  - `audit.invoice_line_items`
  - `audit.discrepancies`
  - `audit.human_feedback`
- **Layer 1 — Python SQL Validator (`validate_sql`):**
  - Rejects empty strings, multiple statements (`;`), SQL comments (`--`, `/*`), anything not starting with `SELECT` or `WITH`, and 27 forbidden write/admin/DoS keywords (`INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `GRANT`, `TRUNCATE`, `COPY`, `INTO`, `SET`, `pg_sleep`, `pg_read_file`, `dblink`, etc.).
  - Parses every `FROM`/`JOIN` relation (allowing local CTE aliases) and blocks any schema other than `audit` or any table outside the 4 whitelisted relations—explicitly blocking `erp.*`, `agent.*`, and raw `audit.invoice_audit`!
  - Wraps the approved query in `SELECT * FROM (<sql>) AS q LIMIT <max_rows>` (`200`).
- **Layer 2 — PostgreSQL Role Enforcement (`run_readonly`):** Executes through `get_reader_pool()` (`audit_reader`, which has `default_transaction_read_only = on`) inside an explicit `SET TRANSACTION READ ONLY` + `SET LOCAL statement_timeout = '5s'`, converting `Decimal` and `date` values to JSON-safe strings (`_jsonable`).
- **Hybrid SQL + RAG Context Injection (`resolve_entities` & `fetch_structured_context`):** Uses hardcoded, parameterized read-only queries over `audit.v_invoice_summary`, `audit.discrepancies`, `audit.invoice_line_items`, and `audit.human_feedback` to enrich the RAG path in two modes:
  1. *Entity-targeted queries* (e.g. specific invoice no., PO, vendor, SKU, or filename) → injects the authoritative structured DB record (status, amounts, discrepancies, line items, human feedback).
  2. *Broad analytical-explanatory queries* (e.g. *"Summarize all rejected invoices and explain why"*) → injects status totals, top discrepancy counts, and up to 12 matching invoice summaries alongside Qdrant semantic chunks.
- **Automatic Fallback:** If SQL generation, validation, or execution fails, the Query Subgraph logs a warning and seamlessly falls back to the RAG branch so the user still gets an answer!

### Sub-Agent 4 — Hybrid Retrieval Agent & Auto Entity Filtering (`core_agents/rag_agents/rag.py → extract_query_entities, retrieve`)
- **Automatic Identifier Extraction:** Deterministically extracts `invoice_ids` (UUIDs), `invoice_nos` (e.g. `INV-1005`, `RE-2025-004`), `po_numbers`, `vendor_ids`, `sku_codes`, `file_names`, and `statuses` from every user question with zero LLM latency.
- **Smart Metadata Filtering:** Resolves extracted entities (and fuzzy sidebar vendor strings) via `sql_tool.resolve_entities()` to matching `invoice_id`s—or filters directly on Qdrant's indexed `invoice_no`/`po_number`/`vendor_id`/`vendor_lower` payload fields—and gracefully falls back to unfiltered hybrid search if an auto-extracted filter yields 0 hits.
- **Hybrid Dense + Official Qdrant BM25 RRF Search (with Ollama `snowflake-arctic-embed2` & Offline BM25 Fallback):** Embeds the query via `llm.embed([query], input_type="search_query")[0]` (1024-dim Bedrock Cohere Embed v3 primary, with optional LiteLLM Router failover to local Ollama `ollama/snowflake-arctic-embed2` 1024-dim in an isolated `invoices_ollama_1024` collection when Bedrock fails) AND encodes it with Official Qdrant BM25 via `fastembed` (`Qdrant/bm25`, `vector_store.embed_bm25_query`), fusing dense cosine results (gated by `min_dense_score=0.20` on global searches) and sparse BM25/IDF matches via Qdrant `Prefetch` + `FusionQuery(fusion=Fusion.RRF)` (`top_k=12`). If both Bedrock and Ollama dense embeddings are unavailable (or if an Ollama fallback collection does not yet contain points), `retrieve()` / `vector_store.search()` degrades cleanly to offline `Qdrant/bm25` sparse search alongside verified PostgreSQL SQL context (`fetch_sql_context`) so the Audit Assistant continues answering without corrupting the 1024-dim primary collection.

### Sub-Agent 5 — Augmentation & Reranking Agent (`core_agents/rag_agents/rag.py → build_augmented_context`, MCP tool `rag.rerank_and_augment`)
- **Deduplication:** Collapses overlapping chunk windows using the first 300 whitespace-normalized characters so the LLM isn't fed repeated text.
- **Cross-Encoder Reranking & Score Gating (`RERANK_MODEL`):**
  - **Fully Implemented:** When `RERANK_MODEL` is set in `.env` (normalized automatically for bare Bedrock IDs like `cohere.rerank-v3-5:0` → `bedrock/cohere.rerank-v3-5:0`) and >1 unique chunk exists, `build_augmented_context()` calls `litellm.rerank(model=..., query=question, documents=..., top_n=...)`, drops any chunk whose cross-encoder `relevance_score < min_rerank_score` (`0.15` in `config/pipeline.yaml`), updates each kept chunk's score, and reorders chunks by cross-encoder relevance.
  - **Why `RERANK_MODEL=` Is Empty by Default in `.env` / `.env.example`:**
    1. **AWS Bedrock Regional Availability:** The default deployment region is `AWS_REGION_NAME=us-east-1`, whereas AWS Bedrock rerank models (such as **Cohere Rerank 3.5** `bedrock/cohere.rerank-v3-5:0` and **Amazon Rerank 1.0** `bedrock/amazon.rerank-v1:0`) are only hosted in select AWS regions (e.g. `us-west-2`, `ca-central-1`, `eu-central-1`, `ap-northeast-1`)—not `us-east-1`.
    2. **Zero-Error Graceful Operation:** Leaving `RERANK_MODEL=` empty prevents every RAG query in `us-east-1` from making a guaranteed-to-fail Bedrock rerank call and incurring wasted latency/warnings.
    3. **Strong Built-In Ranking Without an External Reranker:** Even when `RERANK_MODEL` is empty, retrieval quality stays high because Qdrant already ranks candidates via **Hybrid Dense Cosine + Official Qdrant BM25/IDF Reciprocal Rank Fusion (`Fusion.RRF`)**, auto-extracted entity filtering, `min_dense_score=0.20` noise gating, verified PostgreSQL `sql_context` injection (`[1]`), deduplication, and the multi-invoice diversity cap (`max_context_chunks_per_invoice=3`).
  - **Fail-Soft Guarantee & How to Enable Later:** If `RERANK_MODEL` is ever configured and the rerank API times out or returns `503`, `build_augmented_context()` logs a warning and falls back cleanly to hybrid RRF order. To enable cross-encoder reranking whenever you use a Bedrock region with rerank access (or another LiteLLM-supported reranker such as Cohere API), simply set `RERANK_MODEL=bedrock/cohere.rerank-v3-5:0` in `.env` and restart `agent`—zero code changes are required.
- **Multi-Invoice Diversity Cap:** Caps multi-invoice candidate lists to `max_context_chunks_per_invoice=3` so one long invoice cannot crowd out others on cross-invoice questions.
- **Citation & Context Packaging:** Prepends any verified `sql_context` block as `[1] (verified audit database, sql_context)` followed by up to `rerank_top_n=5` chunks labeled with invoice number, source type, PO, vendor, and status (`[n] (invoice RE-2025-004, report) [PO PO-1004, vendor ..., status approved]`), and returns the exact `context_chunks` list so RAGAS evaluates the identical evidence seen by the generator.

> **A2A + Google ADK + MCP Integration:** When `A2A_ENABLED` and `A2A_RAG_ENABLED` are true (default), `runner.ask()` (`POST /query`) and `runner.ask_stream()` (`POST /query/stream`) delegate Audit Assistant queries over **A2A Protocol v1.0+ SSE** to the Google ADK specialist **`adk-rag-agent`** (`/a2a/v1/rag`), which executes an internal 4-sub-agent ADK `LoopAgent` (Retrieval → Augmentation → Generation → Reflection) with **reflection-gated SSE streaming** (live stage progress updates, zero unverified draft leakage before RAGAS completes) and consumes all 9 read-only/cache `rag.*` tools + dynamic personas over Streamable HTTP via ADK **`McpToolset`** → **`mcp-rag`** (`/mcp/v1/rag`). Qdrant indexing (`rag.index_invoice`) remains owned by LangGraph Subgraph 3 (`indexing_agent`). See the **[A2A Protocol v1.0+ Guide](a2a_protocol.md)** and **[FastMCP Tool, Prompt & Resource Plane Guide](mcp_tool_plane.md)**.

### Sub-Agent 6 — Generation Agent (`core_agents/rag_agents/rag.py → answer_from_context`)
- Short-circuits immediately on empty context returning `NOT_FOUND = "I could not find that in the processed invoices."` (zero LLM cost, zero hallucination).
- Renders the grounded RAG prompt (`prompts/rag_answer.md`), which enforces **strict entity separation** (never attributing discrepancies or amounts from one invoice onto another), references facts naturally using concrete invoice details (invoice number, PO number, vendor name, status) instead of bracketed `[1]`/`[2]` markers, and keeps answers concisely under **250 words** (`max_tokens=800`).
- Runs `strip_inline_citations()` on generated responses as a safety net so stray `[1]`/`[1][3]` markers never appear in user-facing answers (while keeping the structured `citations` metadata array on `POST /query` intact).
- Checks Redis `llm:{sha256(prompt)}` (Spec 6.4) before calling `LLM_RAG_MODEL`; on cache hit returns cached data only (`answer_source="cache"`, **0 generation LLM calls and 0 RAGAS reflection LLM calls**).
- Stores verified responses under `llm:{sha256(prompt)}` with `rag.cache_ttl_seconds` (`86400s`) expiry after RAGAS reflection passes.

### Sub-Agent 7 — Reflection Agent (RAGAS Triad) & Score-Aware Query Rewriter (`rag.py` + `ragas_adapter.py`)
- **Exact Context Evaluation (Bug Fix):** `reflect()` evaluates RAGAS strictly against `state["context_chunks"]`—the exact deduplicated, reranked, and SQL-injected blocks passed to `generate()`—instead of the raw un-reranked `top_k` candidate list.
- **Custom Lightweight Adapters (`ragas_adapter.py`):** Connects RAGAS 0.4 directly to our own LiteLLM gateway (`integrations/llm.py`):
  - `GatewayRagasLLM`: Uses `LLM_REASONING_MODEL` (Claude Haiku 4.5) + `reflection_judge.yaml` persona, enforces each RAGAS metric's Pydantic JSON schema with 1 retry, and supports async `agenerate()`.
  - `GatewayRagasEmbeddings`: Uses `input_type="eval"` (`EMBEDDING_EVAL_MODEL` — Amazon Titan Embed v1 → Cohere Embed v3 → optional local Ollama `ollama/snowflake-arctic-embed2` if all AWS Bedrock models fail) so evaluation traffic never crowds Qdrant rate limits and still works offline.
- **RAG Triad Thresholds (`config/pipeline.yaml`):**
  - `faithfulness >= 0.70`
  - `context_relevance >= 0.50`
  - `answer_relevancy >= 0.70`
- **Graceful Edge Cases:** `NaN` scores count as passed (`-1.0`); `NOT_FOUND`, empty contexts, disabled reflection, local Ollama fallback responses (`ollama_chat/` / `ollama/`), or unexpected RAGAS errors never block returning the answer.
- **Score-Aware Retry & Low-Confidence Handling:** If any Triad metric fails on attempt 1, `rewrite_query()` (`query_rewriter.yaml`) receives the failed `reflection_scores` to craft a sharper hybrid search query preserving identifiers (`RE-2025-004`, `PO-1004`, `SKU-301`) and loops back to `retrieve`. If attempt 2 still fails, `low_confidence = True` is returned in the `POST /query` API response and the answer is **skipped from Redis caching**.

---

## 5. Configuration Knobs (`config/pipeline.yaml → rag`)

| Setting | Default | What Changing It Does |
|---|---|---|
| `chunk_size` / `chunk_overlap` | `800` / `120` | Size & sliding overlap of contextual text chunks (`overlap < size` validated at startup). |
| `top_k` / `rerank_top_n` | `12` / `5` | Hybrid retrieval depth from Qdrant vs top chunks passed to the generation LLM (`rerank_top_n <= top_k`). |
| `hybrid_search` | `true` | Enables Qdrant Dense + Sparse BM25/IDF Reciprocal Rank Fusion (`Fusion.RRF`). |
| `min_dense_score` | `0.20` | Minimum cosine similarity floor on unfiltered dense retrieval to drop unrelated noise. |
| `min_rerank_score` | `0.15` | Minimum cross-encoder relevance score when `RERANK_MODEL` returns scores. |
| `hybrid_sql_context` | `true` | Injects verified read-only Postgres context into RAG for entity-targeted & broad analytical queries. |
| `max_context_chunks_per_invoice` | `3` | Diversity cap per invoice when multi-invoice chunks are retrieved. |
| `cache_ttl_seconds` | `86400` | How long verified Q&A answers stay cached in Redis (`0` disables caching). |
| `max_question_chars` | `1000` | Protects against huge prompt-stuffing payloads. |
| `sql_max_rows` | `200` | Hard `LIMIT` wrapped around every read-only SQL query. |
| `reflection.enabled` | `true` | Toggle RAGAS Triad reflection on/off without code changes. |
| `reflection.faithfulness_min` / `answer_relevancy_min` / `context_relevance_min` / `overall_avg_min` | `0.70` / `0.70` / `0.50` / `0.70` | Minimum per-metric floors plus Spec 3.6 overall Triad average `> 0.70` gate. |
| `reflection.max_attempts` | `3` | Total RAG generation attempts (1 initial + up to 2 query-rewritten retries; Spec 3.6 max retries: 3). |

---

## 6. Automated Tests & Grouped Log

- **Test Script:** [tests/unit/test_rag_agents.py](../../tests/unit/test_rag_agents.py) (16 tests covering all 7 RAG/SQL/RAGAS sub-agents and accuracy upgrades)
- **Grouped Log:** [tests/unit/test_rag_agents.log](../../tests/unit/test_rag_agents.log)

### Complete Test Coverage Table (`test_rag_agents.py`)
| # | Test Function | Sub-Agent Verified |
|---|---|---|
| 1 | `test_chunking_builds_invoice_and_report_docs_with_deterministic_ids` | **Chunking:** Builds dual `invoice` + `report` docs, splits with overlap, proves identical deterministic `uuid5` IDs across runs. |
| 2 | `test_indexing_subgraph_and_failure_isolation` | **Indexing Subgraph:** Embedding outage sets `index_status="index_failed"` while `final_decision="approved"` stands; `runner.reindex()` rebuilds Qdrant cleanly from Postgres. |
| 3 | `test_query_router_regex_shortcuts_llm_and_fallback` | **Query Router:** Verifies zero-LLM regex shortcuts (`why`→`rag`, `how many`→`sql`), LLM routing on ambiguous questions, and `rag` fallback on timeout. |
| 4 | `test_sql_guard_whitelist_and_injection_defense` | **SQL Guard:** Wraps 5 safe SELECT/CTE queries in `LIMIT 200`; blocks all 14 write, comment, multi-statement, `erp.*`, `agent.*`, `audit.invoice_audit`, `pg_sleep`, and `COPY` attacks. |
| 5 | `test_sql_run_readonly_enforces_read_only_txn_and_jsonable` | **SQL Executor:** Verifies `SET TRANSACTION READ ONLY`, `SET LOCAL statement_timeout = '5s'`, and `Decimal`/`date` JSON conversion. |
| 6 | `test_retrieval_agent_embeds_query_and_filters_qdrant` | **Retrieval Agent:** Uses `input_type="search_query"` and verifies exact `invoice_id` and `vendor` filtering against real in-memory Qdrant. |
| 7 | `test_augmentation_agent_dedup_rerank_and_fallback` | **Augmentation Agent:** Deduplicates whitespace-identical chunks, reorders via `litellm.rerank`, falls back cleanly to vector order on rerank 503, builds `[1]`/`[2]` citations. |
| 8 | `test_generation_agent_grounded_answer_and_empty_context_short_circuit` | **Generation Agent:** Returns cited answer from context; returns `NOT_FOUND` with 0 LLM calls on blank context. |
| 9 | `test_reflection_agent_ragas_triad_thresholds_nan_and_bypass` | **Reflection Agent:** Verifies RAG Triad pass (`0.92/0.85/0.88`), fail (`faithfulness=0.40`), `NaN -> -1.0` pass handling, `NOT_FOUND` bypass, and exception bypass. |
| 10 | `test_ragas_adapters_async_and_query_rewriter_fallback` | **RAGAS Adapters & Query Rewriter:** Async `agenerate`, `aembed_text`, `aembed_texts`, `rewrite_query` success & error fallback. |
| 11 | `test_default_conversational_responses_and_domain_query_isolation` | **Default Assistant Responses:** Instant zero-LLM replies for greetings/help while never intercepting real audit queries. |
| 12 | `test_contextual_chunk_headers_with_status_and_rich_report_content` | **Contextual Chunking:** Verifies every chunk carries `[Invoice ... | PO ... | Status ...]` header plus enriched discrepancy values, ERP PO snapshot, and reviewer feedback. |
| 13 | `test_entity_extraction_and_auto_filtered_hybrid_retrieval` | **Entity Extraction & Smart Filtering:** Verifies deterministic extraction of INV/PO/VEND/SKU/file/status and auto-scoped hybrid Qdrant retrieval. |
| 14 | `test_rerank_score_threshold_diversity_cap_and_sql_context_injection` | **Rerank Gating & SQL Injection:** Verifies `min_rerank_score` filtering, `max_per_invoice` diversity cap, and `[1] (verified audit database, sql_context)` packaging. |
| 15 | `test_reflection_evaluates_exact_reranked_context_not_raw_retrieved` | **Reflection Bug Fix:** Proves RAGAS evaluates exact augmented `context_chunks` (not raw `top_k`) and forwards failed scores to `rewrite_query`. |
| 16 | `test_sql_tool_entity_resolution_and_hybrid_context_injection` | **Hybrid SQL Context:** Verifies both entity-targeted and broad analytical read-only SQL context assembly via `audit_reader`. |
| 17 | `test_multiturn_chat_contextualization_preserves_full_prior_context` | **Multi-Turn Follow-Ups & Cache Stability:** Proves `needs_contextualization` skips standalone queries while resolving genuine follow-ups with full entity preservation (LLM + deterministic fallback), `effective_chat_history` strips immediate verbatim duplicates, and multi-invoice Qdrant retrieval fetches every referenced invoice. |

### Real Log Excerpt from `tests/unit/test_rag_agents.log`

```text
2026-11-20 04:55:45 | INFO    | test_rag_agents | === START: RAG & Query Sub-Agents Unit Tests (All 7 Sub-Services) ===
2026-11-20 04:55:45 | INFO    | test_rag_agents |   docs=2 | chunks=7 | invoice_chunks=5 | report_chunks=2
2026-11-20 04:55:45 | INFO    | test_rag_agents |   with embed down -> final_decision=approved | index_status=index_failed
2026-11-20 04:55:45 | INFO    | test_rag_agents |   after runner.reindex -> {'invoice_id': '...', 'index_status': 'indexed', 'indexed_points': 2} | qdrant_points=2
2026-11-20 04:55:45 | INFO    | test_rag_agents | PASS [4/10]: 5 safe queries wrapped with LIMIT; all 14 unsafe/forbidden queries blocked
2026-11-20 04:55:45 | INFO    | test_rag_agents |   executed=['SET TRANSACTION READ ONLY', "SET LOCAL statement_timeout = '5s'", 'SELECT * FROM (...) AS q LIMIT 25']
2026-11-20 04:55:45 | WARNING | core_agents.rag_agents.rag | rerank failed, using vector order: rerank 503
2026-11-20 04:55:45 | INFO    | test_rag_agents |   vector_order_top1=Chunk A: unit p | reranked_top1=Chunk C: ERP PO | fallback_top1=Chunk A: unit p
2026-11-20 04:55:45 | INFO    | test_rag_agents |   pass={'scores': {'faithfulness': 0.92, 'context_relevance': 0.85, 'answer_relevancy': 0.88}, 'passed': True} | fail={'scores': {'faithfulness': 0.4, 'context_relevance': 0.9, 'answer_relevancy': 0.85}, 'passed': False}
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_rag_agents.py tests/integration/test_graph_wiring.py -v
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Multi-Turn Conversation Persistence** | Conversation history lives in Streamlit session state and resets on browser reload or **Clear Conversation**. | Persist chat threads in PostgreSQL (`audit.chat_sessions`) so auditors can resume past Q&A sessions. |
| **Inline Citation Deep-Links** | Answers cite invoice numbers, PO numbers, and report sections in plain text. | Render clickable deep-links in Audit Assistant citations that open the exact invoice and page in `2_Documents.py`. |
| **Exportable SQL Query Results** | Text-to-SQL answers summarize tabular results in markdown text. | Include an optional structured table + CSV download button whenever the router executes a read-only SQL aggregation. |
| **Evaluation Benchmark Dashboard** | RAGAS Triad scores (`faithfulness`, `context_relevance`, `answer_relevancy`) gate each live response (`> 0.70`). | Track rolling 7-day RAGAS averages by route (`sql`, `rag`, `hybrid`) in Grafana to spot prompt or retrieval regressions early. |
