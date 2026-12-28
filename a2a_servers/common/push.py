"""SSRF-hardened push notification validator and HMAC-SHA256 signed webhook delivery
(see docs/features/a2a_protocol.md).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from a2a.server.tasks.push_notification_config_store import PushNotificationConfigStore
from a2a.server.tasks.push_notification_sender import PushNotificationSender
from a2a.types import Task, TaskArtifactUpdateEvent, TaskStatusUpdateEvent
from google.protobuf import json_format

from a2a_servers.common.auth import _get_hmac_secret
from a2a_servers.common.errors import A2ADomainError, sanitize_error_text
from config.config import get_settings

log = logging.getLogger("a2a.push")

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_THIS_HOST_NET = ipaddress.ip_network("0.0.0.0/8")
_BLOCKED_INFRA_PORTS = frozenset({22, 25, 465, 587, 5432, 6379, 6333, 6334, 11434})
_ALLOWED_AUTH_SCHEMES = frozenset({"Bearer", "Basic", "ApiKey", "Token"})
_MAX_PER_TASK_PUSH_CONFIGS = 10

PUSH_EVENT_TYPES: tuple[str, ...] = (
    "*",
    "a2a.task_update",
    "invoice.awaiting_review",
    "invoice.approved",
    "invoice.rejected",
    "invoice.auto_rejected",
    "invoice.validation_error",
    "invoice.failed",
    "invoice.duplicate",
    "invoice.revalidated",
    "invoice.indexed",
    "email.invoice_ingested",
    "push.test",
)

_CLOUD_METADATA_IPS = frozenset({
    "169.254.169.254",
    "fd00:ec2::254",
    "100.100.100.200",
})


class UnsafePushUrlError(A2ADomainError):
    """Webhook destination rejected by SSRF guard."""

    def __init__(self, message: str) -> None:
        """Initialize a non-retryable 400/``INVALID_PARAMS`` error for rejected webhook URLs."""
        super().__init__(message, code="INVALID_PARAMS", jsonrpc_code=-32602, http_status=400, retryable=False)


def _allowed_hosts() -> set[str]:
    """Parse ``A2A_PUSH_ALLOWED_HOSTS`` into a normalized lowercase set of explicitly allowed hostnames."""
    raw = (get_settings().A2A_PUSH_ALLOWED_HOSTS or "").strip()
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def _is_ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private_or_loopback: bool) -> str | None:
    """Return a block reason if ``ip`` targets metadata, link-local, reserved, or disallowed private space."""
    if str(ip) in _CLOUD_METADATA_IPS:
        return "cloud metadata endpoint is forbidden"
    if ip.is_link_local:
        return "link-local address is forbidden"
    if ip.is_multicast:
        return "multicast address is forbidden"
    if ip.is_unspecified:
        return "unspecified address is forbidden"
    if ip.is_reserved:
        return "reserved address is forbidden"
    if isinstance(ip, ipaddress.IPv4Address) and (ip in _CGNAT_NET or ip in _THIS_HOST_NET):
        return "CGNAT/this-host internal address is forbidden"
    if not allow_private_or_loopback:
        if ip.is_loopback:
            return "loopback address is forbidden unless host is in A2A_PUSH_ALLOWED_HOSTS"
        if ip.is_private:
            return "private network address is forbidden unless host is in A2A_PUSH_ALLOWED_HOSTS"
    return None


def _resolve_host_ips(hostname: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve ``hostname`` (or IP literal) to all IPv4/IPv6 addresses, including IPv4-mapped IPv6 forms."""
    # Direct IP literal check first
    try:
        ip = ipaddress.ip_address(hostname.strip("[]"))
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            return [ip, ip.ipv4_mapped]
        return [ip]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafePushUrlError(f"push webhook host {hostname!r} could not be resolved: {exc}") from None

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for _family, _type, _proto, _canon, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        ip = ipaddress.ip_address(raw_ip)
        ips.append(ip)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ips.append(ip.ipv4_mapped)
    if not ips:
        raise UnsafePushUrlError(f"push webhook host {hostname!r} resolved to no IP addresses")
    return ips


