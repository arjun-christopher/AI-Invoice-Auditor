"""mock-erp: read-only ERP API over the `erp` schema (seeded from data/ERP_mockdata/*.json).

  GET /health               200 only when Postgres answers
  GET /po/{po_number}       PO + line items           (404 if unknown)
  GET /vendor/{vendor_id}   vendor master record      (404 if unknown)
  GET /sku/{item_code}      SKU master record         (404 if unknown)
  GET /pos | /vendors | /skus   full lists (used by the dashboard data viewer)

Container port 8000 (host 8001). Other containers call http://mock-erp:8000.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

import db
from models import PurchaseOrder, Sku, Vendor

try:
    from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest

    _PROM_OK = True
    _ERP_REGISTRY = CollectorRegistry(auto_describe=True)
    _ERP_HTTP_REQUESTS = Counter(
        "invoice_auditor_http_requests_total",
        "Total HTTP requests handled by mock-erp.",
        ["service", "method", "route", "status_class"],
        registry=_ERP_REGISTRY,
    )
    _ERP_HTTP_DURATION = Histogram(
        "invoice_auditor_http_request_duration_seconds",
        "HTTP request duration in seconds for mock-erp.",
        ["service", "method", "route"],
        buckets=(0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
        registry=_ERP_REGISTRY,
    )
except Exception:  # pragma: no cover - optional in stripped unit test envs
    _PROM_OK = False
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"
    _ERP_REGISTRY = None  # type: ignore[assignment]


def _normalize_route(path: str) -> str:
    """Replace dynamic PO, vendor, and SKU path segments with ``{code}`` for bounded metric labels."""
    return re.sub(r"/(po|vendor|sku)/[^/]+", r"/\1/{code}", path or "/")[:64]


def _extract_trace(request: Request) -> tuple[str, str]:
    """Extract ``(trace_id, request_id)`` from W3C ``traceparent`` and ``x-request-id`` headers.

    Generates fresh UUID hex identifiers when either incoming header is missing or malformed.
    """
    tp = (request.headers.get("traceparent") or "").strip()
    parts = tp.split("-") if tp else []
    trace_id = parts[1] if (len(parts) >= 2 and len(parts[1]) >= 8) else uuid.uuid4().hex
    request_id = (request.headers.get("x-request-id") or "").strip() or uuid.uuid4().hex[:12]
    return trace_id, request_id


class _UtcFormatter(logging.Formatter):
    """Logging formatter that renders timestamps in UTC using ``time.gmtime``."""

    converter = time.gmtime


def _configure_logging() -> None:
    """Attach a UTC stdout handler to ``mock_erp`` and ``uvicorn.error`` loggers."""
    level = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
    fmt = _UtcFormatter(
        fmt="%(asctime)s.%(msecs)03dZ | %(levelname)-7s | mock-erp     | %(name)-25s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(fmt)
    for name in ("mock_erp", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.setLevel(level)
        if not logger.handlers:
            logger.addHandler(handler)
            logger.propagate = False
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


_configure_logging()
log = logging.getLogger("mock_erp.app")
http_log = logging.getLogger("mock_erp.http")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage FastAPI startup and shutdown by opening and closing the Postgres pool."""
    log.info("event=startup_begin service=mock-erp")
    db.open_pool()          # waits for Postgres; raises (container exits) if unreachable
    log.info("event=startup_ready service=mock-erp port=8000")
    try:
        yield
    finally:
        log.info("event=shutdown_begin service=mock-erp")
        db.close_pool()
        log.info("event=shutdown_complete service=mock-erp")


