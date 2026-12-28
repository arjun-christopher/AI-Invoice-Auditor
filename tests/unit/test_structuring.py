"""Unit tests for Structuring Extracted Data (Spec 3.2 & 5.1).

Sub-services verified:
  1. core_agents/coerce.py  (parse_decimal, parse_date, normalize_currency, clean_text)
  2. core_agents/parsing.py (build_invoice lenient coercion, invalid_fields tracking,
                        deterministic PO/vendor_id/currency fallbacks in extras["derived"],
                        empty line dropping & 1..N renumbering, parse_invoice LLM retry &
                        non-invoice rejection)
  3. core_agents/domain.py  (strict Pydantic models, Decimal JSON preservation, unique line_no,
                        Correction field_path validation, HumanDecision rules, severity map)

Grouped log output: tests/unit/test_structuring.log
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from core_agents import coerce, parsing
from core_agents.domain import (
    Action,
    Correction,
    Discrepancy,
    EmailMetadata,
    ExtractedInvoice,
    HumanAction,
    HumanDecision,
    InvoiceHeader,
    LineItem,
)
from config.rules import load_rules
from integrations import llm
from tests.conftest import CLEAN_INVOICE
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_structuring")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module-scoped test and parsing logs into test_structuring.log.

    Yields:
        Path to the captured log file while tests in this module execute.
    """
    with capture_logs_to(__file__, logger_names=("test_structuring", "core_agents.parsing")) as path:
        log.info("=== START: Structuring Extracted Data Unit Tests (Coerce, Parsing, Domain) ===")
        yield path
        log.info("=== END: Structuring Extracted Data Unit Tests (Coerce, Parsing, Domain) ===")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1.234,56", Decimal("1234.56")),
        ("1,234.56", Decimal("1234.56")),
        ("€ 12,50", Decimal("12.50")),
        ("1,250", Decimal("1250")),
        ("1,234,567", Decimal("1234567")),
        ("1.234.567", Decimal("1234567")),
        ("(250.75)", Decimal("-250.75")),
        ("-19.99", Decimal("-19.99")),
        (40, Decimal("40")),
        (12.5, Decimal("12.5")),
        (Decimal("99.95"), Decimal("99.95")),
        (True, None),
        (False, None),
        ("N/A", None),
        ("", None),
        (None, None),
    ],
)
def test_coerce_parse_decimal_formats(raw: object, expected: Decimal | None):
    """Verify parse_decimal converts locale, currency, negative, and numeric inputs.

    Checks European/US separators, currency prefixes, parenthesized negatives,
    numeric types, and rejects booleans, blanks, and non-numeric strings as None.
    """
    actual = coerce.parse_decimal(raw)
    log.info("  [1/8] parse_decimal(%r) -> %r | PASS", raw, actual)
    assert actual == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2025-05-02", date(2025, 5, 2)),
        ("2025-05-02T14:30:00Z", date(2025, 5, 2)),
        ("02.05.2025", date(2025, 5, 2)),
        ("02/05/2025", date(2025, 5, 2)),
        ("02-05-2025", date(2025, 5, 2)),
        ("2025/05/02", date(2025, 5, 2)),
        ("02.05.25", date(2025, 5, 2)),
        ("2 May 2025", date(2025, 5, 2)),
        ("May 2, 2025", date(2025, 5, 2)),
        (date(2025, 5, 2), date(2025, 5, 2)),
        (datetime(2025, 5, 2, 9, 30), date(2025, 5, 2)),
        ("31/31/2025", None),
        ("", None),
        (None, None),
    ],
)
def test_coerce_parse_date_formats(raw: object, expected: date | None):
    """Verify parse_date handles ISO, European, US, text, and date/datetime inputs.

    Confirms valid date strings and objects convert to ``datetime.date`` while
    invalid calendar dates, empty strings, and None return None.
    """
    actual = coerce.parse_date(raw)
    log.info("  [2/8] parse_date(%r) -> %r | PASS", raw, actual)
    assert actual == expected


