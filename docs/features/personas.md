# Agent Personas Guide — Design, Integration, and Testing

> **Audience:** Written for both non-technical stakeholders (finance, operations, auditors) and developers. It explains what agent personas are, how each YAML persona file is structured, how the Python agent scripts load and send them to the AI model, and how the automated tests and grouped log files verify that everything works end to end.

---

## 1. What Is a Persona (in Plain English)?

Think of every AI step in the **AI Invoice Auditor** as a specialist employee on an accounts-payable team—one translates foreign invoices, another reads numbers off the page, another writes audit summaries, another writes database queries, and another answers user questions.

Before any employee starts working, you hand them two separate things:

1. **Their job description (the Persona — `config/personas/*.yaml`)**: *Who they are, what their mission is, what rules they must never break, and what tone to use.* This stays the same for every invoice or question.
2. **The work item on their desk (the Task Prompt — `prompts/*.md`)**: *The specific invoice text, list of discrepancies, or user question to handle right now.*

### Why keep personas in separate YAML files?

- **Easy for non-programmers to read and update:** Every persona is a short, plain-text `.yaml` file under `config/personas/`. Adjusting tone or adding a rule requires editing a simple text file, not changing Python code.
- **Safer against prompt injection:** The persona is sent to the AI in the **`system` role** (standing rules), while untrusted invoice text or user questions are sent in the **`user` role** (data to process). Instructions hidden inside an invoice cannot easily override the agent's standing rules.
- **Consistent across every agent & served over MCP (shared by LangGraph & Google ADK):** Every LLM-powered agent in the project calls `config/prompts.py` (`persona()` and `render()`), which fetches personas (`persona://*`) and renders dynamic Jinja2 task templates (`template://*`) over **Streamable HTTP** from the owning FastMCP domain server (`mcp-document`, `mcp-validation`, or `mcp-rag`). Google ADK specialists (`adk-validation-agent`, `adk-rag-agent`) also sync live system instructions from those exact same FastMCP `persona://*` prompts via `a2a_servers/adk/mcp_bridge.py` (`fetch_mcp_persona` / `make_mcp_instruction_provider`), ensuring zero prompt drift across frameworks. The `.yaml` and `.md` files in `config/personas/` and `prompts/` remain the single live source of truth on disk (mounted read-only into `/app/config` and `/app/prompts`), so editing any file immediately updates what both LangGraph and Google ADK receive.

---

## 2. Where Everything Lives in the Project

