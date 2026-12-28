# Human-in-the-Loop (HITL), Corrections Overlay & Revalidation Guide

> **Audience:** Written for anyone—including finance managers, compliance auditors, and engineers. It explains how the system pauses every invoice for accountable human sign-off, why human corrections **never** overwrite the original OCR/AI extraction, how the 3-cycle manual-review limit prevents infinite loops, how double-clicks are prevented by PostgreSQL locks, and how already decided or errored invoices can be re-validated cleanly on demand.

---

## 1. What This Feature Does (in Plain English)

In real accounts-payable operations, an AI should recommend—**a human auditor must always own the final financial decision**:

1. **Durable Pause for Human Review (`interrupt()`):**
   - Once the validation report (`v1`) is saved to PostgreSQL and disk, the LangGraph workflow **pauses** at `human_decision` (`status = awaiting_review`).
   - Its exact execution state is stored inside PostgreSQL (`agent` schema checkpoints). Even if the `agent` container is stopped, upgraded, or restarted tomorrow, every awaiting invoice stays right in the Review queue ready to resume.
2. **Three Human Decisions:**
   - **Approve:** Marks the invoice `approved` (even if the system recommended `reject`—human authority wins, and an audit warning is logged!), records the reviewer's name & comment in `audit.human_feedback`, and triggers Qdrant indexing.
   - **Reject:** Marks the invoice `rejected`, records the feedback, and triggers Qdrant indexing.
   - **Manual Review (+ Corrections):** Lets the auditor fix OCR or extraction mistakes (e.g., fixing a misread unit price or invoice date) and immediately re-runs data + ERP validation to generate a fresh report (`v2`, `v3`, ...).
