"""Audit-trail repository: the ONLY module that writes SQL for audit.*.

Conventions:
  * one function = one transaction (multi-row writes are atomic)
  * parameterised queries only (%s), never f-strings with values
  * money / dates are passed as Decimal / date (parsed through the domain models)
  * append-only tables (human_feedback, reports, discrepancies, file_events)
    only get INSERTs; DB triggers reject UPDATE/DELETE
"""
from __future__ import annotations

import uuid
from typing import Any

from psycopg import errors
from psycopg.types.json import Jsonb

from integrations.pool import get_agent_pool
from agents.domain import FIELD_PATH_RE, Discrepancy, ExtractedInvoice, InvoiceHeader, StoredCorrection


class DuplicateInvoiceError(RuntimeError):
    """The partial unique index on file_checksum rejected the insert."""


HEADER_COLUMNS = list(InvoiceHeader.model_fields)          # invoice_no ... total_amount
LIST_COLUMNS = """invoice_id, file_name, status, invoice_no, invoice_date, po_number, vendor_id,
    vendor_name, currency, total_amount, source_language, system_recommendation, final_decision,
    review_cycle, discrepancy_count, detected_at, decided_at"""


def _conn():
    return get_agent_pool().connection()


# ------------------------------------------------------------------ ingestion
def record_file_event(*, file_name: str, file_path: str, event: str, checksum: str | None = None,
                      invoice_id: str | None = None, detail: str | None = None) -> None:
    with _conn() as conn, conn.transaction():
        conn.execute(
            """INSERT INTO audit.file_events (invoice_id, file_name, file_path, file_checksum, event, detail)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (invoice_id, file_name, file_path, checksum, event, detail))


def find_active_by_checksum(checksum: str) -> dict[str, Any] | None:
    with _conn() as conn:
        return conn.execute(
            """SELECT invoice_id, status, file_path FROM audit.invoice_audit
               WHERE file_checksum = %s AND status <> 'failed' LIMIT 1""", (checksum,)).fetchone()


def _metadata_values(state: dict[str, Any]) -> tuple:
    m = state.get("email_metadata") or {}
    return (m.get("sender"), m.get("subject"), m.get("received_timestamp"), m.get("language"))


def insert_ingested_invoice(state: dict[str, Any]) -> None:
    """The single ingestion write: invoice row + line items + 'processed' event."""
    f = state["file"]
    inv = ExtractedInvoice.model_validate(state["extracted"])
    h = inv.header
    try:
        with _conn() as conn, conn.transaction():
            conn.execute(
                f"""INSERT INTO audit.invoice_audit (
                    invoice_id, file_name, file_path, file_checksum, file_size_bytes, file_type, status,
                    graph_thread_id, email_sender, email_subject, email_received_at, email_language,
                    extraction_method, ocr_confidence, page_count, raw_text,
                    source_language, language_confidence, translated_text, translation_confidence, translation_model,
                    {", ".join(HEADER_COLUMNS)}, extras, extracted_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'extracted', %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, {", ".join(["%s"] * len(HEADER_COLUMNS))}, %s, now())""",
                (state["invoice_id"], f["name"], f["path"], f["checksum"], f.get("size_bytes"), f["file_type"],
                 state.get("graph_thread_id"), *_metadata_values(state),
                 state.get("extraction_method"), state.get("ocr_confidence"), state.get("page_count"),
                 state.get("raw_text"), state.get("source_language"), state.get("language_confidence"),
                 state.get("translated_text"), state.get("translation_confidence"), state.get("translation_model"),
                 *[getattr(h, c) for c in HEADER_COLUMNS], Jsonb(inv.extras)))
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO audit.invoice_line_items
                       (invoice_id, line_no, item_code, description, qty, unit_price, total)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    [(state["invoice_id"], li.line_no, li.item_code, li.description, li.qty, li.unit_price, li.total)
                     for li in inv.line_items])
            conn.execute(
                """INSERT INTO audit.file_events (invoice_id, file_name, file_path, file_checksum, event)
                   VALUES (%s, %s, %s, %s, 'processed')""",
                (state["invoice_id"], f["name"], f["path"], f["checksum"]))
    except errors.UniqueViolation as exc:
        raise DuplicateInvoiceError(str(exc)) from exc


def insert_failed_invoice(state: dict[str, Any]) -> None:
    """Keep whatever ingestion produced (e.g. the OCR text) so the failure is auditable."""
    f = state["file"]
    err = (state.get("errors") or [{"step": state.get("failed_step"), "message": "unknown error"}])[-1]
    with _conn() as conn, conn.transaction():
        conn.execute(
            """INSERT INTO audit.invoice_audit (
                   invoice_id, file_name, file_path, file_checksum, file_size_bytes, file_type, status,
                   graph_thread_id, email_sender, email_subject, email_received_at, email_language,
                   extraction_method, ocr_confidence, page_count, raw_text, source_language, translated_text,
                   error_step, error_message)
               VALUES (%s, %s, %s, %s, %s, %s, 'failed', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (state["invoice_id"], f.get("name"), f.get("path"), f.get("checksum"), f.get("size_bytes"),
             f.get("file_type"), state.get("graph_thread_id"), *_metadata_values(state),
             state.get("extraction_method"), state.get("ocr_confidence"), state.get("page_count"),
             state.get("raw_text"), state.get("source_language"), state.get("translated_text"),
             err.get("step"), err.get("message")))
        conn.execute(
            """INSERT INTO audit.file_events (invoice_id, file_name, file_path, file_checksum, event, detail)
               VALUES (%s, %s, %s, %s, 'failed', %s)""",
            (state["invoice_id"], f.get("name"), f.get("path"), f.get("checksum"),
             f"{err.get('step')}: {err.get('message')}"))


def update_file_path(invoice_id: str, new_path: str) -> None:
    with _conn() as conn, conn.transaction():
        row = conn.execute(
            "UPDATE audit.invoice_audit SET file_path = %s WHERE invoice_id = %s RETURNING file_name, file_checksum",
            (new_path, invoice_id)).fetchone()
        if row:
            conn.execute(
                """INSERT INTO audit.file_events (invoice_id, file_name, file_path, file_checksum, event)
                   VALUES (%s, %s, %s, %s, 'archived')""",
                (invoice_id, row["file_name"], new_path, row["file_checksum"]))


# ------------------------------------------------------------------ validation
def _extracted_from_db(conn, invoice_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    row = conn.execute("SELECT * FROM audit.invoice_audit WHERE invoice_id = %s", (invoice_id,)).fetchone()
    if row is None:
        raise KeyError(invoice_id)
    lines = conn.execute(
        """SELECT line_no, item_code, description, qty, unit_price, total FROM audit.invoice_line_items
           WHERE invoice_id = %s ORDER BY line_no""", (invoice_id,)).fetchall()
    inv = ExtractedInvoice(header=InvoiceHeader(**{c: row[c] for c in HEADER_COLUMNS}),
                           line_items=[dict(li) for li in lines], extras=row["extras"] or {})
    return inv.model_dump(mode="json"), row


def load_invoice_for_validation(invoice_id: str) -> dict[str, Any]:
    with _conn() as conn:
        extracted, row = _extracted_from_db(conn, invoice_id)
    return {
        "extracted": extracted,
        "english_text": row["translated_text"] or row["raw_text"] or "",
        "source_language": row["source_language"],
        "translation_confidence": float(row["translation_confidence"]) if row["translation_confidence"] is not None else None,
        "ocr_confidence": float(row["ocr_confidence"]) if row["ocr_confidence"] is not None else None,
        "extraction_method": row["extraction_method"],
        "status": row["status"],
    }


def list_corrections(invoice_id: str) -> list[StoredCorrection]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT field_path, corrected_value, review_cycle, reviewer, created_at
               FROM audit.human_feedback WHERE invoice_id = %s AND field_path IS NOT NULL
               ORDER BY created_at, id""", (invoice_id,)).fetchall()
    return [StoredCorrection(**r) for r in rows]


def next_report_version(invoice_id: str) -> int:
    with _conn() as conn:
        return conn.execute("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM audit.reports WHERE invoice_id = %s",
                            (invoice_id,)).fetchone()["v"]


def save_report(*, invoice_id: str, version: int, review_cycle: int, recommendation: str, reasons: list[str],
                summary: str, report_json: dict[str, Any], json_path: str, html_path: str,
                discrepancies: list[Discrepancy], derived_vendor_id: str | None = None) -> int:
    """Report + its discrepancies + invoice status in ONE transaction. Committed
    BEFORE the graph pauses, because the dashboard reads reports from Postgres.
    derived_vendor_id (taken from the ERP PO) only fills an EMPTY vendor_id."""
    with _conn() as conn, conn.transaction():
        report_id = conn.execute(
            """INSERT INTO audit.reports (invoice_id, version, review_cycle, system_recommendation,
                   recommendation_reasons, summary, report_json, json_path, html_path)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (invoice_id, version, review_cycle, recommendation, Jsonb(reasons), summary, Jsonb(report_json),
             json_path, html_path)).fetchone()["id"]
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO audit.discrepancies (invoice_id, report_id, source, check_code, field_name, line_no,
                       invoice_value, erp_value, deviation_pct, tolerance_pct, action, severity, message)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [(invoice_id, report_id, d.source, d.check_code, d.field_name, d.line_no, d.invoice_value,
                  d.erp_value, d.deviation_pct, d.tolerance_pct, d.action.value, d.severity, d.message)
                 for d in discrepancies])
        conn.execute(
            """UPDATE audit.invoice_audit SET status = 'awaiting_review', system_recommendation = %s,
                   review_cycle = %s, validated_at = now(), error_step = NULL, error_message = NULL,
                   vendor_id = COALESCE(vendor_id, %s)
               WHERE invoice_id = %s""", (recommendation, review_cycle, derived_vendor_id, invoice_id))
    return report_id


