"""HTTP client for mock-erp. ALL ERP data comes through here (spec 3.4).

  404            -> None (record does not exist: a business discrepancy)
  timeout / 5xx  -> retried 3 times, then ErpUnavailableError
                    (technical failure -> invoice goes to validation_error,
                    never auto-approved because the ERP was down)
"""
from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

import httpx

from config.config import get_settings

log = logging.getLogger(__name__)
ATTEMPTS = 3


class ErpUnavailableError(RuntimeError):
    pass


class ErpClient:
    def __init__(self, base_url: str | None = None, timeout: float | None = None) -> None:
        s = get_settings()
        self._client = httpx.Client(base_url=base_url or s.ERP_BASE_URL,
                                    timeout=timeout or s.ERP_TIMEOUT_SECONDS)
        self._cache: dict[str, dict[str, Any] | None] = {}

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ErpClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _get(self, path: str) -> dict[str, Any] | None:
        if path in self._cache:                      # same PO / SKU asked twice in one validation
            return self._cache[path]
        last = "no attempt"
        for attempt in range(1, ATTEMPTS + 1):
            try:
                r = self._client.get(path)
                if r.status_code == 404:
                    self._cache[path] = None
                    return None
                if r.status_code < 500:
                    r.raise_for_status()
                    self._cache[path] = r.json()
                    return self._cache[path]
                last = f"HTTP {r.status_code}"
            except httpx.TransportError as exc:
                last = str(exc) or type(exc).__name__
            log.warning("mock-erp %s failed (%s), attempt %d/%d", path, last, attempt, ATTEMPTS)
            time.sleep(0.5 * attempt)
        raise ErpUnavailableError(f"mock-erp unavailable for {path}: {last}")

    def get_po(self, po_number: str) -> dict[str, Any] | None:
        return self._get(f"/po/{quote(po_number, safe='')}")

    def get_vendor(self, vendor_id: str) -> dict[str, Any] | None:
        return self._get(f"/vendor/{quote(vendor_id, safe='')}")

    def get_sku(self, item_code: str) -> dict[str, Any] | None:
        return self._get(f"/sku/{quote(item_code, safe='')}")

    def health(self) -> bool:
        try:
            return self._client.get("/health", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False
