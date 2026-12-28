"""FastMCP Tool Plane for AI Invoice Auditor.

Three domain-bounded, stateless FastMCP servers mounted as ASGI sub-apps inside
the existing ``agent`` FastAPI server (zero new Dockerfiles or images):
  * ``mcp-document``   -> ``/mcp/v1/document``
  * ``mcp-validation`` -> ``/mcp/v1/validation``
  * ``mcp-rag``        -> ``/mcp/v1/rag``
"""
from __future__ import annotations
