# Audit Reporting & HTML/PDF/CSV Delivery to Streamlit UI Guide

> **Audience:** Written for anyone—including non-technical finance auditors and engineers. It explains how the Reporting Agent decides its recommendation (`approve`, `manual_review`, or `reject`), writes machine-readable JSON and print-ready standalone HTML5 reports (safely protected against XSS injection), exports zero-dependency monochrome PDF 1.4 and formula-injection-safe CSV reports on demand, commits them atomically before human review starts, and securely passes HTML/PDF/CSV reports from the `agent` container to the `streamlit-ui` dashboard to render directly inside an embedded `st.iframe` with one-click download buttons.

---

## 1. What This Feature Does (in Plain English)

After Data Validation and Business Validation finish comparing an invoice against company rules and ERP records, a human auditor needs a clear, printable, formal audit statement—not raw Python dictionaries!

This subsystem handles **generating JSON, HTML5, and print-ready PDF reports AND delivering them safely to the browser**:
1. **Deterministic Recommendation Policy (`decide_recommendation`):** Never delegates approve/reject recommendations to an LLM—strict policy rules from `config/rules.yaml` guarantee identical findings always produce the exact same recommendation.
2. **Executive Prose Summary (`summarize`):** Calls `LLM_FAST_MODEL` (Amazon Nova 2 Lite) with `report_summarizer.yaml` to write a concise plain-English summary (≤120 words). If Bedrock is temporarily unreachable or returns blank text, it seamlessly falls back to a clean deterministic template (`_fallback_summary`) so an audit report is **never lost**.
3. **Versioned Outputs (`v<N>.json` + `v<N>.html` + on-demand PDF & CSV):**
   - **JSON (`v1.json`, `v2.json`, ...):** Stored both on the `/outputs/reports/<invoice_id>/` volume and inside `audit.reports.report_json` (JSONB) in PostgreSQL for RAG indexing and downstream tooling.
   - **HTML5 (`v1.html`, `v2.html`, ...):** Self-contained, print-ready formal audit statement featuring invoice header details, formatted source language (`Full Name (code)`, e.g. `German (de)`), OCR & translation confidence, line-item table, validation discrepancies, and the matched ERP Purchase Order snapshot—supporting both `review` view (System Recommendation badge) and `document` view (Current Invoice Status badge + recommendation subtitle).
   - **PDF (`core_agents/report_pdf.py`):** Zero-dependency monochrome PDF 1.4 generator with automatic multi-page pagination, repeating table headers, footers, and the same `review` / `document` view modes.
   - **CSV (`core_agents/reporting.py → render_csv`):** Formula-injection-safe CSV audit statement (`SUMMARY`, `LINE_ITEM`, and `DISCREPANCY` sections) exported on demand via `?format=csv` for spreadsheet workflows.
4. **Secure Service-to-Service Delivery to Streamlit UI:**
   - The `streamlit-ui` container intentionally has **no filesystem mount** to `/outputs/reports/`.
   - Instead, Streamlit fetches reports over the internal Docker bridge network via `GET http://agent:8000/invoices/{invoice_id}/reports/{version}?format=html|pdf|csv&view=review|document` and renders the HTML directly inside an always-visible **Detailed Audit Report** card (`st.iframe(..., height=720)`) with **Download HTML**, **Download PDF**, and **Download CSV** buttons—displayed as the **first tab** on both the **Review** (`Report` tab) and **Documents** (`Reports` tab, latest version expanded by default) pages.

---

## 2. Where Everything Lives in the Project

