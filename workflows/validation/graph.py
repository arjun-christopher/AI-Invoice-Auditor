"""SUBGRAPH 2: VALIDATION + HUMAN-IN-THE-LOOP              OWNER: P2

  START
    -> prepare_validation   (load ALL human corrections from DB, effective = extracted + corrections)
    -> data_validation      (rules.yaml deterministic checks + LiteLLM semantic review)
    -> business_validation  (mock-erp HTTP PO/vendor/SKU checks + LiteLLM semantic review)
         --ERP down--> validation_failed -> END   (status=validation_error, retry via /revalidate)
    -> generate_report      (recommendation + JSON/HTML files + DB rows, COMMITTED)
    -> human_decision       (interrupt(): graph pauses, checkpoint saved in Postgres)
         approve        -> finalize(approved)       -> END
         reject         -> finalize(rejected)       -> END
         manual_review  -> cycles left?  yes -> record_feedback (INSERT corrections) -> prepare_validation (loop)
                                         no  -> finalize(auto_rejected)  -> END

Loop bound: review_cycle counts manual_review loops in this run. With
max_review_cycles=3 the human can send it back 3 times; the 4th
manual_review is auto-rejected. The loop is finite by construction.
"""
from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from workflows.common import ok_or_fail
from workflows.state import ValidationState
from workflows.validation import nodes as n
from core_agents.domain import InvoiceStatus

VFAIL = "validation_failed"


def build_validation_graph():
    """Assemble and compile the validation + HITL ``StateGraph`` over ``ValidationState``.

    Wires preparation, data validation, ERP business validation, report generation, the
    ``human_decision`` interrupt pause, bounded manual-review feedback looping back to
    ``prepare_validation``, finalization, and the shared ``validation_failed`` error sink.
    """
    g = StateGraph(ValidationState)

    g.add_node("prepare_validation", n.prepare_validation)
    g.add_node("data_validation", n.data_validation)
    g.add_node("business_validation", n.business_validation)
    g.add_node("generate_report", n.generate_report)
    g.add_node("human_decision", n.human_decision)
    g.add_node("record_feedback", n.record_feedback)
    g.add_node("finalize", n.finalize)
    g.add_node(VFAIL, n.validation_failed)

    def ok(next_node: str):
        """Return a router sending healthy states to ``next_node`` and ``VALIDATION_ERROR`` states to ``VFAIL``."""
        return ok_or_fail(next_node, VFAIL, fail_value=InvoiceStatus.VALIDATION_ERROR)

    g.add_edge(START, "prepare_validation")
    g.add_conditional_edges("prepare_validation", ok("data_validation"), ["data_validation", VFAIL])
    g.add_conditional_edges("data_validation", ok("business_validation"), ["business_validation", VFAIL])
    g.add_conditional_edges("business_validation", ok("generate_report"), ["generate_report", VFAIL])
    g.add_conditional_edges("generate_report", ok("human_decision"), ["human_decision", VFAIL])
    g.add_conditional_edges("human_decision", n.route_after_decision, ["finalize", "record_feedback"])
    g.add_conditional_edges("record_feedback", ok("prepare_validation"), ["prepare_validation", VFAIL])
    g.add_edge("finalize", END)
    g.add_edge(VFAIL, END)

    return g.compile(name="validation")
