"""Validation + human-in-the-loop nodes: delegates read/validate/report-synthesis
to Google ADK ``adk-validation-agent`` over A2A SSE when ``A2A_ENABLED`` and
``A2A_VALIDATION_ENABLED`` are true (falling back cleanly to local FastMCP calls
ONLY on transient A2A transport errors when ``A2A_FALLBACK_LOCAL=true``), while
keeping atomic DB commits (``val.persist_report_and_invalidate``), LangGraph's
``interrupt()``, and the bounded 3-cycle HITL loop completely inside LangGraph."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from langgraph.types import interrupt

from a2a_servers.common.errors import A2ATransportError
from config.config import get_settings
from config.rules import load_pipeline_via_mcp
from core_agents.domain import FinalDecision, HumanAction, HumanDecision, InvoiceStatus, Recommendation
from integrations import a2a_client, mcp_client
from integrations import repositories as repo
from integrations.erp_client import ErpClient  # noqa: F401 - preserved for test monkeypatching
from workflows.common import guarded

log = logging.getLogger(__name__)
State = dict[str, Any]
VERR = InvoiceStatus.VALIDATION_ERROR


def _guard(step: str):
    """Build a node error-guard decorator that transitions status to ``VALIDATION_ERROR`` on failure."""
    return guarded(step, fail_value=VERR)


def _ctx(state: State) -> dict[str, Any]:
    """Build the MCP call context dict containing ``invoice_id`` and ``thread_id``."""
    return {
        "invoice_id": state.get("invoice_id") or "",
        "thread_id": state.get("graph_thread_id") or "",
    }


@_guard("prepare_validation")
def prepare_validation(state: State) -> State:
    """effective = extracted + all human corrections (+ vendor_id from the PO if missing).

    When ``A2A_ENABLED`` and ``A2A_VALIDATION_ENABLED`` are true, delegates the entire
    read-validate-build pipeline to ``adk-validation-agent`` over A2A SSE and caches
    the verified ``a2a_validation_bundle`` for downstream nodes, while LangGraph retains
    sole ownership of atomic DB commits and ``interrupt()``.
    """
    s = get_settings()
    if s.A2A_ENABLED and s.A2A_VALIDATION_ENABLED:
        try:
            bundle = a2a_client.validate_invoice_via_a2a(
                invoice_id=state["invoice_id"],
                extracted=state["extracted"],
                english_text=state.get("english_text") or "",
                ocr_confidence=state.get("ocr_confidence"),
                source_language=state.get("source_language"),
                translation_confidence=state.get("translation_confidence"),
                extraction_method=state.get("extraction_method"),
                review_cycle=state.get("review_cycle", 0),
                thread_id=state.get("graph_thread_id"),
            )
            return {
                "corrections": bundle.get("corrections", []),
                "effective": bundle["effective"],
                "review_cycle": state.get("review_cycle", 0),
                "human_decision": None,
                "final_decision": None,
                "final_decision_reason": None,
                "a2a_validation_bundle": bundle,
            }
        except A2ATransportError as exc:
            if not s.A2A_FALLBACK_LOCAL:
                raise
            log.warning(
                "event=a2a_validation_local_fallback invoice_id=%s reason=%s",
                state.get("invoice_id"),
                exc,
            )

    res = mcp_client.call_tool(
        "validation",
        "val.apply_human_corrections",
        {
            "invoice_id": state["invoice_id"],
            "extracted": state["extracted"],
            "enrich_from_erp": True,
        },
        agent_role="validation_prep_agent",
        context=_ctx(state),
    )
    return {
        "corrections": res.get("corrections", []),
        "effective": res["effective"],
        "review_cycle": state.get("review_cycle", 0),
        "human_decision": None,
        "final_decision": None,
        "final_decision_reason": None,
        "a2a_validation_bundle": None,
    }


@_guard("data_validation")
def data_validation(state: State) -> State:
    """Run deterministic and semantic invoice data checks, reusing cached A2A findings when present."""
    bundle = state.get("a2a_validation_bundle")
    if isinstance(bundle, dict) and "data_discrepancies" in bundle:
        found = list(bundle.get("data_discrepancies") or [])
        log.info("data validation (via A2A google-adk): %d finding(s)", len(found))
        return {"data_discrepancies": found}

    res = mcp_client.call_tool(
        "validation",
        "val.check_invoice_data",
        {
            "effective": state["effective"],
            "ocr_confidence": state.get("ocr_confidence"),
            "english_text": state.get("english_text"),
        },
        agent_role="data_validation_agent",
        context=_ctx(state),
    )
    found = res.get("discrepancies", [])
    log.info("data validation: %d finding(s)", len(found))
    return {"data_discrepancies": found}


@_guard("business_validation")
def business_validation(state: State) -> State:
    """Validate effective invoice fields against ERP PO/vendor/SKU records, or reuse the A2A bundle."""
    bundle = state.get("a2a_validation_bundle")
    if isinstance(bundle, dict) and "business_discrepancies" in bundle:
        found = list(bundle.get("business_discrepancies") or [])
        log.info("ERP validation (via A2A google-adk): %d finding(s)", len(found))
        return {
            "erp_discrepancies": found,
            "erp_snapshot": dict(bundle.get("erp_snapshot") or {}),
        }

    res = mcp_client.call_tool(
        "validation",
        "val.validate_against_erp",
        {"effective": state["effective"]},
        agent_role="business_validation_agent",
        context=_ctx(state),
    )
    found = res.get("discrepancies", [])
    log.info("ERP validation: %d finding(s)", len(found))
    return {
        "erp_discrepancies": found,
        "erp_snapshot": res.get("erp_snapshot", {}),
    }


@_guard("generate_report")
def generate_report(state: State) -> State:
    """Build (or unpack from A2A) the audit report, atomically persist it in Postgres, and clear the A2A bundle.

    Always invokes ``val.persist_report_and_invalidate`` locally inside LangGraph so DB writes and
    cache invalidation stay atomic before transitioning to ``AWAITING_REVIEW``.
    """
    invoice_id = state["invoice_id"]
    found = [*state.get("data_discrepancies", []), *state.get("erp_discrepancies", [])]
    bundle = state.get("a2a_validation_bundle")
    if isinstance(bundle, dict) and "report" in bundle and "version" in bundle:
        # Unpack pre-synthesized report artifacts produced by the remote ADK validation agent.
        built = {
            "version": int(bundle["version"]),
            "recommendation": bundle["recommendation"],
            "reasons": list(bundle.get("reasons") or []),
            "summary": str(bundle.get("summary") or ""),
            "report": dict(bundle.get("report") or {}),
            "json_path": bundle["json_path"],
            "html_path": bundle["html_path"],
        }
    else:
        built = mcp_client.call_tool(
            "validation",
            "val.decide_and_build_report",
            {
                "invoice_id": invoice_id,
                "review_cycle": state.get("review_cycle", 0),
                "effective": state["effective"],
                "discrepancies": found,
                "erp_snapshot": state.get("erp_snapshot", {}),
                "extraction_meta": {
                    "source_language": state.get("source_language"),
                    "extraction_method": state.get("extraction_method"),
                    "ocr_confidence": state.get("ocr_confidence"),
                    "translation_confidence": state.get("translation_confidence"),
                },
            },
            agent_role="reporting_agent",
            context=_ctx(state),
        )
    # Persist report metadata, discrepancies, and derived vendor_id atomically, invalidating stale caches.
    persisted = mcp_client.call_tool(
        "validation",
        "val.persist_report_and_invalidate",
        {
            "invoice_id": invoice_id,
            "version": built["version"],
            "review_cycle": state.get("review_cycle", 0),
            "recommendation": built["recommendation"],
            "reasons": built["reasons"],
            "summary": built["summary"],
            "report": built["report"],
            "json_path": built["json_path"],
            "html_path": built["html_path"],
            "discrepancies": found,
            "derived_vendor_id": state["effective"]["header"].get("vendor_id"),
        },
        agent_role="reporting_agent",
        context=_ctx(state),
    )
    log.info("report v%d for %s: %s", built["version"], invoice_id, built["recommendation"])
    return {
        "status": InvoiceStatus.AWAITING_REVIEW,
        "system_recommendation": built["recommendation"],
        "recommendation_reasons": built["reasons"],
        "a2a_validation_bundle": None,
        "report": {
            "report_id": persisted["report_id"],
            "version": built["version"],
            "json_path": built["json_path"],
            "html_path": built["html_path"],
            "summary": built["summary"],
        },
    }


def human_decision(state: State) -> State:
    """PAUSE POINT. Keep this node free of side effects: on resume LangGraph
    re-runs it from the top and interrupt() returns the human's answer."""
    max_cycles = load_pipeline_via_mcp(agent_role="hitl_agent", context=_ctx(state)).review.max_review_cycles
    payload = {
        "type": "invoice_review",
        "invoice_id": state["invoice_id"],
        "report": state.get("report"),
        "system_recommendation": state.get("system_recommendation"),
        "recommendation_reasons": state.get("recommendation_reasons", []),
        "discrepancy_count": len(state.get("data_discrepancies", [])) + len(state.get("erp_discrepancies", [])),
        "review_cycle": state.get("review_cycle", 0),
        "max_review_cycles": max_cycles,
        "allowed_actions": [a.value for a in HumanAction],
    }
    decision = HumanDecision.model_validate(interrupt(payload))
    return {"human_decision": decision.model_dump(mode="json")}


