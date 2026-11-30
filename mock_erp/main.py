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
import sys
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

import db
from models import PurchaseOrder, Sku, Vendor


class _UtcFormatter(logging.Formatter):
    converter = time.gmtime


def _configure_logging() -> None:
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
    """Emit concise corporate access logs while suppressing healthy /health probe spam."""
    t0 = time.perf_counter()
    method = request.method
    path = request.url.path
    client = request.client.host if request.client else "-"
    try:
        response = await call_next(request)
    except Exception as exc:
        duration_ms = (time.perf_counter() - t0) * 1000.0
        http_log.error(
            "method=%s path=%s status=500 duration_ms=%.1f client=%s error=%s",
            method, path, duration_ms, client, f"{type(exc).__name__}: {exc}",
        )
        raise

    duration_ms = (time.perf_counter() - t0) * 1000.0
    status = response.status_code
    if path == "/health" and status == 200:
        return response
    if status >= 500:
        http_log.error("method=%s path=%s status=%d duration_ms=%.1f client=%s",
                       method, path, status, duration_ms, client)
    elif status >= 400:
        http_log.warning("method=%s path=%s status=%d duration_ms=%.1f client=%s",
                         method, path, status, duration_ms, client)
    else:
        http_log.info("method=%s path=%s status=%d duration_ms=%.1f client=%s",
                      method, path, status, duration_ms, client)
    return response


@app.get("/health")
def health() -> JSONResponse:
    ok = db.ping()
    if not ok:
        log.warning("event=health_degraded postgres=false")
    return JSONResponse({"status": "ok" if ok else "degraded", "postgres": ok}, status_code=200 if ok else 503)


@app.get("/po/{po_number}", response_model=PurchaseOrder)
def get_po(po_number: str) -> PurchaseOrder:
    po = db.fetch_po(po_number)
    if po is None:
        raise HTTPException(404, f"PO {po_number} not found")
    return po


@app.get("/vendor/{vendor_id}", response_model=Vendor)
def get_vendor(vendor_id: str) -> Vendor:
    vendor = db.fetch_vendor(vendor_id)
    if vendor is None:
        raise HTTPException(404, f"vendor {vendor_id} not found")
    return vendor


@app.get("/sku/{item_code}", response_model=Sku)
def get_sku(item_code: str) -> Sku:
    sku = db.fetch_sku(item_code)
    if sku is None:
        raise HTTPException(404, f"SKU {item_code} not found")
    return sku


@app.get("/pos", response_model=list[PurchaseOrder])
def pos() -> list[PurchaseOrder]:
    return db.list_pos()


@app.get("/vendors", response_model=list[Vendor])
def vendors() -> list[Vendor]:
    return db.list_vendors()


@app.get("/skus", response_model=list[Sku])
def skus() -> list[Sku]:
    return db.list_skus()
