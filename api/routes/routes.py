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
  GET  /invoices/{id}/reports/{v}        report file (?format=json|html)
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
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Literal

import pdfplumber
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from api.schemas import HealthResponse, QueryRequest, QueryResponse, ReindexRequest, RevalidateRequest, RunResult, ScanResponse
from config.config import get_settings
from integrations import repositories as repo
from integrations.locks import InvoiceBusyError
from workflows import runner
from api.routes.health import check_dependencies
from agents.domain import SUPPORTED_EXTENSIONS, HumanDecision, InvoiceStatus
from agents import reporting
from integrations import vector_store

log = logging.getLogger(__name__)
router = APIRouter()


def _uuid(invoice_id: str) -> str:
    try:
        return str(uuid.UUID(invoice_id))
    except ValueError:
        raise HTTPException(422, "invoice_id must be a UUID") from None


# ------------------------------------------------------------------ health
@router.get("/health/live", response_model=HealthResponse, tags=["health"])
def live() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/health", response_model=HealthResponse, tags=["health"])
def ready(request: Request) -> JSONResponse:
    deps = check_dependencies()
    monitor = getattr(request.app.state, "monitor", None)
    monitor_alive = monitor.is_alive() if monitor else None
    ok = all(deps.values()) and monitor_alive is not False
    if not ok:
        log.warning("event=health_degraded deps=%s monitor_alive=%s", deps, monitor_alive)
    body = HealthResponse(status="ok" if ok else "degraded", dependencies=deps, monitor_alive=monitor_alive)
    return JSONResponse(body.model_dump(), status_code=200 if ok else 503)


# ------------------------------------------------------------------ invoices
@router.post("/invoices/scan", response_model=ScanResponse, tags=["invoices"])
def scan_now(request: Request) -> ScanResponse:
    monitor = getattr(request.app.state, "monitor", None)
    if monitor is None:
        raise HTTPException(409, "monitor is disabled")
    return ScanResponse(submitted=monitor.scan_once())


@router.get("/invoices", tags=["invoices"])
def list_invoices(status: InvoiceStatus | None = None, vendor: str | None = Query(None, max_length=200),
                  limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)) -> list[dict]:
    return repo.list_invoices(status=status.value if status else None, vendor=vendor,
                              limit=limit, offset=offset)


@router.get("/invoices/{invoice_id}", tags=["invoices"])
def get_invoice(invoice_id: str) -> dict:
    detail = repo.get_invoice_detail(_uuid(invoice_id))
    if detail is None:
        raise HTTPException(404, "invoice not found")
    return detail


@router.get("/invoices/{invoice_id}/review", tags=["review"])
def get_review(invoice_id: str) -> dict:
    try:
        payload = runner.get_pending_review(_uuid(invoice_id))
    except runner.InvoiceNotFoundError:
        raise HTTPException(404, "invoice not found") from None
    if payload is None:
        raise HTTPException(404, "invoice is not awaiting review")
    return payload


@router.post("/invoices/{invoice_id}/decision", response_model=RunResult, tags=["review"])
def post_decision(invoice_id: str, decision: HumanDecision) -> RunResult:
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
        iid, decision.action.value, decision.reviewer, len(decision.corrections),
        res.get("status"), res.get("awaiting_review"),
    )
    return RunResult(**res)


@router.post("/invoices/{invoice_id}/revalidate", response_model=RunResult, tags=["review"])
def post_revalidate(invoice_id: str, body: RevalidateRequest) -> RunResult:
    iid = _uuid(invoice_id)
    try:
        res = runner.revalidate(iid, requested_by=body.requested_by, reason=body.reason)
    except runner.InvoiceNotFoundError:
        raise HTTPException(404, "invoice not found") from None
    except (runner.NotAwaitingReviewError, InvoiceBusyError) as exc:
        raise HTTPException(409, str(exc)) from None
    log.info(
        "event=revalidate_completed invoice_id=%s requested_by=%s status=%s awaiting_review=%s",
        iid, body.requested_by, res.get("status"), res.get("awaiting_review"),
    )
    return RunResult(**res)


@router.get("/invoices/{invoice_id}/reports", tags=["reports"])
def list_reports(invoice_id: str) -> list[dict]:
    return repo.list_reports(_uuid(invoice_id))