def test_coerce_currency_and_clean_text():
    """Verify currency symbol/code normalization and whitespace text cleanup.

    Checks symbol map lookups, case-insensitive ISO codes, 3-char fallback slicing,
    and whitespace collapsing in ``clean_text``.
    """
    log.info("--- [3/8] normalize_currency and clean_text ---")
    smap = load_rules().currency_symbol_map
    assert coerce.normalize_currency("€", smap) == "EUR"
    assert coerce.normalize_currency("$", smap) == "USD"
    assert coerce.normalize_currency("₹", smap) == "INR"
    assert coerce.normalize_currency("£", smap) == "GBP"
    assert coerce.normalize_currency("US$", smap) == "USD"
    assert coerce.normalize_currency("eur", smap) == "EUR"
    assert coerce.normalize_currency("JPY", smap) == "JPY"
    assert coerce.normalize_currency("credits", smap) == "CRE"
    assert coerce.normalize_currency("  ", smap) is None
    assert coerce.normalize_currency(None, smap) is None

    assert coerce.clean_text("  HafenLogistik   \n  GmbH \t ") == "HafenLogistik GmbH"
    assert coerce.clean_text("   ") is None
    assert coerce.clean_text(None) is None
    log.info("PASS [3/8]: Currency symbols, ISO codes, and text whitespace cleaning verified")


def test_build_invoice_lenient_coercion_and_invalid_fields():
    """Verify build_invoice coerces fields leniently and tracks unparseable values.

    Confirms PO/currency/decimal normalization, preservation of custom ``extras``,
    recording of unreadable values in ``extras['invalid_fields']``, filtering of
    blank or non-dict line entries, and sequential 1..N line renumbering.
    """
    log.info("--- [4/8] build_invoice lenient coercion tracks unreadable values in extras['invalid_fields'] ---")
    raw = {
        "header": {
            "invoice_no": "RE-2025-004",
            "invoice_date": "99/99/2025",  # unreadable date -> None + invalid_fields
            "due_date": "2025-06-01",
            "po_number": "po 1004",        # normalized to PO-1004
            "vendor_id": "VEND-004",
            "vendor_name": "  HafenLogistik   GmbH ",
            "currency": "€",
            "subtotal": "1.600,00",
            "tax_amount": "approx",        # unreadable decimal -> None + invalid_fields
            "total_amount": "1.760,00",
        },
        "line_items": [
            {"line_no": 10, "item_code": "SKU-301", "description": "Crates", "qty": "40", "unit_price": "25,00", "total": "1000,00"},
            {"line_no": 11, "item_code": None, "description": None},  # blank row dropped
            "not-a-dict-ignored",
            {"line_no": 12, "item_code": "SKU-302", "description": "Vests", "qty": "sixty", "unit_price": "10.00", "total": "600.00"},
        ],
        "extras": {"iban": "DE89370400440532013000"},
    }
    inv = parsing.build_invoice(raw, english_text="", metadata=None)
    log.info("  header=%s | line_nos=%s | invalid_fields=%s",
             inv.header.model_dump(), [li.line_no for li in inv.line_items], inv.extras.get("invalid_fields"))

    assert inv.header.po_number == "PO-1004"
    assert inv.header.vendor_name == "HafenLogistik GmbH"
    assert inv.header.currency == "EUR"
    assert inv.header.subtotal == Decimal("1600.00")
    assert inv.header.total_amount == Decimal("1760.00")
    assert inv.header.invoice_date is None
    assert inv.header.tax_amount is None
    # Verify custom extras survive alongside recorded invalid field entries.
    assert inv.extras["iban"] == "DE89370400440532013000"
    assert inv.extras["invalid_fields"] == {
        "header.invoice_date": "99/99/2025",
        "header.tax_amount": "approx",
        "line_items[4].qty": "sixty",
    }
    # Blank dict and non-dict rows are dropped; surviving rows renumber to 1..N.
    assert [li.line_no for li in inv.line_items] == [1, 2]
    log.info("PASS [4/8]: Lenient coercion, invalid_fields tracking, and 1..N line renumbering verified")


