"""Runs the main graph: thread ids, locking, resume, status. Implemented.

The API and the folder monitor call ONLY these functions; nobody else
touches thread ids or Command(resume=...).
"""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from langgraph.types import Command

from a2a_servers.common.errors import A2AAuthError, A2AScopeError, A2ATransportError
from core_agents.domain import FINAL_STATUSES, HumanDecision, InvoiceStatus
from config.config import get_settings
from integrations import a2a_client, observability, repositories as repo
from integrations.locks import invoice_lock
from mcp_servers.common.schemas import ToolValidationError

log = logging.getLogger(__name__)

_graph = None          # compiled main graph, set at startup


class NotAwaitingReviewError(RuntimeError):
    """Raised when a review resume or revalidation is requested for an invoice in an incompatible state."""

    pass


class InvoiceNotFoundError(KeyError):
    """Raised when an invoice ID cannot be found in Postgres or has no associated graph thread."""

    pass


def set_graph(graph) -> None:  # noqa: ANN001
    """Register the compiled main LangGraph instance used by all runner entrypoints."""
    global _graph
    _graph = graph


def get_graph():
    """Return the registered compiled main graph, raising ``RuntimeError`` if uninitialized."""
    if _graph is None:
        raise RuntimeError("graph not initialised")
    return _graph


def _config(thread_id: str) -> dict[str, Any]:
    """Build the LangGraph runnable config bound to ``thread_id`` with a 100-step recursion limit."""
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 100}


def _summarise(result: dict[str, Any], thread_id: str) -> dict[str, Any]:
    """Project a raw LangGraph result dict into the public lifecycle summary payload."""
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


def _emit_lifecycle_push(summary: dict[str, Any], *, trigger: str, extra: dict[str, Any] | None = None) -> None:
    """Best-effort push notification for invoice lifecycle milestones (never breaks workflow)."""
    try:
        from a2a_servers.common.push import dispatch_invoice_lifecycle_event

        status = str(summary.get("status") or "").lower()
        final_dec = str(summary.get("final_decision") or "").lower()
        if summary.get("awaiting_review"):
            ev_type = "invoice.revalidated" if trigger == "revalidate" else "invoice.awaiting_review"
        elif final_dec in ("approved", "rejected", "auto_rejected"):
            ev_type = f"invoice.{final_dec}"
        elif status in ("approved", "rejected", "auto_rejected", "validation_error", "failed", "duplicate"):
            ev_type = f"invoice.{status}"
        elif trigger == "reindex" and summary.get("index_status") == "indexed":
            ev_type = "invoice.indexed"
        else:
            return
        payload = {**summary, "trigger": trigger, **(extra or {})}
        dispatch_invoice_lifecycle_event(ev_type, invoice_id=summary.get("invoice_id"), payload=payload)
    except Exception:  # noqa: BLE001
        log.debug("event=lifecycle_push_skipped trigger=%s", trigger, exc_info=True)


