"""Reporting agent (spec 3.5): recommendation + JSON report + HTML report.

Recommendation follows rules.yaml validation_policies exactly:
  * any discrepancy whose action is "reject"             -> reject
  * any other discrepancy (manual_review / flag)          -> manual_review
  * no discrepancy but translation confidence < threshold -> manual_review
  * otherwise                                             -> approve
"info" items are shown in the report but never block approval.
It is deterministic (not an LLM decision), so it is auditable.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment

from config.config import get_settings
from core_agents.domain import Action, Discrepancy, Recommendation
from core_agents.language import format_language
from core_agents.report_pdf import render_pdf  # noqa: F401
from config import prompts
from integrations import guardrails, llm
from config.rules import Rules

log = logging.getLogger(__name__)


def decide_recommendation(discrepancies: list[Discrepancy], *, translation_confidence: float | None,
                          rules: Rules) -> tuple[Recommendation, list[str]]:
    """Compute a deterministic audit recommendation and reason list from validation findings.

    Rejects if any ``REJECT`` discrepancy exists, routes to ``MANUAL_REVIEW`` for
    ``MANUAL_REVIEW``/``FLAG`` findings or translation confidence below
    ``rules.validation_policies.auto_approve_confidence_threshold``, and approves otherwise.
    """
    rejects = [d for d in discrepancies if d.action == Action.REJECT]
    blocking = [d for d in discrepancies if d.action in (Action.MANUAL_REVIEW, Action.FLAG)]
    if rejects:
        return Recommendation.REJECT, [f"reject: {d.message}" for d in rejects]
    if blocking:
        return Recommendation.MANUAL_REVIEW, [f"{d.action.value}: {d.message}" for d in blocking]
    threshold = rules.validation_policies.auto_approve_confidence_threshold
    confidence = 1.0 if translation_confidence is None else translation_confidence
    if confidence < threshold:
        return Recommendation.MANUAL_REVIEW, [
            f"translation confidence {confidence:.2f} is below the auto-approve threshold {threshold:.2f}"]
    return Recommendation.APPROVE, ["no discrepancies; all checks passed"]


def build_report(*, invoice_id: str, version: int, review_cycle: int, effective: dict[str, Any],
                 discrepancies: list[Discrepancy], erp_snapshot: dict[str, Any],
                 recommendation: Recommendation, reasons: list[str],
                 extraction_meta: dict[str, Any], rules: Rules) -> dict[str, Any]:
    """Build the versioned schema-v1 JSON report dictionary and emit observability scores.

    Conditionally includes ``translation_confidence`` and ``discrepancy_summary`` based on
    ``rules.reporting``, and records best-effort audit metrics via ``integrations.observability``.
    """
    counts = Counter(d.action.value for d in discrepancies)
    report: dict[str, Any] = {
        "schema_version": 1,
        "invoice_id": invoice_id,
        "version": version,
        "review_cycle": review_cycle,
        "generated_at": datetime.now(UTC).isoformat(),
        "recommendation": recommendation.value,
        "reasons": reasons,
        "invoice": effective,
        "extraction": {k: v for k, v in extraction_meta.items()
                       if rules.reporting.include_translation_confidence or k != "translation_confidence"},
        "erp_snapshot": erp_snapshot,
        "discrepancies": [d.model_dump(mode="json") | {"severity": d.severity} for d in discrepancies],
    }
    if rules.reporting.include_discrepancy_summary:
        report["discrepancy_summary"] = {"total": len(discrepancies), **dict(counts)}
    # Best-effort observability score emission; never fails report construction.
    try:
        from integrations import observability

        observability.record_score(
            "audit_recommendation",
            recommendation.value,
            data_type="CATEGORICAL",
            comment="; ".join(reasons[:3]) if reasons else None,
        )
        observability.record_score(
            "discrepancies_count",
            len(discrepancies),
            data_type="NUMERIC",
            comment=f"recommendation={recommendation.value}",
        )
    except Exception:  # noqa: BLE001 - fail-open
        pass
    return report


def _fallback_summary(report: dict[str, Any]) -> str:
    """Format a deterministic template summary from ``report`` when LLM summarization fails."""
    h = report["invoice"]["header"]
    n = report.get("discrepancy_summary", {}).get("total", len(report["discrepancies"]))
    return (f"Invoice {h.get('invoice_no') or '(no number)'} from {h.get('vendor_name') or h.get('vendor_id') or 'unknown vendor'} "
            f"for {h.get('total_amount') or '?'} {h.get('currency') or ''}: {n} discrepancy item(s). "
            f"Recommendation: {report['recommendation']}. " + " ".join(report["reasons"][:5]))


def summarize(report: dict[str, Any]) -> str:
    """Short prose summary by the LLM; falls back to a template so a report is
    never lost because the summariser was down."""
    h = report["invoice"]["header"]
    try:
        prompt = prompts.render(
            "report_summary",
            invoice_no=h.get("invoice_no") or "(no number)",
            vendor_name=h.get("vendor_name") or h.get("vendor_id") or "unknown vendor",
            recommendation=report["recommendation"], reasons="; ".join(report["reasons"]),
            discrepancies=json.dumps([{k: d.get(k) for k in ("check_code", "message", "action")}
                                      for d in report["discrepancies"]], ensure_ascii=False))
        text = llm.complete(
            prompt,
            model=get_settings().LLM_FAST_MODEL,
            system=prompts.persona("report_summarizer"),
            max_tokens=400,
        ).strip()
        if not text:
            return _fallback_summary(report)
        out_gr = guardrails.check_llm_output(
            text,
            mode="report_summary",
            invoice_id=str(report.get("invoice_id") or "") or None,
        )
        if out_gr.unsafe_output_blocked:
            return _fallback_summary(report)
        return out_gr.sanitized_text or _fallback_summary(report)
    except Exception as exc:  # noqa: BLE001 - summary is optional
        log.warning("summary LLM failed, using template: %s", exc)
        return _fallback_summary(report)


_STATUS_LABELS: dict[str, str] = {
    "extracted": "EXTRACTED",
    "awaiting_review": "AWAITING REVIEW",
    "approved": "APPROVED",
    "rejected": "REJECTED",
    "auto_rejected": "AUTO REJECTED",
    "validation_error": "VALIDATION ERROR",
    "failed": "FAILED",
}

_HTML = Environment(autoescape=True).from_string("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Invoice Audit Report · {{ h.invoice_no or r.invoice_id }}</title>
<style>
@page{size:auto;margin:14mm 16mm}
*{box-sizing:border-box}
body{font-family:"Helvetica Neue",Helvetica,Arial,sans-serif;margin:0;padding:28px 32px;background:#ffffff;color:#111111;font-size:13px;line-height:1.55}
.page{max-width:920px;margin:0 auto}
.doc-header{display:flex;justify-content:space-between;align-items:flex-start;gap:24px;padding-bottom:14px;border-bottom:2px solid #111111;margin-bottom:18px}
.eyebrow{font-size:10px;font-weight:700;letter-spacing:0.1em;text-transform:uppercase;color:#555555;margin-bottom:4px}
.doc-header h1{margin:0;font-size:21px;font-weight:700;letter-spacing:-0.015em;color:#000000}
.doc-meta{margin-top:6px;font-size:11.5px;color:#444444}
.status-col{text-align:right;flex-shrink:0}
.status-label{font-size:10px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;color:#555555;margin-bottom:5px}
.badge{display:inline-block;padding:4px 12px;border:1.5px solid #111111;font-size:11.5px;font-weight:700;letter-spacing:0.06em;color:#111111;background:#ffffff}
.rec-note{margin-top:5px;font-size:11px;color:#444444}
.facts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px;padding:12px 0 14px;border-bottom:1px solid #cccccc;margin-bottom:20px}
@media(max-width:700px){.facts{grid-template-columns:repeat(2,minmax(0,1fr))}}
.fact-label{font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;color:#555555;margin-bottom:2px}
.fact-value{font-size:14px;font-weight:700;color:#000000;word-break:break-word}
.fact-sub{font-size:11.5px;color:#444444;margin-top:2px}
.section{margin-bottom:22px;page-break-inside:avoid;break-inside:avoid}
.section:last-child{margin-bottom:0}
.section-title{display:flex;justify-content:space-between;align-items:baseline;border-bottom:1px solid #111111;padding-bottom:4px;margin:0 0 10px 0}
.section-title h2{margin:0;font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:#000000}
.section-count{font-size:11.5px;color:#444444;font-weight:600}
.summary-text{margin:0 0 8px 0;color:#111111;font-size:13px}
.reasons{margin:0;padding-left:18px;color:#222222;font-size:12.5px}
.reasons li{margin-bottom:3px}
.details-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:28px}
@media(max-width:700px){.details-grid{grid-template-columns:1fr;gap:14px}}
.dl-table{width:100%;border-collapse:collapse;font-size:12.5px}
.dl-table th,.dl-table td{padding:5px 0;border-bottom:1px solid #e2e2e2;text-align:left;vertical-align:top}
.dl-table tr:last-child th,.dl-table tr:last-child td{border-bottom:none}
.dl-table th{color:#555555;font-weight:600;width:44%;padding-right:10px}
.dl-table td{color:#111111;font-weight:500;text-align:right}
table.data{width:100%;border-collapse:collapse;font-size:12px}
table.data thead{display:table-header-group}
table.data th{padding:7px 8px;text-align:left;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.04em;color:#111111;border-top:1px solid #111111;border-bottom:1.5px solid #111111;background:#f7f7f7}
table.data td{padding:7px 8px;border-bottom:1px solid #dddddd;color:#111111;vertical-align:top}
table.data tr{page-break-inside:avoid;break-inside:avoid}
table.data tbody tr:last-child td{border-bottom:1px solid #111111}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.reject-row td:first-child{font-weight:700}
.manual_review-row td:first-child{font-weight:700}
.flag-row td:first-child{font-weight:600}
.action-label{font-size:11px;text-transform:uppercase;letter-spacing:0.03em}
.note{margin:0;font-size:12.5px;color:#333333}
.po-meta{margin:0 0 8px 0;font-size:12.5px;color:#222222}
@media print{
  body{padding:0}
  .page{max-width:none}
}
</style></head><body>
<div class="page">
  <div class="doc-header">
    <div>
      <div class="eyebrow">AI Invoice Auditor · Formal Audit Statement</div>
      <h1>Invoice Audit Report</h1>
      <div class="doc-meta">Invoice ID: {{ r.invoice_id }} &nbsp;|&nbsp; Report v{{ r.version }} &nbsp;|&nbsp; Review Cycle {{ r.review_cycle }} &nbsp;|&nbsp; Generated {{ r.generated_at }}</div>
    </div>
    <div class="status-col">
      {% if view == 'document' and invoice_status %}
        <div class="status-label">Current Invoice Status</div>
        <span class="badge status-{{ invoice_status }}">{{ status_label }}</span>
        <div class="rec-note">System recommendation: {{ r.recommendation | replace('_', ' ') | title }}</div>
      {% else %}
        <div class="status-label">System Recommendation</div>
        <span class="badge {{ r.recommendation }}">{{ r.recommendation | upper }}</span>
      {% endif %}
    </div>
  </div>

  <div class="facts">
    <div>
      <div class="fact-label">Invoice Number</div>
      <div class="fact-value">{{ h.invoice_no or '—' }}</div>
      <div class="fact-sub">Date: {{ h.invoice_date or '—' }}</div>
    </div>
    <div>
      <div class="fact-label">Vendor</div>
      <div class="fact-value">{{ h.vendor_name or '—' }}</div>
      <div class="fact-sub">ID: {{ h.vendor_id or '—' }}</div>
    </div>
    <div>
      <div class="fact-label">Purchase Order</div>
      <div class="fact-value">{{ h.po_number or '—' }}</div>
      <div class="fact-sub">Currency: {{ h.currency or '—' }}</div>
    </div>
    <div>
      <div class="fact-label">Total Amount</div>
      <div class="fact-value">{{ h.currency or '' }} {{ h.total_amount if h.total_amount is not none else '—' }}</div>
      <div class="fact-sub">Subtotal {{ h.subtotal if h.subtotal is not none else '—' }} &middot; Tax {{ h.tax_amount if h.tax_amount is not none else '—' }}</div>
    </div>
  </div>

  <div class="section">
    <div class="section-title"><h2>Executive Summary</h2></div>
    <p class="summary-text">{{ r.summary }}</p>
    {% if r.reasons %}
    <ul class="reasons">{% for reason in r.reasons %}<li>{{ reason }}</li>{% endfor %}</ul>
    {% endif %}
  </div>

  <div class="section">
    <div class="section-title"><h2>Invoice &amp; Processing Details</h2></div>
    <div class="details-grid">
      <table class="dl-table">
        <tr><th>Invoice No</th><td>{{ h.invoice_no or '—' }}</td></tr>
        <tr><th>Invoice Date</th><td>{{ h.invoice_date or '—' }}</td></tr>
        {% if h.due_date %}<tr><th>Due Date</th><td>{{ h.due_date }}</td></tr>{% endif %}
        <tr><th>Vendor</th><td>{{ h.vendor_name or '—' }} ({{ h.vendor_id or '—' }})</td></tr>
        <tr><th>Purchase Order</th><td>{{ h.po_number or '—' }}</td></tr>
        <tr><th>Subtotal / Tax / Total</th><td>{{ h.subtotal }} / {{ h.tax_amount }} / {{ h.total_amount }} {{ h.currency or '' }}</td></tr>
      </table>
      <table class="dl-table">
        <tr><th>Currency</th><td>{{ h.currency or '—' }}</td></tr>
        <tr><th>Source Language</th><td>{{ source_language_label }}</td></tr>
        <tr><th>Extraction Method</th><td>{{ x.extraction_method or '—' }}{% if x.ocr_confidence %} (OCR {{ x.ocr_confidence }}){% endif %}</td></tr>
        {% if x.translation_confidence is defined %}
        <tr><th>Translation Confidence</th><td>{{ x.translation_confidence if x.translation_confidence is not none else 'not translated' }}</td></tr>
        {% endif %}
      </table>
    </div>
  </div>

  <div class="section">
    <div class="section-title">
      <h2>Invoice Line Items</h2>
      <span class="section-count">{{ r.invoice.line_items | length }} item(s)</span>
    </div>
    <table class="data">
      <thead><tr><th>#</th><th>Item Code</th><th>Description</th><th class="num">Qty</th><th class="num">Unit Price</th><th class="num">Total</th></tr></thead>
      <tbody>
      {% for li in r.invoice.line_items %}
      <tr><td>{{ li.line_no }}</td><td>{{ li.item_code }}</td><td>{{ li.description }}</td><td class="num">{{ li.qty }}</td><td class="num">{{ li.unit_price }}</td><td class="num">{{ li.total }}</td></tr>
      {% endfor %}
      </tbody>
    </table>
  </div>

  <div class="section">
    <div class="section-title">
      <h2>Validation Discrepancies</h2>
      {% if r.discrepancy_summary %}<span class="section-count">{{ r.discrepancy_summary.total }} finding(s)</span>{% endif %}
    </div>
    {% if r.discrepancies %}
    <table class="data">
      <thead><tr><th>Action</th><th>Source</th><th>Check</th><th>Line</th><th>Invoice Value</th><th>ERP / Expected</th><th class="num">Deviation %</th><th>Details</th></tr></thead>
      <tbody>
      {% for d in r.discrepancies %}
      <tr class="{{ d.action }}-row"><td><span class="action-label">{{ d.action }}</span></td><td>{{ d.source }}</td><td>{{ d.check_code }}</td><td>{{ d.line_no or '' }}</td><td>{{ d.invoice_value or '' }}</td><td>{{ d.erp_value or '' }}</td><td class="num">{{ d.deviation_pct or '' }}</td><td>{{ d.message }}</td></tr>
      {% endfor %}
      </tbody>
    </table>
    {% else %}
    <p class="note">No discrepancies detected. All invoice data, arithmetic, and ERP checks passed.</p>
    {% endif %}
  </div>

  <div class="section">
    <div class="section-title"><h2>ERP Purchase Order Reference</h2></div>
    {% if r.erp_snapshot.po %}
    <p class="po-meta"><strong>PO Number:</strong> {{ r.erp_snapshot.po.po_number }} &nbsp;|&nbsp; <strong>Vendor:</strong> {{ r.erp_snapshot.po.vendor_id }}{% if r.erp_snapshot.vendor %} ({{ r.erp_snapshot.vendor.vendor_name }}){% endif %}</p>
    <table class="data">
      <thead><tr><th>#</th><th>Item Code</th><th>Description</th><th class="num">Qty</th><th class="num">Unit Price</th><th>Currency</th></tr></thead>
      <tbody>
      {% for p in r.erp_snapshot.po.line_items %}
      <tr><td>{{ p.line_no }}</td><td>{{ p.item_code }}</td><td>{{ p.description }}</td><td class="num">{{ p.qty }}</td><td class="num">{{ p.unit_price }}</td><td>{{ p.currency }}</td></tr>
      {% endfor %}
      </tbody>
    </table>
    {% else %}
    <p class="note">No matching purchase order record was available from ERP for this invoice.</p>
    {% endif %}
  </div>
</div>
</body></html>
""")


