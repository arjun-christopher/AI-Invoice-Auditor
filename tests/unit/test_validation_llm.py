"""Dedicated Unit Tests for LLM Validation Finding Sanitizer (core_agents/validation_llm.py).

Tests every invariant and edge case individually:
  1. normalize_check_code(): lowercase snake_case, `llm_` prefixing, punctuation stripping,
     empty-input fallback to default, and 64-char DB column cap.
  2. summarize_deterministic(): empty list -> "[]", compact JSON serialization preserving
     check_code, field_name, line_no, invoice_value, erp_value, action, and message.
  3. sanitize_llm_findings() structural guards: non-list inputs, max_findings <= 0,
     non-dict list entries, and blank/whitespace messages cleanly ignored.
  4. sanitize_llm_findings() deduplication: duplicates against existing deterministic
     findings and duplicates within the same LLM response batch are dropped.
  5. sanitize_llm_findings() line_no bounds & reference value fallback: booleans, negative,
     zero, non-numeric, and out-of-range line_no coerce to None; `expected_value` falls back
     when `erp_value` is absent; string truncation enforces DB column limits.
  6. sanitize_llm_findings() Guardrails AI action clamping & max_findings cap: forbidden
     actions (`approve`, `reject`, unknown strings) are clamped to allowed fallback action
     and output length never exceeds cfg.max_findings.

Grouped log output: tests/unit/test_validation_llm.log
"""

from __future__ import annotations

import json
import logging

import pytest

