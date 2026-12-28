# Streamlit Human-in-the-Loop Dashboard Guide

> **Audience:** Written for anyone—especially finance auditors, operations managers, and non-technical stakeholders, as well as developers. It explains what each of the 4 dashboard pages at `http://localhost:8501` does, how the dashboard cleanly separates safe read-only database queries from state-changing Agent API calls, how HTML audit reports and original PDF/PNG invoice pages are rendered inside the browser, and how automated `AppTest` and live integration tests verify every screen.

---

## 1. What This Service Does (in Plain English)

Imagine a bank loan officer's review desk. Instead of digging through server folders, raw SQL tables, or terminal commands, the officer sits at one clean screen where they can:
- Upload new invoices (and optional e-mail cover notes),
- See every invoice waiting for human sign-off along with the AI's recommendation and side-by-side discrepancies,
- Open the original PDF/PNG scan right next to the extracted text, English translation, and formatted HTML audit report,
- Type corrections to misread invoice numbers or prices and send the invoice back for automatic re-validation,
- Inspect any past invoice's complete dossier (every report version displayed first, original document, parsed data, and every human edit/decision/re-validation in the audit trail), and
- Ask plain-English questions in a chat box (*"How many invoices were rejected?"* or *"Why was the HafenLogistik invoice flagged?"*) and inspect/rebuild the Qdrant vector index from PostgreSQL.

That control center is **`streamlit-ui`** (`streamlit-ui:v2.0.2`, port `8501`).

### The Golden Architecture Rule: Strict Read vs. Write Separation

The dashboard intentionally splits its backend communication into **three clean channels**:

| Channel | Module | Target | Allowed Operations | Why This Matters |
|---|---|---|---|---|
| **Audit Reads** | `streamlit_ui/lib/db.py` | PostgreSQL (`audit` schema) as role **`audit_reader`** | `SELECT` only (enforced by PostgreSQL `default_transaction_read_only = on` and `5s` timeout) | Fast dashboards and tables with **zero risk** of the UI accidentally overwriting or corrupting audit history. |
| **Writes, Files & AI Actions** | `streamlit_ui/lib/api.py` | **`agent`** (`http://agent:8000`) | Upload, Approve/Reject/Correct, Re-validate, Ask Q&A, HTML & PDF reports, PDF page previews, Original file downloads, Qdrant reindex | Keeps LangGraph and PostgreSQL advisory locks strictly in charge of every state change and workflow step. |
| **ERP Master Viewer** | `streamlit_ui/lib/api.py` | **`mock-erp`** (`http://mock-erp:8000`) | `GET /pos`, `GET /vendors`, `GET /skus` | Respects the microservice boundary—the UI never connects directly to `erp.*` tables in PostgreSQL. |

---

## 2. Where Everything Lives in the Project

```text
.
├── streamlit_ui/
│   ├── .streamlit/config.toml        # Light blue-slate Streamlit theme (#2563eb primary, #f8fafc canvas, #eff6ff sidebar)
│   ├── Dashboard.py                  # Landing page: unified header, Audit Summary 2x3 status grid + Total pill, multi-file upload (50 MB) + scrollable upload log
│   ├── pages/
│   │   ├── 1_Review.py               # HITL Review Queue: live search + hover '?' help, HTML/PDF report, side-by-side Document & Correct Values, Approve/Reject/Manual Review
│   │   ├── 2_Documents.py            # End-to-End Explorer: live search + hover '?' help, human-readable statuses, Reports (1st, document view) -> side-by-side Document & Parsed Data -> Audit Trail & Re-Validate card
│   │   └── 3_Audit_Assistant.py      # Audit Assistant Q&A: themed avatars, concise source label, background non-blocking queries, built-in greetings/help & Search Index sidebar
│   ├── lib/
│   │   ├── api.py                    # 14 HTTP helpers for agent (:8000) & mock-erp (:8000) (incl. report_html/report_pdf with view) + AgentError wrapper & latency/error logging
│   │   ├── db.py                     # Read-only Postgres client (audit_reader, auto-reconnect w/ logging, UUID-to-str DataFrames, query functions)
│   │   ├── logging_utils.py          # Idempotent UTC stdout logger (streamlit_ui.<component>, Spec 8.1 stdout-only)
│   │   └── views.py                  # Reusable UI blocks: theme CSS, page_header, status_summary_grid, upload_results_panel, invoice_selector (+ hover '?' help), format_status/status_badge, format_language, live_input_kwargs, QueryJob/start_query_job, fullscreen zoom document_viewer, extracted_fields, report_block, feedback_history
│   ├── requirements.txt              # Slim 4-package list: streamlit, httpx, psycopg[binary], pandas
│   ├── Dockerfile                    # 2-stage BuildKit image using pinned uv pip, shared uv-cache & COPY --link (0.0.0.0:8501, 50 MB upload cap, UID 10003)
│   └── Dockerfile.dockerignore       # Per-Dockerfile BuildKit ignore: default-deny `*`, allows requirements.txt, Dashboard.py, .streamlit/**, lib/**, pages/**, excludes Dockerfile*
└── tests/
    ├── unit/
    │   ├── test_streamlit_ui.py      # 10 tests covering lib/{api,db,views}, live search, background Q&A & AppTest execution of all 4 pages
    │   └── test_streamlit_ui.log     # Detailed grouped log
    └── integration/
        ├── test_services_live.py     # Live HTTP checks on :8501, live lib/api.py -> agent/mock-erp, live HTML report fetch
        └── test_services_live.log    # Detailed grouped log
```

