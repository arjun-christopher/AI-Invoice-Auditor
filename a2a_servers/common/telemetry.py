"""A2A correlation propagation, structured audit logging, and in-process counters.

Propagates W3C ``traceparent``, ``X-Request-ID``, ``X-Invoice-ID``, ``X-Thread-ID``,
``X-Session-ID``, ``X-A2A-Task-ID``, ``X-A2A-Context-ID``, and ``X-Caller-Framework``
across LangGraph -> A2A -> Google ADK -> FastMCP hops.
"""
from __future__ import annotations

import contextvars
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

audit_log = logging.getLogger("a2a.audit")


@dataclass(frozen=True)
class A2ACorrelation:
    """Immutable correlation context propagated across A2A, ADK, and FastMCP calls."""

    traceparent: str
    trace_id: str
    request_id: str
    invoice_id: str = ""
    thread_id: str = ""
    task_id: str = ""
    context_id: str = ""
    session_id: str = ""
    caller_framework: str = "unknown"
    caller_subject: str = "anonymous"

    def to_mcp_headers(self, *, agent_role: str, caller_framework: str = "google-adk") -> dict[str, str]:
        """Build correlation headers forwarded from ADK McpToolset to FastMCP."""
        from integrations import observability

        headers: dict[str, str] = {
            "X-Agent-Role": agent_role,
            "X-Caller-Framework": caller_framework,
            "X-Request-ID": self.request_id,
            "traceparent": observability.current_traceparent(fallback=self.traceparent),
        }
        if self.invoice_id:
            headers["X-Invoice-ID"] = self.invoice_id
        if self.thread_id:
            headers["X-Thread-ID"] = self.thread_id
        if self.task_id:
            headers["X-A2A-Task-ID"] = self.task_id
        if self.context_id:
            headers["X-A2A-Context-ID"] = self.context_id
        if self.session_id:
            headers["X-Session-ID"] = self.session_id
        return headers


_CORRELATION_VAR: contextvars.ContextVar[A2ACorrelation | None] = contextvars.ContextVar(
    "a2a_correlation",
    default=None,
)

_METRICS_LOCK = threading.Lock()
_METRICS: dict[str, int] = {
    "requests_total": 0,
    "tasks_completed": 0,
    "tasks_failed": 0,
    "tasks_canceled": 0,
    "tasks_input_required": 0,
}


def generate_traceparent() -> tuple[str, str]:
    """Generate a W3C ``traceparent`` header value and its 32-hex ``trace_id``."""
    trace_id = uuid.uuid4().hex
    span_id = uuid.uuid4().hex[:16]
    return f"00-{trace_id}-{span_id}-01", trace_id


def parse_trace_id(traceparent: str | None) -> str:
    """Extract the trace ID from a W3C ``traceparent`` string, or return a truncated fallback."""
    if not traceparent:
        return ""
    parts = traceparent.strip().split("-")
    if len(parts) >= 2 and len(parts[1]) >= 8:
        return parts[1]
    return traceparent.strip()[:32]


def build_correlation_from_headers(
    headers: dict[str, str] | None,
    *,
    caller_subject: str = "anonymous",
    default_framework: str = "external",
) -> A2ACorrelation:
    """Parse HTTP headers into an ``A2ACorrelation``, generating trace/request IDs when missing."""
    lower = {k.lower(): str(v).strip() for k, v in (headers or {}).items() if v is not None}
    tp = lower.get("traceparent", "")
    if tp:
        trace_id = parse_trace_id(tp)
    else:
        tp, trace_id = generate_traceparent()
    request_id = lower.get("x-request-id") or uuid.uuid4().hex[:12]
    return A2ACorrelation(
        traceparent=tp,
        trace_id=trace_id or request_id,
        request_id=request_id,
        invoice_id=lower.get("x-invoice-id", ""),
        thread_id=lower.get("x-thread-id", ""),
        task_id=lower.get("x-a2a-task-id", ""),
        context_id=lower.get("x-a2a-context-id", ""),
        session_id=lower.get("x-session-id") or lower.get("x-a2a-session-id", ""),
        caller_framework=lower.get("x-caller-framework") or default_framework,
        caller_subject=caller_subject,
    )


