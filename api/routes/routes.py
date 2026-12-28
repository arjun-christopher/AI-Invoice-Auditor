"""HTTP API of the agent service (container port 8000). Implemented routing;
data comes from integrations.repositories (TODO P4) and workflows.runner.

  GET  /health/live                      liveness (process up) - used by the compose healthcheck
  GET  /health                           readiness: postgres, qdrant, redis, mock-erp, monitor
  POST /invoices/scan                    scan incoming/ now (demo convenience)
  GET  /invoices                         list (status, vendor, limit, offset)
  GET  /invoices/{id}                    detail: header, line items, latest report, feedback
  GET  /invoices/{id}/review             pending interrupt payload (404 if not awaiting review)
  POST /invoices/{id}/decision           approve | reject | manual_review (+ corrections)
  POST /invoices/{id}/revalidate         new validation run for a decided / errored invoice
  GET  /invoices/{id}/reports            report versions
  GET  /invoices/{id}/reports/{v}        report file (?format=json|html|pdf|csv)
  GET  /invoices/{id}/file               original document (download)
  GET  /invoices/{id}/pages/{n}          page n as PNG (PDF / PNG invoices) for the document viewer
  POST /upload?filename=...              raw body -> incoming/ (invoice or metadata .json)
  POST /query                            natural-language question (SQL or RAG)
  POST /admin/reindex                    rebuild Qdrant from Postgres (one invoice or all)
  GET  /admin/index-stats                Qdrant point count

Sync `def` endpoints on purpose: FastAPI runs them in a threadpool, and the
graph / DB / LLM calls are blocking.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any, Literal, cast

import pdfplumber
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from api.routes.health import check_dependencies, guardrails_status, observability_status
from api.schemas import (
    EmailAccountCreateRequest,
    EmailPollResponse,
    EmailWebhookResponse,
    HealthResponse,
    PushSubscriptionRequest,
    PushTestRequest,
    QueryRequest,
    QueryResponse,
    ReindexRequest,
    RevalidateRequest,
    RunResult,
    ScanResponse,
)
from config.config import get_settings
from core_agents import reporting
from core_agents.domain import SUPPORTED_EXTENSIONS, HumanDecision, InvoiceStatus
from integrations import mcp_client, vector_store
from integrations import repositories as repo
from integrations.locks import InvoiceBusyError
from workflows import runner

log = logging.getLogger(__name__)
router = APIRouter()


def _uuid(invoice_id: str) -> str:
    """Validate and normalize an invoice UUID path parameter, raising HTTP 422 if malformed."""
    try:
        return str(uuid.UUID(invoice_id))
    except ValueError:
        raise HTTPException(422, "invoice_id must be a UUID") from None


# ------------------------------------------------------------------ health
@router.get("/health/live", response_model=HealthResponse, tags=["health"])
def live() -> HealthResponse:
    """Liveness probe confirming the API process is responsive."""
    return HealthResponse(status="ok")


@router.get("/health", response_model=HealthResponse, tags=["health"])
def ready(request: Request) -> JSONResponse:
    """Readiness probe checking backend dependencies, monitors, guardrails, and observability.

    Returns HTTP 200 when all dependencies and active monitors are healthy, or HTTP 503
    with a ``degraded`` status payload otherwise.
    """
    deps = check_dependencies()
    monitor = getattr(request.app.state, "monitor", None)
    monitor_alive = monitor.is_alive() if monitor else None
    email_mon = getattr(request.app.state, "email_monitor", None)
    email_monitor_alive = email_mon.is_alive() if email_mon else None
    email_accounts_count = email_mon.account_count() if email_mon else None
    ok = all(deps.values()) and monitor_alive is not False and email_monitor_alive is not False
    if not ok:
        log.warning(
            "event=health_degraded deps=%s monitor_alive=%s email_monitor_alive=%s",
            deps,
            monitor_alive,
            email_monitor_alive,
        )
    body = HealthResponse(
        status="ok" if ok else "degraded",
        dependencies=deps,
        monitor_alive=monitor_alive,
        email_monitor_alive=email_monitor_alive,
        email_accounts_count=email_accounts_count,
        guardrails=guardrails_status(),
        observability=observability_status(),
    )
    return JSONResponse(body.model_dump(), status_code=200 if ok else 503)


# ------------------------------------------------------------------ invoices
@router.post("/invoices/scan", response_model=ScanResponse, tags=["invoices"])
def scan_now(request: Request) -> ScanResponse:
    """Trigger an immediate directory scan of ``incoming/`` via the active folder monitor."""
    monitor = getattr(request.app.state, "monitor", None)
    if monitor is None:
        raise HTTPException(409, "monitor is disabled")
    return ScanResponse(submitted=monitor.scan_once())


@router.get("/invoices", tags=["invoices"])
def list_invoices(
    status: InvoiceStatus | None = None,
    vendor: str | None = Query(None, max_length=200),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> list[dict]:
    """Return a paginated list of invoices optionally filtered by workflow status and vendor."""
    return repo.list_invoices(status=status.value if status else None, vendor=vendor, limit=limit, offset=offset)


@router.get("/invoices/{invoice_id}", tags=["invoices"])
def get_invoice(invoice_id: str) -> dict[str, Any]:
    """Return full invoice detail via MCP resource ``audit://invoices/{id}`` (with local fallback)."""
    iid = _uuid(invoice_id)
    if get_settings().MCP_ENABLED:
        mcp_detail = mcp_client.read_json_resource(
            "validation",
            f"audit://invoices/{iid}",
            agent_role="admin_agent",
            context={"invoice_id": iid},
        )
        if not mcp_detail or mcp_detail.get("error") == "invoice not found":
            raise HTTPException(404, "invoice not found")
        return mcp_detail
    detail = repo.get_invoice_detail(iid)
    if detail is None:
        raise HTTPException(404, "invoice not found")
    return detail