3. **Append-Only Corrections Overlay (Zero Overwrites):**
   - Original extracted values in `audit.invoice_audit` and `audit.invoice_line_items` are **never mutated**.
   - Every human edit is stored as a brand-new `INSERT` row in `audit.human_feedback` recording `field_path`, `original_value`, `corrected_value`, `reviewer`, `review_cycle`, and timestamp (protected by PostgreSQL's append-only trigger!).
   - Before every validation run, `config/corrections.py` layers all corrections oldest-first onto a deep copy of the original extraction (`effective = apply_corrections(extracted, all_corrections)`), so the latest human edit always wins while full audit history stays untouched.
4. **Bounded Loop (`max_review_cycles = 3`):**
   - To stop invoices from looping in manual review forever, `config/pipeline.yaml` sets `review.max_review_cycles: 3`.
   - A reviewer can submit `manual_review` up to 3 times (`review_cycle` `0 → 1 → 2 → 3`, generating `v1..v4` reports). The **4th** `manual_review` automatically finalizes the invoice as **`auto_rejected`** and indexes it.
5. **On-Demand Revalidation (`POST /invoices/{id}/revalidate`):**
   - Suppose `mock-erp` was temporarily down (`status = validation_error`), or a PO price was later updated in the ERP after an invoice was rejected.
   - An auditor or operator fills both mandatory **`Reviewer name *`** and **`Reason *`** fields (which automatically enables the **Re-validate** button on the **Documents** page) or calls the API directly. The system launches a brand-new LangGraph thread (`inv-<id>-r<8-hex>`), logs `action="revalidate"` in `audit.human_feedback`, resets `review_cycle` to `0`, re-applies all existing human corrections, runs fresh validation, writes the next report version, and pauses for a fresh decision!

---

## 2. Where Everything Lives in the Project

```text
.
├── config/
│   ├── corrections.py                    # Immutable apply_corrections() overlay, type conversion & CorrectionError
│   └── pipeline.yaml                     # review.max_review_cycles: 3
├── core_agents/
│   └── domain.py                         # Correction & HumanDecision Pydantic validators
├── a2a_servers/langgraph/
│   └── orchestrator_executor.py          # Exposes HITL over A2A v1.0+ (/a2a/v1/orchestrator): maps interrupt() <-> TASK_STATE_INPUT_REQUIRED
│                                         #   and resumes paused tasks via follow-up SendMessage(taskId=...) -> runner.submit_decision()
├── workflows/
│   ├── validation/
│   │   ├── graph.py                      # Subgraph 2 wiring (prepare -> data -> business -> report -> human_decision -> loop/finalize)
│   │   └── nodes.py                      # prepare_validation (delegates read/validate/build to adk-validation-agent over A2A SSE),
│   │                                     #   atomic DB report commit, human_decision (interrupt), record_feedback, finalize, validation_failed
│   ├── main_graph.py                     # mode="revalidate" -> load_for_revalidation -> validation subgraph
│   └── runner.py                         # get_pending_review, submit_decision (Command(resume)), revalidate + invoice_lock
├── integrations/
│   ├── locks.py                          # PostgreSQL session advisory lock (InvoiceBusyError on double-click)
│   └── repositories.py                   # list_corrections, insert_human_feedback, set_final_decision, mark_validation_error
└── tests/
    ├── unit/
    │   ├── test_hitl_and_revalidation.py # 8 unit tests covering overlay, interrupts, bounded cycles, revalidation & locks
    │   └── test_hitl_and_revalidation.log# Detailed grouped log
    └── integration/
        ├── test_graph_wiring.py          # 14 end-to-end graph tests including HITL loops & ERP recovery
        └── test_graph_wiring.log         # Detailed grouped log
```

---

## 3. HITL Review Loop & Revalidation State Machine

```mermaid
flowchart TD
    START_V["From Ingestion OR\nload_for_revalidation (fresh thread_id, cycle=0)"] --> PREP["prepare_validation\n1. Load ALL human_feedback corrections\n2. effective = apply_corrections(extracted, stored)\n3. enrich_from_po(effective, erp)"]
    PREP --> DV["data_validation\n(rules.yaml + pipeline.yaml)"]
    DV --> BV["business_validation\n(mock-erp HTTP)"]
    BV -->|ErpUnavailableError| VFAIL["validation_failed\nstatus = 'validation_error'\n(retry later via /revalidate)"]
    BV -->|OK| REP["generate_report\nWrite vN JSON/HTML\nCommit DB txn (status='awaiting_review')"]
    REP --> PAUSE["human_decision\nLangGraph interrupt(review_payload)\nCheckpoint saved in Postgres `agent` schema"]

    PAUSE -->|"action = approve"| FIN_A["finalize -> status='approved'\nINSERT human_feedback(action='approve')"]
    PAUSE -->|"action = reject"| FIN_R["finalize -> status='rejected'\nINSERT human_feedback(action='reject')"]
    PAUSE -->|"action = manual_review\nAND review_cycle < 3"| REC["record_feedback\nINSERT human_feedback (action + 1 row/correction)\nreview_cycle += 1"]
    REC --> PREP
    PAUSE -->|"action = manual_review\nAND review_cycle >= 3"| FIN_AUTO["finalize -> status='auto_rejected'\nINSERT human_feedback(action='auto_reject')"]

    FIN_A --> IDX["Subgraph 3: RAG Indexing\n(Qdrant upsert + Redis gen bump)"]
    FIN_R --> IDX
    FIN_AUTO --> IDX
```

---

## 4. Detailed Script-by-Script Walkthrough

### A. `config/corrections.py` — How the Append-Only Overlay Works
- Deep-copies `extracted.model_dump()` so the caller's original `ExtractedInvoice` is **never mutated**.
- Iterates `corrections` in chronological order (`ORDER BY created_at, id`), so if a reviewer edits `line_items[2].unit_price` in cycle 0 (`"26.00"`) and again in cycle 1 (`"25.00"`), the latest value (`"25.00"`) wins cleanly.
- Converts each corrected string via `core_agents/coerce.py` (`Decimal` for monetary/qty fields, `date` for date fields, ISO code for `currency`, cleaned text otherwise; empty string `""` sets the field to `None`). Unparseable values raise `CorrectionError` immediately (`HTTP 422/409`).
- **Auto-clears fixed errors:** Removes `c.field_path` from `extras["invalid_fields"]` once corrected so an `invalid_data_type` discrepancy disappears on the next report, and records all applied edits in `extras["corrected_fields"]`.

### B. `workflows/validation/nodes.py` — Safe Interrupt & Finalization
- **Why `human_decision` has zero side effects:** LangGraph implements `interrupt()` by re-executing the paused node from line 1 upon `Command(resume=...)`. Keeping DB writes inside `generate_report` (before the pause) and `record_feedback`/`finalize` (after the pause) ensures nothing is ever double-written on resume.
- **Interrupt Payload (`type="invoice_review"`):** Exposes `invoice_id`, `report` (`report_id`, `version`, `json_path`, `html_path`, `summary`), `system_recommendation`, `recommendation_reasons`, `discrepancy_count`, `review_cycle`, `max_review_cycles`, and `allowed_actions`.
- **Why `finalize` is NOT `@guarded`:** If PostgreSQL drops during finalization, letting the error propagate keeps the checkpoint paused and resumable instead of silently losing the human's final decision.
- **A2A Protocol `TASK_STATE_INPUT_REQUIRED` Bridge:** External A2A callers invoking `lg-invoice-auditor` (`/a2a/v1/orchestrator`) receive `TASK_STATE_INPUT_REQUIRED` whenever LangGraph pauses at `interrupt()`. Sending a follow-up `SendMessage` with the paused `taskId` and `HumanDecision` JSON resumes the exact PostgreSQL-checkpointed LangGraph thread cleanly (returning `TASK_STATE_INPUT_REQUIRED` on `manual_review` v2..v4 or `TASK_STATE_COMPLETED` after `approve`/`reject`/`auto_rejected` + Qdrant indexing). Meanwhile, `adk-validation-agent` remains strictly read/validate/build-only—LangGraph retains sole ownership of `audit.*` writes and `interrupt()`. See [A2A Protocol v1.0+ Guide](a2a_protocol.md#9-langgraph-orchestrator-a2a-server--hitl-input-required-mapping-a2a_serverslanggraphorchestrator_executorpy).

### C. `workflows/runner.py` — Concurrency Locking & Revalidation Eligibility
| Current Invoice Status | `submit_decision()` Allowed? | `revalidate()` Allowed? | Error If Called When Disallowed |
|---|---|---|---|
| `awaiting_review` | **Yes** *(must have active interrupt)* | **No** *(finish active review first)* | `NotAwaitingReviewError` (`HTTP 409`) |
| `approved`, `rejected`, `auto_rejected` | **No** *(already finalized)* | **Yes** *(starts fresh thread `inv-<id>-r<hex>`)* | `NotAwaitingReviewError` (`HTTP 409`) |
| `validation_error` | **No** *(not paused at review)* | **Yes** *(retries validation after ERP returns)* | `NotAwaitingReviewError` (`HTTP 409`) |
| `extracted`, `failed` | **No** | **No** | `NotAwaitingReviewError` (`HTTP 409`) |
| Unknown UUID | **No** | **No** | `InvoiceNotFoundError` (`HTTP 404`) |
| Concurrent double-click | Blocked by `invoice_lock(invoice_id)` | Blocked by `invoice_lock(invoice_id)` | `InvoiceBusyError` (`HTTP 409`) |

---

## 5. Automated Tests & Grouped Logs

- **Unit Test Script:** [tests/unit/test_hitl_and_revalidation.py](../../tests/unit/test_hitl_and_revalidation.py) (8 tests) → [tests/unit/test_hitl_and_revalidation.log](../../tests/unit/test_hitl_and_revalidation.log)
- **End-to-End Graph Script:** [tests/integration/test_graph_wiring.py](../../tests/integration/test_graph_wiring.py) (14 tests) → [tests/integration/test_graph_wiring.log](../../tests/integration/test_graph_wiring.log)

### Complete Test Coverage Table (`test_hitl_and_revalidation.py`)
| # | Test Function | What It Verifies |
|---|---|---|
| 1 | `test_corrections_overlay_immutable_latest_wins_and_clears_invalid` | Original `ExtractedInvoice` unchanged; latest edit wins across cycles; decimals/dates/currency/blank converted; fixed path cleared from `invalid_fields`. |
| 2 | `test_corrections_overlay_error_cases` | Bad path, missing `line_items[99]`, unreadable number, and unreadable date all raise `CorrectionError`. |
| 3 | `test_hitl_pause_payload_and_approve_reject_decisions` | Inspects `get_pending_review()` payload; tests `approve`, `reject`, and CFO override approving against a `reject` recommendation (logs warning). |
| 4 | `test_hitl_manual_review_corrections_loop_and_bounded_auto_reject` | Runs 3 manual reviews (`v1..v4` reports) and verifies 4th manual review auto-rejects (`auto_rejected`) and indexes. |
| 5 | `test_revalidate_from_approved_rejected_auto_rejected_and_validation_error` | Revalidates an `approved` invoice (new `thread_id`, `v2` report, `review_cycle=0`, re-indexed) and recovers a `validation_error` invoice after ERP returns. |
| 6 | `test_revalidate_preserves_prior_human_corrections` | Proves prior human corrections persist across revalidation while original extracted `unit_price="11.00"` stays unmodified. |
| 7 | `test_revalidate_refused_for_disallowed_statuses` | Rejects revalidation on `awaiting_review`, `failed`, and unknown UUID. |
| 8 | `test_hitl_guards_unknown_invoice_and_busy_lock` | Verifies `InvoiceNotFoundError` and `InvoiceBusyError` concurrent lock collision guard. |

### Real Log Excerpt from `tests/unit/test_hitl_and_revalidation.log`

```text
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation | === START: HITL, Corrections Overlay & Revalidation Unit Tests ===
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation | --- [3/8] HITL interrupt payload, pending review query, approve & reject paths ---
2026-11-20 04:55:42 | WARNING | workflows.validation.nodes | invoice a80fcba2-... approved by cfo against a REJECT recommendation
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation | --- [4/8] HITL manual review corrections loop & max_review_cycles=3 auto-reject cap ---
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation |   manual_review #1 -> awaiting_review=True | review_cycle=1
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation |   manual_review #2 -> awaiting_review=True | review_cycle=2
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation |   manual_review #3 -> awaiting_review=True | review_cycle=3
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation |   manual_review #4 -> final_decision=auto_rejected | index_status=indexed
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation | --- [5/8] runner.revalidate() works from approved, rejected, and validation_error ---
2026-11-20 04:55:42 | INFO    | test_hitl_and_revalidation |   approved -> revalidate: old_thread=inv-... new_thread=inv-...-r85cf3937 report_v=2 cycle=0
2026-11-20 04:55:43 | INFO    | test_hitl_and_revalidation | --- [6/8] Revalidation re-applies previously stored human corrections ---
2026-11-20 04:55:43 | INFO    | test_hitl_and_revalidation |   revalidated recommendation=approve (original extracted unit_price=11.00)
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_hitl_and_revalidation.py tests/integration/test_graph_wiring.py -v
```

---

## 6. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **SLA Escalation & Reminders** | Flagged invoices wait in `awaiting_review` indefinitely until an auditor acts in `1_Review.py`. | Add configurable review SLA timers (e.g., 24h/48h) that send Slack/email reminders or escalate overdue high-value invoices. |
| **Two-Step / Dual Approval (4-Eyes Principle)** | Single auditor approval transitions an invoice directly to `approved`. | Add an optional secondary-approver requirement for high-value invoices or invoices with overridden critical discrepancies. |
| **Configurable Revalidation Cap** | Review loop enforces a fixed 3-cycle cap before `auto_rejected`. | Expose `max_review_cycles` per risk tier in `config/pipeline.yaml` so finance admins can adjust policy without code changes. |
| **Structured Correction Analytics** | Append-only human corrections are stored in `audit.human_corrections` and re-applied on revalidation. | Surface a small "Most Corrected Fields / Vendors" metric to identify recurring OCR or extraction gaps to improve upstream prompts. |
