"""Zero-dependency monochrome print-ready PDF generator for invoice audit reports.

Produces standard PDF 1.4 using Helvetica / Helvetica-Bold with WinAnsiEncoding
(full Western European character support: accents, umlauts, EUR sign, etc.),
automatic multi-page pagination, repeating table headers, and page footers.
"""
from __future__ import annotations

from typing import Any

from core_agents.language import format_language

PAGE_W = 595.28   # A4 width (pt)
PAGE_H = 841.89   # A4 height (pt)
MARGIN_X = 42.0
MARGIN_TOP = 42.0
MARGIN_BOTTOM = 44.0
CONTENT_W = PAGE_W - 2 * MARGIN_X

_STATUS_LABELS: dict[str, str] = {
    "extracted": "EXTRACTED",
    "awaiting_review": "AWAITING REVIEW",
    "approved": "APPROVED",
    "rejected": "REJECTED",
    "auto_rejected": "AUTO REJECTED",
    "validation_error": "VALIDATION ERROR",
    "failed": "FAILED",
}

_NARROW = set("ilIjtfr.,:;!|'\" ")
_WIDE = set("MWmw@%#&")


def _clean_text(value: Any) -> str:
    """Convert ``value`` to a single-line string and normalize Unicode dashes to ASCII."""
    if value is None:
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    # Normalize common typographic punctuation that may fall outside cp1252
    return text.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")


def _pdf_escape(text: str) -> str:
    """Encode cleaned text as WinAnsi (cp1252) and escape PDF literal string delimiters."""
    raw = _clean_text(text).encode("cp1252", errors="replace").decode("latin1")
    return raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _char_width_em(ch: str, bold: bool) -> float:
    """Estimate character advance width in em units for Helvetica or Helvetica-Bold."""
    scale = 1.05 if bold else 1.0
    if ch in _NARROW:
        return 0.29 * scale
    if ch in _WIDE:
        return 0.86 * scale
    if ch.isupper():
        return 0.67 * scale
    if ch.isdigit():
        return 0.56 * scale
    return 0.52 * scale


def _measure(text: str, size: float, bold: bool = False) -> float:
    """Estimate the rendered width of ``text`` in PDF points at ``size`` and font weight."""
    return sum(_char_width_em(c, bold) for c in _clean_text(text)) * size


def _wrap(text: str, max_width: float, size: float, bold: bool = False) -> list[str]:
    """Word-wrap ``text`` to fit within ``max_width`` points, hard-splitting overlong tokens."""
    s = _clean_text(text).strip()
    if not s:
        return [""]
    words = s.split(" ")
    lines: list[str] = []
    cur = ""
    for word in words:
        candidate = word if not cur else f"{cur} {word}"
        if _measure(candidate, size, bold) <= max_width:
            cur = candidate
            continue
        if cur:
            lines.append(cur)
            cur = ""
        # Hard-split an overlong token (e.g. UUID or long SKU/URL)
        if _measure(word, size, bold) > max_width:
            chunk = ""
            for ch in word:
                if chunk and _measure(chunk + ch, size, bold) > max_width:
                    lines.append(chunk)
                    chunk = ch
                else:
                    chunk += ch
            cur = chunk
        else:
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


