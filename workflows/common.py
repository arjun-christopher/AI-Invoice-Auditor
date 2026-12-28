"""Helpers shared by all subgraphs: error guard and routing helpers."""
from __future__ import annotations

import functools
import logging
import time
from datetime import UTC, datetime
from typing import Any, Callable

from langgraph.errors import GraphBubbleUp

from core_agents.domain import InvoiceStatus
from integrations import observability

log = logging.getLogger("graph")

Node = Callable[[dict[str, Any]], dict[str, Any]]

FAIL = "handle_failure"


def now_iso() -> str:
    """Return the current UTC timestamp formatted as an ISO-8601 string."""
    return datetime.now(UTC).isoformat()


def error_record(step: str, exc: BaseException) -> dict[str, str]:
    """Build a serializable error entry capturing step name, exception type, message, and UTC time."""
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
            t0 = time.perf_counter()
            inv_id = state.get("invoice_id") or state.get("filter_invoice_id") or "-"
            meta = {"step": step, "invoice_id": state.get("invoice_id") or ""}
            log.info("event=node_start step=%s invoice_id=%s", step, inv_id)
            with observability.start_span(f"node.{step}", as_type="chain", metadata=meta) as span:
                try:
                    out = fn(state)
                    duration_s = time.perf_counter() - t0
                    observability.observe_stage(stage=step, duration_seconds=duration_s)
                    summary_parts: list[str] = []
                    if isinstance(out, dict):
                        tracked = {
                            k: out.get(k)
                            for k in ("status", "recommendation", "source_language", "route", "answer_source", "index_status", "cache_hit")
                            if k in out and out.get(k) is not None
                        }
                        span.update(output=tracked)
                        summary_parts = [f"{k}={v}" for k, v in tracked.items()]
                    extra = (" " + " ".join(summary_parts)) if summary_parts else ""
                    log.info(
                        "event=node_complete step=%s invoice_id=%s duration_ms=%.1f%s",
                        step, inv_id, duration_s * 1000.0, extra,
                    )
                    return out
                except GraphBubbleUp:
                    duration_s = time.perf_counter() - t0
                    observability.observe_stage(stage=step, duration_seconds=duration_s)
                    span.update(metadata={"interrupted": True})
                    log.info(
                        "event=node_interrupt step=%s invoice_id=%s duration_ms=%.1f reason=awaiting_human_review",
                        step, inv_id, duration_s * 1000.0,
                    )
                    raise
                except Exception as exc:  # noqa: BLE001 - this IS the error boundary
                    duration_s = time.perf_counter() - t0
                    observability.observe_stage(stage=step, duration_seconds=duration_s)
                    span.set_error(exc)
                    log.exception(
                        "event=node_failed step=%s invoice_id=%s duration_ms=%.1f error_type=%s error=%s",
                        step, inv_id, duration_s * 1000.0, type(exc).__name__, str(exc)[:300],
                    )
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