def _value_at(effective: dict[str, Any] | None, path: str) -> str | None:
    if not effective:
        return None
    m = FIELD_PATH_RE.match(path)
    if not m:
        return None
    if m.group("h"):
        v = effective.get("header", {}).get(m.group("h"))
    else:
        line = next((li for li in effective.get("line_items", []) if li.get("line_no") == int(m.group("n"))), {})
        v = line.get(m.group("l"))
    return None if v is None else str(v)


def insert_human_feedback(*, decision_id: str, invoice_id: str, report_id: int | None, review_cycle: int,
                          action: str, reviewer: str, comment: str | None, corrections: list[dict[str, Any]],
                          effective: dict[str, Any] | None) -> None:
    """One action row + one row per correction (old -> new). Never an UPDATE."""
    with _conn() as conn, conn.transaction():
        conn.execute(
            """INSERT INTO audit.human_feedback (decision_id, invoice_id, report_id, review_cycle, action,
                   reviewer, comment) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (decision_id, invoice_id, report_id, review_cycle, action, reviewer, comment))
        for c in corrections:
            conn.execute(
                """INSERT INTO audit.human_feedback (decision_id, invoice_id, report_id, review_cycle, action,
                       field_path, original_value, corrected_value, reviewer, comment)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (decision_id, invoice_id, report_id, review_cycle, action, c["field_path"],
                 _value_at(effective, c["field_path"]), c.get("corrected_value"), reviewer, comment))


