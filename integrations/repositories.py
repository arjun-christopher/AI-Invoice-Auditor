"""Audit-trail repository: the ONLY module that writes SQL for audit.*.

Conventions:
  * one function = one transaction (multi-row writes are atomic)
  * parameterised queries only (%s), never f-strings with values
  * money / dates are passed as Decimal / date (parsed through the domain models)
  * append-only tables (human_feedback, reports, discrepancies, file_events)
    only get INSERTs; DB triggers reject UPDATE/DELETE
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from psycopg import errors
from psycopg.types.json import Jsonb

from integrations.pool import get_agent_pool
from core_agents.domain import FIELD_PATH_RE, Discrepancy, ExtractedInvoice, InvoiceHeader, StoredCorrection

log = logging.getLogger(__name__)


class DuplicateInvoiceError(RuntimeError):
    """The partial unique index on file_checksum rejected the insert."""


HEADER_COLUMNS = list(InvoiceHeader.model_fields)          # invoice_no ... total_amount
LIST_COLUMNS = """invoice_id, file_name, status, invoice_no, invoice_date, po_number, vendor_id,
    vendor_name, currency, total_amount, source_language, system_recommendation, final_decision,
    review_cycle, discrepancy_count, detected_at, decided_at"""


def _conn():
    """Return a pooled PostgreSQL connection context manager from the agent pool."""
    return get_agent_pool().connection()


# ------------------------------------------------------------------ ingestion
def record_file_event(*, file_name: str, file_path: str, event: str, checksum: str | None = None,
                      invoice_id: str | None = None, detail: str | None = None) -> None:
    """Append a single file lifecycle event row to ``audit.file_events``."""
    with _conn() as conn, conn.transaction():
        conn.execute(
            """INSERT INTO audit.file_events (invoice_id, file_name, file_path, file_checksum, event, detail)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (invoice_id, file_name, file_path, checksum, event, detail))


def find_active_by_checksum(checksum: str) -> dict[str, Any] | None:
    """Look up an existing non-failed invoice row matching ``checksum``, or return ``None``."""
    with _conn() as conn:
        return conn.execute(
            """SELECT invoice_id, status, file_path FROM audit.invoice_audit
               WHERE file_checksum = %s AND status <> 'failed' LIMIT 1""", (checksum,)).fetchone()


def _metadata_values(state: dict[str, Any]) -> tuple:
    """Extract ``(sender, subject, received_timestamp, language)`` from ``state['email_metadata']``."""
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
        log.info(
            "event=db_invoice_inserted invoice_id=%s invoice_no=%s vendor=%s po=%s line_items=%d method=%s lang=%s",
            state["invoice_id"],
            h.invoice_no or "-",
            h.vendor_name or "-",
            h.po_number or "-",
            len(inv.line_items),
            state.get("extraction_method") or "-",
            state.get("source_language") or "-",
        )
    except errors.UniqueViolation as exc:
        log.warning("event=db_invoice_duplicate invoice_id=%s file=%s", state["invoice_id"], f.get("name"))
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
    log.warning(
        "event=db_failed_invoice_recorded invoice_id=%s file=%s step=%s error=%s",
        state["invoice_id"], f.get("name"), err.get("step"), str(err.get("message") or "")[:200],
    )


def update_file_path(invoice_id: str, new_path: str) -> None:
    """Update ``file_path`` on ``audit.invoice_audit`` and log an ``'archived'`` event if found."""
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
    """Load an invoice header and ordered line items on ``conn``, returning ``(extracted_json, row)``."""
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
    """Load extracted invoice fields, English text, confidences, and status for validation."""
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
    """Return all recorded field-level human corrections for ``invoice_id`` in chronological order."""
    with _conn() as conn:
        rows = conn.execute(
            """SELECT field_path, corrected_value, review_cycle, reviewer, created_at
               FROM audit.human_feedback WHERE invoice_id = %s AND field_path IS NOT NULL
               ORDER BY created_at, id""", (invoice_id,)).fetchall()
    return [StoredCorrection(**r) for r in rows]


def next_report_version(invoice_id: str) -> int:
    """Return the next report version number (``MAX(version) + 1``, starting at 1) for ``invoice_id``."""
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
    log.info(
        "event=db_report_saved invoice_id=%s report_id=%d version=%d cycle=%d recommendation=%s discrepancies=%d",
        invoice_id, report_id, version, review_cycle, recommendation, len(discrepancies),
    )
    return report_id


