"""Unit tests for Configuration (rules.yaml, pipeline.yaml) and the
Invoice Data Validation Agent (Spec 3.4).

Sub-services verified:
  1. config/rules.py         (Rules & Pipeline loading, validation, deviation_pct,
                              action_for fail-safe fallback, constraint rejection)
  2. core_agents/data_validation  (all 8 deterministic data checks: required header fields,
                              line items presence & required fields, invalid_data_type,
                              accepted currencies, per-line arithmetic, subtotal/total
                              arithmetic & rounding tolerance, future/inverted dates,
                              low OCR confidence)

Grouped log output: tests/unit/test_data_validation.log
"""
from __future__ import annotations

import copy
import logging
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from core_agents.data_validation import validate_invoice_data
from core_agents.domain import Action, ExtractedInvoice
from config.rules import deviation_pct, load_pipeline, load_pipeline_from, load_rules
from integrations import llm
from tests.conftest import CLEAN_INVOICE
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_data_validation")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module, validation, and config rule logs into test_data_validation.log."""
    with capture_logs_to(__file__, logger_names=("test_data_validation", "core_agents.data_validation", "config.rules")) as path:
        log.info("=== START: rules.yaml, pipeline.yaml & Data Validation Agent Unit Tests ===")
        yield path
        log.info("=== END: rules.yaml, pipeline.yaml & Data Validation Agent Unit Tests ===")


def _clean_invoice(**header_overrides) -> ExtractedInvoice:
    """Build a valid `ExtractedInvoice` copy from `CLEAN_INVOICE` with optional header overrides."""
    data = copy.deepcopy(CLEAN_INVOICE)
    data["header"]["vendor_id"] = "VEND-004"
    data["header"].update(header_overrides)
    return ExtractedInvoice.model_validate(data)


def test_rules_yaml_and_pipeline_yaml_load_and_validate():
    """Verify `rules.yaml` and `pipeline.yaml` load with expected currencies, tolerances, and actions.

    Checks accepted currencies, currency symbol mappings, decimal tolerance thresholds, validation
    policies, review cycle limits, and fail-safe `MANUAL_REVIEW` fallback for unknown check codes.
    """
    log.info("--- [1/10] Loading and validating config/rules.yaml and config/pipeline.yaml ---")
    rules = load_rules()
    pipeline = load_pipeline()

    log.info("  rules.accepted_currencies=%s | tolerances=%s | policies=%s",
             rules.accepted_currencies, rules.tolerances.model_dump(), rules.validation_policies.model_dump())
    log.info("  pipeline.max_review_cycles=%d | ocr_min=%.1f | arith_tol=%s | rag=%s",
             pipeline.review.max_review_cycles, pipeline.ocr.min_confidence,
             pipeline.arithmetic_abs_tolerance, pipeline.rag.model_dump())

    assert rules.accepted_currencies == ["USD", "EUR", "INR", "GBP"]
    assert rules.currency_symbol_map == {"$": "USD", "€": "EUR", "₹": "INR", "£": "GBP"}
    assert rules.tolerances.price_difference_percent == Decimal("5")
    assert rules.tolerances.quantity_difference_percent == Decimal("0")
    assert rules.tolerances.tax_difference_percent == Decimal("2")
    assert rules.validation_policies.missing_field_action == Action.FLAG
    assert rules.validation_policies.total_mismatch_action == Action.MANUAL_REVIEW
    assert rules.validation_policies.invalid_currency_action == Action.REJECT
    assert rules.validation_policies.auto_approve_confidence_threshold == 0.95

    assert pipeline.review.max_review_cycles == 3
    assert pipeline.action_for("po_not_found") == Action.REJECT
    assert pipeline.action_for("po_line_not_invoiced") == Action.INFO
    assert pipeline.action_for("unregistered_custom_check") == Action.MANUAL_REVIEW  # fail-safe default
    log.info("PASS [1/10]: rules.yaml and pipeline.yaml validated with all thresholds and fail-safe defaults")


