"""Validation + human-in-the-loop nodes: glue between the graph and agents/."""
from __future__ import annotations

import logging
import uuid
from typing import Any

from langgraph.types import interrupt

from config.config import get_settings
from integrations import repositories as repo
from workflows.common import guarded
from agents.domain import Discrepancy, ExtractedInvoice, FinalDecision, HumanAction, HumanDecision, InvoiceStatus, Recommendation
# aliased: the node functions below reuse these names
from agents import business_validation as erp_svc
from agents import reporting
from config import corrections
from agents import data_validation as data_svc
from integrations.erp_client import ErpClient
from config.rules import load_pipeline, load_rules

log = logging.getLogger(__name__)
State = dict[str, Any]
VERR = InvoiceStatus.VALIDATION_ERROR


def _guard(step: str):
    return guarded(step, fail_value=VERR)


@_guard("prepare_validation")
def prepare_validation(state: State) -> State:
    """effective = extracted + all human corrections (+ vendor_id from the PO if missing)."""
    extracted = ExtractedInvoice.model_validate(state["extracted"])
    stored = repo.list_corrections(state["invoice_id"])
    effective = corrections.apply_corrections(extracted, stored)
    with ErpClient() as erp:
        effective = erp_svc.enrich_from_po(effective, erp)
    return {
        "corrections": [c.model_dump(mode="json") for c in stored],
        "effective": effective.model_dump(mode="json"),
        "review_cycle": state.get("review_cycle", 0),
        "human_decision": None,
        "final_decision": None,
        "final_decision_reason": None,
    }


@_guard("data_validation")
def data_validation(state: State) -> State:
    found = data_svc.validate_invoice_data(
        ExtractedInvoice.model_validate(state["effective"]), load_rules(), load_pipeline(),
        ocr_confidence=state.get("ocr_confidence"), english_text=state.get("english_text"))
    log.info("data validation: %d finding(s)", len(found))
    return {"data_discrepancies": [d.model_dump(mode="json") for d in found]}


@_guard("business_validation")
def business_validation(state: State) -> State:
    with ErpClient() as erp:
        found, snapshot = erp_svc.validate_against_erp(
            ExtractedInvoice.model_validate(state["effective"]), erp, load_rules(), load_pipeline())
    log.info("ERP validation: %d finding(s)", len(found))
    return {"erp_discrepancies": [d.model_dump(mode="json") for d in found], "erp_snapshot": snapshot}


@_guard("generate_report")
def generate_report(state: State) -> State:
    rules = load_rules()
    invoice_id = state["invoice_id"]
    found = [Discrepancy.model_validate(d)
             for d in [*state.get("data_discrepancies", []), *state.get("erp_discrepancies", [])]]
    recommendation, reasons = reporting.decide_recommendation(
        found, translation_confidence=state.get("translation_confidence"), rules=rules)
    version = repo.next_report_version(invoice_id)
    report = reporting.build_report(
        invoice_id=invoice_id, version=version, review_cycle=state.get("review_cycle", 0),
        effective=state["effective"], discrepancies=found, erp_snapshot=state.get("erp_snapshot", {}),
        recommendation=recommendation, reasons=reasons, rules=rules,
        extraction_meta={"source_language": state.get("source_language"),
                         "extraction_method": state.get("extraction_method"),
                         "ocr_confidence": state.get("ocr_confidence"),
                         "translation_confidence": state.get("translation_confidence")})
    report["summary"] = reporting.summarize(report)
    json_path, html_path = reporting.write_report_files(
        get_settings().REPORTS_DIR, invoice_id, version, report, reporting.render_html(report))
    report_id = repo.save_report(
        invoice_id=invoice_id, version=version, review_cycle=state.get("review_cycle", 0),
        recommendation=recommendation.value, reasons=reasons, summary=report["summary"], report_json=report,
        json_path=json_path, html_path=html_path, discrepancies=found,
        derived_vendor_id=state["effective"]["header"].get("vendor_id"))
    log.info("report v%d for %s: %s", version, invoice_id, recommendation.value)
    return {
        "status": InvoiceStatus.AWAITING_REVIEW,
        "system_recommendation": recommendation.value,
        "recommendation_reasons": reasons,
        "report": {"report_id": report_id, "version": version, "json_path": json_path,
                   "html_path": html_path, "summary": report["summary"]},
    }


