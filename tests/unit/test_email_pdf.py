"""Unit tests for core_agents/email_pdf.py (HTML sanitization, deterministic PDF 1.4
rendering, BLAKE3 repeatability, and lossless pdfplumber extraction round-trip).

Grouped log output: tests/unit/test_email_pdf.log
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from core_agents import email_pdf, extraction, files
from core_agents.domain import ExtractedInvoice
from tests.conftest import CLEAN_INVOICE
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_email_pdf")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module, `email_pdf`, and `extraction` logs into test_email_pdf.log."""
    with capture_logs_to(
        __file__,
        logger_names=("test_email_pdf", "core_agents.email_pdf", "core_agents.extraction"),
    ) as path:
        log.info("=== START: Email Body-to-PDF & HTML Sanitizer Unit Tests ===")
        yield path
        log.info("=== END: Email Body-to-PDF & HTML Sanitizer Unit Tests ===")


def test_html_sanitizer_strips_scripts_styles_invisible_chars_and_preserves_tables():
    """Verify `html_to_clean_text` removes unsafe markup/bidi chars while preserving invoice tables.

    Feeds HTML containing `<script>`, `<style>`, comments, zero-width/RTL override characters,
    HTML entities, and a line-item table, asserting unsafe content is stripped and rows survive.
    """
    log.info("--- [1/4] html_to_clean_text strips scripts/styles/bidi chars and preserves invoice tables ---")
    raw_html = """
    <html>
      <head>
        <title>Invoice Email</title>
        <style>body { color: red; }</style>
        <script>alert('xss'); fetch('http://169.254.169.254/latest');</script>
      </head>
      <body>
        <!-- hidden comment -->
        <h2>Tax\u200b Invoice\u202e RE-2025-004</h2>
        <p>Vendor: HafenLogistik GmbH &amp; Co.</p>
        <table>
          <tr><th>Item</th><th>Qty</th><th>Total</th></tr>
          <tr><td>SKU-301 Transport Crates</td><td>40</td><td>EUR 1,000.00</td></tr>
          <tr><td>SKU-302 Safety Vests</td><td>60</td><td>EUR 600.00</td></tr>
        </table>
        <p>Total Amount Due: EUR 1,760.00</p>
      </body>
    </html>
    """
    clean = email_pdf.html_to_clean_text(raw_html)
    log.info("  sanitized text (%d chars): %s", len(clean), clean.replace("\n", " // "))
    assert "alert" not in clean
    assert "169.254.169.254" not in clean
    assert "color: red" not in clean
    assert "hidden comment" not in clean
    assert "\u200b" not in clean and "\u202e" not in clean
    assert "Tax Invoice RE-2025-004" in clean
    assert "HafenLogistik GmbH & Co." in clean
    assert "SKU-301 Transport Crates | 40 | EUR 1,000.00" in clean
    assert "Total Amount Due: EUR 1,760.00" in clean
    log.info("PASS [1/4]: Safe HTML-to-text conversion verified")


def test_render_email_body_pdf_is_byte_deterministic_for_blake3_dedup():
    """Verify identical email inputs render byte-identical PDFs with identical BLAKE3 hashes."""
    log.info("--- [2/4] render_email_body_pdf produces byte-identical PDFs with identical BLAKE3 hash ---")
    body = (
        "Invoice No: INV-2026-501\n"
        "Purchase Order: PO-1004\n"
        "Vendor: HafenLogistik GmbH\n"
        "Subtotal: EUR 1600.00\n"
        "VAT 10%: EUR 160.00\n"
        "Total Amount Due: EUR 1760.00\n"
    )
    dt = datetime(2026, 5, 2, 9, 15, 0, tzinfo=UTC)
    pdf_a = email_pdf.render_email_body_pdf(body, sender="billing@hafen.de", subject="Invoice PO-1004", received_at=dt)
    pdf_b = email_pdf.render_email_body_pdf(body, sender="billing@hafen.de", subject="Invoice PO-1004", received_at=dt)
    pdf_c = email_pdf.render_email_body_pdf(body + "Extra line", sender="billing@hafen.de", subject="Invoice PO-1004", received_at=dt)

    assert pdf_a.startswith(b"%PDF-1.4")
    assert pdf_a == pdf_b
    assert files.blake3_bytes(pdf_a) == files.blake3_bytes(pdf_b)
    assert files.blake3_bytes(pdf_a) != files.blake3_bytes(pdf_c)
    log.info("PASS [2/4]: Deterministic PDF bytes & identical BLAKE3 digest verified")


def test_render_email_body_pdf_roundtrip_lossless_pdfplumber_extraction(tmp_path: Path):
    """Verify rendered body PDFs extract losslessly via `pdfplumber` without triggering OCR.

    Renders a German invoice body with structured `ExtractedInvoice` metadata, writes it to disk,
    and runs `extraction.extract_pdf` to verify `method == 'pdfplumber'`, `ocr_confidence is None`,
    and full retention of invoice identifiers and totals.
    """
    log.info("--- [3/4] Round-trip extraction via core_agents/extraction.extract_pdf (zero OCR) ---")
    inv = ExtractedInvoice.model_validate(CLEAN_INVOICE)
    body = (
        "HafenLogistik GmbH\n"
        "Rechnung Nr: RE-2025-004\n"
        "Bestellung: PO-1004\n"
        "SKU-301 | Transportkisten | 40 | 25.00 | 1000.00\n"
        "SKU-302 | Sicherheitswesten | 60 | 10.00 | 600.00\n"
        "Gesamtbetrag: EUR 1760.00\n"
    )
    pdf_bytes = email_pdf.render_email_body_pdf(
        body,
        sender="billing@hafenlogistik.de",
        subject="Rechnung RE-2025-004 - PO-1004",
        received_at=datetime(2025, 5, 2, 9, 15, tzinfo=UTC),
        extracted=inv,
    )
    pdf_path = tmp_path / "body_invoice.pdf"
    pdf_path.write_bytes(pdf_bytes)

    result = extraction.extract_pdf(pdf_path)
    log.info("  extracted method=%s pages=%s chars=%d", result.method, result.page_count, len(result.text))
    assert result.method == "pdfplumber"  # ZERO OCR needed!
    assert result.ocr_confidence is None
    assert "RE-2025-004" in result.text
    assert "PO-1004" in result.text
    assert "HafenLogistik GmbH" in result.text
    assert "1760.00" in result.text
    assert "SKU-301" in result.text
    log.info("PASS [3/4]: Lossless pdfplumber text round-trip verified with zero OCR")


def test_render_email_body_pdf_multipage_and_empty_guard(tmp_path: Path):
    """Verify whitespace-only bodies raise `ValueError` and long bodies paginate across pages."""
    log.info("--- [4/4] Multi-page body pagination and empty-body ValueError guard ---")
    with pytest.raises(ValueError):
        email_pdf.render_email_body_pdf("   \n\t  ")

    long_body = "\n".join(
        f"Line {i:03d} | SKU-{300 + i} | Freight Handling Unit | Qty 1 | EUR 10.00"
        for i in range(1, 140)
    )
    pdf_bytes = email_pdf.render_email_body_pdf(long_body, subject="Large Multi-Page Invoice")
    p = tmp_path / "multipage.pdf"
    p.write_bytes(pdf_bytes)
    res = extraction.extract_pdf(p)
    assert res.page_count is not None and res.page_count >= 2
    assert "Line 001" in res.text and "Line 139" in res.text
    log.info("PASS [4/4]: Multi-page body rendered (%d pages) and empty guard verified", res.page_count)