def test_build_invoice_deterministic_fallbacks_from_text_and_metadata():
    """Verify missing header identifiers fall back to email metadata and text.

    Confirms ``po_number`` is derived from email subject, ``vendor_id`` and
    ``currency`` from invoice text, and all derived keys are logged in
    ``extras['derived']``.
    """
    log.info("--- [5/8] build_invoice deterministic fallbacks (PO, vendor_id, currency symbol) ---")
    raw = {
        "header": {"invoice_no": "INV-99", "po_number": None, "vendor_id": None, "currency": None, "total_amount": "500"},
        "line_items": [{"line_no": 1, "item_code": "SKU-001", "description": "Film", "qty": "10", "unit_price": "50", "total": "500"}],
    }
    meta = EmailMetadata(subject="Invoice attached for order PO-1001", attachments=["inv.pdf"])
    inv = parsing.build_invoice(raw, english_text="Supplier code vend-001 total £ 500.00", metadata=meta)

    log.info("  derived=%s | po=%s | vendor_id=%s | currency=%s",
             inv.extras.get("derived"), inv.header.po_number, inv.header.vendor_id, inv.header.currency)
    assert inv.header.po_number == "PO-1001"
    assert inv.header.vendor_id == "VEND-001"
    assert inv.header.currency == "GBP"
    assert set(inv.extras["derived"].keys()) == {"po_number", "vendor_id", "currency"}
    log.info("PASS [5/8]: All 3 deterministic fallbacks filled and recorded in extras['derived']")


def test_parse_invoice_retries_bad_structure_and_rejects_non_invoice(monkeypatch: pytest.MonkeyPatch):
    """Verify parse_invoice retry behavior, placeholder stripping, and non-invoice guards.

    Mocks LLM responses to test:
    - Retrying once when the first response has a malformed ``line_items`` type.
    - Rejecting empty or schema-placeholder echoes on non-invoice documents.
    - Rejecting hallucinated fields from small Ollama models on non-invoice text.
    - Falling back to deterministic extraction when Ollama echoes placeholders on a real invoice.
    """
    log.info("--- [6/8] parse_invoice retries bad LLM output and rejects non-invoice documents ---")
    calls = {"n": 0}

    def fake_complete_json(prompt: str, **kw: Any):
        """Return malformed JSON on call 1 to trigger a retry, then CLEAN_INVOICE."""
        calls["n"] += 1
        if calls["n"] == 1:
            return {"header": {}, "line_items": "not-a-list"}  # triggers retry
        return CLEAN_INVOICE

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    inv = parsing.parse_invoice("Invoice RE-2025-004 HafenLogistik GmbH")
    assert calls["n"] == 2 and inv.header.invoice_no == "RE-2025-004"

    # Non-invoice document (all key fields null/empty) raises ValueError
    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: {"header": {}, "line_items": []})
    with pytest.raises(ValueError, match="does not look like an invoice"):
        parsing.parse_invoice("Hello, let us schedule a coffee chat next Tuesday.")

    # Schema placeholder echoes ("string or null", "string") are stripped and never bypass non-invoice rejection
    placeholder_json = {
        "header": {k: "string or null" for k in InvoiceHeader.model_fields},
        "line_items": [{"line_no": "integer", "item_code": "string or null", "description": "string"}],
        "extras": {"<any other useful field>": "string"},
    }
    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: placeholder_json)
    with pytest.raises(ValueError, match="does not look like an invoice"):
        parsing.parse_invoice("AI Invoice Auditor - High-Level Architecture\nDocker Compose\nPostgreSQL 16\nRedis 7")

    # Local Ollama fallback: rejects non-invoice architecture diagram even if small model hallucinates fields
    monkeypatch.setattr(llm, "last_served_model", lambda: "ollama_chat/qwen3:1.7b")
    monkeypatch.setattr(
        llm,
        "complete_json",
        lambda prompt, **kw: {
            "header": {"invoice_no": "HALLUCINATED-1", "vendor_name": "AI Invoice Auditor"},
            "line_items": [{"line_no": 1, "description": "Docker Compose"}],
        },
    )
    with pytest.raises(ValueError, match="does not look like an invoice"):
        parsing.parse_invoice(
            "AI Invoice Auditor - High-Level Architecture\n"
            "DOCKER COMPOSE - Bridge Network: audit-net (6 Non-Root Services)\n"
            "Streamlit UI | FastAPI :8000 | PostgreSQL 16 :5432 | Qdrant :6333 | Redis 7 :6379"
        )

    # Local Ollama fallback: real invoice still extracts cleanly when small model echoes schema placeholders
    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: placeholder_json)
    real_text = (
        "HafenLogistik GmbH\n"
        "Am Kai 55, Hamburg, Germany\n"
        "Invoice Number: RE-2025-004\n"
        "Invoice Date: 02.05.2025\n"
        "Purchase Order: PO-1004\n"
        "Item Code | Description | Qty | Unit Price | Total\n"
        "SKU-301 | Transport crates | 40 | 25.00€ | 1000.00€\n"
        "SKU-302 | Safety vests | 60 | 10.00€ | 600.00€\n"
        "Subtotal: 1600.00€\n"
        "VAT (10%): 160.00€\n"
        "Total Amount: 1760.00€\n"
    )
    inv_ollama = parsing.parse_invoice(real_text)
    assert inv_ollama.header.invoice_no == "RE-2025-004"
    assert inv_ollama.header.vendor_name == "HafenLogistik GmbH"
    assert inv_ollama.header.po_number == "PO-1004"
    assert inv_ollama.header.currency == "EUR"
    assert inv_ollama.header.subtotal == Decimal("1600.00")
    assert inv_ollama.header.tax_amount == Decimal("160.00")
    assert inv_ollama.header.total_amount == Decimal("1760.00")
    assert len(inv_ollama.line_items) == 2
    assert inv_ollama.line_items[0].item_code == "SKU-301"
    log.info("PASS [6/8]: Retry on bad JSON structure, placeholder stripping, and non-invoice rejection verified")