```text
.
├── core_agents/
│   ├── reporting.py                      # decide_recommendation, build_report, summarize, render_html, write_report_files
│   └── report_pdf.py                     # Zero-dependency print-ready PDF 1.4 generator (render_pdf)
├── config/
│   ├── rules.yaml                        # reporting.* toggles & auto_approve_confidence_threshold (0.95)
│   └── personas/report_summarizer.yaml   # Specialist executive summary persona
├── prompts/
│   └── report_summary.md                 # Summary Jinja2 task prompt
├── workflows/
│   └── validation/nodes.py               # generate_report node (writes files + saves DB rows in 1 transaction)
├── api/
│   └── routes/routes.py                  # GET /invoices/{id}/reports & GET /invoices/{id}/reports/{v}?format=json|html|pdf&view=review|document
├── streamlit_ui/
│   └── lib/
│       ├── api.py                        # report_html() & report_pdf() HTTP helpers (supporting view="review"|"document")
│       └── views.py                      # report_block() -> Detailed Audit Report card (Download HTML/PDF + st.iframe(..., height=720))
├── outputs/reports/<invoice_id>/         # Atomic versioned files: v1.json, v1.html, v2.json, v2.html
└── tests/
    ├── unit/
    │   ├── test_reporting.py             # 6 unit tests (policy, JSON toggles, summary fallback, HTML/PDF + language format, XSS, atomic writes)
    │   ├── test_reporting.log            # Grouped log
    │   ├── test_agent_api.py             # Tests /reports/{v}?format=html|json & path-traversal 404 guard
    │   └── test_streamlit_ui.py          # Tests lib/api.report_html/report_pdf & lib/views.report_block() st.iframe(height=720)
    └── integration/
        ├── test_services_live.py         # Live round-trip: Agent (:8000) -> streamlit_ui/lib/api.report_html()
        └── test_services_live.log        # Grouped log
```

---

## 3. End-to-End Report Creation & HTML/PDF Delivery Sequence

```mermaid
sequenceDiagram
    participant Node as Validation Subgraph<br/>(generate_report)
    participant Rep as core_agents/reporting.py &<br/>report_pdf.py
    participant Disk as /outputs/reports Volume
    participant PG as PostgreSQL (audit.*)
    participant API as Agent FastAPI (:8000)
    participant UI as Streamlit UI (:8501)<br/>(lib/views.report_block)

    Node->>Rep: decide_recommendation(discrepancies, translation_confidence, rules)
    Node->>Rep: build_report(...) + summarize(report)
    Node->>Rep: render_html(report) [Jinja2 autoescape=True]
    Node->>Disk: write_report_files() [mkstemp -> os.replace vN.json & vN.html]
    Node->>PG: save_report() [1 atomic txn: reports + discrepancies + status=awaiting_review]
    Note over Node: Graph pauses at human_decision interrupt()
    Note over UI: Auditor opens Review (view=review) or Documents (view=document)
    UI->>API: GET /invoices/{id}/reports/{v}?format=html|pdf&view=...
    API->>PG: repo.get_report(invoice_id, version) + live status (if view=document)
    API->>Disk: Verify path.resolve() inside REPORTS_DIR & is_file()
    API-->>UI: HTTP 200 (text/html or application/pdf)
    UI->>UI: Detailed Audit Report card: Download HTML/PDF + st.iframe(html, height=720)
```

---

## 4. Detailed Script-by-Script Walkthrough

### A. `core_agents/reporting.py`
1. **Recommendation Priority Matrix (`decide_recommendation`):**
   Evaluated strictly from highest severity downward:
   - Any discrepancy with `action == Action.REJECT` → **`Recommendation.REJECT`** (lists every reject reason).
   - Else any discrepancy with `action in (Action.MANUAL_REVIEW, Action.FLAG)` → **`Recommendation.MANUAL_REVIEW`**.
   - Else `translation_confidence is not None` and `translation_confidence < 0.95` → **`Recommendation.MANUAL_REVIEW`** (`"translation confidence X is below the auto-approve threshold 0.95"`).
   - Else (including `Action.INFO` findings such as `po_line_not_invoiced`) → **`Recommendation.APPROVE`** (`"no discrepancies; all checks passed"`).
2. **Structured Report Builder (`build_report`):**
   - Produces `"schema_version": 1` with `invoice_id`, `version`, `review_cycle`, UTC `generated_at`, `recommendation`, `reasons`, `invoice` (effective header + lines), `extraction` metadata, `erp_snapshot`, and `discrepancies` enriched with `severity`.
   - Respects `rules.yaml` toggles: `reporting.include_translation_confidence` and `reporting.include_discrepancy_summary` (`{"total": N, "manual_review": ..., "reject": ...}`).
3. **Resilient Summary (`summarize` + `_fallback_summary`):**
   - Calls `llm.complete(..., model=LLM_FAST_MODEL, system=persona("report_summarizer"), max_tokens=400)`.
   - Wraps the call in `try/except Exception` and checks for blank output—falling back cleanly to `_fallback_summary(report)` so an LLM glitch never blocks report creation!