def test_pipeline_yaml_rejects_invalid_constraints_and_unknown_keys(tmp_path: Path):
    """Verify `load_pipeline_from` rejects invalid RAG bounds and unrecognized top-level keys.

    Writes temporary YAML files with `chunk_overlap == chunk_size`, `rerank_top_n > top_k`, and an
    unknown setting, asserting each raises a Pydantic `ValidationError`.
    """
    log.info("--- [2/10] Pipeline schema rejects bad RAG constraints and unknown keys ---")
    base = load_pipeline().model_dump(mode="json")

    bad_overlap = copy.deepcopy(base)
    bad_overlap["rag"]["chunk_overlap"] = bad_overlap["rag"]["chunk_size"]
    p1 = tmp_path / "bad_overlap.yaml"
    p1.write_text(yaml.safe_dump(bad_overlap), encoding="utf-8")
    with pytest.raises(ValidationError, match="chunk_overlap"):
        load_pipeline_from(p1)

    bad_rerank = copy.deepcopy(base)
    bad_rerank["rag"]["rerank_top_n"] = bad_rerank["rag"]["top_k"] + 1
    p2 = tmp_path / "bad_rerank.yaml"
    p2.write_text(yaml.safe_dump(bad_rerank), encoding="utf-8")
    with pytest.raises(ValidationError, match="rerank_top_n"):
        load_pipeline_from(p2)

    typo = copy.deepcopy(base)
    typo["unknown_setting"] = 123
    p3 = tmp_path / "typo.yaml"
    p3.write_text(yaml.safe_dump(typo), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_pipeline_from(p3)
    log.info("PASS [2/10]: Invalid overlap, rerank_top_n > top_k, and unknown keys rejected at startup")


def test_deviation_pct_exact_decimal_math():
    """Verify `deviation_pct` computes exact signed `Decimal` percentages including zero references."""
    log.info("--- [3/10] deviation_pct signed decimal calculations including zero reference ---")
    cases = [
        (Decimal("105"), Decimal("100"), Decimal("5.0000")),
        (Decimal("95"), Decimal("100"), Decimal("-5.0000")),
        (Decimal("10.50"), Decimal("10.00"), Decimal("5.0000")),
        (Decimal("0"), Decimal("0"), Decimal("0")),
        (Decimal("5"), Decimal("0"), Decimal("100")),
    ]
    for inv_v, ref_v, expected in cases:
        actual = deviation_pct(inv_v, ref_v)
        log.info("  deviation_pct(%s vs %s) -> %s%%", inv_v, ref_v, actual)
        assert actual == expected
    log.info("PASS [3/10]: deviation_pct calculations exact")


def test_clean_invoice_produces_zero_findings():
    """Verify a complete, arithmetically valid invoice with high OCR confidence yields no findings."""
    log.info("--- [4/10] Clean invoice passes all data validation checks ---")
    inv = _clean_invoice()
    findings = validate_invoice_data(inv, load_rules(), load_pipeline(), ocr_confidence=92.5)
    log.info("  findings=%d", len(findings))
    assert findings == []
    log.info("PASS [4/10]: Clean invoice produced 0 data discrepancies")


def test_missing_required_header_and_line_fields():
    """Verify missing header/line fields produce `FLAG` findings and empty line items trigger review.

    Clears required header and line-item values to check `missing_required_field` entries, then
    empties `line_items` to verify `no_line_items` escalates to `Action.MANUAL_REVIEW`.
    """
    log.info("--- [5/10] Missing required header fields, missing line fields, and empty line items ---")
    rules, pipe = load_rules(), load_pipeline()

    # Missing header fields & missing line item fields
    data = copy.deepcopy(CLEAN_INVOICE)
    data["header"]["invoice_no"] = None
    data["header"]["vendor_id"] = None
    data["line_items"][0]["item_code"] = None
    data["line_items"][1]["description"] = ""
    findings = validate_invoice_data(ExtractedInvoice.model_validate(data), rules, pipe, ocr_confidence=None)
    missing = [(d.field_name, d.line_no, d.action) for d in findings if d.check_code == "missing_required_field"]
    log.info("  missing_required_field findings: %s", missing)
    assert ("invoice_no", None, Action.FLAG) in missing
    assert ("vendor_id", None, Action.FLAG) in missing
    assert ("item_code", 1, Action.FLAG) in missing
    assert ("description", 2, Action.FLAG) in missing

    # No line items at all
    no_lines = copy.deepcopy(CLEAN_INVOICE)
    no_lines["header"]["vendor_id"] = "VEND-004"
    no_lines["line_items"] = []
    f_empty = validate_invoice_data(ExtractedInvoice.model_validate(no_lines), rules, pipe, ocr_confidence=None)
    assert any(d.check_code == "no_line_items" and d.action == Action.MANUAL_REVIEW for d in f_empty)
    log.info("PASS [5/10]: Missing header/line fields (flag) and empty line items (manual_review) caught")


def test_invalid_data_type_and_invalid_currency():
    """Verify unaccepted currencies trigger `REJECT` and `extras.invalid_fields` trigger `FLAG`."""
    log.info("--- [6/10] Unreadable invalid_fields (flag) and unaccepted currency (reject) ---")
    rules, pipe = load_rules(), load_pipeline()
    data = copy.deepcopy(CLEAN_INVOICE)
    data["header"].update(vendor_id="VEND-004", currency="CHF")
    data["extras"] = {"invalid_fields": {"header.invoice_date": "not-a-date", "line_items[1].qty": "forty"}}

    findings = validate_invoice_data(ExtractedInvoice.model_validate(data), rules, pipe, ocr_confidence=None)
    by_code = {d.check_code: d for d in findings}
    log.info("  detected check_codes: %s", [(d.check_code, d.field_name, d.action.value) for d in findings])
    assert by_code["invalid_currency"].action == Action.REJECT
    assert by_code["invalid_currency"].invoice_value == "CHF"
    bad_types = [d for d in findings if d.check_code == "invalid_data_type"]
    assert len(bad_types) == 2 and all(d.action == Action.FLAG for d in bad_types)
    log.info("PASS [6/10]: Unaccepted currency -> reject; unreadable data types -> flag")


def test_arithmetic_checks_and_rounding_tolerance_boundary():
    """Verify line, subtotal, and total arithmetic checks honor the 0.05 rounding tolerance boundary.

    Confirms deltas within `<= 0.05` pass without findings while larger discrepancies emit
    `line_total_mismatch`, `subtotal_mismatch`, and `total_mismatch` with `Action.MANUAL_REVIEW`.
    """
    log.info("--- [7/10] Per-line, subtotal, and total arithmetic checks with 0.05 tolerance boundary ---")
    rules, pipe = load_rules(), load_pipeline()

    # Within 0.05 tolerance -> passes cleanly
    ok_data = copy.deepcopy(CLEAN_INVOICE)
    ok_data["header"].update(vendor_id="VEND-004", subtotal="1600.04", total_amount="1760.08")
    ok_data["line_items"][0]["total"] = "1000.04"
    ok_findings = validate_invoice_data(ExtractedInvoice.model_validate(ok_data), rules, pipe, ocr_confidence=None)
    assert ok_findings == []
    log.info("  within 0.05 rounding tolerance -> 0 findings")

    # Beyond 0.05 tolerance -> triggers all 3 arithmetic discrepancies
    bad_data = copy.deepcopy(CLEAN_INVOICE)
    bad_data["header"].update(vendor_id="VEND-004", subtotal="1700.00", total_amount="1950.00")
    bad_data["line_items"][0]["total"] = "1050.00"  # 40*25 = 1000 != 1050
    bad_findings = validate_invoice_data(ExtractedInvoice.model_validate(bad_data), rules, pipe, ocr_confidence=None)
    codes = {d.check_code: d.action for d in bad_findings}
    log.info("  beyond tolerance findings: %s", [(d.check_code, d.invoice_value, d.erp_value) for d in bad_findings])
    assert codes["line_total_mismatch"] == Action.MANUAL_REVIEW
    assert codes["subtotal_mismatch"] == Action.MANUAL_REVIEW
    assert codes["total_mismatch"] == Action.MANUAL_REVIEW
    log.info("PASS [7/10]: Rounding boundary (<=0.05) and arithmetic mismatch detection (>0.05) verified")


def test_total_mismatch_when_subtotal_missing_uses_lines_sum():
    """Verify grand-total validation sums line items when `header.subtotal` is omitted."""
    log.info("--- [8/10] Total check falls back to sum(line_items) when header.subtotal is None ---")
    rules, pipe = load_rules(), load_pipeline()
    data = copy.deepcopy(CLEAN_INVOICE)
    data["header"].update(vendor_id="VEND-004", subtotal=None, tax_amount="160.00", total_amount="1800.00")
    findings = validate_invoice_data(ExtractedInvoice.model_validate(data), rules, pipe, ocr_confidence=None)
    assert any(d.check_code == "total_mismatch" and d.erp_value == "1760.00" for d in findings)
    log.info("PASS [8/10]: Total mismatch computed accurately from line sum when subtotal omitted")


def test_date_validations_future_and_due_before_invoice():
    """Verify future `invoice_date` and `due_date < invoice_date` both emit `invalid_dates` flags."""
    log.info("--- [9/10] Date validation catches future invoice_date and due_date < invoice_date ---")
    rules, pipe = load_rules(), load_pipeline()
    future = date.today() + timedelta(days=10)
    inv_future = _clean_invoice(invoice_date=future.isoformat(), due_date=(future - timedelta(days=5)).isoformat())
    findings = validate_invoice_data(inv_future, rules, pipe, ocr_confidence=None)
    date_msgs = [d.message for d in findings if d.check_code == "invalid_dates"]
    log.info("  invalid_dates messages: %s", date_msgs)
    assert len(date_msgs) == 2
    assert any("in the future" in m for m in date_msgs)
    assert any("before invoice date" in m for m in date_msgs)
    assert all(d.action == Action.FLAG for d in findings if d.check_code == "invalid_dates")
    log.info("PASS [9/10]: Future invoice date and inverted due date flagged cleanly")


def test_ocr_confidence_threshold_boundary():
    """Verify OCR confidence boundary passes at 60.0 and emits `low_ocr_confidence` flag at 59.9."""
    log.info("--- [10/10] OCR confidence check boundary (<60 flagged, >=60 passes) ---")
    rules, pipe = load_rules(), load_pipeline()
    inv = _clean_invoice()

    pass_60 = validate_invoice_data(inv, rules, pipe, ocr_confidence=60.0)
    fail_59 = validate_invoice_data(inv, rules, pipe, ocr_confidence=59.9)
    log.info("  ocr=60.0 -> %d findings | ocr=59.9 -> %s", len(pass_60), [d.check_code for d in fail_59])
    assert pass_60 == []
    assert len(fail_59) == 1
    assert fail_59[0].check_code == "low_ocr_confidence" and fail_59[0].action == Action.FLAG
    log.info("PASS [10/10]: OCR confidence threshold boundary (60.0) verified")


def test_llm_semantic_review_adds_sanitized_findings_clamps_actions_and_fails_soft(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify hybrid LLM semantic validation sanitizes output, supports opt-out, and fails soft.

    Tests three paths by patching `llm.complete_json`:
      1. Sanitizes overlong check codes, clamps disallowed `reject` actions to `flag`, drops
         duplicates and blank messages, and coerces out-of-range line numbers to `None`.
      2. Skips calling the LLM entirely when `use_llm=False`.
      3. Preserves deterministic findings when the LLM call raises a runtime error.
    """
    log.info("--- [11/11] Hybrid LLM semantic review: sanitization, action clamping, dedupe, cap & fail-soft ---")
    rules, pipe = load_rules(), load_pipeline()
    inv = _clean_invoice()

    # Case 1: LLM returns semantic anomalies including a disallowed 'reject' action,
    # an overlong check_code (>64 chars), an out-of-range line_no, a duplicate, and a blank message.
    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw):
        assert "Loyalty discount" in prompt
        return {
            "findings": [
                {
                    "check_code": "Unmapped Charge!!! " + "x" * 80,
                    "field_name": "total_amount",
                    "line_no": None,
                    "invoice_value": "1760.00",
                    "expected_value": "1710.00",
                    "action": "reject",  # disallowed -> clamped to default_action ('flag')
                    "message": "Invoice text lists a 50.00 EUR loyalty discount omitted from header totals.",
                },
                {
                    "check_code": "llm_duplicate_line",
                    "field_name": "description",
                    "line_no": 2,
                    "invoice_value": "Safety vests",
                    "expected_value": None,
                    "action": "manual_review",
                    "message": "Line 2 may duplicate an earlier shipment charge referenced in the notes.",
                },
                {
                    "check_code": "llm_duplicate_line",  # duplicate key -> skipped
                    "field_name": "description",
                    "line_no": 2,
                    "action": "flag",
                    "message": "Duplicate entry should be dropped.",
                },
                {
                    "check_code": "llm_bad_line_index",
                    "field_name": "qty",
                    "line_no": 999,  # out of range -> coerced to None
                    "action": "info",
                    "message": "Informational note about delivery terms.",
                },
                {"check_code": "llm_empty_msg", "action": "flag", "message": "   "},  # blank -> dropped
            ]
        }

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    findings = validate_invoice_data(
        inv, rules, pipe, ocr_confidence=95.0,
        english_text="Invoice RE-2025-004\nLoyalty discount: -50.00 EUR",
    )
    assert len(findings) == 3
    assert all(d.source == "data" for d in findings)
    assert findings[0].check_code.startswith("llm_") and len(findings[0].check_code) <= 64
    assert findings[0].action == Action.FLAG  # reject clamped to default_action
    assert findings[0].erp_value == "1710.00"
    assert findings[1].check_code == "llm_duplicate_line" and findings[1].action == Action.MANUAL_REVIEW
    assert findings[2].check_code == "llm_bad_line_index" and findings[2].line_no is None and findings[2].action == Action.INFO

    # Case 2: use_llm=False skips LLM completely
    called = {"n": 0}
    monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: (called.__setitem__("n", called["n"] + 1), {"findings": []})[1])
    assert validate_invoice_data(inv, rules, pipe, ocr_confidence=95.0, use_llm=False) == []
    assert called["n"] == 0

    # Case 3: LLM outage fails soft and keeps deterministic findings intact
    def broken_llm(*a, **kw):
        raise RuntimeError("Bedrock unavailable")

    monkeypatch.setattr(llm, "complete_json", broken_llm)
    bad_inv = _clean_invoice(currency="CHF")
    res_fallback = validate_invoice_data(bad_inv, rules, pipe, ocr_confidence=95.0)
    assert [d.check_code for d in res_fallback] == ["invalid_currency"]
    log.info("PASS [11/11]: Hybrid LLM data validation sanitization, clamping, opt-out & fail-soft verified")