@router.get("/invoices/{invoice_id}/review", tags=["review"])
def get_review(invoice_id: str) -> dict:
    """Return the pending HITL interrupt payload for an invoice, or 404 if not awaiting review."""
    try:
        payload = runner.get_pending_review(_uuid(invoice_id))
    except runner.InvoiceNotFoundError:
        raise HTTPException(404, "invoice not found") from None
    if payload is None:
        raise HTTPException(404, "invoice is not awaiting review")
    return payload


@router.post("/invoices/{invoice_id}/decision", response_model=RunResult, tags=["review"])
def post_decision(invoice_id: str, decision: HumanDecision) -> RunResult:
    """Submit a human review decision and optional field corrections to resume the workflow."""
    iid = _uuid(invoice_id)
    try:
        res = runner.submit_decision(iid, decision)
    except runner.InvoiceNotFoundError:
        raise HTTPException(404, "invoice not found") from None
    except runner.NotAwaitingReviewError as exc:
        raise HTTPException(409, str(exc)) from None
    except InvoiceBusyError as exc:
        raise HTTPException(409, str(exc)) from None
    log.info(
        "event=decision_processed invoice_id=%s action=%s reviewer=%s corrections=%d status=%s awaiting_review=%s",
        iid,
        decision.action.value,
        decision.reviewer,
        len(decision.corrections),
        res.get("status"),
        res.get("awaiting_review"),
    )
    return RunResult(**res)


@router.post("/invoices/{invoice_id}/revalidate", response_model=RunResult, tags=["review"])
def post_revalidate(invoice_id: str, body: RevalidateRequest) -> RunResult:
    """Start a fresh validation cycle for an already decided or errored invoice."""
    iid = _uuid(invoice_id)
    try:
        res = runner.revalidate(iid, requested_by=body.requested_by, reason=body.reason)
    except runner.InvoiceNotFoundError:
        raise HTTPException(404, "invoice not found") from None
    except (runner.NotAwaitingReviewError, InvoiceBusyError) as exc:
        raise HTTPException(409, str(exc)) from None
    log.info(
        "event=revalidate_completed invoice_id=%s requested_by=%s status=%s awaiting_review=%s",
        iid,
        body.requested_by,
        res.get("status"),
        res.get("awaiting_review"),
    )
    return RunResult(**res)


@router.get("/invoices/{invoice_id}/reports", tags=["reports"])
def list_reports(invoice_id: str) -> list[dict]:
    """List stored audit report metadata versions for an invoice."""
    return repo.list_reports(_uuid(invoice_id))


