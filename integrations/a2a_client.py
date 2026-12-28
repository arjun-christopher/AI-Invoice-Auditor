"""A2A Protocol Client Facade (see docs/features/a2a_protocol.md).

Features:
  * Agent Card discovery cache (``/.well-known/agent-card.json`` + fallback ``/.well-known/agent.json``)
    with TTL ``A2A_CARD_CACHE_TTL_SECONDS`` (default 300s) and discovery timeout 5s.
  * Dedicated background asyncio loop for safe sync -> async calls from LangGraph nodes
    and FastAPI sync routes (matching ``integrations/mcp_client.py``).
  * Dual-mode invocation: synchronous ``message/send`` (``SendMessage``) AND real-time SSE
    ``message/stream`` (``SendStreamingMessage``), plus ``GetTask``, ``ListTasks``,
    ``CancelTask``, ``SubscribeToTask`` (SSE resubscribe), ``GetExtendedAgentCard``,
    and Push Notification Config CRUD (``Create``/``Get``/``List``/``Delete``).
  * Full A2A correlation & session identity propagation: ``taskId``, ``contextId``,
    ``sessionId`` (``X-Session-ID``), ``messageId``, ``referenceTaskIds``, ``historyLength``.
  * Service-to-service Bearer auth (short-lived HMAC-SHA256 JWT) + W3C ``traceparent`` &
    correlation header propagation.
  * Per-target circuit breaker (failure_threshold=5, cooldown=30s) with half-open probe.
  * Timeout tiers (discovery 5s, RAG 90s, validation 120s).
  * Strict fallback semantics: NEVER masks domain errors (``ErpUnavailableError``,
    ``UnsafeSQLError``, ``A2AAuthError``, ``A2AScopeError``, ``ToolValidationError``).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
import logging
import queue
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any, Literal

import httpx

from a2a_servers.common.auth import audience_for_agent, mint_service_token
from a2a_servers.common.errors import (
    A2AAuthError,
    A2ABackpressureError,
    A2ADomainError,
    A2AScopeError,
    A2ATransportError,
    raise_from_a2a_error,
)
from a2a_servers.common.telemetry import a2a_client_span, generate_traceparent, get_current_correlation
from core_agents.rag_agents.sql_tool import UnsafeSQLError
from config.config import get_settings
from integrations.erp_client import ErpUnavailableError
from mcp_servers.common.schemas import ToolValidationError

log = logging.getLogger("a2a.client")

AgentKey = Literal["orchestrator", "validation", "rag"]


# ---------------------------------------------------------------------------
# Dedicated daemon asyncio loop for sync -> async A2A calls
# ---------------------------------------------------------------------------
class _BackgroundLoop:
    """Lazy-started daemon thread running an asyncio event loop for sync-to-async A2A calls."""

    def __init__(self) -> None:
        """Initialize thread-safe loop state without spawning the background thread yet."""
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        """Return the running daemon event loop, starting the background thread if needed."""
        if self._loop is not None and self._loop.is_running():
            return self._loop
        with self._lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _run() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            t = threading.Thread(target=_run, name="a2a-client-loop", daemon=True)
            t.start()
            ready.wait(timeout=5.0)
            self._loop = loop
            self._thread = t
            return loop

    def submit(self, coro) -> concurrent.futures.Future[Any]:
        """Schedule ``coro`` on the background loop preserving the caller's ``contextvars`` (OTel + correlation)."""
        loop = self._ensure_started()
        caller_ctx = contextvars.copy_context()
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()

        def _schedule() -> None:
            try:
                task = loop.create_task(coro, context=caller_ctx)
            except TypeError:
                task = loop.create_task(coro)

            def _done(t: asyncio.Task[Any]) -> None:
                if fut.done():
                    return
                if t.cancelled():
                    fut.cancel()
                else:
                    exc = t.exception()
                    if exc is not None:
                        fut.set_exception(exc)
                    else:
                        fut.set_result(t.result())

            task.add_done_callback(_done)

        loop.call_soon_threadsafe(_schedule)
        return fut

    def run(self, coro, *, timeout: float) -> Any:
        """Schedule a coroutine on the background loop and block up to timeout + 5s for its result."""
        fut = self.submit(coro)
        try:
            return fut.result(timeout=timeout + 5.0)
        except TimeoutError as exc:
            fut.cancel()
            raise A2ATransportError(f"A2A call timed out after {timeout:.1f}s", retryable=True) from exc


_BG_LOOP = _BackgroundLoop()


# ---------------------------------------------------------------------------
# Per-Target Circuit Breaker (failure_threshold=5, cooldown=30s)
# ---------------------------------------------------------------------------
class _CircuitBreaker:
    """Thread-safe per-URL circuit breaker with closed, open, and single-probe half-open states."""

    def __init__(self, *, failure_threshold: int = 5, cooldown_seconds: float = 30.0) -> None:
        """Configure consecutive failure threshold and open-state cooldown duration in seconds."""
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}
        self._half_open_probing: set[str] = set()

    def check_allowed(self, target_url: str) -> None:
        """Verify target_url may be called; raise retryable A2ATransportError when open or probing."""
        now = time.monotonic()
        with self._lock:
            opened = self._opened_at.get(target_url)
            if opened is None:
                return
            if (now - opened) < self.cooldown_seconds:
                raise A2ATransportError(
                    f"A2A circuit breaker open for {target_url} (cooldown remaining {self.cooldown_seconds - (now - opened):.1f}s)",
                    retryable=True,
                )
            # Half-open: allow one probe call
            if target_url in self._half_open_probing:
                raise A2ATransportError(f"A2A circuit breaker half-open probe in progress for {target_url}", retryable=True)
            self._half_open_probing.add(target_url)

    def record_success(self, target_url: str) -> None:
        """Reset failure counters and close the circuit for target_url after a successful call."""
        with self._lock:
            self._failures.pop(target_url, None)
            self._opened_at.pop(target_url, None)
            self._half_open_probing.discard(target_url)

    def record_failure(self, target_url: str) -> None:
        """Increment consecutive transport failures and open the circuit once threshold is reached."""
        with self._lock:
            self._half_open_probing.discard(target_url)
            count = self._failures.get(target_url, 0) + 1
            self._failures[target_url] = count
            if count >= self.failure_threshold:
                self._opened_at[target_url] = time.monotonic()
                log.warning(
                    "event=a2a_circuit_opened target=%s consecutive_failures=%d cooldown_s=%.1f",
                    target_url, count, self.cooldown_seconds,
                )

    def reset(self) -> None:
        """Clear all recorded failure counts, open timestamps, and half-open probe locks."""
        with self._lock:
            self._failures.clear()
            self._opened_at.clear()
            self._half_open_probing.clear()

    def state_for(self, target_url: str) -> str:
        """Return the current breaker state (``closed``, ``open``, or ``half-open``) for target_url."""
        with self._lock:
            opened = self._opened_at.get(target_url)
            if opened is None:
                return "closed"
            if (time.monotonic() - opened) < self.cooldown_seconds:
                return "open"
            return "half-open"