---

## 3. Architecture & Page Navigation Map

```mermaid
flowchart TB
    USER["Finance Reviewer\nBrowser: http://localhost:8501"] --> UI

    subgraph UI["streamlit-ui Container (Port 8501)"]
        HOME["Dashboard.py\nAudit Summary (2x3 Grid) +\nMulti-File Upload (50 MB)"]
        REV["pages/1_Review.py\nHITL Queue + Live Search +\nReport -> Document & Correct Values (Side-by-Side) ->\nAudit History & Sign-Off"]
        DOC["pages/2_Documents.py\nDocument Explorer + Live Search +\nReports -> Document & Parsed Data (Side-by-Side) ->\nAudit Trail & Mandatory Re-Validate Card"]
        ASK["pages/3_Audit_Assistant.py\nAudit Assistant Chat +\nBackground Queries + Defaults +\nSearch Index Sidebar"]
        LIB_DB["lib/db.py\n(Read-Only SQL)"]
        LIB_API["lib/api.py\n(HTTP Client)"]
        LIB_VIEWS["lib/views.py\n(Reusable Components & Theme)"]
    end

    HOME & REV & DOC --> LIB_DB
    HOME & REV & DOC & ASK --> LIB_API
    HOME & REV & DOC & ASK --> LIB_VIEWS

    LIB_DB -->|"SELECT only\nrole: audit_reader"| PG[("postgres:16 (:5432)\naudit schema")]
    LIB_API -->|"Writes, HTML/PDF, Pages,\nDecisions, Q&A, Reindex"| AG["agent (:8000)\nFastAPI + LangGraph"]
```

---

## 4. Detailed Walkthrough of All 4 Pages

### Page 1: `Dashboard.py` — Audit Dashboard (Audit Summary & Invoice Upload)
- **Unified header & theme:** Applies the light blue-slate theme (`streamlit_ui/.streamlit/config.toml` + `views.apply_theme()`) and renders `AI Invoice Auditor`, page title `Audit Dashboard`, and a crisp one-sentence description via `views.page_header(...)`.
- **Audit Summary (2×3 tile grid):** Queries `db.status_counts()` and renders a compact 2×3 responsive tile grid via `views.status_summary_grid(counts)` covering `Awaiting Review`, `Approved`, `Rejected`, `Auto Rejected`, `Validation Error`, and `Failed`, paired with a `Total Invoices · N` pill.
- **Upload New Invoices:** Expanded by default for immediate intake; accepts multiple `.pdf`, `.docx`, `.png`, `.txt`, and `.json` files up to **50 MB per file** (matching backend `MAX_FILE_SIZE_MB=50` and `STREAMLIT_SERVER_MAX_UPLOAD_SIZE=50`).
  - **Smart upload ordering:** Sorts selected files with `key=lambda u: not u.name.lower().endswith(".json")` so e-mail metadata `.json` files arrive in `data/incoming/` *before* the invoice attachments—ensuring the folder monitor links sender, subject, and PO hints on the very first pass.
  - **Scrollable upload log & Refresh reset:** Displays outcomes inside a fixed-height scrollable log (`views.upload_results_panel(...)`); clicking **Refresh** increments `uploader_key`, clears previous upload results, and reloads live counts.