# ------------------------------------------------------------------ ingestion
def ingest_file(path: Path) -> dict[str, Any]:
    """Start a new invoice ingestion run for ``path``, trace metrics, and emit a lifecycle push.

    Allocates a fresh UUID and ``inv-<id>`` LangGraph thread, invokes the main graph in ``ingest``
    mode, records invoice observability metrics, and returns the summarized workflow state.
    """
    from a2a_servers.common.telemetry import bind_correlation, with_task_context

    invoice_id = str(uuid.uuid4())
    thread_id = f"inv-{invoice_id}"
    t0 = time.perf_counter()
    corr = with_task_context(invoice_id=invoice_id, thread_id=thread_id, session_id=invoice_id)
    with bind_correlation(corr):
        log.info("event=ingest_start file=%s invoice_id=%s thread_id=%s", path.name, invoice_id, thread_id)
        state = {"mode": "ingest", "invoice_id": invoice_id, "graph_thread_id": thread_id,
                 "file": {"path": str(path), "name": path.name}, "errors": []}
        with observability.start_trace(
            "invoice.ingest",
            session_id=invoice_id,
            user_id="system:monitor",
            tags=["ingestion", path.suffix.lstrip(".").lower() or "file"],
            metadata={"invoice_id": invoice_id, "thread_id": thread_id, "file_name": path.name},
            input_data={"file_name": path.name, "invoice_id": invoice_id},
        ) as trace:
            result = get_graph().invoke(state, _config(thread_id))
            summary = _summarise(result, thread_id)
            rec = str((result.get("report") or {}).get("recommendation") or result.get("recommendation") or "none")
            lang = str(result.get("source_language") or "unknown")
            observability.observe_invoice(
                status=str(summary.get("status") or "unknown"),
                recommendation=rec,
                source_language=lang,
            )
            trace.update(
                output={
                    "status": summary.get("status"),
                    "awaiting_review": summary.get("awaiting_review"),
                    "recommendation": rec,
                    "source_language": lang,
                    "error_count": len(summary.get("errors") or []),
                },
                metadata={"source_language": lang, "recommendation": rec},
            )
        log.info(
            "event=ingest_complete file=%s invoice_id=%s status=%s recommendation=%s language=%s awaiting_review=%s errors=%d duration_ms=%.1f",
            path.name,
            invoice_id,
            summary.get("status"),
            rec,
            lang,
            summary.get("awaiting_review"),
            len(summary.get("errors") or []),
            (time.perf_counter() - t0) * 1000.0,
        )
        _emit_lifecycle_push(summary, trigger="ingest", extra={"file_name": path.name})
        return summary


# ------------------------------------------------------------------ human in the loop
def _pending_interrupt(thread_id: str) -> dict[str, Any] | None:
    """Inspect a thread's graph snapshot (including subgraphs) for a pending ``invoice_review`` interrupt."""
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
    """Return the active review interrupt payload for ``invoice_id``, or ``None`` if not paused."""
    thread_id = repo.get_thread_id(invoice_id)
    if not thread_id:
        raise InvoiceNotFoundError(invoice_id)
    return _pending_interrupt(thread_id)


def submit_decision(invoice_id: str, decision: HumanDecision) -> dict[str, Any]:
    """Resume a paused invoice thread with a human review decision under a per-invoice lock.

    Verifies inside ``invoice_lock`` that the thread is still awaiting review before calling
    ``Command(resume=...)``, records HITL metrics/scores, emits a lifecycle push, and returns
    the updated workflow summary.
    """
    from a2a_servers.common.telemetry import bind_correlation, with_task_context

    thread_id = repo.get_thread_id(invoice_id)
    if not thread_id:
        raise InvoiceNotFoundError(invoice_id)
    t0 = time.perf_counter()
    corr = with_task_context(invoice_id=invoice_id, thread_id=thread_id, session_id=invoice_id)
    with bind_correlation(corr):
        log.info(
            "event=decision_start invoice_id=%s thread_id=%s action=%s reviewer=%s corrections=%d",
            invoice_id, thread_id, decision.action.value, decision.reviewer, len(decision.corrections),
        )
        with observability.start_trace(
            "invoice.decision",
            session_id=invoice_id,
            user_id=decision.reviewer,
            tags=["hitl", decision.action.value],
            metadata={
                "invoice_id": invoice_id,
                "thread_id": thread_id,
                "action": decision.action.value,
                "corrections_count": len(decision.corrections),
            },
            input_data={
                "invoice_id": invoice_id,
                "action": decision.action.value,
                "reviewer": decision.reviewer,
                "corrections_count": len(decision.corrections),
            },
        ) as trace:
            with invoice_lock(invoice_id):
                # re-check INSIDE the lock: a concurrent request may have resumed it already
                if _pending_interrupt(thread_id) is None:
                    raise NotAwaitingReviewError(f"invoice {invoice_id} is not waiting for a review decision")
                result = get_graph().invoke(Command(resume=decision.model_dump(mode="json")), _config(thread_id))
            summary = _summarise(result, thread_id)
            observability.observe_hitl_decision(action=decision.action.value)
            observability.record_score(
                "hitl_decision",
                decision.action.value,
                data_type="CATEGORICAL",
                comment=decision.comment or f"reviewer={decision.reviewer}",
            )
            observability.record_score(
                "hitl_corrections_count",
                len(decision.corrections),
                data_type="NUMERIC",
                comment=f"action={decision.action.value}",
            )
            trace.update(
                output={
                    "status": summary.get("status"),
                    "final_decision": summary.get("final_decision"),
                    "awaiting_review": summary.get("awaiting_review"),
                    "index_status": summary.get("index_status"),
                }
            )
        log.info(
            "event=decision_complete invoice_id=%s action=%s status=%s final_decision=%s awaiting_review=%s index_status=%s duration_ms=%.1f",
            invoice_id,
            decision.action.value,
            summary.get("status"),
            summary.get("final_decision"),
            summary.get("awaiting_review"),
            summary.get("index_status"),
            (time.perf_counter() - t0) * 1000.0,
        )
        _emit_lifecycle_push(
            summary,
            trigger="decision",
            extra={"reviewer": decision.reviewer, "action": decision.action.value},
        )
        return summary