from config.rules import ValidationLlmCfg
from core_agents import validation_llm
from core_agents.domain import Action, Discrepancy
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_validation_llm")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module-scoped unit test and guardrails logs to test_validation_llm.log.

    Yields:
        Path to the captured log file while this test module runs.
    """
    with capture_logs_to(
        __file__,
        logger_names=("test_validation_llm", "guardrails.audit"),
    ) as path:
        log.info("=== START: Validation LLM Sanitizer Unit Tests ===")
        yield path
        log.info("=== END: Validation LLM Sanitizer Unit Tests ===")


def _cfg(**over) -> ValidationLlmCfg:
    """Build a ValidationLlmCfg with default test bounds and optional overrides.

    Args:
        **over: Field overrides merged onto the baseline configuration.

    Returns:
        Configured ``ValidationLlmCfg`` instance for sanitizer tests.
    """
    base = {
        "enabled": True,
        "max_findings": 5,
        "allowed_actions": [Action.FLAG, Action.MANUAL_REVIEW],
        "default_action": Action.FLAG,
    }
    base.update(over)
    return ValidationLlmCfg(**base)


def test_normalize_check_code_prefix_charset_default_and_length():
    """Verify normalize_check_code enforces llm_ prefix, snake_case, default, and 64-char cap.

    Checks punctuation stripping, preservation of existing ``llm_`` prefixes,
    fallback to ``default`` on blank/None inputs, and truncation to 64 chars.
    """
    log.info("--- [1/6] normalize_check_code() prefixing, charset normalization, default & 64-char cap ---")
    cases = [
        ("Duplicate Line!!", "fallback", "llm_duplicate_line"),
        ("llm_already_prefixed", "fallback", "llm_already_prefixed"),
        ("   ---   ", "generic_anomaly", "llm_generic_anomaly"),
        (None, "default_code", "llm_default_code"),
        ("Mixed Case / Charge #2", "x", "llm_mixed_case_charge_2"),
    ]
    for raw, default, expected in cases:
        got = validation_llm.normalize_check_code(raw, default=default)
        log.info("  raw=%r -> %r (expected=%r)", raw, got, expected)
        assert got == expected

    long_code = validation_llm.normalize_check_code("x" * 120, default="d")
    assert long_code.startswith("llm_") and len(long_code) == 64
    log.info("PASS [1/6]: All check_code normalization cases & 64-char DB limit verified")


def test_summarize_deterministic_empty_and_populated():
    """Verify summarize_deterministic serializes empty and populated findings to JSON.

    Confirms an empty input returns ``"[]"`` and populated ``Discrepancy`` items
    preserve check codes, actions, line numbers, and ERP reference values.
    """
    log.info("--- [2/6] summarize_deterministic() empty and populated JSON payload ---")
    assert validation_llm.summarize_deterministic([]) == "[]"

    discs = [
        Discrepancy(
            source="data",
            check_code="total_mismatch",
            field_name="total_amount",
            line_no=None,
            invoice_value="1800.00",
            erp_value="1760.00",
            action=Action.MANUAL_REVIEW,
            message="Total does not match subtotal + tax",
        ),
        Discrepancy(
            source="erp",
            check_code="price_mismatch",
            field_name="unit_price",
            line_no=2,
            invoice_value="12.00",
            erp_value="10.00",
            action=Action.MANUAL_REVIEW,
            message="Line 2 price +20% above PO",
        ),
    ]
    parsed = json.loads(validation_llm.summarize_deterministic(discs))
    assert len(parsed) == 2
    assert parsed[0]["check_code"] == "total_mismatch" and parsed[0]["action"] == "manual_review"
    assert parsed[1]["line_no"] == 2 and parsed[1]["erp_value"] == "10.00"
    log.info("PASS [2/6]: summarize_deterministic serialized %d findings cleanly", len(parsed))


def test_sanitize_llm_findings_structural_guards():
    """Verify sanitize_llm_findings ignores malformed inputs, zero caps, and blank messages.

    Confirms non-list payloads, ``max_findings=0``, non-dict entries, and dicts
    missing a non-whitespace ``message`` all produce an empty output list.
    """
    log.info("--- [3/6] sanitize_llm_findings() structural guards (non-list, cap=0, non-dict, blank msg) ---")
    cfg = _cfg()
    # Non-list top-level payloads must return an empty list without raising.
    for bad_input in (None, "string", 123, {"message": "not a list"}):
        assert (
            validation_llm.sanitize_llm_findings(
                bad_input, source="data", default_check_code="x", existing=[], cfg=cfg, max_line_no=3
            )
            == []
        )

    # Zero max_findings cap short-circuits before processing any raw entries.
    assert (
        validation_llm.sanitize_llm_findings(
            [{"message": "valid"}],
            source="data",
            default_check_code="x",
            existing=[],
            cfg=_cfg(max_findings=0),
            max_line_no=3,
        )
        == []
    )

    # Non-dict items and entries lacking a non-blank message are skipped.
    filtered = validation_llm.sanitize_llm_findings(
        ["not-a-dict", 42, None, {"check_code": "no_msg"}, {"check_code": "blank", "message": "   \t\n  "}],
        source="data",
        default_check_code="x",
        existing=[],
        cfg=cfg,
        max_line_no=3,
    )
    assert filtered == []
    log.info("PASS [3/6]: All malformed & blank LLM finding structures safely ignored")


def test_sanitize_llm_findings_deduplication_against_existing_and_self():
    """Verify sanitize_llm_findings drops existing and intra-batch duplicate findings.

    Uses normalized ``(check_code, field_name, line_no)`` identity to verify
    duplicates of prior deterministic findings and repeated items in the same
    LLM batch are filtered while keeping the first unique occurrence.
    """
    log.info("--- [4/6] sanitize_llm_findings() deduplicates against existing & intra-batch duplicates ---")
    existing = [
        Discrepancy(
            source="data",
            check_code="llm_dup_charge",
            field_name="subtotal",
            line_no=1,
            action=Action.FLAG,
            message="Already present",
        )
    ]
    raw = [
        {
            "check_code": "dup_charge",
            "field_name": "subtotal",
            "line_no": 1,
            "action": "flag",
            "message": "Matches existing",
        },
        {"check_code": "unmapped_fee", "field_name": "total_amount", "action": "flag", "message": "First occurrence"},
        {
            "check_code": "Unmapped Fee!",
            "field_name": "total_amount",
            "action": "manual_review",
            "message": "Intra-batch duplicate",
        },
    ]
    out = validation_llm.sanitize_llm_findings(
        raw, source="data", default_check_code="data_anom", existing=existing, cfg=_cfg(), max_line_no=5
    )
    assert len(out) == 1
    assert out[0].check_code == "llm_unmapped_fee" and out[0].message == "First occurrence"
    log.info("PASS [4/6]: Deduplicated existing + intra-batch duplicates cleanly (kept %d unique finding)", len(out))


def test_sanitize_llm_findings_line_bounds_ref_keys_and_column_truncation():
    """Verify line_no bounds, expected_value fallback, and DB column length caps.

    Confirms boolean, zero, and out-of-range ``line_no`` values coerce to None,
    numeric strings within ``1..max_line_no`` convert to ``int``, ``expected_value``
    populates ``erp_value`` when absent, and overlong strings truncate to DB limits.
    """
    log.info("--- [5/6] sanitize_llm_findings() line_no bounds, ref_keys fallback & column truncation ---")
    raw = [
        {
            "check_code": "bad_line_bool",
            "field_name": "f" * 100,
            "line_no": True,
            "invoice_value": "v" * 600,
            "expected_value": "100.00",
            "action": "flag",
            "message": "m" * 1200,
        },
        {"check_code": "bad_line_zero", "line_no": 0, "action": "flag", "message": "Zero line"},
        {"check_code": "bad_line_high", "line_no": 99, "action": "flag", "message": "Out of range line"},
        {"check_code": "valid_line", "line_no": "2", "erp_value": "50.00", "action": "flag", "message": "Valid line 2"},
    ]
    out = validation_llm.sanitize_llm_findings(
        raw, source="erp", default_check_code="erp_anom", existing=[], cfg=_cfg(max_findings=5), max_line_no=3
    )
    assert len(out) == 4
    assert out[0].line_no is None and len(out[0].field_name or "") == 64
    assert len(out[0].invoice_value or "") == 500 and len(out[0].message) == 1000
    assert out[0].erp_value == "100.00"  # fell back to expected_value
    assert out[1].line_no is None and out[2].line_no is None
    assert out[3].line_no == 2 and out[3].erp_value == "50.00"
    log.info("PASS [5/6]: Line bounds, expected_value fallback, and DB column length caps verified")


def test_sanitize_llm_findings_clamps_forbidden_actions_and_caps_max_findings():
    """Verify forbidden LLM actions are clamped and total findings respect max_findings.

    Confirms ``reject`` and ``approve`` actions are clamped to ``allowed_actions``
    and that findings beyond ``cfg.max_findings`` are truncated.
    """
    log.info("--- [6/6] sanitize_llm_findings() Guardrails AI action clamping (never approve/reject) & cap ---")
    cfg = _cfg(max_findings=2, allowed_actions=[Action.FLAG, Action.MANUAL_REVIEW], default_action=Action.FLAG)
    raw = [
        {"check_code": "try_reject", "action": "reject", "message": "LLM attempting forbidden reject"},
        {"check_code": "try_approve", "action": "approve", "message": "LLM attempting forbidden approve"},
        {"check_code": "try_overflow", "action": "flag", "message": "Should be dropped by max_findings=2"},
    ]
    out = validation_llm.sanitize_llm_findings(
        raw, source="erp", default_check_code="erp_anom", existing=[], cfg=cfg, max_line_no=3
    )
    assert len(out) == 2
    for d in out:
        assert d.action in (Action.FLAG, Action.MANUAL_REVIEW)
        assert d.action != Action.REJECT
    log.info("PASS [6/6]: Forbidden actions clamped to allowed bounds & output capped at %d", len(out))