def validate_push_url(url: str) -> str:
    """Validate a push notification webhook URL against SSRF, metadata IPs, and insecure schemes."""
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        raise UnsafePushUrlError("push webhook URL must be non-empty and <= 2048 characters")

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise UnsafePushUrlError(f"unsupported push webhook scheme {scheme!r}; only https is allowed")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise UnsafePushUrlError("push webhook URL must include a valid hostname")
    if parsed.username or parsed.password:
        raise UnsafePushUrlError("embedded credentials in push webhook URL are forbidden")

    allowed = _allowed_hosts()
    explicitly_allowed = host in allowed

    if scheme == "http" and not explicitly_allowed:
        raise UnsafePushUrlError(
            f"insecure http:// push webhook rejected for host {host!r} (require https:// or allowlist in A2A_PUSH_ALLOWED_HOSTS)"
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafePushUrlError(f"invalid port in push webhook URL: {exc}") from None
    if port is not None and port in _BLOCKED_INFRA_PORTS and not explicitly_allowed:
        raise UnsafePushUrlError(
            f"push webhook port {port} targets a restricted infrastructure port and is forbidden"
        )

    ips = _resolve_host_ips(host)
    for ip in ips:
        # Cloud metadata and link-local are ALWAYS blocked even if host is allowlisted
        reason = _is_ip_blocked(ip, allow_private_or_loopback=explicitly_allowed)
        if reason:
            raise UnsafePushUrlError(f"push webhook host {host!r} ({ip}) rejected: {reason}")

    return raw


def validate_push_header_value(value: str | None, *, field_name: str = "header") -> str | None:
    """Reject CRLF / control characters to prevent HTTP header injection."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise UnsafePushUrlError(f"invalid control/CRLF characters in push {field_name}")
    return raw


def validate_push_auth_scheme(scheme: str | None) -> str | None:
    """Restrict outbound webhook auth schemes to a safe allowlist."""
    cleaned = validate_push_header_value(scheme, field_name="auth_scheme")
    if cleaned is None:
        return None
    for allowed in _ALLOWED_AUTH_SCHEMES:
        if cleaned.lower() == allowed.lower():
            return allowed
    raise UnsafePushUrlError(
        f"unsupported push auth_scheme {cleaned!r}; allowed: {sorted(_ALLOWED_AUTH_SCHEMES)}"
    )


def _sanitize_push_payload(obj: Any) -> Any:
    """Recursively redact accidental secrets/DSNs/tokens before outbound webhook signing."""
    if isinstance(obj, str):
        return sanitize_error_text(obj, max_len=8000)
    if isinstance(obj, dict):
        return {str(k): _sanitize_push_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_push_payload(v) for v in obj]
    return obj


class _PushHostGuard:
    """Per-host outbound rate limiter (sliding 60s window) & circuit breaker (5 fails -> 60s)."""

    def __init__(self, *, failure_threshold: int = 5, cooldown_seconds: float = 60.0) -> None:
        """Initialize thread-safe rate-limit windows and circuit-breaker thresholds per host."""
        self._lock = threading.Lock()
        self._timestamps: dict[str, list[float]] = {}
        self._failures: dict[str, int] = {}
        self._opened_until: dict[str, float] = {}
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds

    def check_allowed(self, host: str) -> str | None:
        """Return rejection reason if host is rate-limited or circuit-open, else None."""
        now = time.monotonic()
        max_per_min = max(1, int(get_settings().A2A_PUSH_RATE_LIMIT_PER_MIN))
        with self._lock:
            opened_until = self._opened_until.get(host, 0.0)
            if now < opened_until:
                rem = opened_until - now
                return f"push circuit breaker open for {host} ({rem:.0f}s remaining)"
            window = [t for t in self._timestamps.get(host, []) if (now - t) < 60.0]
            if len(window) >= max_per_min:
                self._timestamps[host] = window
                return f"push rate limit exceeded for {host} ({max_per_min}/min)"
            window.append(now)
            self._timestamps[host] = window
        return None

    def record_success(self, host: str) -> None:
        """Reset consecutive failure counts and close any open circuit for ``host``."""
        with self._lock:
            self._failures.pop(host, None)
            self._opened_until.pop(host, None)

    def record_failure(self, host: str) -> None:
        """Increment consecutive failures for ``host`` and open the circuit once threshold is reached."""
        with self._lock:
            cnt = self._failures.get(host, 0) + 1
            self._failures[host] = cnt
            if cnt >= self._failure_threshold:
                self._opened_until[host] = time.monotonic() + self._cooldown_seconds
                log.warning(
                    "event=a2a_push_circuit_open host=%s consecutive_failures=%d cooldown_s=%.0f",
                    host, cnt, self._cooldown_seconds,
                )

    def reset(self) -> None:
        """Clear all rate-limit timestamps, failure counters, and open circuits across all hosts."""
        with self._lock:
            self._timestamps.clear()
            self._failures.clear()
            self._opened_until.clear()


PUSH_HOST_GUARD = _PushHostGuard()


async def is_push_url_safe(url: str) -> bool:
    """Async predicate compatible with ``DefaultRequestHandlerV2(push_url_validator=...)``."""
    try:
        await asyncio.to_thread(validate_push_url, url)
        return True
    except UnsafePushUrlError as exc:
        log.warning("event=a2a_push_url_blocked reason=%s", exc)
        return False


def sign_webhook_payload(payload_bytes: bytes, *, timestamp: int, secret: str) -> str:
    """Compute ``sha256=<hex>`` HMAC signature over ``{timestamp}.{payload}``."""
    signed_input = f"{int(timestamp)}.".encode("utf-8") + payload_bytes
    digest = hmac.new(secret.encode("utf-8"), signed_input, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    payload_bytes: bytes,
    *,
    timestamp: int,
    signature_header: str,
    secret: str,
    max_skew_seconds: int = 300,
    now: int | None = None,
) -> bool:
    """Constant-time verification of ``X-A2A-Signature`` and ``X-A2A-Timestamp``."""
    cur = int(time.time()) if now is None else int(now)
    if abs(cur - int(timestamp)) > max_skew_seconds:
        return False
    expected = sign_webhook_payload(payload_bytes, timestamp=int(timestamp), secret=secret)
    return hmac.compare_digest(expected, (signature_header or "").strip())


def hash_push_token(token: str | None) -> str | None:
    """Hash a webhook bearer/verification token for safe persistence (never store plaintext)."""
    raw = (token or "").strip()
    if not raw:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def deliver_signed_webhook(
    *,
    url: str,
    payload_dict: dict[str, Any],
    event_type: str,
    source: str,
    task_id: str | None = None,
    invoice_id: str | None = None,
    subscription_id: str | None = None,
    token: str | None = None,
    auth_scheme: str | None = None,
    auth_credentials: str | None = None,
    timeout_seconds: float | None = None,
    max_retries: int | None = None,
) -> dict[str, Any]:
    """SSRF-validated, HMAC-SHA256-signed webhook POST with exponential retries and audit logging."""
    from a2a_servers.common.task_store import PUSH_DELIVERY_STORE

    s = get_settings()
    delivery_id = f"dlv-{uuid.uuid4().hex[:14]}"
    eff_timeout = float(timeout_seconds if timeout_seconds is not None else s.A2A_PUSH_TIMEOUT_SECONDS)
    eff_retries = max(1, int(max_retries if max_retries is not None else s.A2A_PUSH_MAX_RETRIES))
    clean_url = (url or "").strip()

    if not clean_url or not await is_push_url_safe(clean_url):
        return PUSH_DELIVERY_STORE.record(
            delivery_id=delivery_id,
            source=source,
            event_type=event_type,
            url=clean_url or "-",
            status="blocked",
            task_id=task_id,
            invoice_id=invoice_id,
            subscription_id=subscription_id,
            attempts=0,
            error_message="URL rejected by SSRF guard",
        )

    host = (urlparse(clean_url).hostname or "").strip().lower()
    guard_reason = PUSH_HOST_GUARD.check_allowed(host)
    if guard_reason:
        log.warning("event=a2a_push_throttled host=%s reason=%s", host, guard_reason)
        return PUSH_DELIVERY_STORE.record(
            delivery_id=delivery_id,
            source=source,
            event_type=event_type,
            url=clean_url,
            status="blocked",
            task_id=task_id,
            invoice_id=invoice_id,
            subscription_id=subscription_id,
            attempts=0,
            error_message=guard_reason,
        )

    try:
        safe_token = validate_push_header_value(token, field_name="token")
        safe_scheme = validate_push_auth_scheme(auth_scheme)
        safe_creds = validate_push_header_value(auth_credentials, field_name="auth_credentials")
    except UnsafePushUrlError as exc:
        return PUSH_DELIVERY_STORE.record(
            delivery_id=delivery_id,
            source=source,
            event_type=event_type,
            url=clean_url,
            status="blocked",
            task_id=task_id,
            invoice_id=invoice_id,
            subscription_id=subscription_id,
            attempts=0,
            error_message=sanitize_error_text(str(exc)),
        )

    sanitized_payload = _sanitize_push_payload(payload_dict)
    payload_bytes = json.dumps(sanitized_payload, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")
    max_payload = int(s.A2A_PUSH_MAX_PAYLOAD_BYTES)
    if len(payload_bytes) > max_payload:
        truncated_envelope = {
            "eventType": event_type,
            "taskId": task_id,
            "invoiceId": invoice_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "truncated": True,
            "summary": "Payload exceeded A2A_PUSH_MAX_PAYLOAD_BYTES; fetch full task via GetTask or GET /invoices/{id}",
        }
        payload_bytes = json.dumps(truncated_envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")

    secret = _get_hmac_secret()
    last_http_status: int | None = None
    last_error: str | None = None

    async with httpx.AsyncClient(timeout=eff_timeout, follow_redirects=False) as client:
        for attempt in range(1, eff_retries + 1):
            # Re-validate DNS before every attempt to mitigate DNS rebinding attacks
            if attempt > 1 and not await is_push_url_safe(clean_url):
                return PUSH_DELIVERY_STORE.record(
                    delivery_id=delivery_id,
                    source=source,
                    event_type=event_type,
                    url=clean_url,
                    status="blocked",
                    task_id=task_id,
                    invoice_id=invoice_id,
                    subscription_id=subscription_id,
                    attempts=attempt - 1,
                    error_message="URL rejected on DNS rebinding re-check",
                )

            ts = int(time.time())
            sig = sign_webhook_payload(payload_bytes, timestamp=ts, secret=secret)
            headers: dict[str, str] = {
                "Content-Type": "application/json",
                "X-A2A-Signature": sig,
                "X-A2A-Timestamp": str(ts),
                "X-A2A-Event-Type": event_type,
                "X-A2A-Delivery-ID": delivery_id,
            }
            if task_id:
                headers["X-A2A-Task-ID"] = task_id
            if invoice_id:
                headers["X-Invoice-ID"] = invoice_id
            if safe_token:
                headers["X-A2A-Notification-Token"] = safe_token
            if safe_creds:
                headers["Authorization"] = f"{safe_scheme or 'Bearer'} {safe_creds}"
            elif safe_scheme and safe_token:
                headers["Authorization"] = f"{safe_scheme} {safe_token}"

            try:
                # Never reflect remote response bodies (prevents blind SSRF data exfiltration)
                resp = await client.post(clean_url, content=payload_bytes, headers=headers)
                last_http_status = int(resp.status_code)
                if 200 <= resp.status_code < 300:
                    PUSH_HOST_GUARD.record_success(host)
                    log.info(
                        "event=a2a_push_delivered delivery_id=%s source=%s event_type=%s task_id=%s "
                        "invoice_id=%s sub_id=%s status=%d attempts=%d",
                        delivery_id, source, event_type, task_id or "-", invoice_id or "-",
                        subscription_id or "-", resp.status_code, attempt,
                    )
                    return PUSH_DELIVERY_STORE.record(
                        delivery_id=delivery_id,
                        source=source,
                        event_type=event_type,
                        url=clean_url,
                        status="delivered",
                        task_id=task_id,
                        invoice_id=invoice_id,
                        subscription_id=subscription_id,
                        http_status=last_http_status,
                        attempts=attempt,
                    )
                last_error = f"HTTP {resp.status_code}"
                log.warning(
                    "event=a2a_push_retry delivery_id=%s event_type=%s task_id=%s sub_id=%s attempt=%d/%d status=%d",
                    delivery_id, event_type, task_id or "-", subscription_id or "-", attempt, eff_retries, resp.status_code,
                )
            except Exception as exc:  # noqa: BLE001
                last_error = sanitize_error_text(f"{type(exc).__name__}: {exc}", max_len=240)
                log.warning(
                    "event=a2a_push_retry delivery_id=%s event_type=%s task_id=%s sub_id=%s attempt=%d/%d error=%s",
                    delivery_id, event_type, task_id or "-", subscription_id or "-", attempt, eff_retries, type(exc).__name__,
                )
            if attempt < eff_retries:
                await asyncio.sleep(min(0.5 * (2 ** (attempt - 1)), 4.0))

    PUSH_HOST_GUARD.record_failure(host)
    return PUSH_DELIVERY_STORE.record(
        delivery_id=delivery_id,
        source=source,
        event_type=event_type,
        url=clean_url,
        status="failed",
        task_id=task_id,
        invoice_id=invoice_id,
        subscription_id=subscription_id,
        http_status=last_http_status,
        attempts=eff_retries,
        error_message=sanitize_error_text(last_error or "delivery failed", max_len=240),
    )


class SignedPushNotificationSender(PushNotificationSender):
    """SSRF-hardened, HMAC-SHA256 signed A2A push webhook dispatcher with exponential retries."""

    def __init__(
        self,
        config_store: PushNotificationConfigStore,
        *,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
    ) -> None:
        """Store the per-task push config store and optional timeout/retry overrides."""
        self._config_store = config_store
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries

    async def send_notification(
        self,
        task_id: str,
        event: Task | TaskStatusUpdateEvent | TaskArtifactUpdateEvent,
    ) -> None:
        """Deliver a serialized A2A task event to deduplicated per-task and global webhook targets."""
        if not get_settings().A2A_PUSH_NOTIFICATIONS_ENABLED:
            return

        from a2a_servers.common.task_store import PUSH_SUBSCRIPTION_STORE

        per_task_configs = await self._config_store.get_info_for_dispatch(task_id)
        event_cls = type(event).__name__
        global_targets = await asyncio.to_thread(PUSH_SUBSCRIPTION_STORE.matching_targets, "a2a.task_update")
        if not per_task_configs and not global_targets:
            return

        ev_dict = json_format.MessageToDict(event)
        invoice_id = None
        if isinstance(ev_dict.get("metadata"), dict):
            invoice_id = ev_dict["metadata"].get("invoice_id")
        payload_dict: dict[str, Any] = {
            "taskId": task_id,
            "eventType": event_cls,
            "event": ev_dict,
            "timestamp": datetime.now(UTC).isoformat(),
        }

        delivered_urls: set[str] = set()
        for cfg in per_task_configs:
            url = (cfg.url or "").strip()
            if not url:
                continue
            delivered_urls.add(url)
            auth_scheme = cfg.authentication.scheme if cfg.HasField("authentication") else None
            auth_creds = cfg.authentication.credentials if cfg.HasField("authentication") else None
            await deliver_signed_webhook(
                url=url,
                payload_dict=payload_dict,
                event_type=event_cls,
                source="a2a_task",
                task_id=task_id,
                invoice_id=str(invoice_id) if invoice_id else None,
                subscription_id=cfg.id or None,
                token=cfg.token or None,
                auth_scheme=auth_scheme,
                auth_credentials=auth_creds,
                timeout_seconds=self._timeout_seconds,
                max_retries=self._max_retries,
            )

        for target in global_targets:
            url = target["url"]
            if url in delivered_urls:
                continue
            delivered_urls.add(url)
            await deliver_signed_webhook(
                url=url,
                payload_dict=payload_dict,
                event_type="a2a.task_update",
                source="a2a_task",
                task_id=task_id,
                invoice_id=str(invoice_id) if invoice_id else None,
                subscription_id=target.get("subscription_id"),
                token=target.get("token"),
                auth_scheme=target.get("auth_scheme"),
                timeout_seconds=self._timeout_seconds,
                max_retries=self._max_retries,
            )


def dispatch_invoice_lifecycle_event(
    event_type: str,
    *,
    invoice_id: str | None,
    payload: dict[str, Any],
    task_id: str | None = None,
    blocking: bool = False,
) -> list[dict[str, Any]] | None:
    """Emit a project-wide signed webhook for invoice lifecycle milestones (best-effort, non-blocking).

    Fast O(1) no-op when ``A2A_PUSH_NOTIFICATIONS_ENABLED=false`` or when zero active
    global subscriptions / ``A2A_PUSH_DEFAULT_URL`` are configured.
    """
    if not get_settings().A2A_PUSH_NOTIFICATIONS_ENABLED:
        return None
    from a2a_servers.common.task_store import PUSH_SUBSCRIPTION_STORE

    if not PUSH_SUBSCRIPTION_STORE.has_any_active():
        return None
    targets = PUSH_SUBSCRIPTION_STORE.matching_targets(event_type)
    if not targets:
        return None

    envelope: dict[str, Any] = {
        "eventType": event_type,
        "invoiceId": invoice_id,
        "taskId": task_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "data": payload,
    }

    async def _run_all() -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for t in targets:
            res = await deliver_signed_webhook(
                url=t["url"],
                payload_dict=envelope,
                event_type=event_type,
                source="invoice_lifecycle",
                task_id=task_id,
                invoice_id=invoice_id,
                subscription_id=t.get("subscription_id"),
                token=t.get("token"),
                auth_scheme=t.get("auth_scheme"),
            )
            results.append(res)
        return results

    if blocking:
        return asyncio.run(_run_all())

    def _bg() -> None:
        try:
            asyncio.run(_run_all())
        except Exception as exc:  # noqa: BLE001 - best-effort must never disturb invoice workflow
            log.warning("event=a2a_push_lifecycle_error event_type=%s error=%s", event_type, exc)

    threading.Thread(target=_bg, name=f"a2a-push-{event_type}", daemon=True).start()
    return None


def send_test_push(
    url: str,
    *,
    token: str | None = None,
    auth_scheme: str | None = None,
    subscription_id: str | None = None,
) -> dict[str, Any]:
    """Send a synchronous HMAC-signed ``push.test`` verification ping and return the delivery record."""
    validate_push_url(url)
    envelope = {
        "eventType": "push.test",
        "timestamp": datetime.now(UTC).isoformat(),
        "data": {
            "service": "ai-invoice-auditor",
            "protocolVersion": "1.0",
            "message": "A2A push notification webhook verification ping",
        },
    }
    return asyncio.run(
        deliver_signed_webhook(
            url=url,
            payload_dict=envelope,
            event_type="push.test",
            source="test_ping",
            subscription_id=subscription_id,
            token=token,
            auth_scheme=auth_scheme,
            max_retries=1,
        )
    )