@router.get("/invoices/{invoice_id}/reports/{version}", tags=["reports"])
def get_report(
    invoice_id: str,
    version: int,
    format: Literal["json", "html", "pdf", "csv"] = "json",
    view: Literal["review", "document"] = "review",
) -> Response:
    """Serve an invoice audit report version in JSON, HTML, PDF, or CSV format.

    Enforces path confinement under ``REPORTS_DIR`` and renders dynamic CSV, PDF, or
    HTML views from ``report_json`` when available.
    """
    iid = _uuid(invoice_id)
    row = repo.get_report(iid, version)
    if row is None:
        raise HTTPException(404, "report not found")
    path_key = "json_path" if format in ("json", "csv") else "html_path"
    path = Path(row[path_key]).resolve()
    reports_root = get_settings().REPORTS_DIR.resolve()
    if reports_root not in path.parents or not path.is_file():  # no path traversal, file must exist
        raise HTTPException(404, "report file missing on the reports volume")
    # Export formats (PDF/CSV) are rendered on demand from the structured report JSON.
    if format in ("pdf", "csv"):
        report_data = row.get("report_json")
        if not (isinstance(report_data, dict) and "invoice" in report_data):
            json_path = Path(row["json_path"]).resolve()
            if reports_root not in json_path.parents or not json_path.is_file():
                raise HTTPException(404, f"report JSON missing for {format.upper()} export")
            import json as _json

            report_data = _json.loads(json_path.read_text(encoding="utf-8"))
        invoice_status = repo.get_invoice_status(iid) if view == "document" else None
        if format == "csv":
            csv_text = reporting.render_csv(report_data, invoice_status=invoice_status, view=view)
            return Response(
                csv_text,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="audit_report_v{version}.csv"'},
            )
        pdf_bytes = reporting.render_pdf(report_data, invoice_status=invoice_status, view=view)
        return Response(
            pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="audit_report_v{version}.pdf"'},
        )
    # Re-render HTML from report_json when present so the requested view mode is applied.
    if format == "html" and isinstance(row.get("report_json"), dict) and "invoice" in row["report_json"]:
        invoice_status = repo.get_invoice_status(iid) if view == "document" else None
        rendered = reporting.render_html(row["report_json"], invoice_status=invoice_status, view=view)
        return Response(rendered, media_type="text/html; charset=utf-8")
    return FileResponse(path, media_type="text/html" if format == "html" else "application/json")


@router.get("/invoices/{invoice_id}/file", tags=["documents"])
def get_file(invoice_id: str) -> FileResponse:
    """Download the original archived invoice file from disk."""
    info = repo.get_file_info(_uuid(invoice_id))
    if info is None:
        raise HTTPException(404, "invoice not found")
    path = Path(info["file_path"])
    if not path.is_file():
        raise HTTPException(404, "original file is no longer on the volume")
    return FileResponse(path, filename=info["file_name"])


@router.get("/invoices/{invoice_id}/pages/{page}", tags=["documents"])
def get_page_image(invoice_id: str, page: int) -> Response:
    """Render one page as PNG for the dashboard document viewer (DOCX/TXT have no pages: 404)."""
    info = repo.get_file_info(_uuid(invoice_id))
    if info is None:
        raise HTTPException(404, "invoice not found")
    path = Path(info["file_path"])
    if not path.is_file():
        raise HTTPException(404, "original file is no longer on the volume")
    if info["file_type"] == "png":
        if page != 1:
            raise HTTPException(404, "an image has one page")
        return Response(path.read_bytes(), media_type="image/png")
    if info["file_type"] != "pdf":
        raise HTTPException(404, "no page images for this file type")
    with pdfplumber.open(path) as pdf:
        count = len(pdf.pages)
        if not 1 <= page <= count:
            raise HTTPException(404, f"page {page} does not exist (document has {count})")
        image = pdf.pages[page - 1].to_image(resolution=110).original
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"X-Page-Count": str(count)})


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]")