def set_final_decision(*, invoice_id: str, decision: str, reason: str | None) -> None:
    with _conn() as conn, conn.transaction():
        conn.execute(
            """UPDATE audit.invoice_audit SET status = %s, final_decision = %s, final_decision_reason = %s,
                   decided_at = now() WHERE invoice_id = %s""", (decision, decision, reason, invoice_id))


def mark_validation_error(*, invoice_id: str, step: str, message: str) -> None:
    with _conn() as conn, conn.transaction():
        conn.execute(
            """UPDATE audit.invoice_audit SET status = 'validation_error', error_step = %s, error_message = %s
               WHERE invoice_id = %s""", (step, message[:4000], invoice_id))


# ------------------------------------------------------------------ indexing
def set_index_status(invoice_id: str, status: str) -> None:
    with _conn() as conn, conn.transaction():
        conn.execute(
            """UPDATE audit.invoice_audit SET index_status = %s,
                   indexed_at = CASE WHEN %s = 'indexed' THEN now() ELSE indexed_at END
               WHERE invoice_id = %s""", (status, status, invoice_id))


def load_for_indexing(invoice_id: str) -> dict[str, Any]:
    """Everything the indexing subgraph needs, from Postgres only (reindex)."""
    from config.corrections import apply_corrections
    with _conn() as conn:
        extracted, row = _extracted_from_db(conn, invoice_id)
        report = conn.execute(
            """SELECT id AS report_id, version, json_path, html_path, summary, report_json, system_recommendation
               FROM audit.reports WHERE invoice_id = %s ORDER BY version DESC LIMIT 1""", (invoice_id,)).fetchone()
        feedback_rows = conn.execute(
            """SELECT review_cycle, action, field_path, original_value, corrected_value, reviewer, comment, created_at
               FROM audit.human_feedback WHERE invoice_id = %s ORDER BY created_at, id""",
            (invoice_id,)).fetchall()
    effective = apply_corrections(ExtractedInvoice.model_validate(extracted), list_corrections(invoice_id))
    if report and report["report_json"]:
        effective_json = report["report_json"].get("invoice") or effective.model_dump(mode="json")
    else:
        effective_json = effective.model_dump(mode="json")
    return {
        "english_text": row["translated_text"] or row["raw_text"] or "",
        "effective": effective_json,
        "source_language": row["source_language"],
        "status": row["status"],
        "file_name": row["file_name"],
        "email_sender": row.get("email_sender"),
        "email_subject": row.get("email_subject"),
        "final_decision": row["final_decision"],
        "final_decision_reason": row["final_decision_reason"],
        "report": dict(report) if report else None,
        "feedback": [dict(f) for f in feedback_rows],
    }


