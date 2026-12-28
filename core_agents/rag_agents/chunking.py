"""Indexing agent helpers: build rich, self-contained texts to index and split
them into contextual chunks.

Two documents per invoice (spec 6.3 `source_type`):
  * invoice: structured header (number, PO, vendor, status, totals, file/email)
             + formatted line items + English text
  * report : status, recommendation, final decision + reason, summary, reasons,
             detailed discrepancies (invoice vs ERP values & deviations),
             ERP PO snapshot, and reviewer feedback/corrections
Every chunk is prefixed with a compact contextual header (including invoice no,
PO, vendor, file name, status, and source type) so chunks > 0 never lose entity
identity.
"""
from __future__ import annotations

import uuid
from typing import Any

from langchain_text_splitters import RecursiveCharacterTextSplitter

from core_agents.domain import IndexChunk, SourceType

# Fixed namespace: the same (invoice, source, chunk_no) always gets the same
# point id, so re-indexing overwrites instead of duplicating.
POINT_NAMESPACE = uuid.UUID("6f1f6a4e-6d1c-4b8e-9a39-2b2f1c0d7a11")


def point_id(invoice_id: str, source_type: SourceType, chunk_no: int) -> uuid.UUID:
    """Compute a deterministic UUIDv5 Qdrant point ID for an invoice, source type, and chunk index."""
    return uuid.uuid5(POINT_NAMESPACE, f"{invoice_id}:{source_type.value}:{chunk_no}")


def format_context_header(
    *,
    invoice_id: str,
    source_type: SourceType,
    invoice_no: str | None = None,
    po_number: str | None = None,
    vendor: str | None = None,
    vendor_id: str | None = None,
    file_name: str | None = None,
    status: str | None = None,
) -> str:
    """Compact entity/status prefix prepended to every indexed chunk."""
    parts = [f"Invoice {invoice_no or invoice_id}"]
    if po_number:
        parts.append(f"PO {po_number}")
    if vendor and vendor_id:
        parts.append(f"Vendor {vendor} ({vendor_id})")
    elif vendor:
        parts.append(f"Vendor {vendor}")
    elif vendor_id:
        parts.append(f"Vendor {vendor_id}")
    if file_name:
        parts.append(f"File {file_name}")
    parts.append(f"Status {status or 'pending'}")
    parts.append(f"Source {source_type.value}")
    return "[" + " | ".join(parts) + "]"


def _format_discrepancy(d: dict[str, Any]) -> str:
    """Format one discrepancy dict into a bullet line with action, code, values, and deviation."""
    meta: list[str] = []
    if d.get("source"):
        meta.append(str(d["source"]))
    if d.get("field_name"):
        meta.append(f"field={d['field_name']}")
    if d.get("line_no") is not None:
        meta.append(f"line={d['line_no']}")
    meta_str = f" ({', '.join(meta)})" if meta else ""

    details: list[str] = []
    inv_val, erp_val = d.get("invoice_value"), d.get("erp_value")
    if inv_val is not None or erp_val is not None:
        details.append(f"invoice={inv_val} vs erp={erp_val}")
    if d.get("deviation_pct") is not None:
        tol = f", tol {d['tolerance_pct']}%" if d.get("tolerance_pct") is not None else ""
        details.append(f"deviation={d['deviation_pct']}%{tol}")
    detail_str = f" | {'; '.join(details)}" if details else ""
    return f"- [{d.get('action')}] {d.get('check_code')}{meta_str}: {d.get('message')}{detail_str}"


def _format_erp_snapshot(erp_snapshot: dict[str, Any] | None) -> str:
    """Render ERP PO line items and SKU tax rates from a report snapshot into plain text."""
    if not isinstance(erp_snapshot, dict) or not erp_snapshot:
        return ""
    sections: list[str] = []
    po = erp_snapshot.get("po") or {}
    if isinstance(po, dict) and po.get("line_items"):
        po_lines = [
            f"  - PO Line {li.get('line_no')}: {li.get('item_code')} {li.get('description')} "
            f"qty {li.get('qty')} x {li.get('unit_price')} {li.get('currency') or ''}".strip()
            for li in po.get("line_items", [])
        ]
        sections.append(f"ERP PO {po.get('po_number')} (vendor {po.get('vendor_id')}):\n" + "\n".join(po_lines))
    skus = erp_snapshot.get("skus") or {}
    if isinstance(skus, dict) and skus:
        sku_bits = [
            f"{code} (gst {info.get('gst_rate')}%)"
            for code, info in skus.items()
            if isinstance(info, dict) and info.get("gst_rate") is not None
        ]
        if sku_bits:
            sections.append("ERP SKU tax rates: " + ", ".join(sku_bits))
    return "\n".join(sections)


def _format_feedback(feedback: list[dict[str, Any]] | None) -> str:
    """Format reviewer field corrections and comments into a newline-separated list."""
    if not feedback:
        return ""
    lines: list[str] = []
    for fb in feedback:
        reviewer = fb.get("reviewer") or "reviewer"
        action = fb.get("action") or "review"
        if fb.get("field_path"):
            lines.append(
                f"- Correction by {reviewer}: {fb['field_path']} changed from "
                f"{fb.get('original_value')} to {fb.get('corrected_value')}"
            )
        elif fb.get("comment"):
            lines.append(f"- Reviewer {reviewer} ({action}): {fb['comment']}")
    return "\n".join(lines)