```text
.
├── config/
│   ├── config.py                         # Defines personas_dir -> config/personas & MCP_*_URL endpoints
│   ├── prompts.py                        # Routes persona() & render() to MCP servers over Streamable HTTP (+ local YAML/Jinja2 renderers)
│   └── personas/                         # One human-editable YAML persona per LLM agent role (11 files)
│       ├── translator.yaml               # Served via mcp-document (persona://translator)
│       ├── invoice_parser.yaml           # Served via mcp-document (persona://invoice_parser)
│       ├── data_validator.yaml           # Served via mcp-validation (persona://data_validator)
│       ├── business_validator.yaml       # Served via mcp-validation (persona://business_validator)
│       ├── report_summarizer.yaml        # Served via mcp-validation (persona://report_summarizer)
│       ├── query_router.yaml             # Served via mcp-rag (persona://query_router)
│       ├── sql_analyst.yaml              # Served via mcp-rag (persona://sql_analyst)
│       ├── sql_answer_analyst.yaml       # Served via mcp-rag (persona://sql_answer_analyst)
│       ├── rag_auditor.yaml              # Served via mcp-rag (persona://rag_auditor)
│       ├── query_rewriter.yaml           # Served via mcp-rag (persona://query_rewriter)
│       └── reflection_judge.yaml         # Served via mcp-rag (persona://reflection_judge)
├── prompts/                              # Task-only Jinja2 templates rendered dynamically via MCP prompts/get (11 files)
│   ├── translation.md                    # Served via mcp-document (template://translation)
│   ├── invoice_parsing.md                # Served via mcp-document (template://invoice_parsing)
│   ├── data_validation.md                # Served via mcp-validation (template://data_validation)
│   ├── business_validation.md            # Served via mcp-validation (template://business_validation)
│   ├── report_summary.md                 # Served via mcp-validation (template://report_summary)
│   ├── query_contextualize.md            # Served via mcp-rag (template://query_contextualize)
│   ├── query_router.md                   # Served via mcp-rag (template://query_router)
│   ├── sql_generation.md                 # Served via mcp-rag (template://sql_generation)
│   ├── sql_answer.md                     # Served via mcp-rag (template://sql_answer)
│   ├── rag_answer.md                     # Served via mcp-rag (template://rag_answer)
│   └── query_rewrite.md                  # Served via mcp-rag (template://query_rewrite)
├── mcp_servers/
│   ├── document_server.py                # Hosts 2 personas + 2 dynamic templates at /mcp/v1/document
│   ├── validation_server.py              # Hosts 3 personas + 3 dynamic templates at /mcp/v1/validation
│   └── rag_server.py                     # Hosts 6 personas + 6 dynamic templates at /mcp/v1/rag
├── integrations/
│   └── llm.py                            # LiteLLM -> AWS Bedrock gateway (sends system + user msgs)
├── core_agents/
│   ├── translation.py                    # Uses translator.yaml
│   ├── parsing.py                        # Uses invoice_parser.yaml
│   ├── data_validation.py                # Uses data_validator.yaml (Layer 2 semantic review)
│   ├── business_validation.py            # Uses business_validator.yaml (Layer 2 ERP review)
│   ├── reporting.py                      # Uses report_summarizer.yaml
│   └── rag_agents/
│       ├── rag.py                        # Uses query_router, rag_auditor, sql_answer_analyst, query_rewriter
│       ├── sql_tool.py                   # Uses sql_analyst.yaml
│       └── ragas_adapter.py              # Uses reflection_judge.yaml
├── tests/
│   ├── log_helper.py                     # Shared helper that creates one .log next to each test file
│   ├── unit/
│   │   ├── test_personas.py              # Tests all YAML personas, loader, errors & templates
│   │   ├── test_personas.log             # Grouped log for test_personas.py
│   │   ├── test_agent_personas.py        # Tests persona wiring across all 11 LLM agents
│   │   └── test_agent_personas.log       # Grouped log for test_agent_personas.py
│   └── integration/
│       ├── test_persona_pipeline.py      # End-to-end LangGraph + LiteLLM persona integration tests
│       └── test_persona_pipeline.log     # Grouped log for test_persona_pipeline.py
└── docs/
    └── features/
        └── personas.md                   # This guide
```

---

## 3. Anatomy of a Persona YAML File

Every file in `config/personas/` uses the same simple six-field structure:

| Field | Required? | What it controls |
| --- | --- | --- |
| `name` | Yes | The specialist's title (e.g., `"Invoice Translation Agent"`). |
| `role` | Yes | A one-line summary of the role it plays. |
| `description` | Optional | Background context explaining how this agent fits into the invoice auditing pipeline. |
| `goals` | Optional | Bullet list of what success looks like for this agent. |
| `guidelines` | Optional | Non-negotiable rules, safety checks, formatting constraints, and domain guardrails. |
| `tone` | Optional | The voice and writing style the agent should use. |

### Example (`config/personas/query_router.yaml`)

```yaml
name: "Audit Query Router"
role: "a high-precision query intent classifier for an AI Invoice Auditor Q&A platform serving accounts-payable teams"

description: >
  You route each user question about processed invoices to the execution path
  best able to answer it accurately: structured read-only SQL over PostgreSQL
  audit tables, or semantic RAG retrieval over indexed invoice texts and
  validation reports in Qdrant.

goals:
  - "Classify counting, summing, averaging, filtering, grouping, and listing questions over typed audit fields as 'sql'."
  - "Classify explanatory, narrative, or document-content questions (such as why an invoice was flagged or what a report noted) as 'rag'."
  - "Provide a crisp, one-sentence justification for the chosen route."

guidelines:
  - "Choose 'sql' only when the question is cleanly answerable from structured audit columns..."
  - "Default conservatively to 'rag' whenever intent is ambiguous or uncertain."

tone: >
  Decisive, analytical, and strictly concise.
```

