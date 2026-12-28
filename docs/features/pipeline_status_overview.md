# Dashboard Audit Summary — Status Reference & Scenarios

> **Audience:** Finance auditors, operations reviewers, and engineers. This guide explains each of the six statuses shown in the **Audit Summary** 2×3 status grid on the **Audit Dashboard** (`streamlit_ui/Dashboard.py`), the exact application logic that triggers each status, and what action (if any) a user should take next.

---

## 1. Where the Dashboard Gets These Counts

The **Audit Summary** section queries `audit.invoice_audit` through read-only role `audit_reader` (`streamlit_ui/lib/db.py → status_counts()`):

```sql
SELECT status, count(*) AS n
FROM audit.invoice_audit
GROUP BY status;
```

The six displayed KPI cards map directly to `InvoiceStatus` enum values in `core_agents/domain.py`:

| Dashboard Card | DB `status` Value | Category | Can Be Re-Validated from **Documents**? |
|---|---|---|---|
| **Awaiting Review** | `awaiting_review` | Active (paused for human sign-off) | No (decide on **Review** page) |
| **Approved** | `approved` | Final human decision | Yes |
| **Rejected** | `rejected` | Final human decision | Yes |
| **Auto Rejected** | `auto_rejected` | Final system-enforced decision | Yes |
| **Validation Error** | `validation_error` | Recoverable technical error | Yes |
| **Failed** | `failed` | Ingestion failure | No (fix issue & re-upload) |

---

## 2. Lifecycle & Status Transition Flow

```mermaid
stateDiagram-v2
    [*] --> extracted : Ingestion succeeds\n(extract + translate + parse + persist)
    [*] --> failed : Ingestion error\n(corrupt file, OCR/LLM/DB failure)

    extracted --> awaiting_review : Data + ERP validation &\nreport generated (HITL pause)
    extracted --> validation_error : Technical error during\nvalidation / ERP / report

    awaiting_review --> approved : Reviewer clicks Approve
    awaiting_review --> rejected : Reviewer clicks Reject
    awaiting_review --> awaiting_review : Reviewer clicks Manual Review\n(review_cycle < max_review_cycles)
    awaiting_review --> auto_rejected : Reviewer clicks Manual Review\nat limit (4th manual review)
    awaiting_review --> validation_error : Technical error during\nre-validation loop

    approved --> awaiting_review : Re-validate triggered\n(Document Explorer)
    rejected --> awaiting_review : Re-validate triggered\n(Document Explorer)
    auto_rejected --> awaiting_review : Re-validate triggered\n(Document Explorer)
    validation_error --> awaiting_review : Re-validate triggered\n(Document Explorer)
```

---

## 3. Detailed Breakdown of Each Status

### 1. Awaiting Review (`awaiting_review`)
- **Set by:** `workflows/validation/nodes.py → generate_report()` (`repo.save_report(...)`), immediately before LangGraph pauses at `human_decision()` (`interrupt()`).
- **Scenarios when it occurs:**
  1. **Normal intake & validation completes:** A newly uploaded or folder-monitored invoice finishes extraction, language detection, optional English translation, structured parsing, rule-based data checks (`config/rules.yaml`), ERP checks (`mock-erp`), and JSON/HTML report generation. **Every** validated invoice enters `awaiting_review`—even when the system recommendation is `APPROVE`—because a human reviewer always makes the final decision.
  2. **Manual review & correction loop:** A reviewer on the **Review** page submits **Manual review (save corrections & re-validate)** while `review_cycle < 3` (`config/pipeline.yaml → review.max_review_cycles`). Corrections are appended to `audit.human_feedback`, validation re-runs against the corrected values, a new report version (`v2`, `v3`, `v4`) is generated, and the invoice pauses again in `awaiting_review`.
  3. **On-demand re-validation:** An auditor clicks **Re-validate** on the **Documents** page (`POST /invoices/{id}/revalidate`) for a previously decided or `validation_error` invoice, generating a fresh report and queuing it for review.
