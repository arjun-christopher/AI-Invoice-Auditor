"""Google ADK specialist agents (Validation & RAG) powered by AWS Bedrock/Ollama
via ``integrations/llm.py`` and FastMCP Streamable HTTP via ADK ``McpToolset``."""
from __future__ import annotations

from a2a_servers.adk.mcp_bridge import (
    ADK_RAG_ALLOWED_TOOLS,
    ADK_VALIDATION_ALLOWED_TOOLS,
    build_adk_mcp_toolset,
    fetch_mcp_persona,
    invoke_adk_mcp_tool,
    make_mcp_instruction_provider,
)
from a2a_servers.adk.model_adapter import BedrockRouterLiteLLMClient, make_adk_model, resolve_tier_model

__all__ = [
    "ADK_RAG_ALLOWED_TOOLS",
    "ADK_VALIDATION_ALLOWED_TOOLS",
    "BedrockRouterLiteLLMClient",
    "build_adk_mcp_toolset",
    "fetch_mcp_persona",
    "invoke_adk_mcp_tool",
    "make_adk_model",
    "make_mcp_instruction_provider",
    "resolve_tier_model",
]