### Page 2: `pages/1_Review.py` — Human-in-the-Loop (HITL) Review Queue
- **Reviewer accountability:** Requires entering your reviewer name inside the **Decision & Audit Sign-Off** card (`Reviewer name *`). Until a name is entered, all three decision buttons stay disabled with a clear caption; the name persists across reruns via session state (`key="reviewer"`).
- **Queue & live guard:** Reads `db.awaiting_review()` (newest first). By default the dropdown shows only the **5 most recent** invoices; typing into the live **Search invoices** input dynamically filters across all pending invoices by invoice ID, invoice number, vendor name/ID, PO, file name, status, amount, currency, or date in any token order (always capping results to the latest 5, and narrowing to a single document when full identifying details are entered). A compact theme-matched **`?`** help icon sits beside the **Pending Queue** title—hovering displays a concise **How Search Works** tooltip covering all search modes and closes automatically as soon as the cursor leaves. If empty, shows `"All caught up — nothing is waiting for review."` and stops cleanly. When an invoice is picked, calls `api.pending_review(invoice_id)` to verify the LangGraph thread is still paused at the HITL interrupt (preventing stale-tab double approvals).
- **Header summary strip & review-limit warning:** Displays colored human-readable `System Recommendation` badge (`Approve`, `Manual Review`, `Reject`), discrepancy count, `review_cycle / max_review_cycles`, and detected source language formatted with full name and ISO shortform in brackets (e.g., `German (de)`, `English (en)`). When `review_cycle >= max_review_cycles` (3/3), renders a prominent red alert: *"Review limit reached: another 'Manual review' will AUTO-REJECT this invoice."*
- **Three focused tabs:**
  1. **Report:** Calls `views.report_block(invoice_id, reports[0])` showing the plain-English summary, recommendation reasons, sorted discrepancy table, and the always-visible **Detailed Audit Report** card (`st.iframe(..., height=720)`).
  2. **Document & Correct Values** *(side-by-side comparison workspace)*:
     - **Left column (`views.document_viewer(inv, compact=True)`):** Single bordered **Document** card with `Download Original`, formatted language/extraction metadata caption, and inner tabs (`Original Preview` with hover fullscreen zoom 50%–250% for PDF/PNG, `Extracted Text`, and `English Translation` when present).
     - **Right column (Correct Values):** Pre-fills 10 header text inputs in a balanced 2×5 grid and an interactive `st.data_editor` table for line items (`line_no` locked; `item_code`, `description`, `qty`, `unit_price`, `total` editable) using the *effective* values from the latest report—allowing the reviewer to compare the scanned invoice and edit fields without switching tabs. Automatically computes a clean diff list (`{"field_path": "header.total_amount", "corrected_value": "1750.00"}` or `"line_items[1].unit_price"`) with a staged-corrections banner, plus a collapsed **Original Parsed Data (read-only)** expander underneath (`views.extracted_fields(inv, header_cols=2)`).
  3. **Audit History:** Renders the full-width `views.feedback_history(invoice_id)` card showing all prior reviewer decisions, field corrections, and re-validation requests (`db.feedback(invoice_id)`), with formatted timestamps, human-readable action labels, and a clean empty-state notice.
- **Decision buttons & safety reminder:** Three buttons — **Approve**, **Reject**, and **Manual review (save corrections & re-validate)** — plus an optional comment box. If a reviewer edits fields in the **Document & Correct Values** tab and accidentally clicks **Approve**, a warning reminds them that corrections are only applied with **Manual review** (`corrections=[]` is sent on Approve/Reject). After submission, displays the outcome and refreshes (`st.rerun()`).

### Page 3: `pages/2_Documents.py` — End-to-End Document Explorer & Re-Validation
- Loads up to 1,000 invoices across **every status** (`extracted`, `awaiting_review`, `approved`, `rejected`, `auto_rejected`, `validation_error`, `failed`). By default the selector dropdown displays only the **5 most recent** records, and the live **Search invoices** field dynamically filters across all loaded invoices by invoice ID, invoice number, vendor name/ID, PO, file name, status, amount, currency, or date in any order (capped to the latest 5 matches, narrowing to the exact single document when full details are given). A compact theme-matched **`?`** help icon beside the **Invoice Dossier** title reveals the **How Search Works** guide on hover and automatically closes when the cursor moves away.
- Top strip displays human-readable `Status` badge (`Awaiting Review`, `Approved`, etc.), `System Recommendation` badge, `Total Amount` + Currency, and formatted Qdrant `Search Index` state (`Pending`, `Indexed`, `Index Failed`). Also shows `final_decision_reason` or a red error banner (`error_step` + `error_message`) if anything failed.
- **Three tabs in order:**
  1. **Reports** *(1st and displayed by default)* — Expandable accordions for *every* report version `vN` down to `v1`, with the newest version automatically expanded (`expanded=i == 0`) and rendered via `views.report_block(invoice_id, report, view="document")` (showing current invoice status + Download HTML / Download PDF + embedded iframe).
  2. **Document & Parsed Data** *(side-by-side comparison workspace)* — **Left column** renders the single-card **Document** viewer (`views.document_viewer(inv, compact=True)`) with `Original Preview` (hover fullscreen zoom `50%`–`250%`), `Download Original`, `Extracted Text`, and `English Translation`; **Right column** renders **Parsed Data** (`views.extracted_fields(inv, header_cols=2)`) with a balanced 2×5 read-only header grid, provenance notes (`derived`, `invalid_fields`, email metadata), and the line items table directly beside the document.
  3. **Audit Trail** — Full-width **Human Feedback & Decisions** log via `views.feedback_history(invoice_id)` (append-only reviewer decisions, field corrections, and re-validation requests; raw file events are not shown in the UI).
