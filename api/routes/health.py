"""Dependency checks for /health and fail-fast startup. Implemented."""
from __future__ import annotations

import logging
import time

from config.config import get_settings
from integrations import pool
from integrations import cache, vector_store
from integrations.erp_client import ErpClient

log = logging.getLogger(__name__)


def check_dependencies() -> dict[str, bool]:
    """Probe core runtime dependencies and return a service-to-ready boolean map.

    Always checks PostgreSQL, Qdrant, Redis, and mock-ERP. Conditionally includes
    the MCP and A2A gateways when enabled in runtime settings.
    """
    out: dict[str, bool] = {}
    out["postgres"] = pool.ping()
    try:
        vector_store.get_client().get_collections()
        out["qdrant"] = True
    except Exception:  # noqa: BLE001
        out["qdrant"] = False
    out["redis"] = cache.ping()
    with ErpClient() as erp:
        out["mock_erp"] = erp.health()
    if get_settings().MCP_ENABLED:
        try:
            from mcp_servers.gateway import check_mcp_ready
            out["mcp"] = check_mcp_ready()
        except Exception:  # noqa: BLE001
            out["mcp"] = False
    if get_settings().A2A_ENABLED:
        try:
            from a2a_servers.gateway import check_a2a_ready
            out["a2a"] = check_a2a_ready()
        except Exception:  # noqa: BLE001
            out["a2a"] = False
    return out


def guardrails_status() -> dict[str, object]:
    """Non-blocking RAI guardrail readiness summary (local fallback keeps /health 200)."""
    try:
        from integrations import guardrails

        info = guardrails.guardrail_health()
        return {
            "enabled": info["enabled"],
            "ready": info["ready"],
            "mode": info["mode"],
            "lakera_configured": info["lakera_configured"],
            "guardrails_ai_available": info["guardrails_ai_available"],
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("guardrails status probe failed: %s", exc)
        return {"enabled": False, "ready": True, "mode": "error_fallback"}


def observability_status() -> dict[str, object]:
    """Non-blocking Langfuse & Prometheus observability readiness summary (fail-open)."""
    try:
        from integrations import observability

        info = observability.observability_health()
        return {
            "enabled": info["enabled"],
            "ready": info["ready"],
            "mode": info["mode"],
            "langfuse_configured": info["langfuse_configured"],
            "langfuse_base_url": info["langfuse_base_url"],
            "capture_content": info["capture_content"],
            "metrics_enabled": info["metrics_enabled"],
            "metrics_endpoint": info["metrics_endpoint"],
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("observability status probe failed: %s", exc)
        return {"enabled": False, "ready": True, "mode": "error_fallback"}


def wait_for_dependencies() -> None:
    """Reliability NFR: fail clearly and immediately instead of starting broken.
    Waits up to STARTUP_TIMEOUT_SECONDS (compose healthchecks normally make
    this instant), then raises -> uvicorn exits non-zero -> visible in
    `docker compose logs agent`."""
    deadline = time.monotonic() + get_settings().STARTUP_TIMEOUT_SECONDS
    status: dict[str, bool] = {}
    while time.monotonic() < deadline:
        status = check_dependencies()
        if all(status.values()):
            log.info("all dependencies reachable: %s", status)
            return
        log.warning("waiting for dependencies: %s", {k: v for k, v in status.items() if not v})
        time.sleep(2)
    raise RuntimeError(f"dependencies unreachable after timeout: {status}")
