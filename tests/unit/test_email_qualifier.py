"""Unit tests for the fast deterministic & rules-aligned Email Qualification Gate
(core_agents/email_qualifier.py).

Covers:
  1. is_auto_submitted() header matrix (Auto-Submitted, X-Autoreply, Precedence).
  2. looks_like_invoice_text() multilingual billing matrix (EN, DE, ES, FR, IT, NL, PT)
     + false-positive rejections (empty, no monetary amount, marketing newsletter).
  3. is_likely_inline_logo() filtering for signature logos vs standalone invoice PNGs.
  4. fast_inspect_attachment() across TXT (UTF-8, UTF-16 BOM, cp1252, NUL-corrupt, empty),
     PNG (valid vs corrupt magic), DOCX (paragraph & table extraction, empty, corrupt),
     PDF (digital invoice, digital non-invoice T&Cs, scanned image-only PDF accepted
     without double-OCR, corrupt/0-page PDF), plus unsupported/empty/oversized guards.
  5. qualify_invoice_candidate() standard vs strict qualification gates.

Grouped log output: tests/unit/test_email_qualifier.log
"""
from __future__ import annotations

import io
import logging
from decimal import Decimal

import pytest
from docx import Document
from PIL import Image

from config.rules import EmailIngestionCfg, load_rules
from core_agents import email_pdf, email_qualifier
from core_agents.domain import ExtractedInvoice, InvoiceHeader, LineItem
from integrations.email_providers.schemas import (
    AttachmentDisposition,
    EmailProviderType,
    NormalizedAttachment,
    NormalizedEmail,
)
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_email_qualifier")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture qualifier unit test logs into tests/unit/test_email_qualifier.log."""
    with capture_logs_to(__file__, logger_names=("test_email_qualifier",)) as path:
        log.info("=== START: Email Qualification Gate Unit Tests ===")
        yield path
        log.info("=== END: Email Qualification Gate Unit Tests ===")


def _email(headers: dict[str, str] | None = None, subject: str = "Invoice") -> NormalizedEmail:
    """Build a minimal IMAP `NormalizedEmail` with optional header overrides and subject."""
    return NormalizedEmail(
        provider=EmailProviderType.IMAP,
        account_id="acct-1",
        source_id="acct-1:INBOX:1:1",
        sender="billing@vendor.example",
        subject=subject,
        headers=headers or {},
    )


def _att(
    filename: str,
    content: bytes,
    *,
    disposition: AttachmentDisposition = AttachmentDisposition.ATTACHMENT,
    content_id: str | None = None,
    size_bytes: int | None = None,
) -> NormalizedAttachment:
    """Build a `NormalizedAttachment` with optional disposition, Content-ID, and size override."""
    return NormalizedAttachment(
        filename=filename,
        mime_type="application/octet-stream",
        content=content,
        size_bytes=len(content) if size_bytes is None else size_bytes,
        content_disposition=disposition,
        content_id=content_id,
    )