When the application loads this file, `Persona.system_prompt()` in `config/prompts.py` automatically turns those YAML fields into a clean system prompt:

```text
You are Audit Query Router, a high-precision query intent classifier...

You route each user question about processed invoices...

Your goals:
- Classify counting, summing, averaging...
- ...

Guidelines you must always follow:
- Choose 'sql' only when...
- ...

Tone: Decisive, analytical, and strictly concise.
```

---

## 4. All 11 Agent Personas Across the Pipeline

Each AI call in the system has its own tailored persona so its rules match its exact job—nothing more, nothing less.

```mermaid
flowchart LR
    subgraph Ingestion
        A["Raw Invoice Text"] --> T["translator.yaml\n(Translate to English)"]
        T --> E["invoice_parser.yaml\n(Structured JSON)"]
    end

    subgraph Validation["Validation & Reporting"]
        E --> DV["Deterministic Rules +\ndata_validator.yaml"]
        DV --> BV["mock-erp HTTP Checks +\nbusiness_validator.yaml"]
        BV --> R["report_summarizer.yaml\n(Executive Audit Summary)"]
    end

    subgraph QA["Q&A Assistant"]
        Q["User Question"] --> QR["query_router.yaml\n(SQL vs RAG)"]
        QR -->|Structured| SQL["sql_analyst.yaml\n(Read-Only SQL)"]
        SQL --> SA["sql_answer_analyst.yaml\n(Plain-English Answer)"]
        QR -->|Explanatory| RAG["rag_auditor.yaml\n(Cited RAG Answer)"]
        RAG --> J["reflection_judge.yaml\n(RAGAS Quality Check)"]
        J -->|Low score retry| RW["query_rewriter.yaml\n(Better Search Query)"]
        RW --> RAG
    end
```

### Stage 1 — Invoice Ingestion

1. **`translator.yaml` — Invoice Translation Agent**
   - **What it does:** Translates non-English invoices (German, Spanish, French, Italian, Portuguese, Dutch, Polish, etc.) page-by-page into literal English and reports a confidence score (`0.0–1.0`).
   - **Key safeguards:** Never alters numbers, dates, currencies, PO numbers (`PO-...`), SKU codes (`SKU-...`), vendor IDs (`VEND-...`), IBANs, or legal company suffixes (`GmbH`, `S.A.`, `Pvt Ltd`). Keeps confidence honest because company policy (`rules.yaml`) blocks auto-approval whenever translation confidence is below `0.95`.
2. **`invoice_parser.yaml` — Invoice Parsing Agent**
   - **What it does:** Reads English/translated invoice text (already extracted from PDF/DOCX/OCR) and parses it into structured JSON (`header`, `line_items`, `extras`).
   - **Key safeguards:** Parses **only** printed values (`null` if missing), never calculates or guesses totals, distinguishes the issuing seller (`vendor_name`) from the buyer, and keeps raw printed number/date strings intact so downstream validators (`coerce.py` and `data_validation.py`) catch genuine format errors as `invalid_data_type`.

### Stage 2 — Hybrid Validation & Audit Reporting

3. **`data_validator.yaml` — Invoice Data Validation Auditor**
   - **What it does:** Runs Layer 2 semantic review in `core_agents/data_validation.py` right after deterministic `rules.yaml` / `pipeline.yaml` checks, comparing structured fields against the English invoice text to spot missed discounts, surcharges, credit-note signs, duplicate/negative lines, or text mismatches.
   - **Key safeguards:** Strictly additive and fail-soft; never duplicates deterministic findings, emits only `llm_*` check codes, and is restricted to `info`, `flag`, or `manual_review` actions (never `reject`).
