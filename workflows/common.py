"""Helpers shared by all subgraphs: error guard and routing helpers."""
from __future__ import annotations

import functools
import logging
from datetime import UTC, datetime
from typing import Any, Callable

from langgraph.errors import GraphBubbleUp

from agents.domain import InvoiceStatus

log = logging.getLogger("graph")

Node = Callable[[dict[str, Any]], dict[str, Any]]

FAIL = "handle_failure"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def error_record(step: str, exc: BaseException) -> dict[str, str]:
    return {"step": step, "error_type": type(exc).__name__, "message": str(exc)[:2000], "at": now_iso()}


def guarded(step: str, *, status_key: str = "status", fail_value: str = InvoiceStatus.FAILED,
            errors_key: str = "errors") -> Callable[[Node], Node]:
    """Wrap a node so any exception becomes state, not a crashed graph.

    On error the node returns ``{status_key: fail_value, failed_step, errors}``
    and the conditional edge after it routes to the failure handler.

    GraphBubbleUp (which includes GraphInterrupt) is re-raised: swallowing it
    would break human-in-the-loop interrupts.
    """
    def deco(fn: Node) -> Node:
        @functools.wraps(fn)
        def wrapper(state: dict[str, Any]) -> dict[str, Any]:
            try:
                return fn(state)
            except GraphBubbleUp:
                raise
            except Exception as exc:  # noqa: BLE001 - this IS the error boundary
                log.exception("node %s failed (invoice_id=%s)", step, state.get("invoice_id"))
                update: dict[str, Any] = {
                    status_key: fail_value,
                    errors_key: [*state.get(errors_key, []), error_record(step, exc)],
                }
                if status_key == "status":
                    update["failed_step"] = step
                return update
        return wrapper
    return deco


def ok_or_fail(next_node: str, fail_node: str = FAIL, *, status_key: str = "status",
               fail_value: str = InvoiceStatus.FAILED) -> Callable[[dict[str, Any]], str]:
    """Conditional-edge function: go to `next_node` unless the last node failed."""
    def route(state: dict[str, Any]) -> str:
        return fail_node if state.get(status_key) == fail_value else next_node
    route.__name__ = f"ok_or_fail__{next_node}"
    return route
