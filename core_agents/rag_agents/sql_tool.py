"""Text-to-SQL for structured questions (spec 5.1: "structured questions are
answered directly from PostgreSQL with SQL").

Safety, in layers:
  1. validate_sql(): one read-only SELECT, no comments, no write keywords,
     only whitelisted audit relations, result wrapped in a LIMIT.
  2. run_readonly(): executes as audit_reader (SELECT-only on audit, no
     access to erp/agent) inside a READ ONLY transaction with a 5 s timeout.
Even if layer 1 missed something, layer 2 cannot write or read ERP data.
"""
from __future__ import annotations

import logging
import re
from datetime import date
from decimal import Decimal
from typing import Any

from config.config import get_settings
from integrations.pool import get_reader_pool
from config import prompts
from integrations import llm

log = logging.getLogger(__name__)

ALLOWED_RELATIONS: dict[str, str] = {
    "v_invoice_summary": "one row per invoice: invoice_id, file_name, status (extracted|awaiting_review|approved|"
                         "rejected|auto_rejected|validation_error|failed), invoice_no, invoice_date, po_number, "
                         "vendor_id, vendor_name, currency, subtotal, tax_amount, total_amount, source_language, "
                         "translation_confidence, system_recommendation (approve|manual_review|reject), "
                         "final_decision (approved|rejected|auto_rejected), final_decision_reason, review_cycle, "
                         "email_sender, detected_at, decided_at, discrepancy_count, reject_discrepancy_count, "
                         "latest_report_version, latest_report_summary",
    "invoice_line_items": "invoice_id, line_no, item_code, description, qty, unit_price, total",
    "discrepancies": "invoice_id, report_id, source (data|erp), check_code, field_name, line_no, invoice_value, "
                     "erp_value, deviation_pct, tolerance_pct, action (reject|manual_review|flag|info), "
                     "severity, message, detected_at",
    "human_feedback": "invoice_id, review_cycle, action, field_path, original_value, corrected_value, reviewer, "
                      "comment, created_at",
}
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|grant|revoke|truncate|copy|merge|call|execute|into|"
    r"set|lock|vacuum|refresh|listen|notify|prepare|reset|load|import|pg_sleep|pg_read_file|dblink)\b",
    re.IGNORECASE)
_RELATION = re.compile(r"\b(?:from|join)\s+([a-zA-Z_][\w.]*)", re.IGNORECASE)
_CTE = re.compile(r"(?:\bwith|,)\s*([a-zA-Z_]\w*)\s+as\s*\(", re.IGNORECASE)


class UnsafeSQLError(ValueError):
    """Raised when generated SQL violates read-only, syntax, or whitelist constraints."""

    pass


def schema_for_prompt() -> str:
    """Format ``ALLOWED_RELATIONS`` as a newline-delimited schema summary for prompts."""
    return "\n".join(f"  - audit.{name}: {desc}" for name, desc in ALLOWED_RELATIONS.items())


def _reject_sql(reason: str) -> None:
    """Record a ``sql_guard`` guardrail block event (best-effort) and raise ``UnsafeSQLError``."""
    try:
        from integrations import guardrails

        guardrails.record_guardrail_event(
            event="guardrail_blocked",
            stage="sql_guard",
            decision="block",
            detector="sql_guard",
            categories=["unsafe_sql"],
            detail=reason,
        )
    except Exception:  # noqa: BLE001
        pass
    raise UnsafeSQLError(reason)


def validate_sql(sql: str, *, max_rows: int) -> str:
    """Validate that ``sql`` is a single safe read-only query and wrap it with ``LIMIT``.

    Rejects empty input, multiple statements, SQL comments, non-SELECT/WITH statements,
    forbidden write/admin keywords, and any relation outside ``ALLOWED_RELATIONS``
    (except locally declared CTE aliases).
    """
    text = sql.strip().rstrip(";").strip()
    if not text:
        _reject_sql("empty SQL")
    if ";" in text:
        _reject_sql("only one statement is allowed")
    if "--" in text or "/*" in text:
        _reject_sql("comments are not allowed")
    if not re.match(r"^(select|with)\b", text, re.IGNORECASE):
        _reject_sql("only SELECT queries are allowed")
    bad = _FORBIDDEN.search(text)
    if bad:
        _reject_sql(f"forbidden keyword: {bad.group(0)}")
    # Allow references to CTEs defined in this query as well as whitelisted audit relations.
    ctes = {m.lower() for m in _CTE.findall(text)}
    for rel in _RELATION.findall(text):
        name = rel.lower()
        schema, _, table = name.rpartition(".")
        if not schema and table in ctes:
            continue
        if schema not in ("", "audit") or table not in ALLOWED_RELATIONS:
            _reject_sql(f"relation not allowed: {rel}")
    return f"SELECT * FROM ({text}) AS q LIMIT {int(max_rows)}"


