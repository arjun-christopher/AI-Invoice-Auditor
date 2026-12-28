"""Typed FastMCP Streamable HTTP client facade with dynamic tool/prompt discovery,
per-tool timeouts, idempotent retries, least-privilege role enforcement, and
``MCP_ENABLED`` / ``MCP_FALLBACK_LOCAL`` fallback.

All MCP communication uses **Streamable HTTP** (``StreamableHttpTransport``)
against ``MCP_DOCUMENT_URL``, ``MCP_VALIDATION_URL``, and ``MCP_RAG_URL`` with
correlation headers (``X-Agent-Role``, ``X-Invoice-ID``, ``X-Request-ID``,
``X-Thread-ID``, ``X-Caller-Framework``, W3C ``traceparent``).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any, Literal

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import McpError, PromptError, ResourceError, ToolError

from config.config import get_settings
from core_agents.extraction import ExtractionError
from core_agents.rag_agents.sql_tool import UnsafeSQLError
from integrations.erp_client import ErpUnavailableError
from integrations.repositories import DuplicateInvoiceError
from mcp_servers.common.middleware import authorize_role_for_resource, authorize_role_for_tool
from mcp_servers.common.schemas import (
    DependencyUnavailableError,
    MCPToolError,
    ScopeAuthorizationError,
    ToolValidationError,
    decode_mcp_error,
)

log = logging.getLogger("mcp.client")

ServerDomain = Literal["document", "validation", "rag"]

# ---------------------------------------------------------------------------
# Tool timeout tiers & idempotency registry (Sec 3 & 4.2)
# ---------------------------------------------------------------------------
_TOOL_TIMEOUT_TIER: dict[str, Literal["fast", "erp", "llm", "heavy"]] = {
    # mcp-document
    "doc.scan_incoming": "fast",
    "doc.compute_checksum_and_dedup": "heavy",
    "doc.attach_email_metadata": "fast",
    "doc.archive_file": "fast",
    "doc.extract_invoice_text": "heavy",
    "doc.detect_language": "fast",
    "doc.translate_to_english": "llm",
    "doc.parse_invoice_fields": "llm",
    "doc.persist_ingested_invoice": "fast",
    "doc.poll_email_inboxes": "heavy",
    "doc.list_email_accounts": "fast",
    "doc.list_email_messages": "fast",
    # mcp-validation
    "val.apply_human_corrections": "erp",
    "val.check_invoice_data": "llm",
    "val.lookup_erp_records": "erp",
    "val.validate_against_erp": "llm",
    "val.decide_and_build_report": "llm",
    "val.persist_report_and_invalidate": "fast",
    "val.record_human_decision": "fast",
    # mcp-rag
    "rag.index_invoice": "heavy",
    "rag.get_index_stats": "fast",
    "rag.cache_lookup": "fast",
    "rag.cache_store": "fast",
    "rag.contextualize_and_route": "llm",
    "rag.generate_and_run_sql": "llm",
    "rag.retrieve_chunks": "llm",
    "rag.rerank_and_augment": "llm",
    "rag.synthesize_answer": "llm",
    "rag.evaluate_and_rewrite": "llm",
}

NON_IDEMPOTENT_TOOLS: frozenset[str] = frozenset(
    {
        "val.persist_report_and_invalidate",
    }
)

# Local direct-call registry populated by each domain server module for
# MCP_ENABLED=false / MCP_FALLBACK_LOCAL=true zero-regression fallback.
_LOCAL_HANDLERS: dict[str, Callable[..., Any]] = {}
_LOCAL_RESOURCE_RESOLVERS: list[Callable[[str], str | None]] = []
_DISCOVERY_CACHE: dict[tuple[str, str, str], list[str]] = {}
_DISCOVERY_LOCK = threading.Lock()


def register_local_handler(tool_name: str, fn: Callable[..., Any]) -> None:
    """Register the underlying Python implementation for a tool (used when MCP_ENABLED=false or fallback)."""
    _LOCAL_HANDLERS[tool_name] = fn


def register_local_resource_resolver(fn: Callable[[str], str | None]) -> None:
    """Register a local fallback resolver ``(uri) -> text | None`` for MCP resources."""
    if fn not in _LOCAL_RESOURCE_RESOLVERS:
        _LOCAL_RESOURCE_RESOLVERS.append(fn)


def clear_discovery_cache() -> None:
    """Clear the cached MCP tool-discovery map under the discovery lock."""
    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE.clear()


def _timeout_for_tool(tool_name: str) -> float:
    """Return the effective timeout in seconds for ``tool_name`` based on its tier.

    Extends ``llm`` and ``heavy`` tiers above the local Ollama failover budget
    when ``OLLAMA_API_BASE`` is configured.
    """
    s = get_settings()
    tier = _TOOL_TIMEOUT_TIER.get(tool_name, "llm")
    base = {
        "fast": float(s.MCP_TIMEOUT_FAST_SECONDS),
        "erp": float(s.MCP_TIMEOUT_ERP_SECONDS),
        "llm": float(s.MCP_TIMEOUT_LLM_SECONDS),
        "heavy": float(s.MCP_TIMEOUT_HEAVY_SECONDS),
    }[tier]
    # When local Ollama fallback is enabled, an LLM failover chain
    # (Bedrock -> Ollama primary -> Ollama secondary) can legitimately exceed
    # 65s on CPU. Size the MCP read timeout above the Ollama failover budget so
    # the client never disconnects mid-generation.
    if tier in ("llm", "heavy") and (s.OLLAMA_API_BASE or "").strip():
        ollama_budget = float(s.OLLAMA_TIMEOUT_SECONDS) * 2.0 + 30.0
        return max(base, ollama_budget)
    return base


def _server_url(server: ServerDomain) -> str:
    """Resolve the configured Streamable HTTP URL for the given MCP server domain."""
    s = get_settings()
    return {
        "document": s.MCP_DOCUMENT_URL,
        "validation": s.MCP_VALIDATION_URL,
        "rag": s.MCP_RAG_URL,
    }[server]


# ---------------------------------------------------------------------------
# Dedicated daemon asyncio loop for safe sync -> async Streamable HTTP calls
# ---------------------------------------------------------------------------
class _BackgroundLoop:
    """Lazily started daemon thread owning a persistent asyncio loop for sync callers."""

    def __init__(self) -> None:
        """Initialize synchronization lock and empty loop/thread references."""
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        """Start the background event loop thread once and return the running loop."""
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

            t = threading.Thread(target=_run, name="mcp-client-loop", daemon=True)
            t.start()
            ready.wait(timeout=5.0)
            self._loop = loop
            self._thread = t
            return loop

    def run(self, coro, *, timeout: float) -> Any:
        """Submit ``coro`` to the background loop preserving caller ``contextvars`` and wait for result.

        Cancels the scheduled future if waiting raises ``TimeoutError``.
        """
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
        try:
            return fut.result(timeout=timeout + 2.0)
        except TimeoutError:
            fut.cancel()
            raise


_BG_LOOP = _BackgroundLoop()


# ---------------------------------------------------------------------------
# Exception & result conversion helpers
# ---------------------------------------------------------------------------
def _raise_typed_error(exc: Exception) -> None:
    """Decode an MCP tool error message and re-raise the corresponding domain exception."""
    code, msg = decode_mcp_error(str(exc))
    if code == "ErpUnavailableError":
        raise ErpUnavailableError(msg) from None
    if code == "UnsafeSQLError":
        raise UnsafeSQLError(msg) from None
    if code == "DuplicateInvoiceError":
        raise DuplicateInvoiceError(msg) from None
    if code == "ExtractionError":
        raise ExtractionError(msg) from None
    if code == "ScopeAuthorizationError":
        raise ScopeAuthorizationError(msg) from None
    if code == "FileNotFoundError":
        raise FileNotFoundError(msg) from None
    if code == "ToolValidationError":
        raise ToolValidationError(msg) from None
    if code == "DependencyUnavailableError":
        raise DependencyUnavailableError(msg) from None
    raise MCPToolError(msg, code=code) from None


def _extract_result_dict(res: Any) -> dict[str, Any]:
    """Normalize a FastMCP tool response into a plain dictionary.

    Checks ``dict``, ``structured_content``, ``data`` (via ``model_dump`` or
    ``dict``), and finally JSON/text blocks inside ``content``.
    """
    if isinstance(res, dict):
        return res
    structured = getattr(res, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    data = getattr(res, "data", None)
    if data is not None:
        if hasattr(data, "model_dump"):
            return data.model_dump(mode="json")
        if isinstance(data, dict):
            return data
    content = getattr(res, "content", None) or []
    for item in content:
        txt = getattr(item, "text", None)
        if txt:
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, dict):
                    return parsed
                return {"result": parsed}
            except ValueError:
                return {"text": txt}
    return {}


def _extract_prompt_text(res: Any) -> str:
    """Join text blocks from all messages in an MCP ``get_prompt`` response."""
    messages = getattr(res, "messages", None) or []
    parts: list[str] = []
    for msg in messages:
        content = getattr(msg, "content", None)
        text = getattr(content, "text", None) if content is not None else None
        if text is not None:
            parts.append(str(text))
    return "\n".join(parts)


def _extract_resource_text(res: Any) -> str:
    """Extract and join text contents returned by FastMCP ``Client.read_resource``."""
    if isinstance(res, str):
        return res
    items = res if isinstance(res, (list, tuple)) else getattr(res, "contents", None) or []
    parts: list[str] = []
    for item in items:
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
    return "\n".join(parts)


def _read_resource_local(uri: str, *, agent_role: str | None) -> str:
    """Resolve an MCP resource locally after role authorization (used when MCP is disabled or unreachable)."""
    authorize_role_for_resource(agent_role, uri)
    if not _LOCAL_RESOURCE_RESOLVERS:
        from mcp_servers import gateway

        gateway.get_registered_servers()
    for resolver in _LOCAL_RESOURCE_RESOLVERS:
        out = resolver(uri)
        if out is not None:
            return out
    raise ToolValidationError(f"no local resource handler registered for URI {uri!r}")


def _is_timeout_error(exc: BaseException) -> bool:
    """Return ``True`` if ``exc`` represents a timeout by type, class name, or message."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return True
    cls_name = type(exc).__name__.lower()
    if "timeout" in cls_name:
        return True
    msg = str(exc).lower()
    return "timed out" in msg or "readtimeout" in msg or "timeout" in msg


