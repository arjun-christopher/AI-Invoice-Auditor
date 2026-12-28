"""Google ADK ``McpToolset`` least-privilege Streamable HTTP factory & dynamic MCP persona bridge
(see docs/features/a2a_protocol.md).

Enforces defense-in-depth tool filtering on top of FastMCP ``AuditMCPMiddleware``:
  * ``adk_validation_agent`` -> ``/mcp/v1/validation`` (read/validate/build ONLY; ZERO DB write tools)
  * ``adk_rag_agent``        -> ``/mcp/v1/rag``        (read/query/cache ONLY; ZERO Qdrant/audit writes)

Dynamically injects per-task correlation headers (``X-Agent-Role``, ``X-Caller-Framework: google-adk``,
``X-Request-ID``, ``X-Invoice-ID``, ``X-Thread-ID``, ``X-A2A-Task-ID``, ``traceparent``) via ADK
``header_provider``, and loads ADK personas from FastMCP ``prompts/get`` so LangGraph and Google ADK
share one single prompt/persona source of truth.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from google.adk.agents.invocation_context import InvocationContext
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.adk.tools.tool_context import ToolContext

from a2a_servers.common.telemetry import get_current_correlation
from config import prompts as prompts_mod
from config.config import get_settings
from integrations import mcp_client
from mcp_servers.common.middleware import authorize_role_for_tool
from mcp_servers.common.schemas import DependencyUnavailableError, MCPToolError

log = logging.getLogger("a2a.adk.mcp_bridge")

McpDomain = Literal["validation", "rag"]

# Defense-in-depth tool allowlists (explicitly EXCLUDE val.persist_report_and_invalidate,
# val.record_human_decision, and rag.index_invoice)
ADK_VALIDATION_ALLOWED_TOOLS: tuple[str, ...] = (
    "val.apply_human_corrections",
    "val.check_invoice_data",
    "val.lookup_erp_records",
    "val.validate_against_erp",
    "val.decide_and_build_report",
)

ADK_RAG_ALLOWED_TOOLS: tuple[str, ...] = (
    "rag.get_index_stats",
    "rag.cache_lookup",
    "rag.cache_store",
    "rag.contextualize_and_route",
    "rag.generate_and_run_sql",
    "rag.retrieve_chunks",
    "rag.rerank_and_augment",
    "rag.synthesize_answer",
    "rag.evaluate_and_rewrite",
)

DEFAULT_ROLE_BY_DOMAIN: dict[McpDomain, str] = {
    "validation": "adk_validation_agent",
    "rag": "adk_rag_agent",
}

DEFAULT_TOOLS_BY_DOMAIN: dict[McpDomain, tuple[str, ...]] = {
    "validation": ADK_VALIDATION_ALLOWED_TOOLS,
    "rag": ADK_RAG_ALLOWED_TOOLS,
}


def _mcp_url_for_domain(domain: McpDomain) -> str:
    """Return the configured FastMCP Streamable HTTP URL for the given domain."""
    s = get_settings()
    return s.MCP_VALIDATION_URL if domain == "validation" else s.MCP_RAG_URL


def _make_header_provider(agent_role: str) -> Callable[[ReadonlyContext], dict[str, str]]:
    """Build an ADK ``header_provider`` callback injecting dynamic per-task trace/correlation headers."""

    def _provide_headers(readonly_context: ReadonlyContext) -> dict[str, str]:  # noqa: ARG001
        corr = get_current_correlation()
        return corr.to_mcp_headers(agent_role=agent_role, caller_framework="google-adk")

    return _provide_headers


def build_adk_mcp_toolset(
    domain: McpDomain,
    *,
    agent_role: str | None = None,
    allowed_tools: list[str] | tuple[str, ...] | None = None,
    timeout: float | None = None,
    sse_read_timeout: float | None = None,
) -> McpToolset:
    """Create a least-privilege Google ADK ``McpToolset`` over Streamable HTTP."""
    s = get_settings()
    role = (agent_role or DEFAULT_ROLE_BY_DOMAIN[domain]).strip()
    tool_allowlist = list(allowed_tools if allowed_tools is not None else DEFAULT_TOOLS_BY_DOMAIN[domain])
    eff_timeout = float(timeout if timeout is not None else s.MCP_TIMEOUT_ERP_SECONDS)
    eff_sse_timeout = float(sse_read_timeout if sse_read_timeout is not None else s.MCP_TIMEOUT_LLM_SECONDS)

    base_headers = {
        "X-Agent-Role": role,
        "X-Caller-Framework": "google-adk",
    }
    params = StreamableHTTPConnectionParams(
        url=_mcp_url_for_domain(domain),
        headers=base_headers,
        timeout=eff_timeout,
        sse_read_timeout=eff_sse_timeout,
        terminate_on_close=True,
    )
    return McpToolset(
        connection_params=params,
        tool_filter=tool_allowlist,
        header_provider=_make_header_provider(role),
    )


def _unpack_adk_mcp_result(raw: Any, tool_name: str) -> dict[str, Any]:
    """Extract structured JSON dict from ADK ``McpTool.run_async()`` output and map typed MCP errors."""
    if isinstance(raw, dict):
        is_error = bool(raw.get("isError") or raw.get("is_error"))
        content = raw.get("content") or []
        text_chunks: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text") is not None:
                text_chunks.append(str(item["text"]))
        joined_text = "\n".join(text_chunks).strip()

        if is_error:
            mcp_client._raise_typed_error(RuntimeError(joined_text or f"MCP tool {tool_name} failed"))  # noqa: SLF001

        structured = raw.get("structuredContent") or raw.get("structured_content")
        if isinstance(structured, dict):
            return structured

        if joined_text:
            try:
                parsed = json.loads(joined_text)
                if isinstance(parsed, dict):
                    return parsed
                return {"result": parsed}
            except ValueError:
                return {"text": joined_text}
        return raw

    return mcp_client._extract_result_dict(raw)  # noqa: SLF001


async def invoke_adk_mcp_tool(
    toolset: McpToolset,
    tool_name: str,
    args: dict[str, Any],
    *,
    invocation_context: InvocationContext,
    domain: McpDomain,
    agent_role: str | None = None,
) -> dict[str, Any]:
    """Invoke a permitted FastMCP tool through Google ADK's ``McpToolset`` over Streamable HTTP.

    Enforces least-privilege role authorization before dispatch and maps typed MCP
    domain errors (``ErpUnavailableError``, ``UnsafeSQLError``, ``ScopeAuthorizationError``,
    ``ToolValidationError``) without masking them.
    """
    role = (agent_role or DEFAULT_ROLE_BY_DOMAIN[domain]).strip()
    authorize_role_for_tool(role, tool_name)

    s = get_settings()
    if not s.MCP_ENABLED:
        return mcp_client._invoke_local(tool_name, args, agent_role=role)  # noqa: SLF001

    readonly_ctx = ReadonlyContext(invocation_context)
    try:
        tools = await toolset.get_tools(readonly_context=readonly_ctx)
        target_tool = next((t for t in tools if t.name == tool_name), None)
        if target_tool is None:
            raise MCPToolError(
                f"tool {tool_name!r} not available in ADK McpToolset for role {role!r}",
                code="ScopeAuthorizationError",
            )
        tool_ctx = ToolContext(invocation_context)
        raw_res = await target_tool.run_async(args=dict(args), tool_context=tool_ctx)
        return _unpack_adk_mcp_result(raw_res, tool_name)
    except Exception as exc:
        # Never swallow or mask typed domain/authorization/validation errors
        from core_agents.rag_agents.sql_tool import UnsafeSQLError
        from integrations.erp_client import ErpUnavailableError
        from mcp_servers.common.schemas import ScopeAuthorizationError, ToolValidationError

        if isinstance(
            exc,
            (
                ErpUnavailableError,
                UnsafeSQLError,
                ScopeAuthorizationError,
                ToolValidationError,
                MCPToolError,
            ),
        ):
            raise
        if mcp_client._is_transient_transport_error(exc) and s.MCP_FALLBACK_LOCAL:  # noqa: SLF001
            log.warning(
                "event=adk_mcp_local_fallback domain=%s tool=%s role=%s reason=%s",
                domain, tool_name, role, type(exc).__name__,
            )
            return mcp_client._invoke_local(tool_name, args, agent_role=role)  # noqa: SLF001
        raise DependencyUnavailableError(
            f"ADK McpToolset call to {domain}/{tool_name} failed: {type(exc).__name__}: {exc}"
        ) from exc


async def fetch_mcp_persona(
    domain: McpDomain,
    persona_name: str,
    *,
    agent_role: str | None = None,
) -> str:
    """Dynamically fetch a persona system instruction from FastMCP ``prompts/get`` (Sec 4.2)."""
    role = (agent_role or DEFAULT_ROLE_BY_DOMAIN[domain]).strip()
    corr = get_current_correlation()
    s = get_settings()
    if s.MCP_ENABLED:
        try:
            from integrations import observability

            return await mcp_client.aget_prompt(
                domain,
                f"persona://{persona_name}",
                agent_role=role,
                context={
                    "request_id": corr.request_id,
                    "invoice_id": corr.invoice_id,
                    "thread_id": corr.thread_id,
                    "caller_framework": "google-adk",
                    "traceparent": observability.current_traceparent(fallback=corr.traceparent),
                },
            )
        except Exception as exc:  # noqa: BLE001
            if s.MCP_FALLBACK_LOCAL:
                log.warning(
                    "event=adk_persona_fallback domain=%s persona=%s reason=%s",
                    domain, persona_name, type(exc).__name__,
                )
                return prompts_mod.persona_local(persona_name)
            raise
    return prompts_mod.persona_local(persona_name)


def make_mcp_instruction_provider(
    domain: McpDomain,
    persona_name: str,
    *,
    agent_role: str | None = None,
) -> Callable[[ReadonlyContext], Awaitable[str]]:
    """Build a Google ADK async ``InstructionProvider`` backed by FastMCP ``persona://<name>``."""

    async def _provider(readonly_context: ReadonlyContext) -> str:  # noqa: ARG001
        return await fetch_mcp_persona(domain, persona_name, agent_role=agent_role)

    return _provider