4. **Standalone HTML5 & Print-Ready PDF Renderers (`render_html` / `core_agents/report_pdf.py::render_pdf`):**
   - Uses `jinja2.Environment(autoescape=True)` so untrusted vendor names or line descriptions like `<script>alert("xss")</script>` are safely escaped to `&lt;script&gt;...&lt;/script&gt;`.
   - Formats **Source Language** consistently via `core_agents/language.py::format_language()` as **`Full Name (code)`** (e.g., `German (de)`, `English (en)`, `Spanish (es)`) in both HTML and PDF reports.
   - Supports both `review` view (primary badge = System Recommendation) and `document` view (primary badge = Current Invoice Status with recommendation subtitle).
5. **Crash-Safe Atomic File Writing (`_atomic_write` & `write_report_files`):**
   - Writes to a hidden temporary file inside the same directory (`tempfile.mkstemp(dir=path.parent, suffix=".tmp")`), flushes/closes it, and atomically swaps it into place with `os.replace(tmp, path)`. Cleans up the `.tmp` file on any exception—a power loss or container kill can never leave a half-written JSON or HTML report!

### B. `api/routes/routes.py` — Serving HTML, PDF & JSON Securely
- `GET /invoices/{invoice_id}/reports` lists all historical report versions (`v1`, `v2`, ...) ordered ascending.
- `GET /invoices/{invoice_id}/reports/{version}?format=json|html|pdf&view=review|document`:
  - Looks up `repo.get_report(invoice_id, version)` in PostgreSQL (`404` if unknown).
  - Resolves `path = Path(row["json_path"] if format == "json" else row["html_path"]).resolve()` and enforces **`reports_root in path.parents and path.is_file()`**. Even if a database path were ever tampered with (`../../etc/passwd`), path traversal is rejected with `HTTP 404`!
  - For `format=html` and `format=pdf`, renders dynamically from `report_json` via `reporting.render_html()` / `reporting.render_pdf()` (passing the live `invoice_status` when `view=document`), returning `text/html; charset=utf-8` or `application/pdf` with attachment headers; falls back to `FileResponse` for raw JSON or legacy rows.

### C. `streamlit_ui/lib/api.py` & `streamlit_ui/lib/views.py` — Rendering in the Dashboard
- `api.report_html(invoice_id, version, view="review")` and `api.report_pdf(invoice_id, version, view="review")` call `GET {AGENT_URL}/invoices/{invoice_id}/reports/{version}?format=html|pdf` (adding `view=document` on `2_Documents.py`).
- `views.report_block(invoice_id, report, view=...)` renders the report summary, recommendation badge, bullet reasons, interactive discrepancies DataFrame, and an always-visible **Detailed Audit Report** card with **Download HTML** / **Download PDF** buttons and **`st.iframe(html_doc, height=720)`** (wrapping errors cleanly in `st.warning`; raw JSON is omitted from the UI).

---

## 5. Automated Tests & Grouped Logs

| Verification Layer | Test Script | Grouped Log | What It Proves |
|---|---|---|---|
| Reporting Agent & HTML/PDF Engine | [test_reporting.py](../../tests/unit/test_reporting.py) (6 tests) | [test_reporting.log](../../tests/unit/test_reporting.log) | All 7 recommendation policy branches (including `info`-only & `0.95`/`0.94` confidence boundaries), `rules.yaml` reporting toggles, LLM summary + blank/exception fallback, complete HTML5 & PDF layout/badges/ERP table with formatted source language (`German (de)`), XSS `<script>`/`<img onerror>` autoescaping, and atomic versioned file writes (`v1`, `v2`) with zero `.tmp` leftovers. |
| Agent FastAPI Report Route | [test_agent_api.py](../../tests/unit/test_agent_api.py) | [test_agent_api.log](../../tests/unit/test_agent_api.log) | `GET /invoices/{id}/reports/1?format=html` returns `200 text/html`, `?format=json` returns `200 application/json`, unknown version returns `404`, and path-traversal escape outside `REPORTS_DIR` returns `404`. |
| Streamlit Client & `st.iframe` | [test_streamlit_ui.py](../../tests/unit/test_streamlit_ui.py) | [test_streamlit_ui.log](../../tests/unit/test_streamlit_ui.log) | `lib/api.report_html()` & `report_pdf()` send `?format=html|pdf`; `lib/views.report_block()` invokes `st.iframe(html, height=720)` with HTML/PDF download buttons (no raw JSON dump) and degrades gracefully to `st.warning` on `AgentError`. |
| Live Container End-to-End Delivery | [test_services_live.py](../../tests/integration/test_services_live.py) | [test_services_live.log](../../tests/integration/test_services_live.log) | Generates a real HTML report on `/outputs/reports` + DB record, fetches it over HTTP from the live `agent` container (`:8000`) using `streamlit_ui/lib/api.report_html()`, verifies HTML content & `APPROVE` badge, and cleans up completely. |