- **Re-Validate Invoice card:** Shown whenever `status` is `approved`, `rejected`, `auto_rejected`, or `validation_error`. Requires both mandatory **`Reviewer name *`** and **`Reason *`** fields (marked with `*` consistent with the Review page). The **Re-validate** button stays disabled until both non-empty fields are filled—automatically enabling itself via live inputs once both are provided—and calls `api.revalidate(...)` to re-run data + ERP validation without re-OCR or re-translation (useful after ERP PO data is fixed or an ERP outage recovers).

### Page 4: `pages/3_Audit_Assistant.py` — Audit Assistant
- Sidebar provides optional `Invoice ID` filter, optional exact `Vendor Name` filter, and a **Clear Conversation** button (which also cancels any in-flight background query so stale results never appear in a cleared chat).
- Keeps full conversation turns in `st.session_state.history` using Streamlit's native `st.chat_message` bubbles with distinct, theme-matched Material icons (`:material/person:` for human messages and `:material/auto_awesome:` for AI assistant messages) and a light, blue-accented `st.chat_input`. On follow-up questions, forwards up to the last 10 completed chat turns (`history`) to `POST /query` so the agent resolves pronouns and multi-invoice references using the full prior conversation context.
- **Non-blocking background query processing with live A2A SSE progress:** Queries run via `views.start_query_job()` on a background daemon thread tracked in `st.session_state["pending_query"]`, calling `api.ask_stream()` against `POST /query/stream` (automatically falling back to `api.ask()` / `POST /query` when streaming is unavailable) and polled cleanly inside a lightweight `@st.fragment(run_every=0.4)`. As Google ADK's `adk-rag-agent` progresses over A2A SSE (`routing` → `retrieving` → `augmenting` → `generating` → `reflecting` → `completed`), `QueryJob.status_text` updates live in the animated indicator—never leaking unverified draft text before the RAGAS reflection gate completes. Switching to another page never cancels or loses an in-flight RAG/SQL query: returning after completion displays the generated answer immediately, while returning mid-query continues showing the live progress indicator until completion.
- **Built-in conversational responses:** Common greetings and assistant questions (e.g., *"hi"*, *"what is your name?"*, *"what are your capabilities?"*, *"how would you assist me?"*, *"what can you do?"*, *"what questions can I ask?"*, *"how do you work?"*, *"thanks"*, *"bye"*) are answered instantaneously with zero LLM calls via `core_agents/rag_agents/rag.py::match_default_response()` and labeled **`Answered via Assistant`**, while real invoice/audit queries (even with leading greetings like *"Hi, how many invoices were rejected?"*) still route cleanly through SQL or RAG.
- Under every assistant reply, displays only a concise, professional source label (`Answered via SQL`, `Answered via RAG`, `Answered via Cache`, or `Answered via Assistant`)—keeping the conversation uncluttered without exposing raw SQL queries or source tables in the UI.
- A collapsed **Search Index** sidebar expander shows the indexed chunk count via `api.index_stats()` and provides a **"Rebuild Search Index"** button (`api.reindex()`) without loading bulk data tables.

---

## 5. Detailed Script Walkthrough of Shared Libraries (`streamlit_ui/lib/`)

### A. `streamlit_ui/lib/api.py` — HTTP Client (14 Operations)
- Reads `AGENT_URL` (default `http://agent:8000`) and `ERP_URL` (default `http://mock-erp:8000`).
- Uses `_TIMEOUT = httpx.Timeout(10.0, read=300.0)` — fast 10-second connect timeout, generous 300-second read timeout because submitting `"manual_review"` or triggering a full Qdrant reindex runs live ERP + Bedrock LLM calls before returning.
- **`AgentError(status, detail)`:** Uniform exception wrapper. Network errors (`httpx.HTTPError`) become `AgentError(0, "service unreachable: ...")`; HTTP `>= 400` responses extract FastAPI's JSON `detail` field cleanly so pages show readable messages instead of raw stack traces.
- **Graceful helpers:** `health()` catches `AgentError` and returns `{"status": "down", "detail": ...}` cleanly when the agent is restarting; `pending_review()` turns HTTP `404` into `None` so `1_Review.py` shows a friendly refresh notice if another reviewer already decided the invoice.
- **All 15 HTTP helpers covered (14 agent + 1 mock-erp):** `health`, `pending_review`, `submit_decision`, `revalidate`, `ask`, `ask_stream` (SSE consumer for `POST /query/stream` with live `on_status` callback + automatic fallback to `ask()`), `upload`, `scan_now`, `report_html(invoice_id, version, view=...)`, `report_pdf(invoice_id, version, view=...)`, `page_image` (returns `(png_bytes, int(X-Page-Count))`), `original_file`, `reindex`, `index_stats`, and `erp_list("pos" | "vendors" | "skus")`.