@router.post("/upload", tags=["documents"])
async def upload(request: Request, filename: str = Query(..., min_length=1, max_length=200)) -> dict:
    """Put a file into incoming/ (the monitor picks it up). Body = raw file bytes.
    Written to a hidden temp name first, then renamed, so the monitor never
    sees a half-written file."""
    name = _SAFE_NAME.sub("_", Path(filename).name).strip(" .")
    ext = Path(name).suffix.lower()
    if not name or (ext not in SUPPORTED_EXTENSIONS and ext != ".json"):
        raise HTTPException(422, "only .pdf, .docx, .png, .txt invoices or .json metadata are accepted")
    data = await request.body()
    limit = get_settings().MAX_FILE_SIZE_MB * 1024 * 1024
    if not data or len(data) > limit:
        raise HTTPException(422, f"file must be between 1 byte and {get_settings().MAX_FILE_SIZE_MB} MB")
    incoming = get_settings().INCOMING_DIR
    target = incoming / name
    if target.exists():
        target = incoming / f"{Path(name).stem}_{uuid.uuid4().hex[:6]}{ext}"
    tmp = incoming / f".upload-{uuid.uuid4().hex}{ext}"
    tmp.write_bytes(data)
    os.replace(tmp, target)
    if ext == ".json":
        try:
            from integrations import guardrails

            meta_parsed = json.loads(data.decode("utf-8"))
            if isinstance(meta_parsed, dict):
                guardrails.check_document_input(
                    "",
                    meta_parsed,
                    source="upload_metadata",
                    framework="api",
                )
        except Exception as exc:  # noqa: BLE001 - upload never fails on optional metadata scan
            log.debug("optional upload metadata guardrail scan skipped: %s", exc)
    log.info("event=file_uploaded stored_as=%s bytes=%d", target.name, len(data))
    return {"stored_as": target.name, "bytes": len(data)}


# ------------------------------------------------------------------ query
@router.post("/query", response_model=QueryResponse, tags=["query"])
def query(body: QueryRequest) -> QueryResponse:
    """Answer a natural-language audit question via the SQL/RAG query workflow."""
    history_payload = [m.model_dump() for m in body.history]
    if history_payload:
        res = runner.ask(body.question, invoice_id=body.invoice_id, vendor=body.vendor, history=history_payload)
    else:
        res = runner.ask(body.question, invoice_id=body.invoice_id, vendor=body.vendor)
    log.info(
        "event=query_answered route=%s source=%s low_confidence=%s failed=%s",
        res.get("route"),
        res.get("answer_source"),
        res.get("low_confidence"),
        res.get("failed"),
    )
    return QueryResponse(**res)


@router.post("/query/stream", tags=["query"])
def query_stream(body: QueryRequest) -> StreamingResponse:
    """Stream live A2A ADK RAG Agent stage updates followed by the final verified QueryResponse over SSE."""
    history_payload = [m.model_dump() for m in body.history] or None

    def _event_gen():
        for ev in runner.ask_stream(
            body.question,
            invoice_id=body.invoice_id,
            vendor=body.vendor,
            history=history_payload,
        ):
            ev_name = str(ev.get("event") or "status")
            payload = ev.get("data") if ev_name == "result" else ev
            if ev_name == "result" and isinstance(payload, dict):
                validated = QueryResponse(**payload).model_dump(mode="json")
                log.info(
                    "event=query_stream_answered route=%s source=%s low_confidence=%s failed=%s",
                    validated.get("route"),
                    validated.get("answer_source"),
                    validated.get("low_confidence"),
                    validated.get("failed"),
                )
                yield f"event: result\ndata: {json.dumps(validated, ensure_ascii=False)}\n\n"
            else:
                yield f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ------------------------------------------------------------------ admin
@router.post("/admin/reindex", tags=["admin"])
def reindex(body: ReindexRequest) -> dict:
    """Rebuild Qdrant vectors from PostgreSQL for one invoice or all indexable invoices."""
    if not body.invoice_id:
        try:
            vector_store.recreate_collection_if_missing_sparse()
        except Exception as exc:  # noqa: BLE001 - best-effort schema upgrade before full reindex
            log.warning("event=reindex_schema_upgrade_skipped error=%s", exc)
    ids = [_uuid(body.invoice_id)] if body.invoice_id else repo.list_indexable_invoice_ids()
    results = [runner.reindex(i) for i in ids]
    failed = [r for r in results if r["index_status"] != "indexed"]
    log.info("event=reindex_completed requested=%d indexed=%d failed=%d", len(ids), len(ids) - len(failed), len(failed))
    return {"requested": len(ids), "indexed": len(ids) - len(failed), "failed": failed}


@router.get("/admin/index-stats", tags=["admin"])
def index_stats() -> dict:
    """Return current Qdrant collection statistics via the RAG MCP server."""
    return mcp_client.call_tool("rag", "rag.get_index_stats", {}, agent_role="admin_agent")