def get_current_correlation() -> A2ACorrelation:
    """Return the bound ``A2ACorrelation`` for the current context, or create a fresh default."""
    cur = _CORRELATION_VAR.get()
    if cur is not None:
        return cur
    tp, tid = generate_traceparent()
    return A2ACorrelation(traceparent=tp, trace_id=tid, request_id=uuid.uuid4().hex[:12])


@contextmanager
def bind_correlation(corr: A2ACorrelation) -> Iterator[A2ACorrelation]:
    """Bind ``corr`` to the active contextvar scope and restore the previous value on exit."""
    token = _CORRELATION_VAR.set(corr)
    try:
        yield corr
    finally:
        _CORRELATION_VAR.reset(token)


def with_task_context(
    *,
    task_id: str | None = None,
    context_id: str | None = None,
    session_id: str | None = None,
    invoice_id: str | None = None,
    thread_id: str | None = None,
) -> A2ACorrelation:
    """Return a derived ``A2ACorrelation`` overriding any non-``None`` task or invoice fields."""
    cur = get_current_correlation()
    eff_context_id = context_id if context_id is not None else cur.context_id
    eff_session_id = session_id if session_id is not None else (cur.session_id or eff_context_id)
    return A2ACorrelation(
        traceparent=cur.traceparent,
        trace_id=cur.trace_id,
        request_id=cur.request_id,
        invoice_id=invoice_id if invoice_id is not None else cur.invoice_id,
        thread_id=thread_id if thread_id is not None else cur.thread_id,
        task_id=task_id if task_id is not None else cur.task_id,
        context_id=eff_context_id,
        session_id=eff_session_id,
        caller_framework=cur.caller_framework,
        caller_subject=cur.caller_subject,
    )


def record_metric(name: str, delta: int = 1) -> None:
    """Thread-safely increment an in-process A2A telemetry counter by ``delta``."""
    with _METRICS_LOCK:
        _METRICS[name] = _METRICS.get(name, 0) + delta


def get_metrics_snapshot() -> dict[str, int]:
    """Return a thread-safe shallow copy of all in-process A2A telemetry counters."""
    with _METRICS_LOCK:
        return dict(_METRICS)


def log_a2a_task_event(
    *,
    event: str,
    agent: str,
    skill: str,
    task_id: str,
    context_id: str,
    target_framework: str,
    mode: str,
    status: str,
    duration_ms: float | None = None,
    invoice_id: str | None = None,
    error_code: str | None = None,
    caller: str | None = None,
    caller_framework: str | None = None,
    level: int = logging.INFO,
) -> None:
    """Emit one concise, secret-redacted structured audit log line on ``a2a.audit``."""
    corr = get_current_correlation()
    inv = invoice_id or corr.invoice_id or "-"
    parts = [
        f"event={event}",
        f"agent={agent}",
        f"skill={skill or '-'}",
        f"task_id={task_id or '-'}",
        f"context_id={context_id or '-'}",
        f"session_id={corr.session_id or context_id or '-'}",
        f"caller={caller or corr.caller_subject}",
        f"caller_framework={caller_framework or corr.caller_framework}",
        f"target_framework={target_framework}",
        f"mode={mode}",
        f"status={status}",
    ]
    if duration_ms is not None:
        parts.append(f"duration_ms={duration_ms:.1f}")
    if error_code:
        parts.append(f"error_code={error_code}")
    parts.append(f"invoice_id={inv}")
    parts.append(f"request_id={corr.request_id}")
    parts.append(f"trace_id={corr.trace_id}")
    audit_log.log(level, " ".join(parts))