- **Next step:** Open the **Review** page to inspect the report/document and submit **Approve**, **Reject**, or **Manual review**.

---

### 2. Approved (`approved`)
- **Set by:** `workflows/validation/nodes.py → finalize()` (`repo.set_final_decision(..., decision="approved")`).
- **Scenarios when it occurs:**
  - A reviewer clicks **Approve** (`action = "approve"`) on the **Review** page (or submits via `POST /invoices/{id}/decision`).
  - Can occur whether the system recommended `APPROVE`, `MANUAL REVIEW`, or even `REJECT` (approving against a `REJECT` recommendation is permitted for human authority and logs a warning in the audit trail).
  - Any unsaved edits typed in the **Document & Correct Values** tab are ignored when clicking **Approve** (`corrections=[]`).
- **What happens next:** The decision and optional comment are appended to `audit.human_feedback`, and the Indexing subgraph chunks and embeds the invoice and final report into Qdrant for **Audit Assistant** Q&A.

---

### 3. Rejected (`rejected`)
- **Set by:** `workflows/validation/nodes.py → finalize()` (`repo.set_final_decision(..., decision="rejected")`).
- **Scenarios when it occurs:**
  - A reviewer explicitly clicks **Reject** (`action = "reject"`) on the **Review** page (or via `POST /invoices/{id}/decision`)—for example, due to an invalid currency, unknown PO number, unauthorized vendor, unresolvable price/quantity/tax mismatch, or suspected duplicate/fraudulent claim.
- **What happens next:** The rejection and optional comment are permanently recorded in `audit.human_feedback`, and the invoice plus its discrepancy report are indexed into Qdrant so auditors can query *why* it was rejected. If ERP master data is later updated, it can still be re-validated from **Documents**.

---

### 4. Auto Rejected (`auto_rejected`)
- **Set by:** `workflows/validation/nodes.py → route_after_decision()` + `finalize()` (`repo.set_final_decision(..., decision="auto_rejected")`).
- **Scenarios when it occurs:**
  - Enforced by `review.max_review_cycles` in `config/pipeline.yaml` (default: **`3`**).
  - An invoice starts at `review_cycle = 0` and can be sent back via **Manual review** up to 3 times (`review_cycle` reaches `3 / 3`, at which point the **Review** page displays a red warning banner).
  - If a reviewer submits **Manual review** a **4th time** (`review_cycle >= max_review_cycles`), the workflow skips re-validation and routes directly to `finalize()`, setting:
    - `status = 'auto_rejected'`
    - `human_feedback.action = 'auto_reject'`
    - `final_decision_reason = "review limit reached: more than 3 manual reviews"`
- **Why it exists:** Prevents endless manual correction loops on irreconcilable invoices while keeping a complete audit trail.
- **What happens next:** Indexed into Qdrant like other final decisions; can still be re-validated later from **Documents** if ERP records are corrected.

---

### 5. Validation Error (`validation_error`)
- **Set by:** `workflows/validation/nodes.py → validation_failed()` (`repo.mark_validation_error(invoice_id, step, message)`), catching any unhandled exception inside the five `@_guard(...)` validation nodes.
- **Scenarios when it occurs:** The invoice was **already ingested and saved in PostgreSQL** (raw text, English translation, and extracted fields are intact), but a **technical failure** interrupted validation:
  1. **`prepare_validation`** — `mock-erp` is unreachable/returns `5xx` during PO enrichment (`enrich_from_po`), or PostgreSQL fails while reading prior corrections.
  2. **`data_validation`** — unexpected runtime error loading `rules.yaml` / `pipeline.yaml` or executing completeness/arithmetic checks.
  3. **`business_validation`** — `ErpClient` raises `ErpUnavailableError` after 3 retries (`0.5s`, `1.0s`, `1.5s` backoff) because `mock-erp` timed out or returned `5xx`. *(Note: HTTP `404` from `mock-erp` is treated as a normal business discrepancy such as `po_not_found`, **not** a `validation_error`.)* This safety boundary guarantees an invoice is **never accidentally approved during an ERP outage**.
  4. **`generate_report`** — AWS Bedrock failure during executive summary generation, disk/volume write error saving JSON/HTML reports to `/outputs/reports`, or DB error saving the report.
  5. **`record_feedback`** — PostgreSQL failure while persisting a `manual_review` submission.