4. **`business_validator.yaml` — ERP Business Validation Auditor**
   - **What it does:** Runs Layer 2 semantic reconciliation in `core_agents/business_validation.py` over the HTTP-fetched `mock-erp` snapshot (`po`, `vendor`, `skus`, `expected_tax`) to catch semantic description/UoM conflicts, vendor anomalies, and tolerance-boundary patterns.
   - **Key safeguards:** Grounded strictly in the `mock-erp` HTTP snapshot (no direct DB access), skipped if no PO exists, never duplicates deterministic ERP discrepancies, fail-soft, and never emits `reject`.
5. **`report_summarizer.yaml` — Audit Report Summarizer**
   - **What it does:** Writes a plain-prose summary (max 120 words) of the data checks, ERP PO/vendor/SKU checks, and discrepancies for the human reviewer.
   - **Key safeguards:** Strictly evidence-only (zero invented numbers or causes), formats money with ISO currency codes and two decimals, uses no bullet points, and explains why the system's recommendation (`approve`, `manual_review`, or `reject`) follows without overriding the human's final authority.

### Stage 3 — Question & Answer (SQL, RAG & Reflection)

6. **`query_router.yaml` — Audit Query Router**
   - **What it does:** Decides whether a user's question is best answered by a database query (`"sql"`) or document search (`"rag"`).
   - **Key safeguards:** Defaults conservatively to `"rag"` whenever a question asks "why", mentions report explanations, or is ambiguous.
7. **`sql_analyst.yaml` — Audit SQL Analyst**
   - **What it does:** Writes a single safe, read-only PostgreSQL `SELECT` (or `WITH ... SELECT`) query over the audit database.
   - **Key safeguards:** Strictly restricted to the four whitelisted audit relations (`audit.v_invoice_summary`, `audit.invoice_line_items`, `audit.discrepancies`, `audit.human_feedback`); forbids semicolons, SQL comments, write/admin keywords, and any access to `erp.*` or `agent.*`; avoids summing across different currencies.
8. **`sql_answer_analyst.yaml` — Audit Data Analyst**
   - **What it does:** Turns returned SQL result rows into a clear 1–4 sentence answer in plain English.
   - **Key safeguards:** Uses only the returned rows, states plainly when no matching invoices were found, notes when results hit the row cap (`max_rows`), and keeps multi-currency figures separated with currency codes and two decimals.
9. **`rag_auditor.yaml` — Senior AP Audit Assistant**
   - **What it does:** Answers free-form questions about processed invoices and audit reports using retrieved Qdrant chunks and injected verified audit DB records.
   - **Key safeguards:** Zero hallucination, strict entity separation (never mixing discrepancies/totals across different invoices), references supporting records naturally by invoice number / PO / vendor / status (no inline `[1]`/`[2]` citation brackets in the final response), concise (under 250 words), and returns the exact required fallback message (`"I could not find that in the processed invoices."`) whenever evidence is missing.
10. **`query_rewriter.yaml` — Audit Query Rewriter**
    - **What it does:** Activated when the reflection check finds an answer poorly grounded or off-target; rewrites the search query for a better second retrieval attempt.
    - **Key safeguards:** Preserves exact identifiers (`RE-2025-004`, `PO-1004`, `VEND-004`, `SKU-301`, vendor names, amounts), strips filler, adds audit keywords (`discrepancy`, `price mismatch`, `manual_review`, etc.), and never invents identifiers.
11. **`reflection_judge.yaml` — Audit Reflection Judge**
    - **What it does:** Powers the RAGAS evaluation adapter (`GatewayRagasLLM`) that scores every RAG answer on faithfulness, context relevance, and answer relevancy.
    - **Key safeguards:** Follows each RAGAS rubric verbatim, treats any unsupported amount/date/vendor/reason as unfaithful, and outputs strictly schema-compliant JSON with no extra prose.

---

## 5. How Personas Are Integrated Into the Agent Scripts

Every LLM-invoking agent follows the exact same four-step flow:

