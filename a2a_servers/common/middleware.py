"""A2A ASGI middleware enforcing AuthN/AuthZ (HMAC/JWT + skill RBAC), request size
guard (2 MB), bounded concurrency backpressure (429), W3C ``traceparent`` & correlation
propagation, and structured secret-redacted ``a2a.audit`` logging.

Strict boundary (Sec 7.4): enforces protocol security ONLY; zero duplicated RAI logic.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from a2a_servers.common.auth import A2ACallerIdentity, authorize_agent_access, authorize_skill, verify_bearer_token
from a2a_servers.common.errors import (
    A2AAuthError,
    A2ABackpressureError,
    A2APayloadTooLargeError,
    A2AScopeError,
    make_jsonrpc_error_response,
    map_exception_to_a2a_error,
)
from a2a_servers.common.telemetry import audit_log, bind_correlation, build_correlation_from_headers
from config.config import get_settings

_CONCURRENCY_METHODS = frozenset({
    "SendMessage",
    "SendStreamingMessage",
    "message/send",
    "message/stream",
})


def _extract_and_normalize_rpc_body(
    body_dict: dict[str, Any],
    raw_headers: dict[str, str],
) -> tuple[str | None, str | None, str | None, str | None, bool]:
    """Extract ``(method, skill_id, invoice_id, session_id, mutated)`` and normalize legacy ``sessionId``.

    A2A v1.0+ uses ``contextId`` as the canonical multi-turn session identifier, while
    earlier A2A v0.1/v0.2 clients and external orchestrators often pass ``sessionId``
    (in ``params.sessionId``, ``params.message.sessionId``, ``params.message.metadata.sessionId``,
    or HTTP header ``X-Session-ID``). Normalizing ``sessionId`` -> ``contextId`` (and
    stripping legacy unknown top-level ``sessionId`` keys before strict protobuf v1.4 parsing)
    gives seamless interoperability with zero breaking changes.
    """
    method = body_dict.get("method")
    params = body_dict.get("params")
    header_session_id = (raw_headers.get("x-session-id") or raw_headers.get("x-a2a-session-id") or "").strip() or None
    mutated = False

    if not isinstance(params, dict):
        return (str(method) if method else None), None, None, header_session_id, False

    session_id: str | None = None

    # Pop legacy params.sessionId / params.session_id so strict protobuf v1.4 does not reject it
    for legacy_key in ("sessionId", "session_id"):
        val = params.pop(legacy_key, None)
        if val is not None:
            mutated = True
            if not session_id and str(val).strip():
                session_id = str(val).strip()

    # For ListTasks / tasks/list, map legacy sessionId -> contextId filter when contextId absent
    if method in ("ListTasks", "tasks/list") and session_id and not params.get("contextId"):
        params["contextId"] = session_id
        mutated = True

    msg = params.get("message")
    if not isinstance(msg, dict):
        eff_session = session_id or (str(params.get("contextId")).strip() if params.get("contextId") else None) or header_session_id
        return (str(method) if method else None), None, None, eff_session, mutated

    # Pop legacy params.message.sessionId / session_id
    for legacy_key in ("sessionId", "session_id"):
        val = msg.pop(legacy_key, None)
        if val is not None:
            mutated = True
            if not session_id and str(val).strip():
                session_id = str(val).strip()

    skill_id: str | None = None
    invoice_id: str | None = None

    meta = msg.get("metadata")
    if isinstance(meta, dict):
        skill_id = meta.get("skill") or meta.get("skill_id")
        invoice_id = meta.get("invoice_id")
        if not session_id:
            meta_sid = meta.get("sessionId") or meta.get("session_id")
            if meta_sid and str(meta_sid).strip():
                session_id = str(meta_sid).strip()

    if not session_id and header_session_id:
        session_id = header_session_id

    existing_ctx = str(msg.get("contextId") or "").strip()
    if session_id:
        if not existing_ctx:
            msg["contextId"] = session_id
            mutated = True
        if not isinstance(meta, dict):
            meta = {}
            msg["metadata"] = meta
        if not meta.get("sessionId"):
            meta["sessionId"] = session_id
            mutated = True
    elif existing_ctx:
        session_id = existing_ctx

    for part in msg.get("parts") or []:
        if not isinstance(part, dict):
            continue
        data = part.get("data")
        if isinstance(data, dict):
            if not skill_id:
                skill_id = data.get("skill") or data.get("skill_id")
            if not invoice_id:
                invoice_id = data.get("invoice_id")

    return (
        str(method) if method else None,
        str(skill_id).strip() if skill_id else None,
        str(invoice_id).strip() if invoice_id else None,
        session_id,
        mutated,
    )


class EnterpriseA2AMiddleware:
    """Pure ASGI middleware wrapping a single A2A agent sub-application.

    Pure ASGI (not Starlette ``BaseHTTPMiddleware``) so long-lived SSE
    ``message/stream`` and ``tasks/resubscribe`` connections never suffer streaming
    buffering or disconnect errors.
    """

    def __init__(self, app: ASGIApp, *, agent_key: str, agent_name: str, framework: str) -> None:
        """Wrap an ASGI sub-app with identity metadata and an in-flight concurrency counter."""
        self.app = app
        self.agent_key = agent_key
        self.agent_name = agent_name
        self.framework = framework
        self._in_flight = 0
        self._lock = asyncio.Lock()

    async def _send_jsonrpc_error(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        exc: Exception,
        *,
        req_id: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Map ``exc`` to a JSON-RPC 2.0 error response and write it directly to the ASGI ``send`` channel."""
        mapped = map_exception_to_a2a_error(exc)
        body = make_jsonrpc_error_response(
            req_id,
            jsonrpc_code=mapped["jsonrpc_code"],
            message=mapped["message"],
            code=mapped["code"],
            retryable=mapped["retryable"],
        )
        resp = JSONResponse(body, status_code=mapped["http_status"], headers=headers or {})
        await resp(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Enforce auth, payload cap, skill RBAC, concurrency limits, and trace headers per HTTP request."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method_http = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", "/"))

        # Public well-known discovery GET requests bypass Bearer auth & body limits
        if method_http == "GET" and (
            path.endswith("/.well-known/agent-card.json")
            or path.endswith("/.well-known/agent.json")
            or path in ("/.well-known/agent-card.json", "/.well-known/agent.json")
        ):
            await self.app(scope, receive, send)
            return

        t0 = time.perf_counter()
        raw_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or [])
        }
        s = get_settings()

        # 1. Authenticate Bearer token (HMAC / JWT / none)
        identity: A2ACallerIdentity
        try:
            identity = verify_bearer_token(
                raw_headers.get("authorization"),
                expected_agent=self.agent_key,
            )
            authorize_agent_access(identity, self.agent_key)
        except (A2AAuthError, A2AScopeError) as exc:
            corr = build_correlation_from_headers(raw_headers)
            audit_log.warning(
                "event=a2a_auth_denied agent=%s status=%d code=%s caller_framework=%s request_id=%s trace_id=%s",
                self.agent_name,
                exc.http_status,
                exc.code,
                corr.caller_framework,
                corr.request_id,
                corr.trace_id,
            )
            await self._send_jsonrpc_error(
                scope,
                receive,
                send,
                exc,
                headers={"X-Request-ID": corr.request_id, "traceparent": corr.traceparent},
            )
            return

        corr = build_correlation_from_headers(raw_headers, caller_subject=identity.subject)
        resp_headers = {"X-Request-ID": corr.request_id, "traceparent": corr.traceparent}

        # 2. Enforce payload size cap (A2A_MAX_REQUEST_BYTES = 2 MB) on POST JSON-RPC calls
        max_bytes = int(s.A2A_MAX_REQUEST_BYTES)
        body_chunks: list[bytes] = []
        total_bytes = 0
        rpc_id: Any = None
        rpc_method: str | None = None
        skill_id: str | None = None
        invoice_id: str | None = None
        session_id: str | None = corr.session_id or None

        if method_http == "POST":
            cl = raw_headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                exc = A2APayloadTooLargeError(f"payload {int(cl)} bytes exceeds max {max_bytes} bytes")
                await self._send_jsonrpc_error(scope, receive, send, exc, headers=resp_headers)
                return

            while True:
                msg = await receive()
                if msg["type"] == "http.request":
                    chunk = msg.get("body", b"")
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        exc = A2APayloadTooLargeError(f"payload exceeds max {max_bytes} bytes")
                        await self._send_jsonrpc_error(scope, receive, send, exc, headers=resp_headers)
                        return
                    body_chunks.append(chunk)
                    if not msg.get("more_body", False):
                        break
                elif msg["type"] == "http.disconnect":
                    break

            full_body = b"".join(body_chunks)
            try:
                parsed = json.loads(full_body.decode("utf-8")) if full_body else {}
                if isinstance(parsed, dict):
                    rpc_id = parsed.get("id")
                    rpc_method, skill_id, invoice_id, extracted_sid, mutated = _extract_and_normalize_rpc_body(
                        parsed, raw_headers
                    )
                    if extracted_sid:
                        session_id = extracted_sid
                    if mutated:
                        full_body = json.dumps(parsed).encode("utf-8")
            except (UnicodeDecodeError, ValueError):
                parsed = {}

            # 3. Skill-level RBAC check before touching the executor
            if skill_id:
                try:
                    authorize_skill(identity, self.agent_key, skill_id)
                except A2AScopeError as exc:
                    audit_log.warning(
                        "event=a2a_rbac_denied agent=%s skill=%s caller=%s request_id=%s trace_id=%s",
                        self.agent_name,
                        skill_id,
                        identity.subject,
                        corr.request_id,
                        corr.trace_id,
                    )
                    await self._send_jsonrpc_error(
                        scope, receive, send, exc, req_id=rpc_id, headers=resp_headers
                    )
                    return

            # Re-play buffered body cleanly to downstream ASGI app
            body_sent = False

            async def _replay_receive() -> Message:
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {"type": "http.request", "body": full_body, "more_body": False}
                return await receive()

            downstream_receive = _replay_receive
        else:
            downstream_receive = receive

        # 4. Bounded concurrency guard (429 backpressure when saturated)
        acquired_slot = False
        if rpc_method in _CONCURRENCY_METHODS:
            max_conc = int(s.A2A_MAX_CONCURRENT_TASKS)
            async with self._lock:
                if self._in_flight >= max_conc:
                    exc = A2ABackpressureError(
                        f"agent {self.agent_name} reached max concurrent tasks ({max_conc})"
                    )
                    audit_log.warning(
                        "event=a2a_backpressure agent=%s in_flight=%d max=%d request_id=%s trace_id=%s",
                        self.agent_name,
                        self._in_flight,
                        max_conc,
                        corr.request_id,
                        corr.trace_id,
                    )
                    await self._send_jsonrpc_error(
                        scope, receive, send, exc, req_id=rpc_id, headers=resp_headers
                    )
                    return
                self._in_flight += 1
                acquired_slot = True

        # Enrich correlation with extracted invoice_id / session_id if headers didn't set them
        if (invoice_id and not corr.invoice_id) or (session_id and not corr.session_id):
            enriched_headers = {
                **raw_headers,
                "x-request-id": corr.request_id,
                "traceparent": corr.traceparent,
            }
            if invoice_id and not corr.invoice_id:
                enriched_headers["x-invoice-id"] = invoice_id
            if session_id and not corr.session_id:
                enriched_headers["x-session-id"] = session_id
            corr = build_correlation_from_headers(
                enriched_headers,
                caller_subject=identity.subject,
            )

        # Attach authenticated identity & correlation on scope state for ServerCallContextBuilder
        scope_state = dict(scope.get("state") or {})
        scope_state["a2a_identity"] = identity
        scope_state["a2a_correlation"] = corr
        scope_state["a2a_skill_id"] = skill_id
        scope_state["a2a_rpc_method"] = rpc_method
        scope_state["a2a_session_id"] = corr.session_id or session_id or ""
        sub_scope = dict(scope)
        sub_scope["state"] = scope_state

        status_code = 200

        async def _send_with_trace(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
                hdrs = list(message.get("headers") or [])
                existing_keys = {k.lower() for k, _ in hdrs}
                if b"x-request-id" not in existing_keys:
                    hdrs.append((b"x-request-id", corr.request_id.encode("latin-1")))
                if b"traceparent" not in existing_keys:
                    hdrs.append((b"traceparent", corr.traceparent.encode("latin-1")))
                if corr.session_id and b"x-session-id" not in existing_keys:
                    hdrs.append((b"x-session-id", corr.session_id.encode("latin-1")))
                message = {**message, "headers": hdrs}
            await send(message)

        try:
            with bind_correlation(corr):
                await self.app(sub_scope, downstream_receive, _send_with_trace)
        finally:
            if acquired_slot:
                async with self._lock:
                    self._in_flight = max(0, self._in_flight - 1)
            dur_ms = (time.perf_counter() - t0) * 1000.0
            if rpc_method and rpc_method not in _CONCURRENCY_METHODS:
                audit_log.info(
                    "event=a2a_rpc agent=%s method=%s caller=%s caller_framework=%s target_framework=%s "
                    "status=%d duration_ms=%.1f request_id=%s trace_id=%s",
                    self.agent_name,
                    rpc_method,
                    identity.subject,
                    corr.caller_framework,
                    self.framework,
                    status_code,
                    dur_ms,
                    corr.request_id,
                    corr.trace_id,
                )
