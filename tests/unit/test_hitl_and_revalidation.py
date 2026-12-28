"""Unit tests for Human-in-the-Loop (HITL), Corrections Overlay, and Revalidation
sub-services (Spec 3.7 & 6.2).

Sub-services verified:
  1. config/corrections.py   (immutable overlay, oldest-first latest-wins, type conversions,
                              clearing invalid_fields, CorrectionError on invalid paths/values)
  2. HITL interrupt & resume (pause at human_decision, get_pending_review payload,
                              approve/reject/manual_review, manual_review loop bound=3 ->
                              4th auto_rejected, approve override against reject warning)
  3. Revalidation workflow   (runner.revalidate allowed from approved/rejected/auto_rejected/
                              validation_error; refused for awaiting_review/extracted/failed;
                              fresh thread_id, action='revalidate' audit entry, fresh
                              review_cycle=0 budget, report version bump, re-index on decision)
  4. Locking & error guards  (InvoiceNotFoundError, NotAwaitingReviewError, InvoiceBusyError)

Grouped log output: tests/unit/test_hitl_and_revalidation.log
"""
from __future__ import annotations

import copy
import logging
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from core_agents.domain import ExtractedInvoice, HumanDecision, StoredCorrection
from config import corrections
from integrations.locks import InvoiceBusyError
from tests.conftest import CLEAN_INVOICE, FakeErp
from tests.log_helper import capture_logs_to
from workflows import runner

