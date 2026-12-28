"""Read-only Postgres access for the dashboard (role audit_reader). Never writes."""
from __future__ import annotations

import os
import time
from typing import Any
from urllib.parse import quote

import pandas as pd
import psycopg
import streamlit as st
from psycopg.rows import dict_row

from .logging_utils import get_logger

log = get_logger("db")


def _dsn() -> str:
    """Build a URL-encoded PostgreSQL DSN from read-only environment credentials."""
    e = os.environ
    return (f"postgresql://{quote(e['READER_DB_USER'], safe='')}:{quote(e['READER_DB_PASSWORD'], safe='')}"
            f"@{e.get('POSTGRES_HOST', 'postgres')}:{e.get('POSTGRES_PORT', '5432')}/{e['POSTGRES_DB']}")


@st.cache_resource
def _conn() -> psycopg.Connection:
    """Create and cache an autocommit read-only psycopg connection targeting the ``audit`` schema."""
    conn = psycopg.connect(_dsn(), autocommit=True, row_factory=dict_row, options="-c search_path=audit")
    e = os.environ
    log.info(
        "event=db_connected host=%s port=%s db=%s role=%s schema=audit",
        e.get("POSTGRES_HOST", "postgres"),
        e.get("POSTGRES_PORT", "5432"),
        e["POSTGRES_DB"],
        e["READER_DB_USER"],
    )
    return conn


def query(sql: str, params: tuple | dict | None = None) -> list[dict[str, Any]]:
    """Reconnects once if the cached connection died (e.g. Postgres restarted)."""
    t0 = time.perf_counter()
    try:
        rows = _conn().execute(sql, params).fetchall()
    except psycopg.OperationalError as exc:
        log.warning("event=db_reconnect reason=%s", exc)
        _conn.clear()
        rows = _conn().execute(sql, params).fetchall()
    duration_ms = (time.perf_counter() - t0) * 1000.0
    if duration_ms >= 250.0:
        log.warning("event=db_slow_query rows=%d duration_ms=%.1f", len(rows), duration_ms)
    return rows


def df(sql: str, params: tuple | dict | None = None) -> pd.DataFrame:
    """Execute a read-only SQL query and return a DataFrame with UUID columns converted to strings."""
    frame = pd.DataFrame(query(sql, params))
    for col in frame.columns:                       # UUIDs as plain strings for display / selection
        if frame[col].dtype == object and len(frame) and type(frame[col].iloc[0]).__name__ == "UUID":
            frame[col] = frame[col].astype(str)
    return frame


def status_counts() -> dict[str, int]:
    """Return a mapping of invoice lifecycle status to row count from ``invoice_audit``."""
    return {r["status"]: r["n"] for r in query("SELECT status, count(*) AS n FROM invoice_audit GROUP BY status")}


def invoice_overview(status: str | None = None, vendor: str | None = None, limit: int = 500) -> pd.DataFrame:
    """Fetch recent invoice summary rows optionally filtered by exact status and vendor substring."""
    return df("""SELECT invoice_id, file_name, status, invoice_no, invoice_date, vendor_name, po_number, currency,
                        total_amount, source_language, system_recommendation, final_decision, discrepancy_count,
                        detected_at
                 FROM v_invoice_summary
                 WHERE (%(status)s::text IS NULL OR status = %(status)s)
                   AND (%(vendor)s::text IS NULL OR vendor_name ILIKE '%%' || %(vendor)s || '%%')
                 ORDER BY detected_at DESC LIMIT %(limit)s""",
              {"status": status, "vendor": vendor, "limit": limit})


def awaiting_review() -> pd.DataFrame:
    """Return summary rows for all invoices currently paused in ``awaiting_review`` status."""
    return df("""SELECT invoice_id, file_name, invoice_no, po_number, vendor_id, vendor_name, status,
                        total_amount, currency, system_recommendation, review_cycle, detected_at
                 FROM v_invoice_summary WHERE status = 'awaiting_review' ORDER BY detected_at DESC""")


def invoice_choices() -> pd.DataFrame:
    """Fetch up to 1000 recent invoices with selector metadata ordered newest-first."""
    return df("""SELECT invoice_id, file_name, invoice_no, po_number, vendor_id, vendor_name, status,
                        total_amount, currency, detected_at
                 FROM invoice_audit ORDER BY detected_at DESC LIMIT 1000""")


def invoice(invoice_id: str) -> dict[str, Any] | None:
    """Return the full ``invoice_audit`` row for ``invoice_id``, or None if not found."""
    rows = query("SELECT * FROM invoice_audit WHERE invoice_id = %s", (invoice_id,))
    return rows[0] if rows else None


def line_items(invoice_id: str) -> pd.DataFrame:
    """Return extracted line items for ``invoice_id`` ordered by ``line_no``."""
    return df("""SELECT line_no, item_code, description, qty, unit_price, total
                 FROM invoice_line_items WHERE invoice_id = %s ORDER BY line_no""", (invoice_id,))


def reports(invoice_id: str) -> list[dict[str, Any]]:
    """Return all validation report versions for ``invoice_id`` ordered newest-first."""
    return query("""SELECT id, version, review_cycle, system_recommendation, recommendation_reasons, summary,
                           report_json, created_at
                    FROM reports WHERE invoice_id = %s ORDER BY version DESC""", (invoice_id,))


def discrepancies(report_id: int) -> pd.DataFrame:
    """Return discrepancy rows for ``report_id`` sorted by action severity then row ID."""
    return df("""SELECT action, severity, source, check_code, line_no, field_name, invoice_value, erp_value,
                        deviation_pct, tolerance_pct, message
                 FROM discrepancies WHERE report_id = %s
                 ORDER BY CASE action WHEN 'reject' THEN 0 WHEN 'manual_review' THEN 1 WHEN 'flag' THEN 2 ELSE 3 END, id""",
              (report_id,))


def feedback(invoice_id: str) -> pd.DataFrame:
    """Return the chronological append-only human feedback and decision log for ``invoice_id``."""
    return df("""SELECT created_at, reviewer, action, review_cycle, field_path, original_value, corrected_value, comment
                 FROM human_feedback WHERE invoice_id = %s ORDER BY created_at, id""", (invoice_id,))


def file_events(invoice_id: str | None = None, limit: int = 500) -> pd.DataFrame:
    """Return ingestion file events for one invoice in order, or the latest ``limit`` global events."""
    if invoice_id:
        return df("SELECT created_at, event, file_name, file_path, detail FROM file_events "
                  "WHERE invoice_id = %s ORDER BY id", (invoice_id,))
    return df("SELECT created_at, event, file_name, file_checksum, detail FROM file_events ORDER BY id DESC LIMIT %s",
              (limit,))
