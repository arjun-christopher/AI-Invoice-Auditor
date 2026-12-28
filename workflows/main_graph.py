"""MAIN GRAPH: one graph, four subgraphs.                  OWNER: P4

  START --mode--> "ingest"     -> ingestion ---extracted---> validation -> (final?) -> indexing -> END
                                            \--duplicate/failed--> END
                  "revalidate" -> load_for_revalidation -> validation -> ...same...
                  "query"      -> query -> END

Every run has its own thread_id (see workflows/runner.py):
  ingest      "inv-<invoice_id>"            long-lived: pauses at human_decision
  revalidate  "inv-<invoice_id>-r<n>"       new thread per revalidation
  query       "q-<uuid>"                    short-lived

The checkpointer (Postgres, schema `agent`) is attached HERE only; the
subgraphs inherit it, which is what makes interrupt() inside the
validation subgraph durable across container restarts.
"""
from __future__ import annotations

import logging
from typing import Any

from langgraph.graph import END, START, StateGraph

from integrations import repositories as repo
from workflows.common import guarded
from workflows.indexing.graph import build_indexing_graph
from workflows.ingestion.graph import build_ingestion_graph
from workflows.query.graph import build_query_graph
from workflows.state import MainState
from workflows.validation.graph import build_validation_graph
from core_agents.domain import FINAL_STATUSES, InvoiceStatus

log = logging.getLogger(__name__)
State = dict[str, Any]


def route_entry(state: State) -> str:
    """Dispatch graph entry to ``ingestion``, ``load_for_revalidation``, or ``query`` by ``mode``."""
    mode = state.get("mode")
    if mode == "ingest":
        return "ingestion"
    if mode == "revalidate":
        return "load_for_revalidation"
    if mode == "query":
        return "query"
    raise ValueError(f"unknown mode {mode!r}")


def route_after_ingestion(state: State) -> str:
    """Continue to ``validation`` only when ingestion succeeded with ``EXTRACTED`` status."""
    return "validation" if state.get("status") == InvoiceStatus.EXTRACTED else END


@guarded("load_for_revalidation", fail_value=InvoiceStatus.VALIDATION_ERROR)
def load_for_revalidation(state: State) -> State:
    """Load persisted invoice extraction data from Postgres and reset review state for revalidation."""
    data = repo.load_invoice_for_validation(state["invoice_id"])
    return {
        "extracted": data["extracted"],
        "english_text": data["english_text"],
        "source_language": data.get("source_language"),
        "translation_confidence": data.get("translation_confidence"),
        "ocr_confidence": data.get("ocr_confidence"),
        "extraction_method": data.get("extraction_method"),
        "review_cycle": 0,              # a revalidation run gets a fresh cycle budget
        "status": InvoiceStatus.EXTRACTED,
        "report": None,
        "human_decision": None,
        "final_decision": None,
    }


def route_after_load(state: State) -> str:
    """Proceed to ``validation`` if ``load_for_revalidation`` succeeded, else terminate."""
    return "validation" if state.get("status") == InvoiceStatus.EXTRACTED else END


def route_after_validation(state: State) -> str:
    """Proceed to ``indexing`` only when validation ends in a finalized decision status."""
    return "indexing" if state.get("status") in FINAL_STATUSES else END


def build_main_graph(checkpointer=None):  # noqa: ANN001 - BaseCheckpointSaver
    """Assemble and compile the top-level invoice auditor graph with its four subgraphs."""
    g = StateGraph(MainState)
    g.add_node("ingestion", build_ingestion_graph())
    g.add_node("load_for_revalidation", load_for_revalidation)
    g.add_node("validation", build_validation_graph())
    g.add_node("indexing", build_indexing_graph())
    g.add_node("query", build_query_graph())

    g.add_conditional_edges(START, route_entry, ["ingestion", "load_for_revalidation", "query"])
    g.add_conditional_edges("ingestion", route_after_ingestion, ["validation", END])
    g.add_conditional_edges("load_for_revalidation", route_after_load, ["validation", END])
    g.add_conditional_edges("validation", route_after_validation, ["indexing", END])
    g.add_edge("indexing", END)
    g.add_edge("query", END)
    return g.compile(checkpointer=checkpointer, name="invoice_auditor")
