"""Runs the main graph: thread ids, locking, resume, status. Implemented.

The API and the folder monitor call ONLY these functions; nobody else
touches thread ids or Command(resume=...).
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

from langgraph.types import Command

from integrations import repositories as repo
from integrations.locks import invoice_lock
from agents.domain import FINAL_STATUSES, HumanDecision, InvoiceStatus

log = logging.getLogger(__name__)

_graph = None          # compiled main graph, set at startup


class NotAwaitingReviewError(RuntimeError):
    pass


class InvoiceNotFoundError(KeyError):
    pass


def set_graph(graph) -> None:  # noqa: ANN001
    global _graph
    _graph = graph


def get_graph():
    if _graph is None:
        raise RuntimeError("graph not initialised")
    return _graph


def _config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 100}


def _summarise(result: dict[str, Any], thread_id: str) -> dict[str, Any]:
    interrupts = result.get("__interrupt__") or []
    return {
        "invoice_id": result.get("invoice_id"),
        "thread_id": thread_id,
        "status": result.get("status"),
        "awaiting_review": bool(interrupts),
        "review": interrupts[0].value if interrupts else None,
        "final_decision": result.get("final_decision"),
        "index_status": result.get("index_status"),
        "errors": result.get("errors", []),
    }


# ------------------------------------------------------------------ ingestion
def ingest_file(path: Path) -> dict[str, Any]:
    invoice_id = str(uuid.uuid4())
    thread_id = f"inv-{invoice_id}"
    log.info("ingesting %s as %s", path.name, invoice_id)
    state = {"mode": "ingest", "invoice_id": invoice_id, "graph_thread_id": thread_id,
             "file": {"path": str(path), "name": path.name}, "errors": []}
    result = get_graph().invoke(state, _config(thread_id))
    return _summarise(result, thread_id)


# ------------------------------------------------------------------ human in the loop
def _pending_interrupt(thread_id: str) -> dict[str, Any] | None:
    snapshot = get_graph().get_state(_config(thread_id), subgraphs=True)
    pending = list(snapshot.interrupts)
    for task in snapshot.tasks:                   # interrupts raised inside subgraphs
        pending.extend(task.interrupts)
        if task.state is not None and hasattr(task.state, "interrupts"):
            pending.extend(task.state.interrupts)
    for intr in pending:
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("type") == "invoice_review":
            return value
    return None


def get_pending_review(invoice_id: str) -> dict[str, Any] | None:
    thread_id = repo.get_thread_id(invoice_id)
    if not thread_id:
        raise InvoiceNotFoundError(invoice_id)
    return _pending_interrupt(thread_id)


def submit_decision(invoice_id: str, decision: HumanDecision) -> dict[str, Any]:
    thread_id = repo.get_thread_id(invoice_id)
    if not thread_id:
        raise InvoiceNotFoundError(invoice_id)
    with invoice_lock(invoice_id):
        # re-check INSIDE the lock: a concurrent request may have resumed it already
        if _pending_interrupt(thread_id) is None:
            raise NotAwaitingReviewError(f"invoice {invoice_id} is not waiting for a review decision")
        result = get_graph().invoke(Command(resume=decision.model_dump(mode="json")), _config(thread_id))
    return _summarise(result, thread_id)


def revalidate(invoice_id: str, *, requested_by: str, reason: str | None) -> dict[str, Any]:
    """Start a fresh validation run for an invoice that is no longer paused
    (final decision made, or validation_error). Old thread stays as history."""
    status = repo.get_invoice_status(invoice_id)
    if status is None:
        raise InvoiceNotFoundError(invoice_id)
    allowed = {*FINAL_STATUSES, InvoiceStatus.VALIDATION_ERROR}
    if InvoiceStatus(status) not in allowed:
        raise NotAwaitingReviewError(
            f"invoice is {status}; revalidate is only allowed for {sorted(s.value for s in allowed)}")
    with invoice_lock(invoice_id):
        thread_id = f"inv-{invoice_id}-r{uuid.uuid4().hex[:8]}"
        repo.set_thread_id(invoice_id, thread_id)
        repo.insert_human_feedback(decision_id=str(uuid.uuid4()), invoice_id=invoice_id, report_id=None,
                                   review_cycle=0, action="revalidate", reviewer=requested_by,
                                   comment=reason, corrections=[], effective=None)
        state = {"mode": "revalidate", "invoice_id": invoice_id, "graph_thread_id": thread_id,
                 "revalidate_requested_by": requested_by, "revalidate_reason": reason, "errors": []}
        result = get_graph().invoke(state, _config(thread_id))
    return _summarise(result, thread_id)


# ------------------------------------------------------------------ query
def ask(
    question: str,
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    thread_id = f"q-{uuid.uuid4()}"
    state = {
        "mode": "query",
        "question": question,
        "filter_invoice_id": invoice_id,
        "filter_vendor": vendor,
        "chat_history": history or [],
        "query_errors": [],
    }
    # durability="exit": queries write ONE checkpoint at the end instead of one per step
    result = get_graph().invoke(state, _config(thread_id), durability="exit")
    return {
        "answer": result.get("answer"),
        "route": result.get("route"),
        "answer_source": result.get("answer_source"),
        "citations": result.get("citations", []),
        "sql": result.get("sql") if result.get("answer_source") == "sql" else None,
        "reflection_scores": result.get("reflection_scores", {}),
        "low_confidence": result.get("low_confidence", False),
        "failed": result.get("query_status") == "failed",
    }


# ------------------------------------------------------------------ reindex
def reindex(invoice_id: str) -> dict[str, Any]:
    """Rebuild one invoice's vectors from Postgres (no re-extraction, no LLM translation)."""
    from workflows.indexing.graph import build_indexing_graph
    result = build_indexing_graph().invoke({"invoice_id": invoice_id, "errors": []})
    return {"invoice_id": invoice_id, "index_status": result.get("index_status"),
            "indexed_points": result.get("indexed_points", 0)}