```mermaid
sequenceDiagram
    participant Agent as Agent Script (e.g. core_agents/parsing.py)
    participant Loader as config/prompts.py
    participant YAML as config/personas/*.yaml
    participant LLM as integrations/llm.py (LiteLLM -> Bedrock)

    Agent->>Loader: prompts.persona("invoice_parser")
    Loader->>YAML: Read & yaml.safe_load() (cached via @lru_cache)
    YAML-->>Loader: Validated frozen Persona model
    Loader-->>Agent: Assembled system_prompt() string
    Agent->>Loader: prompts.render("invoice_parsing", ...)
    Loader-->>Agent: Task-only user prompt string
    Agent->>LLM: llm.complete_json(prompt, model=..., system=system)
    LLM->>LLM: Build messages = [role:"system", role:"user"]
    LLM-->>Agent: Validated JSON / text response
```

### Step-by-step code walkthrough

1. **Loading & validation (`config/prompts.py`)**
   - `load_persona(name)` reads `config/personas/<name>.yaml` using `yaml.safe_load` (safe YAML parsing—no arbitrary code execution).
   - It validates the YAML dictionary with the frozen Pydantic `Persona` model. If a file is missing (`FileNotFoundError`), malformed (`ValueError`), or missing `name`/`role` (`ValidationError`), it fails loudly with a clear message.
   - `persona(name)` calls `load_persona(name).system_prompt()` and caches the result with `@lru_cache` so the disk file is read only once per process.
2. **Task prompt separation (`prompts/*.md`)**
   - Task templates contain only task instructions and input variables—never a duplicated `{{ persona }}` block. Jinja2 uses `StrictUndefined` so any missing variable raises an error immediately.
3. **Agent invocation (`core_agents/*.py` & `core_agents/rag_agents/*.py`)**
   - Every agent fetches its persona via `prompts.persona("<name>")` and passes it in the `system=` keyword argument of `llm.complete(...)` or `llm.complete_json(...)`.
   - When an agent retries on invalid JSON (`translation.py`, `parsing.py`, `ragas_adapter.py`), the same `system` persona is passed on every retry attempt.
4. **LLM delivery (`integrations/llm.py`)**
   - `llm.complete()` automatically puts `system` into `{"role": "system", "content": system}` and `prompt` into `{"role": "user", "content": prompt}`, then calls `litellm.completion(...)` against AWS Bedrock.

### Complete Agent-to-Persona Mapping

| Agent Script | Function | LLM Call | Prompt Template | Persona YAML |
| --- | --- | --- | --- | --- |
| `core_agents/translation.py` | `_translate_page` | `llm.complete_json` | `prompts/translation.md` | `config/personas/translator.yaml` |
| `core_agents/parsing.py` | `_call_llm` | `llm.complete_json` | `prompts/invoice_parsing.md` | `config/personas/invoice_parser.yaml` |
| `core_agents/data_validation.py` | `review_invoice_data_with_llm` | `llm.complete_json` | `prompts/data_validation.md` | `config/personas/data_validator.yaml` |
| `core_agents/business_validation.py` | `review_business_with_llm` | `llm.complete_json` | `prompts/business_validation.md` | `config/personas/business_validator.yaml` |
| `core_agents/reporting.py` | `summarize` | `llm.complete` | `prompts/report_summary.md` | `config/personas/report_summarizer.yaml` |
| `core_agents/rag_agents/rag.py` | `classify_question` | `llm.complete_json` | `prompts/query_router.md` | `config/personas/query_router.yaml` |
| `core_agents/rag_agents/sql_tool.py` | `generate_sql` | `llm.complete_json` | `prompts/sql_generation.md` | `config/personas/sql_analyst.yaml` |
| `core_agents/rag_agents/rag.py` | `answer_from_rows` | `llm.complete` | `prompts/sql_answer.md` | `config/personas/sql_answer_analyst.yaml` |
| `core_agents/rag_agents/rag.py` | `answer_from_context` | `llm.complete` | `prompts/rag_answer.md` | `config/personas/rag_auditor.yaml` |
| `core_agents/rag_agents/rag.py` | `rewrite_query` | `llm.complete_json` | `prompts/query_rewrite.md` | `config/personas/query_rewriter.yaml` |
| `core_agents/rag_agents/ragas_adapter.py` | `GatewayRagasLLM.generate` | `llm.complete_json` | *(generated by RAGAS)* | `config/personas/reflection_judge.yaml` |