### B. `streamlit_ui/lib/db.py` — Read-Only PostgreSQL Layer
- **`_dsn()`:** Builds the PostgreSQL URI from `READER_DB_USER`, `READER_DB_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`, and `POSTGRES_DB`, safely percent-encoding special characters via `urllib.parse.quote(..., safe="")`.
- **`@st.cache_resource _conn()`:** Reuses one `autocommit=True`, `row_factory=dict_row`, `search_path=audit` connection across reruns.
- **Automatic reconnect in `query()`:** Catches `psycopg.OperationalError` (for example, if the `postgres` container restarted), calls `_conn.clear()`, opens a fresh connection, and retries once automatically.
- **UUID normalization in `df()`:** Converts PostgreSQL `UUID` objects to plain Python `str` so Streamlit's Arrow/Pandas dataframe widgets and selectbox keys never throw serialization errors.
- **Read-only queries:** `status_counts`, `invoice_overview`, `awaiting_review`, `invoice_choices`, `invoice`, `line_items`, `reports`, `discrepancies` (sorted by severity: `reject` → `manual_review` → `flag` → `info`), `feedback`, and `file_events`.

### C. `streamlit_ui/lib/views.py` — Reusable Visual Components & HTML/PDF Report Delivery
- **`format_status()`, `status_badge()` (`STATUS_LABELS`/`BADGE`) & `format_language(code)`:** Consistent human-readable labels, color-coded Markdown badges (`:green[Approve]`, `:orange[Manual Review]`, `:red[Reject]`, `:green[Approved]`, `:red[Rejected]`, `:red[Auto Rejected]`), and full ISO language formatting (`German (de)`, `English (en)`, `Spanish (es)`, etc.) across metrics, status strips, and document metadata captions.
- **`apply_theme()`, `page_header()`, `status_summary_grid()`, & `upload_results_panel()`:** Shared light blue-slate theme CSS (`_THEME_CSS`), unified application + page header card, 2×3 lifecycle status tile grid, and fixed-height (170 px) scrollable upload results box.
- **`invoice_selector(...)`, `filter_invoice_records()`, `format_detected_at()`, & `search_title_with_help_html(title)`:** Shared live-search and recent-5 dropdown toolbar used by both Review and Documents pages, pairing the container title with a theme-matched hover `?` tooltip (`pointer-events: none` so it closes immediately when the cursor leaves) explaining all search options.
- **`live_input_kwargs()`, `chat_avatar()`, `format_answer_source()`, `processing_indicator_html()`, & `QueryJob` / `start_query_job()`:** Enables live text-input commit (`live="200ms"`) when supported by the installed Streamlit version (auto-enabling **Re-validate** once both mandatory fields are filled), provides themed Material chat avatars and concise source labels, and runs Audit Assistant queries on a background daemon thread so page navigation never aborts an in-flight response.
- **`document_viewer(inv, compact=False)` & `clamp_zoom()`:** Supports both standalone two-column mode (`compact=False`) and single-card side-by-side mode (`compact=True`, used in `1_Review.py` and `2_Documents.py`). Renders PDF/PNG pages via `api.page_image()` with a hover fullscreen button opening a zoomable overlay (`50%`–`250%` in `25%` steps, `Ctrl+wheel`, keyboard `+`/`-`/`0`/`Esc`) and page picker if `page_count > 1`, or an info note for DOCX + **Download Original** button, alongside tabbed read-only text areas (`Extracted Text` + `English Translation` when present) and formatted language/translation/OCR metadata caption.
- **`extracted_fields(inv, header_cols=4)`:** Configurable disabled header grid (`header_cols=2` for a balanced 2×5 grid in side-by-side mode; `header_cols=4` full-width) showing exact values *as extracted*, plus captions for `extras["derived"]`, `extras["invalid_fields"]`, e-mail sender/subject/timestamp, and the line-items table.
- **`report_block(invoice_id, report, view="review"|"document")`:** Renders the report version header, recommendation badge, plain-English summary, bullet reasons, discrepancies table (or green `"No discrepancies found."`), and an always-visible **Detailed Audit Report** card with **Download HTML** and **Download PDF** buttons plus `st.iframe(..., height=720)`. Raw JSON is omitted from the auditor UI (remaining stored in Postgres and exposed via the API for machine consumption). If HTML loading fails, shows a clean `st.warning(...)` instead of crashing the page.
- **`feedback_history(invoice_id)`:** Full-width **Human Feedback & Decisions** card shared by `1_Review.py` (**Audit History**) and `2_Documents.py` (**Audit Trail**), formatting timestamps and action labels cleanly with an entry count and a friendly empty-state notice when no feedback exists yet.

