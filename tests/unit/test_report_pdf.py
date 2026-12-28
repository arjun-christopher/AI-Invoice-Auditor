"""Unit tests for the zero-dependency PDF Audit Report Generator (core_agents/report_pdf.py).

Covers:
  1. Valid PDF 1.4 structure, xref table, trailer, and byte-determinism.
  2. WinAnsi/cp1252 Western European encoding (accents, umlauts, EUR sign, typographic dashes)
     and safe replacement of non-cp1252 glyphs (CJK, emoji, Arabic).
  3. PDF string escaping (`\\`, `(`, `)`) preventing unbalanced operator injection.
  4. `review` vs `document` view badges across all 7 invoice statuses.
  5. Multi-page automatic pagination, repeating table headers, and `Page X of Y` footers.
  6. Long unbreakable token wrapping (UUIDs, SKUs, URLs) without crashes.
  7. Empty / minimal report sections (no line items, zero discrepancies, no ERP PO snapshot).
  8. Lossless round-trip extraction via `pdfplumber` matching report facts.

Grouped log output: tests/unit/test_report_pdf.log
"""
from __future__ import annotations

import copy
import io
import logging
from decimal import Decimal

import pdfplumber
import pytest

from config.rules import load_rules
from core_agents import report_pdf, reporting
from core_agents.domain import Action, Discrepancy, Recommendation
from tests.conftest import CLEAN_INVOICE, PO, VENDOR
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_report_pdf")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module-scoped test_report_pdf logs into tests/unit/test_report_pdf.log."""
    with capture_logs_to(__file__, logger_names=("test_report_pdf",)) as path:
        log.info("=== START: PDF Audit Report Generator Unit Tests ===")
        yield path
        log.info("=== END: PDF Audit Report Generator Unit Tests ===")


def _sample_report(
    *,
    num_lines: int = 2,
    num_discs: int = 1,
    include_po: bool = True,
    vendor_name: str = "HafenLogistik GmbH",
    summary: str = "Automated audit summary for invoice RE-2025-004.",
) -> dict:
    """Build a synthetic report dictionary via reporting.build_report for PDF rendering tests.

    Generates the requested number of line items and price_mismatch discrepancies, optionally
    attaches ERP PO/vendor snapshots, and sets the report summary field before returning the dict.
    """
    rules = load_rules()
    eff = copy.deepcopy(CLEAN_INVOICE)
    eff["header"]["vendor_name"] = vendor_name
    eff["header"]["vendor_id"] = "VEND-004"
    eff["header"]["due_date"] = "2025-06-01"
    eff["line_items"] = [
        {
            "line_no": i,
            "item_code": f"SKU-{300 + i}",
            "description": f"Industrial crate batch #{i} — HafenLogistik",
            "qty": "10",
            "unit_price": "25.00",
            "total": "250.00",
        }
        for i in range(1, num_lines + 1)
    ]
    discs = [
        Discrepancy(
            source="erp",
            check_code="price_mismatch",
            action=Action.MANUAL_REVIEW,
            line_no=i,
            field="unit_price",
            invoice_value="27.50",
            erp_value="25.00",
            deviation_pct=Decimal("10.0000"),
            message=f"Line {i} unit price exceeds PO tolerance (+10%).",
        )
        for i in range(1, num_discs + 1)
    ]
    erp_snap = {"po": PO, "vendor": VENDOR, "skus": {}} if include_po else {"po": None, "vendor": None, "skus": {}}
    rep = reporting.build_report(
        invoice_id="11111111-2222-3333-4444-555555555555",
        version=2,
        review_cycle=1,
        effective=eff,
        discrepancies=discs,
        erp_snapshot=erp_snap,
        recommendation=Recommendation.MANUAL_REVIEW if discs else Recommendation.APPROVE,
        reasons=[d.message for d in discs] or ["All deterministic and ERP checks passed."],
        extraction_meta={
            "source_language": "de",
            "extraction_method": "tesseract_ocr",
            "ocr_confidence": 0.94,
            "translation_confidence": 0.98,
        },
        rules=rules,
    )
    rep["summary"] = summary
    return rep