def _is_transient_transport_error(exc: BaseException) -> bool:
    """Return ``True`` for retryable transport or 502/503/504 errors, excluding timeouts."""
    # Never treat a read/execution timeout as a retryable connection failure:
    # the server already accepted and is executing the tool (e.g. slow LLM/OCR),
    # so retrying or invoking a local duplicate amplifies load into a retry storm.
    if _is_timeout_error(exc):
        return False
    if isinstance(exc, (httpx.TransportError, ConnectionError, OSError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return exc.response.status_code in (502, 503, 504)
    # Catch httpx2 / anyio transport errors wrapped by FastMCP StreamableHttpTransport
    cls_name = type(exc).__name__.lower()
    if any(tok in cls_name for tok in ("connect", "transport", "network", "remoteprotocol", "readerror")):
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "502",
            "503",
            "504",
            "connection reset",
            "connection refused",
            "connecterror",
            "all connection attempts failed",
            "failed to connect",
        )
    )


def _build_correlation(
    *,
    agent_role: str | None,
    context: dict[str, Any] | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build correlated HTTP headers and FastMCP request metadata dictionaries.

    Generates defaults for ``request_id`` and W3C ``traceparent`` when absent
    from ``context``, and forwards optional ``agent_role``, ``invoice_id``, and
    ``thread_id`` values.
    """
    ctx = context or {}
    from a2a_servers.common.telemetry import get_current_correlation
    from integrations import observability

    cur = get_current_correlation()
    req_id = str(ctx.get("request_id") or cur.request_id or uuid.uuid4().hex[:12])
    invoice_id = str(ctx.get("invoice_id") or cur.invoice_id or "")
    thread_id = str(ctx.get("thread_id") or cur.thread_id or "")
    framework = str(ctx.get("caller_framework") or "langgraph")
    traceparent = str(ctx.get("traceparent") or observability.current_traceparent(fallback=cur.traceparent))

    headers: dict[str, str] = {
        "X-Request-ID": req_id,
        "X-Caller-Framework": framework,
        "traceparent": traceparent,
    }
    meta: dict[str, str] = {
        "request_id": req_id,
        "caller_framework": framework,
        "traceparent": traceparent,
    }
    if agent_role:
        headers["X-Agent-Role"] = agent_role
        meta["agent_role"] = agent_role
    if invoice_id:
        headers["X-Invoice-ID"] = invoice_id
        meta["invoice_id"] = invoice_id
    if thread_id:
        headers["X-Thread-ID"] = thread_id
        meta["thread_id"] = thread_id
    return headers, meta


def _invoke_local(tool_name: str, payload: dict[str, Any], *, agent_role: str | None) -> dict[str, Any]:
    """Invoke a registered tool implementation in-process after role authorization.

    Lazily triggers server registration if ``tool_name`` is not yet in
    ``_LOCAL_HANDLERS`` and converts Pydantic outputs to JSON-safe dicts.
    """
    if tool_name not in _LOCAL_HANDLERS:
        from mcp_servers import gateway

        gateway.get_registered_servers()
    authorize_role_for_tool(agent_role, tool_name)
    handler = _LOCAL_HANDLERS.get(tool_name)
    if handler is None:
        raise MCPToolError(f"no local handler registered for tool {tool_name!r}")
    out = handler(**payload)
    if hasattr(out, "model_dump"):
        return out.model_dump(mode="json")
    return out if isinstance(out, dict) else {"result": out}


# ---------------------------------------------------------------------------
# Tool Discovery & Invocation over Streamable HTTP
# ---------------------------------------------------------------------------
async def adiscover_tools(
    server: ServerDomain,
    *,
    agent_role: str | None = None,
    use_cache: bool = True,
) -> list[str]:
    """Discover tools available on ``server`` for ``agent_role`` over Streamable HTTP."""
    url = _server_url(server)
    cache_key = (server, (agent_role or "anonymous").lower(), url)
    if use_cache:
        with _DISCOVERY_LOCK:
            cached = _DISCOVERY_CACHE.get(cache_key)
            if cached is not None:
                return list(cached)

    headers, _ = _build_correlation(agent_role=agent_role, context=None)
    transport = StreamableHttpTransport(url=url, headers=headers)
    async with Client(transport, timeout=get_settings().MCP_TIMEOUT_FAST_SECONDS) as client:
        tools = await client.list_tools()
    names = [t.name for t in tools]

    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE[cache_key] = list(names)
    return names


def discover_tools(
    server: ServerDomain,
    *,
    agent_role: str | None = None,
    use_cache: bool = True,
) -> list[str]:
    """Sync wrapper around ``adiscover_tools``."""
    return _BG_LOOP.run(
        adiscover_tools(server, agent_role=agent_role, use_cache=use_cache),
        timeout=float(get_settings().MCP_TIMEOUT_FAST_SECONDS),
    )


async def acall_tool(
    server: ServerDomain,
    tool_name: str,
    payload: dict[str, Any] | None = None,
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Invoke an MCP tool over Streamable HTTP with timeouts, retries, role checks, and fallback."""
    args = dict(payload or {})
    s = get_settings()

    # Client-side least-privilege check (defense-in-depth alongside server middleware)
    authorize_role_for_tool(agent_role, tool_name)

    if not s.MCP_ENABLED:
        return _invoke_local(tool_name, args, agent_role=agent_role)

    eff_timeout = float(timeout or _timeout_for_tool(tool_name))
    idempotent = tool_name not in NON_IDEMPOTENT_TOOLS
    max_attempts = (1 + int(s.MCP_MAX_RETRIES)) if idempotent else 1
    headers, meta = _build_correlation(agent_role=agent_role, context=context)
    url = _server_url(server)

    # Retry idempotent tools with exponential backoff on transient transport errors
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            transport = StreamableHttpTransport(url=url, headers=headers)
            async with Client(transport, timeout=eff_timeout) as client:
                res = await client.call_tool(tool_name, args, timeout=eff_timeout, meta=meta)
            return _extract_result_dict(res)
        except ToolError as exc:
            # Domain/validation/authorization errors from the server must NEVER trigger
            # transport retry or local fallback.
            _raise_typed_error(exc)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < max_attempts and _is_transient_transport_error(exc):
                backoff = min(0.25 * (2 ** (attempt - 1)), 2.0)
                log.warning(
                    "event=mcp_retry server=%s tool=%s attempt=%d/%d backoff_s=%.2f error=%s",
                    server,
                    tool_name,
                    attempt,
                    max_attempts,
                    backoff,
                    type(exc).__name__,
                )
                await asyncio.sleep(backoff)
                continue
            break

    # Optional local fallback when remote MCP server is unreachable
    if s.MCP_FALLBACK_LOCAL and last_exc is not None and _is_transient_transport_error(last_exc):
        log.warning(
            "event=mcp_local_fallback server=%s tool=%s agent=%s reason=%s",
            server,
            tool_name,
            agent_role or "anonymous",
            f"{type(last_exc).__name__}: {last_exc}",
        )
        return _invoke_local(tool_name, args, agent_role=agent_role)

    if last_exc is not None:
        raise DependencyUnavailableError(
            f"MCP call to {server}/{tool_name} failed: {type(last_exc).__name__}: {last_exc}"
        ) from last_exc
    raise DependencyUnavailableError(f"MCP call to {server}/{tool_name} failed")


def call_tool(
    server: ServerDomain,
    tool_name: str,
    payload: dict[str, Any] | None = None,
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Sync entrypoint used by LangGraph nodes, FolderMonitor, and FastAPI routes."""
    s = get_settings()
    args = dict(payload or {})
    authorize_role_for_tool(agent_role, tool_name)

    if not s.MCP_ENABLED:
        return _invoke_local(tool_name, args, agent_role=agent_role)

    eff_timeout = float(timeout or _timeout_for_tool(tool_name))
    idempotent = tool_name not in NON_IDEMPOTENT_TOOLS
    max_attempts = (1 + int(s.MCP_MAX_RETRIES)) if idempotent else 1
    # Budget outer sync timeout across all allowed attempts plus transport overhead
    outer_timeout = eff_timeout * max_attempts + 10.0
    t0 = time.perf_counter()
    try:
        return _BG_LOOP.run(
            acall_tool(
                server,
                tool_name,
                args,
                agent_role=agent_role,
                context=context,
                timeout=eff_timeout,
            ),
            timeout=outer_timeout,
        )
    except (
        ErpUnavailableError,
        UnsafeSQLError,
        DuplicateInvoiceError,
        ExtractionError,
        ScopeAuthorizationError,
        ToolValidationError,
        DependencyUnavailableError,
        MCPToolError,
    ):
        raise
    except TimeoutError as exc:
        elapsed = (time.perf_counter() - t0) * 1000.0
        log.warning("event=mcp_timeout server=%s tool=%s duration_ms=%.1f", server, tool_name, elapsed)
        raise DependencyUnavailableError(
            f"MCP call to {server}/{tool_name} timed out after {elapsed / 1000.0:.1f}s"
        ) from exc


# ---------------------------------------------------------------------------
# Prompt Discovery & Dynamic Context Rendering over Streamable HTTP
# ---------------------------------------------------------------------------
async def alist_prompts(
    server: ServerDomain,
    *,
    agent_role: str | None = None,
) -> list[str]:
    """List MCP prompts exposed by ``server`` over Streamable HTTP."""
    url = _server_url(server)
    headers, _ = _build_correlation(agent_role=agent_role, context=None)
    transport = StreamableHttpTransport(url=url, headers=headers)
    async with Client(transport, timeout=get_settings().MCP_TIMEOUT_FAST_SECONDS) as client:
        prompts = await client.list_prompts()
    return [p.name for p in prompts]


def list_prompts(
    server: ServerDomain,
    *,
    agent_role: str | None = None,
) -> list[str]:
    """Sync wrapper around ``alist_prompts`` executed on the background event loop."""
    return _BG_LOOP.run(
        alist_prompts(server, agent_role=agent_role),
        timeout=float(get_settings().MCP_TIMEOUT_FAST_SECONDS),
    )


async def aget_prompt(
    server: ServerDomain,
    prompt_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> str:
    """Fetch a rendered prompt or persona from an MCP server over Streamable HTTP."""
    s = get_settings()
    eff_timeout = float(timeout or s.MCP_TIMEOUT_FAST_SECONDS)
    max_attempts = 1 + int(s.MCP_MAX_RETRIES)
    headers, meta = _build_correlation(agent_role=agent_role, context=context)
    url = _server_url(server)
    str_args: dict[str, str] | None = (
        {k: ("" if v is None else str(v)) for k, v in arguments.items()} if arguments is not None else None
    )

    # Retry prompt fetches with exponential backoff on transient transport errors
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            transport = StreamableHttpTransport(url=url, headers=headers)
            async with Client(transport, timeout=eff_timeout) as client:
                res = await client.get_prompt(prompt_name, arguments=str_args, meta=meta)
            return _extract_prompt_text(res)
        except (PromptError, McpError) as exc:
            raw = str(exc)
            if "[" in raw and "]" in raw:
                _raise_typed_error(exc)
            raise ToolValidationError(raw) from None
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < max_attempts and _is_transient_transport_error(exc):
                backoff = min(0.25 * (2 ** (attempt - 1)), 2.0)
                log.warning(
                    "event=mcp_prompt_retry server=%s prompt=%s attempt=%d/%d backoff_s=%.2f error=%s",
                    server,
                    prompt_name,
                    attempt,
                    max_attempts,
                    backoff,
                    type(exc).__name__,
                )
                await asyncio.sleep(backoff)
                continue
            break

    raise DependencyUnavailableError(
        f"MCP prompt fetch {server}/{prompt_name} failed: {type(last_exc).__name__}: {last_exc}"
    ) from last_exc


def get_prompt(
    server: ServerDomain,
    prompt_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> str:
    """Sync wrapper around ``aget_prompt`` over Streamable HTTP."""
    eff_timeout = float(timeout or get_settings().MCP_TIMEOUT_FAST_SECONDS)
    return _BG_LOOP.run(
        aget_prompt(
            server,
            prompt_name,
            arguments,
            agent_role=agent_role,
            context=context,
            timeout=eff_timeout,
        ),
        timeout=eff_timeout + 5.0,
    )


# ---------------------------------------------------------------------------
# Resource Discovery & Read over Streamable HTTP (least-privilege RBAC)
# ---------------------------------------------------------------------------
async def alist_resources(
    server: ServerDomain,
    *,
    agent_role: str | None = None,
) -> list[str]:
    """List static MCP resource URIs exposed by ``server`` for ``agent_role`` over Streamable HTTP."""
    url = _server_url(server)
    headers, _ = _build_correlation(agent_role=agent_role, context=None)
    transport = StreamableHttpTransport(url=url, headers=headers)
    async with Client(transport, timeout=get_settings().MCP_TIMEOUT_FAST_SECONDS) as client:
        resources = await client.list_resources()
    return [str(r.uri) for r in resources]


def list_resources(
    server: ServerDomain,
    *,
    agent_role: str | None = None,
) -> list[str]:
    """Sync wrapper around ``alist_resources`` executed on the background event loop."""
    return _BG_LOOP.run(
        alist_resources(server, agent_role=agent_role),
        timeout=float(get_settings().MCP_TIMEOUT_FAST_SECONDS),
    )


async def alist_resource_templates(
    server: ServerDomain,
    *,
    agent_role: str | None = None,
) -> list[str]:
    """List parameterized MCP resource URI templates exposed by ``server`` for ``agent_role``."""
    url = _server_url(server)
    headers, _ = _build_correlation(agent_role=agent_role, context=None)
    transport = StreamableHttpTransport(url=url, headers=headers)
    async with Client(transport, timeout=get_settings().MCP_TIMEOUT_FAST_SECONDS) as client:
        templates = await client.list_resource_templates()
    return [str(getattr(t, "uri_template", None) or getattr(t, "uriTemplate", "")) for t in templates]


def list_resource_templates(
    server: ServerDomain,
    *,
    agent_role: str | None = None,
) -> list[str]:
    """Sync wrapper around ``alist_resource_templates`` executed on the background event loop."""
    return _BG_LOOP.run(
        alist_resource_templates(server, agent_role=agent_role),
        timeout=float(get_settings().MCP_TIMEOUT_FAST_SECONDS),
    )


async def aread_resource(
    server: ServerDomain,
    uri: str,
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> str:
    """Read an MCP resource URI over Streamable HTTP with role RBAC, retries, and optional fallback."""
    s = get_settings()
    authorize_role_for_resource(agent_role, uri)

    if not s.MCP_ENABLED:
        return _read_resource_local(uri, agent_role=agent_role)

    eff_timeout = float(timeout or s.MCP_TIMEOUT_FAST_SECONDS)
    max_attempts = 1 + int(s.MCP_MAX_RETRIES)
    headers, meta = _build_correlation(agent_role=agent_role, context=context)
    url = _server_url(server)

    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            transport = StreamableHttpTransport(url=url, headers=headers)
            async with Client(transport, timeout=eff_timeout) as client:
                res = await client.read_resource(uri, meta=meta)
            return _extract_resource_text(res)
        except (ResourceError, McpError) as exc:
            raw = str(exc)
            if "[" in raw and "]" in raw:
                _raise_typed_error(exc)
            raise ToolValidationError(raw) from None
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < max_attempts and _is_transient_transport_error(exc):
                backoff = min(0.25 * (2 ** (attempt - 1)), 2.0)
                log.warning(
                    "event=mcp_resource_retry server=%s uri=%s attempt=%d/%d backoff_s=%.2f error=%s",
                    server,
                    uri,
                    attempt,
                    max_attempts,
                    backoff,
                    type(exc).__name__,
                )
                await asyncio.sleep(backoff)
                continue
            break

    if s.MCP_FALLBACK_LOCAL and last_exc is not None and _is_transient_transport_error(last_exc):
        log.warning(
            "event=mcp_resource_local_fallback server=%s uri=%s agent=%s reason=%s",
            server,
            uri,
            agent_role or "anonymous",
            f"{type(last_exc).__name__}: {last_exc}",
        )
        return _read_resource_local(uri, agent_role=agent_role)

    raise DependencyUnavailableError(
        f"MCP resource read {server}/{uri} failed: {type(last_exc).__name__}: {last_exc}"
    ) from last_exc


def read_resource(
    server: ServerDomain,
    uri: str,
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> str:
    """Sync wrapper around ``aread_resource`` over Streamable HTTP."""
    s = get_settings()
    authorize_role_for_resource(agent_role, uri)
    if not s.MCP_ENABLED:
        return _read_resource_local(uri, agent_role=agent_role)

    eff_timeout = float(timeout or s.MCP_TIMEOUT_FAST_SECONDS)
    return _BG_LOOP.run(
        aread_resource(
            server,
            uri,
            agent_role=agent_role,
            context=context,
            timeout=eff_timeout,
        ),
        timeout=eff_timeout * (1 + int(s.MCP_MAX_RETRIES)) + 5.0,
    )


async def aread_json_resource(
    server: ServerDomain,
    uri: str,
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Read and parse a JSON-encoded MCP resource over Streamable HTTP."""
    raw = await aread_resource(server, uri, agent_role=agent_role, context=context, timeout=timeout)
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ToolValidationError(f"MCP resource {uri!r} returned non-JSON payload: {exc}") from exc
    if not isinstance(parsed, dict):
        return {"data": parsed}
    return parsed


def read_json_resource(
    server: ServerDomain,
    uri: str,
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Sync wrapper around ``aread_json_resource``."""
    raw = read_resource(server, uri, agent_role=agent_role, context=context, timeout=timeout)
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ToolValidationError(f"MCP resource {uri!r} returned non-JSON payload: {exc}") from exc
    if not isinstance(parsed, dict):
        return {"data": parsed}
    return parsed