### D. `streamlit_ui/lib/logging_utils.py` — Structured Stdout Logging & Host Log Archival
- Configures an idempotent `streamlit_ui` parent logger writing strictly to `sys.stdout` (Spec 8.1) in uniform UTC format (`YYYY-MM-DDTHH:MM:SS.mmmZ | LEVEL | streamlit | <component> | <message>`), respecting `LOG_LEVEL` (passed via `compose.yaml`) without duplicating handlers across Streamlit reruns.
- Records concise, non-overloaded operational events across `lib/api.py` (mutating requests, slow reads, `4xx`/`5xx`/unreachable errors), `lib/db.py` (initial read-only connection, automatic reconnects), `Dashboard.py` (upload batches), `1_Review.py` (reviewer sign-off decisions), `2_Documents.py` (revalidation triggers), and `3_Audit_Assistant.py` (Q&A dispatches, completions, and Search Index rebuilds).
- Collected automatically in real time on `docker compose up -d` by `integrations/log_collector.py` into **`logs/streamlit/<YYYY-MM-DD_HH-MM-SS>.log`** and merged into **`logs/system/<YYYY-MM-DD_HH-MM-SS>.log`** (see [Logging & Real-Time Observability](logging_and_observability.md)).

---

## 6. Configuration & Failure Handling

| Environment Variable | Default | Used By | Purpose |
|---|---|---|---|
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` | `postgres` / `5432` / *(required)* | `lib/db.py` | PostgreSQL service address on `audit-net`. |
| `READER_DB_USER` / `READER_DB_PASSWORD` | *(required from `.env`)* | `lib/db.py` | Least-privilege read-only `audit_reader` credentials. |
| `AGENT_URL` | `http://agent:8000` | `lib/api.py` | Internal Docker service URL for the AI Agent API. |
| `ERP_URL` | `http://mock-erp:8000` | `lib/api.py` | Internal Docker service URL for Mock-ERP master data. |
| `LOG_LEVEL` | `INFO` | `lib/logging_utils.py` | Controls stdout log verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `STREAMLIT_BROWSER_GATHER_USAGE_STATS` | `false` (in Dockerfile) | Streamlit runtime | Disables external telemetry pings inside containers. |
| `STREAMLIT_SERVER_MAX_UPLOAD_SIZE` | `50` (in Dockerfile) | Streamlit runtime | Matches backend `MAX_FILE_SIZE_MB=50` upload limit. |

| Edge Case / Failure Scenario | Exact UI Behavior |
|---|---|
| `postgres` container restarts while dashboard is open | `db.query()` catches `psycopg.OperationalError`, clears `@st.cache_resource`, reconnects, and finishes the query seamlessly. |
| `agent` container is temporarily down | Read-only views continue working from PostgreSQL; write/action calls (`upload`, `submit_decision`, `revalidate`, `ask`, `report_html`) catch `AgentError` and display clean inline error/warning notices instead of crashing. |
| Two reviewers open the same invoice in `1_Review.py` | First click locks the invoice in Postgres and finishes; second reviewer receives HTTP `409` or `404` and sees a clean warning to refresh. |
| User switches pages while an Audit Assistant query is running | The daemon `QueryJob` finishes in the background; returning after completion renders the answer immediately, while returning mid-query restores the animated `"Analyzing audit records..."` indicator until done. |
| HTML report file is missing or unavailable | `views.report_block()` catches `AgentError` and renders `st.warning("Could not load the detailed audit report: ...")` while still showing summary and discrepancies. |
| DOCX invoice opened in Document Viewer | Displays an info notice that Word documents have no page preview, shows `Extracted Text` directly (plus `English Translation` if present), and keeps the **Download Original** button. |

### Docker Image Version History (`streamlit-ui`)

