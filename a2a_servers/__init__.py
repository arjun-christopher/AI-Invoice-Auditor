"""Agent-to-Agent (A2A) Protocol v1.0+ gateway and hybrid multi-framework agents.

Architecture:
  * ``lg-invoice-auditor``   (/a2a/v1/orchestrator) — LangGraph stateful orchestrator & HITL engine
  * ``adk-validation-agent`` (/a2a/v1/validation)   — Google ADK validation & report synthesis specialist
  * ``adk-rag-agent``        (/a2a/v1/rag)          — Google ADK RAG & guarded SQL intelligence specialist

All three agents expose A2A v1.0+ (with v0.3 JSON-RPC compatibility), SSE streaming
(``capabilities.streaming = true``), canonical & legacy discovery paths
(``/.well-known/agent-card.json`` + ``/.well-known/agent.json``), and share the
durable PostgreSQL task store (``agent.a2a_*``) and FastMCP Streamable HTTP tool plane.
"""
from __future__ import annotations

A2A_PROTOCOL_VERSION = "1.0"
A2A_AGENT_VERSION = "2.3.1"

__all__ = ["A2A_PROTOCOL_VERSION", "A2A_AGENT_VERSION"]
