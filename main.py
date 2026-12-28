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

from fastapi import FastAPI

from api.routes.routes import router
from config.config import get_settings
from integrations import pool
from workflows import runner
from workflows.checkpointer import create_checkpointer
from workflows.main_graph import build_main_graph
from api.routes.health import wait_for_dependencies
from integrations import vector_store
from config.rules import load_pipeline, load_rules
from mcp_servers.gateway import mcp_lifespan, mount_mcp_servers
from a2a_servers.gateway import a2a_lifespan, mount_a2a_servers

log = logging.getLogger("app")
http_log = logging.getLogger("api.http")


def _log_service_urls() -> None:
    """Log local HTTP, MCP, and A2A service URLs derived from APP_HOST."""
    host = os.environ.get("APP_HOST", "localhost")
    log.info(
        "service_urls dashboard=http://%s:8501 agent_docs=http://%s:8000/docs "
        "agent_health=http://%s:8000/health mock_erp_docs=http://%s:8001/docs "
        "qdrant_dashboard=http://%s:6333/dashboard "
        "mcp_document=http://%s:8000/mcp/v1/document "
        "mcp_validation=http://%s:8000/mcp/v1/validation "
        "mcp_rag=http://%s:8000/mcp/v1/rag "
        "a2a_card=http://%s:8000/.well-known/agent-card.json "
        "a2a_agents=http://%s:8000/a2a/v1/agents "
        "a2a_orchestrator=http://%s:8000/a2a/v1/orchestrator "
        "a2a_validation=http://%s:8000/a2a/v1/validation "
        "a2a_rag=http://%s:8000/a2a/v1/rag",
        host, host, host, host, host, host, host, host, host, host, host, host, host,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize agent dependencies, workflows, and monitors on startup and tear them down on shutdown.

    Loads settings, business rules, guardrails, and observability; opens DB pools; verifies external
    services; compiles the LangGraph workflow with PostgresSaver; starts optional log collector,
    Ollama setup, folder monitor, and IMAP email monitor; and enters MCP/A2A sub-app lifespans.
    """
    settings = get_settings()
    logging.getLogger().setLevel(settings.LOG_LEVEL.upper())
    log.info("event=startup_begin log_level=%s monitor_enabled=%s mcp_enabled=%s a2a_enabled=%s",
             settings.LOG_LEVEL.upper(), settings.MONITOR_ENABLED, settings.MCP_ENABLED, settings.A2A_ENABLED)
    rules, pipeline = load_rules(), load_pipeline()      # invalid config -> startup fails here
    from integrations import guardrails as rai_guardrails
    from integrations import observability

    gr_health = rai_guardrails.guardrail_health()
    observability.init_observability()
    obs_health = observability.observability_health()
    log.info(
        "event=config_loaded currencies=%s max_review_cycles=%s guardrails_enabled=%s guardrails_mode=%s "
        "observability_enabled=%s observability_mode=%s metrics_enabled=%s",
        rules.accepted_currencies,
        pipeline.review.max_review_cycles,
        gr_health["enabled"],
        gr_health["mode"],
        obs_health["enabled"],
        obs_health["mode"],
        obs_health["metrics_enabled"],
    )

    # Open database pools, verify dependencies, and compile the stateful LangGraph pipeline.
    pool.init_pools()
    wait_for_dependencies()
    checkpointer = create_checkpointer()
    vector_store.ensure_collection()
    runner.set_graph(build_main_graph(checkpointer=checkpointer))
    log.info("event=graph_compiled checkpointer=PostgresSaver")

    # Start optional background log collection and local Ollama model setup tasks.
    app.state.log_collector = None
    if settings.LOG_COLLECTOR_ENABLED:
        from integrations.log_collector import start_agent_log_collector
        app.state.log_collector = start_agent_log_collector(app)

    app.state.ollama_setup = None
    if settings.OLLAMA_AUTO_SETUP:
        from integrations.ollama_setup import start_ollama_auto_setup
        app.state.ollama_setup = start_ollama_auto_setup(settings)

    # Enter MCP and A2A sub-app lifespans, then launch enabled ingestion monitors.
    app.state.monitor = None
    app.state.email_monitor = None
    async with mcp_lifespan(), a2a_lifespan():
        if settings.MONITOR_ENABLED:
            from core_agents.watcher import FolderMonitor
            app.state.monitor = FolderMonitor()
            app.state.monitor.start()

        if settings.IMAP_ENABLED:
            from integrations import repositories as repo
            from core_agents.email_monitor import EmailMonitor

            repo.ensure_email_schema()
            app.state.email_monitor = EmailMonitor()
            app.state.email_monitor.start()

        _log_service_urls()
        log.info(
            "event=startup_ready service=agent port=8000 mcp_enabled=%s a2a_enabled=%s imap_enabled=%s transport=streamable-http+a2a-sse",
            settings.MCP_ENABLED,
            settings.A2A_ENABLED,
            settings.IMAP_ENABLED,
        )
        try:
            yield
        finally:
            log.info("event=shutdown_begin service=agent")
            if app.state.email_monitor:
                app.state.email_monitor.stop()
            if app.state.monitor:
                app.state.monitor.stop()
            if app.state.log_collector:
                app.state.log_collector.stop()
            observability.shutdown_observability()
            pool.close_pools()
            log.info("event=shutdown_complete service=agent")


class _AccessLogMiddleware:
    """Pure ASGI access-log middleware (avoids BaseHTTPMiddleware disconnect crashes on long /mcp/v1/* calls)."""

    def __init__(self, asgi_app) -> None:  # noqa: ANN001
        """Store the wrapped downstream ASGI application."""
        self.app = asgi_app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        """Trace HTTP requests, attach correlation response headers, record metrics, and emit access logs.

        Non-HTTP scopes pass through untouched. For HTTP scopes, extracts or generates request/trace IDs,
        binds correlation context for downstream handlers, observes request latency and status code, and
        suppresses noisy 200 OK logs for liveness probes, metrics scrapes, and MCP/A2A endpoints.
        """
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        t0 = time.perf_counter()
        path = scope.get("path", "")
        method = scope.get("method", "-")
        client_tuple = scope.get("client")
        client = client_tuple[0] if client_tuple else "-"
        status_code = 500

        raw_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or [])
        }
        from a2a_servers.common.telemetry import bind_correlation, build_correlation_from_headers
        from integrations import observability

        corr = build_correlation_from_headers(raw_headers, default_framework="http")

        async def _send(message) -> None:  # noqa: ANN001
            """Capture the response status code and inject X-Request-ID/X-Trace-ID headers if absent."""
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
                hdrs = list(message.get("headers") or [])
                existing = {k.lower() for k, _ in hdrs}
                if b"x-request-id" not in existing:
                    hdrs.append((b"x-request-id", corr.request_id.encode("latin-1")))
                if b"x-trace-id" not in existing:
                    hdrs.append((b"x-trace-id", corr.trace_id.encode("latin-1")))
                message = {**message, "headers": hdrs}
            await send(message)

        with bind_correlation(corr):
            try:
                await self.app(scope, receive, _send)
            except Exception as exc:
                duration_s = time.perf_counter() - t0
                observability.observe_http(
                    service="agent",
                    method=method,
                    path=path,
                    status_code=500,
                    duration_seconds=duration_s,
                )
                http_log.error(
                    "method=%s path=%s status=500 duration_ms=%.1f client=%s request_id=%s trace_id=%s error=%s",
                    method, path, duration_s * 1000.0, client, corr.request_id, corr.trace_id,
                    f"{type(exc).__name__}: {exc}",
                )
                raise

        duration_s = time.perf_counter() - t0
        duration_ms = duration_s * 1000.0
        if path != "/metrics":
            observability.observe_http(
                service="agent",
                method=method,
                path=path,
                status_code=status_code,
                duration_seconds=duration_s,
            )
        # Skip routine healthy Docker liveness probes, /metrics scrapes, and 200 OK /mcp/v1/* or /a2a/v1/* calls
        # (MCP and A2A middlewares emit detailed structured audit logs)
        if (
            path in ("/health/live", "/metrics")
            or path.startswith("/mcp/v1/")
            or path.startswith("/a2a/v1/")
        ) and status_code == 200:
            return
        if status_code >= 500:
            http_log.error(
                "method=%s path=%s status=%d duration_ms=%.1f client=%s request_id=%s trace_id=%s",
                method, path, status_code, duration_ms, client, corr.request_id, corr.trace_id,
            )
        elif status_code >= 400:
            http_log.warning(
                "method=%s path=%s status=%d duration_ms=%.1f client=%s request_id=%s trace_id=%s",
                method, path, status_code, duration_ms, client, corr.request_id, corr.trace_id,
            )
        else:
            http_log.info(
                "method=%s path=%s status=%d duration_ms=%.1f client=%s request_id=%s trace_id=%s",
                method, path, status_code, duration_ms, client, corr.request_id, corr.trace_id,
            )


app = FastAPI(title="AI Invoice Auditor - agent", version="2.3.1", lifespan=lifespan)
app.add_middleware(_AccessLogMiddleware)
app.include_router(router)
mount_mcp_servers(app)
mount_a2a_servers(app)
