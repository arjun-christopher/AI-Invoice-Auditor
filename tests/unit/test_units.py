"""Unit tests for the pure business logic.

Covers coercion utilities, lenient invoice parsing with fallbacks, rules-driven
data validation, recommendation policies, immutable correction overlays, SQL
safety validation, BLAKE3 file hashing, ingestion size guards, non-destructive
archiving, and DOCX table extraction.

Grouped log output: tests/unit/test_units.log
"""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

import pytest

from core_agents.domain import Action, EmailMetadata, ExtractedInvoice, StoredCorrection
from core_agents import coerce, files, parsing
from config import corrections
from core_agents.data_validation import validate_invoice_data
from core_agents.reporting import decide_recommendation
from config.rules import load_pipeline, load_rules
from core_agents.rag_agents.sql_tool import UnsafeSQLError, validate_sql
from tests.conftest import CLEAN_INVOICE
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_units")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module-scoped unit test, file, and parsing logs to test_units.log.

    Yields:
        Path to the captured log file for the duration of the module.
    """
    with capture_logs_to(__file__, logger_names=("test_units", "core_agents.files", "core_agents.parsing")) as path:
        log.info("=== START: Core Pure Business Logic Unit Tests ===")
        yield path
        log.info("=== END: Core Pure Business Logic Unit Tests ===")


@pytest.fixture(autouse=True)
def _log_each_test(request):
    """Log start and completion markers around each individual test function."""
    log.info("RUN: %s", request.node.name)
    yield
    log.info("DONE: %s", request.node.name)


@pytest.mark.parametrize("raw,expected", [
    ("1.234,56", "1234.56"), ("1,234.56", "1234.56"), ("€ 12,50", "12.50"), ("1,250", "1250"),
    ("25.00", "25.00"), (40, "40"), ("abc", None), (None, None)])
def test_parse_decimal(raw, expected):
    """Verify parse_decimal converts locale/currency numbers and rejects invalid text."""
    assert coerce.parse_decimal(raw) == (Decimal(expected) if expected else None)


@pytest.mark.parametrize("raw,expected", [
    ("2025-05-02", date(2025, 5, 2)), ("02.05.2025", date(2025, 5, 2)), ("02/05/2025", date(2025, 5, 2)),
    ("2 May 2025", date(2025, 5, 2)), ("31/31/2025", None)])
def test_parse_date(raw, expected):
    """Verify parse_date converts supported date formats and returns None on invalid dates."""
    assert coerce.parse_date(raw) == expected


def test_currency_symbols():
    """Verify currency symbols and lowercase codes normalize to uppercase ISO codes."""
    m = load_rules().currency_symbol_map
    assert coerce.normalize_currency("€", m) == "EUR" and coerce.normalize_currency("usd", m) == "USD"


def test_build_invoice_is_lenient_and_uses_fallbacks():
    """Verify build_invoice applies metadata/text fallbacks and records invalid fields.

    Confirms PO and vendor ID derivation, invalid date tracking in
    ``extras['invalid_fields']``, and removal/renumbering of blank line items.
    """
    raw = {"header": {"invoice_no": "RE-1", "invoice_date": "31/31/2025", "currency": "€",
                      "total_amount": "1.826,00", "po_number": None, "vendor_id": None},
           "line_items": [{"line_no": 7, "item_code": "SKU-301", "qty": "40", "unit_price": "25,00", "total": "1000"},
                          {"line_no": 9, "description": None}]}
    meta = EmailMetadata(subject="Rechnung RE-2025-004 - Bestellung PO-1004", attachments=["x.docx"])
    inv = parsing.build_invoice(raw, english_text="Supplier VEND-004", metadata=meta)
    h = inv.header
    assert (h.currency, h.total_amount, h.po_number, h.vendor_id) == ("EUR", Decimal("1826.00"), "PO-1004", "VEND-004")
    assert h.invoice_date is None and inv.extras["invalid_fields"] == {"header.invoice_date": "31/31/2025"}
    assert [li.line_no for li in inv.line_items] == [1]                  # empty line dropped, renumbered


def test_clean_invoice_has_no_data_findings():
    """Verify a complete, valid invoice produces zero data validation discrepancies."""
    inv = ExtractedInvoice.model_validate(CLEAN_INVOICE)
    inv.header.vendor_id = "VEND-004"
    assert validate_invoice_data(inv, load_rules(), load_pipeline(), ocr_confidence=None) == []


def test_data_findings_use_rules_yaml_actions():
    """Verify data validation maps each check failure to its configured rules.yaml action."""
    data = {**CLEAN_INVOICE, "header": {**CLEAN_INVOICE["header"], "currency": "JPY", "total_amount": "9999"}}
    found = {d.check_code: d.action for d in validate_invoice_data(
        ExtractedInvoice.model_validate(data), load_rules(), load_pipeline(), ocr_confidence=40)}
    assert found["missing_required_field"] == Action.FLAG             # vendor_id missing
    assert found["invalid_currency"] == Action.REJECT
    assert found["total_mismatch"] == Action.MANUAL_REVIEW
    assert found["low_ocr_confidence"] == Action.FLAG


def test_recommendation_policy():
    """Verify decide_recommendation routes low translation confidence to manual_review."""
    rules = load_rules()
    assert decide_recommendation([], translation_confidence=None, rules=rules)[0] == "approve"
    assert decide_recommendation([], translation_confidence=0.9, rules=rules)[0] == "manual_review"
    assert decide_recommendation([], translation_confidence=0.96, rules=rules)[0] == "approve"


def test_corrections_overlay_does_not_touch_original():
    """Verify apply_corrections returns a modified copy and rejects out-of-range lines.

    Confirms the input ``ExtractedInvoice`` remains unchanged after applying a
    line-item correction and that targeting a nonexistent line raises
    ``CorrectionError``.
    """
    inv = ExtractedInvoice.model_validate(CLEAN_INVOICE)
    from datetime import UTC, datetime
    out = corrections.apply_corrections(inv, [StoredCorrection(field_path="line_items[2].qty", corrected_value="61",
                                                               review_cycle=0, reviewer="x", created_at=datetime.now(UTC))])
    assert out.line_items[1].qty == Decimal("61") and inv.line_items[1].qty == Decimal("60")
    with pytest.raises(corrections.CorrectionError):
        corrections.apply_corrections(inv, [StoredCorrection(field_path="line_items[9].qty", corrected_value="1",
                                                             review_cycle=0, reviewer="x", created_at=datetime.now(UTC))])


@pytest.mark.parametrize("sql", [
    "SELECT * FROM audit.v_invoice_summary",
    "select vendor_name, sum(total_amount) from v_invoice_summary group by 1",
    "WITH x AS (SELECT * FROM audit.discrepancies) SELECT count(*) FROM x",
    "SELECT comment, reviewer FROM human_feedback"])
def test_safe_sql_is_wrapped_in_limit(sql):
    """Verify read-only queries on allowed audit views/tables get wrapped with LIMIT."""
    assert validate_sql(sql, max_rows=50).endswith("LIMIT 50")


@pytest.mark.parametrize("sql", [
    "DELETE FROM audit.invoice_audit", "SELECT 1; DROP TABLE audit.reports", "SELECT * FROM erp.vendors",
    "SELECT * FROM agent.checkpoints", "SELECT * FROM audit.invoice_audit", "UPDATE audit.reports SET summary=''",
    "SELECT * INTO audit.evil FROM audit.v_invoice_summary", "SELECT 1 -- comment", "COPY audit.reports TO '/tmp/x'"])
def test_unsafe_sql_rejected(sql):
    """Verify mutating, multi-statement, comment, or disallowed-table SQL raises UnsafeSQLError."""
    with pytest.raises(UnsafeSQLError):
        validate_sql(sql, max_rows=50)


def test_blake3_file_matches_reference_digest(tmp_path):
    """Verify blake3_file matches the reference blake3 digest for non-empty and empty files."""
    from blake3 import blake3

    payload = b"invoice payload" * 1024
    p = tmp_path / "inv.pdf"
    p.write_bytes(payload)
    digest = files.blake3_file(p)
    assert len(digest) == 64 and digest == blake3(payload).hexdigest()

    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    assert files.blake3_file(empty) == blake3(b"").hexdigest()


def test_compute_checksum_rejects_empty_and_oversized_before_hashing(env, make_file, monkeypatch):
    """Verify compute_checksum fails empty and oversized files without invoking blake3_file.

    Replaces ``files.blake3_file`` with a failing sentinel so the test proves
    size validation short-circuits before any file hashing occurs.
    """
    from workflows.ingestion import nodes

    called = False

    def fail_if_called(path):
        """Sentinel hash function that fails the test if reached for invalid file sizes."""
        nonlocal called
        called = True
        raise AssertionError("blake3_file should not be called for invalid sizes")

    monkeypatch.setattr(files, "blake3_file", fail_if_called)

    empty = make_file("empty.pdf", b"")
    res_empty = nodes.compute_checksum({"file": {"path": str(empty), "name": empty.name}, "errors": []})
    assert res_empty["status"] == "failed" and not called

    monkeypatch.setattr(nodes.get_settings(), "MAX_FILE_SIZE_MB", 1)
    big = make_file("big.pdf", b"x" * (1024 * 1024 + 1))
    res_big = nodes.compute_checksum({"file": {"path": str(big), "name": big.name}, "errors": []})
    assert res_big["status"] == "failed" and not called


def test_archive_never_overwrites(tmp_path):
    """Verify archive_file generates a unique destination path on filename collisions."""
    src, dest = tmp_path / "in", tmp_path / "out"
    src.mkdir()
    (src / "a.pdf").write_bytes(b"1")
    first = files.archive_file(src / "a.pdf", dest)
    (src / "a.pdf").write_bytes(b"2")
    assert files.archive_file(src / "a.pdf", dest) != first and len(list(dest.iterdir())) == 2


def test_docx_table_keeps_equal_adjacent_cells(tmp_path):
    """Verify extract_docx preserves adjacent table cells that share identical text values."""
    from docx import Document

    from core_agents.extraction import extract_docx
    d = Document()
    d.add_paragraph("INVOICE")
    t = d.add_table(rows=1, cols=4)
    for i, v in enumerate(["SKU-401", "Fuel", "120.00", "120.00"]):
        t.cell(0, i).text = v
    d.save(tmp_path / "x.docx")
    assert "SKU-401\tFuel\t120.00\t120.00" in extract_docx(tmp_path / "x.docx").text