def list_indexable_invoice_ids() -> list[str]:
    with _conn() as conn:
        rows = conn.execute("""SELECT invoice_id FROM audit.invoice_audit
                               WHERE final_decision IS NOT NULL ORDER BY detected_at""").fetchall()
    return [str(r["invoice_id"]) for r in rows]


# ------------------------------------------------------------------ API reads
def get_thread_id(invoice_id: str) -> str | None:
    with _conn() as conn:
        row = conn.execute("SELECT graph_thread_id FROM audit.invoice_audit WHERE invoice_id = %s",
                           (invoice_id,)).fetchone()
    return row["graph_thread_id"] if row else None


def set_thread_id(invoice_id: str, thread_id: str) -> None:
    with _conn() as conn, conn.transaction():
        conn.execute("UPDATE audit.invoice_audit SET graph_thread_id = %s WHERE invoice_id = %s",
                     (thread_id, invoice_id))


def get_invoice_status(invoice_id: str) -> str | None:
    with _conn() as conn:
        row = conn.execute("SELECT status FROM audit.invoice_audit WHERE invoice_id = %s", (invoice_id,)).fetchone()
    return row["status"] if row else None


def get_file_info(invoice_id: str) -> dict[str, Any] | None:
    with _conn() as conn:
        return conn.execute("SELECT file_name, file_path, file_type FROM audit.invoice_audit WHERE invoice_id = %s",
                            (invoice_id,)).fetchone()


def list_invoices(*, status: str | None, vendor: str | None, limit: int, offset: int) -> list[dict[str, Any]]:
    with _conn() as conn:
        return conn.execute(
            f"""SELECT {LIST_COLUMNS} FROM audit.v_invoice_summary
                WHERE (%(status)s::text IS NULL OR status = %(status)s)
                  AND (%(vendor)s::text IS NULL OR vendor_name ILIKE '%%' || %(vendor)s || '%%')
                ORDER BY detected_at DESC LIMIT %(limit)s OFFSET %(offset)s""",
            {"status": status, "vendor": vendor, "limit": limit, "offset": offset}).fetchall()


def get_invoice_detail(invoice_id: str) -> dict[str, Any] | None:
    with _conn() as conn:
        inv = conn.execute("SELECT * FROM audit.invoice_audit WHERE invoice_id = %s", (invoice_id,)).fetchone()
        if inv is None:
            return None
        lines = conn.execute("SELECT * FROM audit.invoice_line_items WHERE invoice_id = %s ORDER BY line_no",
                             (invoice_id,)).fetchall()
        report = conn.execute(
            """SELECT id, version, system_recommendation, recommendation_reasons, summary, created_at
               FROM audit.reports WHERE invoice_id = %s ORDER BY version DESC LIMIT 1""", (invoice_id,)).fetchone()
        discrepancies = conn.execute("SELECT * FROM audit.discrepancies WHERE report_id = %s ORDER BY id",
                                     (report["id"],)).fetchall() if report else []
        feedback = conn.execute("SELECT * FROM audit.human_feedback WHERE invoice_id = %s ORDER BY created_at, id",
                                (invoice_id,)).fetchall()
    return {"invoice": inv, "line_items": lines, "latest_report": report, "discrepancies": discrepancies,
            "feedback": feedback}


def list_reports(invoice_id: str) -> list[dict[str, Any]]:
    with _conn() as conn:
        return conn.execute(
            """SELECT id, version, review_cycle, system_recommendation, summary, created_at
               FROM audit.reports WHERE invoice_id = %s ORDER BY version""", (invoice_id,)).fetchall()


def get_report(invoice_id: str, version: int) -> dict[str, Any] | None:
    with _conn() as conn:
        return conn.execute("SELECT * FROM audit.reports WHERE invoice_id = %s AND version = %s",
                            (invoice_id, version)).fetchone()


def new_decision_id() -> str:
    return str(uuid.uuid4())