@contextmanager
def a2a_server_span(
    *,
    agent: str,
    skill: str,
    task_id: str,
    context_id: str,
    target_framework: str,
    mode: str = "send",
    invoice_id: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Lightweight A2A server execution lifecycle tracker & structured audit emitter."""
    record_metric("requests_total")
    t0 = time.perf_counter()
    outcome: dict[str, Any] = {"status": "completed", "error_code": None}
    from integrations import observability

    corr = get_current_correlation()
    with observability.start_span(
        f"a2a.server.{agent}",
        as_type="agent",
        metadata={
            "agent": agent,
            "skill": skill,
            "task_id": task_id,
            "context_id": context_id,
            "target_framework": target_framework,
            "mode": mode,
            "invoice_id": invoice_id or "",
        },
        traceparent=corr.traceparent,
    ) as span:
        try:
            yield outcome
        except Exception as exc:
            outcome["status"] = "failed"
            outcome["error_code"] = type(exc).__name__
            span.set_error(exc)
            raise
        finally:
            dur = (time.perf_counter() - t0) * 1000.0
            st = str(outcome.get("status") or "completed")
            if st == "completed":
                record_metric("tasks_completed")
            elif st == "failed":
                record_metric("tasks_failed")
            elif st == "canceled":
                record_metric("tasks_canceled")
            elif st == "input_required":
                record_metric("tasks_input_required")
            span.update(output={"status": st, "error_code": outcome.get("error_code"), "duration_ms": round(dur, 1)})
            observability.observe_protocol_call(protocol="a2a_server", target=agent, status=st)
            log_a2a_task_event(
                event="a2a_task_complete",
                agent=agent,
                skill=str(outcome.get("skill") or skill),
                task_id=task_id,
                context_id=context_id,
                target_framework=target_framework,
                mode=mode,
                status=st,
                duration_ms=dur,
                invoice_id=outcome.get("invoice_id") or invoice_id,
                error_code=outcome.get("error_code"),
                level=logging.WARNING if st in ("failed", "rejected") else logging.INFO,
            )


@contextmanager
def a2a_client_span(
    *,
    agent: str,
    skill: str,
    mode: str = "stream",
    invoice_id: str | None = None,
    caller: str | None = None,
    caller_framework: str | None = None,
    target_framework: str = "a2a-remote",
) -> Iterator[dict[str, Any]]:
    """Lightweight A2A client invocation tracker & structured audit emitter."""
    t0 = time.perf_counter()
    outcome: dict[str, Any] = {"status": "ok", "task_id": "-", "context_id": "-", "error_code": None}
    from integrations import observability

    with observability.start_span(
        f"a2a.client.{agent}.{skill}",
        as_type="agent",
        metadata={
            "agent": agent,
            "skill": skill,
            "mode": mode,
            "target_framework": target_framework,
            "invoice_id": invoice_id or "",
        },
    ) as span:
        try:
            yield outcome
        except Exception as exc:
            outcome["status"] = "error"
            outcome["error_code"] = type(exc).__name__
            span.set_error(exc)
            raise
        finally:
            dur = (time.perf_counter() - t0) * 1000.0
            st = str(outcome.get("status") or "ok")
            span.update(
                output={
                    "status": st,
                    "task_id": str(outcome.get("task_id") or "-"),
                    "error_code": outcome.get("error_code"),
                    "duration_ms": round(dur, 1),
                }
            )
            observability.observe_protocol_call(protocol="a2a_client", target=f"{agent}.{skill}", status=st)
            log_a2a_task_event(
                event="a2a_client_call",
                agent=agent,
                skill=skill,
                task_id=str(outcome.get("task_id") or "-"),
                context_id=str(outcome.get("context_id") or "-"),
                target_framework=target_framework,
                mode=mode,
                status=st,
                duration_ms=dur,
                invoice_id=invoice_id,
                error_code=outcome.get("error_code"),
                caller=caller,
                caller_framework=caller_framework,
                level=logging.WARNING if st != "ok" else logging.INFO,
            )