def _jsonable(v: Any) -> Any:
    """Convert PostgreSQL column values (such as ``Decimal`` and ``date``) to JSON-safe types."""
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, date):
        return v.isoformat()
    return v if isinstance(v, (str, int, float, bool)) or v is None else str(v)


def run_readonly(sql: str, *, max_rows: int) -> list[dict[str, Any]]:
    """Validate and execute ``sql`` via ``audit_reader`` in a read-only, 5 s timed transaction.

    Returns rows as JSON-serializable dictionaries capped at ``max_rows``.
    """
    safe = validate_sql(sql, max_rows=max_rows)
    with get_reader_pool().connection() as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = '5s'")
            rows = conn.execute(safe).fetchall()
    return [{k: _jsonable(v) for k, v in row.items()} for row in rows]


def generate_sql(question: str, *, invoice_id: str | None, max_rows: int) -> str:
    """Prompt the reasoning LLM to translate a natural-language question into SQL.

    Supplies the whitelisted audit schema, row cap, current date, and optional ``invoice_id``
    filter. Raises ``llm.LLMOutputError`` if the model omits the ``sql`` field.
    """
    prompt = prompts.render("sql_generation", schema=schema_for_prompt(), max_rows=max_rows,
                            today=date.today().isoformat(), invoice_id=invoice_id, question=question)
    data = llm.complete_json(
        prompt,
        model=get_settings().LLM_REASONING_MODEL,
        system=prompts.persona("sql_analyst"),
        max_tokens=800,
    )
    sql = str(data.get("sql") or "").strip()
    if not sql:
        raise llm.LLMOutputError("model returned no SQL")
    return sql


# --------------------------------------------------------------- read-only entity & context helpers
def _run_param_readonly(sql: str, params: tuple[Any, ...] | dict[str, Any]) -> list[dict[str, Any]]:
    """Execute a hardcoded parameterized read-only query via audit_reader.
    Fails soft (returns []) if the reader pool is unavailable (e.g. offline tests).
    """
    try:
        pool = get_reader_pool()
    except RuntimeError:
        return []
    try:
        with pool.connection() as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SET LOCAL statement_timeout = '5s'")
                rows = conn.execute(sql, params).fetchall()
        return [{k: _jsonable(v) for k, v in row.items()} for row in rows]
    except Exception as exc:  # noqa: BLE001 - never block RAG when DB lookup fails
        log.debug("readonly context lookup skipped: %s", exc)
        return []


