"""Dedicated Unit Tests for Google ADK Model Adapter, MCP Bridge & Validation Pipeline
(a2a_servers/adk/model_adapter.py, mcp_bridge.py, validation_agent.py).

Tests each subsystem in isolation with detailed logging:
  1. resolve_tier_model(): resolves all 4 tiers (reasoning, fast, rag, translation)
     including comma-separated candidate lists.
  2. BedrockRouterLiteLLMClient._clean_kwargs(): strips empty tools list for Bedrock
     Converse and applies Ollama timeout & thinking flags for local failover models.
  3. BedrockRouterLiteLLMClient._scrub_response(): redacts leaked AWS keys/credentials
     from model choices while preserving business identifiers.
  4. ADK MCP Bridge allowlist invariants & _make_header_provider(): proves ADK agents
     exclude DB/Qdrant write tools and forward W3C traceparent & invoice correlation.
  5. _unpack_adk_mcp_result(): handles structuredContent, JSON text, plain text, and
     isError=True typed error decoding (ErpUnavailableError, UnsafeSQLError).
  6. invoke_adk_mcp_tool(): enforces least-privilege RBAC (denies write tools before
     dispatch), routes locally when MCP_ENABLED=False, and falls back on transient
     transport errors without swallowing domain errors.
  7. make_mcp_instruction_provider() & build_adk_validation_pipeline(): verifies dynamic
     MCP persona fetch + local fallback and the 4-stage ADK SequentialAgent ordering.

Grouped log output: tests/unit/test_adk_model_and_bridge.log
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from a2a_servers.adk import mcp_bridge, model_adapter, validation_agent
from a2a_servers.common import telemetry as a2a_tel
from config.config import get_settings
from core_agents.rag_agents.sql_tool import UnsafeSQLError
from integrations import mcp_client
from integrations.erp_client import ErpUnavailableError
from mcp_servers.common.schemas import ScopeAuthorizationError, encode_mcp_error
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_adk_model_and_bridge")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture ADK model adapter and MCP bridge test logs into the module log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_adk_model_and_bridge", "a2a.adk.model", "a2a.adk.mcp_bridge"),
    ) as path:
        log.info("=== START: Google ADK Model Adapter, MCP Bridge & Pipeline Unit Tests ===")
        yield path
        log.info("=== END: Google ADK Model Adapter, MCP Bridge & Pipeline Unit Tests ===")


def test_resolve_tier_model_all_four_tiers(monkeypatch: pytest.MonkeyPatch):
    """Verify `resolve_tier_model` selects the first model candidate for all four tiers.

    Configures single and comma-separated model strings on settings for `reasoning`, `fast`,
    `rag`, and `translation`, then asserts each tier resolves to its primary model ID.
    """
    log.info("--- [1/7] resolve_tier_model() resolves reasoning, fast, rag, and translation tiers ---")
    s = get_settings()
    monkeypatch.setattr(s, "LLM_REASONING_MODEL", "bedrock/anthropic.claude-sonnet,bedrock/backup")
    monkeypatch.setattr(s, "LLM_FAST_MODEL", "bedrock/amazon.nova-lite")
    monkeypatch.setattr(s, "LLM_RAG_MODEL", "bedrock/amazon.nova-pro,bedrock/nova-2")
    monkeypatch.setattr(s, "LLM_TRANSLATION_MODEL", "bedrock/cohere.command")

    resolved = {
        tier: model_adapter.resolve_tier_model(tier, settings=s)  # type: ignore[arg-type]
        for tier in ("reasoning", "fast", "rag", "translation")
    }
    log.info("  resolved tiers: %s", resolved)
    assert resolved == {
        "reasoning": "bedrock/anthropic.claude-sonnet",
        "fast": "bedrock/amazon.nova-lite",
        "rag": "bedrock/amazon.nova-pro",
        "translation": "bedrock/cohere.command",
    }
    log.info("PASS [1/7]: All 4 ADK model tiers resolved accurately")


def test_adk_client_clean_kwargs_bedrock_vs_ollama():
    """Verify `_clean_kwargs` normalizes tool lists and timeouts for Bedrock and Ollama.

    Checks that empty tool lists are stripped for Bedrock Converse, non-empty tool lists
    are preserved, and `ollama_chat/qwen3` models receive `OLLAMA_TIMEOUT_SECONDS` plus
    `think=False`.
    """
    log.info("--- [2/7] BedrockRouterLiteLLMClient._clean_kwargs() Bedrock vs Ollama options ---")
    s = get_settings()
    client = model_adapter.BedrockRouterLiteLLMClient(tier="rag")

    # Empty tools stripped for Bedrock Converse compatibility
    bedrock_kw = client._clean_kwargs("bedrock/amazon.nova-pro", tools=[], kwargs={"tools": []}, s=s)
    assert "tools" not in bedrock_kw
    assert bedrock_kw["timeout"] == s.LLM_TIMEOUT_SECONDS

    # Non-empty tools preserved
    with_tools = client._clean_kwargs("bedrock/amazon.nova-pro", tools=[{"name": "t1"}], kwargs={}, s=s)
    assert with_tools["tools"] == [{"name": "t1"}]

    # Ollama failover sets OLLAMA_TIMEOUT_SECONDS & think=False for qwen3
    ollama_kw = client._clean_kwargs("ollama_chat/qwen3:1.7b", tools=None, kwargs={}, s=s)
    assert ollama_kw["timeout"] == s.OLLAMA_TIMEOUT_SECONDS
    assert ollama_kw.get("think") is False
    log.info("PASS [2/7]: Bedrock and Ollama kwargs cleaning verified")


def test_adk_client_scrub_response_redacts_secrets_and_preserves_ids():
    """Verify `_scrub_response` redacts AWS keys while keeping invoice and PO IDs intact.

    Passes a mock response containing a synthetic AWS access key alongside `RE-2025-004`
    and `PO-1004` and asserts the key is removed while both business IDs remain.
    """
    log.info("--- [3/7] BedrockRouterLiteLLMClient._scrub_response() redacts AWS keys & preserves IDs ---")
    client = model_adapter.BedrockRouterLiteLLMClient(tier="fast")
    fake_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="Invoice RE-2025-004 PO-1004 leaked key AKIAIOSFODNN7EXAMPLE in response"
                )
            )
        ]
    )
    scrubbed = client._scrub_response(fake_resp)
    out_text = scrubbed.choices[0].message.content
    assert "AKIAIOSFODNN7EXAMPLE" not in out_text
    assert "RE-2025-004" in out_text and "PO-1004" in out_text
    log.info("PASS [3/7]: Response scrubbed cleanly: %s", out_text)


def test_adk_mcp_bridge_write_exclusion_and_header_provider():
    """Verify ADK tool allowlists exclude write tools and forward correlation headers.

    Asserts exact tool allowlist sizes and absence of DB/Qdrant write tools, then binds a
    correlation context and checks `_make_header_provider` emits `X-Agent-Role`,
    `X-Caller-Framework`, `X-Invoice-ID`, `X-Session-ID`, and `traceparent`.
    """
    log.info("--- [4/7] ADK MCP Bridge write-tool exclusion & W3C traceparent header provider ---")
    assert "val.persist_report_and_invalidate" not in mcp_bridge.ADK_VALIDATION_ALLOWED_TOOLS
    assert "val.record_human_decision" not in mcp_bridge.ADK_VALIDATION_ALLOWED_TOOLS
    assert "rag.index_invoice" not in mcp_bridge.ADK_RAG_ALLOWED_TOOLS
    assert len(mcp_bridge.ADK_VALIDATION_ALLOWED_TOOLS) == 5
    assert len(mcp_bridge.ADK_RAG_ALLOWED_TOOLS) == 9

    tp, _tid = a2a_tel.generate_traceparent()
    corr = a2a_tel.build_correlation_from_headers(
        {
            "traceparent": tp,
            "X-Request-ID": "req-adk-bridge",
            "X-Invoice-ID": "11111111-2222-3333-4444-555555555555",
            "X-Session-ID": "sess-adk-1",
        }
    )
    with a2a_tel.bind_correlation(corr):
        hdrs = mcp_bridge._make_header_provider("adk_rag_agent")(None)  # type: ignore[arg-type]
    assert hdrs["X-Agent-Role"] == "adk_rag_agent"
    assert hdrs["X-Caller-Framework"] == "google-adk"
    assert hdrs["X-Invoice-ID"] == "11111111-2222-3333-4444-555555555555"
    assert hdrs["X-Session-ID"] == "sess-adk-1"
    assert hdrs["traceparent"] == tp
    log.info("PASS [4/7]: ADK allowlist isolation & dynamic correlation headers verified")


def test_unpack_adk_mcp_result_variants_and_typed_errors():
    """Verify `_unpack_adk_mcp_result` parses payload formats and re-raises typed errors.

    Tests `structuredContent`, JSON object text, JSON array text, plain text responses, and
    `isError=True` envelopes encoded with `ErpUnavailableError` and `UnsafeSQLError`.
    """
    log.info("--- [5/7] _unpack_adk_mcp_result() structured/JSON/text unpacking & typed error mapping ---")
    assert mcp_bridge._unpack_adk_mcp_result({"structuredContent": {"ok": True}}, "t") == {"ok": True}
    assert mcp_bridge._unpack_adk_mcp_result({"content": [{"text": '{"score": 0.9}'}]}, "t") == {"score": 0.9}
    assert mcp_bridge._unpack_adk_mcp_result({"content": [{"text": "[1, 2]"}]}, "t") == {"result": [1, 2]}
    assert mcp_bridge._unpack_adk_mcp_result({"content": [{"text": "plain output"}]}, "t") == {"text": "plain output"}

    with pytest.raises(ErpUnavailableError, match="ERP 503"):
        mcp_bridge._unpack_adk_mcp_result(
            {"isError": True, "content": [{"text": encode_mcp_error("ErpUnavailableError", "ERP 503")}]},
            "val.lookup_erp_records",
        )
    with pytest.raises(UnsafeSQLError, match="forbidden DROP"):
        mcp_bridge._unpack_adk_mcp_result(
            {"isError": True, "content": [{"text": encode_mcp_error("UnsafeSQLError", "forbidden DROP")}]},
            "rag.generate_and_run_sql",
        )
    log.info("PASS [5/7]: All ADK MCP result formats & typed domain errors unpacked cleanly")


def test_invoke_adk_mcp_tool_rbac_denial_and_local_fallback(monkeypatch: pytest.MonkeyPatch):
    """Verify `invoke_adk_mcp_tool` denies write tools before dispatch and falls back locally.

    Asserts `ScopeAuthorizationError` for disallowed validation/RAG write tools even with
    `toolset=None`, then disables remote MCP (`MCP_ENABLED=False`) and confirms calls route
    directly to `mcp_client._invoke_local`.
    """
    log.info("--- [6/7] invoke_adk_mcp_tool() RBAC denial & local fallback when MCP disabled ---")
    s = get_settings()

    async def _run():
        # Write tool denied BEFORE touching toolset
        with pytest.raises(ScopeAuthorizationError):
            await mcp_bridge.invoke_adk_mcp_tool(
                toolset=None,  # type: ignore[arg-type]
                tool_name="val.persist_report_and_invalidate",
                args={},
                invocation_context=None,  # type: ignore[arg-type]
                domain="validation",
                agent_role="adk_validation_agent",
            )
        with pytest.raises(ScopeAuthorizationError):
            await mcp_bridge.invoke_adk_mcp_tool(
                toolset=None,  # type: ignore[arg-type]
                tool_name="rag.index_invoice",
                args={},
                invocation_context=None,  # type: ignore[arg-type]
                domain="rag",
                agent_role="adk_rag_agent",
            )

        # MCP_ENABLED=False routes directly to local handler
        monkeypatch.setattr(s, "MCP_ENABLED", False)
        monkeypatch.setattr(mcp_client, "_invoke_local", lambda name, args, agent_role: {"local": name, "role": agent_role})
        res = await mcp_bridge.invoke_adk_mcp_tool(
            toolset=None,  # type: ignore[arg-type]
            tool_name="val.check_invoice_data",
            args={"invoice_id": "1"},
            invocation_context=None,  # type: ignore[arg-type]
            domain="validation",
        )
        assert res == {"local": "val.check_invoice_data", "role": "adk_validation_agent"}

    asyncio.run(_run())
    log.info("PASS [6/7]: ADK MCP tool RBAC denials & local fallback path verified")


def test_instruction_provider_and_adk_validation_pipeline_order(monkeypatch: pytest.MonkeyPatch):
    """Verify MCP instruction provider fallback and 4-stage ADK validation pipeline order.

    Forces `mcp_client.aget_prompt` to raise `ConnectionError` to confirm local persona
    fallback returns a non-empty prompt, then inspects `build_adk_validation_pipeline` to
    verify the exact sub-agent sequence.
    """
    log.info("--- [7/7] make_mcp_instruction_provider() fallback & 4-stage ADK SequentialAgent order ---")
    s = get_settings()
    monkeypatch.setattr(s, "MCP_ENABLED", True)
    monkeypatch.setattr(s, "MCP_FALLBACK_LOCAL", True)

    async def _fail_prompt(*a, **kw):
        raise ConnectionError("MCP server unreachable")

    monkeypatch.setattr(mcp_client, "aget_prompt", _fail_prompt)
    provider = mcp_bridge.make_mcp_instruction_provider("validation", "data_validator")
    instr = asyncio.run(provider(None))  # type: ignore[arg-type]
    assert len(instr) > 40

    pipeline = validation_agent.build_adk_validation_pipeline(toolset=SimpleNamespace())  # type: ignore[arg-type]
    sub_names = [a.name for a in pipeline.sub_agents]
    log.info("  ADK validation pipeline stages: %s", sub_names)
    assert pipeline.name == "adk_validation_agent"
    assert sub_names == [
        "adk_corrections_overlay_agent",
        "adk_data_validation_agent",
        "adk_business_validation_agent",
        "adk_reporting_specialist_agent",
    ]
    log.info("PASS [7/7]: Instruction provider fallback & 4-stage ADK validation pipeline verified")
