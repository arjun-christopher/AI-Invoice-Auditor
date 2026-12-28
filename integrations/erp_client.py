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
    """Raised when mock-erp fails with transport errors or 5xx responses after all retries."""

    pass


class ErpClient:
    """Synchronous HTTP client for mock-erp with per-instance lookup caching and retries."""

    def __init__(self, base_url: str | None = None, timeout: float | None = None) -> None:
        """Initialize the httpx client and in-memory path cache from overrides or Settings."""
        s = get_settings()
        self._client = httpx.Client(base_url=base_url or s.ERP_BASE_URL,
                                    timeout=timeout or s.ERP_TIMEOUT_SECONDS)
        self._cache: dict[str, dict[str, Any] | None] = {}

    def close(self) -> None:
        """Close the underlying httpx connection pool."""
        self._client.close()

    def __enter__(self) -> "ErpClient":
        """Enter context manager and return this client instance."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Exit context manager and close the underlying HTTP client."""
        self.close()

    def _correlation_headers(self) -> dict[str, str]:
        """Return traceparent and X-Request-ID headers from the active OTel/correlation context."""
        try:
            from a2a_servers.common.telemetry import get_current_correlation
            from integrations import observability

            corr = get_current_correlation()
            return {
                "traceparent": observability.current_traceparent(fallback=corr.traceparent),
                "X-Request-ID": corr.request_id,
            }
        except Exception:  # noqa: BLE001
            return {}

    def _get(self, path: str) -> dict[str, Any] | None:
        """Fetch and cache a JSON resource from mock-erp, retrying on 5xx and transport errors.

        Returns None on HTTP 404 (and caches the miss); raises ErpUnavailableError if all
        attempts fail with 5xx responses or transport exceptions.
        """
        if path in self._cache:                      # same PO / SKU asked twice in one validation
            log.info("event=erp_lookup method=GET path=%s found=%s cached=True duration_ms=0.0", path, self._cache[path] is not None)
            return self._cache[path]
        from integrations import observability

        last = "no attempt"
        t0 = time.perf_counter()
        with observability.start_span(
            "http.mock_erp",
            as_type="tool",
            metadata={"http.method": "GET", "http.path": path},
        ) as span:
            headers = self._correlation_headers()
            for attempt in range(1, ATTEMPTS + 1):
                try:
                    r = self._client.get(path, headers=headers)
                    # 404 represents a missing business record, not a service outage
                    if r.status_code == 404:
                        self._cache[path] = None
                        span.update(output={"status_code": 404, "found": False})
                        log.info(
                            "event=erp_lookup method=GET path=%s status=404 found=False cached=False attempt=%d duration_ms=%.1f",
                            path, attempt, (time.perf_counter() - t0) * 1000.0,
                        )
                        return None
                    # 2xx returns parsed JSON; other 4xx errors propagate immediately
                    if r.status_code < 500:
                        r.raise_for_status()
                        data = r.json()
                        self._cache[path] = data
                        span.update(output={"status_code": r.status_code, "found": True})
                        log.info(
                            "event=erp_lookup method=GET path=%s status=%d found=True cached=False attempt=%d duration_ms=%.1f",
                            path, r.status_code, attempt, (time.perf_counter() - t0) * 1000.0,
                        )
                        return data
                    last = f"HTTP {r.status_code}"
                except httpx.TransportError as exc:
                    last = str(exc) or type(exc).__name__
                log.warning("event=erp_lookup_retry path=%s error=%s attempt=%d/%d", path, last, attempt, ATTEMPTS)
                time.sleep(0.5 * attempt)
            err = ErpUnavailableError(f"mock-erp unavailable for {path}: {last}")
            span.set_error(err)
            log.error(
                "event=erp_lookup_failed path=%s error=%s attempts=%d duration_ms=%.1f",
                path, last, ATTEMPTS, (time.perf_counter() - t0) * 1000.0,
            )
            raise err

    def get_po(self, po_number: str) -> dict[str, Any] | None:
        """Fetch a purchase order record by PO number, or None if not found."""
        return self._get(f"/po/{quote(po_number, safe='')}")

    def get_vendor(self, vendor_id: str) -> dict[str, Any] | None:
        """Fetch a vendor master record by vendor ID, or None if not found."""
        return self._get(f"/vendor/{quote(vendor_id, safe='')}")

    def get_sku(self, item_code: str) -> dict[str, Any] | None:
        """Fetch an item/SKU catalog record by item code, or None if not found."""
        return self._get(f"/sku/{quote(item_code, safe='')}")

    def health(self) -> bool:
        """Return True if mock-erp /health responds with HTTP 200 within 3 seconds."""
        try:
            return self._client.get("/health", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False
