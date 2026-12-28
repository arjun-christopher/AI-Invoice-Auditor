"""Unit tests for the Invoice Extraction Agent (Spec 3.2).

Tests every supported document format and fallback path using REAL generated
documents (no mocked extractors):
  1. Digital PDF extraction via pdfplumber (embedded text layer).
  2. Scanned/image-only PDF extraction -> automatic Tesseract OCR fallback.
  3. Mixed PDF (page 1 digital text + page 2 scanned image) -> pdfplumber+tesseract,
     joined with PAGE_SEPARATOR.
  4. DOCX extraction via python-docx: paragraphs + tables in document order,
     merged cells deduplicated, equal adjacent cells preserved.
  5. PNG image extraction via Pillow + Tesseract OCR with mean word confidence.
  6. Tesseract language pack discovery (ocr_languages() ordering & missing 'eng' guard).
  7. Error handling (ExtractionError) on corrupt, blank, or zero-page files.

Grouped log output: tests/unit/test_extraction.log
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

import pypdf
import pytesseract
import pytest
from docx import Document
from PIL import Image, ImageDraw

from core_agents import extraction
from core_agents.extraction import PAGE_SEPARATOR, ExtractionError
from tests.log_helper import capture_logs_to, preview

log = logging.getLogger("test_extraction")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture extraction test and agent logs into ``tests/unit/test_extraction.log``."""
    with capture_logs_to(__file__, logger_names=("test_extraction", "core_agents.extraction")) as path:
        log.info("=== START: Invoice Extraction Agent Unit Tests (PDF / DOCX / PNG / OCR) ===")
        yield path
        log.info("=== END: Invoice Extraction Agent Unit Tests (PDF / DOCX / PNG / OCR) ===")