def revalidate(invoice_id: str, *, requested_by: str, reason: str | None) -> dict[str, Any]:
    """Start a fresh validation run for an invoice that is no longer paused
    (final decision made, or validation_error). Old thread stays as history."""
    from a2a_servers.common.telemetry import bind_correlation, with_task_context

    status = repo.get_invoice_status(invoice_id)
    if status is None:
        raise InvoiceNotFoundError(invoice_id)
    allowed = {*FINAL_STATUSES, InvoiceStatus.VALIDATION_ERROR, InvoiceStatus.EXTRACTED}
    if InvoiceStatus(status) not in allowed:
        raise NotAwaitingReviewError(
            f"invoice is {status}; revalidate is only allowed for {sorted(s.value for s in allowed)}")
    t0 = time.perf_counter()
    corr = with_task_context(invoice_id=invoice_id, session_id=invoice_id)
    with bind_correlation(corr):
        log.info(
            "event=revalidate_start invoice_id=%s prior_status=%s requested_by=%s reason=%s",
            invoice_id, status, requested_by, (reason or "-")[:120],
        )
        with observability.start_trace(
            "invoice.revalidate",
            session_id=invoice_id,
            user_id=requested_by,
            tags=["revalidate"],
            metadata={"invoice_id": invoice_id, "requested_by": requested_by},
            input_data={"invoice_id": invoice_id, "requested_by": requested_by, "reason": reason},
        ) as trace:
            with invoice_lock(invoice_id):
                thread_id = f"inv-{invoice_id}-r{uuid.uuid4().hex[:8]}"
                repo.set_thread_id(invoice_id, thread_id)
                repo.insert_human_feedback(decision_id=str(uuid.uuid4()), invoice_id=invoice_id, report_id=None,
                                           review_cycle=0, action="revalidate", reviewer=requested_by,
                                           comment=reason, corrections=[], effective=None)
                state = {"mode": "revalidate", "invoice_id": invoice_id, "graph_thread_id": thread_id,
                         "revalidate_requested_by": requested_by, "revalidate_reason": reason, "errors": []}
                result = get_graph().invoke(state, _config(thread_id))
            summary = _summarise(result, thread_id)
            trace.update(output={"status": summary.get("status"), "awaiting_review": summary.get("awaiting_review")})
        log.info(
            "event=revalidate_complete invoice_id=%s thread_id=%s status=%s awaiting_review=%s duration_ms=%.1f",
            invoice_id, thread_id, summary.get("status"), summary.get("awaiting_review"),
            (time.perf_counter() - t0) * 1000.0,
        )
        _emit_lifecycle_push(
            summary,
            trigger="revalidate",
            extra={"requested_by": requested_by, "reason": reason},
        )
        return summary