def _value_at(effective: dict[str, Any] | None, path: str) -> str | None:
    """Resolve a ``FIELD_PATH_RE`` header or line-item path in ``effective`` and return it as a string."""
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
    log.info(
        "event=db_feedback_recorded invoice_id=%s decision_id=%s action=%s reviewer=%s cycle=%d corrections=%d",
        invoice_id, decision_id, action, reviewer, review_cycle, len(corrections),
    )


def set_final_decision(*, invoice_id: str, decision: str, reason: str | None) -> None:
    """Record the final reviewer decision, status, reason, and ``decided_at`` timestamp."""
    with _conn() as conn, conn.transaction():
        conn.execute(
            """UPDATE audit.invoice_audit SET status = %s, final_decision = %s, final_decision_reason = %s,
                   decided_at = now() WHERE invoice_id = %s""", (decision, decision, reason, invoice_id))
    log.info("event=db_final_decision_saved invoice_id=%s decision=%s", invoice_id, decision)


def mark_validation_error(*, invoice_id: str, step: str, message: str) -> None:
    """Set status to ``'validation_error'`` with the failing ``step`` and truncated ``message``."""
    with _conn() as conn, conn.transaction():
        conn.execute(
            """UPDATE audit.invoice_audit SET status = 'validation_error', error_step = %s, error_message = %s
               WHERE invoice_id = %s""", (step, message[:4000], invoice_id))
    log.warning("event=db_validation_error_saved invoice_id=%s step=%s error=%s", invoice_id, step, message[:200])


# ------------------------------------------------------------------ indexing
def set_index_status(invoice_id: str, status: str) -> None:
    """Update ``index_status`` for ``invoice_id``, stamping ``indexed_at`` when status is ``'indexed'``."""
    with _conn() as conn, conn.transaction():
        conn.execute(
            """UPDATE audit.invoice_audit SET index_status = %s,
                   indexed_at = CASE WHEN %s = 'indexed' THEN now() ELSE indexed_at END
               WHERE invoice_id = %s""", (status, status, invoice_id))
    log.info("event=db_index_status_updated invoice_id=%s index_status=%s", invoice_id, status)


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
    """Return IDs of all invoices with a ``final_decision``, ordered by ``detected_at``."""
    with _conn() as conn:
        rows = conn.execute("""SELECT invoice_id FROM audit.invoice_audit
                               WHERE final_decision IS NOT NULL ORDER BY detected_at""").fetchall()
    return [str(r["invoice_id"]) for r in rows]


# ------------------------------------------------------------------ API reads
def get_thread_id(invoice_id: str) -> str | None:
    """Return the stored LangGraph ``graph_thread_id`` for ``invoice_id``, or ``None``."""
    with _conn() as conn:
        row = conn.execute("SELECT graph_thread_id FROM audit.invoice_audit WHERE invoice_id = %s",
                           (invoice_id,)).fetchone()
    return row["graph_thread_id"] if row else None


def set_thread_id(invoice_id: str, thread_id: str) -> None:
    """Persist ``graph_thread_id`` on ``audit.invoice_audit`` for ``invoice_id``."""
    with _conn() as conn, conn.transaction():
        conn.execute("UPDATE audit.invoice_audit SET graph_thread_id = %s WHERE invoice_id = %s",
                     (thread_id, invoice_id))


def get_invoice_status(invoice_id: str) -> str | None:
    """Return the current ``status`` of ``invoice_id`` from ``audit.invoice_audit``, or ``None``."""
    with _conn() as conn:
        row = conn.execute("SELECT status FROM audit.invoice_audit WHERE invoice_id = %s", (invoice_id,)).fetchone()
    return row["status"] if row else None


def get_file_info(invoice_id: str) -> dict[str, Any] | None:
    """Return ``file_name``, ``file_path``, and ``file_type`` for ``invoice_id``, or ``None``."""
    with _conn() as conn:
        return conn.execute("SELECT file_name, file_path, file_type FROM audit.invoice_audit WHERE invoice_id = %s",
                            (invoice_id,)).fetchone()


def list_invoices(*, status: str | None, vendor: str | None, limit: int, offset: int) -> list[dict[str, Any]]:
    """Query paginated invoice summaries from ``audit.v_invoice_summary`` with optional filters."""
    with _conn() as conn:
        return conn.execute(
            f"""SELECT {LIST_COLUMNS} FROM audit.v_invoice_summary
                WHERE (%(status)s::text IS NULL OR status = %(status)s)
                  AND (%(vendor)s::text IS NULL OR vendor_name ILIKE '%%' || %(vendor)s || '%%')
                ORDER BY detected_at DESC LIMIT %(limit)s OFFSET %(offset)s""",
            {"status": status, "vendor": vendor, "limit": limit, "offset": offset}).fetchall()