app = FastAPI(title="mock-erp", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def log_http_requests(request: Request, call_next):
    """Emit concise structured access logs with W3C trace correlation + Prometheus RED metrics."""
    t0 = time.perf_counter()
    method = request.method
    path = request.url.path
    client = request.client.host if request.client else "-"
    trace_id, request_id = _extract_trace(request)
    try:
        response = await call_next(request)
    except Exception as exc:
        duration_s = time.perf_counter() - t0
        if _PROM_OK and path != "/metrics":
            route = _normalize_route(path)
            _ERP_HTTP_REQUESTS.labels(service="mock-erp", method=method, route=route, status_class="5xx").inc()
            _ERP_HTTP_DURATION.labels(service="mock-erp", method=method, route=route).observe(duration_s)
        http_log.error(
            "method=%s path=%s status=500 duration_ms=%.1f client=%s request_id=%s trace_id=%s error=%s",
            method, path, duration_s * 1000.0, client, request_id, trace_id, f"{type(exc).__name__}: {exc}",
        )
        raise

    duration_s = time.perf_counter() - t0
    duration_ms = duration_s * 1000.0
    status = response.status_code
    # Echo correlation headers so callers can match downstream ERP logs to upstream traces.
    response.headers.setdefault("X-Request-ID", request_id)
    response.headers.setdefault("X-Trace-ID", trace_id)
    if _PROM_OK and path != "/metrics":
        route = _normalize_route(path)
        _ERP_HTTP_REQUESTS.labels(service="mock-erp", method=method, route=route, status_class=f"{status // 100}xx").inc()
        _ERP_HTTP_DURATION.labels(service="mock-erp", method=method, route=route).observe(duration_s)
    # Suppress noisy 200 OK health/scrape probe logs while keeping failures visible.
    if path in ("/health", "/metrics") and status == 200:
        return response
    if status >= 500:
        http_log.error(
            "method=%s path=%s status=%d duration_ms=%.1f client=%s request_id=%s trace_id=%s",
            method, path, status, duration_ms, client, request_id, trace_id,
        )
    elif status >= 400:
        http_log.warning(
            "method=%s path=%s status=%d duration_ms=%.1f client=%s request_id=%s trace_id=%s",
            method, path, status, duration_ms, client, request_id, trace_id,
        )
    else:
        http_log.info(
            "method=%s path=%s status=%d duration_ms=%.1f client=%s request_id=%s trace_id=%s",
            method, path, status, duration_ms, client, request_id, trace_id,
        )
    return response


@app.get("/metrics")
def metrics() -> Response:
    """Expose Prometheus text-format HTTP metrics unless disabled via ``METRICS_ENABLED``."""
    if os.environ.get("METRICS_ENABLED", "true").strip().lower() in ("false", "0", "no"):
        raise HTTPException(404, "metrics endpoint disabled")
    if not _PROM_OK or _ERP_REGISTRY is None:
        return Response(content=b"# prometheus_client unavailable\n", media_type=CONTENT_TYPE_LATEST)
    return Response(content=generate_latest(_ERP_REGISTRY), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
def health() -> JSONResponse:
    """Check PostgreSQL connectivity and return HTTP 200 (ok) or 503 (degraded)."""
    ok = db.ping()
    if not ok:
        log.warning("event=health_degraded postgres=false")
    return JSONResponse({"status": "ok" if ok else "degraded", "postgres": ok}, status_code=200 if ok else 503)


@app.get("/po/{po_number}", response_model=PurchaseOrder)
def get_po(po_number: str) -> PurchaseOrder:
    """Return a purchase order and its line items, or raise HTTP 404 if not found."""
    po = db.fetch_po(po_number)
    if po is None:
        log.info("event=erp_po_lookup po_number=%s found=False", po_number)
        raise HTTPException(404, f"PO {po_number} not found")
    currencies = sorted({li.currency for li in po.line_items if li.currency})
    log.info(
        "event=erp_po_lookup po_number=%s found=True vendor_id=%s currencies=%s line_items=%d",
        po_number, po.vendor_id, ",".join(currencies) or "-", len(po.line_items),
    )
    return po


@app.get("/vendor/{vendor_id}", response_model=Vendor)
def get_vendor(vendor_id: str) -> Vendor:
    """Return a vendor master record by ID, or raise HTTP 404 if not found."""
    vendor = db.fetch_vendor(vendor_id)
    if vendor is None:
        log.info("event=erp_vendor_lookup vendor_id=%s found=False", vendor_id)
        raise HTTPException(404, f"vendor {vendor_id} not found")
    log.info("event=erp_vendor_lookup vendor_id=%s found=True name=%r currency=%s", vendor_id, vendor.vendor_name, vendor.currency)
    return vendor


@app.get("/sku/{item_code}", response_model=Sku)
def get_sku(item_code: str) -> Sku:
    """Return an SKU master record by item code, or raise HTTP 404 if not found."""
    sku = db.fetch_sku(item_code)
    if sku is None:
        log.info("event=erp_sku_lookup item_code=%s found=False", item_code)
        raise HTTPException(404, f"SKU {item_code} not found")
    log.info(
        "event=erp_sku_lookup item_code=%s found=True category=%s uom=%s gst_rate=%s",
        item_code, sku.category or "-", sku.uom or "-", sku.gst_rate,
    )
    return sku


@app.get("/pos", response_model=list[PurchaseOrder])
def pos() -> list[PurchaseOrder]:
    """Return the complete list of purchase orders from the ``erp`` schema."""
    rows = db.list_pos()
    log.info("event=erp_list resource=pos count=%d", len(rows))
    return rows


@app.get("/vendors", response_model=list[Vendor])
def vendors() -> list[Vendor]:
    """Return the complete list of vendor master records from the ``erp`` schema."""
    rows = db.list_vendors()
    log.info("event=erp_list resource=vendors count=%d", len(rows))
    return rows


@app.get("/skus", response_model=list[Sku])
def skus() -> list[Sku]:
    """Return the complete list of SKU master records from the ``erp`` schema."""
    rows = db.list_skus()
    log.info("event=erp_list resource=skus count=%d", len(rows))
    return rows