CIRCUIT_BREAKER = _CircuitBreaker(failure_threshold=5, cooldown_seconds=30.0)


# ---------------------------------------------------------------------------
# Agent Card Discovery Cache
# ---------------------------------------------------------------------------
_CARD_CACHE_LOCK = threading.Lock()
_CARD_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def clear_card_cache() -> None:
    """Evict all cached Agent Card discovery entries."""
    with _CARD_CACHE_LOCK:
        _CARD_CACHE.clear()


def reset_client_state() -> None:
    """Clear cached Agent Cards and reset all per-target circuit breaker states."""
    clear_card_cache()
    CIRCUIT_BREAKER.reset()


def agent_url(agent_key: AgentKey) -> str:
    """Resolve the configured base HTTP URL (without trailing slash) for an A2A agent key."""
    s = get_settings()
    return {
        "orchestrator": s.A2A_ORCHESTRATOR_URL,
        "validation": s.A2A_VALIDATION_URL,
        "rag": s.A2A_RAG_URL,
    }[agent_key].rstrip("/")


def _timeout_for_agent(agent_key: AgentKey) -> float:
    """Compute the HTTP read timeout for agent_key, expanding when local Ollama inference is active."""
    s = get_settings()
    base = {
        "validation": float(s.A2A_TIMEOUT_VALIDATION_SECONDS),
        "rag": float(s.A2A_TIMEOUT_RAG_SECONDS),
        "orchestrator": float(max(s.A2A_TIMEOUT_VALIDATION_SECONDS, s.A2A_TIMEOUT_RAG_SECONDS)),
    }[agent_key]
    if (s.OLLAMA_API_BASE or "").strip():
        return max(base, float(s.OLLAMA_TIMEOUT_SECONDS) * 2.0 + 30.0)
    return base


