"""FastMCP ASGI gateway: mounts all 3 domain servers onto the existing FastAPI app
(zero new Dockerfiles or images) AND serves as a standalone ASGI entrypoint
(``uvicorn mcp_servers.gateway:app --port 8010``) for future horizontal scaling.

Mounted Streamable HTTP endpoints (both with and without trailing slash — zero 307 redirects):
  * ``/mcp/v1/document``   -> ``mcp-document``
  * ``/mcp/v1/validation`` -> ``mcp-validation``
  * ``/mcp/v1/rag``        -> ``mcp-rag``
"""
from __future__ import annotations

import logging
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastmcp import FastMCP
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp_servers import document_server, rag_server, validation_server

log = logging.getLogger("mcp.gateway")

MOUNT_PREFIX = "/mcp/v1"
MOUNT_PATHS: dict[str, str] = {
    "document": f"{MOUNT_PREFIX}/document",
    "validation": f"{MOUNT_PREFIX}/validation",
    "rag": f"{MOUNT_PREFIX}/rag",
}

_SERVERS: dict[str, FastMCP[Any]] = {
    "document": document_server.mcp,
    "validation": validation_server.mcp,
    "rag": rag_server.mcp,
}

# Build stateless Streamable HTTP ASGI sub-apps once so mounted routes & lifespan share them.
_HTTP_APPS: dict[str, Any] = {
    domain: server.http_app(path="/", stateless_http=True)
    for domain, server in _SERVERS.items()
}


def get_mcp_server(domain: str) -> FastMCP[Any]:
    """Return the registered FastMCP server for ``domain`` (``document``, ``validation``, or ``rag``)."""
    key = domain.strip().lower()
    if key not in _SERVERS:
        raise KeyError(f"unknown MCP domain server: {domain!r} (expected one of {sorted(_SERVERS)})")
    return _SERVERS[key]


def get_registered_servers() -> dict[str, FastMCP[Any]]:
    """Return a shallow copy of the domain-to-FastMCP server registry."""
    return dict(_SERVERS)


def check_mcp_ready() -> bool:
    """Verify all 3 domain MCP servers and their HTTP ASGI apps are registered."""
    return (
        set(_SERVERS.keys()) == {"document", "validation", "rag"}
        and all(_SERVERS[k] is not None and _HTTP_APPS.get(k) is not None for k in _SERVERS)
    )


class _MCPDomainDispatcher:
    """Zero-redirect ASGI router mounted at ``/mcp/v1``.

    Dispatches ``/mcp/v1/{document,validation,rag}`` (with or without trailing slash)
    directly to each FastMCP Streamable HTTP app with ``path='/'``.
    """

    def __init__(self, sub_apps: dict[str, ASGIApp]) -> None:
        """Store the mapping from domain path segments to FastMCP HTTP ASGI sub-apps."""
        self._sub_apps = sub_apps

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Route ``/mcp/v1/<domain>[/<rest>]`` requests to the matching sub-app with rewritten path."""
        if scope["type"] not in ("http", "websocket"):
            return
        # Strip mount prefix or ASGI root_path to isolate the domain segment and remainder path.
        raw_path = scope.get("path", "") or "/"
        root_path = scope.get("root_path", "") or ""
        if root_path and raw_path.startswith(root_path):
            rel_path = raw_path[len(root_path):]
        elif raw_path.startswith(MOUNT_PREFIX):
            rel_path = raw_path[len(MOUNT_PREFIX):]
        else:
            rel_path = raw_path
        trimmed = rel_path.lstrip("/")
        domain, _, remainder = trimmed.partition("/")
        sub_app = self._sub_apps.get(domain)
        if sub_app is None:
            resp = JSONResponse(
                {
                    "error": "unknown MCP domain",
                    "available_endpoints": MOUNT_PATHS,
                },
                status_code=404,
            )
            await resp(scope, receive, send)
            return

        sub_scope = dict(scope)
        sub_scope["root_path"] = ""
        sub_scope["path"] = f"/{remainder}" if remainder else "/"
        await sub_app(sub_scope, receive, send)


@asynccontextmanager
async def mcp_lifespan():
    """Composed async lifespan entering all 3 FastMCP HTTP sub-app lifespans."""
    async with AsyncExitStack() as stack:
        for domain, sub_app in _HTTP_APPS.items():
            sub_lifespan = getattr(sub_app, "lifespan", None)
            if sub_lifespan is not None:
                await stack.enter_async_context(sub_lifespan(sub_app))
                log.info("event=mcp_server_started domain=%s mount=%s", domain, MOUNT_PATHS[domain])
        yield
        log.info("event=mcp_servers_stopped domains=%s", ",".join(sorted(_HTTP_APPS)))


def mount_mcp_servers(app: FastAPI) -> None:
    """Mount ``/mcp/v1/{document,validation,rag}`` onto an existing FastAPI app."""
    if getattr(app.state, "_mcp_mounted", False):
        return
    app.mount(MOUNT_PREFIX, _MCPDomainDispatcher(_HTTP_APPS), name="mcp_v1")
    app.state._mcp_mounted = True
    app.state.mcp_endpoints = dict(MOUNT_PATHS)


# ---------------------------------------------------------------------------
# Standalone ASGI app for optional horizontal scale-out (same `agent` image!)
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _standalone_lifespan(standalone_app: FastAPI):
    """Lifespan context for the standalone MCP gateway ASGI app, delegating to ``mcp_lifespan``."""
    async with mcp_lifespan():
        yield


app = FastAPI(title="AI Invoice Auditor - FastMCP Gateway", version="1.0.0", lifespan=_standalone_lifespan)


@app.get("/health/live")
def gateway_live() -> dict[str, Any]:
    """Return liveness status, MCP readiness flag, and mounted endpoint paths for the standalone gateway."""
    return {"status": "ok", "mcp": check_mcp_ready(), "endpoints": MOUNT_PATHS}


mount_mcp_servers(app)