def build_documents(
    *,
    invoice_id: str,
    english_text: str,
    effective: dict[str, Any],
    report: dict[str, Any] | None,
    final_decision: str | None,
    final_reason: str | None = None,
    status: str | None = None,
    file_name: str | None = None,
    email_sender: str | None = None,
    email_subject: str | None = None,
    feedback: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build indexable invoice and optional audit report documents from effective invoice state.

    Combines header metadata, email context, formatted line items, and English text into the
    invoice document, and appends a report document containing decisions, discrepancies, ERP
    snapshot, and reviewer feedback when a report is present.
    """
    h = effective.get("header", {})
    effective_status = status or final_decision or "pending"
    head_parts = [
        f"Invoice {h.get('invoice_no')}",
        f"invoice_id {invoice_id}",
        f"vendor {h.get('vendor_name')} ({h.get('vendor_id')})",
        f"PO {h.get('po_number')}",
        f"date {h.get('invoice_date')}",
        f"subtotal {h.get('subtotal')}",
        f"tax {h.get('tax_amount')}",
        f"total {h.get('total_amount')} {h.get('currency')}",
        f"status {effective_status}",
        f"final decision {final_decision or 'pending'}",
    ]
    if file_name:
        head_parts.append(f"file {file_name}")
    head = " | ".join(head_parts)
    email_bits = []
    if email_sender:
        email_bits.append(f"Email sender: {email_sender}")
    if email_subject:
        email_bits.append(f"Email subject: {email_subject}")
    email_block = ("\n" + " | ".join(email_bits)) if email_bits else ""
    lines = "\n".join(
        f"Line {li.get('line_no')}: {li.get('item_code')} {li.get('description')} "
        f"qty {li.get('qty')} x {li.get('unit_price')} = {li.get('total')}"
        for li in effective.get("line_items", [])
    )
    inv_sections = [head + email_block]
    if lines:
        inv_sections.append(lines)
    if english_text and english_text.strip():
        inv_sections.append(english_text.strip())
    docs = [{"source_type": SourceType.INVOICE, "text": "\n\n".join(inv_sections).strip()}]

    if report:
        rj = report.get("report_json") or {}
        disc = "\n".join(_format_discrepancy(d) for d in rj.get("discrepancies", []))
        erp_block = _format_erp_snapshot(rj.get("erp_snapshot"))
        fb_block = _format_feedback(feedback)
        file_part = f", file {file_name}" if file_name else ""
        vid_part = f" ({h.get('vendor_id')})" if h.get("vendor_id") else ""
        report_parts = [
            f"Audit report for invoice {h.get('invoice_no')} (invoice_id {invoice_id}{file_part}), "
            f"vendor {h.get('vendor_name')}{vid_part}, PO {h.get('po_number')}, "
            f"total {h.get('total_amount')} {h.get('currency')}.",
            f"Status: {effective_status}.",
            f"System recommendation: {rj.get('recommendation', report.get('system_recommendation'))}.",
            f"Final decision: {final_decision or 'pending'}"
            f"{' (' + final_reason + ')' if final_reason else ''}.",
            f"Summary: {report.get('summary', '')}",
            f"Reasons: {'; '.join(rj.get('reasons', []))}",
            f"Discrepancies:\n{disc or '- none'}",
        ]
        if erp_block:
            report_parts.append(erp_block)
        if fb_block:
            report_parts.append(f"Human review feedback:\n{fb_block}")
        docs.append({"source_type": SourceType.REPORT, "text": "\n".join(report_parts)})
    return docs


def chunk_documents(
    invoice_id: str,
    docs: list[dict[str, Any]],
    *,
    vendor: str | None,
    language: str | None,
    invoice_no: str | None,
    chunk_size: int,
    overlap: int,
    po_number: str | None = None,
    vendor_id: str | None = None,
    file_name: str | None = None,
    status: str | None = None,
) -> list[IndexChunk]:
    """Split invoice and report documents into overlapping chunks prefixed with entity metadata.

    Reserves space for the contextual header inside ``chunk_size``, assigns deterministic UUIDv5
    point IDs via ``point_id``, and returns ``IndexChunk`` records ready for Qdrant upsert.
    """
    out: list[IndexChunk] = []
    for doc in docs:
        source = SourceType(doc["source_type"])
        prefix = format_context_header(
            invoice_id=invoice_id,
            source_type=source,
            invoice_no=invoice_no,
            po_number=po_number,
            vendor=vendor,
            vendor_id=vendor_id,
            file_name=file_name,
            status=status,
        )
        body_limit = max(100, chunk_size - len(prefix) - 1)
        body_overlap = min(overlap, max(0, body_limit - 1))
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=body_limit,
            chunk_overlap=body_overlap,
            separators=["\n\n", "\n", ". ", " ", ""],
        )
        pieces = [p.strip() for p in splitter.split_text(doc["text"]) if p.strip()]
        for n, piece in enumerate(pieces):
            chunk_text = piece if piece.startswith(prefix) else f"{prefix}\n{piece}"
            out.append(
                IndexChunk(
                    point_id=point_id(invoice_id, source, n),
                    invoice_id=invoice_id,
                    chunk_text=chunk_text,
                    source_type=source,
                    vendor=vendor,
                    language=language,
                    chunk_no=n,
                    invoice_no=invoice_no,
                    po_number=po_number,
                    vendor_id=vendor_id,
                    file_name=file_name,
                    status=status,
                )
            )
    return out