def human_decision(state: State) -> State:
    """PAUSE POINT. Keep this node free of side effects: on resume LangGraph
    re-runs it from the top and interrupt() returns the human's answer."""
    payload = {
        "type": "invoice_review",
        "invoice_id": state["invoice_id"],
        "report": state.get("report"),
        "system_recommendation": state.get("system_recommendation"),
        "recommendation_reasons": state.get("recommendation_reasons", []),
        "discrepancy_count": len(state.get("data_discrepancies", [])) + len(state.get("erp_discrepancies", [])),
        "review_cycle": state.get("review_cycle", 0),
        "max_review_cycles": load_pipeline().review.max_review_cycles,
        "allowed_actions": [a.value for a in HumanAction],
    }
    decision = HumanDecision.model_validate(interrupt(payload))
    return {"human_decision": decision.model_dump(mode="json")}


def route_after_decision(state: State) -> str:
    if HumanAction(state["human_decision"]["action"]) is HumanAction.MANUAL_REVIEW:
        if state.get("review_cycle", 0) >= load_pipeline().review.max_review_cycles:
            return "finalize"                 # limit reached -> auto_rejected
        return "record_feedback"
    return "finalize"


@_guard("record_feedback")
def record_feedback(state: State) -> State:
    d = state["human_decision"]
    repo.insert_human_feedback(
        decision_id=str(uuid.uuid4()), invoice_id=state["invoice_id"],
        report_id=(state.get("report") or {}).get("report_id"), review_cycle=state.get("review_cycle", 0),
        action=HumanAction.MANUAL_REVIEW.value, reviewer=d["reviewer"], comment=d.get("comment"),
        corrections=d.get("corrections", []), effective=state.get("effective"))
    log.info("manual review by %s with %d correction(s); re-validating", d["reviewer"], len(d.get("corrections", [])))
    return {"review_cycle": state.get("review_cycle", 0) + 1, "human_decision": None}


def finalize(state: State) -> State:
    """Not guarded: if the final write fails, the run errors and stays resumable here."""
    d = state["human_decision"]
    action = HumanAction(d["action"])
    if action is HumanAction.APPROVE:
        final, reason, fb_action = FinalDecision.APPROVED, d.get("comment"), "approve"
    elif action is HumanAction.REJECT:
        final, reason, fb_action = FinalDecision.REJECTED, d.get("comment"), "reject"
    else:
        final, fb_action = FinalDecision.AUTO_REJECTED, "auto_reject"
        reason = f"review limit reached: more than {load_pipeline().review.max_review_cycles} manual reviews"
    repo.insert_human_feedback(
        decision_id=str(uuid.uuid4()), invoice_id=state["invoice_id"],
        report_id=(state.get("report") or {}).get("report_id"), review_cycle=state.get("review_cycle", 0),
        action=fb_action, reviewer=d["reviewer"], comment=d.get("comment"), corrections=[], effective=None)
    repo.set_final_decision(invoice_id=state["invoice_id"], decision=final.value, reason=reason)
    if final is FinalDecision.APPROVED and state.get("system_recommendation") == Recommendation.REJECT:
        log.warning("invoice %s approved by %s against a REJECT recommendation", state["invoice_id"], d["reviewer"])
    log.info("invoice %s final decision: %s", state["invoice_id"], final.value)
    return {"status": InvoiceStatus(final.value), "final_decision": final.value, "final_decision_reason": reason}


def validation_failed(state: State) -> State:
    err = (state.get("errors") or [{"step": "?", "message": "unknown"}])[-1]
    log.error("validation failed for %s at %s: %s", state.get("invoice_id"), err["step"], err["message"])
    try:
        repo.mark_validation_error(invoice_id=state["invoice_id"], step=err["step"], message=err["message"])
    except Exception:  # noqa: BLE001
        log.exception("could not mark validation_error for %s", state.get("invoice_id"))
    return {"status": VERR}