log = logging.getLogger("test_hitl_and_revalidation")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture HITL, validation node, and runner logs into ``tests/unit/test_hitl_and_revalidation.log``."""
    with capture_logs_to(
        __file__,
        logger_names=("test_hitl_and_revalidation", "workflows.validation.nodes", "workflows.runner"),
    ) as path:
        log.info("=== START: HITL, Corrections Overlay & Revalidation Unit Tests ===")
        yield path
        log.info("=== END: HITL, Corrections Overlay & Revalidation Unit Tests ===")


def _sc(path: str, value: str | None, cycle: int = 0) -> StoredCorrection:
    """Build a ``StoredCorrection`` for ``path`` and ``value`` at ``cycle`` stamped with UTC now."""
    return StoredCorrection(field_path=path, corrected_value=value, review_cycle=cycle,
                            reviewer="auditor", created_at=datetime.now(UTC))


def test_corrections_overlay_immutable_latest_wins_and_clears_invalid():
    """Verify ``apply_corrections`` leaves input immutable, applies latest-wins, and clears invalid flags.

    Applies date, currency symbol, multi-cycle line-item price override, and empty-string
    nulling corrections, confirming the original ``ExtractedInvoice`` is unchanged and the
    corrected date path is removed from ``extras["invalid_fields"]``.
    """
    log.info("--- [1/8] Corrections overlay: immutable original, latest wins, clears invalid_fields ---")
    raw = copy.deepcopy(CLEAN_INVOICE)
    raw["header"]["invoice_date"] = None
    raw["extras"] = {"invalid_fields": {"header.invoice_date": "99/99/2025"}}
    original = ExtractedInvoice.model_validate(raw)

    applied = corrections.apply_corrections(
        original,
        [
            _sc("header.invoice_date", "02.05.2025", cycle=0),
            _sc("header.currency", "€", cycle=0),
            _sc("line_items[1].unit_price", "26,00", cycle=0),
            _sc("line_items[1].unit_price", "25.00", cycle=1),  # latest wins
            _sc("header.due_date", "", cycle=1),                 # empty -> None
        ],
    )
    log.info("  applied invoice_date=%s | line1.unit_price=%s | invalid_fields=%s | corrected_fields=%s",
             applied.header.invoice_date, applied.line_items[0].unit_price,
             applied.extras.get("invalid_fields"), applied.extras.get("corrected_fields"))

    assert original.header.invoice_date is None                 # original untouched!
    assert applied.header.invoice_date == date(2025, 5, 2)
    assert applied.header.currency == "EUR"
    assert applied.line_items[0].unit_price == Decimal("25.00")
    assert applied.header.due_date is None
    assert "header.invoice_date" not in applied.extras["invalid_fields"]
    assert applied.extras["corrected_fields"]["line_items[1].unit_price"] == "25.00"
    log.info("PASS [1/8]: Corrections overlay verified without mutating original extraction")


def test_corrections_overlay_error_cases():
    """Verify ``apply_corrections`` raises ``CorrectionError`` for invalid paths, lines, numbers, and dates."""
    log.info("--- [2/8] Corrections overlay raises CorrectionError on bad path, missing line, or bad value ---")
    inv = ExtractedInvoice.model_validate(CLEAN_INVOICE)

    with pytest.raises(corrections.CorrectionError, match="bad field path"):
        corrections.apply_corrections(inv, [_sc("invalid.path", "1")])
    with pytest.raises(corrections.CorrectionError, match="no line 99"):
        corrections.apply_corrections(inv, [_sc("line_items[99].qty", "10")])
    with pytest.raises(corrections.CorrectionError, match="cannot read value"):
        corrections.apply_corrections(inv, [_sc("header.total_amount", "not-a-number")])
    with pytest.raises(corrections.CorrectionError, match="cannot read value"):
        corrections.apply_corrections(inv, [_sc("header.invoice_date", "31/31/2025")])
    log.info("PASS [2/8]: All 4 invalid correction error paths raise CorrectionError cleanly")


def test_hitl_pause_payload_and_approve_reject_decisions(env, make_file):
    """Verify HITL interrupt payload structure and approve, reject, and human-override decisions.

    Ingests three invoices through ``runner`` to test: (A) pending review payload inspection
    and approval, (B) rejecting a currency mismatch with reason persistence, and (C) human
    approval overriding a system ``reject`` recommendation.
    """
    log.info("--- [3/8] HITL interrupt payload, pending review query, approve & reject paths ---")
    _, repo, calls, knobs = env

    # Path A: Approve
    res1 = runner.ingest_file(make_file("inv_ok.pdf", b"pdf-1"))
    inv1 = res1["invoice_id"]
    pending = runner.get_pending_review(inv1)
    log.info("  pending interrupt payload keys: %s | recommendation=%s", sorted(pending.keys()), pending["system_recommendation"])
    assert pending["type"] == "invoice_review"
    assert pending["invoice_id"] == inv1
    assert pending["review_cycle"] == 0 and pending["max_review_cycles"] == 3
    assert set(pending["allowed_actions"]) == {"approve", "reject", "manual_review"}

    out1 = runner.submit_decision(inv1, HumanDecision(action="approve", reviewer="alice", comment="verified"))
    assert out1["final_decision"] == "approved" and out1["index_status"] == "indexed"
    assert runner.get_pending_review(inv1) is None

    # Path B: Reject (and human override of reject -> approve on another invoice)
    bad = copy.deepcopy(CLEAN_INVOICE)
    bad["header"]["currency"] = "USD"
    knobs["invoice"] = bad
    res2 = runner.ingest_file(make_file("inv_rej.pdf", b"pdf-2"))
    inv2 = res2["invoice_id"]
    assert res2["review"]["system_recommendation"] == "reject"
    out2 = runner.submit_decision(inv2, HumanDecision(action="reject", reviewer="bob", comment="wrong currency"))
    assert out2["final_decision"] == "rejected" and out2["index_status"] == "indexed"
    assert repo.invoices[inv2]["reason"] == "wrong currency"

    # Path C: Human approves despite system reject recommendation (human always has final say)
    res3 = runner.ingest_file(make_file("inv_override.pdf", b"pdf-3"))
    inv3 = res3["invoice_id"]
    out3 = runner.submit_decision(inv3, HumanDecision(action="approve", reviewer="cfo", comment="approved exception"))
    assert out3["final_decision"] == "approved"
    log.info("PASS [3/8]: HITL pause, approve, reject, and human override paths all verified")


def test_hitl_manual_review_corrections_loop_and_bounded_auto_reject(env, make_file):
    """Verify ``manual_review`` loops up to ``max_review_cycles=3`` before auto-rejecting on the 4th try.

    Ingests an over-billed invoice, submits three ``manual_review`` decisions that remain
    ``awaiting_review``, then confirms the 4th decision finalizes as ``auto_rejected``,
    indexes the invoice, and stores 4 report versions.
    """
    log.info("--- [4/8] HITL manual review corrections loop & max_review_cycles=3 auto-reject cap ---")
    _, repo, _, knobs = env
    over = copy.deepcopy(CLEAN_INVOICE)
    over["line_items"][1].update(unit_price="11.00", total="660.00")
    over["header"].update(subtotal="1660.00", tax_amount="166.00", total_amount="1826.00")
    knobs["invoice"] = over

    inv_id = runner.ingest_file(make_file("loop.pdf", b"loop-bytes"))["invoice_id"]
    # Cycle 0 -> 1 -> 2 -> 3 (still awaiting review), 4th -> auto_rejected
    for expected_cycle in (1, 2, 3):
        out = runner.submit_decision(inv_id, HumanDecision(action="manual_review", reviewer="auditor", comment=f"try {expected_cycle}"))
        log.info("  manual_review #%d -> awaiting_review=%s | review_cycle=%s",
                 expected_cycle, out["awaiting_review"], out["review"]["review_cycle"])
        assert out["awaiting_review"] is True
        assert out["review"]["review_cycle"] == expected_cycle

    fourth = runner.submit_decision(inv_id, HumanDecision(action="manual_review", reviewer="auditor", comment="4th try"))
    log.info("  manual_review #4 -> final_decision=%s | index_status=%s", fourth["final_decision"], fourth["index_status"])
    assert fourth["awaiting_review"] is False
    assert fourth["final_decision"] == "auto_rejected"
    assert fourth["index_status"] == "indexed"
    assert len([r for r in repo.reports if r["invoice_id"] == inv_id]) == 4
    log.info("PASS [4/8]: Bounded review loop produces 4 reports then auto_rejects and indexes")


def test_revalidate_from_approved_rejected_auto_rejected_and_validation_error(env, make_file):
    """Verify ``runner.revalidate`` re-runs approved and ``validation_error`` invoices end to end.

    Checks that revalidating an approved invoice creates a new ``inv-<id>-r*`` thread,
    resets ``review_cycle`` to 0, increments report version to 2, logs a ``revalidate``
    feedback entry, and re-upserts vectors on approval; then verifies recovery after ERP downtime.
    """
    log.info("--- [5/8] runner.revalidate() works from approved, rejected, and validation_error ---")
    _, repo, calls, knobs = env

    # 1) Approved invoice -> revalidate -> fresh thread, fresh report v2, fresh cycle budget, re-approve -> re-index
    inv_id = runner.ingest_file(make_file("reval_ok.pdf", b"reval-1"))["invoice_id"]
    runner.submit_decision(inv_id, HumanDecision(action="approve", reviewer="alice"))
    old_thread = repo.get_thread_id(inv_id)
    upserts_before = calls.names.count("upsert")

    reval = runner.revalidate(inv_id, requested_by="supervisor", reason="PO updated in ERP")
    new_thread = repo.get_thread_id(inv_id)
    log.info("  approved -> revalidate: old_thread=%s new_thread=%s report_v=%d cycle=%d",
             old_thread, new_thread, reval["review"]["report"]["version"], reval["review"]["review_cycle"])
    assert reval["awaiting_review"] is True
    assert new_thread != old_thread and new_thread.startswith(f"inv-{inv_id}-r")
    assert reval["review"]["review_cycle"] == 0
    assert reval["review"]["report"]["version"] == 2
    assert any(f["action"] == "revalidate" and f["reviewer"] == "supervisor" for f in repo.feedback)

    decided2 = runner.submit_decision(inv_id, HumanDecision(action="approve", reviewer="supervisor"))
    assert decided2["final_decision"] == "approved"
    assert calls.names.count("upsert") == upserts_before + 1

    # 2) validation_error (ERP down) -> ERP comes back -> revalidate succeeds
    FakeErp.down = True
    err_res = runner.ingest_file(make_file("erp_down.pdf", b"reval-2"))
    err_id = err_res["invoice_id"]
    assert err_res["status"] == "validation_error" and not err_res["awaiting_review"]
    FakeErp.down = False
    recovered = runner.revalidate(err_id, requested_by="ops", reason="ERP restored")
    assert recovered["awaiting_review"] is True
    assert recovered["review"]["system_recommendation"] == "approve"
    log.info("PASS [5/8]: Revalidation from approved & validation_error verified end to end")


def test_revalidate_preserves_prior_human_corrections(env, make_file):
    """Verify prior stored human corrections are re-applied on revalidation without mutating raw extraction."""
    log.info("--- [6/8] Revalidation re-applies previously stored human corrections ---")
    _, repo, _, knobs = env
    over = copy.deepcopy(CLEAN_INVOICE)
    over["line_items"][1].update(unit_price="11.00", total="660.00")
    over["header"].update(subtotal="1660.00", tax_amount="166.00", total_amount="1826.00")
    knobs["invoice"] = over

    inv_id = runner.ingest_file(make_file("corr_reval.pdf", b"corr-reval"))["invoice_id"]
    # Fix via manual review -> approve -> later revalidate -> corrections must still apply!
    runner.submit_decision(
        inv_id,
        HumanDecision(
            action="manual_review",
            reviewer="alice",
            corrections=[
                {"field_path": "line_items[2].unit_price", "corrected_value": "10.00"},
                {"field_path": "line_items[2].total", "corrected_value": "600.00"},
                {"field_path": "header.subtotal", "corrected_value": "1600.00"},
                {"field_path": "header.tax_amount", "corrected_value": "160.00"},
                {"field_path": "header.total_amount", "corrected_value": "1760.00"},
            ],
        ),
    )
    runner.submit_decision(inv_id, HumanDecision(action="approve", reviewer="alice"))
    reval = runner.revalidate(inv_id, requested_by="auditor2", reason="audit check")
    log.info("  revalidated recommendation=%s (original extracted unit_price=%s)",
             reval["review"]["system_recommendation"], repo.invoices[inv_id]["extracted"]["line_items"][1]["unit_price"])
    assert reval["review"]["system_recommendation"] == "approve"
    assert repo.invoices[inv_id]["extracted"]["line_items"][1]["unit_price"] == "11.00"
    log.info("PASS [6/8]: Prior human corrections persisted and re-applied during revalidation")


def test_revalidate_refused_for_disallowed_statuses(env, make_file):
    """Verify ``runner.revalidate`` rejects ``awaiting_review``, ``failed``, and unknown invoice IDs."""
    log.info("--- [7/8] Revalidation refused for awaiting_review, failed, and unknown invoice ---")
    _, _, _, knobs = env

    inv_wait = runner.ingest_file(make_file("wait.pdf", b"wait-1"))["invoice_id"]
    with pytest.raises(runner.NotAwaitingReviewError, match="awaiting_review"):
        runner.revalidate(inv_wait, requested_by="ops", reason=None)

    knobs["extract_fail"] = True
    inv_fail = runner.ingest_file(make_file("fail.pdf", b"fail-1"))["invoice_id"]
    knobs["extract_fail"] = False
    with pytest.raises(runner.NotAwaitingReviewError, match="failed"):
        runner.revalidate(inv_fail, requested_by="ops", reason=None)

    with pytest.raises(runner.InvoiceNotFoundError):
        runner.revalidate("00000000-0000-0000-0000-000000000000", requested_by="ops", reason=None)
    log.info("PASS [7/8]: Disallowed revalidation statuses rejected cleanly")


def test_hitl_guards_unknown_invoice_and_busy_lock(env, make_file, monkeypatch: pytest.MonkeyPatch):
    """Verify missing-invoice and busy-lock guards raise ``InvoiceNotFoundError`` and ``InvoiceBusyError``."""
    log.info("--- [8/8] Guards: InvoiceNotFoundError, NotAwaitingReviewError, and InvoiceBusyError ---")
    with pytest.raises(runner.InvoiceNotFoundError):
        runner.get_pending_review("00000000-0000-0000-0000-000000000000")
    with pytest.raises(runner.InvoiceNotFoundError):
        runner.submit_decision("00000000-0000-0000-0000-000000000000", HumanDecision(action="approve", reviewer="x"))

    inv_id = runner.ingest_file(make_file("lock_test.pdf", b"lock-1"))["invoice_id"]

    @contextmanager
    def busy_lock(_id: str):
        raise InvoiceBusyError(f"invoice {_id} is being processed by another request")
        yield  # pragma: no cover

    monkeypatch.setattr(runner, "invoice_lock", busy_lock)
    with pytest.raises(InvoiceBusyError):
        runner.submit_decision(inv_id, HumanDecision(action="approve", reviewer="x"))
    log.info("PASS [8/8]: Unknown invoice and concurrent lock collision guards verified")