@router.get("/admin/guardrails-status", tags=["admin"])
def admin_guardrails_status() -> dict:
    """Return active Responsible AI guardrail policy, engine readiness, and compliance metrics (zero secrets)."""
    from integrations import guardrails

    return guardrails.guardrail_health()


@router.get("/admin/observability-status", tags=["admin"])
def admin_observability_status() -> dict:
    """Return active Langfuse Cloud & Prometheus observability readiness and counters (zero secrets)."""
    from integrations import observability

    return observability.observability_health()


@router.get("/metrics", tags=["observability"], include_in_schema=True)
def prometheus_metrics() -> Response:
    """Expose Prometheus RED + AI Golden Signal metrics for Prometheus & Grafana scraping."""
    from integrations import observability

    if not get_settings().METRICS_ENABLED:
        raise HTTPException(404, "metrics endpoint disabled")
    payload, content_type = observability.render_metrics()
    return Response(content=payload, media_type=content_type)


# ------------------------------------------------------------------ A2A push notifications
_PUSH_ADMIN_SUBJECTS = frozenset({"langgraph_orchestrator", "external_auditor", "a2a_admin", "anonymous"})


def _require_push_auth(request: Request, *, write: bool = False) -> str:
    """Enforce A2A Bearer AuthN/AuthZ on push management endpoints (401/403)."""
    from a2a_servers.common.auth import verify_bearer_token
    from a2a_servers.common.errors import A2AAuthError, A2AScopeError

    try:
        ident = verify_bearer_token(
            request.headers.get("authorization"),
            expected_agent="orchestrator",
        )
    except A2AAuthError as exc:
        raise HTTPException(401, str(exc)) from None
    except A2AScopeError as exc:
        raise HTTPException(403, str(exc)) from None

    if write and ident.subject not in _PUSH_ADMIN_SUBJECTS:
        raise HTTPException(403, f"caller {ident.subject!r} is not permitted to manage push subscriptions")
    return ident.subject


@router.get("/a2a/push/events", tags=["a2a-push"])
def list_push_events() -> dict:
    """List supported A2A & invoice lifecycle push event types and non-sensitive push config status."""
    from a2a_servers.common.push import PUSH_EVENT_TYPES

    s = get_settings()
    return {
        "enabled": bool(s.A2A_PUSH_NOTIFICATIONS_ENABLED),
        "default_url_configured": bool((s.A2A_PUSH_DEFAULT_URL or "").strip()),
        "timeout_seconds": float(s.A2A_PUSH_TIMEOUT_SECONDS),
        "max_retries": int(s.A2A_PUSH_MAX_RETRIES),
        "max_subscriptions": int(s.A2A_PUSH_MAX_SUBSCRIPTIONS),
        "max_payload_bytes": int(s.A2A_PUSH_MAX_PAYLOAD_BYTES),
        "rate_limit_per_min": int(s.A2A_PUSH_RATE_LIMIT_PER_MIN),
        "events": list(PUSH_EVENT_TYPES),
    }


@router.get("/a2a/push/subscriptions", tags=["a2a-push"])
def list_push_subscriptions(request: Request) -> dict:
    """List global project-wide A2A & invoice lifecycle webhook subscriptions (Bearer auth; secrets redacted)."""
    _require_push_auth(request, write=False)
    from a2a_servers.common.task_store import PUSH_SUBSCRIPTION_STORE

    subs = PUSH_SUBSCRIPTION_STORE.list_all(active_only=False)
    return {"subscriptions": subs, "count": len(subs)}