### Real Log Excerpt from `tests/unit/test_reporting.log` & `tests/integration/test_services_live.log`

```text
2026-11-20 04:55:45 | INFO    | test_reporting | === START: Reporting Agent & HTML Report Generation Unit Tests ===
2026-11-20 04:55:45 | INFO    | test_reporting | --- [1/6] decide_recommendation priority policy matrix ---
2026-11-20 04:55:45 | INFO    | test_reporting |   clean + conf 0.95 (exact threshold)        -> rec=approve       | reasons=['no discrepancies; all checks passed']
2026-11-20 04:55:45 | INFO    | test_reporting |   clean + conf 0.94 (below threshold)        -> rec=manual_review | reasons=['translation confidence 0.94 is below the auto-approve threshold 0.95']
2026-11-20 04:55:45 | INFO    | test_reporting |   info only does not block approve           -> rec=approve       | reasons=['no discrepancies; all checks passed']
2026-11-20 04:55:45 | INFO    | test_reporting |   reject overrides flag & manual_review      -> rec=reject        | reasons=['reject: issue']
2026-11-20 04:55:45 | INFO    | test_reporting | --- [3/6] summarize() uses LLM prose and falls back cleanly on LLM error or blank text ---
2026-11-20 04:55:45 | WARNING | core_agents.reporting | summary LLM failed, using template: Bedrock timeout
2026-11-20 04:55:45 | INFO    | test_reporting |   rendered HTML size=2477 bytes
2026-11-20 04:55:45 | INFO    | test_reporting | PASS [5/6]: Jinja2 autoescape neutralizes all HTML/JS injection in report output
2026-11-20 04:55:45 | INFO    | test_reporting |   files written in 44444444-...: ['v1.html', 'v1.json', 'v2.html', 'v2.json']
```

```text
2026-11-20 04:55:34 | INFO    | test_services_live | --- [4/4] Live HTML report delivery: Agent /invoices/{id}/reports/1?format=html -> streamlit_ui/lib/api.report_html ---
2026-11-20 04:55:34 | INFO    | test_services_live |   fetched live HTML report (2273 bytes) via streamlit_ui.lib.api.report_html()
2026-11-20 04:55:34 | INFO    | test_services_live | PASS [4/4]: Live HTML report passed cleanly from Agent container to Streamlit API client
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_reporting.py tests/unit/test_agent_api.py tests/unit/test_streamlit_ui.py tests/integration/test_services_live.py -v
```

---

## 6. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Version-to-Version Diff View** | Stores immutable versioned reports (`v1`, `v2`, ...) on disk and lets auditors view any version individually. | Add a side-by-side diff view highlighting exactly which fields, discrepancies, and recommendations changed between `v1` and `v2`. |
| **Rich Branded PDF Layout** | `report_pdf.py` generates a clean monochrome PDF 1.4 statement with zero external browser dependencies. | Optionally support color severity badges, company header logo, and clickable internal anchors while keeping pure-Python PDF generation. |
| **Scheduled Executive Digest** | Reports are generated and downloaded per invoice on demand. | Add an optional weekly summary report (total spend audited, auto-approve rate, top vendor discrepancy categories) exportable as PDF/CSV. |
| **Signed Report Integrity Hash** | Writes atomic JSON/HTML files on disk with DB metadata. | Store a SHA-256 digest of each generated report version in `audit.audit_reports` to make exported statements tamper-evident. |
