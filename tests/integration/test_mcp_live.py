"""Live integration tests for the FastMCP Tool Plane mounted inside the running
``agent`` container over Streamable HTTP (``/mcp/v1/{document,validation,rag}``).

Covers:
  1. ``GET /health`` reports ``dependencies.mcp == True`` and ``status == "ok"``.
  2. Live Streamable HTTP dynamic discovery (``tools/list``) across all 3 mounted
     endpoints with server-side ``X-Agent-Role`` least-privilege enforcement.
  3. Live tool invocations over Streamable HTTP:
       * ``val.lookup_erp_records`` against live ``mock-erp`` container (HTTP boundary)
       * ``rag.get_index_stats`` against live ``qdrant`` container
       * ``rag.generate_and_run_sql`` safe ``SELECT`` + ``UnsafeSQLError`` guard
  4. Live MCP Resources (``audit://config/rules``, ``audit://config/pipeline``) and
     MCP Prompts (``persona://rag_auditor``, ``template://rag_answer``).
  5. External client smoke verification (simulating Google ADK ``MCPToolset``
     connecting over Streamable HTTP with ``X-Caller-Framework: google-adk`` and
     W3C ``traceparent``).

Grouped log output: tests/integration/test_mcp_live.log
"""
from __future__ import annotations

import asyncio
import json
import logging
import os

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from tests.integration._live_env import port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_mcp_live")