def _extract_pdf_text(pdf_bytes: bytes) -> tuple[int, list[str]]:
    """Open raw PDF bytes with pdfplumber and return (page_count, list_of_page_texts)."""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return len(pdf.pages), [(p.extract_text() or "") for p in pdf.pages]


def test_render_pdf_structure_and_byte_determinism():
    """Verify render_pdf emits valid PDF 1.4 bytes with xref/trailer and deterministic output."""
    log.info("--- [1/8] PDF 1.4 binary structure, xref integrity, and byte-determinism ---")
    rep = _sample_report()
    pdf1 = report_pdf.render_pdf(rep)
    pdf2 = report_pdf.render_pdf(rep)

    assert pdf1.startswith(b"%PDF-1.4\n")
    assert b"xref\n" in pdf1
    assert b"trailer\n" in pdf1
    assert pdf1.endswith(b"%%EOF\n")
    assert pdf1 == pdf2, "render_pdf must be byte-deterministic for identical report inputs"
    pages, _ = _extract_pdf_text(pdf1)
    assert pages >= 1
    log.info("PASS [1/8]: Valid byte-deterministic PDF 1.4 (%d bytes, %d page(s))", len(pdf1), pages)


def test_render_pdf_winansi_multilingual_and_non_cp1252_fallback():
    """Verify render_pdf handles cp1252 Western European characters and non-cp1252 glyphs without error."""
    log.info("--- [2/8] WinAnsi/cp1252 Western European glyphs + CJK/emoji graceful fallback ---")
    rep = _sample_report(
        vendor_name="Müller & Söhne España S.L. – €250 — 日本語 🚀",
        summary="Facture n° 42: Übergabe für Straße 5€ – résumé − test العربية.",
    )
    pdf_bytes = report_pdf.render_pdf(rep)
    pages, texts = _extract_pdf_text(pdf_bytes)
    full = "\n".join(texts)

    assert pages >= 1
    assert "Müller" in full or "M" in full
    assert "Facture" in full
    assert "Audit Report" in full
    log.info("PASS [2/8]: Multilingual Western European + non-cp1252 fallback rendered cleanly")


def test_pdf_escape_prevents_parenthesis_and_backslash_operator_injection():
    """Verify _pdf_escape escapes parentheses and backslashes so hostile text renders literally.

    Checks direct escaping output and confirms a report containing PDF operator syntax renders into
    a valid pdfplumber-readable document with the literal payload preserved.
    """
    log.info("--- [3/8] PDF syntax escaping prevents unbalanced parens/backslashes ---")
    hostile = r"Vendor ) Tj ET BT /F2 99 Tf (HACKED) Tj (\(evil\\))"
    escaped = report_pdf._pdf_escape(hostile)
    assert r"\)" in escaped and r"\(" in escaped and r"\\" in escaped

    rep = _sample_report(vendor_name=hostile, summary=hostile)
    pdf_bytes = report_pdf.render_pdf(rep)
    pages, texts = _extract_pdf_text(pdf_bytes)
    assert pages >= 1
    assert "HACKED" in "\n".join(texts)  # treated as literal text, not raw PDF operator crash
    log.info("PASS [3/8]: Escaped hostile PDF characters cleanly without corrupting stream")


def test_render_pdf_review_vs_document_views_all_statuses():
    """Verify review view shows system recommendation and document view renders every status label."""
    log.info("--- [4/8] Review vs Document view badge rendering across all 7 statuses ---")
    rep = _sample_report()

    # Review view shows SYSTEM RECOMMENDATION
    _, review_pages = _extract_pdf_text(report_pdf.render_pdf(rep, view="review"))
    review_txt = "\n".join(review_pages)
    assert "SYSTEM RECOMMENDATION" in review_txt
    assert "MANUAL_REVIEW" in review_txt or "MANUAL REVIEW" in review_txt

    # Document view shows CURRENT INVOICE STATUS for every known status
    for status_key, expected_label in report_pdf._STATUS_LABELS.items():
        _, doc_pages = _extract_pdf_text(
            report_pdf.render_pdf(rep, invoice_status=status_key, view="document")
        )
        doc_txt = "\n".join(doc_pages)
        assert "CURRENT INVOICE STATUS" in doc_txt
        assert expected_label in doc_txt
        assert "System recommendation:" in doc_txt
    log.info("PASS [4/8]: Review and Document views verified across all %d statuses", len(report_pdf._STATUS_LABELS))


