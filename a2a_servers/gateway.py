"""A2A Protocol v1.0+ ASGI Gateway (zero new Dockerfiles / zero new images).

Mounts all 3 A2A agent endpoints onto the existing FastAPI ``agent`` app (and serves
as a standalone ASGI entrypoint ``uvicorn a2a_servers.gateway:app --port 8020`` for
horizontal scale-out using the exact same ``agent:v2.3.1`` image):

  * ``GET  /.well-known/agent-card.json``                 -> Root ``lg-invoice-auditor`` card (v1.0)
  * ``GET  /.well-known/agent.json``                      -> Legacy alias (identical card)
  * ``GET  /a2a/v1/agents``                               -> A2A Agent Registry
  * ``GET  /a2a/v1/{agent}/.well-known/agent-card.json``  -> Per-agent canonical card
  * ``GET  /a2a/v1/{agent}/.well-known/agent.json``       -> Per-agent legacy alias
  * ``POST /a2a/v1/{agent}`` (and ``/a2a/v1/{agent}/``)   -> Zero-redirect JSON-RPC 2.0 + SSE endpoint
                                                             supporting both A2A v1.0 & v0.3 methods!
"""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import asynccontextmanager
from typing import Any

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.default_request_handler_v2 import DefaultRequestHandlerV2
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from a2a_servers.adk.rag_agent import RagA2AExecutor
from a2a_servers.adk.validation_agent import ValidationA2AExecutor
from a2a_servers.cards import (
    AGENT_KEYS,
    AGENT_METADATA,
    build_agent_card,
    resolve_public_base_url,
    serialize_agent_card,
)
from a2a_servers.common.middleware import EnterpriseA2AMiddleware
from a2a_servers.common.push import SignedPushNotificationSender, is_push_url_safe
from a2a_servers.common.task_store import (
    PostgresA2APushConfigStore,
    PostgresA2ATaskStore,
    check_a2a_tables_ready,
    ensure_a2a_tables,
)
from a2a_servers.langgraph.orchestrator_executor import OrchestratorA2AExecutor
from config.config import get_settings
from integrations import pool

log = logging.getLogger("a2a.gateway")

MOUNT_PREFIX = "/a2a/v1"
MOUNT_PATHS: dict[str, str] = {
    "orchestrator": f"{MOUNT_PREFIX}/orchestrator",
    "validation": f"{MOUNT_PREFIX}/validation",
    "rag": f"{MOUNT_PREFIX}/rag",
}


class _EnterpriseServerCallContextBuilder(DefaultServerCallContextBuilder):
    """Populates A2A ``ServerCallContext`` with authenticated caller identity, skill, and base URL."""

    def build(self, request: Request) -> ServerCallContext:
        """Build a ``ServerCallContext`` enriched with middleware identity, correlation, and version."""
        ctx = super().build(request)
        scope_state = request.scope.get("state") or {}
        ident = scope_state.get("a2a_identity")
        corr = scope_state.get("a2a_correlation")
        skill_id = scope_state.get("a2a_skill_id")
        rpc_method = scope_state.get("a2a_rpc_method")
        if ident is not None:
            ctx.state["caller_subject"] = ident.subject
        if corr is not None:
            ctx.state["caller_framework"] = corr.caller_framework
            ctx.state["invoice_id"] = corr.invoice_id
            ctx.state["request_id"] = corr.request_id
            ctx.state["trace_id"] = corr.trace_id
            ctx.state["session_id"] = corr.session_id or scope_state.get("a2a_session_id") or ""
        if skill_id:
            ctx.state["skill_id"] = skill_id
        ctx.state["request_base_url"] = _extract_request_origin(request)
        # If a v1.0 JSON-RPC caller omits the A2A-Version header, default cleanly to 1.0
        # while keeping v0.3 slash-prefixed methods (message/*, tasks/*, agent/*) on 0.3 compat.
        if rpc_method and "/" not in str(rpc_method) and "a2a-version" not in {k.lower() for k in request.headers}:
            from a2a.utils.constants import VERSION_HEADER

            ctx.state.setdefault("headers", {})[VERSION_HEADER.lower()] = "1.0"
            if hasattr(ctx, "service_params") and isinstance(ctx.service_params, dict):
                ctx.service_params.setdefault("version", "1.0")
        return ctx