# ------------------------------------------------------------------ query
def _format_query_response(raw: dict[str, Any], *, trace_id: str | None = None) -> dict[str, Any]:
    """Normalize a raw A2A or graph query result into the standard response schema."""
    out = {
        "answer": raw.get("answer"),
        "route": raw.get("route"),
        "answer_source": raw.get("answer_source"),
        "citations": raw.get("citations", []),
        "sql": raw.get("sql") if raw.get("answer_source") == "sql" else None,
        "reflection_scores": raw.get("reflection_scores", {}),
        "low_confidence": bool(raw.get("low_confidence", False)),
        "failed": bool(raw.get("failed", False)),
    }
    if trace_id:
        out["trace_id"] = trace_id
    return out


def _record_query_telemetry(trace: observability.ObservationHandle, resp: dict[str, Any]) -> None:
    """Emit RAG query metrics and attach route, source, and confidence metadata to ``trace``."""
    route = str(resp.get("route") or "unknown")
    answer_source = str(resp.get("answer_source") or "unknown")
    cache_hit = answer_source == "cache"
    low_conf = bool(resp.get("low_confidence", False))
    observability.observe_rag_query(
        route=route,
        answer_source=answer_source,
        cache_hit=cache_hit,
        low_confidence=low_conf,
    )
    trace.update(
        output={
            "answer": resp.get("answer"),
            "route": route,
            "answer_source": answer_source,
            "citations_count": len(resp.get("citations") or []),
            "low_confidence": low_conf,
            "failed": bool(resp.get("failed", False)),
        },
        metadata={
            "route": route,
            "answer_source": answer_source,
            "cache_hit": cache_hit,
            "low_confidence": low_conf,
        },
    )