def resolve_entities(
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
    invoice_nos: list[str] | None = None,
    po_numbers: list[str] | None = None,
    vendor_ids: list[str] | None = None,
    sku_codes: list[str] | None = None,
    file_names: list[str] | None = None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Resolve identifiers mentioned in a question (or sidebar filters) to matching
    rows in ``audit.v_invoice_summary`` using the read-only ``audit_reader`` role.
    """
    clauses: list[str] = []
    params: list[Any] = []

    if invoice_id:
        clauses.append("v.invoice_id = %s::uuid")
        params.append(invoice_id)
    if invoice_nos:
        or_bits = []
        for inv_no in invoice_nos[:10]:
            or_bits.append("v.invoice_no ILIKE %s")
            params.append(inv_no)
        clauses.append("(" + " OR ".join(or_bits) + ")")
    if po_numbers:
        or_bits = []
        for po in po_numbers[:10]:
            or_bits.append("v.po_number ILIKE %s")
            params.append(po)
        clauses.append("(" + " OR ".join(or_bits) + ")")
    if vendor_ids:
        or_bits = []
        for vid in vendor_ids[:10]:
            or_bits.append("v.vendor_id ILIKE %s")
            params.append(vid)
        clauses.append("(" + " OR ".join(or_bits) + ")")
    if file_names:
        or_bits = []
        for fn in file_names[:10]:
            or_bits.append("v.file_name ILIKE %s")
            params.append(f"%{fn}%")
        clauses.append("(" + " OR ".join(or_bits) + ")")
    if vendor:
        clauses.append("v.vendor_name ILIKE %s")
        params.append(f"%{vendor.strip()}%")
    if sku_codes:
        or_bits = []
        for sku in sku_codes[:10]:
            or_bits.append(
                "EXISTS (SELECT 1 FROM audit.invoice_line_items li "
                "WHERE li.invoice_id = v.invoice_id AND li.item_code ILIKE %s)"
            )
            params.append(sku)
        clauses.append("(" + " OR ".join(or_bits) + ")")

    if not clauses:
        return []

    # When specific identifiers (invoice_id/invoice_no/po/file) are present alongside vendor,
    # require all clauses; otherwise match any supplied clause cleanly.
    joiner = " AND " if (invoice_id or vendor) else " OR "
    sql = (
        "SELECT v.invoice_id, v.file_name, v.status, v.invoice_no, v.invoice_date, "
        "v.po_number, v.vendor_id, v.vendor_name, v.currency, v.subtotal, v.tax_amount, "
        "v.total_amount, v.system_recommendation, v.final_decision, v.final_decision_reason, "
        "v.review_cycle, v.email_sender, v.discrepancy_count, v.reject_discrepancy_count, "
        "v.latest_report_summary "
        f"FROM audit.v_invoice_summary v WHERE {joiner.join(clauses)} "
        "ORDER BY v.detected_at DESC LIMIT %s"
    )
    params.append(int(limit))
    return _run_param_readonly(sql, tuple(params))


def _format_invoice_record(
    inv: dict[str, Any],
    discrepancies: list[dict[str, Any]],
    line_items: list[dict[str, Any]],
    feedback: list[dict[str, Any]],
) -> str:
    """Format an invoice summary and related audit rows into a structured text block for RAG."""
    lines = [
        f"Invoice {inv.get('invoice_no') or inv.get('invoice_id')} "
        f"(invoice_id={inv.get('invoice_id')}, file={inv.get('file_name')}):",
        f"  Vendor: {inv.get('vendor_name')} ({inv.get('vendor_id')}) | PO: {inv.get('po_number')} | "
        f"Date: {inv.get('invoice_date')}",
        f"  Amounts: subtotal={inv.get('subtotal')}, tax={inv.get('tax_amount')}, "
        f"total={inv.get('total_amount')} {inv.get('currency')}",
        f"  Status: {inv.get('status')} | System recommendation: {inv.get('system_recommendation')} | "
        f"Final decision: {inv.get('final_decision') or 'pending'}"
        f"{' (' + str(inv['final_decision_reason']) + ')' if inv.get('final_decision_reason') else ''} | "
        f"Discrepancies: {inv.get('discrepancy_count')}",
    ]
    if inv.get("latest_report_summary"):
        lines.append(f"  Report summary: {inv['latest_report_summary']}")
    if line_items:
        li_str = "; ".join(
            f"L{li.get('line_no')} {li.get('item_code')} {li.get('description')} "
            f"qty={li.get('qty')} x {li.get('unit_price')} = {li.get('total')}"
            for li in line_items[:12]
        )
        lines.append(f"  Line items: {li_str}")
    if discrepancies:
        d_lines = []
        for d in discrepancies[:15]:
            vals = ""
            if d.get("invoice_value") is not None or d.get("erp_value") is not None:
                vals = f" (invoice={d.get('invoice_value')} vs erp={d.get('erp_value')})"
            dev = f" [{d.get('deviation_pct')}%]" if d.get("deviation_pct") is not None else ""
            d_lines.append(f"    - [{d.get('action')}] {d.get('check_code')}: {d.get('message')}{vals}{dev}")
        lines.append("  Discrepancy records:\n" + "\n".join(d_lines))
    if feedback:
        fb_bits = []
        for fb in feedback[:8]:
            if fb.get("field_path"):
                fb_bits.append(
                    f"{fb.get('reviewer')} corrected {fb.get('field_path')}: "
                    f"{fb.get('original_value')} -> {fb.get('corrected_value')}"
                )
            elif fb.get("comment"):
                fb_bits.append(f"{fb.get('reviewer')} ({fb.get('action')}): {fb.get('comment')}")
        if fb_bits:
            lines.append("  Human feedback: " + "; ".join(fb_bits))
    return "\n".join(lines)


def fetch_structured_context(
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
    entities: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fetch authoritative read-only SQL context for hybrid SQL+RAG generation.

    Two modes:
      1. Entity-targeted: resolves specific invoice/PO/vendor/SKU/file references
         and returns full structured audit summaries, discrepancies, line items,
         and reviewer feedback.
      2. Broad analytical-explanatory: for corpus-wide summary/explanation queries
         (e.g. "summarize all rejected invoices"), returns status totals plus
         matching invoice summaries and discrepancy breakdown.
    Returns None when Postgres reader pool is unavailable or nothing matches.
    """
    ent = entities or {}
    has_specific = bool(
        invoice_id
        or vendor
        or ent.get("invoice_nos")
        or ent.get("po_numbers")
        or ent.get("vendor_ids")
        or ent.get("sku_codes")
        or ent.get("file_names")
    )

    if has_specific:
        matched = resolve_entities(
            invoice_id=invoice_id,
            vendor=vendor,
            invoice_nos=ent.get("invoice_nos"),
            po_numbers=ent.get("po_numbers"),
            vendor_ids=ent.get("vendor_ids"),
            sku_codes=ent.get("sku_codes"),
            file_names=ent.get("file_names"),
            limit=10,
        )
        if not matched:
            return None
        blocks: list[str] = []
        ids = [str(r["invoice_id"]) for r in matched]
        for inv in matched:
            iid = str(inv["invoice_id"])
            discs = _run_param_readonly(
                """SELECT source, check_code, field_name, line_no, invoice_value, erp_value,
                          deviation_pct, tolerance_pct, action, message
                   FROM audit.discrepancies
                   WHERE invoice_id = %s::uuid
                     AND report_id = (SELECT MAX(report_id) FROM audit.discrepancies WHERE invoice_id = %s::uuid)
                   ORDER BY id LIMIT 20""",
                (iid, iid),
            )
            items = _run_param_readonly(
                """SELECT line_no, item_code, description, qty, unit_price, total
                   FROM audit.invoice_line_items WHERE invoice_id = %s::uuid ORDER BY line_no LIMIT 20""",
                (iid,),
            )
            fbs = _run_param_readonly(
                """SELECT action, field_path, original_value, corrected_value, reviewer, comment
                   FROM audit.human_feedback WHERE invoice_id = %s::uuid ORDER BY created_at, id LIMIT 10""",
                (iid,),
            )
            blocks.append(_format_invoice_record(inv, discs, items, fbs))
        first = matched[0]
        return {
            "text": "Verified audit database records:\n\n" + "\n\n".join(blocks),
            "invoice_ids": ids,
            "invoice_id": ids[0] if len(ids) == 1 else "",
            "invoice_no": first.get("invoice_no") if len(ids) == 1 else None,
            "status": first.get("status") if len(ids) == 1 else None,
            "mode": "entity",
        }

    if not ent.get("is_broad_analytical"):
        return None

    # Broad analytical-explanatory overview
    counts = _run_param_readonly(
        """SELECT status, count(*) AS cnt, COALESCE(SUM(total_amount), 0) AS sum_amount
           FROM audit.v_invoice_summary GROUP BY status ORDER BY cnt DESC""",
        (),
    )
    if not counts:
        return None

    statuses = ent.get("statuses") or []
    where_sql = ""
    params: list[Any] = []
    if statuses:
        placeholders = ", ".join(["%s"] * len(statuses))
        where_sql = f"WHERE status IN ({placeholders})"
        params.extend(statuses)
    elif ent.get("focus_discrepancies"):
        where_sql = "WHERE discrepancy_count > 0"

    rows = _run_param_readonly(
        f"""SELECT invoice_id, invoice_no, file_name, vendor_name, po_number, status,
                   total_amount, currency, system_recommendation, final_decision,
                   final_decision_reason, discrepancy_count, latest_report_summary
            FROM audit.v_invoice_summary {where_sql}
            ORDER BY detected_at DESC LIMIT 12""",
        tuple(params),
    )
    disc_breakdown = _run_param_readonly(
        """SELECT check_code, action, count(*) AS cnt
           FROM audit.discrepancies WHERE action <> 'info'
           GROUP BY check_code, action ORDER BY cnt DESC LIMIT 10""",
        (),
    )

    parts = ["Verified audit database overview:"]
    parts.append(
        "Status totals: "
        + ", ".join(f"{r['status']}={r['cnt']} (sum={r['sum_amount']})" for r in counts)
    )
    if disc_breakdown:
        parts.append(
            "Top discrepancies: "
            + ", ".join(f"{r['check_code']} [{r['action']}] x{r['cnt']}" for r in disc_breakdown)
        )
    if rows:
        inv_lines = [
            f"- {r.get('invoice_no') or r.get('file_name')} | vendor={r.get('vendor_name')} | "
            f"PO={r.get('po_number')} | total={r.get('total_amount')} {r.get('currency')} | "
            f"status={r.get('status')} | discrepancies={r.get('discrepancy_count')} | "
            f"summary={str(r.get('latest_report_summary') or '')[:220]}"
            for r in rows
        ]
        parts.append("Matching invoices:\n" + "\n".join(inv_lines))

    return {
        "text": "\n".join(parts),
        "invoice_ids": [str(r["invoice_id"]) for r in rows],
        "invoice_id": "",
        "invoice_no": None,
        "status": None,
        "mode": "broad",
    }