@router.post("/a2a/push/subscriptions", status_code=201, tags=["a2a-push"])
def create_push_subscription(request: Request, body: PushSubscriptionRequest) -> dict:
    """Register an SSRF-validated global webhook subscription for invoice lifecycle & A2A events (Bearer admin auth)."""
    _require_push_auth(request, write=True)
    from a2a_servers.common.push import (
        PUSH_EVENT_TYPES,
        UnsafePushUrlError,
        validate_push_auth_scheme,
        validate_push_header_value,
        validate_push_url,
    )
    from a2a_servers.common.task_store import PUSH_SUBSCRIPTION_STORE

    s = get_settings()
    if not s.A2A_PUSH_NOTIFICATIONS_ENABLED:
        raise HTTPException(503, "A2A push notifications are disabled by configuration")
    if len(PUSH_SUBSCRIPTION_STORE.list_all(active_only=True)) >= int(s.A2A_PUSH_MAX_SUBSCRIPTIONS):
        raise HTTPException(429, f"maximum {s.A2A_PUSH_MAX_SUBSCRIPTIONS} active push subscriptions reached")

    try:
        clean_url = validate_push_url(body.url)
        clean_token = validate_push_header_value(body.token, field_name="token")
        clean_scheme = validate_push_auth_scheme(body.auth_scheme)
    except UnsafePushUrlError as exc:
        raise HTTPException(400, str(exc)) from None

    valid_prefixes = ("invoice.", "a2a.", "push.", "email.")
    clean_events: list[str] = []
    for ev in body.events or ["*"]:
        e = ev.strip()
        if e in PUSH_EVENT_TYPES or (e.endswith(".*") and any(e.startswith(p) for p in valid_prefixes)):
            clean_events.append(e)
        else:
            raise HTTPException(422, f"unsupported push event {e!r}; allowed: {list(PUSH_EVENT_TYPES)}")

    return PUSH_SUBSCRIPTION_STORE.create(
        name=body.name,
        url=clean_url,
        events=clean_events,
        token=clean_token,
        auth_scheme=clean_scheme,
    )


@router.delete("/a2a/push/subscriptions/{subscription_id}", tags=["a2a-push"])
def delete_push_subscription(request: Request, subscription_id: str) -> dict:
    """Delete a global webhook subscription by ID (Bearer admin auth)."""
    _require_push_auth(request, write=True)
    from a2a_servers.common.task_store import PUSH_SUBSCRIPTION_STORE

    removed = PUSH_SUBSCRIPTION_STORE.delete(subscription_id)
    if not removed:
        raise HTTPException(404, f"push subscription {subscription_id!r} not found")
    return {"deleted": True, "subscription_id": subscription_id}


@router.get("/a2a/push/deliveries", tags=["a2a-push"])
def list_push_deliveries(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    invoice_id: str | None = None,
    task_id: str | None = None,
    status: str | None = None,
) -> dict:
    """Inspect recent A2A & invoice lifecycle push notification delivery attempts (Bearer auth)."""
    _require_push_auth(request, write=False)
    from a2a_servers.common.task_store import PUSH_DELIVERY_STORE

    items = PUSH_DELIVERY_STORE.list_recent(
        limit=limit,
        invoice_id=invoice_id,
        task_id=task_id,
        status=status,
    )
    return {"deliveries": items, "count": len(items)}


@router.post("/a2a/push/test", tags=["a2a-push"])
def test_push_webhook(request: Request, body: PushTestRequest) -> dict:
    """Send an HMAC-SHA256 signed ``push.test`` ping to a webhook URL or existing subscription (Bearer admin auth)."""
    _require_push_auth(request, write=True)
    from a2a_servers.common.push import (
        UnsafePushUrlError,
        send_test_push,
        validate_push_auth_scheme,
        validate_push_header_value,
    )
    from a2a_servers.common.task_store import PUSH_SUBSCRIPTION_STORE

    if not get_settings().A2A_PUSH_NOTIFICATIONS_ENABLED:
        raise HTTPException(503, "A2A push notifications are disabled by configuration")

    target_url = (body.url or "").strip()
    token = body.token
    auth_scheme = body.auth_scheme
    sub_id = body.subscription_id
    if sub_id and not target_url:
        sub = PUSH_SUBSCRIPTION_STORE.get(sub_id)
        if sub is None:
            raise HTTPException(404, f"push subscription {sub_id!r} not found")
        target_url = sub["url"]
        token = token or PUSH_SUBSCRIPTION_STORE.get_runtime_token(sub_id)
        auth_scheme = auth_scheme or sub.get("auth_scheme")
    if not target_url:
        raise HTTPException(422, "provide either 'url' or 'subscription_id'")

    try:
        clean_token = validate_push_header_value(token, field_name="token")
        clean_scheme = validate_push_auth_scheme(auth_scheme)
        return send_test_push(target_url, token=clean_token, auth_scheme=clean_scheme, subscription_id=sub_id)
    except UnsafePushUrlError as exc:
        raise HTTPException(400, str(exc)) from None


