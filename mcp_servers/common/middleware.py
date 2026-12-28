"""FastMCP middleware: least-privilege role scopes, correlation headers,
structured logging, typed error mapping, and LangFuse tracing hook.

Security model:
  * Every MCP tool declares its exact required scopes in ``TOOL_SCOPES``.
  * Every agent role declares its allowed scope allowlist in ``ROLE_SCOPES``.
  * ``on_list_tools`` filters discovered tools to ONLY those the caller role is
    authorized to see (dynamic least-privilege discovery).
  * ``on_call_tool`` verifies role authorization BEFORE executing the tool,
    propagates correlation IDs (``X-Request-ID``, ``X-Invoice-ID``,
    ``X-Thread-ID``, ``X-Agent-Role``, ``X-Caller-Framework``, W3C ``traceparent``),
    maps domain exceptions to typed ``ToolError`` codes without leaking raw stack
    traces or secrets, and emits a single structured audit log line.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastmcp.exceptions import PromptError, ResourceError, ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from pydantic import ValidationError

from core_agents.extraction import ExtractionError
from core_agents.rag_agents.sql_tool import UnsafeSQLError
from integrations.erp_client import ErpUnavailableError
from integrations.repositories import DuplicateInvoiceError
from mcp_servers.common.schemas import (
    DependencyUnavailableError,
    DuplicateInvoiceMCPError,
    ExtractionMCPError,
    MCPToolError,
    ScopeAuthorizationError,
    ToolValidationError,
    encode_mcp_error,
)

log = logging.getLogger("mcp.audit")

# ---------------------------------------------------------------------------
# Tool -> Required Scopes (see docs/features/mcp_tool_plane.md)
# ---------------------------------------------------------------------------
TOOL_SCOPES: dict[str, frozenset[str]] = {
    # Domain Server 1: mcp-document
    "doc.scan_incoming": frozenset({"doc:read"}),
    "doc.compute_checksum_and_dedup": frozenset({"doc:read", "audit:write"}),
    "doc.attach_email_metadata": frozenset({"doc:read"}),
    "doc.archive_file": frozenset({"doc:write", "audit:write"}),
    "doc.extract_invoice_text": frozenset({"doc:read"}),
    "doc.detect_language": frozenset({"doc:read"}),
    "doc.translate_to_english": frozenset({"llm:translate"}),
    "doc.parse_invoice_fields": frozenset({"llm:reason"}),
    "doc.persist_ingested_invoice": frozenset({"audit:write"}),
    "doc.poll_email_inboxes": frozenset({"email:write", "doc:write", "audit:write"}),
    "doc.list_email_accounts": frozenset({"email:read"}),
    "doc.list_email_messages": frozenset({"email:read"}),
    # Domain Server 2: mcp-validation
    "val.apply_human_corrections": frozenset({"audit:read", "erp:read"}),
    "val.check_invoice_data": frozenset({"val:run", "llm:fast"}),
    "val.lookup_erp_records": frozenset({"erp:read"}),
    "val.validate_against_erp": frozenset({"erp:read", "llm:fast"}),
    "val.decide_and_build_report": frozenset({"report:write", "llm:fast"}),
    "val.persist_report_and_invalidate": frozenset({"audit:write", "cache:write"}),
    "val.record_human_decision": frozenset({"audit:write", "cache:write"}),
    # Domain Server 3: mcp-rag
    "rag.index_invoice": frozenset({"rag:write", "audit:read", "cache:write"}),
    "rag.get_index_stats": frozenset({"rag:read"}),
    "rag.cache_lookup": frozenset({"cache:read"}),
    "rag.cache_store": frozenset({"cache:write"}),
    "rag.contextualize_and_route": frozenset({"llm:fast"}),
    "rag.generate_and_run_sql": frozenset({"sql:read", "llm:reason"}),
    "rag.retrieve_chunks": frozenset({"rag:read", "sql:read"}),
    "rag.rerank_and_augment": frozenset({"rag:read"}),
    "rag.synthesize_answer": frozenset({"llm:rag", "cache:read"}),
    "rag.evaluate_and_rewrite": frozenset({"llm:eval"}),
}

# ---------------------------------------------------------------------------
# MCP Resource URI / Template -> Required Scopes (least-privilege RBAC)
# ---------------------------------------------------------------------------
RESOURCE_SCOPES: dict[str, frozenset[str]] = {
    "audit://config/rules": frozenset({"config:read"}),
    "audit://config/pipeline": frozenset({"config:read"}),
    "audit://invoices/{invoice_id}": frozenset({"audit:read"}),
    "audit://invoices/{invoice_id}/reports/{version}": frozenset({"audit:read"}),
}

_RESOURCE_URI_PATTERNS: tuple[tuple[re.Pattern[str], str, frozenset[str]], ...] = (
    (
        re.compile(r"^audit://invoices/[^/]+/reports/[^/]+$"),
        "audit://invoices/{invoice_id}/reports/{version}",
        frozenset({"audit:read"}),
    ),
    (
        re.compile(r"^audit://invoices/[^/]+$"),
        "audit://invoices/{invoice_id}",
        frozenset({"audit:read"}),
    ),
    (
        re.compile(r"^audit://config/[a-zA-Z0-9_-]+$"),
        "audit://config/*",
        frozenset({"config:read"}),
    ),
)

# ---------------------------------------------------------------------------
# Per-Agent Least-Privilege Scope Allowlists (Sec 4.1)
# ---------------------------------------------------------------------------
_QUERY_SCOPES = frozenset(
    {
        "config:read",
        "audit:read",
        "rag:read",
        "sql:read",
        "cache:read",
        "cache:write",
        "llm:rag",
        "llm:fast",
        "llm:reason",
        "llm:eval",
    }
)

# Default read-only scopes when an external MCP client connects without X-Agent-Role
# (prevents anonymous writes while allowing standard MCP tools/list discovery & reads).
ANONYMOUS_READONLY_SCOPES: frozenset[str] = frozenset(
    {
        "config:read",
        "doc:read",
        "audit:read",
        "val:run",
        "erp:read",
        "rag:read",
        "sql:read",
        "cache:read",
        "llm:fast",
        "llm:rag",
        "llm:reason",
        "llm:eval",
    }
)

ROLE_SCOPES: dict[str, frozenset[str]] = {
    # Ingestion agents
    "monitor_agent": frozenset({"doc:read", "doc:write", "audit:write", "email:read", "email:write"}),
    "email_monitor_agent": frozenset({"doc:read", "doc:write", "audit:write", "email:read", "email:write"}),
    "extractor_agent": frozenset({"doc:read"}),
    "language_agent": frozenset({"doc:read"}),
    "translation_agent": frozenset({"llm:translate"}),
    "parsing_agent": frozenset({"llm:reason"}),
    "ingestion_agent": frozenset({"audit:write"}),
    # Validation & HITL agents
    "validation_prep_agent": frozenset({"config:read", "audit:read", "erp:read"}),
    "data_validation_agent": frozenset({"config:read", "val:run", "llm:fast"}),
    "business_validation_agent": frozenset({"config:read", "erp:read", "llm:fast"}),
    "reporting_agent": frozenset(
        {"config:read", "audit:read", "report:write", "llm:fast", "audit:write", "cache:write"}
    ),
    "hitl_agent": frozenset({"config:read", "audit:write", "cache:write"}),
    # Indexing & Admin agents
    "indexing_agent": frozenset({"config:read", "rag:write", "audit:read", "cache:write"}),
    "admin_agent": frozenset(
        {"config:read", "rag:read", "rag:write", "audit:read", "cache:write", "email:read", "email:write"}
    ),
    # Query / RAG agents (ZERO write access to audit.invoice_audit or audit.human_feedback)
    "query_cache_agent": frozenset({"cache:read", "cache:write"}),
    "query_router_agent": frozenset({"config:read", "llm:fast"}),
    "sql_agent": frozenset({"sql:read", "llm:reason"}),
    "retrieval_agent": frozenset({"config:read", "rag:read", "sql:read"}),
    "augmentation_agent": frozenset({"config:read", "rag:read"}),
    "generation_agent": frozenset({"llm:rag", "cache:read"}),
    "reflection_agent": frozenset({"config:read", "llm:eval"}),
    "rag_agent": _QUERY_SCOPES,
    # External / A2A-ready read-only specialist roles (Google ADK McpToolset)
    "adk_validation_agent": frozenset({"config:read", "audit:read", "val:run", "erp:read", "llm:fast", "report:write"}),
    "adk_rag_agent": _QUERY_SCOPES,
}


def get_scopes_for_role(role: str | None) -> frozenset[str]:
    """Return the allowed scope set for a role. Unknown explicit roles get zero scopes."""
    if not role:
        return ANONYMOUS_READONLY_SCOPES
    return ROLE_SCOPES.get(role.strip().lower(), frozenset())


def authorize_role_for_tool(role: str | None, tool_name: str) -> None:
    """Raise ``ScopeAuthorizationError`` if ``role`` lacks any scope required by ``tool_name``."""
    required = TOOL_SCOPES.get(tool_name)
    if required is None:
        return
    allowed = get_scopes_for_role(role)
    missing = sorted(required - allowed)
    if missing:
        who = role or "anonymous"
        raise ScopeAuthorizationError(
            f"agent role {who!r} is not authorized to call {tool_name!r} (missing scopes: {', '.join(missing)})"
        )


def get_allowed_tools_for_role(role: str | None, tool_names: list[str]) -> list[str]:
    """Filter a list of tool names to those permitted for ``role``."""
    allowed = get_scopes_for_role(role)
    out: list[str] = []
    for name in tool_names:
        req = TOOL_SCOPES.get(name, frozenset())
        if req <= allowed:
            out.append(name)
    return out


def required_scopes_for_resource(uri: str) -> tuple[str, frozenset[str]]:
    """Resolve ``(metric_label, required_scopes)`` for a static, template, or concrete MCP resource URI."""
    clean = str(uri or "").strip()
    exact = RESOURCE_SCOPES.get(clean)
    if exact is not None:
        return clean, exact
    for pattern, label, scopes in _RESOURCE_URI_PATTERNS:
        if pattern.match(clean):
            return label, scopes
    # Fail-closed for any unregistered audit:// or custom resource URI
    return clean or "unknown_resource", frozenset({"audit:read"})


def authorize_role_for_resource(role: str | None, uri: str) -> str:
    """Verify ``role`` holds all scopes required to read ``uri`` and return the normalized metric label."""
    label, required = required_scopes_for_resource(uri)
    allowed = get_scopes_for_role(role)
    missing = sorted(required - allowed)
    if missing:
        who = role or "anonymous"
        raise ScopeAuthorizationError(
            f"agent role {who!r} is not authorized to read resource {uri!r} (missing scopes: {', '.join(missing)})"
        )
    return label


# ---------------------------------------------------------------------------
# Correlation header & _meta extraction + LangFuse span hook
# ---------------------------------------------------------------------------
def _extract_correlation(context: MiddlewareContext[Any]) -> dict[str, str]:
    """Read correlation fields from HTTP headers (Streamable HTTP) or MCP request _meta (in-process)."""
    # Prefer Streamable HTTP request headers when available; fall back to empty dict in-memory.
    headers: dict[str, str] = {}
    try:
        raw_headers = get_http_headers(include_all=True) or {}
        headers = {k.lower(): str(v) for k, v in raw_headers.items() if v is not None}
    except Exception:  # noqa: BLE001 - outside HTTP context (in-memory transport)
        headers = {}

    # Read optional MCP request _meta fields used by in-process or non-HTTP transports.
    meta: dict[str, Any] = {}
    try:
        fctx = context.fastmcp_context
        req_ctx = getattr(fctx, "request_context", None) if fctx else None
        raw_meta = getattr(req_ctx, "meta", None) if req_ctx else None
        if isinstance(raw_meta, dict):
            meta = raw_meta
        elif raw_meta is not None and hasattr(raw_meta, "model_dump"):
            meta = raw_meta.model_dump()
    except Exception:  # noqa: BLE001
        meta = {}

    def _pick(header_key: str, meta_key: str, default: str = "") -> str:
        val = headers.get(header_key) or meta.get(meta_key) or default
        return str(val).strip()

    traceparent = _pick("traceparent", "traceparent")
    trace_id = ""
    if traceparent:
        parts = traceparent.split("-")
        trace_id = parts[1] if len(parts) >= 2 else traceparent[:32]
    request_id = _pick("x-request-id", "request_id") or uuid.uuid4().hex[:12]
    if not trace_id:
        trace_id = request_id

    return {
        "agent_role": _pick("x-agent-role", "agent_role"),
        "caller_framework": _pick("x-caller-framework", "caller_framework", "langgraph"),
        "invoice_id": _pick("x-invoice-id", "invoice_id", "-"),
        "thread_id": _pick("x-thread-id", "thread_id", "-"),
        "request_id": request_id,
        "traceparent": traceparent,
        "trace_id": trace_id,
    }


@contextmanager
def open_tool_span(
    *,
    server: str,
    tool: str,
    agent_role: str,
    trace_id: str,
    invoice_id: str,
    traceparent: str | None = None,
) -> Iterator[None]:
    """Langfuse Cloud OTel tracing span + Prometheus counter for FastMCP tool calls."""
    from integrations import observability

    status = "ok"
    # Skip creating Langfuse spans for background folder-polling & sidebar stats probes
    if tool in ("doc.scan_incoming", "rag.get_index_stats"):
        try:
            yield
        except Exception:
            status = "error"
            raise
        finally:
            observability.observe_protocol_call(protocol="mcp", target=tool, status=status)
        return

    with observability.start_span(
        f"mcp.{tool}",
        as_type="tool",
        metadata={
            "mcp.server": server,
            "mcp.tool": tool,
            "mcp.agent_role": agent_role,
            "trace_id": trace_id,
            "invoice_id": invoice_id,
        },
        traceparent=traceparent,
        trace_id=trace_id,
    ):
        try:
            yield
        except Exception:
            status = "error"
            raise
        finally:
            observability.observe_protocol_call(protocol="mcp", target=tool, status=status)


def _map_exception_to_tool_error(exc: Exception) -> ToolError:
    """Convert any internal exception to a sanitized, typed FastMCP ToolError."""
    if isinstance(exc, ToolError):
        raw_msg = str(exc).strip()
        if raw_msg.startswith("[") and "]" in raw_msg:
            return exc
        cause = exc.__cause__ or exc.__context__
        if isinstance(cause, Exception) and cause is not exc:
            return _map_exception_to_tool_error(cause)
        return ToolError(encode_mcp_error("MCPToolError", raw_msg))
    if isinstance(exc, ScopeAuthorizationError):
        return ToolError(encode_mcp_error("ScopeAuthorizationError", str(exc)))
    if isinstance(exc, ErpUnavailableError):
        return ToolError(encode_mcp_error("ErpUnavailableError", str(exc)))
    if isinstance(exc, UnsafeSQLError):
        return ToolError(encode_mcp_error("UnsafeSQLError", str(exc)))
    if isinstance(exc, DuplicateInvoiceError):
        return ToolError(encode_mcp_error("DuplicateInvoiceError", str(exc)))
    if isinstance(exc, DuplicateInvoiceMCPError):
        return ToolError(encode_mcp_error("DuplicateInvoiceError", str(exc)))
    if isinstance(exc, (ExtractionError, ExtractionMCPError)):
        return ToolError(encode_mcp_error("ExtractionError", str(exc)))
    if isinstance(exc, DependencyUnavailableError):
        return ToolError(encode_mcp_error("DependencyUnavailableError", str(exc)))
    if isinstance(exc, (ToolValidationError, ValidationError, ValueError, FileNotFoundError)):
        return ToolError(encode_mcp_error("ToolValidationError", str(exc)))
    if isinstance(exc, MCPToolError):
        return ToolError(encode_mcp_error(exc.code, str(exc)))
    return ToolError(encode_mcp_error("DependencyUnavailableError", f"{type(exc).__name__}: {exc}"))


def _map_exception_to_prompt_error(exc: Exception) -> PromptError:
    """Convert any prompt rendering exception to a sanitized, typed FastMCP PromptError."""
    if isinstance(exc, PromptError):
        raw_msg = str(exc).strip()
        if raw_msg.startswith("[") and "]" in raw_msg:
            return exc
        cause = exc.__cause__ or exc.__context__
        if isinstance(cause, Exception) and cause is not exc:
            return _map_exception_to_prompt_error(cause)
        return PromptError(encode_mcp_error("ToolValidationError", raw_msg))
    if isinstance(exc, FileNotFoundError):
        return PromptError(encode_mcp_error("FileNotFoundError", str(exc)))
    if isinstance(exc, (ToolValidationError, ValidationError, ValueError)):
        return PromptError(encode_mcp_error("ToolValidationError", str(exc)))
    return PromptError(encode_mcp_error("DependencyUnavailableError", f"{type(exc).__name__}: {exc}"))


def _map_exception_to_resource_error(exc: Exception) -> ResourceError:
    """Convert any resource read exception to a sanitized, typed FastMCP ResourceError."""
    if isinstance(exc, ResourceError):
        raw_msg = str(exc).strip()
        if raw_msg.startswith("[") and "]" in raw_msg:
            return exc
        cause = exc.__cause__ or exc.__context__
        if isinstance(cause, Exception) and cause is not exc:
            return _map_exception_to_resource_error(cause)
        return ResourceError(encode_mcp_error("MCPToolError", raw_msg))
    if isinstance(exc, ScopeAuthorizationError):
        return ResourceError(encode_mcp_error("ScopeAuthorizationError", str(exc)))
    if isinstance(exc, FileNotFoundError):
        return ResourceError(encode_mcp_error("FileNotFoundError", str(exc)))
    if isinstance(exc, (ToolValidationError, ValidationError, ValueError)):
        return ResourceError(encode_mcp_error("ToolValidationError", str(exc)))
    if isinstance(exc, MCPToolError):
        return ResourceError(encode_mcp_error(exc.code, str(exc)))
    return ResourceError(encode_mcp_error("DependencyUnavailableError", f"{type(exc).__name__}: {exc}"))


# ---------------------------------------------------------------------------
# FastMCP Middleware
# ---------------------------------------------------------------------------
class AuditMCPMiddleware(Middleware):
    """Audit and RBAC middleware attached to every FastMCP domain server."""

    def __init__(self, server_name: str) -> None:
        """Initialize the middleware with the logical MCP domain server name used in logs and spans."""
        super().__init__()
        self.server_name = server_name

    async def on_list_tools(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Filter listed MCP tools to only those whose required scopes are allowed for the caller role."""
        tools = await call_next(context)
        corr = _extract_correlation(context)
        role = corr["agent_role"] or None
        allowed_scopes = get_scopes_for_role(role)
        filtered = [t for t in tools if TOOL_SCOPES.get(getattr(t, "name", ""), frozenset()) <= allowed_scopes]
        log_fn = log.info if (role and role != "monitor_agent") else log.debug
        log_fn(
            "event=mcp_tools_list server=%s agent=%s framework=%s visible=%d total=%d request_id=%s trace_id=%s",
            self.server_name,
            role or "anonymous",
            corr["caller_framework"],
            len(filtered),
            len(tools),
            corr["request_id"],
            corr["trace_id"],
        )
        return filtered

    async def on_call_tool(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Authorize tool execution, trace the call, map exceptions to ToolError, and emit an audit log.

        Verifies role scopes before invoking ``call_next``; on scope denial records a ``denied`` metric
        and raises a sanitized ``ToolError``. Authorized calls run inside an observability span, map any
        raised exception to a typed ``ToolError``, and log duration and correlation fields.
        """
        tool_name = getattr(context.message, "name", "unknown")
        corr = _extract_correlation(context)
        role = corr["agent_role"] or None
        t0 = time.perf_counter()

        # Enforce least-privilege RBAC before invoking the underlying tool handler.
        try:
            authorize_role_for_tool(role, tool_name)
        except ScopeAuthorizationError as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            from integrations import observability

            observability.observe_protocol_call(protocol="mcp", target=tool_name, status="denied")
            log.warning(
                "event=mcp_tool_call server=%s tool=%s agent=%s framework=%s status=denied "
                "error_code=ScopeAuthorizationError duration_ms=%.1f invoice_id=%s request_id=%s trace_id=%s",
                self.server_name,
                tool_name,
                role or "anonymous",
                corr["caller_framework"],
                duration_ms,
                corr["invoice_id"],
                corr["request_id"],
                corr["trace_id"],
            )
            raise _map_exception_to_tool_error(exc) from None

        from a2a_servers.common.telemetry import A2ACorrelation, bind_correlation

        mcp_corr = A2ACorrelation(
            traceparent=corr["traceparent"],
            trace_id=corr["trace_id"],
            request_id=corr["request_id"],
            invoice_id="" if corr["invoice_id"] == "-" else corr["invoice_id"],
            thread_id="" if corr["thread_id"] == "-" else corr["thread_id"],
            caller_framework=corr["caller_framework"],
            caller_subject=role or "anonymous",
        )
        with (
            bind_correlation(mcp_corr),
            open_tool_span(
                server=self.server_name,
                tool=tool_name,
                agent_role=role or "anonymous",
                trace_id=corr["trace_id"],
                invoice_id=corr["invoice_id"],
                traceparent=corr["traceparent"] or None,
            ),
        ):
            try:
                result = await call_next(context)
            except Exception as exc:  # noqa: BLE001 - mapped to typed MCP ToolError
                duration_ms = (time.perf_counter() - t0) * 1000.0
                mapped = _map_exception_to_tool_error(exc)
                err_code = str(mapped).split("]", 1)[0].lstrip("[") if str(mapped).startswith("[") else "MCPToolError"
                log.warning(
                    "event=mcp_tool_call server=%s tool=%s agent=%s framework=%s status=error "
                    "error_code=%s duration_ms=%.1f invoice_id=%s request_id=%s trace_id=%s",
                    self.server_name,
                    tool_name,
                    role or "anonymous",
                    corr["caller_framework"],
                    err_code,
                    duration_ms,
                    corr["invoice_id"],
                    corr["request_id"],
                    corr["trace_id"],
                )
                raise mapped from None

        duration_ms = (time.perf_counter() - t0) * 1000.0
        # Suppress routine empty-folder polling spam from FolderMonitor every 3s
        quiet_poll = (
            tool_name == "doc.scan_incoming"
            and isinstance(getattr(result, "structured_content", None), dict)
            and not result.structured_content.get("stable_files")
        )
        log_fn = log.debug if quiet_poll else log.info
        log_fn(
            "event=mcp_tool_call server=%s tool=%s agent=%s framework=%s status=ok "
            "duration_ms=%.1f invoice_id=%s request_id=%s trace_id=%s",
            self.server_name,
            tool_name,
            role or "anonymous",
            corr["caller_framework"],
            duration_ms,
            corr["invoice_id"],
            corr["request_id"],
            corr["trace_id"],
        )
        return result

    async def on_list_prompts(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Forward prompt discovery requests and emit a structured audit log with caller metadata."""
        prompts = await call_next(context)
        corr = _extract_correlation(context)
        role = corr["agent_role"] or None
        log_fn = log.info if (role and role != "monitor_agent") else log.debug
        log_fn(
            "event=mcp_prompts_list server=%s agent=%s framework=%s count=%d request_id=%s trace_id=%s",
            self.server_name,
            role or "anonymous",
            corr["caller_framework"],
            len(prompts),
            corr["request_id"],
            corr["trace_id"],
        )
        return prompts

    async def on_get_prompt(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Forward prompt rendering requests, map failures to typed PromptError, and log latency."""
        prompt_name = getattr(context.message, "name", "unknown")
        corr = _extract_correlation(context)
        role = corr["agent_role"] or None
        t0 = time.perf_counter()
        try:
            result = await call_next(context)
        except Exception as exc:  # noqa: BLE001 - mapped to typed PromptError
            duration_ms = (time.perf_counter() - t0) * 1000.0
            mapped = _map_exception_to_prompt_error(exc)
            err_code = str(mapped).split("]", 1)[0].lstrip("[") if str(mapped).startswith("[") else "PromptError"
            log.warning(
                "event=mcp_prompt_get server=%s prompt=%s agent=%s framework=%s status=error "
                "error_code=%s duration_ms=%.1f invoice_id=%s request_id=%s trace_id=%s",
                self.server_name,
                prompt_name,
                role or "anonymous",
                corr["caller_framework"],
                err_code,
                duration_ms,
                corr["invoice_id"],
                corr["request_id"],
                corr["trace_id"],
            )
            raise mapped from None

        duration_ms = (time.perf_counter() - t0) * 1000.0
        log.info(
            "event=mcp_prompt_get server=%s prompt=%s agent=%s framework=%s status=ok "
            "duration_ms=%.1f invoice_id=%s request_id=%s trace_id=%s",
            self.server_name,
            prompt_name,
            role or "anonymous",
            corr["caller_framework"],
            duration_ms,
            corr["invoice_id"],
            corr["request_id"],
            corr["trace_id"],
        )
        return result

    async def on_list_resources(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Filter listed static MCP resources to only those permitted for the caller role."""
        resources = await call_next(context)
        corr = _extract_correlation(context)
        role = corr["agent_role"] or None
        allowed_scopes = get_scopes_for_role(role)
        filtered = [
            r for r in resources if required_scopes_for_resource(str(getattr(r, "uri", "")))[1] <= allowed_scopes
        ]
        log_fn = log.info if (role and role != "monitor_agent") else log.debug
        log_fn(
            "event=mcp_resources_list server=%s agent=%s framework=%s visible=%d total=%d request_id=%s trace_id=%s",
            self.server_name,
            role or "anonymous",
            corr["caller_framework"],
            len(filtered),
            len(resources),
            corr["request_id"],
            corr["trace_id"],
        )
        return filtered

    async def on_list_resource_templates(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Filter listed MCP resource templates to only those permitted for the caller role."""
        templates = await call_next(context)
        corr = _extract_correlation(context)
        role = corr["agent_role"] or None
        allowed_scopes = get_scopes_for_role(role)
        filtered = [
            t
            for t in templates
            if required_scopes_for_resource(str(getattr(t, "uri_template", None) or getattr(t, "uriTemplate", "")))[1]
            <= allowed_scopes
        ]
        log_fn = log.info if (role and role != "monitor_agent") else log.debug
        log_fn(
            "event=mcp_resource_templates_list server=%s agent=%s framework=%s visible=%d total=%d request_id=%s trace_id=%s",
            self.server_name,
            role or "anonymous",
            corr["caller_framework"],
            len(filtered),
            len(templates),
            corr["request_id"],
            corr["trace_id"],
        )
        return filtered

    async def on_read_resource(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Authorize resource reads by caller role, map errors to typed ResourceError, and emit audit logs."""
        uri = str(getattr(context.message, "uri", "") or "")
        corr = _extract_correlation(context)
        role = corr["agent_role"] or None
        t0 = time.perf_counter()

        try:
            label = authorize_role_for_resource(role, uri)
        except ScopeAuthorizationError as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            from integrations import observability

            label_denied, _ = required_scopes_for_resource(uri)
            observability.observe_protocol_call(protocol="mcp", target=f"resource:{label_denied}", status="denied")
            log.warning(
                "event=mcp_resource_read server=%s uri=%s agent=%s framework=%s status=denied "
                "error_code=ScopeAuthorizationError duration_ms=%.1f invoice_id=%s request_id=%s trace_id=%s",
                self.server_name,
                uri,
                role or "anonymous",
                corr["caller_framework"],
                duration_ms,
                corr["invoice_id"],
                corr["request_id"],
                corr["trace_id"],
            )
            raise _map_exception_to_resource_error(exc) from None

        from integrations import observability

        try:
            result = await call_next(context)
        except Exception as exc:  # noqa: BLE001 - mapped to typed ResourceError
            duration_ms = (time.perf_counter() - t0) * 1000.0
            mapped = _map_exception_to_resource_error(exc)
            err_code = str(mapped).split("]", 1)[0].lstrip("[") if str(mapped).startswith("[") else "ResourceError"
            observability.observe_protocol_call(protocol="mcp", target=f"resource:{label}", status="error")
            log.warning(
                "event=mcp_resource_read server=%s uri=%s agent=%s framework=%s status=error "
                "error_code=%s duration_ms=%.1f invoice_id=%s request_id=%s trace_id=%s",
                self.server_name,
                uri,
                role or "anonymous",
                corr["caller_framework"],
                err_code,
                duration_ms,
                corr["invoice_id"],
                corr["request_id"],
                corr["trace_id"],
            )
            raise mapped from None

        duration_ms = (time.perf_counter() - t0) * 1000.0
        observability.observe_protocol_call(protocol="mcp", target=f"resource:{label}", status="ok")
        log.info(
            "event=mcp_resource_read server=%s uri=%s agent=%s framework=%s status=ok "
            "duration_ms=%.1f invoice_id=%s request_id=%s trace_id=%s",
            self.server_name,
            uri,
            role or "anonymous",
            corr["caller_framework"],
            duration_ms,
            corr["invoice_id"],
            corr["request_id"],
            corr["trace_id"],
        )
        return result
