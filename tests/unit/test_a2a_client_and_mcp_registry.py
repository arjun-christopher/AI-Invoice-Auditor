"""Dedicated Unit Tests for A2A Client Facade, FastMCP Client Registry & All 29 MCP Tools
(integrations/a2a_client.py, integrations/mcp_client.py, mcp_servers/*_server.py).

Tests each feature independently with detailed logging:
  1. a2a_client.agent_url() & clear_card_cache(): canonical endpoint resolution.
  2. a2a_client._CircuitBreaker: full 3-state machine (CLOSED -> OPEN -> HALF-OPEN
     single-probe enforcement -> CLOSED on recovery).
  3. a2a_client.adiscover_agent_card(): v1.0 (/.well-known/agent-card.json) -> legacy
     v0.3 (/.well-known/agent.json) fallback and TTL cache reuse.
  4. a2a_client.validate_invoice_via_a2a(): SSE typed domain error preservation
     (ErpUnavailableError never masked as transport error).
  5. mcp_client.register_local_handler() & async acall_tool/aget_prompt: local handler
     registration, role authorization, and prompt fallback when MCP_ENABLED=False.
  6. Exhaustive 29-tool FastMCP sweep across least-privilege specialist roles: verifies
     all 12 mcp-document, 7 mcp-validation, and 10 mcp-rag tools have descriptions, valid
     JSON Schema input objects, TOOL_SCOPES entries, and rogue roles discover 0 tools.

Grouped log output: tests/unit/test_a2a_client_and_mcp_registry.log
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from a2a_servers.common import errors as a2a_errors
from config.config import get_settings
from integrations import a2a_client, mcp_client
from integrations.erp_client import ErpUnavailableError
from mcp_servers.common.middleware import ROLE_SCOPES, TOOL_SCOPES, authorize_role_for_tool
from mcp_servers.common.schemas import ScopeAuthorizationError
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_a2a_client_and_mcp_registry")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture A2A client and MCP registry test logs into the module log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_a2a_client_and_mcp_registry", "a2a.client"),
    ) as path:
        log.info("=== START: A2A Client, MCP Registry & 29-Tool Sweep Unit Tests ===")
        yield path
        log.info("=== END: A2A Client, MCP Registry & 29-Tool Sweep Unit Tests ===")


def test_a2a_client_agent_urls_and_cache_clear():
    """Verify `a2a_client.agent_url` resolves canonical paths and clears card cache cleanly.

    Checks that `orchestrator`, `validation`, and `rag` resolve to `/a2a/v1/<agent>` URLs
    and confirms `clear_card_cache()` executes without error.
    """
    log.info("--- [1/6] a2a_client.agent_url() resolution & clear_card_cache() ---")
    for key in ("orchestrator", "validation", "rag"):
        u = a2a_client.agent_url(key)  # type: ignore[arg-type]
        log.info("  %-13s -> %s", key, u)
        assert u.endswith(f"/a2a/v1/{key}")
    a2a_client.clear_card_cache()
    log.info("PASS [1/6]: Canonical A2A agent URLs and card cache reset verified")


def test_a2a_client_circuit_breaker_three_state_machine():
    """Verify `_CircuitBreaker` transitions across CLOSED, OPEN, HALF-OPEN, and CLOSED.

    Uses a threshold of 2 failures and a 50ms cooldown to assert: (1) a single failure
    keeps the circuit closed, (2) the second failure trips OPEN and rejects calls,
    (3) after cooldown HALF-OPEN permits one probe while rejecting concurrent callers, and
    (4) recording probe success closes the circuit again.
    """
    log.info("--- [2/6] _CircuitBreaker 3-state transitions (CLOSED -> OPEN -> HALF-OPEN -> CLOSED) ---")
    cb = a2a_client._CircuitBreaker(failure_threshold=2, cooldown_seconds=0.05)
    target = "http://agent:8000/a2a/v1/rag"

    # CLOSED allows traffic; 1st failure stays CLOSED
    cb.check_allowed(target)
    cb.record_failure(target)
    cb.check_allowed(target)

    # 2nd failure trips OPEN -> rejects immediately
    cb.record_failure(target)
    with pytest.raises(a2a_errors.A2ATransportError, match="circuit breaker open"):
        cb.check_allowed(target)

    # After cooldown -> HALF-OPEN permits exactly 1 probe, blocks concurrent 2nd call
    time.sleep(0.06)
    cb.check_allowed(target)
    with pytest.raises(a2a_errors.A2ATransportError, match="half-open probe in progress"):
        cb.check_allowed(target)

    # Successful probe closes circuit again
    cb.record_success(target)
    cb.check_allowed(target)
    log.info("PASS [2/6]: 3-state circuit breaker lifecycle verified cleanly")


def test_a2a_client_discover_agent_card_fallback_and_caching(monkeypatch: pytest.MonkeyPatch):
    """Verify `adiscover_agent_card` falls back from v1.0 to v0.3 URL and caches the card.

    Monkeypatches `httpx.AsyncClient` to return 404 for `/.well-known/agent-card.json` and
    200 for `/.well-known/agent.json`, then confirms a second call reuses the TTL cache
    with zero additional HTTP GET requests.
    """
    log.info("--- [3/6] adiscover_agent_card() v1.0 -> v0.3 legacy fallback & TTL cache ---")
    a2a_client.clear_card_cache()
    requested: list[str] = []

    class _MockAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, target_url: str, headers=None):
            requested.append(target_url)
            if target_url.endswith("/.well-known/agent-card.json"):
                return httpx.Response(404, json={"detail": "not found"})
            return httpx.Response(200, json={"name": "adk-rag-agent", "version": "1.0.0"})

    monkeypatch.setattr(httpx, "AsyncClient", _MockAsyncClient)
    card = asyncio.run(a2a_client.adiscover_agent_card("rag"))
    assert card["name"] == "adk-rag-agent"
    assert any(u.endswith("/.well-known/agent-card.json") for u in requested)
    assert any(u.endswith("/.well-known/agent.json") for u in requested)

    # Second call served strictly from TTL cache (0 new HTTP GETs)
    count_after_first = len(requested)
    cached = asyncio.run(a2a_client.adiscover_agent_card("rag"))
    assert cached["name"] == "adk-rag-agent" and len(requested) == count_after_first
    a2a_client.clear_card_cache()
    log.info("PASS [3/6]: Discovery fallback (%d requests) & cache hit verified", count_after_first)


def test_a2a_client_validate_invoice_preserves_erp_unavailable_error(monkeypatch: pytest.MonkeyPatch):
    """Verify `validate_invoice_via_a2a` propagates `ErpUnavailableError` unmodified.

    Patches `aiter_stream_message` with an async generator that raises
    `ErpUnavailableError` and asserts the exception crosses the facade without being
    wrapped as a generic transport error.
    """
    log.info("--- [4/6] validate_invoice_via_a2a() preserves typed ErpUnavailableError over SSE ---")

    async def _raise_erp_stream(*a, **kw):
        raise ErpUnavailableError("ERP 503 via A2A")
        yield  # pragma: no cover

    monkeypatch.setattr(a2a_client, "aiter_stream_message", _raise_erp_stream)
    with pytest.raises(ErpUnavailableError, match="ERP 503"):
        a2a_client.validate_invoice_via_a2a(
            invoice_id="11111111-1111-1111-1111-111111111111",
            extracted={"header": {}, "line_items": []},
            english_text="Invoice RE-2025-004",
        )
    log.info("PASS [4/6]: ErpUnavailableError propagated untouched across A2A client boundary")


def test_mcp_client_local_handler_registry_and_async_apis(monkeypatch: pytest.MonkeyPatch):
    """Verify local MCP handler registration, async RBAC checks, and prompt fallback.

    Disables remote MCP (`MCP_ENABLED=False`), registers a temporary handler for
    `val.check_invoice_data`, verifies authorized `acall_tool` execution, asserts
    `ScopeAuthorizationError` for an unauthorized role, checks `aget_prompt` fallback, and
    restores `_LOCAL_HANDLERS` in a `finally` block.
    """
    log.info("--- [5/6] mcp_client.register_local_handler(), acall_tool() & aget_prompt() ---")
    s = get_settings()
    monkeypatch.setattr(s, "MCP_ENABLED", False)

    orig_handlers = dict(mcp_client._LOCAL_HANDLERS)
    try:
        mcp_client.register_local_handler("val.check_invoice_data", lambda *, v: {"echo": v})
        res = asyncio.run(
            mcp_client.acall_tool("validation", "val.check_invoice_data", {"v": 42}, agent_role="adk_validation_agent")
        )
        assert res == {"echo": 42}

        # Unauthorized role rejected even on local handler path
        with pytest.raises(ScopeAuthorizationError):
            asyncio.run(
                mcp_client.acall_tool("validation", "val.check_invoice_data", {"v": 42}, agent_role="unauthorized_role")
            )

        p_txt = asyncio.run(
            mcp_client.aget_prompt("validation", "persona://data_validator", agent_role="adk_validation_agent")
        )
        assert len(p_txt) > 40
    finally:
        mcp_client._LOCAL_HANDLERS.clear()
        mcp_client._LOCAL_HANDLERS.update(orig_handlers)
    log.info("PASS [5/6]: Local handler registry, async RBAC, and prompt fallback verified")


def test_all_29_mcp_tools_schema_descriptions_and_least_privilege_sweep():
    """Sweep all 29 FastMCP tools across document, validation, and RAG servers for RBAC/schema.

    Connects over Streamable HTTP with each specialist `X-Agent-Role` header to confirm
    exact tool counts (12 document, 7 validation, 10 RAG), non-empty descriptions, object
    JSON input schemas, `TOOL_SCOPES`/`ROLE_SCOPES` coverage, and zero tools for a rogue role.
    """
    log.info("--- [6/6] Exhaustive sweep of all 29 FastMCP tools across least-privilege specialist roles ---")
    s = get_settings()
    domain_roles = [
        ("document", s.MCP_DOCUMENT_URL, ("monitor_agent", "translation_agent", "parsing_agent", "ingestion_agent")),
        ("validation", s.MCP_VALIDATION_URL, ("adk_validation_agent", "reporting_agent", "hitl_agent")),
        ("rag", s.MCP_RAG_URL, ("adk_rag_agent", "indexing_agent")),
    ]

    async def _sweep():
        discovered: dict[str, dict[str, Any]] = {}
        for domain, url, roles in domain_roles:
            seen: dict[str, Any] = {}
            for role in roles:
                async with Client(StreamableHttpTransport(url, headers={"X-Agent-Role": role})) as c:
                    for t in await c.list_tools():
                        seen[t.name] = t

            # Rogue unknown role MUST discover zero tools over Streamable HTTP
            async with Client(StreamableHttpTransport(url, headers={"X-Agent-Role": "unauthorized_rogue_role"})) as c:
                assert await c.list_tools() == []

            discovered[domain] = seen
            for name, t in seen.items():
                assert t.description and len(t.description.strip()) >= 10, f"Tool {name} missing description"
                schema = getattr(t, "input_schema", None) or t.inputSchema
                assert isinstance(schema, dict) and schema.get("type") == "object"
                assert name in TOOL_SCOPES and len(TOOL_SCOPES[name]) >= 1
                req_scopes = TOOL_SCOPES[name]
                assert any(req_scopes <= scopes for scopes in ROLE_SCOPES.values())
                with pytest.raises(ScopeAuthorizationError):
                    authorize_role_for_tool("unauthorized_rogue_role", name)
        return {k: len(v) for k, v in discovered.items()}

    counts = asyncio.run(_sweep())
    total = sum(counts.values())
    assert counts == {"document": 12, "validation": 7, "rag": 10} and total == 29
    log.info("PASS [6/6]: All %d FastMCP tools (%s) verified for schema, docs & least-privilege RBAC", total, counts)