---

## 6. How to Edit a Persona (No Code Changes Needed)

If a business stakeholder wants to adjust how an agent writes or behaves:

1. Open the agent's file under `config/personas/<name>.yaml`.
2. Edit the `description`, `goals`, `guidelines`, or `tone` text (keep `name` and `role` non-empty, and keep valid YAML indentation).
3. Restart the agent service (`docker compose restart agent`) so the in-memory `lru_cache` picks up the updated file (note: `compose.yaml` already mounts `./config:/app/config:ro`, so no Docker image rebuild is required).
4. Run `pytest tests/unit/test_personas.py` to confirm the YAML syntax and required guardrails still pass.

---

## 7. Automated Tests & Grouped Log Files

All persona tests run **without calling live AWS Bedrock**, using fast, deterministic mocks at the LLM boundary. This keeps tests repeatable, instantaneous, and completely free of API costs while exercising the real YAML loader, real agent code, and real LangGraph workflows.

### How the grouped logs work (`tests/log_helper.py`)

Every persona test file uses the shared `capture_logs_to(__file__, ...)` helper in `tests/log_helper.py`. When a test module runs:

- A fresh `.log` file is created **right next to the test script** with the exact same name (e.g., `test_personas.py` → `test_personas.log`).
- Each module only captures its own run—logs from different test files never mix together.
- Every line uses a clean, easy-to-read format:

```text
YYYY-MM-DD HH:MM:SS | LEVEL   | component | message
```

### The 3 Persona Test Suites

#### 1. Persona Catalog, Loader & Template Tests
- **Test script:** `tests/unit/test_personas.py`
- **Grouped log:** `tests/unit/test_personas.log`
- **What it verifies:**
  - Exactly the 11 expected `.yaml` persona files exist in `config/personas/` and zero `.md` persona files remain.
  - Every YAML file validates into an immutable (frozen) `Persona` object with `name`, `role`, `description`, `goals`, `guidelines`, and `tone`.
  - Every rendered system prompt includes all expected sections (`You are ...`, `Your goals:`, `Guidelines you must always follow:`, `Tone:`) and project-specific domain guardrails (e.g., `0.95` threshold, `llm_` validation prefixes, `audit.v_invoice_summary`, `[1]` citations, `120 words`).
  - `lru_cache` returns cached objects cleanly.
  - Bad inputs fail cleanly (`FileNotFoundError` for missing file, `ValueError` for non-mapping YAML, `ValidationError` for missing required keys).
  - All 10 Jinja2 prompt templates in `prompts/*.md` render without errors and without leftover `{{ persona }}` placeholders.

#### 2. Agent-to-Persona Wiring Unit Tests (All 11 LLM Agents)
- **Test script:** `tests/unit/test_agent_personas.py`
- **Grouped log:** `tests/unit/test_agent_personas.log`
- **What it verifies:**
  - Invokes each of the 11 real agent functions one by one while intercepting `integrations.llm.complete` / `complete_json`.
  - Confirms each agent passes the exact matching YAML persona in `system=...`.
  - Confirms retry loops (`translation.py`, `parsing.py`, `ragas_adapter.py`) preserve the `system` persona across retries.
  - Confirms user prompts do not duplicate the persona text.
  - Confirms edge cases such as empty-context short-circuiting (`rag.answer_from_context`) and SQL guard acceptance (`sql_tool.validate_sql`).