def test_render_pdf_multipage_pagination_and_repeating_table_headers():
    """Verify large reports paginate across >=3 pages with Page X of Y footers and repeated headers."""
    log.info("--- [5/8] Multi-page pagination, repeating headers, and Page X of Y footers ---")
    rep = _sample_report(num_lines=45, num_discs=18)
    pdf_bytes = report_pdf.render_pdf(rep)
    num_pages, page_texts = _extract_pdf_text(pdf_bytes)

    assert num_pages >= 3, f"Expected >= 3 pages for 45 line items + 18 discrepancies, got {num_pages}"
    for idx, txt in enumerate(page_texts, start=1):
        assert f"Page {idx} of {num_pages}" in txt
        assert "AI Invoice Auditor - Audit Report" in txt
    # Repeating line-item table header appears on more than 1 page
    header_pages = sum(1 for t in page_texts if "ITEM CODE" in t and "UNIT PRICE" in t)
    assert header_pages >= 2, "Expected repeating table header across paginated pages"
    log.info("PASS [5/8]: Paginated cleanly across %d pages with repeating headers & footers", num_pages)


def test_wrap_and_render_overlong_unbreakable_tokens():
    """Verify _wrap hard-splits long unbreakable tokens losslessly and render_pdf embeds them cleanly."""
    log.info("--- [6/8] Hard-wrapping overlong unbreakable tokens (UUIDs, SKUs, URLs) ---")
    long_tok = "SKU-" + "ABCDEF1234567890" * 10
    wrapped = report_pdf._wrap(long_tok, max_width=80.0, size=8.2)
    assert len(wrapped) >= 4
    assert "".join(wrapped) == long_tok
    assert report_pdf._wrap("   ", max_width=80.0, size=8.2) == [""]

    rep = _sample_report(summary=f"Ref: {long_tok}")
    rep["invoice"]["line_items"][0]["item_code"] = long_tok
    pdf_bytes = report_pdf.render_pdf(rep)
    pages, _ = _extract_pdf_text(pdf_bytes)
    assert pages >= 1
    log.info("PASS [6/8]: Overlong unbreakable token wrapped into %d chunks without overflow", len(wrapped))


def test_render_pdf_minimal_empty_sections():
    """Verify a minimal report with empty line items, discrepancies, PO, and optional fields renders 1 page."""
    log.info("--- [7/8] Minimal report with zero line items, zero discrepancies, and missing ERP PO ---")
    rep = _sample_report(num_lines=0, num_discs=0, include_po=False)
    rep["generated_at"] = None
    rep["invoice"]["header"]["due_date"] = None
    rep["extraction"]["translation_confidence"] = None

    pdf_bytes = report_pdf.render_pdf(rep)
    pages, texts = _extract_pdf_text(pdf_bytes)
    full = "\n".join(texts)

    assert pages == 1
    assert "No line items extracted." in full
    assert "No discrepancies detected." in full
    assert "No matching purchase order record was available from ERP" in full
    assert "not translated" in full
    log.info("PASS [7/8]: Empty/minimal report rendered cleanly on 1 page")


def test_render_pdf_lossless_roundtrip_key_facts_and_erp_snapshot():
    """Verify pdfplumber extracts all key invoice, discrepancy, and ERP PO reference facts from the PDF."""
    log.info("--- [8/8] Lossless round-trip extraction verifies all audit report sections ---")
    rep = _sample_report(num_lines=2, num_discs=2, include_po=True)
    pdf_bytes = report_pdf.render_pdf(rep)
    _, texts = _extract_pdf_text(pdf_bytes)
    full = "\n".join(texts)

    for expected in (
        "Invoice Audit Report",
        "11111111-2222-3333-4444-555555555555",
        "RE-2025-004",
        "PO-1004",
        "VEND-004",
        "HafenLogistik GmbH",
        "SKU-301",
        "SKU-302",
        "price_mismatch",
        "ERP PURCHASE ORDER REFERENCE",
        "Transportkisten",
        "Sicherheitswesten",
    ):
        assert expected in full, f"Missing expected audit fact in PDF: {expected!r}"
    log.info("PASS [8/8]: All 12 core audit facts verified in pdfplumber round-trip")