class _PdfBuilder:
    """Low-level PDF 1.4 layout engine tracking A4 pages, cursor ``y``, and drawing operators."""

    def __init__(self) -> None:
        """Initialize the document with an initial blank A4 page."""
        self.pages: list[list[str]] = []
        self.y: float = PAGE_H - MARGIN_TOP
        self.new_page()

    def new_page(self) -> None:
        """Append a fresh page operator buffer and reset the vertical cursor to the top margin."""
        self.pages.append([])
        self.y = PAGE_H - MARGIN_TOP

    @property
    def _ops(self) -> list[str]:
        """Return the PDF content-stream operator list for the active page."""
        return self.pages[-1]

    def ensure_space(self, needed: float) -> bool:
        """Break to a new page if fewer than ``needed`` points remain above ``MARGIN_BOTTOM``.

        Returns ``True`` when a page break occurred and ``False`` otherwise.
        """
        if self.y - needed < MARGIN_BOTTOM:
            self.new_page()
            return True
        return False

    def text(self, x: float, y: float, s: str, *, size: float = 9.5, bold: bool = False,
             gray: float = 0.07, align: str = "left") -> None:
        """Draw a single text string at ``(x, y)`` with left, right, or center alignment."""
        font = "/F2" if bold else "/F1"
        tx = x
        if align == "right":
            tx = x - _measure(s, size, bold)
        elif align == "center":
            tx = x - _measure(s, size, bold) / 2.0
        self._ops.append(f"{gray:.2f} g BT {font} {size:.2f} Tf 1 0 0 1 {tx:.2f} {y:.2f} Tm ({_pdf_escape(s)}) Tj ET")

    def line(self, x1: float, y1: float, x2: float, y2: float, *, width: float = 0.6, gray: float = 0.1) -> None:
        """Stroke a grayscale line segment from ``(x1, y1)`` to ``(x2, y2)``."""
        self._ops.append(f"{gray:.2f} G {width:.2f} w {x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S")

    def rect(self, x: float, y: float, w: float, h: float, *, fill_gray: float | None = None,
             stroke_gray: float | None = None, stroke_width: float = 0.8) -> None:
        """Draw a grayscale rectangle using fill (``f``), stroke (``S``), or both (``B``)."""
        parts: list[str] = []
        if fill_gray is not None:
            parts.append(f"{fill_gray:.2f} g")
        if stroke_gray is not None:
            parts.append(f"{stroke_gray:.2f} G {stroke_width:.2f} w")
        op = "B" if (fill_gray is not None and stroke_gray is not None) else ("f" if fill_gray is not None else "S")
        parts.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re {op}")
        self._ops.append(" ".join(parts))

    def section_heading(self, title: str, right_note: str = "") -> None:
        """Render an uppercase section heading with an optional right note and divider rule."""
        self.ensure_space(36)
        self.y -= 6
        self.text(MARGIN_X, self.y, title.upper(), size=9.5, bold=True, gray=0.0)
        if right_note:
            self.text(PAGE_W - MARGIN_X, self.y, right_note, size=8.5, bold=False, gray=0.32, align="right")
        self.y -= 5
        self.line(MARGIN_X, self.y, PAGE_W - MARGIN_X, self.y, width=1.0, gray=0.1)
        self.y -= 13

    def draw_table(self, headers: list[str], rows: list[list[str]], col_widths: list[float],
                   aligns: list[str], *, font_size: float = 8.2) -> None:
        """Draw a paginated table with wrapped cells, row rules, and repeating headers."""
        line_h = font_size + 3.2
        pad_x = 4.0
        pad_y = 4.5

        def _header_row() -> None:
            """Draw the shaded table header bar and advance ``self.y``."""
            h_h = line_h + 2 * pad_y
            self.rect(MARGIN_X, self.y - h_h, CONTENT_W, h_h, fill_gray=0.96)
            self.line(MARGIN_X, self.y, PAGE_W - MARGIN_X, self.y, width=0.8, gray=0.1)
            self.line(MARGIN_X, self.y - h_h, PAGE_W - MARGIN_X, self.y - h_h, width=1.0, gray=0.1)
            cx = MARGIN_X
            for title, w, align in zip(headers, col_widths, aligns, strict=True):
                tx = cx + w - pad_x if align == "right" else cx + pad_x
                self.text(tx, self.y - pad_y - font_size + 1.5, title.upper(),
                          size=font_size - 0.5, bold=True, gray=0.07, align=align)
                cx += w
            self.y -= h_h

        self.ensure_space(40)
        _header_row()

        for row_idx, row in enumerate(rows):
            wrapped_cols = [
                _wrap(cell, max(w - 2 * pad_x, 12.0), font_size, bold=(row_idx >= 0 and col_idx == 0 and False))
                for col_idx, (cell, w) in enumerate(zip(row, col_widths, strict=True))
            ]
            max_lines = max(len(c) for c in wrapped_cols)
            row_h = max_lines * line_h + 2 * pad_y
            if self.ensure_space(row_h + 4):
                _header_row()
            cx = MARGIN_X
            for col_lines, w, align in zip(wrapped_cols, col_widths, aligns, strict=True):
                tx = cx + w - pad_x if align == "right" else cx + pad_x
                cy = self.y - pad_y - font_size + 1.5
                for ln in col_lines:
                    self.text(tx, cy, ln, size=font_size, bold=False, gray=0.08, align=align)
                    cy -= line_h
                cx += w
            self.y -= row_h
            is_last = row_idx == len(rows) - 1
            self.line(MARGIN_X, self.y, PAGE_W - MARGIN_X, self.y,
                      width=0.9 if is_last else 0.4, gray=0.1 if is_last else 0.82)
        self.y -= 10

    def to_bytes(self) -> bytes:
        """Append page footers, assemble PDF 1.4 objects and xref table, and return raw bytes."""
        total = len(self.pages)
        # Stamp footer divider and "Page X of Y" onto every page before serializing streams.
        for idx, ops in enumerate(self.pages, start=1):
            ops.append(f"0.75 G 0.50 w {MARGIN_X:.2f} 28.00 m {PAGE_W - MARGIN_X:.2f} 28.00 l S")
            ops.append(f"0.40 g BT /F1 8.00 Tf 1 0 0 1 {MARGIN_X:.2f} 17.00 Tm (AI Invoice Auditor - Audit Report) Tj ET")
            footer_r = f"Page {idx} of {total}"
            rx = PAGE_W - MARGIN_X - _measure(footer_r, 8.0)
            ops.append(f"0.40 g BT /F1 8.00 Tf 1 0 0 1 {rx:.2f} 17.00 Tm ({_pdf_escape(footer_r)}) Tj ET")

        # Object numbers: 1=Catalog, 2=Pages, 3=Helvetica, 4=Helvetica-Bold, then (Page, Content) pairs
        objects: list[bytes] = []
        page_refs: list[str] = []
        first_page_obj = 5
        for idx in range(total):
            page_refs.append(f"{first_page_obj + idx * 2} 0 R")

        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        objects.append(f"<< /Type /Pages /Kids [{' '.join(page_refs)}] /Count {total} >>".encode("ascii"))
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")

        for idx, ops in enumerate(self.pages):
            content_obj_num = first_page_obj + idx * 2 + 1
            stream_bytes = ("\n".join(ops) + "\n").encode("latin1")
            page_dict = (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W:.2f} {PAGE_H:.2f}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
                f"/Contents {content_obj_num} 0 R >>"
            ).encode("ascii")
            stream_obj = (
                f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
                + stream_bytes
                + b"endstream"
            )
            objects.append(page_dict)
            objects.append(stream_obj)

        # Write binary PDF header, numbered indirect objects, byte-offset xref table, and trailer.
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for obj_num, body in enumerate(objects, start=1):
            offsets.append(len(out))
            out.extend(f"{obj_num} 0 obj\n".encode("ascii"))
            out.extend(body)
            out.extend(b"\nendobj\n")

        xref_pos = len(out)
        out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        out.extend(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return bytes(out)


def render_pdf(report: dict[str, Any], *, invoice_status: str | None = None, view: str = "review") -> bytes:
    """Render a clean black-and-white print-ready PDF audit report."""
    pdf = _PdfBuilder()
    h = report.get("invoice", {}).get("header", {})
    x = report.get("extraction", {})

    # ---- Document Header ----
    top_y = pdf.y
    pdf.text(MARGIN_X, top_y, "AI INVOICE AUDITOR - FORMAL AUDIT STATEMENT", size=7.5, bold=True, gray=0.35)
    pdf.text(MARGIN_X, top_y - 18, "Invoice Audit Report", size=16.5, bold=True, gray=0.0)
    meta_line = (
        f"Invoice ID: {report.get('invoice_id', '')}  |  Report v{report.get('version', '')}  |  "
        f"Review Cycle {report.get('review_cycle', 0)}"
    )
    pdf.text(MARGIN_X, top_y - 32, meta_line, size=8.0, gray=0.3)
    if report.get("generated_at"):
        pdf.text(MARGIN_X, top_y - 43, f"Generated: {report['generated_at']}", size=8.0, gray=0.3)

    # Right-aligned status / recommendation box
    rec_raw = str(report.get("recommendation") or "")
    if view == "document" and invoice_status:
        badge_caption = "CURRENT INVOICE STATUS"
        badge_text = _STATUS_LABELS.get(invoice_status, invoice_status.replace("_", " ").upper())
        sub_note = f"System recommendation: {rec_raw.replace('_', ' ').title()}"
    else:
        badge_caption = "SYSTEM RECOMMENDATION"
        badge_text = rec_raw.upper()
        sub_note = ""

    pdf.text(PAGE_W - MARGIN_X, top_y, badge_caption, size=7.5, bold=True, gray=0.35, align="right")
    box_w = max(_measure(badge_text, 9.5, bold=True) + 22.0, 108.0)
    box_h = 20.0
    box_x = PAGE_W - MARGIN_X - box_w
    box_y = top_y - 26.0
    pdf.rect(box_x, box_y, box_w, box_h, fill_gray=1.0, stroke_gray=0.07, stroke_width=1.2)
    pdf.text(box_x + box_w / 2.0, box_y + 6.5, badge_text, size=9.5, bold=True, gray=0.0, align="center")
    if sub_note:
        pdf.text(PAGE_W - MARGIN_X, box_y - 12.0, sub_note, size=7.8, gray=0.3, align="right")

    pdf.y = top_y - 54.0
    pdf.line(MARGIN_X, pdf.y, PAGE_W - MARGIN_X, pdf.y, width=1.6, gray=0.07)
    pdf.y -= 16.0

    # ---- Key Facts Strip (4 columns) ----
    col_w = CONTENT_W / 4.0
    facts = [
        ("INVOICE NUMBER", str(h.get("invoice_no") or "-"), f"Date: {h.get('invoice_date') or '-'}"),
        ("VENDOR", str(h.get("vendor_name") or "-"), f"ID: {h.get('vendor_id') or '-'}"),
        ("PURCHASE ORDER", str(h.get("po_number") or "-"), f"Currency: {h.get('currency') or '-'}"),
        (
            "TOTAL AMOUNT",
            f"{h.get('currency') or ''} {h['total_amount'] if h.get('total_amount') is not None else '-'}".strip(),
            f"Sub {h.get('subtotal', '-')} / Tax {h.get('tax_amount', '-')}",
        ),
    ]
    row_top = pdf.y
    max_bottom = row_top - 34.0
    for idx, (lbl, val, sub) in enumerate(facts):
        fx = MARGIN_X + idx * col_w
        pdf.text(fx, row_top, lbl, size=7.2, bold=True, gray=0.35)
        val_lines = _wrap(val, col_w - 10, 10.0, bold=True)[:2]
        cy = row_top - 13.0
        for vl in val_lines:
            pdf.text(fx, cy, vl, size=10.0, bold=True, gray=0.0)
            cy -= 12.0
        pdf.text(fx, cy - 1.0, sub[:36], size=7.8, gray=0.32)
        max_bottom = min(max_bottom, cy - 12.0)

    pdf.y = max_bottom
    pdf.line(MARGIN_X, pdf.y, PAGE_W - MARGIN_X, pdf.y, width=0.6, gray=0.72)
    pdf.y -= 12.0

    # ---- Executive Summary ----
    pdf.section_heading("Executive Summary")
    for ln in _wrap(report.get("summary") or "", CONTENT_W, 9.2):
        pdf.ensure_space(14)
        pdf.text(MARGIN_X, pdf.y, ln, size=9.2, gray=0.08)
        pdf.y -= 13.0
    if report.get("reasons"):
        pdf.y -= 3.0
        for reason in report["reasons"]:
            r_lines = _wrap(reason, CONTENT_W - 14.0, 8.8)
            for i, rl in enumerate(r_lines):
                pdf.ensure_space(13)
                prefix = "- " if i == 0 else "  "
                pdf.text(MARGIN_X + 6.0, pdf.y, f"{prefix}{rl}", size=8.8, gray=0.15)
                pdf.y -= 12.0
    pdf.y -= 6.0

    # ---- Invoice & Processing Details (2 columns) ----
    pdf.section_heading("Invoice & Processing Details")
    left_kv = [
        ("Invoice No", str(h.get("invoice_no") or "-")),
        ("Invoice Date", str(h.get("invoice_date") or "-")),
        *([] if not h.get("due_date") else [("Due Date", str(h["due_date"]))]),
        ("Vendor", f"{h.get('vendor_name') or '-'} ({h.get('vendor_id') or '-'})"),
        ("Purchase Order", str(h.get("po_number") or "-")),
        ("Subtotal / Tax / Total", f"{h.get('subtotal')} / {h.get('tax_amount')} / {h.get('total_amount')} {h.get('currency') or ''}".strip()),
    ]
    ext_method = str(x.get("extraction_method") or "-")
    if x.get("ocr_confidence"):
        ext_method += f" (OCR {x['ocr_confidence']})"
    right_kv = [
        ("Currency", str(h.get("currency") or "-")),
        ("Source Language", format_language(x.get("source_language"), empty="-")),
        ("Extraction Method", ext_method),
    ]
    if "translation_confidence" in x:
        tc = x["translation_confidence"]
        right_kv.append(("Translation Confidence", str(tc) if tc is not None else "not translated"))

    half_w = (CONTENT_W - 22.0) / 2.0
    max_rows = max(len(left_kv), len(right_kv))
    pdf.ensure_space(max_rows * 15.0 + 8.0)
    for r_i in range(max_rows):
        if r_i < len(left_kv):
            k, v = left_kv[r_i]
            pdf.text(MARGIN_X, pdf.y, k, size=8.3, bold=True, gray=0.33)
            pdf.text(MARGIN_X + half_w, pdf.y, v[:42], size=8.3, gray=0.07, align="right")
            pdf.line(MARGIN_X, pdf.y - 4.0, MARGIN_X + half_w, pdf.y - 4.0, width=0.4, gray=0.86)
        if r_i < len(right_kv):
            k, v = right_kv[r_i]
            rx = MARGIN_X + half_w + 22.0
            pdf.text(rx, pdf.y, k, size=8.3, bold=True, gray=0.33)
            pdf.text(rx + half_w, pdf.y, v[:42], size=8.3, gray=0.07, align="right")
            pdf.line(rx, pdf.y - 4.0, rx + half_w, pdf.y - 4.0, width=0.4, gray=0.86)
        pdf.y -= 15.0
    pdf.y -= 6.0

    # ---- Invoice Line Items ----
    line_items = report.get("invoice", {}).get("line_items") or []
    pdf.section_heading("Invoice Line Items", f"{len(line_items)} item(s)")
    if line_items:
        pdf.draw_table(
            ["#", "Item Code", "Description", "Qty", "Unit Price", "Total"],
            [
                [
                    str(li.get("line_no", "")),
                    str(li.get("item_code") or ""),
                    str(li.get("description") or ""),
                    str(li.get("qty") if li.get("qty") is not None else ""),
                    str(li.get("unit_price") if li.get("unit_price") is not None else ""),
                    str(li.get("total") if li.get("total") is not None else ""),
                ]
                for li in line_items
            ],
            [24.0, 68.0, 223.28, 52.0, 70.0, 70.0],
            ["left", "left", "left", "right", "right", "right"],
        )
    else:
        pdf.text(MARGIN_X, pdf.y, "No line items extracted.", size=8.8, gray=0.3)
        pdf.y -= 16.0

    # ---- Validation Discrepancies ----
    discs = report.get("discrepancies") or []
    disc_note = ""
    if report.get("discrepancy_summary"):
        disc_note = f"{report['discrepancy_summary'].get('total', len(discs))} finding(s)"
    pdf.section_heading("Validation Discrepancies", disc_note)
    if discs:
        pdf.draw_table(
            ["Action", "Src", "Check", "Ln", "Invoice", "ERP / Exp.", "Dev %", "Details"],
            [
                [
                    str(d.get("action") or "").upper(),
                    str(d.get("source") or ""),
                    str(d.get("check_code") or ""),
                    str(d.get("line_no") or ""),
                    str(d.get("invoice_value") or ""),
                    str(d.get("erp_value") or ""),
                    str(d.get("deviation_pct") or ""),
                    str(d.get("message") or ""),
                ]
                for d in discs
            ],
            [56.0, 28.0, 74.0, 22.0, 56.0, 56.0, 38.0, 177.28],
            ["left", "left", "left", "left", "left", "left", "right", "left"],
            font_size=7.6,
        )
    else:
        pdf.text(MARGIN_X, pdf.y, "No discrepancies detected. All invoice data, arithmetic, and ERP checks passed.",
                 size=8.8, gray=0.2)
        pdf.y -= 16.0

    # ---- ERP Purchase Order Reference ----
    pdf.section_heading("ERP Purchase Order Reference")
    erp = report.get("erp_snapshot") or {}
    po = erp.get("po")
    vendor = erp.get("vendor")
    if po:
        v_name = f" ({vendor['vendor_name']})" if vendor and vendor.get("vendor_name") else ""
        pdf.text(MARGIN_X, pdf.y, f"PO Number: {po.get('po_number', '')}  |  Vendor: {po.get('vendor_id', '')}{v_name}",
                 size=8.8, bold=True, gray=0.12)
        pdf.y -= 14.0
        po_lines = po.get("line_items") or []
        pdf.draw_table(
            ["#", "Item Code", "Description", "Qty", "Unit Price", "Currency"],
            [
                [
                    str(p.get("line_no", "")),
                    str(p.get("item_code") or ""),
                    str(p.get("description") or ""),
                    str(p.get("qty") if p.get("qty") is not None else ""),
                    str(p.get("unit_price") if p.get("unit_price") is not None else ""),
                    str(p.get("currency") or ""),
                ]
                for p in po_lines
            ],
            [24.0, 68.0, 237.28, 52.0, 70.0, 56.0],
            ["left", "left", "left", "right", "right", "left"],
        )
    else:
        pdf.text(MARGIN_X, pdf.y, "No matching purchase order record was available from ERP for this invoice.",
                 size=8.8, gray=0.3)
        pdf.y -= 14.0

    return pdf.to_bytes()