#### 3. End-to-End LangGraph Pipeline Integration Tests
- **Test script:** `tests/integration/test_persona_pipeline.py`
- **Grouped log:** `tests/integration/test_persona_pipeline.log`
- **What it verifies:**
  - Runs the **real compiled LangGraph main graph** and **real agent functions**, mocking only the final `litellm.completion` call so we inspect the exact `messages=[{"role": "system", ...}, {"role": "user", ...}]` payload sent to LiteLLM:
    1. **Invoice lifecycle test:** Processes a German invoice end to end through document extraction, translation, structured parsing, hybrid data & ERP validation, report summary, human approval, and Qdrant indexing—verifying `translator → invoice_parser → data_validator → business_validator → report_summarizer` fire in exact order.
    2. **Q&A lifecycle test:** Runs both the SQL path (`query_router → sql_analyst → sql_answer_analyst`) and the RAG path with a reflection retry (`query_router → rag_auditor → reflection_judge → query_rewriter → rag_auditor → reflection_judge`), confirming every step sends the right YAML persona in the `system` role.
    3. **Hybrid validation findings test:** Emits semantic findings from both `data_validator` and `business_validator` and confirms clean end-to-end propagation through report generation, HTML/PDF rendering, HITL approval, and Qdrant indexing.

### Sample Log Excerpt (`tests/integration/test_persona_pipeline.log`)

```text
2026-11-19 11:22:00 | INFO    | test_persona_pipeline | --- Integration Test 1: Ingestion + Validation + Reporting + Indexing ---
2026-11-19 11:22:00 | INFO    | workflows.ingestion.nodes | language de (0.99, hint=None)
2026-11-19 11:22:00 | INFO    | test_persona_pipeline | LiteLLM call #1 | persona=translator | model=fake | user_preview=Translate the following invoice text from German to English...
2026-11-19 11:22:00 | INFO    | workflows.ingestion.nodes | translated de -> en (confidence 0.98)
2026-11-19 11:22:00 | INFO    | test_persona_pipeline | LiteLLM call #2 | persona=invoice_parser | model=fake | user_preview=Parse the structured invoice fields from the text below...
2026-11-19 11:22:00 | INFO    | workflows.validation.nodes | data validation: 0 finding(s)
2026-11-19 11:22:00 | INFO    | workflows.validation.nodes | ERP validation: 0 finding(s)
2026-11-19 11:22:00 | INFO    | test_persona_pipeline | LiteLLM call #5 | persona=report_summarizer | model=fake | user_preview=Write a short audit summary (max 120 words)...
2026-11-19 11:22:00 | INFO    | test_persona_pipeline | PASS Test 1: Full invoice lifecycle verified | personas_invoked=['translator', 'invoice_parser', 'data_validator', 'business_validator', 'report_summarizer'] | final_decision=approved | index_status=indexed
```

### How to Run the Tests

From the project root:

```bash
# Run the entire test suite (73 tests: 24 persona tests + 49 existing tests)
pytest -v

# Or run only the persona test suites (regenerates all 3 grouped .log files)
pytest tests/unit/test_personas.py tests/unit/test_agent_personas.py tests/integration/test_persona_pipeline.py -v
```

> **Note on Git:** `.gitignore` ignores `*.log` globally so freshly generated local test logs stay grouped next to their test scripts without cluttering version control.

---

## 8. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Prompt & Persona A/B Testing** | Each persona YAML and prompt template has one active version hashed into Langfuse traces. | Support shadow/canary prompt variants (`v1` vs. `v2`) routed by percentage and scored in Langfuse before promoting a change. |
| **UI-Based Persona & Rule Editor** | Editing personas requires modifying `config/personas/*.yaml` or `prompts/*.md` in Git. | Add a read/preview (and admin-gated edit) view showing active persona versions, SHA-256 hashes, and rendered system prompts. |
| **Automated Prompt Regression Gate** | Unit tests validate persona schema loading and prompt rendering. | Pair persona edits with a small golden prompt-eval suite so accidental regressions in output JSON formatting or tone are caught in CI. |
| **Locale-Aware Summary Personas** | Audit report summaries are generated in English (`prompts/report_summary.md`). | Allow optional output-language selection in the report summary persona for regional finance teams. |
