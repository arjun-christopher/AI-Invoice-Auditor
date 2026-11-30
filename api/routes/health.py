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
    return out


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