def render_html(report: dict[str, Any], *, invoice_status: str | None = None, view: str = "review") -> str:
    """Render ``report`` into a self-contained HTML audit document using the Jinja2 template.

    When ``view == "document"`` and ``invoice_status`` is supplied, the header badge shows
    the current workflow status with the system recommendation as a subtitle.
    """
    status_label = _STATUS_LABELS.get(invoice_status or "", (invoice_status or "").replace("_", " ").upper())
    extraction = report.get("extraction", {}) or {}
    return _HTML.render(
        r=report,
        h=report["invoice"]["header"],
        x=extraction,
        source_language_label=format_language(extraction.get("source_language"), empty="—"),
        invoice_status=invoice_status,
        status_label=status_label,
        view=view,
    )


def _csv_safe(value: Any) -> str:
    """Neutralize spreadsheet formula injection (=, +, -, @, tab, CR) on non-numeric strings."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        # Preserve negative numbers like -12.50 while prefixing formulas like -SUM(...)
        try:
            float(text)
        except ValueError:
            return f"'{text}"
    return text


def render_csv(report: dict[str, Any], *, invoice_status: str | None = None, view: str = "review") -> str:
    """Render a structured, formula-safe CSV audit report (Part I Sec 7: PDF/HTML/CSV)."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    inv = report.get("invoice") or {}
    h = inv.get("header") or {}
    x = report.get("extraction") or {}
    disc_list = report.get("discrepancies") or []
    line_items = inv.get("line_items") or []
    reasons = [str(r).strip() for r in (report.get("reasons") or []) if r is not None and str(r).strip()]
    erp_snapshot = report.get("erp_snapshot") or {}
    erp_po = erp_snapshot.get("po") or {}
    erp_vendor = erp_snapshot.get("vendor") or {}

    severity_by_action = {"reject": "critical", "manual_review": "major", "flag": "minor", "info": "info"}
    disc_summary = report.get("discrepancy_summary")
    if isinstance(disc_summary, dict):
        disc_counts: dict[str, int] = {
            k: int(v) for k, v in disc_summary.items() if k != "total" and isinstance(v, (int, float))
        }
    else:
        disc_counts = dict(Counter(str(d.get("action") or "") for d in disc_list if d.get("action")))

    missing_fields: list[str] = []
    for d in disc_list:
        if str(d.get("check_code") or "").startswith("missing_"):
            field_name = str(d.get("field_name") or "").strip()
            line_no = d.get("line_no")
            if field_name:
                label = f"line {line_no}: {field_name}" if line_no not in (None, "") else field_name
            else:
                label = str(d.get("message") or d.get("check_code") or "").strip()
            if label and label not in missing_fields:
                missing_fields.append(label)

    if "translation_confidence" in x:
        translation_conf_display: Any = (
            x["translation_confidence"] if x["translation_confidence"] is not None else "not translated"
        )
    else:
        translation_conf_display = ""

    # Section 1: Audit Summary
    writer.writerow(["SECTION", "FIELD", "VALUE"])
    summary_rows = [
        ("invoice_id", report.get("invoice_id")),
        ("report_version", report.get("version")),
        ("review_cycle", report.get("review_cycle")),
        ("generated_at", report.get("generated_at")),
        ("view", view),
        ("invoice_status", invoice_status or ""),
        ("recommendation", report.get("recommendation")),
        ("recommendation_reasons", "; ".join(reasons)),
        ("invoice_no", h.get("invoice_no")),
        ("invoice_date", h.get("invoice_date")),
        ("due_date", h.get("due_date")),
        ("vendor_name", h.get("vendor_name")),
        ("vendor_id", h.get("vendor_id")),
        ("po_number", h.get("po_number")),
        ("currency", h.get("currency")),
        ("subtotal", h.get("subtotal")),
        ("tax_amount", h.get("tax_amount")),
        ("total_amount", h.get("total_amount")),
        ("source_language", format_language(x.get("source_language"), empty="")),
        ("extraction_method", x.get("extraction_method")),
        ("ocr_confidence", x.get("ocr_confidence")),
        ("translation_confidence", translation_conf_display),
        ("discrepancy_count", len(disc_list)),
        ("discrepancies_reject", disc_counts.get("reject", 0)),
        ("discrepancies_manual_review", disc_counts.get("manual_review", 0)),
        ("discrepancies_flag", disc_counts.get("flag", 0)),
        ("discrepancies_info", disc_counts.get("info", 0)),
        ("missing_fields", "; ".join(missing_fields)),
        ("summary", report.get("summary")),
    ]
    for field, val in summary_rows:
        writer.writerow(["SUMMARY", field, _csv_safe(val)])

    # Section 2: Invoice Line Items
    writer.writerow([])
    writer.writerow(["SECTION", "LINE_NO", "ITEM_CODE", "DESCRIPTION", "QTY", "UNIT_PRICE", "TOTAL"])
    for li in line_items:
        writer.writerow([
            "LINE_ITEM",
            _csv_safe(li.get("line_no")),
            _csv_safe(li.get("item_code")),
            _csv_safe(li.get("description")),
            _csv_safe(li.get("qty")),
            _csv_safe(li.get("unit_price")),
            _csv_safe(li.get("total")),
        ])

    # Section 3: Validation Discrepancies
    writer.writerow([])
    writer.writerow([
        "SECTION", "ACTION", "SOURCE", "CHECK_CODE", "LINE_NO",
        "INVOICE_VALUE", "ERP_VALUE", "DEVIATION_PCT", "TOLERANCE_PCT",
        "FIELD_NAME", "SEVERITY", "DETAILS",
    ])
    for d in disc_list:
        action_val = str(d.get("action") or "")
        severity_val = d.get("severity") or severity_by_action.get(action_val, "")
        writer.writerow([
            "DISCREPANCY",
            _csv_safe(d.get("action")),
            _csv_safe(d.get("source")),
            _csv_safe(d.get("check_code")),
            _csv_safe(d.get("line_no")),
            _csv_safe(d.get("invoice_value")),
            _csv_safe(d.get("erp_value")),
            _csv_safe(d.get("deviation_pct")),
            _csv_safe(d.get("tolerance_pct")),
            _csv_safe(d.get("field_name")),
            _csv_safe(severity_val),
            _csv_safe(d.get("message")),
        ])

    # Section 4: ERP Purchase Order Reference
    writer.writerow([])
    writer.writerow(["SECTION", "FIELD", "VALUE"])
    if erp_po:
        erp_meta_rows = [
            ("po_number", erp_po.get("po_number")),
            ("vendor_id", erp_po.get("vendor_id")),
            ("vendor_name", erp_vendor.get("vendor_name")),
            ("vendor_country", erp_vendor.get("country")),
            ("vendor_currency", erp_vendor.get("currency")),
        ]
        for field, val in erp_meta_rows:
            writer.writerow(["ERP_PO", field, _csv_safe(val)])
        writer.writerow([])
        writer.writerow(["SECTION", "LINE_NO", "ITEM_CODE", "DESCRIPTION", "QTY", "UNIT_PRICE", "CURRENCY"])
        for p in erp_po.get("line_items") or []:
            writer.writerow([
                "ERP_PO_LINE",
                _csv_safe(p.get("line_no")),
                _csv_safe(p.get("item_code")),
                _csv_safe(p.get("description")),
                _csv_safe(p.get("qty")),
                _csv_safe(p.get("unit_price")),
                _csv_safe(p.get("currency")),
            ])
    else:
        writer.writerow(["ERP_PO", "status", "No matching purchase order record was available from ERP for this invoice."])

    return buf.getvalue()


def _atomic_write(path: Path, data: str) -> None:
    """Temp file + rename: a crash never leaves half a report."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_report_files(reports_dir: Path, invoice_id: str, version: int,
                       report: dict[str, Any], html: str) -> tuple[str, str]:
    """Atomically write ``v<version>.json`` and ``v<version>.html`` for ``invoice_id`` and return paths."""
    base = reports_dir / invoice_id
    json_path, html_path = base / f"v{version}.json", base / f"v{version}.html"
    _atomic_write(json_path, json.dumps(report, indent=2, ensure_ascii=False, default=str))
    _atomic_write(html_path, html)
    return str(json_path), str(html_path)