# ------------------------------------------------------------------ email monitoring & webhooks
def _get_or_init_email_monitor(request: Request, *, allow_lazy_init: bool = False):
    """Return the active ``EmailMonitor`` from app state or global registry, optionally starting one."""
    from core_agents.email_monitor import EmailMonitor, get_active_email_monitor, set_active_email_monitor

    mon = getattr(request.app.state, "email_monitor", None) or get_active_email_monitor()
    if mon is None and allow_lazy_init:
        try:
            repo.ensure_email_schema()
        except Exception as exc:  # noqa: BLE001 - tests may use FakeRepo without live Postgres
            log.debug("email schema init skipped in test/offline mode: %s", exc)
        mon = EmailMonitor()
        mon.start()
        request.app.state.email_monitor = mon
        set_active_email_monitor(mon)
    return mon


@router.post("/email/poll", response_model=EmailPollResponse, tags=["email"])
def poll_email_inboxes(
    request: Request,
    account_id: str | None = Query(default=None, max_length=128),
    batch_limit: int | None = Query(default=None, ge=1, le=2000),
) -> EmailPollResponse:
    """Trigger an immediate poll of one or all concurrently monitored email accounts."""
    mon = _get_or_init_email_monitor(request, allow_lazy_init=False)
    if mon is None:
        raise HTTPException(
            409, "email monitor is disabled (set IMAP_ENABLED=true or add an account via POST /email/accounts)"
        )
    try:
        stats = mon.poll_once(account_id=account_id, batch_limit=batch_limit)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    return EmailPollResponse(**stats.model_dump())


@router.get("/email/accounts", tags=["email"])
def list_email_accounts(request: Request) -> dict:
    """List all monitored email accounts, live status, watermarks, and metrics (zero secrets)."""
    mon = _get_or_init_email_monitor(request, allow_lazy_init=False)
    accounts = mon.list_accounts() if mon else []
    return {
        "enabled": bool(mon is not None or get_settings().IMAP_ENABLED),
        "count": len(accounts),
        "accounts": accounts,
    }