def _make_valid_png(size: tuple[int, int] = (200, 200)) -> bytes:
    """Generate a valid solid-white RGB PNG byte payload of the requested dimensions."""
    buf = io.BytesIO()
    Image.new("RGB", size, color=(255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _make_docx_bytes(paragraphs: list[str], table_rows: list[list[str]] | None = None) -> bytes:
    """Build an in-memory `.docx` file containing `paragraphs` and an optional table."""
    doc = Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    if table_rows:
        tbl = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_i, row in enumerate(table_rows):
            for c_i, val in enumerate(row):
                tbl.cell(r_i, c_i).text = val
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_blank_pdf_bytes() -> bytes:
    """Return a minimal valid 1-page PDF 1.4 with an empty text stream simulating a scanned PDF."""
    # Minimal valid 1-page PDF with empty content stream (simulating scanned image-only PDF)
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>\nendobj\n"
        b"4 0 obj\n<< /Length 0 >>\nstream\n\nendstream\nendobj\n"
        b"xref\n0 5\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n"
        b"0000000115 00000 n \n0000000202 00000 n \n"
        b"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n252\n%%EOF\n"
    )


def test_is_auto_submitted_header_matrix():
    """Verify `is_auto_submitted` flags auto-reply/bulk headers and allows normal email headers."""
    log.info("--- [1/7] Auto-Submitted / X-Autoreply / Precedence header matrix ---")
    blocked_headers = [
        {"auto-submitted": "auto-replied"},
        {"auto-submitted": "auto-notified"},
        {"auto-submitted": "auto-generated"},
        {"auto-submitted": "auto-custom"},
        {"x-autoreply": "yes"},
        {"x-autoreply": "TRUE"},
        {"x-autoreply": "1"},
        {"precedence": "bulk"},
        {"precedence": "list"},
        {"precedence": "junk"},
        {"precedence": "auto_reply"},
    ]
    for hdrs in blocked_headers:
        assert email_qualifier.is_auto_submitted(_email(hdrs)) is True, f"Expected blocked: {hdrs}"

    allowed_headers = [
        {},
        {"auto-submitted": "no"},
        {"x-autoreply": "no"},
        {"precedence": "first-class"},
    ]
    for hdrs in allowed_headers:
        assert email_qualifier.is_auto_submitted(_email(hdrs)) is False, f"Expected allowed: {hdrs}"
    log.info("PASS [1/7]: All %d blocked and %d allowed email header patterns verified", len(blocked_headers), len(allowed_headers))


def test_looks_like_invoice_text_multilingual_matrix_and_false_positives():
    """Verify multilingual invoice signal detection across 7 languages and false-positive rejection.

    Checks EN, DE, ES, FR, IT, NL, PT, and subject+body positive cases, then verifies empty text,
    missing monetary values, marketing promos, and casual messages return expected reject reasons.
    """
    log.info("--- [2/7] Multilingual billing keyword matrix (EN/DE/ES/FR/IT/NL/PT) & false positives ---")
    positives = [
        ("EN", "Tax Invoice INV-2025-100\nPO Number: PO-1001\nTotal Amount Due: USD 1,250.00"),
        ("DE", "Rechnung RE-2025-004\nBestellnummer PO-1004\nMwSt 19%\nGesamtbetrag: EUR 1760,00"),
        ("ES", "Factura N° FAC-99\nOrden de compra PO-2001\nIVA 21%\nImporte total: € 850.00"),
        ("FR", "Facture #8821\nBon de commande PO-3002\nTVA 20%\nMontant total: 640.00 EUR"),
        ("IT", "Fattura 2025/12\nOrdine di acquisto PO-4001\nTotale dovuto: € 420.50"),
        ("NL", "Factuur 2025-77\nBTW 21%\nTotaalbedrag: EUR 310.00"),
        ("PT", "Fatura 2025-09\nSubtotal: 100.00\nTotal payable: EUR 123.00"),
        ("Subject+Body", "Amount due: $500.00\nBill To: Acme Corp"),  # paired with invoice subject
    ]
    for lang, body in positives:
        subj = "Invoice RE-99" if lang == "Subject+Body" else None
        ok, reason = email_qualifier.looks_like_invoice_text(body, subject=subj)
        assert ok is True, f"{lang} failed qualification: {reason}"

    negatives = [
        ("empty", "", None, "empty_text"),
        ("no_money", "Invoice RE-2025-001 attached for your review.", None, "no_monetary_signal"),
        ("marketing", "Summer Flash Sale! Save $50 today on all sneakers!", "Deals", "no_invoice_signals"),
        ("casual_chat", "Let's grab lunch at 12:30, budget is $20.", "Lunch?", "no_invoice_signals"),
    ]
    for label, body, subj, expected_reason in negatives:
        ok, reason = email_qualifier.looks_like_invoice_text(body, subject=subj)
        assert ok is False and reason == expected_reason, f"{label}: got ({ok}, {reason})"
    log.info("PASS [2/7]: %d multilingual positives and %d false-positive rejections verified", len(positives), len(negatives))


def test_is_likely_inline_logo_rules():
    """Verify `is_likely_inline_logo` distinguishes signature logos from standalone invoice PNGs.

    Tests small inline PNGs, large inline PNGs with Content-ID alongside other attachments,
    standalone large inline scans, regular PNG attachments, and non-PNG inline files.
    """
    log.info("--- [3/7] Inline logo vs real PNG attachment filtering ---")
    small_png = b"\x89PNG\r\n\x1a\n" + b"0" * 500
    large_png = b"\x89PNG\r\n\x1a\n" + b"0" * 60_000

    # Small inline PNG -> logo
    assert email_qualifier.is_likely_inline_logo(
        _att("sig.png", small_png, disposition=AttachmentDisposition.INLINE),
        min_inline_image_bytes=15_000,
        has_other_supported_attachments=False,
    ) is True

    # Large inline PNG with Content-ID alongside PDF attachment -> logo
    assert email_qualifier.is_likely_inline_logo(
        _att("banner.png", large_png, disposition=AttachmentDisposition.INLINE, content_id="cid1"),
        min_inline_image_bytes=15_000,
        has_other_supported_attachments=True,
    ) is True

    # Large standalone inline PNG screenshot (no other attachments) -> keep!
    assert email_qualifier.is_likely_inline_logo(
        _att("scan.png", large_png, disposition=AttachmentDisposition.INLINE, content_id="cid1"),
        min_inline_image_bytes=15_000,
        has_other_supported_attachments=False,
    ) is False

    # Regular attachment PNG (even small) -> keep!
    assert email_qualifier.is_likely_inline_logo(
        _att("receipt.png", small_png, disposition=AttachmentDisposition.ATTACHMENT),
        min_inline_image_bytes=15_000,
        has_other_supported_attachments=True,
    ) is False

    # Non-PNG inline attachment -> never filtered as inline logo
    assert email_qualifier.is_likely_inline_logo(
        _att("inv.pdf", b"%PDF-1.4", disposition=AttachmentDisposition.INLINE),
        min_inline_image_bytes=15_000,
        has_other_supported_attachments=True,
    ) is False
    log.info("PASS [3/7]: All 5 inline logo heuristics verified")


def test_fast_inspect_attachment_txt_and_png():
    """Verify `fast_inspect_attachment` handles TXT encodings/corruption and PNG header integrity."""
    log.info("--- [4/7] fast_inspect_attachment for TXT encodings & PNG integrity ---")
    inv_text = "Invoice INV-100\nPO Number: PO-1004\nTotal Amount: EUR 1760.00"

    # UTF-8, UTF-16 BOM, and cp1252 TXT
    for enc, label in [("utf-8-sig", "utf8"), ("utf-16", "utf16"), ("cp1252", "cp1252")]:
        dec = email_qualifier.fast_inspect_attachment(
            _att(f"inv_{label}.txt", inv_text.encode(enc)),
            max_file_bytes=1_000_000,
        )
        assert dec.qualified is True and dec.reason == "fast_txt_qualified", f"{label}: {dec}"

    # NUL-byte binary disguised as .txt -> corrupt
    assert email_qualifier.fast_inspect_attachment(
        _att("bad.txt", b"Invoice\x00\x00binary"),
        max_file_bytes=1_000_000,
    ).reason == "corrupt_attachment"

    # Whitespace-only .txt -> empty
    assert email_qualifier.fast_inspect_attachment(
        _att("blank.txt", b"   \n\t  "),
        max_file_bytes=1_000_000,
    ).reason == "empty_attachment"

    # Valid PNG accepted without running OCR; bad PNG rejected
    assert email_qualifier.fast_inspect_attachment(
        _att("scan.png", _make_valid_png()),
        max_file_bytes=1_000_000,
    ).reason == "fast_png_scan_accepted"
    assert email_qualifier.fast_inspect_attachment(
        _att("bad.png", b"\x89PNG\r\n\x1a\ntruncated"),
        max_file_bytes=1_000_000,
    ).reason == "corrupt_attachment"
    assert email_qualifier.fast_inspect_attachment(
        _att("fake.png", b"NOT_A_PNG"),
        max_file_bytes=1_000_000,
    ).reason == "corrupt_attachment"
    log.info("PASS [4/7]: TXT encodings and PNG integrity checks verified")


def test_fast_inspect_attachment_docx_and_pdf_and_guards():
    """Verify `fast_inspect_attachment` for DOCX, digital/scanned PDFs, and size/extension guards.

    Checks DOCX table extraction, empty/non-invoice/corrupt DOCX handling, digital invoice vs T&C
    PDFs, blank-stream scanned PDF acceptance without OCR, corrupt PDFs, and `.exe`/empty/oversized
    rejection reasons.
    """
    log.info("--- [5/7] fast_inspect_attachment for DOCX, digital/scanned PDF, and size/ext guards ---")
    # DOCX with billing info inside table
    good_docx = _make_docx_bytes(
        ["Supplier: HafenLogistik GmbH"],
        [["Invoice No", "PO Number", "Total Amount"], ["RE-2025-004", "PO-1004", "EUR 1760.00"]],
    )
    assert email_qualifier.fast_inspect_attachment(
        _att("inv.docx", good_docx), max_file_bytes=1_000_000
    ).reason == "fast_docx_qualified"

    # Empty DOCX & Non-invoice DOCX & Corrupt DOCX
    assert email_qualifier.fast_inspect_attachment(
        _att("empty.docx", _make_docx_bytes([])), max_file_bytes=1_000_000
    ).reason == "empty_attachment"
    assert email_qualifier.fast_inspect_attachment(
        _att("terms.docx", _make_docx_bytes(["General Terms and Conditions of Service."])),
        max_file_bytes=1_000_000,
    ).qualified is False
    assert email_qualifier.fast_inspect_attachment(
        _att("corrupt.docx", b"PK\x03\x04corrupted_zip"), max_file_bytes=1_000_000
    ).reason == "corrupt_attachment"

    # Digital PDF invoice vs digital non-invoice PDF vs scanned PDF vs corrupt PDF
    digital_inv_pdf = email_pdf.render_email_body_pdf(
        "Invoice INV-2025-001\nPurchase Order: PO-1004\nSubtotal: 1000.00\nTotal Due: EUR 1100.00",
        subject="Invoice INV-2025-001",
    )
    assert email_qualifier.fast_inspect_attachment(
        _att("inv.pdf", digital_inv_pdf), max_file_bytes=1_000_000
    ).reason == "fast_pdf_digital_qualified"

    digital_terms_pdf = email_pdf.render_email_body_pdf(
        "Standard Terms and Conditions. All disputes governed by local law without warranty.",
        subject="Terms & Conditions",
    )
    dec_terms = email_qualifier.fast_inspect_attachment(
        _att("terms.pdf", digital_terms_pdf), max_file_bytes=1_000_000
    )
    assert dec_terms.qualified is False and dec_terms.reason.startswith("non_invoice:")

    # Scanned PDF (< 25 chars text layer) -> accepted cleanly without double-OCR
    assert email_qualifier.fast_inspect_attachment(
        _att("scan.pdf", _make_blank_pdf_bytes()), max_file_bytes=1_000_000
    ).reason == "fast_pdf_scan_accepted"

    # Corrupt PDF
    assert email_qualifier.fast_inspect_attachment(
        _att("bad.pdf", b"%PDF-1.4 corrupted"), max_file_bytes=1_000_000
    ).reason == "corrupt_attachment"

    # Unsupported extension, empty, oversized
    assert email_qualifier.fast_inspect_attachment(
        _att("malware.exe", b"MZ\x90\x00"), max_file_bytes=1_000_000
    ).reason == "unsupported_extension:.exe"
    assert email_qualifier.fast_inspect_attachment(
        _att("zero.pdf", b""), max_file_bytes=1_000_000
    ).reason == "empty_attachment"
    assert email_qualifier.fast_inspect_attachment(
        _att("huge.pdf", b"%PDF-1.4" + b"0" * 100, size_bytes=5_000_000), max_file_bytes=1_000_000
    ).reason == "oversized_attachment"
    log.info("PASS [5/7]: DOCX, digital/scanned PDF, and all size/ext/corrupt guards verified")


def test_qualify_invoice_candidate_standard_mode():
    """Verify standard qualification passes partial HITL invoices and rejects completely blank ones."""
    log.info("--- [6/7] qualify_invoice_candidate in standard mode (HITL-aligned) ---")
    rules = load_rules()
    cfg = EmailIngestionCfg(qualification_mode="standard")

    # Partial invoice (missing vendor_id, tax, subtotal) still qualifies in standard mode for HITL review
    partial = ExtractedInvoice(
        header=InvoiceHeader(invoice_no="INV-1", vendor_name="Acme", total_amount=Decimal("100.00")),
        line_items=[],
    )
    dec_ok = email_qualifier.qualify_invoice_candidate(partial, rules=rules, cfg=cfg)
    assert dec_ok.qualified is True and dec_ok.reason == "standard_qualified"

    # Completely blank candidate fails with all 3 missing groups
    blank = ExtractedInvoice(header=InvoiceHeader(), line_items=[])
    dec_bad = email_qualifier.qualify_invoice_candidate(blank, rules=rules, cfg=cfg)
    assert dec_bad.qualified is False
    assert set(dec_bad.missing_fields) == {
        "invoice_no_or_po_number",
        "total_amount_or_line_amounts",
        "vendor_or_context",
    }
    log.info("PASS [6/7]: Standard qualification mode passes partial HITL invoices and blocks empty ones")


def test_qualify_invoice_candidate_strict_mode():
    """Verify strict qualification requires all `rules.yaml` header fields and line items."""
    log.info("--- [7/7] qualify_invoice_candidate in strict mode (rules.yaml required fields) ---")
    rules = load_rules()
    cfg = EmailIngestionCfg(qualification_mode="strict")

    complete = ExtractedInvoice(
        header=InvoiceHeader(
            invoice_no="RE-2025-004",
            invoice_date="2025-05-02",
            po_number="PO-1004",
            vendor_id="VEND-004",
            vendor_name="HafenLogistik GmbH",
            currency="EUR",
            subtotal=Decimal("1600.00"),
            tax_amount=Decimal("160.00"),
            total_amount=Decimal("1760.00"),
        ),
        line_items=[
            LineItem(
                line_no=1,
                item_code="SKU-301",
                description="Crates",
                qty=Decimal("40"),
                unit_price=Decimal("25.00"),
                total=Decimal("1000.00"),
            )
        ],
    )
    assert email_qualifier.qualify_invoice_candidate(complete, rules=rules, cfg=cfg).qualified is True

    # Missing line items and currency -> strict rejection enumerating exact missing fields
    incomplete = ExtractedInvoice(
        header=InvoiceHeader(invoice_no="RE-1", vendor_name="Acme"),
        line_items=[],
    )
    dec = email_qualifier.qualify_invoice_candidate(incomplete, rules=rules, cfg=cfg)
    assert dec.qualified is False
    assert "line_items" in dec.missing_fields
    assert "currency" in dec.missing_fields
    log.info("PASS [7/7]: Strict qualification mode enforces rules.yaml required header + line items")