| Version | Summary | Details |
|---|---|---|
| `v1.0.0` | Initial build | Initial slim Streamlit + `httpx` + `psycopg` + `pandas` build binding `0.0.0.0:8501` as non-root `USER app`. |
| `v1.1.0` | Restructure build layers | Two-stage BuildKit stacking isolating `/opt/venv` beneath `APP_UID` and ordered `lib/` → `pages/` → landing page layers. |
| `v2.0.0` | Used `uv pip install` | Switched Stage 1 to pinned `uv` (`ghcr.io/astral-sh/uv:0.6.14`), `uv venv`, `--no-compile`, BuildKit cache mount, and artifact pruning (`889 MB` → `692 MB`). |
| `v2.0.1` | Optimize build & theme/upload config | Added `COPY --link`, shared `id=uv-cache` mount across services, parallel `COMPOSE_BAKE=true` builds, `.streamlit/config.toml` light theme, and `50 MB` max upload size. |
| `v2.0.2` *(current)* | Faster build & slimmer UI | Single-layer bind-mounted Stage 1 (`uv` + `requirements.txt`), fast Python pruning of unused `pyarrow` Flight/S3 libs & `pydeck` (`692 MB` → `565 MB`), and `useradd --no-log-init` + `WORKDIR /app` before `COPY --link /opt/venv`. |

*(See [Docker Containerization & Image Build Layers](docker_and_image_builds.md) for the full layer stack.)*

---

## 7. Automated Tests & Grouped Logs

Every shared module (`lib/api.py`, `lib/db.py`, `lib/views.py`) AND all 4 Streamlit pages are executed and clicked programmatically using Streamlit's official headless **`AppTest`** harness, plus verified against the live running container on `:8501`.

- **Unit Test Script (10 tests):** [tests/unit/test_streamlit_ui.py](../../tests/unit/test_streamlit_ui.py) → [tests/unit/test_streamlit_ui.log](../../tests/unit/test_streamlit_ui.log)
- **Live Integration Script (4 tests):** [tests/integration/test_services_live.py](../../tests/integration/test_services_live.py) → [tests/integration/test_services_live.log](../../tests/integration/test_services_live.log)

### Complete Test Coverage Table

| Suite | # | Test Function | What It Verifies |
|---|---|---|---|
| Unit | 1 | `test_ui_api_all_agent_and_erp_endpoints_and_error_handling` | Exercises all 14 HTTP helpers in `lib/api.py` (16 HTTP requests including 404/500 paths, `report_html` & `report_pdf`, `X-Page-Count` parsing), `AgentError` JSON/text extraction, 404→`None` on `pending_review`, and `health()` down fallback. |
| Unit | 2 | `test_ui_db_dsn_reconnect_uuid_df_and_queries` | Verifies `_dsn()` password percent-encoding, automatic single reconnect after `psycopg.OperationalError`, UUID→`str` DataFrame conversion, and query helpers. |
| Unit | 3 | `test_ui_views_report_block_passes_html_to_iframe_and_handles_error` | Confirms `report_block()` renders the **Detailed Audit Report** directly via `st.iframe(..., height=720)` with HTML/PDF download buttons and no JSON dump, degrades cleanly to `st.warning` on `AgentError`, and verifies fullscreen zoom clamping. |
| Unit | 4 | `test_streamlit_home_page_renders_health_metrics_and_table` | Runs `Dashboard.py` via `AppTest`, asserting unified app/page header, Audit Summary 2×3 status grid, 50 MB upload caption, scrollable upload results log, and Refresh state reset. |
| Unit | 5 | `test_streamlit_review_page_empty_and_correction_submission` | Runs `1_Review.py` in empty state, then with a cycle `3/3` invoice: verifies tab order (`Report` → `Document & Correct Values` side-by-side → `Audit History`), red review-limit alert, full source language display (`German (de)`), hover `?` search help icon, enters reviewer name, edits `header.total_amount` to `1750.00`, clicks **Manual review**, and confirms exact payload submitted to `api.submit_decision()`. |
| Unit | 6 | `test_streamlit_documents_page_and_revalidate_form` | Runs `2_Documents.py` via `AppTest`, verifies tab order (`Reports` → `Document & Parsed Data` side-by-side → `Audit Trail`) with the latest report expanded first, `System Recommendation` & human-readable status badges, `format_language()` formatting (`German (de)`), hover `?` search help icon, mandatory `Reviewer name *` + `Reason *` gating (disabled until both non-empty fields are filled), and exact `api.revalidate()` submission. |
| Unit | 7 | `test_streamlit_ask_page_chat_sql_ragas_and_clear` | Runs `3_Audit_Assistant.py` via `AppTest`, verifies themed Material chat avatars, concise `Answered via SQL` / `Answered via Assistant` source labels without raw SQL/table clutter, light-blue chat input styling, and **Clear Conversation**. |
| Unit | 8 | `test_streamlit_ask_page_vector_index_rebuild` | Runs `3_Audit_Assistant.py` via `AppTest`, verifies the sidebar `Indexed Chunks` metric, and triggers **Rebuild Search Index** calling `api.reindex()`. |
| Unit | 9 | `test_review_and_documents_recent_5_dynamic_search_filtering` | Verifies default latest-5 dropdown cap, order-independent multi-token filtering, exact-match narrowing, and graceful empty-match handling on both `1_Review.py` and `2_Documents.py`. |
| Unit | 10 | `test_audit_assistant_background_query_survives_page_switch` | Verifies background daemon query execution on `3_Audit_Assistant.py`, live `"Analyzing audit records..."` indicator when returning mid-query, immediate response display when returning after completion, and cancellation on **Clear Conversation**. |
| Live | 2–4 | `test_live_streamlit_ui_health_and_frontend_serving`, `test_live_streamlit_api_client_against_agent_and_mock_erp`, `test_live_html_report_delivery_agent_to_streamlit_client` | Confirms live `http://127.0.0.1:8501/_stcore/health` returns `200 'ok'`, `/` serves the app bundle, `lib/api.py` queries live Agent (`:8000`) & Mock-ERP (`:8001`), and live HTML reports flow cleanly from Agent to `api.report_html()`. |

