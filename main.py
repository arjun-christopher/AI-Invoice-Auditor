"""Agent service entry point. Implemented.

Startup order (any failure -> process exits non-zero, visible in
`docker compose logs agent`):
  1. settings + rules.yaml validated
  2. Postgres pools opened
  3. all dependencies reachable (postgres, qdrant, redis, mock-erp)
  4. LangGraph checkpointer tables ensured (schema `agent`)
  5. Qdrant collection + payload indexes ensured
  6. main graph compiled with the checkpointer
  7. folder monitor started
"""
from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from api.routes.routes import router
from config.config import get_settings
from integrations import pool
from workflows import runner
from workflows.checkpointer import create_checkpointer
from workflows.main_graph import build_main_graph
from api.routes.health import wait_for_dependencies
from integrations import vector_store
from config.rules import load_pipeline, load_rules

log = logging.getLogger("app")
http_log = logging.getLogger("api.http")


def _log_service_urls() -> None:
    host = os.environ.get("APP_HOST", "localhost")
    log.info(
        "service_urls dashboard=http://%s:8501 agent_docs=http://%s:8000/docs "
        "agent_health=http://%s:8000/health mock_erp_docs=http://%s:8001/docs "
        "qdrant_dashboard=http://%s:6333/dashboard",
        host, host, host, host, host,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.getLogger().setLevel(settings.LOG_LEVEL.upper())
    log.info("event=startup_begin log_level=%s monitor_enabled=%s",
             settings.LOG_LEVEL.upper(), settings.MONITOR_ENABLED)
    rules, pipeline = load_rules(), load_pipeline()      # invalid config -> startup fails here
    log.info("event=config_loaded currencies=%s max_review_cycles=%s",
             rules.accepted_currencies, pipeline.review.max_review_cycles)

    pool.init_pools()
    wait_for_dependencies()
    checkpointer = create_checkpointer()
    vector_store.ensure_collection()
    runner.set_graph(build_main_graph(checkpointer=checkpointer))
    log.info("event=graph_compiled checkpointer=PostgresSaver")

    app.state.monitor = None
    if settings.MONITOR_ENABLED:
        from agents.watcher import FolderMonitor
        app.state.monitor = FolderMonitor()
        app.state.monitor.start()

    app.state.log_collector = None
    if settings.LOG_COLLECTOR_ENABLED:
        from integrations.log_collector import start_agent_log_collector
        app.state.log_collector = start_agent_log_collector(app)

    _log_service_urls()
    log.info("event=startup_ready service=agent port=8000")
    try:
        yield
    finally:
        log.info("event=shutdown_begin service=agent")
        if app.state.monitor:
            app.state.monitor.stop()
        if app.state.log_collector:
            app.state.log_collector.stop()
        pool.close_pools()
        log.info("event=shutdown_complete service=agent")


app = FastAPI(title="AI Invoice Auditor - agent", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def log_http_requests(request: Request, call_next):
    """Emit concise corporate access logs while suppressing healthy liveness probe spam."""
    t0 = time.perf_counter()
    path = request.url.path
    method = request.method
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
    # Skip routine healthy Docker liveness probes every 10s so logs stay concise
    if path == "/health/live" and status == 200:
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


app.include_router(router)