def _build_headers(
    agent_key: AgentKey,
    *,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
    context: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build A2A v1.0 HTTP headers with correlation IDs, traceparent, and optional HMAC Bearer JWT."""
    s = get_settings()
    ctx = context or {}
    cur = get_current_correlation()
    from integrations import observability

    tp = str(ctx.get("traceparent") or observability.current_traceparent(fallback=cur.traceparent))
    req_id = str(ctx.get("request_id") or cur.request_id or uuid.uuid4().hex[:12])
    invoice_id = str(ctx.get("invoice_id") or cur.invoice_id or "")
    thread_id = str(ctx.get("thread_id") or cur.thread_id or "")
    session_id = str(ctx.get("session_id") or cur.session_id or "")

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "A2A-Version": "1.0",
        "X-Request-ID": req_id,
        "X-Caller-Framework": caller_framework,
        "traceparent": tp,
    }
    if invoice_id:
        headers["X-Invoice-ID"] = invoice_id
    if thread_id:
        headers["X-Thread-ID"] = thread_id
    if session_id:
        headers["X-Session-ID"] = session_id

    # Mint a short-lived service-to-service JWT scoped to the target agent audience
    auth_mode = (s.A2A_AUTH_MODE or "hmac").strip().lower()
    if auth_mode == "hmac":
        tok = mint_service_token(
            subject=caller_role,
            audience=audience_for_agent(agent_key),
            ttl_seconds=300,
        )
        headers["Authorization"] = f"Bearer {tok}"
    return headers


def _is_transient_transport_error(exc: BaseException) -> bool:
    """Return True if exc is a retryable network/5xx error and not an auth or domain exception."""
    if isinstance(exc, A2ATransportError):
        return exc.retryable
    if isinstance(exc, (A2AAuthError, A2AScopeError, ErpUnavailableError, UnsafeSQLError, ToolValidationError)):
        return False
    if isinstance(exc, (httpx.TransportError, ConnectionError, OSError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return exc.response.status_code in (502, 503, 504)
    return False


async def adiscover_agent_card(
    agent_key: AgentKey,
    *,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Discover an agent's A2A Agent Card via ``/.well-known/agent-card.json`` (cached by TTL)."""
    base_url = agent_url(agent_key)
    s = get_settings()
    ttl = float(s.A2A_CARD_CACHE_TTL_SECONDS)

    if use_cache:
        with _CARD_CACHE_LOCK:
            cached = _CARD_CACHE.get(base_url)
            if cached is not None and (time.monotonic() - cached[0]) < ttl:
                return dict(cached[1])

    timeout = float(s.A2A_TIMEOUT_DISCOVERY_SECONDS)
    last_exc: Exception | None = None
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for suffix in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
            try:
                resp = await client.get(f"{base_url}{suffix}")
                if resp.status_code == 200:
                    card = resp.json()
                    if isinstance(card, dict):
                        with _CARD_CACHE_LOCK:
                            _CARD_CACHE[base_url] = (time.monotonic(), card)
                        return dict(card)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc

    raise A2ATransportError(
        f"failed to discover Agent Card at {base_url}: {type(last_exc).__name__ if last_exc else 'HTTP error'}",
        retryable=True,
    )


def discover_agent_card(agent_key: AgentKey, *, use_cache: bool = True) -> dict[str, Any]:
    """Synchronous wrapper around ``adiscover_agent_card`` executed on the background event loop."""
    return _BG_LOOP.run(
        adiscover_agent_card(agent_key, use_cache=use_cache),
        timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 2.0,
    )


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 Payload Builders & Result Extractors (A2A v1.0 Protocol)
# ---------------------------------------------------------------------------
def _make_send_rpc_payload(
    *,
    method: str,
    skill: str,
    data: dict[str, Any],
    context_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    message_id: str | None = None,
    reference_task_ids: list[str] | None = None,
    history_length: int | None = None,
    accepted_output_modes: list[str] | None = None,
    push_notification_config: dict[str, Any] | None = None,
    blocking: bool = True,
    text: str | None = None,
) -> dict[str, Any]:
    """Assemble an A2A v1.0 JSON-RPC 2.0 request envelope for SendMessage or SendStreamingMessage."""
    parts: list[dict[str, Any]] = [{"data": data, "mediaType": "application/json"}]
    if text:
        parts.insert(0, {"text": text, "mediaType": "text/plain"})
    eff_context_id = context_id or session_id
    msg_meta: dict[str, Any] = {"skill": skill}
    if session_id:
        msg_meta["sessionId"] = session_id
    elif eff_context_id:
        msg_meta["sessionId"] = eff_context_id
    msg: dict[str, Any] = {
        "messageId": message_id or uuid.uuid4().hex,
        "role": "ROLE_USER",
        "parts": parts,
        "metadata": msg_meta,
    }
    if eff_context_id:
        msg["contextId"] = eff_context_id
    if task_id:
        msg["taskId"] = task_id
    if reference_task_ids:
        msg["referenceTaskIds"] = [str(r) for r in reference_task_ids if str(r).strip()]

    config: dict[str, Any] = {"returnImmediately": not blocking}
    if history_length is not None:
        config["historyLength"] = int(history_length)
    if accepted_output_modes:
        config["acceptedOutputModes"] = list(accepted_output_modes)
    if push_notification_config:
        config["taskPushNotificationConfig"] = dict(push_notification_config)

    return {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex[:12],
        "method": method,
        "params": {
            "message": msg,
            "configuration": config,
        },
    }


def _extract_error_from_parts(parts: list[dict[str, Any]] | None) -> tuple[str, str] | None:
    """Extract a ``(code, message)`` error pair from A2A message parts, falling back to text."""
    text_fallback = ""
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        data = p.get("data")
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and err.get("code"):
                return str(err["code"]), str(err.get("message") or err["code"])
        if p.get("text"):
            text_fallback = str(p["text"])
    if text_fallback:
        return "A2A_TASK_FAILED", text_fallback
    return None


def _normalize_numbers(obj: Any) -> Any:
    """Recursively convert integer-valued floats in JSON payloads back to Python ints."""
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float) and obj.is_integer():
        return int(obj)
    if isinstance(obj, dict):
        return {k: _normalize_numbers(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalize_numbers(v) for v in obj]
    return obj


def _extract_artifact_data(artifacts: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """Return the normalized JSON dict from the last artifact DataPart, or None if absent."""
    for art in reversed(artifacts or []):
        if not isinstance(art, dict):
            continue
        for part in art.get("parts") or []:
            if isinstance(part, dict) and isinstance(part.get("data"), dict):
                return _normalize_numbers(part["data"])
    return None


def _extract_status_text(status_obj: dict[str, Any] | None) -> str:
    """Return the first plain-text message part from an A2A task status object, or ``""``."""
    if not isinstance(status_obj, dict):
        return ""
    msg = status_obj.get("message")
    if isinstance(msg, dict):
        for p in msg.get("parts") or []:
            if isinstance(p, dict) and p.get("text"):
                return str(p["text"])
    return ""


def _check_rpc_error_envelope(body: dict[str, Any]) -> None:
    """Inspect a JSON-RPC response body and raise the mapped A2A or domain exception on error."""
    err = body.get("error")
    if not isinstance(err, dict):
        return
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    code = str(data.get("code") or "")
    msg = str(err.get("message") or "A2A JSON-RPC error")
    rpc_code = int(err.get("code", -32000))
    if not code:
        if rpc_code == -32001:
            code = "UNAUTHORIZED" if "unauth" in msg.lower() else "TASK_NOT_FOUND"
        elif rpc_code == -32003:
            code = "FORBIDDEN"
        elif rpc_code == -32602:
            code = "INVALID_PARAMS"
        elif rpc_code == -32029:
            code = "RATE_LIMITED"
        else:
            code = "A2A_ERROR"
    raise_from_a2a_error(code, msg)


def _normalize_task_state(raw_state: str | None) -> str:
    """Normalize an A2A ``TASK_STATE_*`` enum string into lowercase snake_case."""
    s = str(raw_state or "").strip().upper()
    s = s.removeprefix("TASK_STATE_")
    return s.lower().replace("-", "_")


def _raise_if_failed_status(status_obj: dict[str, Any], metadata: dict[str, Any] | None = None) -> None:
    """Raise the mapped error via ``raise_from_a2a_error`` if task status state is ``failed``."""
    state = _normalize_task_state(status_obj.get("state"))
    if state != "failed":
        return
    if isinstance(metadata, dict) and isinstance(metadata.get("error"), dict):
        err = metadata["error"]
        raise_from_a2a_error(str(err.get("code") or "A2A_TASK_FAILED"), str(err.get("message") or "A2A task failed"))
    msg = status_obj.get("message")
    if isinstance(msg, dict):
        extracted = _extract_error_from_parts(msg.get("parts"))
        if extracted:
            raise_from_a2a_error(extracted[0], extracted[1])
    raise_from_a2a_error("A2A_TASK_FAILED", "Remote A2A task failed")


# ---------------------------------------------------------------------------
# Async Protocol Operations (SendMessage, SendStreamingMessage, Get/Cancel/Resubscribe)
# ---------------------------------------------------------------------------
async def asend_message(
    agent_key: AgentKey,
    skill: str,
    payload: dict[str, Any],
    *,
    context_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    message_id: str | None = None,
    reference_task_ids: list[str] | None = None,
    history_length: int | None = None,
    accepted_output_modes: list[str] | None = None,
    push_notification_config: dict[str, Any] | None = None,
    blocking: bool = True,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Invoke a remote A2A agent synchronously via ``SendMessage`` and return its artifact DataPart."""
    url = agent_url(agent_key)
    CIRCUIT_BREAKER.check_allowed(url)
    eff_timeout = float(timeout or _timeout_for_agent(agent_key))
    eff_ctx = dict(context or {})
    if session_id or context_id:
        eff_ctx.setdefault("session_id", session_id or context_id)
    headers = _build_headers(
        agent_key,
        caller_role=caller_role,
        caller_framework=caller_framework,
        context=eff_ctx,
    )
    body = _make_send_rpc_payload(
        method="SendMessage",
        skill=skill,
        data=payload,
        context_id=context_id,
        session_id=session_id,
        task_id=task_id,
        message_id=message_id,
        reference_task_ids=reference_task_ids,
        history_length=history_length,
        accepted_output_modes=accepted_output_modes,
        push_notification_config=push_notification_config,
        blocking=blocking,
    )
    invoice_id = str((context or {}).get("invoice_id") or payload.get("invoice_id") or "")

    target_fw = "langgraph" if agent_key == "orchestrator" else "google-adk"
    with a2a_client_span(
        agent=audience_for_agent(agent_key),
        skill=skill,
        mode="send",
        invoice_id=invoice_id,
        caller=caller_role,
        caller_framework=caller_framework,
        target_framework=target_fw,
    ) as span:
        try:
            async with httpx.AsyncClient(timeout=eff_timeout, follow_redirects=False) as client:
                resp = await client.post(url, json=body, headers=headers)
        except Exception as exc:  # noqa: BLE001
            CIRCUIT_BREAKER.record_failure(url)
            raise A2ATransportError(f"A2A SendMessage to {agent_key}/{skill} failed: {type(exc).__name__}: {exc}") from exc

        if resp.status_code in (502, 503, 504):
            CIRCUIT_BREAKER.record_failure(url)
            raise A2ATransportError(f"A2A endpoint {url} returned HTTP {resp.status_code}")

        try:
            rpc_resp = resp.json()
        except ValueError as exc:
            CIRCUIT_BREAKER.record_failure(url)
            raise A2ATransportError(f"A2A endpoint {url} returned invalid JSON (HTTP {resp.status_code})") from exc

        if resp.status_code in (401, 403, 413, 429) or "error" in rpc_resp:
            # Auth/RBAC/validation errors do NOT trip transport circuit breaker
            _check_rpc_error_envelope(rpc_resp)
            if resp.status_code == 401:
                raise A2AAuthError("Unauthorized A2A request")
            if resp.status_code == 403:
                raise A2AScopeError("Forbidden A2A request")
            if resp.status_code == 429:
                raise A2ABackpressureError("A2A rate limited")
            raise A2ATransportError(f"A2A HTTP {resp.status_code}: {resp.text[:200]}")

        CIRCUIT_BREAKER.record_success(url)
        result = rpc_resp.get("result") or {}
        task = result.get("task") if isinstance(result, dict) and "task" in result else result
        if isinstance(task, dict):
            span["task_id"] = str(task.get("id") or "-")
            span["context_id"] = str(task.get("contextId") or "-")
            status_obj = task.get("status") or {}
            _raise_if_failed_status(status_obj, task.get("metadata"))
            art_data = _extract_artifact_data(task.get("artifacts"))
            if art_data is not None:
                return art_data
            return task
        raise A2ADomainError(f"Unexpected A2A SendMessage response from {agent_key}")


async def _aiter_sse_rpc_events(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    *,
    eff_timeout: float,
    label: str,
) -> AsyncIterator[dict[str, Any]]:
    """Stream and normalize A2A SSE JSON-RPC events for ``SendStreamingMessage`` & ``SubscribeToTask``."""
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, read=eff_timeout),
            follow_redirects=False,
        ) as client:
            async with client.stream("POST", url, json=body, headers=headers) as resp:
                if resp.status_code in (502, 503, 504):
                    CIRCUIT_BREAKER.record_failure(url)
                    raise A2ATransportError(f"A2A stream {url} returned HTTP {resp.status_code}")

                ctype = (resp.headers.get("content-type") or "").lower()
                if resp.status_code >= 400 or "application/json" in ctype:
                    raw = await resp.aread()
                    try:
                        rpc_resp = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        rpc_resp = {}
                    _check_rpc_error_envelope(rpc_resp)
                    if resp.status_code >= 500:
                        CIRCUIT_BREAKER.record_failure(url)
                        raise A2ATransportError(f"A2A stream HTTP {resp.status_code}")
                    raise A2ADomainError(f"A2A stream HTTP {resp.status_code}: {raw[:200]!r}")

                # Buffer multiline SSE data: fields until blank-line frame delimiter
                CIRCUIT_BREAKER.record_success(url)
                data_buf: list[str] = []
                async for line in resp.aiter_lines():
                    if line == "":
                        if not data_buf:
                            continue
                        raw_json = "\n".join(data_buf).strip()
                        data_buf.clear()
                        if not raw_json or raw_json == "[DONE]":
                            continue
                        try:
                            frame = json.loads(raw_json)
                        except ValueError:
                            continue
                        _check_rpc_error_envelope(frame)
                        res = frame.get("result")
                        if not isinstance(res, dict):
                            continue

                        if "statusUpdate" in res and isinstance(res["statusUpdate"], dict):
                            su = res["statusUpdate"]
                            st_obj = su.get("status") or {}
                            meta = su.get("metadata") if isinstance(su.get("metadata"), dict) else {}
                            _raise_if_failed_status(st_obj, meta)
                            yield {
                                "type": "status",
                                "task_id": su.get("taskId") or "",
                                "context_id": su.get("contextId") or "",
                                "state": _normalize_task_state(st_obj.get("state")),
                                "stage": str(meta.get("stage") or ""),
                                "message": _extract_status_text(st_obj),
                                "metadata": meta,
                            }
                        elif "artifactUpdate" in res and isinstance(res["artifactUpdate"], dict):
                            au = res["artifactUpdate"]
                            art = au.get("artifact") or {}
                            art_data = _extract_artifact_data([art])
                            yield {
                                "type": "artifact",
                                "task_id": au.get("taskId") or "",
                                "context_id": au.get("contextId") or "",
                                "name": art.get("name") or "",
                                "data": art_data,
                                "metadata": art.get("metadata") or au.get("metadata") or {},
                                "last_chunk": bool(au.get("lastChunk", True)),
                            }
                        elif "task" in res and isinstance(res["task"], dict):
                            t_obj = res["task"]
                            st_obj = t_obj.get("status") or {}
                            _raise_if_failed_status(st_obj, t_obj.get("metadata"))
                            yield {
                                "type": "task",
                                "task_id": t_obj.get("id") or "",
                                "context_id": t_obj.get("contextId") or "",
                                "state": _normalize_task_state(st_obj.get("state")),
                                "data": _extract_artifact_data(t_obj.get("artifacts")),
                                "task": t_obj,
                            }
                    elif line.startswith("data:"):
                        data_buf.append(line[5:].lstrip())
    except (A2AAuthError, A2AScopeError, ErpUnavailableError, UnsafeSQLError, ToolValidationError, A2ADomainError):
        raise
    except Exception as exc:  # noqa: BLE001
        CIRCUIT_BREAKER.record_failure(url)
        raise A2ATransportError(f"A2A SSE stream ({label}) failed: {type(exc).__name__}: {exc}") from exc


async def aiter_stream_message(
    agent_key: AgentKey,
    skill: str,
    payload: dict[str, Any],
    *,
    context_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    message_id: str | None = None,
    reference_task_ids: list[str] | None = None,
    history_length: int | None = None,
    accepted_output_modes: list[str] | None = None,
    push_notification_config: dict[str, Any] | None = None,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Consume real-time A2A SSE ``SendStreamingMessage`` events from a remote A2A agent."""
    url = agent_url(agent_key)
    CIRCUIT_BREAKER.check_allowed(url)
    eff_timeout = float(timeout or _timeout_for_agent(agent_key))
    eff_ctx = dict(context or {})
    if session_id or context_id:
        eff_ctx.setdefault("session_id", session_id or context_id)
    headers = _build_headers(
        agent_key,
        caller_role=caller_role,
        caller_framework=caller_framework,
        context=eff_ctx,
    )
    headers["Accept"] = "text/event-stream"
    body = _make_send_rpc_payload(
        method="SendStreamingMessage",
        skill=skill,
        data=payload,
        context_id=context_id,
        session_id=session_id,
        task_id=task_id,
        message_id=message_id,
        reference_task_ids=reference_task_ids,
        history_length=history_length,
        accepted_output_modes=accepted_output_modes,
        push_notification_config=push_notification_config,
    )
    async for ev in _aiter_sse_rpc_events(url, body, headers, eff_timeout=eff_timeout, label=f"{agent_key}/{skill}"):
        yield ev


async def aiter_subscribe_to_task(
    agent_key: AgentKey,
    task_id: str,
    *,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Reconnect to an existing A2A task's SSE stream via ``SubscribeToTask`` (``tasks/resubscribe``)."""
    url = agent_url(agent_key)
    CIRCUIT_BREAKER.check_allowed(url)
    eff_timeout = float(timeout or _timeout_for_agent(agent_key))
    headers = _build_headers(
        agent_key,
        caller_role=caller_role,
        caller_framework=caller_framework,
        context=context,
    )
    headers["Accept"] = "text/event-stream"
    body = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex[:12],
        "method": "SubscribeToTask",
        "params": {"id": task_id},
    }
    async for ev in _aiter_sse_rpc_events(url, body, headers, eff_timeout=eff_timeout, label=f"{agent_key}/subscribe/{task_id}"):
        yield ev


async def astream_message(
    agent_key: AgentKey,
    skill: str,
    payload: dict[str, Any],
    *,
    context_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    message_id: str | None = None,
    reference_task_ids: list[str] | None = None,
    history_length: int | None = None,
    accepted_output_modes: list[str] | None = None,
    push_notification_config: dict[str, Any] | None = None,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
    on_status: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Consume an A2A SSE stream, invoke ``on_status(stage, message)`` live, and return final artifact DataPart."""
    invoice_id = str((context or {}).get("invoice_id") or payload.get("invoice_id") or "")
    final_data: dict[str, Any] | None = None
    last_task_id = "-"
    last_context_id = "-"

    target_fw = "langgraph" if agent_key == "orchestrator" else "google-adk"
    with a2a_client_span(
        agent=audience_for_agent(agent_key),
        skill=skill,
        mode="stream",
        invoice_id=invoice_id,
        caller=caller_role,
        caller_framework=caller_framework,
        target_framework=target_fw,
    ) as span:
        async for ev in aiter_stream_message(
            agent_key,
            skill,
            payload,
            context_id=context_id,
            session_id=session_id,
            task_id=task_id,
            message_id=message_id,
            reference_task_ids=reference_task_ids,
            history_length=history_length,
            accepted_output_modes=accepted_output_modes,
            push_notification_config=push_notification_config,
            caller_role=caller_role,
            caller_framework=caller_framework,
            context=context,
            timeout=timeout,
        ):
            if ev.get("task_id"):
                last_task_id = str(ev["task_id"])
                span["task_id"] = last_task_id
            if ev.get("context_id"):
                last_context_id = str(ev["context_id"])
                span["context_id"] = last_context_id

            if ev["type"] == "status":
                if on_status is not None and ev.get("message"):
                    try:
                        on_status(str(ev.get("stage") or ev.get("state") or "working"), str(ev["message"]))
                    except Exception:  # noqa: BLE001
                        pass
            elif ev["type"] == "artifact" and isinstance(ev.get("data"), dict):
                final_data = ev["data"]
            elif ev["type"] == "task" and isinstance(ev.get("data"), dict):
                final_data = ev["data"]

    if final_data is None:
        raise A2ATransportError(
            f"A2A SSE stream to {agent_key}/{skill} (task={last_task_id}, ctx={last_context_id}) ended without artifact",
            retryable=True,
        )
    return final_data


async def aget_task(
    agent_key: AgentKey,
    task_id: str,
    *,
    history_length: int | None = None,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
) -> dict[str, Any]:
    """Fetch a single A2A task record by ``task_id`` via JSON-RPC ``GetTask``."""
    url = agent_url(agent_key)
    headers = _build_headers(agent_key, caller_role=caller_role, caller_framework=caller_framework)
    params: dict[str, Any] = {"id": task_id}
    if history_length is not None:
        params["historyLength"] = int(history_length)
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:12], "method": "GetTask", "params": params}
    async with httpx.AsyncClient(timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 5.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    rpc_resp = resp.json()
    _check_rpc_error_envelope(rpc_resp)
    return dict(rpc_resp.get("result") or {})


async def alist_tasks(
    agent_key: AgentKey,
    *,
    context_id: str | None = None,
    session_id: str | None = None,
    status: str | None = None,
    page_size: int | None = None,
    page_token: str | None = None,
    history_length: int | None = None,
    include_artifacts: bool = True,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
) -> dict[str, Any]:
    """Query durable A2A tasks via ``ListTasks`` filtered by ``contextId``/``sessionId`` or state."""
    url = agent_url(agent_key)
    eff_ctx = context_id or session_id
    headers = _build_headers(
        agent_key,
        caller_role=caller_role,
        caller_framework=caller_framework,
        context={"session_id": eff_ctx} if eff_ctx else None,
    )
    params: dict[str, Any] = {"includeArtifacts": bool(include_artifacts)}
    if eff_ctx:
        params["contextId"] = eff_ctx
    if status:
        norm = status.strip().upper()
        if not norm.startswith("TASK_STATE_"):
            norm = f"TASK_STATE_{norm.replace('-', '_')}"
        params["status"] = norm
    if page_size is not None:
        params["pageSize"] = int(page_size)
    if page_token:
        params["pageToken"] = page_token
    if history_length is not None:
        params["historyLength"] = int(history_length)
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:12], "method": "ListTasks", "params": params}
    async with httpx.AsyncClient(timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 5.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    rpc_resp = resp.json()
    _check_rpc_error_envelope(rpc_resp)
    return dict(rpc_resp.get("result") or {})


async def acancel_task(
    agent_key: AgentKey,
    task_id: str,
    *,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
) -> dict[str, Any]:
    """Request cancellation of a remote A2A task via JSON-RPC ``CancelTask``."""
    url = agent_url(agent_key)
    headers = _build_headers(agent_key, caller_role=caller_role, caller_framework=caller_framework)
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:12], "method": "CancelTask", "params": {"id": task_id}}
    async with httpx.AsyncClient(timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 5.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    rpc_resp = resp.json()
    _check_rpc_error_envelope(rpc_resp)
    return dict(rpc_resp.get("result") or {})


async def aget_extended_agent_card(
    agent_key: AgentKey,
    *,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
) -> dict[str, Any]:
    """Fetch the authenticated extended Agent Card via ``GetExtendedAgentCard``."""
    url = agent_url(agent_key)
    headers = _build_headers(agent_key, caller_role=caller_role, caller_framework=caller_framework)
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:12], "method": "GetExtendedAgentCard", "params": {}}
    async with httpx.AsyncClient(timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 5.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    rpc_resp = resp.json()
    _check_rpc_error_envelope(rpc_resp)
    return dict(rpc_resp.get("result") or {})


async def aset_push_notification_config(
    agent_key: AgentKey,
    task_id: str,
    webhook_url: str,
    *,
    config_id: str | None = None,
    token: str | None = None,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
) -> dict[str, Any]:
    """Register or update a webhook push config via ``CreateTaskPushNotificationConfig``."""
    url = agent_url(agent_key)
    headers = _build_headers(agent_key, caller_role=caller_role, caller_framework=caller_framework)
    params: dict[str, Any] = {
        "taskId": task_id,
        "id": config_id or uuid.uuid4().hex[:12],
        "url": webhook_url,
    }
    if token:
        params["token"] = token
    body = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex[:12],
        "method": "CreateTaskPushNotificationConfig",
        "params": params,
    }
    async with httpx.AsyncClient(timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 5.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    rpc_resp = resp.json()
    _check_rpc_error_envelope(rpc_resp)
    return dict(rpc_resp.get("result") or {})


async def aget_push_notification_config(
    agent_key: AgentKey,
    task_id: str,
    config_id: str,
    *,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
) -> dict[str, Any]:
    """Retrieve a registered push config via ``GetTaskPushNotificationConfig``."""
    url = agent_url(agent_key)
    headers = _build_headers(agent_key, caller_role=caller_role, caller_framework=caller_framework)
    body = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex[:12],
        "method": "GetTaskPushNotificationConfig",
        "params": {"taskId": task_id, "id": config_id},
    }
    async with httpx.AsyncClient(timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 5.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    rpc_resp = resp.json()
    _check_rpc_error_envelope(rpc_resp)
    return dict(rpc_resp.get("result") or {})


async def alist_push_notification_configs(
    agent_key: AgentKey,
    task_id: str,
    *,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
) -> dict[str, Any]:
    """List push configs registered for ``task_id`` via ``ListTaskPushNotificationConfigs``."""
    url = agent_url(agent_key)
    headers = _build_headers(agent_key, caller_role=caller_role, caller_framework=caller_framework)
    body = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex[:12],
        "method": "ListTaskPushNotificationConfigs",
        "params": {"taskId": task_id},
    }
    async with httpx.AsyncClient(timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 5.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    rpc_resp = resp.json()
    _check_rpc_error_envelope(rpc_resp)
    return dict(rpc_resp.get("result") or {})


async def adelete_push_notification_config(
    agent_key: AgentKey,
    task_id: str,
    config_id: str,
    *,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
) -> dict[str, Any]:
    """Delete a registered push config via ``DeleteTaskPushNotificationConfig``."""
    url = agent_url(agent_key)
    headers = _build_headers(agent_key, caller_role=caller_role, caller_framework=caller_framework)
    body = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex[:12],
        "method": "DeleteTaskPushNotificationConfig",
        "params": {"taskId": task_id, "id": config_id},
    }
    async with httpx.AsyncClient(timeout=float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 5.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    rpc_resp = resp.json()
    _check_rpc_error_envelope(rpc_resp)
    return dict(rpc_resp.get("result") or {})


# ---------------------------------------------------------------------------
# Sync Facade for LangGraph Nodes & FastAPI Routes
# ---------------------------------------------------------------------------
def send_message(
    agent_key: AgentKey,
    skill: str,
    payload: dict[str, Any],
    *,
    context_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    message_id: str | None = None,
    reference_task_ids: list[str] | None = None,
    history_length: int | None = None,
    accepted_output_modes: list[str] | None = None,
    push_notification_config: dict[str, Any] | None = None,
    blocking: bool = True,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Synchronously invoke ``asend_message`` on the background asyncio loop."""
    eff_timeout = float(timeout or _timeout_for_agent(agent_key))
    return _BG_LOOP.run(
        asend_message(
            agent_key,
            skill,
            payload,
            context_id=context_id,
            session_id=session_id,
            task_id=task_id,
            message_id=message_id,
            reference_task_ids=reference_task_ids,
            history_length=history_length,
            accepted_output_modes=accepted_output_modes,
            push_notification_config=push_notification_config,
            blocking=blocking,
            caller_role=caller_role,
            caller_framework=caller_framework,
            context=context,
            timeout=eff_timeout,
        ),
        timeout=eff_timeout,
    )


def stream_message(
    agent_key: AgentKey,
    skill: str,
    payload: dict[str, Any],
    *,
    context_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    message_id: str | None = None,
    reference_task_ids: list[str] | None = None,
    history_length: int | None = None,
    accepted_output_modes: list[str] | None = None,
    push_notification_config: dict[str, Any] | None = None,
    caller_role: str = "langgraph_orchestrator",
    caller_framework: str = "langgraph",
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
    on_status: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Synchronously invoke ``astream_message`` on the background asyncio loop."""
    eff_timeout = float(timeout or _timeout_for_agent(agent_key))
    return _BG_LOOP.run(
        astream_message(
            agent_key,
            skill,
            payload,
            context_id=context_id,
            session_id=session_id,
            task_id=task_id,
            message_id=message_id,
            reference_task_ids=reference_task_ids,
            history_length=history_length,
            accepted_output_modes=accepted_output_modes,
            push_notification_config=push_notification_config,
            caller_role=caller_role,
            caller_framework=caller_framework,
            context=context,
            timeout=eff_timeout,
            on_status=on_status,
        ),
        timeout=eff_timeout,
    )


def _control_timeout() -> float:
    """Return the timeout budget for lightweight A2A control-plane RPC calls."""
    return float(get_settings().A2A_TIMEOUT_DISCOVERY_SECONDS) + 10.0


def get_task(
    agent_key: AgentKey,
    task_id: str,
    *,
    history_length: int | None = None,
    caller_role: str = "langgraph_orchestrator",
) -> dict[str, Any]:
    """Synchronously fetch a remote A2A task via ``aget_task``."""
    return _BG_LOOP.run(
        aget_task(agent_key, task_id, history_length=history_length, caller_role=caller_role),
        timeout=_control_timeout(),
    )


def list_tasks(
    agent_key: AgentKey,
    *,
    context_id: str | None = None,
    session_id: str | None = None,
    status: str | None = None,
    page_size: int | None = None,
    page_token: str | None = None,
    history_length: int | None = None,
    include_artifacts: bool = True,
    caller_role: str = "langgraph_orchestrator",
) -> dict[str, Any]:
    """Synchronously query remote A2A tasks via ``alist_tasks``."""
    return _BG_LOOP.run(
        alist_tasks(
            agent_key,
            context_id=context_id,
            session_id=session_id,
            status=status,
            page_size=page_size,
            page_token=page_token,
            history_length=history_length,
            include_artifacts=include_artifacts,
            caller_role=caller_role,
        ),
        timeout=_control_timeout(),
    )


def cancel_task(agent_key: AgentKey, task_id: str, *, caller_role: str = "langgraph_orchestrator") -> dict[str, Any]:
    """Synchronously cancel a remote A2A task via ``acancel_task``."""
    return _BG_LOOP.run(acancel_task(agent_key, task_id, caller_role=caller_role), timeout=_control_timeout())


def get_extended_agent_card(
    agent_key: AgentKey,
    *,
    caller_role: str = "langgraph_orchestrator",
) -> dict[str, Any]:
    """Synchronously retrieve an agent's authenticated extended Agent Card."""
    return _BG_LOOP.run(aget_extended_agent_card(agent_key, caller_role=caller_role), timeout=_control_timeout())


def set_push_notification_config(
    agent_key: AgentKey,
    task_id: str,
    webhook_url: str,
    *,
    config_id: str | None = None,
    token: str | None = None,
    caller_role: str = "langgraph_orchestrator",
) -> dict[str, Any]:
    """Synchronously create or update a task push-notification webhook config."""
    return _BG_LOOP.run(
        aset_push_notification_config(
            agent_key, task_id, webhook_url, config_id=config_id, token=token, caller_role=caller_role
        ),
        timeout=_control_timeout(),
    )


def get_push_notification_config(
    agent_key: AgentKey,
    task_id: str,
    config_id: str,
    *,
    caller_role: str = "langgraph_orchestrator",
) -> dict[str, Any]:
    """Synchronously fetch a registered push-notification config for ``task_id``."""
    return _BG_LOOP.run(
        aget_push_notification_config(agent_key, task_id, config_id, caller_role=caller_role),
        timeout=_control_timeout(),
    )


def list_push_notification_configs(
    agent_key: AgentKey,
    task_id: str,
    *,
    caller_role: str = "langgraph_orchestrator",
) -> dict[str, Any]:
    """Synchronously list all push-notification configs attached to ``task_id``."""
    return _BG_LOOP.run(
        alist_push_notification_configs(agent_key, task_id, caller_role=caller_role),
        timeout=_control_timeout(),
    )


def delete_push_notification_config(
    agent_key: AgentKey,
    task_id: str,
    config_id: str,
    *,
    caller_role: str = "langgraph_orchestrator",
) -> dict[str, Any]:
    """Synchronously delete a registered push-notification config from ``task_id``."""
    return _BG_LOOP.run(
        adelete_push_notification_config(agent_key, task_id, config_id, caller_role=caller_role),
        timeout=_control_timeout(),
    )


def validate_invoice_via_a2a(
    *,
    invoice_id: str,
    extracted: dict[str, Any],
    english_text: str = "",
    ocr_confidence: float | None = None,
    source_language: str | None = None,
    translation_confidence: float | None = None,
    extraction_method: str | None = None,
    review_cycle: int = 0,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Delegate invoice validation + report synthesis to ``adk-validation-agent`` over A2A SSE."""
    payload = {
        "skill": "validate_invoice",
        "invoice_id": invoice_id,
        "extracted": extracted,
        "english_text": english_text or "",
        "ocr_confidence": ocr_confidence,
        "source_language": source_language,
        "translation_confidence": translation_confidence,
        "extraction_method": extraction_method,
        "review_cycle": review_cycle,
    }
    ctx_id = thread_id or f"inv-{invoice_id}"
    return stream_message(
        "validation",
        "validate_invoice",
        payload,
        context_id=ctx_id,
        session_id=ctx_id,
        caller_role="langgraph_orchestrator",
        caller_framework="langgraph",
        context={"invoice_id": invoice_id, "thread_id": thread_id or "", "session_id": ctx_id},
        on_status=lambda stage, msg: log.debug("event=a2a_validation_progress invoice_id=%s stage=%s msg=%s", invoice_id, stage, msg),
    )


def ask_rag_via_a2a(
    question: str,
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
    thread_id: str | None = None,
    on_status: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Delegate an audit question to ``adk-rag-agent`` over A2A SSE."""
    payload: dict[str, Any] = {
        "skill": "answer_audit_query",
        "question": question,
        "invoice_id": invoice_id,
        "vendor": vendor,
        "history": (history or [])[-10:],
    }
    ctx_id = thread_id or f"q-{uuid.uuid4()}"
    return stream_message(
        "rag",
        "answer_audit_query",
        payload,
        context_id=ctx_id,
        session_id=ctx_id,
        caller_role="langgraph_orchestrator",
        caller_framework="langgraph",
        context={"invoice_id": invoice_id or "", "thread_id": thread_id or "", "session_id": ctx_id},
        on_status=on_status,
    )


def iter_rag_stream_via_a2a(
    question: str,
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
    thread_id: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Sync iterator streaming A2A SSE stage updates + final verified answer from ``adk-rag-agent``."""
    out_q: queue.Queue[tuple[str, Any]] = queue.Queue()
    payload: dict[str, Any] = {
        "skill": "answer_audit_query",
        "question": question,
        "invoice_id": invoice_id,
        "vendor": vendor,
        "history": (history or [])[-10:],
    }
    ctx_id = thread_id or f"q-{uuid.uuid4()}"

    async def _pump() -> None:
        final_result: dict[str, Any] | None = None
        try:
            with a2a_client_span(
                agent=audience_for_agent("rag"),
                skill="answer_audit_query",
                mode="stream",
                invoice_id=invoice_id or "",
                caller="langgraph_orchestrator",
                caller_framework="langgraph",
                target_framework="google-adk",
            ) as span:
                async for ev in aiter_stream_message(
                    "rag",
                    "answer_audit_query",
                    payload,
                    context_id=ctx_id,
                    session_id=ctx_id,
                    caller_role="langgraph_orchestrator",
                    caller_framework="langgraph",
                    context={"invoice_id": invoice_id or "", "thread_id": ctx_id, "session_id": ctx_id},
                ):
                    if ev.get("task_id"):
                        span["task_id"] = str(ev["task_id"])
                    if ev.get("context_id"):
                        span["context_id"] = str(ev["context_id"])
                    if ev["type"] == "status" and ev.get("message"):
                        out_q.put((
                            "event",
                            {
                                "event": "status",
                                "stage": ev.get("stage") or ev.get("state") or "working",
                                "message": ev["message"],
                                "framework": "google-adk",
                            },
                        ))
                    elif ev["type"] in ("artifact", "task") and isinstance(ev.get("data"), dict):
                        final_result = ev["data"]
                if final_result is None:
                    raise A2ATransportError("adk-rag-agent stream closed without answer artifact")
            out_q.put(("event", {"event": "result", "data": final_result}))
        except Exception as exc:  # noqa: BLE001
            out_q.put(("error", exc))
        finally:
            out_q.put(("done", None))

    # Bridge async SSE events from the background loop onto a thread-safe queue (preserving OTel + correlation context)
    _BG_LOOP.submit(_pump())

    while True:
        kind, item = out_q.get()
        if kind == "done":
            break
        if kind == "error":
            raise item
        yield item