- **Next step:** Inspect the red error banner (`error_step` and `error_message`) on the **Documents** page, resolve the dependency outage, and click **Re-validate** (re-uses stored text and fields without repeating OCR or translation).

---

### 6. Failed (`failed`)
- **Set by:** `workflows/ingestion/nodes.py → handle_failure()` (`repo.insert_failed_invoice(state)`), catching any unhandled exception inside the `@guarded(...)` ingestion nodes and moving the source file to `data/failed/`.
- **Scenarios when it occurs:** Processing failed **during ingestion** before the invoice could be committed as `extracted`:
  1. **`extract_pdf` / `extract_docx` / `extract_image` / `extract_text`** — corrupt or password-protected PDF, malformed DOCX archive, unreadable PNG / Tesseract OCR failure, or blank/binary TXT file.
  2. **`detect_language`** — language detection failure (e.g., blank or completely unreadable scan with no extractable text).
  3. **`translate`** — AWS Bedrock / LiteLLM error (invalid credentials, throttling, timeout, or all fallback models unavailable) while translating a non-English invoice.
  4. **`parse_structured`** — LLM structured parsing failure or invalid JSON/schema output.
  5. **`check_duplicate` / `persist_ingestion`** — PostgreSQL error during checksum lookup or commit.
  6. **`compute_checksum` (pre-checksum edge case)** — unsupported extension, empty (`0`-byte) file, or file larger than `MAX_FILE_SIZE_MB` (`50 MB`). Because this fails before `file_type` and `checksum` exist, `handle_failure()` logs an event in `audit.file_events` (`event='failed'`) and moves the file to `data/failed/` without creating an `audit.invoice_audit` row (so it does not increment the Dashboard `Failed` card).
- **Next step:** Open the invoice on the **Documents** page to review `error_step` and `error_message` (any partial extracted text and the archived `data/failed/` document are preserved), fix the source file or backend/LLM issue, and **re-upload the exact same file**. Because `status = 'failed'` is excluded from the active checksum uniqueness guard (`ux_invoice_checksum_active`), the re-uploaded file is **not** treated as a duplicate and runs full ingestion + validation again as a fresh invoice (while keeping the earlier failed attempt in the audit trail). Once the re-upload succeeds, any later re-upload of that file is treated as a duplicate.

---

## 4. Related Internal Statuses (Not Shown as KPI Cards)

- **`extracted` (Transient):** Set by `persist_ingestion()` right after ingestion commits to PostgreSQL and before `generate_report()` finishes writing the first report (`awaiting_review`). It is visible in **Document Explorer** (searchable by `Extracted`) or via `GET /invoices?status=extracted` so you can spot an invoice that is currently mid-validation (or stranded if the agent container stopped mid-run).
- **`new` / `duplicate` (In-Graph Only):** Never stored as rows in `audit.invoice_audit`. Duplicate files (matching BLAKE3 content checksum of an existing non-failed invoice) are recorded in `audit.file_events` (`event='duplicate'`) and moved to `data/processed/duplicates/`.
- **Vector Indexing Failures (`index_status = 'index_failed'`):** Tracked separately from `status`. If Qdrant or Bedrock embeddings fail after a human decision, the invoice keeps its final status (`approved`, `rejected`, or `auto_rejected`) and can be re-indexed anytime via **Audit Assistant → Sidebar → Search Index → Rebuild Search Index** (`POST /admin/reindex`).