def get_invoice_detail(invoice_id: str) -> dict[str, Any] | None:
    """Return full invoice details including line items, latest report, discrepancies, and feedback."""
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
    """Return summary metadata for all validation reports of ``invoice_id``, ordered by version."""
    with _conn() as conn:
        return conn.execute(
            """SELECT id, version, review_cycle, system_recommendation, summary, created_at
               FROM audit.reports WHERE invoice_id = %s ORDER BY version""", (invoice_id,)).fetchall()


def get_report(invoice_id: str, version: int) -> dict[str, Any] | None:
    """Return the full ``audit.reports`` row for ``(invoice_id, version)``, or ``None``."""
    with _conn() as conn:
        return conn.execute("SELECT * FROM audit.reports WHERE invoice_id = %s AND version = %s",
                            (invoice_id, version)).fetchone()


def new_decision_id() -> str:
    """Generate a new UUID4 string identifying a single human review decision."""
    return str(uuid.uuid4())


# ------------------------------------------------------------------ email ingestion
_EMAIL_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS audit.email_messages (
    id                  BIGSERIAL    PRIMARY KEY,
    provider            VARCHAR(32)  NOT NULL CHECK (provider IN ('imap', 'webhook')),
    account_id          VARCHAR(128) NOT NULL DEFAULT 'default',
    source_id           TEXT         NOT NULL UNIQUE,
    message_id          TEXT,
    uid                 VARCHAR(64),
    folder              VARCHAR(128),
    sender              TEXT,
    subject             TEXT,
    received_at         TIMESTAMPTZ,
    status              VARCHAR(32)  NOT NULL CHECK (status IN (
                            'processing', 'processed', 'duplicate',
                            'discarded', 'transient_error', 'retry_exhausted')),
    discard_reason      TEXT,
    saved_checksums     JSONB        NOT NULL DEFAULT '[]'::jsonb,
    saved_paths         JSONB        NOT NULL DEFAULT '[]'::jsonb,
    duplicate_checksums JSONB        NOT NULL DEFAULT '[]'::jsonb,
    attempt_count       INTEGER      NOT NULL DEFAULT 1,
    last_error_code     VARCHAR(64),
    last_error_message  TEXT,
    next_retry_at       TIMESTAMPTZ,
    acknowledged_at     TIMESTAMPTZ,
    first_seen_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_email_messages_message_id
    ON audit.email_messages (message_id) WHERE message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_email_messages_status_retry
    ON audit.email_messages (status, next_retry_at);
CREATE INDEX IF NOT EXISTS ix_email_messages_account
    ON audit.email_messages (account_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS audit.email_watermarks (
    account_id          VARCHAR(128) NOT NULL,
    folder              VARCHAR(128) NOT NULL,
    uidvalidity         VARCHAR(64)  NOT NULL DEFAULT '',
    last_uid            BIGINT       NOT NULL DEFAULT 0,
    total_fetched       BIGINT       NOT NULL DEFAULT 0,
    total_processed     BIGINT       NOT NULL DEFAULT 0,
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (account_id, folder)
);
"""


def ensure_email_schema() -> None:
    """Idempotently verify (or create when privileged) email ingestion tables.

    Under least-privilege grants (``90_grants.sh``), ``agent_app`` has
    SELECT/INSERT/UPDATE on ``audit.*`` tables created during ``initdb``
    (``20_audit_schema.sql``) and intentionally has no ``CREATE`` privilege on
    schema ``audit``. Checking ``to_regclass`` first prevents PostgreSQL from
    raising ``InsufficientPrivilege`` on ``CREATE TABLE IF NOT EXISTS`` when
    the tables already exist.
    """
    with _conn() as conn:
        row = conn.execute(
            "SELECT to_regclass('audit.email_messages') AS m, to_regclass('audit.email_watermarks') AS w"
        ).fetchone()
        if row and row["m"] is not None and row["w"] is not None:
            return
        try:
            with conn.transaction():
                conn.execute(_EMAIL_SCHEMA_DDL)
        except errors.InsufficientPrivilege as exc:
            raise RuntimeError(
                "audit.email_messages / audit.email_watermarks are missing on this pre-existing "
                "PostgreSQL volume and agent_app lacks CREATE on schema audit (least privilege). "
                "Run the one-time email schema migration as POSTGRES_SUPERUSER (see docs/features/email_ingestion.md)."
            ) from exc


def find_active_checksums_batch(checksums: list[str]) -> dict[str, dict[str, Any]]:
    """Single-query batch lookup of active invoice checksums (eliminates N+1 queries under bursts)."""
    clean = list({c for c in checksums if c})
    if not clean:
        return {}
    with _conn() as conn:
        rows = conn.execute(
            """SELECT file_checksum, invoice_id, status, file_path
               FROM audit.invoice_audit
               WHERE file_checksum = ANY(%s) AND status <> 'failed'""",
            (clean,),
        ).fetchall()
    return {r["file_checksum"]: dict(r) for r in rows}


def get_email_record(source_id: str, message_id: str | None = None) -> dict[str, Any] | None:
    """Look up an email ingestion row by ``source_id``, falling back to a terminal ``message_id`` match."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM audit.email_messages WHERE source_id = %s LIMIT 1",
            (source_id,),
        ).fetchone()
        if row is not None:
            return dict(row)
        if message_id:
            row = conn.execute(
                """SELECT * FROM audit.email_messages
                   WHERE message_id = %s AND status IN ('processed', 'duplicate', 'discarded')
                   ORDER BY id DESC LIMIT 1""",
                (message_id,),
            ).fetchone()
            return dict(row) if row is not None else None
    return None


def get_email_records_batch(
    source_ids: list[str],
    message_ids: list[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Batch lookup by source_ids and terminal message_ids in at most two round-trips."""
    by_source: dict[str, dict[str, Any]] = {}
    by_message: dict[str, dict[str, Any]] = {}
    clean_sources = list({s for s in source_ids if s})
    clean_mids = list({m for m in (message_ids or []) if m})
    if not clean_sources and not clean_mids:
        return by_source, by_message
    with _conn() as conn:
        if clean_sources:
            rows = conn.execute(
                "SELECT * FROM audit.email_messages WHERE source_id = ANY(%s)",
                (clean_sources,),
            ).fetchall()
            for r in rows:
                by_source[r["source_id"]] = dict(r)
        if clean_mids:
            rows = conn.execute(
                """SELECT * FROM audit.email_messages
                   WHERE message_id = ANY(%s) AND status IN ('processed', 'duplicate', 'discarded')""",
                (clean_mids,),
            ).fetchall()
            for r in rows:
                if r["message_id"]:
                    by_message[r["message_id"]] = dict(r)
    return by_source, by_message


def record_email_outcome(
    *,
    provider: str,
    account_id: str,
    source_id: str,
    message_id: str | None,
    uid: str | None,
    folder: str | None,
    sender: str | None,
    subject: str | None,
    received_at: Any,
    status: str,
    discard_reason: str | None = None,
    saved_checksums: list[str] | None = None,
    saved_paths: list[str] | None = None,
    duplicate_checksums: list[str] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    next_retry_at: Any = None,
    max_retries: int = 5,
) -> dict[str, Any]:
    """Upsert durable email outcome atomically; escalates to retry_exhausted when attempts >= max_retries."""
    err_msg = error_message[:2000] if error_message else None
    with _conn() as conn, conn.transaction():
        existing = conn.execute(
            "SELECT attempt_count FROM audit.email_messages WHERE source_id = %s",
            (source_id,),
        ).fetchone()
        attempts = (int(existing["attempt_count"]) + 1) if existing else 1
        final_status = status
        eff_retry = next_retry_at
        if status == "transient_error" and attempts >= max_retries:
            final_status = "retry_exhausted"
            eff_retry = None
        row = conn.execute(
            """INSERT INTO audit.email_messages (
                   provider, account_id, source_id, message_id, uid, folder, sender, subject,
                   received_at, status, discard_reason, saved_checksums, saved_paths,
                   duplicate_checksums, attempt_count, last_error_code, last_error_message,
                   next_retry_at
               ) VALUES (
                   %s, %s, %s, %s, %s, %s, %s, %s,
                   %s, %s, %s, %s, %s,
                   %s, %s, %s, %s, %s
               )
               ON CONFLICT (source_id) DO UPDATE SET
                   status = EXCLUDED.status,
                   discard_reason = EXCLUDED.discard_reason,
                   saved_checksums = EXCLUDED.saved_checksums,
                   saved_paths = EXCLUDED.saved_paths,
                   duplicate_checksums = EXCLUDED.duplicate_checksums,
                   attempt_count = EXCLUDED.attempt_count,
                   last_error_code = EXCLUDED.last_error_code,
                   last_error_message = EXCLUDED.last_error_message,
                   next_retry_at = EXCLUDED.next_retry_at,
                   updated_at = now()
               RETURNING *""",
            (
                provider,
                account_id,
                source_id,
                message_id,
                uid,
                folder,
                sender,
                subject,
                received_at,
                final_status,
                discard_reason,
                Jsonb(saved_checksums or []),
                Jsonb(saved_paths or []),
                Jsonb(duplicate_checksums or []),
                attempts,
                error_code,
                err_msg,
                eff_retry,
            ),
        ).fetchone()
    return dict(row) if row else {"source_id": source_id, "status": final_status, "attempt_count": attempts}


def mark_email_acknowledged(source_id: str) -> None:
    """Set ``acknowledged_at`` and ``updated_at`` to ``now()`` for an email record."""
    with _conn() as conn, conn.transaction():
        conn.execute(
            "UPDATE audit.email_messages SET acknowledged_at = now(), updated_at = now() WHERE source_id = %s",
            (source_id,),
        )


def list_email_messages(
    *,
    status: str | None = None,
    account_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Query paginated ``audit.email_messages`` rows filtered by optional ``status`` and ``account_id``."""
    with _conn() as conn:
        rows = conn.execute(
            """SELECT id, provider, account_id, source_id, message_id, uid, folder, sender, subject,
                      received_at, status, discard_reason, saved_checksums, saved_paths,
                      duplicate_checksums, attempt_count, last_error_code, last_error_message,
                      next_retry_at, acknowledged_at, first_seen_at, updated_at
               FROM audit.email_messages
               WHERE (%(status)s::text IS NULL OR status = %(status)s)
                 AND (%(account_id)s::text IS NULL OR account_id = %(account_id)s)
               ORDER BY updated_at DESC, id DESC
               LIMIT %(limit)s OFFSET %(offset)s""",
            {"status": status, "account_id": account_id, "limit": limit, "offset": offset},
        ).fetchall()
    return [dict(r) for r in rows]


def reset_email_for_retry(source_id: str) -> dict[str, Any] | None:
    """Reset a retry_exhausted / transient_error email so the next poll retries immediately."""
    with _conn() as conn, conn.transaction():
        row = conn.execute(
            """UPDATE audit.email_messages
               SET status = 'transient_error', attempt_count = 0, next_retry_at = now(),
                   last_error_code = NULL, last_error_message = NULL, updated_at = now()
               WHERE source_id = %s AND status IN ('transient_error', 'retry_exhausted')
               RETURNING *""",
            (source_id,),
        ).fetchone()
    return dict(row) if row else None


def get_email_watermark(account_id: str, folder: str) -> dict[str, Any] | None:
    """Return the IMAP sync watermark row for ``(account_id, folder)``, or ``None``."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM audit.email_watermarks WHERE account_id = %s AND folder = %s",
            (account_id, folder),
        ).fetchone()
    return dict(row) if row else None


def upsert_email_watermark(
    *,
    account_id: str,
    folder: str,
    uidvalidity: str,
    last_uid: int,
    fetched_delta: int = 0,
    processed_delta: int = 0,
) -> None:
    """Upsert an IMAP folder watermark, advancing ``last_uid`` unless ``uidvalidity`` changed.

    Also increments cumulative ``total_fetched`` and ``total_processed``
    counters atomically.
    """
    with _conn() as conn, conn.transaction():
        conn.execute(
            """INSERT INTO audit.email_watermarks (
                   account_id, folder, uidvalidity, last_uid, total_fetched, total_processed
               ) VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (account_id, folder) DO UPDATE SET
                   uidvalidity = EXCLUDED.uidvalidity,
                   last_uid = CASE
                       WHEN audit.email_watermarks.uidvalidity = EXCLUDED.uidvalidity
                       THEN GREATEST(audit.email_watermarks.last_uid, EXCLUDED.last_uid)
                       ELSE EXCLUDED.last_uid
                   END,
                   total_fetched = audit.email_watermarks.total_fetched + EXCLUDED.total_fetched,
                   total_processed = audit.email_watermarks.total_processed + EXCLUDED.total_processed,
                   updated_at = now()""",
            (account_id, folder, uidvalidity, int(last_uid), int(fetched_delta), int(processed_delta)),
        )