def route_after_decision(state: State) -> str:
    """Route ``MANUAL_REVIEW`` within the cycle limit to ``record_feedback``, else to ``finalize``."""
    if HumanAction(state["human_decision"]["action"]) is HumanAction.MANUAL_REVIEW:
        max_cycles = load_pipeline_via_mcp(agent_role="hitl_agent", context=_ctx(state)).review.max_review_cycles
        if state.get("review_cycle", 0) >= max_cycles:
            return "finalize"  # limit reached -> auto_rejected
        return "record_feedback"
    return "finalize"


@_guard("record_feedback")
def record_feedback(state: State) -> State:
    """Persist manual-review corrections via ``val.record_human_decision`` and increment ``review_cycle``."""
    d = state["human_decision"]
    mcp_client.call_tool(
        "validation",
        "val.record_human_decision",
        {
            "decision_id": str(uuid.uuid4()),
            "invoice_id": state["invoice_id"],
            "report_id": (state.get("report") or {}).get("report_id"),
            "review_cycle": state.get("review_cycle", 0),
            "action": HumanAction.MANUAL_REVIEW.value,
            "reviewer": d["reviewer"],
            "comment": d.get("comment"),
            "corrections": d.get("corrections", []),
            "effective": state.get("effective"),
            "finalize": False,
        },
        agent_role="hitl_agent",
        context=_ctx(state),
    )
    log.info("manual review by %s with %d correction(s); re-validating", d["reviewer"], len(d.get("corrections", [])))
    return {"review_cycle": state.get("review_cycle", 0) + 1, "human_decision": None, "a2a_validation_bundle": None}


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
        max_cycles = load_pipeline_via_mcp(agent_role="hitl_agent", context=_ctx(state)).review.max_review_cycles
        reason = f"review limit reached: more than {max_cycles} manual reviews"
    mcp_client.call_tool(
        "validation",
        "val.record_human_decision",
        {
            "decision_id": str(uuid.uuid4()),
            "invoice_id": state["invoice_id"],
            "report_id": (state.get("report") or {}).get("report_id"),
            "review_cycle": state.get("review_cycle", 0),
            "action": fb_action,
            "reviewer": d["reviewer"],
            "comment": d.get("comment"),
            "corrections": [],
            "effective": None,
            "finalize": True,
            "final_decision": final.value,
            "final_decision_reason": reason,
        },
        agent_role="hitl_agent",
        context=_ctx(state),
    )
    if final is FinalDecision.APPROVED and state.get("system_recommendation") == Recommendation.REJECT:
        log.warning("invoice %s approved by %s against a REJECT recommendation", state["invoice_id"], d["reviewer"])
    log.info("invoice %s final decision: %s", state["invoice_id"], final.value)
    return {"status": InvoiceStatus(final.value), "final_decision": final.value, "final_decision_reason": reason}


def validation_failed(state: State) -> State:
    """Log the latest validation error, mark the invoice ``validation_error`` in Postgres, and return ``VERR``."""
    err = (state.get("errors") or [{"step": "?", "message": "unknown"}])[-1]
    log.error("validation failed for %s at %s: %s", state.get("invoice_id"), err["step"], err["message"])
    try:
        repo.mark_validation_error(invoice_id=state["invoice_id"], step=err["step"], message=err["message"])
    except Exception:
        log.exception("could not mark validation_error for %s", state.get("invoice_id"))
    return {"status": VERR}