def test_domain_models_strictness_decimal_json_and_unique_lines():
    """Verify Pydantic model constraints, Decimal JSON export, and discrepancy severity.

    Confirms stringified Decimal serialization, rejection of unknown fields
    (``extra='forbid'``), duplicate ``line_no`` validation errors, and
    action-to-severity mapping on ``Discrepancy``.
    """
    log.info("--- [7/8] Domain models: extra='forbid', exact Decimal JSON dump, duplicate line_no guard ---")
    inv = ExtractedInvoice.model_validate(CLEAN_INVOICE)
    dumped = inv.model_dump(mode="json")
    assert dumped["header"]["total_amount"] == "1760.00"  # stringified Decimal preserves cents
    assert dumped["line_items"][0]["unit_price"] == "25.00"

    with pytest.raises(ValidationError):
        InvoiceHeader(invoice_no="1", unexpected_field="boom")  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="duplicate line_no"):
        ExtractedInvoice(
            header=InvoiceHeader(invoice_no="1"),
            line_items=[LineItem(line_no=1, item_code="A"), LineItem(line_no=1, item_code="B")],
        )

    disc = Discrepancy(source="erp", check_code="price_mismatch", action=Action.MANUAL_REVIEW, message="mismatch")
    assert disc.severity == "major"
    assert Discrepancy(source="data", check_code="invalid_currency", action=Action.REJECT, message="x").severity == "critical"
    assert Discrepancy(source="data", check_code="missing_required_field", action=Action.FLAG, message="x").severity == "minor"
    assert Discrepancy(source="erp", check_code="po_line_not_invoiced", action=Action.INFO, message="x").severity == "info"
    log.info("PASS [7/8]: Domain model constraints, exact Decimal JSON serialization, and severity mapping verified")


def test_correction_and_human_decision_validators():
    """Verify Correction field_path patterns and HumanDecision consistency rules.

    Checks valid header/line paths, rejects disallowed or unknown field paths,
    blocks corrections when action is not ``manual_review``, and forbids
    duplicate corrections targeting the same field path.
    """
    log.info("--- [8/8] Correction field_path regex and HumanDecision validation rules ---")
    c1 = Correction(field_path="header.total_amount", corrected_value="1760.00")
    c2 = Correction(field_path="line_items[2].unit_price", corrected_value="10.00")
    hd = HumanDecision(action=HumanAction.MANUAL_REVIEW, reviewer="alice", corrections=[c1, c2])
    assert len(hd.corrections) == 2

    for bad_path in ("header.unknown_field", "line_items[1].line_no", "line_items[1].bad", "extras.foo", "total_amount"):
        with pytest.raises(ValidationError):
            Correction(field_path=bad_path, corrected_value="1")

    with pytest.raises(ValidationError, match="only accepted with action=manual_review"):
        HumanDecision(action=HumanAction.APPROVE, reviewer="alice", corrections=[c1])

    with pytest.raises(ValidationError, match="corrected only once"):
        HumanDecision(action=HumanAction.MANUAL_REVIEW, reviewer="alice", corrections=[c1, c1])
    log.info("PASS [8/8]: All Correction & HumanDecision validator rules verified")