### Real Log Excerpt from `tests/unit/test_streamlit_ui.log`

```text
2026-11-21 18:01:00 | INFO    | test_streamlit_ui | === START: Streamlit UI & HTML Report Delivery Unit Tests ===
2026-11-21 18:01:00 | INFO    | test_streamlit_ui |   verified 16 distinct HTTP calls + AgentError + health down fallback
2026-11-21 18:01:00 | INFO    | test_streamlit_ui |   iframe_calls=1 | height=720 | downloads=[('Download HTML', 'audit_report_RE-2025-004_v1.html'), ('Download PDF', 'audit_report_RE-2025-004_v1.pdf')]
2026-11-21 18:01:00 | INFO    | test_streamlit_ui | PASS [4/8]: Dashboard.py rendered cleanly with header, Audit Summary 2x3 grid, scrollable upload log, and Refresh reset
2026-11-21 18:01:00 | INFO    | test_streamlit_ui |   submitted decision: invoice_id=11111111-2222-3333-4444-555555555555 action=manual_review reviewer=auditor-alice corrections=[{'field_path': 'header.total_amount', 'corrected_value': '1750.00'}]
2026-11-21 18:01:01 | INFO    | test_streamlit_ui |   revalidate submitted: ('11111111-2222-3333-4444-555555555555', {'requested_by': 'ops-lead', 'reason': 'ERP updated'})
2026-11-21 18:01:01 | INFO    | test_streamlit_ui | PASS [7/8]: 3_Audit_Assistant.py themed avatars, concise source label, clean UI, and clear verified
2026-11-21 18:01:01 | INFO    | test_streamlit_ui | PASS [9/9]: Recent-5 cap, order-independent multi-token filtering, exact match, and empty state verified
2026-11-21 18:01:02 | INFO    | test_streamlit_ui | PASS [10/10]: Background RAG execution, return-while-processing, return-after-completion, and cancel-on-clear verified
```

### Manual Verification & URL Reference

| URL | Method | Purpose |
|---|---|---|
| `http://localhost:8501` | `GET` | **Audit Dashboard** — live KPI cards across 6 statuses + multi-file invoice upload |
| `http://localhost:8501/Review` | `GET` | **HITL Review Queue** — inspect flagged invoices, view HTML/PDF reports, apply corrections & Approve/Reject |
| `http://localhost:8501/Documents` | `GET` | **Document Explorer** — search any processed invoice, inspect versions/original file & trigger re-validation |
| `http://localhost:8501/Audit_Assistant` | `GET` | **Audit Assistant** — natural-language Q&A over SSE (`POST /query/stream`) |
| `http://localhost:8501/_stcore/health` | `GET` | Streamlit container health probe (`200 ok`) |

```bash
# Verify Streamlit container liveness & root HTML serving
curl -s http://localhost:8501/_stcore/health && echo
curl -sI http://localhost:8501 | head -n 6
```

### How to Run Automated Tests

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_streamlit_ui.py tests/integration/test_services_live.py -v
```

---

## 8. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **User Login & Reviewer Identity** | Reviewer name is entered manually on the HITL Review page (`auditor` text input). | Integrate OIDC/SSO login so `reviewer` is auto-populated from the signed-in identity and audit decisions are non-repudiable. |
| **Bulk Review & Export** | Invoices are reviewed and downloaded one at a time on `1_Review` and `2_Documents`. | Add bulk approve/reject for low-risk invoices and a filtered multi-invoice CSV/ZIP export on the Dashboard. |
| **Pagination for Large Queues** | Document tables and review queues load recent records directly into Streamlit state. | Add server-side pagination, date-range filters, and vendor/status sorting for high-volume invoice histories. |
| **Live Queue Auto-Refresh** | Dashboard counts update on manual refresh or page navigation. | Add an optional lightweight polling toggle (e.g., 10s auto-refresh via `st.fragment(run_every=...)`) for live ingestion monitoring. |