def _make_digital_pdf(lines: list[str]) -> bytes:
    """Create a valid minimal single-page PDF 1.4 with an embedded Helvetica text layer."""
    stream_lines = ["BT", "/F1 12 Tf", "50 750 Td", "18 TL"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        prefix = "" if idx == 0 else "T* "
        stream_lines.append(f"{prefix}({escaped}) Tj")
    stream_lines.append("ET")
    stream = "\n".join(stream_lines).encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def _render_invoice_image(lines: list[str]) -> Image.Image:
    """Render lines of invoice text onto a 1100x320 white RGB image for OCR tests.

    Draws each string in 34px black text stacked vertically at 65px intervals and returns
    the Pillow ``Image`` instance.
    """
    img = Image.new("RGB", (1100, 320), "white")
    draw = ImageDraw.Draw(img)
    y = 40
    for line in lines:
        draw.text((40, y), line, fill="black", font_size=34)
        y += 65
    return img


def test_extract_digital_pdf_uses_pdfplumber(tmp_path: Path):
    """Verify digital PDFs with embedded text extract directly via ``pdfplumber``.

    Writes a generated single-page PDF to ``tmp_path`` and asserts ``extract_pdf`` returns
    ``method == "pdfplumber"``, ``page_count == 1``, ``ocr_confidence is None``, and all
    expected invoice fields.
    """
    log.info("--- [1/8] Digital PDF extraction via pdfplumber (no OCR needed) ---")
    pdf_path = tmp_path / "digital_invoice.pdf"
    pdf_path.write_bytes(
        _make_digital_pdf(
            [
                "INVOICE RE-2025-004",
                "Vendor: HafenLogistik GmbH",
                "PO Number: PO-1004",
                "SKU-301 Transport crates Qty 40 Unit Price 25.00 Total 1000.00 EUR",
                "Grand Total: 1760.00 EUR",
            ]
        )
    )

    result = extraction.extract_pdf(pdf_path)
    log.info(
        "  method=%s | pages=%s | ocr_conf=%s | chars=%d | preview=%s",
        result.method,
        result.page_count,
        result.ocr_confidence,
        len(result.text),
        preview(result.text, 120),
    )
    assert result.method == "pdfplumber"
    assert result.page_count == 1
    assert result.ocr_confidence is None
    assert "RE-2025-004" in result.text
    assert "PO-1004" in result.text
    assert "1760.00 EUR" in result.text
    log.info("PASS [1/8]: Digital PDF extracted directly with pdfplumber (zero OCR overhead)")


def test_extract_scanned_pdf_falls_back_to_tesseract_ocr(tmp_path: Path):
    """Verify image-only scanned PDFs automatically fall back to Tesseract OCR.

    Saves a rendered invoice image as a PDF without an embedded text layer and asserts
    ``extract_pdf`` uses ``tesseract`` with mean confidence above 50.0.
    """
    log.info("--- [2/8] Scanned PDF (no text layer) -> automatic Tesseract OCR fallback ---")
    img = _render_invoice_image(
        [
            "INVOICE INV-SCAN-101",
            "PO-1001 Global Logistics Ltd",
            "TOTAL 1250.00 USD",
        ]
    )
    pdf_path = tmp_path / "scanned_invoice.pdf"
    img.save(pdf_path, format="PDF", resolution=150)

    result = extraction.extract_pdf(pdf_path)
    log.info(
        "  method=%s | pages=%s | ocr_conf=%.2f | preview=%s",
        result.method,
        result.page_count,
        result.ocr_confidence or 0.0,
        preview(result.text, 120),
    )
    assert result.method == "tesseract"
    assert result.page_count == 1
    assert result.ocr_confidence is not None and result.ocr_confidence > 50.0
    assert "INVOICE" in result.text.upper()
    assert "1250" in result.text
    log.info("PASS [2/8]: Scanned PDF fell back cleanly to Tesseract OCR with confidence=%.2f", result.ocr_confidence)


def test_extract_mixed_pdf_combines_pdfplumber_and_tesseract_with_page_separator(tmp_path: Path):
    """Verify mixed digital/scanned PDFs combine extractors per page with ``PAGE_SEPARATOR``.

    Merges a digital page and a rasterized image page via ``pypdf.PdfWriter`` and verifies
    ``extract_pdf`` reports ``pdfplumber+tesseract``, two pages, and content from both.
    """
    log.info("--- [3/8] Mixed PDF (page 1 digital + page 2 scanned) -> pdfplumber+tesseract ---")
    p1_bytes = _make_digital_pdf(
        [
            "INVOICE MIX-2025-01 Header Page",
            "Vendor: BlueOcean Transport Co. PO-1002",
            "Subtotal: 250.00 USD Tax: 25.00 USD Total: 275.00 USD",
        ]
    )
    p2_buf = io.BytesIO()
    _render_invoice_image(["PAGE TWO APPENDIX", "SKU-101 Container Seals 200"]).save(
        p2_buf, format="PDF", resolution=150
    )

    writer = pypdf.PdfWriter()
    writer.append(io.BytesIO(p1_bytes))
    writer.append(io.BytesIO(p2_buf.getvalue()))
    mixed_path = tmp_path / "mixed_invoice.pdf"
    with mixed_path.open("wb") as fh:
        writer.write(fh)

    result = extraction.extract_pdf(mixed_path)
    pages = result.text.split(PAGE_SEPARATOR)
    log.info(
        "  method=%s | page_count=%d | ocr_conf=%.2f | split_pages=%d",
        result.method,
        result.page_count,
        result.ocr_confidence or 0.0,
        len(pages),
    )
    assert result.method == "pdfplumber+tesseract"
    assert result.page_count == 2
    assert result.ocr_confidence is not None and result.ocr_confidence > 50.0
    assert len(pages) == 2
    assert "MIX-2025-01" in pages[0]
    assert "APPENDIX" in pages[1].upper()
    log.info("PASS [3/8]: Mixed PDF used per-page decision and joined pages with PAGE_SEPARATOR")


def test_extract_docx_preserves_order_tables_merged_and_equal_adjacent_cells(tmp_path: Path):
    """Verify DOCX extraction preserves block order, deduplicates merged cells, and keeps duplicates.

    Creates a Word document with leading/trailing paragraphs and a 3x4 table containing a
    horizontally merged header cell and equal adjacent numeric cells, then validates the
    tab-delimited line output from ``extract_docx``.
    """
    log.info("--- [4/8] DOCX extraction: document order, tables, merged cells, and equal adjacent cells ---")
    doc = Document()
    doc.add_paragraph("Rechnung RE-2025-004")
    tbl = doc.add_table(rows=3, cols=4)
    # Row 0: merged header spanning cols 0..1
    tbl.cell(0, 0).merge(tbl.cell(0, 1))
    tbl.cell(0, 0).text = "Item"
    tbl.cell(0, 2).text = "Unit Price"
    tbl.cell(0, 3).text = "Line Total"
    # Row 1: equal adjacent numeric cells (qty=1 => unit_price == total)
    for col_idx, val in enumerate(["SKU-401", "Fuel Surcharge", "120.00", "120.00"]):
        tbl.cell(1, col_idx).text = val
    # Row 2: second line item
    for col_idx, val in enumerate(["SKU-402", "Express Boxes", "4.50", "112.50"]):
        tbl.cell(2, col_idx).text = val
    doc.add_paragraph("Total: 255.75 USD")

    docx_path = tmp_path / "invoice.docx"
    doc.save(docx_path)

    result = extraction.extract_docx(docx_path)
    lines = result.text.splitlines()
    log.info("  method=%s | lines=%d | text_preview=%s", result.method, len(lines), preview(result.text, 150))
    assert result.method == "python-docx"
    assert result.page_count is None
    assert lines[0] == "Rechnung RE-2025-004"
    assert lines[1] == "Item\tUnit Price\tLine Total"  # merged cell emitted once
    assert lines[2] == "SKU-401\tFuel Surcharge\t120.00\t120.00"  # equal adjacent cells kept
    assert lines[-1] == "Total: 255.75 USD"  # trailing paragraph stays after table
    log.info("PASS [4/8]: DOCX paragraphs, tables, merged cells, and equal adjacent cells extracted accurately")


def test_extract_png_image_via_tesseract_ocr(tmp_path: Path):
    """Verify PNG invoice images extract via Pillow and Tesseract OCR with word confidence."""
    log.info("--- [5/8] Scanned PNG extraction via Pillow + Tesseract OCR ---")
    png_path = tmp_path / "scanned_receipt.png"
    _render_invoice_image(
        [
            "INVOICE INV-PNG-501",
            "OceanFreight Pvt Ltd PO-1006",
            "TOTAL 44000.00 INR",
        ]
    ).save(png_path, format="PNG")

    result = extraction.extract_image(png_path)
    log.info(
        "  method=%s | page_count=%s | ocr_conf=%.2f | preview=%s",
        result.method,
        result.page_count,
        result.ocr_confidence or 0.0,
        preview(result.text, 120),
    )
    assert result.method == "tesseract"
    assert result.page_count == 1
    assert result.ocr_confidence is not None and result.ocr_confidence > 50.0
    assert "INVOICE" in result.text.upper()
    assert "44000" in result.text
    log.info("PASS [5/8]: PNG extracted with Tesseract OCR (confidence=%.2f)", result.ocr_confidence)


def test_ocr_languages_prioritizes_eng_and_guards_missing_eng(monkeypatch: pytest.MonkeyPatch):
    """Verify ``ocr_languages()`` orders ``eng`` first, filters ``osd``, and requires ``eng``.

    Clears the LRU cache around monkeypatched ``pytesseract.get_languages`` calls to test
    both deterministic ``+``-joined language assembly and the missing-``eng`` error guard.
    """
    log.info("--- [6/8] ocr_languages() builds deterministic language string and requires 'eng' ---")
    extraction.ocr_languages.cache_clear()
    try:
        monkeypatch.setattr(pytesseract, "get_languages", lambda config="": ["osd", "spa", "deu", "eng", "fra"])
        langs = extraction.ocr_languages()
        log.info("  installed=['osd','spa','deu','eng','fra'] -> ocr_languages=%r", langs)
        assert langs == "eng+deu+fra+spa"

        extraction.ocr_languages.cache_clear()
        monkeypatch.setattr(pytesseract, "get_languages", lambda config="": ["osd", "deu"])
        with pytest.raises(ExtractionError, match="eng"):
            extraction.ocr_languages()
        log.info("  missing 'eng' pack -> raised ExtractionError as expected")
    finally:
        extraction.ocr_languages.cache_clear()
    log.info("PASS [6/8]: Tesseract language pack assembly and missing-'eng' guard verified")


def test_extraction_errors_on_corrupt_and_blank_files(tmp_path: Path):
    """Verify corrupt PDF/DOCX/PNG files, empty DOCX, and blank PNG all raise ``ExtractionError``."""
    log.info("--- [7/8] ExtractionError raised on corrupt PDF, corrupt DOCX, empty DOCX, corrupt/blank PNG ---")
    bad_pdf = tmp_path / "corrupt.pdf"
    bad_pdf.write_bytes(b"not a real pdf file")
    with pytest.raises(ExtractionError, match="cannot read PDF"):
        extraction.extract_pdf(bad_pdf)

    bad_docx = tmp_path / "corrupt.docx"
    bad_docx.write_bytes(b"not a zip")
    with pytest.raises(ExtractionError, match="cannot read DOCX"):
        extraction.extract_docx(bad_docx)

    empty_docx = tmp_path / "empty.docx"
    Document().save(empty_docx)
    with pytest.raises(ExtractionError, match="no text"):
        extraction.extract_docx(empty_docx)

    bad_png = tmp_path / "corrupt.png"
    bad_png.write_bytes(b"broken-image-bytes")
    with pytest.raises(ExtractionError, match="cannot read image"):
        extraction.extract_image(bad_png)

    blank_png = tmp_path / "blank.png"
    Image.new("RGB", (300, 150), "white").save(blank_png, format="PNG")
    with pytest.raises(ExtractionError, match="OCR found no text"):
        extraction.extract_image(blank_png)
    log.info("PASS [7/8]: All 5 corrupt/blank extraction failure modes raise ExtractionError cleanly")


def test_extract_blank_pdf_raises_extraction_error(tmp_path: Path):
    """Verify a blank rasterized PDF raises ``ExtractionError`` instead of returning empty text."""
    log.info("--- [8/8] Blank scanned PDF raises ExtractionError ---")
    blank_pdf = tmp_path / "blank_scan.pdf"
    Image.new("RGB", (400, 200), "white").save(blank_pdf, format="PDF")
    with pytest.raises(ExtractionError, match="no text found"):
        extraction.extract_pdf(blank_pdf)


def test_extract_text_encodings_and_error_guards(tmp_path: Path):
    """Verify plain-text extraction decodes UTF-8/BOM, CP1252, and UTF-16 and rejects blank/binary files."""
    log.info("--- [9/9] Plain text (.txt) extraction: UTF-8/BOM/cp1252/UTF-16 and blank/binary guards ---")
    utf8_txt = tmp_path / "inv_utf8.txt"
    utf8_txt.write_bytes("\ufeffInvoice No: INV-1009\r\nTotal: 1760.00€\r\n".encode("utf-8"))
    res_utf8 = extraction.extract_text(utf8_txt)
    assert res_utf8.method == "plain-text"
    assert res_utf8.page_count is None
    assert res_utf8.text == "Invoice No: INV-1009\nTotal: 1760.00€"

    cp1252_txt = tmp_path / "inv_cp1252.txt"
    cp1252_txt.write_bytes("HafenLogistik GmbH\nGesamtbetrag: 1760,00 €".encode("cp1252"))
    res_cp = extraction.extract_text(cp1252_txt)
    assert "1760,00 €" in res_cp.text

    utf16_txt = tmp_path / "inv_utf16.txt"
    utf16_txt.write_bytes("Invoice No: INV-UTF16\nTotal: $50.00".encode("utf-16"))
    res_u16 = extraction.extract_text(utf16_txt)
    assert "INV-UTF16" in res_u16.text

    blank_txt = tmp_path / "blank.txt"
    blank_txt.write_text("   \r\n\t  ", encoding="utf-8")
    with pytest.raises(ExtractionError, match="no text"):
        extraction.extract_text(blank_txt)

    binary_txt = tmp_path / "binary.txt"
    binary_txt.write_bytes(b"ELF\x00\x01\x02not-text")
    with pytest.raises(ExtractionError, match="binary"):
        extraction.extract_text(binary_txt)
    log.info("PASS [9/9]: Plain text extraction and blank/binary guards verified")
    log.info("PASS [8/8]: Blank PDF raises ExtractionError without returning empty text")


def test_multimodal_bedrock_vision_fallback_and_blank_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify Bedrock multimodal vision fallback activates on low-confidence scans and skips blank images."""
    from config.config import get_settings
    from integrations import llm

    log.info("--- [10/10] Multimodal Bedrock vision OCR fallback on low-confidence scans & blank guard ---")
    s = get_settings()
    monkeypatch.setattr(s, "LLM_VISION_MODEL", "bedrock/global.amazon.nova-2-lite-v1:0")

    vision_calls: list[int] = []

    def fake_vision(prompt: str, images: list[tuple[bytes, str]], **kw):
        vision_calls.append(len(images))
        return "INVOICE INV-VISION-77\nVendor: HafenLogistik GmbH\nTotal: 1760.00 EUR"

    monkeypatch.setattr(llm, "complete_vision", fake_vision)

    # 1. PNG where Tesseract confidence drops below min_confidence (60) -> Bedrock Vision rescues it
    png_path = tmp_path / "blurry_scan.png"
    _render_invoice_image(["INVOICE INV-VISION-77", "TOTAL 1760.00 EUR"]).save(png_path, format="PNG")
    monkeypatch.setattr(extraction, "ocr_image", lambda _img: ("garbled", 32.0))
    res_png = extraction.extract_image(png_path)
    assert res_png.method == "bedrock-vision"
    assert res_png.ocr_confidence is None
    assert "INV-VISION-77" in res_png.text
    assert len(vision_calls) == 1

    # 2. Mixed PDF (page 1 digital + page 2 low-conf scan) -> pdfplumber+vision
    p1_bytes = _make_digital_pdf(["INVOICE MIX-VIS-01 Header Page", "Vendor: BlueOcean PO-1002", "Total: 275.00 USD"])
    p2_buf = io.BytesIO()
    _render_invoice_image(["SCANNED PAGE 2", "SKU-101 200"]).save(p2_buf, format="PDF", resolution=150)
    writer = pypdf.PdfWriter()
    writer.append(io.BytesIO(p1_bytes))
    writer.append(io.BytesIO(p2_buf.getvalue()))
    mixed_path = tmp_path / "mixed_vision.pdf"
    with mixed_path.open("wb") as fh:
        writer.write(fh)
    res_pdf = extraction.extract_pdf(mixed_path)
    assert res_pdf.method == "pdfplumber+vision"
    assert res_pdf.page_count == 2
    assert "MIX-VIS-01" in res_pdf.text and "INV-VISION-77" in res_pdf.text
    assert len(vision_calls) == 2

    # 3. Solid white blank image -> NEVER calls Bedrock vision; raises ExtractionError
    blank_png = tmp_path / "solid_blank.png"
    Image.new("RGB", (300, 150), "white").save(blank_png, format="PNG")
    monkeypatch.setattr(extraction, "ocr_image", lambda _img: ("", 0.0))
    with pytest.raises(ExtractionError, match="OCR found no text"):
        extraction.extract_image(blank_png)
    assert len(vision_calls) == 2

    # 4. Vision API error -> fails soft to Tesseract output
    monkeypatch.setattr(llm, "complete_vision", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("bedrock down")))
    monkeypatch.setattr(extraction, "ocr_image", lambda _img: ("FALLBACK TESSERACT TEXT", 45.0))
    res_soft = extraction.extract_image(png_path)
    assert res_soft.method == "tesseract"
    assert res_soft.text == "FALLBACK TESSERACT TEXT"
    assert res_soft.ocr_confidence == 45.0
    log.info("PASS [10/10]: Multimodal Bedrock vision fallback, mixed PDF, blank guard, and fail-soft verified")