@router.get("/invoices/{invoice_id}/reports/{version}", tags=["reports"])
def get_report(invoice_id: str, version: int,
               format: Literal["json", "html", "pdf"] = "json",  # noqa: A002
               view: Literal["review", "document"] = "review") -> Response:
    iid = _uuid(invoice_id)
    row = repo.get_report(iid, version)
    if row is None:
        raise HTTPException(404, "report not found")
    path_key = "json_path" if format == "json" else "html_path"
    path = Path(row[path_key]).resolve()
    reports_root = get_settings().REPORTS_DIR.resolve()
    if reports_root not in path.parents or not path.is_file():   # no path traversal, file must exist
        raise HTTPException(404, "report file missing on the reports volume")
    if format == "pdf":
        report_data = row.get("report_json")
        if not (isinstance(report_data, dict) and "invoice" in report_data):
            json_path = Path(row["json_path"]).resolve()
            if reports_root not in json_path.parents or not json_path.is_file():
                raise HTTPException(404, "report JSON missing for PDF export")
            import json as _json
            report_data = _json.loads(json_path.read_text(encoding="utf-8"))
        invoice_status = repo.get_invoice_status(iid) if view == "document" else None
        pdf_bytes = reporting.render_pdf(report_data, invoice_status=invoice_status, view=view)
        return Response(
            pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="audit_report_v{version}.pdf"'},
        )
    if format == "html" and isinstance(row.get("report_json"), dict) and "invoice" in row["report_json"]:
        invoice_status = repo.get_invoice_status(iid) if view == "document" else None
        rendered = reporting.render_html(row["report_json"], invoice_status=invoice_status, view=view)
        return Response(rendered, media_type="text/html; charset=utf-8")
    return FileResponse(path, media_type="text/html" if format == "html" else "application/json")


@router.get("/invoices/{invoice_id}/file", tags=["documents"])
def get_file(invoice_id: str) -> FileResponse:
    info = repo.get_file_info(_uuid(invoice_id))
    if info is None:
        raise HTTPException(404, "invoice not found")
    path = Path(info["file_path"])
    if not path.is_file():
        raise HTTPException(404, "original file is no longer on the volume")
    return FileResponse(path, filename=info["file_name"])


@router.get("/invoices/{invoice_id}/pages/{page}", tags=["documents"])
def get_page_image(invoice_id: str, page: int) -> Response:
    """Render one page as PNG for the dashboard document viewer (DOCX has no pages: 404)."""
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
        raise HTTPException(422, "only .pdf, .docx, .png invoices or .json metadata are accepted")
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
    log.info("event=file_uploaded stored_as=%s bytes=%d", target.name, len(data))
    return {"stored_as": target.name, "bytes": len(data)}


# ------------------------------------------------------------------ query
@router.post("/query", response_model=QueryResponse, tags=["query"])
def query(body: QueryRequest) -> QueryResponse:
    history_payload = [m.model_dump() for m in body.history]
    if history_payload:
        res = runner.ask(body.question, invoice_id=body.invoice_id, vendor=body.vendor, history=history_payload)
    else:
        res = runner.ask(body.question, invoice_id=body.invoice_id, vendor=body.vendor)
    log.info(
        "event=query_answered route=%s source=%s low_confidence=%s failed=%s",
        res.get("route"), res.get("answer_source"), res.get("low_confidence"), res.get("failed"),
    )
    return QueryResponse(**res)


# ------------------------------------------------------------------ admin
@router.post("/admin/reindex", tags=["admin"])
def reindex(body: ReindexRequest) -> dict:
    if not body.invoice_id:
        try:
            vector_store.recreate_collection_if_missing_sparse()
        except Exception as exc:  # noqa: BLE001 - best-effort schema upgrade before full reindex
            log.warning("event=reindex_schema_upgrade_skipped error=%s", exc)
    ids = [_uuid(body.invoice_id)] if body.invoice_id else repo.list_indexable_invoice_ids()
    results = [runner.reindex(i) for i in ids]
    failed = [r for r in results if r["index_status"] != "indexed"]
    log.info("event=reindex_completed requested=%d indexed=%d failed=%d",
             len(ids), len(ids) - len(failed), len(failed))
    return {"requested": len(ids), "indexed": len(ids) - len(failed), "failed": failed}


@router.get("/admin/index-stats", tags=["admin"])
def index_stats() -> dict:
    return {"collection": get_settings().QDRANT_COLLECTION, "points": vector_store.count_points()}
