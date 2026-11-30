"""HTTP clients for the agent (http://agent:8000) and mock-erp (http://mock-erp:8000).

The dashboard READS audit data from Postgres (lib/db.py). Every change
(decision, correction, revalidation, upload, question) goes through the agent
API so the graph stays in charge.
"""
from __future__ import annotations

import os
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .logging_utils import get_logger

log = get_logger("api")

AGENT_URL = os.environ.get("AGENT_URL", "http://agent:8000")
ERP_URL = os.environ.get("ERP_URL", "http://mock-erp:8000")
_TIMEOUT = httpx.Timeout(10.0, read=300.0)   # a decision can trigger a full re-validation


class AgentError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


def _call(method: str, url: str, **kw: Any) -> httpx.Response:
    t0 = time.perf_counter()
    parsed = urlsplit(url)
    target = parsed.netloc or url
    path = parsed.path or "/"
    try:
        r = httpx.request(method, url, timeout=_TIMEOUT, **kw)
    except httpx.HTTPError as exc:
        duration_ms = (time.perf_counter() - t0) * 1000.0
        log.error(
            "event=http_unreachable method=%s target=%s path=%s duration_ms=%.1f error=%s",
            method, target, path, duration_ms, exc,
        )
        raise AgentError(0, f"service unreachable: {exc}") from exc
    duration_ms = (time.perf_counter() - t0) * 1000.0
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        detail_str = str(detail)
        if r.status_code >= 500:
            log.error(
                "event=http_error method=%s target=%s path=%s status=%d duration_ms=%.1f detail=%s",
                method, target, path, r.status_code, duration_ms, detail_str[:160],
            )
        else:
            log.warning(
                "event=http_client_error method=%s target=%s path=%s status=%d duration_ms=%.1f detail=%s",
                method, target, path, r.status_code, duration_ms, detail_str[:160],
            )
        raise AgentError(r.status_code, detail_str)
    # Log mutating actions and slow reads; skip routine fast GET health/page previews
    if method != "GET" or (path != "/health" and "/pages/" not in path and duration_ms >= 500.0):
        log.info(
            "event=http_request method=%s target=%s path=%s status=%d duration_ms=%.1f",
            method, target, path, r.status_code, duration_ms,
        )
    return r


def _json(method: str, path: str, **kw: Any) -> Any:
    r = _call(method, f"{AGENT_URL}{path}", **kw)
    return r.json() if r.content else None


# ---------------------------------------------------------------- agent
def health() -> dict:
    try:
        return _json("GET", "/health")
    except AgentError as exc:
        return {"status": "down", "detail": exc.detail}


def pending_review(invoice_id: str) -> dict | None:
    try:
        return _json("GET", f"/invoices/{invoice_id}/review")
    except AgentError as exc:
        if exc.status == 404:
            return None
        raise


def submit_decision(invoice_id: str, *, action: str, reviewer: str, comment: str | None,
                    corrections: list[dict[str, str | None]]) -> dict:
    return _json("POST", f"/invoices/{invoice_id}/decision",
                 json={"action": action, "reviewer": reviewer, "comment": comment or None, "corrections": corrections})


def revalidate(invoice_id: str, *, requested_by: str, reason: str | None) -> dict:
    return _json("POST", f"/invoices/{invoice_id}/revalidate", json={"requested_by": requested_by, "reason": reason or None})


def ask(
    question: str,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> dict:
    payload: dict[str, Any] = {
        "question": question,
        "invoice_id": invoice_id or None,
        "vendor": vendor or None,
    }
    if history:
        payload["history"] = history
    return _json("POST", "/query", json=payload)


def upload(filename: str, data: bytes) -> dict:
    return _json("POST", "/upload", params={"filename": filename}, content=data,
                 headers={"Content-Type": "application/octet-stream"})


def scan_now() -> dict:
    return _json("POST", "/invoices/scan")


def report_html(invoice_id: str, version: int, *, view: str = "review") -> str:
    params = {"format": "html"}
    if view != "review":
        params["view"] = view
    return _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/reports/{version}", params=params).text


def report_pdf(invoice_id: str, version: int, *, view: str = "review") -> bytes:
    params = {"format": "pdf"}
    if view != "review":
        params["view"] = view
    return _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/reports/{version}", params=params).content


def page_image(invoice_id: str, page: int) -> tuple[bytes, int]:
    """(png bytes, page count)."""
    r = _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/pages/{page}")
    return r.content, int(r.headers.get("X-Page-Count", "1"))


def original_file(invoice_id: str) -> bytes:
    return _call("GET", f"{AGENT_URL}/invoices/{invoice_id}/file").content


def reindex(invoice_id: str | None = None) -> dict:
    return _json("POST", "/admin/reindex", json={"invoice_id": invoice_id})


def index_stats() -> dict:
    return _json("GET", "/admin/index-stats")


# ---------------------------------------------------------------- mock-erp
def erp_list(kind: str) -> list[dict]:
    """kind: pos | vendors | skus"""
    return _call("GET", f"{ERP_URL}/{kind}").json()
