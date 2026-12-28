"""HTTP clients for the agent (http://agent:8000) and mock-erp (http://mock-erp:8000).

The dashboard READS audit data from Postgres (lib/db.py). Every change
(decision, correction, revalidation, upload, question) goes through the agent
API so the graph stays in charge.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from .logging_utils import get_logger

log = get_logger("api")

AGENT_URL = os.environ.get("AGENT_URL", "http://agent:8000")
ERP_URL = os.environ.get("ERP_URL", "http://mock-erp:8000")
LANGFUSE_BASE_URL = os.environ.get("LANGFUSE_BASE_URL", "").strip().rstrip("/")
_TIMEOUT = httpx.Timeout(10.0, read=300.0)   # a decision can trigger a full re-validation


def _new_trace_headers(existing: dict[str, str] | None = None) -> tuple[dict[str, str], str, str]:
    """Generate W3C traceparent + X-Request-ID headers for cross-service trace correlation."""
    trace_id = uuid.uuid4().hex
    span_id = uuid.uuid4().hex[:16]
    request_id = uuid.uuid4().hex[:12]
    headers = dict(existing or {})
    headers.setdefault("traceparent", f"00-{trace_id}-{span_id}-01")
    headers.setdefault("X-Request-ID", request_id)
    return headers, trace_id, request_id


def trace_url(trace_id: str | None) -> str | None:
    """Build a Langfuse trace URL for ``trace_id``, or return None if unconfigured."""
    if not trace_id or not LANGFUSE_BASE_URL:
        return None
    return f"{LANGFUSE_BASE_URL}/trace/{trace_id}"


class AgentError(RuntimeError):
    """Exception raised when an agent or mock-ERP HTTP call fails or is unreachable."""

    def __init__(self, status: int, detail: str) -> None:
        """Store the HTTP status code (0 for transport errors) and error detail message."""
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


def _call(method: str, url: str, **kw: Any) -> httpx.Response:
    """Execute an HTTP request with trace headers, structured logging, and error wrapping.

    Attaches W3C ``traceparent`` and ``X-Request-ID`` headers, measures elapsed time,
    raises ``AgentError`` on transport or 4xx/5xx responses, and returns the raw response.
    """
    t0 = time.perf_counter()
    parsed = urlsplit(url)
    target = parsed.netloc or url
    path = parsed.path or "/"
    headers, trace_id, request_id = _new_trace_headers(kw.pop("headers", None))
    try:
        r = httpx.request(method, url, headers=headers, timeout=_TIMEOUT, **kw)
    except httpx.HTTPError as exc:
        duration_ms = (time.perf_counter() - t0) * 1000.0
        log.error(
            "event=http_unreachable method=%s target=%s path=%s duration_ms=%.1f request_id=%s trace_id=%s error=%s",
            method, target, path, duration_ms, request_id, trace_id, exc,
        )
        raise AgentError(0, f"service unreachable: {exc}") from exc
    duration_ms = (time.perf_counter() - t0) * 1000.0
    resp_trace = r.headers.get("X-Trace-ID") or trace_id
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        detail_str = str(detail)
        if r.status_code >= 500:
            log.error(
                "event=http_error method=%s target=%s path=%s status=%d duration_ms=%.1f request_id=%s trace_id=%s detail=%s",
                method, target, path, r.status_code, duration_ms, request_id, resp_trace, detail_str[:160],
            )
        else:
            log.warning(
                "event=http_client_error method=%s target=%s path=%s status=%d duration_ms=%.1f request_id=%s trace_id=%s detail=%s",
                method, target, path, r.status_code, duration_ms, request_id, resp_trace, detail_str[:160],
            )
        raise AgentError(r.status_code, detail_str)
    # Log all non-health API calls (skip only routine /health pings and binary page image previews)
    if path != "/health" and "/pages/" not in path:
        log.info(
            "event=http_request method=%s target=%s path=%s status=%d duration_ms=%.1f request_id=%s trace_id=%s",
            method, target, path, r.status_code, duration_ms, request_id, resp_trace,
        )
    return r


def _json(method: str, path: str, **kw: Any) -> Any:
    """Send an HTTP request to ``AGENT_URL + path`` and decode its JSON body if non-empty."""
    r = _call(method, f"{AGENT_URL}{path}", **kw)
    return r.json() if r.content else None


# ---------------------------------------------------------------- agent
def health() -> dict:
    """Query ``GET /health`` on the agent service, returning a ``down`` status dict on error."""
    try:
        return _json("GET", "/health")
    except AgentError as exc:
        return {"status": "down", "detail": exc.detail}


def pending_review(invoice_id: str) -> dict | None:
    """Fetch pending human-review state for ``invoice_id``, returning None on HTTP 404."""
    try:
        return _json("GET", f"/invoices/{invoice_id}/review")
    except AgentError as exc:
        if exc.status == 404:
            return None
        raise


def submit_decision(invoice_id: str, *, action: str, reviewer: str, comment: str | None,
                    corrections: list[dict[str, str | None]]) -> dict:
    """Submit a reviewer decision (approve, reject, or manual_review) with optional field corrections."""
    return _json("POST", f"/invoices/{invoice_id}/decision",
                 json={"action": action, "reviewer": reviewer, "comment": comment or None, "corrections": corrections})


def revalidate(invoice_id: str, *, requested_by: str, reason: str | None) -> dict:
    """Trigger re-validation of an existing invoice without re-running OCR or translation."""
    return _json("POST", f"/invoices/{invoice_id}/revalidate", json={"requested_by": requested_by, "reason": reason or None})


def ask(
    question: str,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> dict:
    """Send a synchronous Audit Assistant question to ``POST /query`` with optional scope and history."""
    payload: dict[str, Any] = {
        "question": question,
        "invoice_id": invoice_id or None,
        "vendor": vendor or None,
    }
    if history:
        payload["history"] = history
    return _json("POST", "/query", json=payload)


_DEFAULT_ASK = ask


def ask_stream(
    question: str,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
    on_status: Callable[[str], None] | None = None,
) -> dict:
    """Stream live A2A ADK RAG Agent stage updates from ``POST /query/stream`` with fallback to ``POST /query``."""
    payload: dict[str, Any] = {
        "question": question,
        "invoice_id": invoice_id or None,
        "vendor": vendor or None,
    }
    if history:
        payload["history"] = history

    url = f"{AGENT_URL}/query/stream"
    stream_headers, stream_trace_id, stream_req_id = _new_trace_headers({"Accept": "text/event-stream"})
    t0 = time.perf_counter()
    log.info(
        "event=query_stream_start target=%s chars=%d invoice_filter=%s vendor_filter=%s request_id=%s trace_id=%s",
        AGENT_URL, len(question or ""), invoice_id or "-", vendor or "-", stream_req_id, stream_trace_id,
    )
    try:
        with httpx.stream(
            "POST",
            url,
            json=payload,
            headers=stream_headers,
            timeout=_TIMEOUT,
        ) as r:
            if r.status_code in (404, 405):
                return ask(question, invoice_id, vendor, history=history)
            if r.status_code >= 400:
                body = r.read().decode("utf-8", errors="replace")
                try:
                    detail = json.loads(body).get("detail", body)
                except ValueError:
                    detail = body
                log.warning(
                    "event=query_stream_error status=%d duration_ms=%.1f request_id=%s trace_id=%s detail=%s",
                    r.status_code, (time.perf_counter() - t0) * 1000.0, stream_req_id, stream_trace_id, str(detail)[:160],
                )
                raise AgentError(r.status_code, str(detail))

            event_name = "message"
            data_buf: list[str] = []
            result_payload: dict[str, Any] | None = None
            status_events = 0

            # Parse Server-Sent Events (SSE) frames delimited by blank lines
            for line in r.iter_lines():
                if line == "":
                    if data_buf:
                        raw = "\n".join(data_buf).strip()
                        data_buf.clear()
                        try:
                            parsed = json.loads(raw)
                        except ValueError:
                            parsed = None
                        if isinstance(parsed, dict):
                            if event_name == "status" and parsed.get("message") and on_status is not None:
                                status_events += 1
                                on_status(str(parsed["message"]))
                            elif event_name == "result":
                                result_payload = parsed
                    event_name = "message"
                elif line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_buf.append(line[5:].lstrip())

            if result_payload is not None:
                log.info(
                    "event=query_stream_complete route=%s source=%s status_events=%d duration_ms=%.1f request_id=%s trace_id=%s",
                    result_payload.get("route"), result_payload.get("answer_source"), status_events,
                    (time.perf_counter() - t0) * 1000.0, stream_req_id, result_payload.get("trace_id") or stream_trace_id,
                )
                return result_payload
    except AgentError:
        raise
    except httpx.HTTPError as exc:
        log.warning("event=query_stream_fallback reason=%s", exc)
    return ask(question, invoice_id, vendor, history=history)


def upload(filename: str, data: bytes) -> dict:
    """Upload raw invoice file bytes to ``POST /upload`` with ``filename`` as a query parameter."""
    return _json("POST", "/upload", params={"filename": filename}, content=data,
                 headers={"Content-Type": "application/octet-stream"})


def scan_now() -> dict:
    """Trigger an immediate incoming-directory scan via ``POST /invoices/scan``."""
    return _json("POST", "/invoices/scan")


def report_html(invoice_id: str, version: int, *, view: str = "review") -> str:
    """Fetch a rendered HTML audit report for ``invoice_id`` at the specified report ``version``."""
    params = {"format": "html"}
    if view != "review":
        params["view"] = view
    return _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/reports/{version}", params=params).text


def report_pdf(invoice_id: str, version: int, *, view: str = "review") -> bytes:
    """Fetch a rendered PDF audit report as bytes for ``invoice_id`` at the specified ``version``."""
    params = {"format": "pdf"}
    if view != "review":
        params["view"] = view
    return _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/reports/{version}", params=params).content


def report_csv(invoice_id: str, version: int, *, view: str = "review") -> bytes:
    """Fetch a CSV export of the audit report as bytes for ``invoice_id`` at the specified ``version``."""
    params = {"format": "csv"}
    if view != "review":
        params["view"] = view
    return _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/reports/{version}", params=params).content


def page_image(invoice_id: str, page: int) -> tuple[bytes, int]:
    """Fetch a rendered PNG preview for ``page`` and return ``(png_bytes, total_page_count)``."""
    r = _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/pages/{page}")
    return r.content, int(r.headers.get("X-Page-Count", "1"))


def original_file(invoice_id: str) -> bytes:
    """Download the archived original invoice file bytes via ``GET /invoices/{invoice_id}/file``."""
    return _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/file").content


def reindex(invoice_id: str | None = None) -> dict:
    """Request Qdrant vector reindexing for a single invoice or all finalized invoices when None."""
    return _json("POST", "/admin/reindex", json={"invoice_id": invoice_id})


def index_stats() -> dict:
    """Fetch current RAG vector index statistics from ``GET /admin/index-stats``."""
    return _json("GET", "/admin/index-stats")


# ---------------------------------------------------------------- mock-erp
def erp_list(kind: str) -> list[dict]:
    """Fetch a list of records from mock-ERP for ``kind`` (``pos``, ``vendors``, or ``skus``)."""
    return _call("GET", f"{ERP_URL}/{kind}").json()