@router.post("/email/accounts", status_code=201, tags=["email"])
def add_email_account(request: Request, body: EmailAccountCreateRequest) -> dict:
    """Bring ANY email ID into active concurrent monitoring at runtime (auto-resolves common IMAP hosts)."""
    from integrations.email_providers import EmailAccountConfig, build_email_provider

    s = get_settings()
    try:
        acct = EmailAccountConfig(
            account_id=body.account_id,
            email=body.email,
            username=body.username,
            password=body.password,
            host=body.host,
            port=body.port,
            use_ssl=body.use_ssl,
            starttls=body.starttls,
            allow_insecure=s.IMAP_ALLOW_INSECURE if body.allow_insecure is None else body.allow_insecure,
            folder=s.IMAP_FOLDER if body.folder is None else body.folder,
            include_spam=s.IMAP_INCLUDE_SPAM if body.include_spam is None else body.include_spam,
            spam_folder=s.IMAP_SPAM_FOLDER if body.spam_folder is None else body.spam_folder,
            poll_interval_seconds=(
                s.IMAP_POLL_INTERVAL_SECONDS if body.poll_interval_seconds is None else body.poll_interval_seconds
            ),
            idle_enabled=s.IMAP_IDLE_ENABLED if body.idle_enabled is None else body.idle_enabled,
            idle_timeout_seconds=(
                s.IMAP_IDLE_TIMEOUT_SECONDS if body.idle_timeout_seconds is None else body.idle_timeout_seconds
            ),
            batch_limit=s.IMAP_BATCH_LIMIT if body.batch_limit is None else body.batch_limit,
            timeout_seconds=s.IMAP_TIMEOUT_SECONDS if body.timeout_seconds is None else body.timeout_seconds,
            connections=s.IMAP_CONNECTIONS_PER_ACCOUNT if body.connections is None else body.connections,
            fetch_criteria=cast(
                Literal["UNSEEN", "ALL"],
                s.IMAP_FETCH_CRITERIA.upper() if body.fetch_criteria is None else body.fetch_criteria,
            ),
            mark_seen_on_invoice=(
                s.IMAP_MARK_SEEN_ON_INVOICE if body.mark_seen_on_invoice is None else body.mark_seen_on_invoice
            ),
            mark_seen_on_terminal=(
                s.IMAP_MARK_SEEN_ON_TERMINAL if body.mark_seen_on_terminal is None else body.mark_seen_on_terminal
            ),
            processed_folder=s.IMAP_PROCESSED_FOLDER if body.processed_folder is None else body.processed_folder,
            discarded_folder=s.IMAP_DISCARDED_FOLDER if body.discarded_folder is None else body.discarded_folder,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None

    provider = build_email_provider(acct)
    if body.verify_connection and not provider.health_check():
        raise HTTPException(502, f"unable to connect to IMAP server {acct.host}:{acct.port} for {acct.email}")

    mon = _get_or_init_email_monitor(request, allow_lazy_init=True)
    result = mon.add_account(acct, provider=provider, start_worker=True)
    spam_companion = acct.build_spam_companion()
    if spam_companion is not None:
        spam_provider = build_email_provider(spam_companion)
        spam_status = mon.add_account(spam_companion, provider=spam_provider, start_worker=True)
        result["spam_account_id"] = spam_status.get("account_id")
        result["spam_folder"] = spam_status.get("folder")
    return result


@router.delete("/email/accounts/{account_id}", tags=["email"])
def remove_email_account(request: Request, account_id: str) -> dict:
    """Stop monitoring and remove an email account by account_id."""
    mon = _get_or_init_email_monitor(request, allow_lazy_init=False)
    if mon is None or not mon.remove_account(account_id):
        raise HTTPException(404, f"email account {account_id!r} not found")
    return {"removed": True, "account_id": account_id}


@router.get("/email/messages", tags=["email"])
def list_email_messages(
    status: str | None = Query(default=None, max_length=32),
    account_id: str | None = Query(default=None, max_length=128),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> list[dict]:
    """Paginated audit view of audit.email_messages."""
    return repo.list_email_messages(status=status, account_id=account_id, limit=limit, offset=offset)


@router.post("/email/messages/{source_id:path}/retry", tags=["email"])
def retry_email_message(source_id: str) -> dict:
    """Reset a retry_exhausted / transient_error email message so the next poll retries it immediately."""
    updated = repo.reset_email_for_retry(source_id)
    if updated is None:
        raise HTTPException(404, f"retryable email message {source_id!r} not found")
    return updated


@router.post("/webhooks/email/{provider}", response_model=EmailWebhookResponse, tags=["email"])
async def receive_email_webhook(request: Request, provider: str) -> EmailWebhookResponse:
    """Company-domain inbound email webhook (HMAC-SHA256 verified) feeding directly into EmailIngestionService."""
    from core_agents.email_ingestion import EmailIngestionService
    from integrations.email_providers.webhook_adapter import (
        WebhookEmailAdapter,
        verify_webhook_signature,
    )

    s = get_settings()
    secret = s.EMAIL_WEBHOOK_SECRET.get_secret_value().strip() if s.EMAIL_WEBHOOK_SECRET else ""
    if not secret:
        raise HTTPException(503, "inbound email webhook is not configured (set EMAIL_WEBHOOK_SECRET)")

    raw_body = await request.body()
    sig = (
        request.headers.get("x-email-signature")
        or request.headers.get("x-hub-signature-256")
        or request.headers.get("x-webhook-signature")
    )
    if not verify_webhook_signature(raw_body=raw_body, signature_header=sig, secret=secret):
        raise HTTPException(401, "invalid or missing webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise TypeError("JSON object expected")
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise HTTPException(422, f"invalid webhook JSON payload: {exc}") from None

    normalized = WebhookEmailAdapter.parse_json_payload(
        provider,
        payload,
        max_attachment_bytes=int(s.MAX_FILE_SIZE_MB) * 1024 * 1024,
    )
    mon = _get_or_init_email_monitor(request, allow_lazy_init=False)
    if mon is not None:
        outcome = mon.ingest_webhook_email(normalized)
    else:
        svc = EmailIngestionService()
        try:
            outcome, _ = svc.process_email(normalized, provider=None)
        finally:
            svc.close()

    return EmailWebhookResponse(
        source_id=outcome.source_id,
        status=outcome.status.value,
        saved_files=len(outcome.saved_artifacts),
        duplicate_checksums=outcome.duplicate_checksums,
        discard_reason=outcome.discard_reason,
    )
