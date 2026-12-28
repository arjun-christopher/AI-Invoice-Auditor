"""Shared FastMCP middleware, role-scope authorization, and strict Pydantic v2 DTOs."""
from __future__ import annotations

from mcp_servers.common.middleware import (
    ROLE_SCOPES,
    TOOL_SCOPES,
    AuditMCPMiddleware,
    authorize_role_for_tool,
    get_allowed_tools_for_role,
)
from mcp_servers.common.schemas import (
    DependencyUnavailableError,
    DuplicateInvoiceMCPError,
    ExtractionMCPError,
    MCPToolError,
    ScopeAuthorizationError,
    ToolValidationError,
    decode_mcp_error,
    encode_mcp_error,
    ensure_confined_path,
)

__all__ = [
    "AuditMCPMiddleware",
    "DependencyUnavailableError",
    "DuplicateInvoiceMCPError",
    "ExtractionMCPError",
    "MCPToolError",
    "ROLE_SCOPES",
    "ScopeAuthorizationError",
    "TOOL_SCOPES",
    "ToolValidationError",
    "authorize_role_for_tool",
    "decode_mcp_error",
    "encode_mcp_error",
    "ensure_confined_path",
    "get_allowed_tools_for_role",
]