AGENT_URL = os.environ.get("TEST_AGENT_URL", "http://127.0.0.1:8000")
DOC_URL = f"{AGENT_URL}/mcp/v1/document"
VAL_URL = f"{AGENT_URL}/mcp/v1/validation"
RAG_URL = f"{AGENT_URL}/mcp/v1/rag"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture live MCP integration test logs into a module-level log file."""
    with capture_logs_to(__file__, logger_names=("test_mcp_live",)) as path:
        log.info("=== START: Live FastMCP Streamable HTTP Integration Tests ===")
        yield path
        log.info("=== END: Live FastMCP Streamable HTTP Integration Tests ===")


def _require_live_agent() -> None:
    """Skip the current test if the live agent container is not listening on port 8000."""
    if not port_open("127.0.0.1", 8000):
        pytest.skip("Agent container is not listening on 127.0.0.1:8000")


def test_live_agent_health_reports_mcp_ready():
    """Verify GET /health reports ok status with MCP and all backing dependencies ready."""
    _require_live_agent()
    log.info("--- [1/5] GET /health reports mcp=true alongside postgres/qdrant/redis/mock_erp ---")
    r = httpx.get(f"{AGENT_URL}/health", timeout=5.0)
    assert r.status_code == 200, r.text
    body = r.json()
    log.info("  /health response=%s", body)
    assert body["status"] == "ok"
    assert body["dependencies"].get("mcp") is True
    assert body["dependencies"].get("postgres") is True
    assert body["dependencies"].get("qdrant") is True
    assert body["dependencies"].get("redis") is True
    assert body["dependencies"].get("mock_erp") is True
    log.info("PASS [1/5]: Live /health confirms all dependencies + MCP ready")


def test_live_streamable_http_role_scoped_discovery_and_denial():
    """Verify X-Agent-Role scoping on tools/list and ScopeAuthorizationError on writes.

    Tests extractor_agent, business_validation_agent, and rag_agent over Streamable
    HTTP against the document, validation, and RAG MCP mounts.
    """
    _require_live_agent()
    log.info("--- [2/5] Live Streamable HTTP tools/list discovery & X-Agent-Role denial ---")

    async def _run():
        # Extractor agent: only doc:read tools on mcp-document, zero on mcp-validation
        async with Client(StreamableHttpTransport(DOC_URL, headers={"X-Agent-Role": "extractor_agent"})) as c:
            ext_tools = sorted(t.name for t in await c.list_tools())
            assert set(ext_tools) == {
                "doc.scan_incoming",
                "doc.attach_email_metadata",
                "doc.extract_invoice_text",
                "doc.detect_language",
            }
            with pytest.raises(ToolError, match="ScopeAuthorizationError"):
                await c.call_tool("doc.archive_file", {"file_path": "/data/incoming/x.pdf", "target": "processed"})

        # Business validation agent: only ERP validation tools
        async with Client(StreamableHttpTransport(VAL_URL, headers={"X-Agent-Role": "business_validation_agent"})) as c:
            bv_tools = sorted(t.name for t in await c.list_tools())
            assert set(bv_tools) == {"val.lookup_erp_records", "val.validate_against_erp"}

        # RAG agent: read-only RAG/SQL/cache tools, zero write tools
        async with Client(StreamableHttpTransport(RAG_URL, headers={"X-Agent-Role": "rag_agent"})) as c:
            rag_tools = sorted(t.name for t in await c.list_tools())
            assert "rag.index_invoice" not in rag_tools
            assert {"rag.retrieve_chunks", "rag.rerank_and_augment", "rag.synthesize_answer", "rag.evaluate_and_rewrite"} <= set(rag_tools)

    asyncio.run(_run())
    log.info("PASS [2/5]: Live server-side X-Agent-Role scoping and denial verified over Streamable HTTP")


def test_live_streamable_http_erp_qdrant_and_sql_guard_tools():
    """Verify live MCP tool execution against mock-erp, Qdrant, and the SQL guard.

    Calls val.lookup_erp_records, rag.get_index_stats, and rag.generate_and_run_sql
    with both an allowed audit view SELECT and a forbidden erp.* SELECT.
    """
    _require_live_agent()
    log.info("--- [3/5] Live tool calls: val.lookup_erp_records, rag.get_index_stats, rag.generate_and_run_sql ---")

    async def _run():
        # 1. ERP lookup over mock-erp HTTP boundary
        async with Client(StreamableHttpTransport(VAL_URL, headers={"X-Agent-Role": "business_validation_agent"})) as c:
            erp_res = await c.call_tool(
                "val.lookup_erp_records",
                {"po_number": "PO-1001", "sku_codes": ["SKU-001"]},
            )
            data = erp_res.structured_content
            assert isinstance(data, dict) and data.get("po") is not None
            assert data["po"]["po_number"] == "PO-1001"
            log.info("  live ERP lookup po=%s vendor=%s", data["po"]["po_number"], (data.get("vendor") or {}).get("vendor_id"))

        # 2. Qdrant index stats & read-only SQL + UnsafeSQLError
        async with Client(StreamableHttpTransport(RAG_URL, headers={"X-Agent-Role": "rag_agent"})) as c:
            stats = (await c.call_tool("rag.get_index_stats", {})).structured_content
            assert stats["collection"] and isinstance(stats["points"], int)
            log.info("  live Qdrant stats=%s", stats)

            sql_ok = (await c.call_tool(
                "rag.generate_and_run_sql",
                {"sql": "SELECT count(*) AS total FROM audit.v_invoice_summary", "mode": "execute"},
            )).structured_content
            assert isinstance(sql_ok["rows"], list) and len(sql_ok["rows"]) == 1
            log.info("  live read-only SQL rows=%s", sql_ok["rows"])

            with pytest.raises(ToolError, match="UnsafeSQLError"):
                await c.call_tool(
                    "rag.generate_and_run_sql",
                    {"sql": "SELECT * FROM erp.vendors", "mode": "execute"},
                )

    asyncio.run(_run())
    log.info("PASS [3/5]: Live ERP, Qdrant, and 2-layer SQL guard MCP tool calls verified")


def test_live_mcp_resources_and_prompts():
    """Verify live MCP resources and prompt rendering across all three MCP mounts.

    Reads audit://config/{rules,pipeline} and renders domain prompt templates on the
    validation, document, and RAG MCP servers.
    """
    _require_live_agent()
    log.info("--- [4/5] Live MCP Resources (audit://config/*) and Dynamic Domain Prompts across all 3 servers ---")

    async def _run():
        async with Client(StreamableHttpTransport(VAL_URL, headers={"X-Agent-Role": "adk_validation_agent"})) as c:
            rules = json.loads((await c.read_resource("audit://config/rules"))[0].text)
            pipe = json.loads((await c.read_resource("audit://config/pipeline"))[0].text)
            assert "accepted_currencies" in rules and "rag" in pipe
            val_prompts = {p.name for p in await c.list_prompts()}
            assert {"persona://business_validator", "template://report_summary"} <= val_prompts
            rendered_rep = await c.get_prompt(
                "template://report_summary",
                arguments={
                    "invoice_no": "RE-2025-004",
                    "vendor_name": "HafenLogistik GmbH",
                    "recommendation": "approve",
                    "reasons": "all checks passed",
                    "discrepancies": "[]",
                },
            )
            rep_text = rendered_rep.messages[0].content.text
            assert "RE-2025-004" in rep_text and "HafenLogistik GmbH" in rep_text

        async with Client(StreamableHttpTransport(DOC_URL, headers={"X-Agent-Role": "extractor_agent"})) as c:
            doc_prompts = {p.name for p in await c.list_prompts()}
            assert {"persona://translator", "template://translation"} <= doc_prompts
            tr_prompt = await c.get_prompt(
                "template://translation",
                arguments={"source_language": "German", "text": "Rechnung RE-2025-004"},
            )
            assert "German" in tr_prompt.messages[0].content.text and "Rechnung RE-2025-004" in tr_prompt.messages[0].content.text

        async with Client(StreamableHttpTransport(RAG_URL, headers={"X-Agent-Role": "rag_agent"})) as c:
            rag_prompts = {p.name for p in await c.list_prompts()}
            assert {"persona://rag_auditor", "template://rag_answer", "template://sql_generation"} <= rag_prompts
            p = await c.get_prompt("persona://rag_auditor")
            assert "You are" in p.messages[0].content.text
            rag_rendered = await c.get_prompt(
                "template://rag_answer",
                arguments={
                    "context": "[1] Invoice RE-2025-004 approved.",
                    "question": "Why was it approved?",
                    "chat_context": "User: Tell me about RE-2025-004",
                },
            )
            rag_text = rag_rendered.messages[0].content.text
            assert "Invoice RE-2025-004 approved." in rag_text and "Recent conversation reference" in rag_text

    asyncio.run(_run())
    log.info("PASS [4/5]: Live MCP Resources and dynamic context Prompts verified across all 3 servers")


def test_live_external_client_a2a_contract_smoke():
    """Verify an external ADK-style MCP client can discover and call rag.contextualize_and_route."""
    _require_live_agent()
    log.info("--- [5/5] External client smoke (simulating Google ADK MCPToolset over Streamable HTTP) ---")

    headers = {
        "X-Agent-Role": "adk_rag_agent",
        "X-Caller-Framework": "google-adk",
        "X-Request-ID": "adk-smoke-001",
        "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    }

    async def _run():
        async with Client(StreamableHttpTransport(RAG_URL, headers=headers)) as c:
            tools = await c.list_tools()
            tool_map = {t.name: t for t in tools}
            assert "rag.contextualize_and_route" in tool_map
            assert tool_map["rag.contextualize_and_route"].input_schema is not None

            res = await c.call_tool(
                "rag.contextualize_and_route",
                {"question": "hello"},
            )
            out = res.structured_content
            assert out["route"] == "assistant" and out["default_reply"]

    asyncio.run(_run())
    log.info("PASS [5/5]: External ADK-style Streamable HTTP discovery + typed tool invocation verified")