def _extract_request_origin(request: Request) -> str:
    """Resolve the external ``scheme://host`` origin from proxy headers or the request URL."""
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    if host:
        return f"{scheme}://{host}"
    return str(request.base_url).rstrip("/")


def _etag_for(card_dict: dict[str, Any]) -> str:
    """Compute a weak SHA-256 ETag string for a canonicalized agent card dictionary."""
    body = json.dumps(card_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f'W/"{hashlib.sha256(body).hexdigest()}"'


def _card_response(agent_key: str, request: Request) -> Response:
    """Serve an agent's public card JSON with ``ETag`` and ``If-None-Match`` 304 handling."""
    origin = _extract_request_origin(request)
    card_dict = serialize_agent_card(agent_key, base_url=origin, extended=False)
    etag = _etag_for(card_dict)
    headers = {
        "ETag": etag,
        "Cache-Control": "public, max-age=60",
    }
    inm = request.headers.get("if-none-match")
    if inm and any(
        tok.strip().removeprefix("W/") == etag.removeprefix("W/") or tok.strip() == "*" for tok in inm.split(",")
    ):
        return Response(status_code=304, headers=headers)
    return JSONResponse(card_dict, headers=headers)


class _AgentRuntime:
    """Container wiring task/push stores, executor, JSON-RPC handler, and ASGI app for one agent."""

    def __init__(self, key: str) -> None:
        """Instantiate stores, executor, A2A request handler, and middleware for ``key``."""
        self.key = key
        self.meta = AGENT_METADATA[key]
        self.agent_name = str(self.meta["id"])
        self.framework = str(self.meta["framework"])
        self.task_store = PostgresA2ATaskStore(self.agent_name)
        self.push_store = PostgresA2APushConfigStore()
        self.task_store.attach_push_store(self.push_store)
        self.push_sender = SignedPushNotificationSender(self.push_store)

        # Select the concrete A2A executor corresponding to the agent key.
        if key == "orchestrator":
            self.executor: Any = OrchestratorA2AExecutor(self.task_store)
        elif key == "validation":
            self.executor = ValidationA2AExecutor(self.task_store)
        elif key == "rag":
            self.executor = RagA2AExecutor(self.task_store)
        else:
            raise KeyError(f"unknown agent key: {key!r}")

        base_card = build_agent_card(key, extended=False)
        ext_card = build_agent_card(key, extended=True)

        async def _extended_card_modifier(card_copy, call_context: ServerCallContext):
            """Rebuild the extended agent card using the caller's request origin."""
            req_origin = (call_context.state or {}).get("request_base_url")
            return build_agent_card(key, base_url=req_origin, extended=True)

        self.handler = DefaultRequestHandlerV2(
            agent_executor=self.executor,
            task_store=self.task_store,
            agent_card=base_card,
            push_config_store=self.push_store,
            push_sender=self.push_sender,
            extended_agent_card=ext_card,
            extended_card_modifier=_extended_card_modifier,
            push_url_validator=is_push_url_safe,
        )
        rpc_routes = create_jsonrpc_routes(
            request_handler=self.handler,
            rpc_url="/",
            context_builder=_EnterpriseServerCallContextBuilder(),
            enable_v0_3_compat=True,
        )
        starlette_app = Starlette(routes=rpc_routes)
        self.asgi_app: ASGIApp = EnterpriseA2AMiddleware(
            starlette_app,
            agent_key=key,
            agent_name=self.agent_name,
            framework=self.framework,
        )


_RUNTIMES: dict[str, _AgentRuntime] = {key: _AgentRuntime(key) for key in AGENT_KEYS}
_A2A_LIFESPAN_STARTED: bool = False


def _active_agent_keys() -> set[str]:
    """Parse ``A2A_SERVE_AGENTS`` into enabled agent keys, falling back to all known keys."""
    raw = (get_settings().A2A_SERVE_AGENTS or "orchestrator,validation,rag").strip()
    keys = {k.strip().lower() for k in raw.split(",") if k.strip()}
    valid = keys & set(AGENT_KEYS)
    return valid or set(AGENT_KEYS)


def get_a2a_runtime(agent_key: str) -> _AgentRuntime:
    """Return the initialized ``_AgentRuntime`` for ``agent_key``, raising ``KeyError`` if unknown."""
    key = agent_key.strip().lower()
    if key not in _RUNTIMES:
        raise KeyError(f"unknown A2A agent: {agent_key!r} (expected one of {sorted(_RUNTIMES)})")
    return _RUNTIMES[key]


def get_registered_agents() -> dict[str, _AgentRuntime]:
    """Return a shallow copy of all registered ``agent_key -> _AgentRuntime`` entries."""
    return dict(_RUNTIMES)


def check_a2a_ready() -> bool:
    """Readiness check verifying all 3 A2A agents, cards, and (post-lifespan) PostgreSQL task tables."""
    if set(_RUNTIMES.keys()) != set(AGENT_KEYS):
        return False
    for key, rt in _RUNTIMES.items():
        if rt.asgi_app is None or rt.handler is None:
            return False
        card = serialize_agent_card(key)
        if not card.get("capabilities", {}).get("streaming"):
            return False
    if not _A2A_LIFESPAN_STARTED:
        return True
    # After a2a_lifespan() initializes tables, continuously verify agent.a2a_* exist in Postgres
    try:
        pool.get_checkpointer_pool()
    except RuntimeError:
        return True
    return check_a2a_tables_ready()


class _A2ADomainDispatcher:
    """Zero-redirect ASGI dispatcher mounted at ``/a2a/v1``.

    Handles:
      * ``GET  /a2a/v1/agents``
      * ``GET  /a2a/v1/{agent}/.well-known/agent-card.json``
      * ``GET  /a2a/v1/{agent}/.well-known/agent.json``
      * ``POST /a2a/v1/{agent}`` and ``POST /a2a/v1/{agent}/`` (ZERO 307 redirects!)
    """

    def __init__(self, runtimes: dict[str, _AgentRuntime]) -> None:
        """Store the registry of initialized agent runtimes keyed by route slug."""
        self._runtimes = runtimes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Dispatch HTTP requests under ``/a2a/v1`` to registry, card, or JSON-RPC endpoints."""
        if scope["type"] != "http":
            return

        # Strip the ASGI mount prefix to isolate the relative route segment.
        raw_path = scope.get("path", "") or "/"
        root_path = scope.get("root_path", "") or ""
        if root_path and raw_path.startswith(root_path):
            rel_path = raw_path[len(root_path) :]
        elif raw_path.startswith(MOUNT_PREFIX):
            rel_path = raw_path[len(MOUNT_PREFIX) :]
        else:
            rel_path = raw_path

        trimmed = rel_path.lstrip("/")
        method = str(scope.get("method", "GET")).upper()
        active_keys = _active_agent_keys()

        # 1. A2A Agent Registry: GET /a2a/v1/agents
        if trimmed in ("agents", "agents/") and method == "GET":
            req = Request(scope, receive=receive)
            origin = _extract_request_origin(req)
            base = resolve_public_base_url(origin)
            agents_list: list[dict[str, Any]] = []
            for key in AGENT_KEYS:
                card = serialize_agent_card(key, base_url=base, extended=False)
                agents_list.append(
                    {
                        "id": AGENT_METADATA[key]["id"],
                        "key": key,
                        "name": card["name"],
                        "framework": AGENT_METADATA[key]["framework"],
                        "version": card["version"],
                        "protocolVersion": card["protocolVersion"],
                        "status": "active" if key in active_keys else "disabled",
                        "url": card["url"],
                        "cardUrl": f"{base}/a2a/v1/{key}/.well-known/agent-card.json",
                        "legacyCardUrl": f"{base}/a2a/v1/{key}/.well-known/agent.json",
                        "capabilities": card["capabilities"],
                        "skills": [s["id"] for s in card.get("skills", [])],
                    }
                )
            resp: Response = JSONResponse({"protocolVersion": "1.0", "agents": agents_list})
            await resp(scope, receive, send)
            return

        agent_key, _, remainder = trimmed.partition("/")
        rt = self._runtimes.get(agent_key)
        if rt is None or agent_key not in active_keys:
            resp = JSONResponse(
                {
                    "error": "unknown A2A agent",
                    "available_agents": sorted(active_keys),
                    "registry": f"{MOUNT_PREFIX}/agents",
                },
                status_code=404,
            )
            await resp(scope, receive, send)
            return

        rem_clean = remainder.strip("/")

        # 2. Per-agent canonical & legacy Agent Card discovery (zero redirects)
        if method == "GET" and rem_clean in (".well-known/agent-card.json", ".well-known/agent.json"):
            req = Request(scope, receive=receive)
            card_resp = _card_response(agent_key, req)
            await card_resp(scope, receive, send)
            return

        # 3. Direct JSON-RPC 2.0 + SSE endpoint (both /a2a/v1/{agent} and /a2a/v1/{agent}/)
        if rem_clean == "":
            sub_scope = dict(scope)
            sub_scope["root_path"] = ""
            sub_scope["path"] = "/"
            await rt.asgi_app(sub_scope, receive, send)
            return

        resp = JSONResponse({"error": "not found", "path": raw_path}, status_code=404)
        await resp(scope, receive, send)


@asynccontextmanager
async def a2a_lifespan():
    """Composed A2A lifespan: ensures ``agent.a2a_*`` tables, prunes expired tasks, and shuts down handlers cleanly."""
    global _A2A_LIFESPAN_STARTED
    try:
        created = ensure_a2a_tables()
        if created:
            pruned = await _RUNTIMES["orchestrator"].task_store.prune_expired_tasks()
            if pruned:
                log.info("event=a2a_expired_tasks_pruned count=%d", pruned)
    except Exception as exc:  # noqa: BLE001
        log.warning("event=a2a_table_init_deferred reason=%s", exc)
    _A2A_LIFESPAN_STARTED = True

    active = sorted(_active_agent_keys())
    for key in active:
        log.info(
            "event=a2a_server_started agent=%s framework=%s mount=%s streaming=true",
            AGENT_METADATA[key]["id"],
            AGENT_METADATA[key]["framework"],
            MOUNT_PATHS[key],
        )
    try:
        yield
    finally:
        _A2A_LIFESPAN_STARTED = False
        for rt in _RUNTIMES.values():
            aclose = getattr(rt.handler, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception as exc:  # noqa: BLE001 - best-effort shutdown cleanup
                    log.debug("event=a2a_handler_aclose_ignored reason=%s", exc)
        log.info("event=a2a_servers_stopped agents=%s", ",".join(active))


def mount_a2a_servers(app: FastAPI) -> None:
    """Mount A2A well-known discovery routes and ``/a2a/v1/*`` onto an existing FastAPI app."""
    if getattr(app.state, "_a2a_mounted", False):
        return

    @app.get("/.well-known/agent-card.json", include_in_schema=False)
    async def root_agent_card(request: Request) -> Response:
        """Serve the canonical root agent card for the orchestrator agent."""
        return _card_response("orchestrator", request)

    @app.get("/.well-known/agent.json", include_in_schema=False)
    async def root_agent_card_legacy(request: Request) -> Response:
        """Serve the legacy alias of the root orchestrator agent card."""
        return _card_response("orchestrator", request)

    app.mount(MOUNT_PREFIX, _A2ADomainDispatcher(_RUNTIMES), name="a2a_v1")
    app.state._a2a_mounted = True
    app.state.a2a_endpoints = dict(MOUNT_PATHS)


# ---------------------------------------------------------------------------
# Standalone ASGI app for optional horizontal scale-out (same `agent:v2.3.1` image!)
#   uvicorn a2a_servers.gateway:app --port 8020
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _standalone_lifespan(standalone_app: FastAPI):
    """Manage standalone gateway startup and shutdown via ``a2a_lifespan``."""
    async with a2a_lifespan():
        yield


app = FastAPI(title="AI Invoice Auditor - A2A Protocol Gateway", version="2.3.1", lifespan=_standalone_lifespan)


@app.get("/health/live")
def a2a_gateway_live() -> dict[str, Any]:
    """Return gateway liveness status, A2A readiness flag, active agents, and mount paths."""
    return {
        "status": "ok",
        "a2a": check_a2a_ready(),
        "agents": sorted(_active_agent_keys()),
        "endpoints": MOUNT_PATHS,
    }


mount_a2a_servers(app)