def _ask_local_graph(
    question: str,
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Execute the local LangGraph query subgraph with exit-only checkpointing and return formatted fields."""
    tid = thread_id or f"q-{uuid.uuid4()}"
    state = {
        "mode": "query",
        "question": question,
        "filter_invoice_id": invoice_id,
        "filter_vendor": vendor,
        "chat_history": history or [],
        "query_errors": [],
    }
    # durability="exit": queries write ONE checkpoint at the end instead of one per step
    result = get_graph().invoke(state, _config(tid), durability="exit")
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


def ask(
    question: str,
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Answer an audit-assistant question synchronously via A2A RAG or the local query subgraph.

    Delegates to ``adk-rag-agent`` over A2A when ``A2A_ENABLED`` and ``A2A_RAG_ENABLED`` are true.
    Propagates auth/scope errors, returns a failed response on ``ToolValidationError``, and falls
    back to ``_ask_local_graph`` on transient transport errors when ``A2A_FALLBACK_LOCAL`` is set.
    """
    thread_id = f"q-{uuid.uuid4()}"
    s = get_settings()
    t0 = time.perf_counter()
    log.info(
        "event=query_start mode=sync thread_id=%s chars=%d invoice_filter=%s vendor_filter=%s history_turns=%d a2a=%s",
        thread_id, len(question or ""), invoice_id or "-", vendor or "-", len(history or []),
        bool(s.A2A_ENABLED and s.A2A_RAG_ENABLED),
    )
    with observability.start_trace(
        "audit_assistant.query",
        session_id=invoice_id or thread_id,
        user_id="auditor",
        tags=["query", "a2a" if (s.A2A_ENABLED and s.A2A_RAG_ENABLED) else "langgraph"],
        metadata={"thread_id": thread_id, "filter_invoice_id": invoice_id or "", "filter_vendor": vendor or ""},
        input_data={"question": question, "invoice_id": invoice_id, "vendor": vendor},
    ) as trace:
        if s.A2A_ENABLED and s.A2A_RAG_ENABLED:
            try:
                res = a2a_client.ask_rag_via_a2a(
                    question,
                    invoice_id=invoice_id,
                    vendor=vendor,
                    history=history,
                    thread_id=thread_id,
                )
                formatted = _format_query_response(res, trace_id=trace.trace_id)
                _record_query_telemetry(trace, formatted)
                log.info(
                    "event=query_complete mode=sync via=a2a thread_id=%s route=%s source=%s citations=%d low_confidence=%s failed=%s duration_ms=%.1f",
                    thread_id, formatted.get("route"), formatted.get("answer_source"),
                    len(formatted.get("citations") or []), formatted.get("low_confidence"),
                    formatted.get("failed"), (time.perf_counter() - t0) * 1000.0,
                )
                return formatted
            except (A2AAuthError, A2AScopeError):
                raise
            except ToolValidationError as exc:
                err_resp = {
                    "answer": f"Sorry, the question could not be answered: {exc}",
                    "route": None,
                    "answer_source": "rag",
                    "citations": [],
                    "sql": None,
                    "reflection_scores": {},
                    "low_confidence": False,
                    "failed": True,
                    "trace_id": trace.trace_id,
                }
                _record_query_telemetry(trace, err_resp)
                log.warning(
                    "event=query_validation_failed mode=sync thread_id=%s error=%s duration_ms=%.1f",
                    thread_id, str(exc)[:200], (time.perf_counter() - t0) * 1000.0,
                )
                return err_resp
            except A2ATransportError as exc:
                if not s.A2A_FALLBACK_LOCAL:
                    raise
                log.warning("event=a2a_rag_local_fallback thread_id=%s reason=%s", thread_id, exc)
        local_res = _ask_local_graph(
            question,
            invoice_id=invoice_id,
            vendor=vendor,
            history=history,
            thread_id=thread_id,
        )
        local_res["trace_id"] = trace.trace_id
        _record_query_telemetry(trace, local_res)
        log.info(
            "event=query_complete mode=sync via=langgraph thread_id=%s route=%s source=%s citations=%d low_confidence=%s failed=%s duration_ms=%.1f",
            thread_id, local_res.get("route"), local_res.get("answer_source"),
            len(local_res.get("citations") or []), local_res.get("low_confidence"),
            local_res.get("failed"), (time.perf_counter() - t0) * 1000.0,
        )
        return local_res


def ask_stream(
    question: str,
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield live A2A SSE stage updates from ``adk-rag-agent`` followed by the final ``result`` dict."""
    thread_id = f"q-{uuid.uuid4()}"
    s = get_settings()
    t0 = time.perf_counter()
    log.info(
        "event=query_start mode=stream thread_id=%s chars=%d invoice_filter=%s vendor_filter=%s history_turns=%d a2a=%s",
        thread_id, len(question or ""), invoice_id or "-", vendor or "-", len(history or []),
        bool(s.A2A_ENABLED and s.A2A_RAG_ENABLED),
    )
    with observability.start_trace(
        "audit_assistant.query",
        session_id=invoice_id or thread_id,
        user_id="auditor",
        tags=["query", "stream", "a2a" if (s.A2A_ENABLED and s.A2A_RAG_ENABLED) else "langgraph"],
        metadata={"thread_id": thread_id, "filter_invoice_id": invoice_id or "", "filter_vendor": vendor or ""},
        input_data={"question": question, "invoice_id": invoice_id, "vendor": vendor},
    ) as trace:
        if s.A2A_ENABLED and s.A2A_RAG_ENABLED:
            try:
                for ev in a2a_client.iter_rag_stream_via_a2a(
                    question,
                    invoice_id=invoice_id,
                    vendor=vendor,
                    history=history,
                    thread_id=thread_id,
                ):
                    if ev.get("event") == "result" and isinstance(ev.get("data"), dict):
                        formatted = _format_query_response(ev["data"], trace_id=trace.trace_id)
                        _record_query_telemetry(trace, formatted)
                        log.info(
                            "event=query_complete mode=stream via=a2a thread_id=%s route=%s source=%s citations=%d low_confidence=%s failed=%s duration_ms=%.1f",
                            thread_id, formatted.get("route"), formatted.get("answer_source"),
                            len(formatted.get("citations") or []), formatted.get("low_confidence"),
                            formatted.get("failed"), (time.perf_counter() - t0) * 1000.0,
                        )
                        yield {"event": "result", "data": formatted}
                    else:
                        yield ev
                return
            except (A2AAuthError, A2AScopeError):
                raise
            except ToolValidationError as exc:
                err_resp = {
                    "answer": f"Sorry, the question could not be answered: {exc}",
                    "route": None,
                    "answer_source": "rag",
                    "citations": [],
                    "sql": None,
                    "reflection_scores": {},
                    "low_confidence": False,
                    "failed": True,
                    "trace_id": trace.trace_id,
                }
                _record_query_telemetry(trace, err_resp)
                log.warning(
                    "event=query_validation_failed mode=stream thread_id=%s error=%s duration_ms=%.1f",
                    thread_id, str(exc)[:200], (time.perf_counter() - t0) * 1000.0,
                )
                yield {"event": "result", "data": err_resp}
                return
            except A2ATransportError as exc:
                if not s.A2A_FALLBACK_LOCAL:
                    raise
                log.warning("event=a2a_rag_stream_local_fallback thread_id=%s reason=%s", thread_id, exc)

        yield {
            "event": "status",
            "stage": "local_query",
            "message": "Analyzing audit records...",
            "framework": "langgraph",
        }
        res = _ask_local_graph(
            question,
            invoice_id=invoice_id,
            vendor=vendor,
            history=history,
            thread_id=thread_id,
        )
        res["trace_id"] = trace.trace_id
        _record_query_telemetry(trace, res)
        log.info(
            "event=query_complete mode=stream via=langgraph thread_id=%s route=%s source=%s citations=%d low_confidence=%s failed=%s duration_ms=%.1f",
            thread_id, res.get("route"), res.get("answer_source"),
            len(res.get("citations") or []), res.get("low_confidence"),
            res.get("failed"), (time.perf_counter() - t0) * 1000.0,
        )
        yield {"event": "result", "data": res}


# ------------------------------------------------------------------ reindex
def reindex(invoice_id: str) -> dict[str, Any]:
    """Rebuild one invoice's vectors from Postgres (no re-extraction, no LLM translation)."""
    from a2a_servers.common.telemetry import bind_correlation, with_task_context
    from workflows.indexing.graph import build_indexing_graph

    t0 = time.perf_counter()
    corr = with_task_context(invoice_id=invoice_id, session_id=invoice_id)
    with bind_correlation(corr):
        log.info("event=reindex_start invoice_id=%s", invoice_id)
        with observability.start_trace(
            "invoice.reindex",
            session_id=invoice_id,
            user_id="admin",
            tags=["reindex"],
            metadata={"invoice_id": invoice_id},
            input_data={"invoice_id": invoice_id},
        ) as trace:
            result = build_indexing_graph().invoke({"invoice_id": invoice_id, "errors": []})
            out = {"invoice_id": invoice_id, "index_status": result.get("index_status"),
                   "indexed_points": result.get("indexed_points", 0)}
            trace.update(output=out)
        log.info(
            "event=reindex_complete invoice_id=%s index_status=%s indexed_points=%d duration_ms=%.1f",
            invoice_id, out["index_status"], out["indexed_points"], (time.perf_counter() - t0) * 1000.0,
        )
        _emit_lifecycle_push(out, trigger="reindex")
        return out
