"""End-to-end Streamable HTTP/SSE A2A Agent unit tests covering:
  1. Google ADK BedrockRouterLiteLLMClient / make_adk_model() (Bedrock primary + Ollama fallback, zero Gemini keys).
  2. Google ADK McpToolset least-privilege discovery & tool-filter enforcement + dynamic MCP persona fetch.
  3. ADK Validation Specialist (/a2a/v1/validation): SSE progress streaming, report synthesis (zero DB writes),
     standalone completeness & ERP match skills, and ErpUnavailableError -> ERP_UNAVAILABLE (never masked!).
  4. ADK RAG Specialist (/a2a/v1/rag): Reflection-Gated SSE Streaming (zero unverified draft leakage,
     rewrite retry loop -> cache on pass, exhausted retries -> low_confidence NOT cached), Redis Layer 1 cache hit,
     guarded SQL + UnsafeSQLError -> RAG fallback, plain TextPart external client, tasks/get & tasks/cancel.
  5. LangGraph Orchestrator A2A Server (/a2a/v1/orchestrator): audit_invoice -> TASK_STATE_INPUT_REQUIRED,
     follow-up SendMessage on same taskId with manual_review loop -> approve -> Qdrant indexing -> COMPLETED,
     revalidate_invoice, and multi-hop ask_audit_assistant (LangGraph -> A2A -> ADK RAG -> FastMCP).
  6. Circuit breaker opening after 5 transport failures, zero-regression local fallback (A2A_FALLBACK_LOCAL=true/false),
     and A2A_ENABLED=false parity.
  7. FastAPI POST /query/stream SSE endpoint streaming status updates + final QueryResponse.

Grouped log output: tests/unit/test_a2a_agents.log
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from a2a_servers.adk.mcp_bridge import (
    ADK_RAG_ALLOWED_TOOLS,
    ADK_VALIDATION_ALLOWED_TOOLS,
    build_adk_mcp_toolset,
    fetch_mcp_persona,
)
from a2a_servers.adk.model_adapter import BedrockRouterLiteLLMClient, make_adk_model
from a2a_servers.common.auth import mint_service_token
from a2a_servers.common.errors import A2ATransportError
from core_agents.domain import HumanDecision
from api.routes import routes as routes_mod
from config.config import get_settings
from integrations import a2a_client, llm as llm_gateway
from integrations.erp_client import ErpUnavailableError
from tests.conftest import CLEAN_INVOICE, FakeErp
from tests.log_helper import capture_logs_to
from workflows import runner

log = logging.getLogger("test_a2a_agents")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture A2A agent test and server/client logger output into the module log file."""
    with capture_logs_to(
        __file__,
        logger_names=(
            "test_a2a_agents",
            "a2a.audit",
            "a2a.client",
            "a2a.adk.rag",
            "a2a.adk.validation",
            "a2a.langgraph.orchestrator",
        ),
    ) as path:
        log.info("=== START: Hybrid LangGraph + Google ADK A2A End-to-End Agent Tests ===")
        yield path
        log.info("=== END: Hybrid LangGraph + Google ADK A2A End-to-End Agent Tests ===")


# ------------------------------------------------------------------ 1. ADK Model Adapter (Zero Gemini Keys)
def test_adk_bedrock_router_model_adapter_and_ollama_failover(monkeypatch: pytest.MonkeyPatch):
    """Verify `make_adk_model` routes through Bedrock primary and fails over to Ollama.

    Clears Gemini/Google API key env vars, monkeypatches `llm_gateway._get_router` with a
    router that raises on `bedrock/` models, and asserts `acompletion` retries on the
    configured Ollama fallback model and returns its response.
    """
    log.info("--- [1/7] Google ADK BedrockRouterLiteLLMClient (AWS Bedrock primary + Ollama fallback, zero Gemini keys) ---")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    adk_model = make_adk_model("rag")
    assert isinstance(adk_model.llm_client, BedrockRouterLiteLLMClient)

    calls: list[str] = []

    class FakeRouter:
        async def acompletion(self, *, model: str, messages: Any, **kw: Any):
            calls.append(model)
            if model.startswith("bedrock/"):
                raise RuntimeError("Bedrock throttled")
            return SimpleNamespace(model=model, choices=[SimpleNamespace(message=SimpleNamespace(content="ok-ollama"))])

    monkeypatch.setattr(
        llm_gateway,
        "_get_router",
        lambda _s: (
            FakeRouter(),
            {"bedrock/test-primary", "ollama_chat/qwen3:1.7b"},
            {"rag": "bedrock/test-primary"},
            {"default": "ollama_chat/qwen3:1.7b"},
            {},
        ),
    )
    resp = asyncio.run(
        adk_model.llm_client.acompletion(
            model="bedrock/test-primary",
            messages=[{"role": "user", "content": "hi"}],
        )
    )
    assert calls == ["bedrock/test-primary", "ollama_chat/qwen3:1.7b"]
    assert resp.choices[0].message.content == "ok-ollama"
    log.info("PASS [1/7]: ADK LiteLlm adapter routes via Bedrock primary with automatic Ollama failover (zero Gemini keys)")


# ------------------------------------------------------------------ 2. ADK McpToolset Least-Privilege Discovery
def test_adk_mcp_toolset_least_privilege_discovery_and_persona_sync():
    """Verify ADK `McpToolset` exposes only allowlisted read tools and fetches MCP personas.

    Connects validation and RAG ADK toolsets to live FastMCP endpoints, confirms write
    tools (`val.persist_report_and_invalidate`, `val.record_human_decision`,
    `rag.index_invoice`) are excluded, and verifies `fetch_mcp_persona` returns prompts.
    """
    log.info("--- [2/7] Google ADK McpToolset least-privilege discovery, write-tool exclusion & MCP persona sync ---")

    async def _run():
        val_ts = build_adk_mcp_toolset("validation")
        rag_ts = build_adk_mcp_toolset("rag")
        try:
            val_names = sorted(t.name for t in await val_ts.get_tools())
            rag_names = sorted(t.name for t in await rag_ts.get_tools())
            assert set(val_names) == set(ADK_VALIDATION_ALLOWED_TOOLS)
            assert "val.persist_report_and_invalidate" not in val_names
            assert "val.record_human_decision" not in val_names

            assert set(rag_names) == set(ADK_RAG_ALLOWED_TOOLS)
            assert "rag.index_invoice" not in rag_names

            val_persona = await fetch_mcp_persona("validation", "data_validator")
            rag_persona = await fetch_mcp_persona("rag", "rag_auditor")
            assert "You are" in val_persona and "You are" in rag_persona
        finally:
            await val_ts.close()
            await rag_ts.close()

    asyncio.run(_run())
    log.info("PASS [2/7]: ADK McpToolset least-privilege tool discovery and FastMCP persona sync verified")


# ------------------------------------------------------------------ 3. ADK Validation Specialist
def test_adk_validation_specialist_sse_skills_and_erp_error_propagation(env):
    """Verify ADK validation SSE streaming, write isolation, standalone skills, and ERP errors.

    Streams `validate_invoice` over A2A to confirm all 4 stages emit and zero DB reports
    are written directly, then toggles `FakeErp.down` to verify `check_invoice_completeness`
    succeeds offline while `verify_erp_match` propagates `ErpUnavailableError`.
    """
    log.info("--- [3/7] ADK Validation Specialist SSE streaming, standalone skills, zero DB writes & ERP_UNAVAILABLE ---")
    _, repo, _, _ = env
    inv_id = str(uuid.uuid4())
    stages: list[tuple[str, str]] = []

    bundle = a2a_client.stream_message(
        "validation",
        "validate_invoice",
        {
            "skill": "validate_invoice",
            "invoice_id": inv_id,
            "extracted": CLEAN_INVOICE,
            "english_text": "Invoice RE-2025-004 HafenLogistik GmbH",
            "source_language": "de",
            "translation_confidence": 0.98,
            "extraction_method": "pdfplumber",
            "review_cycle": 0,
        },
        on_status=lambda st, msg: stages.append((st, msg)),
    )
    log.info("  ADK validation stages=%s | recommendation=%s", [s[0] for s in stages], bundle["recommendation"])
    assert bundle["framework"] == "google-adk"
    assert bundle["invoice_id"] == inv_id
    assert bundle["recommendation"] == "approve"
    assert bundle["version"] == 1
    assert {"corrections_overlay", "data_validation", "erp_business_validation", "report_synthesis"} <= {s[0] for s in stages}
    # Strict write isolation: adk-validation-agent NEVER wrote a DB report row directly!
    assert repo.reports == []

    # Standalone skill: check_invoice_completeness (no ERP calls)
    FakeErp.down = True
    try:
        complete_inv = copy.deepcopy(CLEAN_INVOICE)
        complete_inv["header"]["vendor_id"] = "VEND-004"
        comp = a2a_client.send_message(
            "validation",
            "check_invoice_completeness",
            {"skill": "check_invoice_completeness", "effective": complete_inv},
        )
        assert comp["framework"] == "google-adk" and comp["discrepancies"] == []

        # Standalone skill: verify_erp_match -> raises ErpUnavailableError (NOT masked!)
        with pytest.raises(ErpUnavailableError):
            a2a_client.send_message(
                "validation",
                "verify_erp_match",
                {"skill": "verify_erp_match", "effective": CLEAN_INVOICE},
            )
    finally:
        FakeErp.down = False
    log.info("PASS [3/7]: ADK Validation Specialist SSE pipeline, write isolation, and ERP_UNAVAILABLE verified")


# ------------------------------------------------------------------ 4. ADK RAG Specialist (Reflection-Gated Streaming)
def test_adk_rag_specialist_reflection_gated_streaming_cache_and_sql_fallback(env, monkeypatch: pytest.MonkeyPatch):
    """Verify ADK RAG reflection-gated SSE, caching, low-confidence bypass, and SQL fallback.

    Exercises four flows on `/a2a/v1/rag`: (1) failed reflection attempt triggers rewrite
    without leaking draft text into SSE statuses, (2) identical repeat query hits Redis
    cache, (3) exhausted retries set `low_confidence=True` and skip caching, and (4) valid
    SQL runs directly while unsafe SQL falls back to vector RAG.
    """
    log.info("--- [4/7] ADK RAG Specialist: reflection-gated SSE (no draft leak), retry loop, cache hit & SQL->RAG fallback ---")
    _, _, calls, knobs = env
    from core_agents.rag_agents import rag as rag_mod

    draft_secret = "UNVERIFIED_DRAFT_ANSWER_DO_NOT_LEAK"
    verified_text = "VERIFIED_GROUNDED_ANSWER_AFTER_REWRITE"
    gen_counter = {"n": 0}

    def _gen_answer(q, c, **kw):
        gen_counter["n"] += 1
        return draft_secret if gen_counter["n"] == 1 else verified_text

    monkeypatch.setattr(rag_mod, "answer_from_context", _gen_answer)
    knobs["route"] = "rag"
    knobs["reflect_pass"] = [False, True]  # Fail attempt 1 -> rewrite -> pass attempt 2!

    status_messages: list[tuple[str, str]] = []
    out1 = a2a_client.stream_message(
        "rag",
        "answer_audit_query",
        {"skill": "answer_audit_query", "question": "Why was RE-2025-004 flagged?", "max_retries": 3},
        on_status=lambda st, msg: status_messages.append((st, msg)),
    )
    log.info("  reflection-gated stages=%s | attempts=%s", [s[0] for s in status_messages], out1["attempts"])
    # CRITICAL: Draft candidate answer MUST NEVER appear in any SSE status message,
    # and verified text MUST NOT appear in any pre-completion working stage!
    for stage, msg in status_messages:
        assert draft_secret not in msg
        if stage != "completed":
            assert verified_text not in msg
    assert out1["framework"] == "google-adk"
    assert out1["answer"] == verified_text
    assert out1["attempts"] == 2
    assert out1["low_confidence"] is False
    assert any(st == "rewriting" for st, _ in status_messages)

    # Second identical query -> Redis Layer 1 Cache Hit fast-path!
    cache_stages: list[tuple[str, str]] = []
    out_cached = a2a_client.stream_message(
        "rag",
        "answer_audit_query",
        {"skill": "answer_audit_query", "question": "Why was RE-2025-004 flagged?"},
        on_status=lambda st, msg: cache_stages.append((st, msg)),
    )
    assert out_cached["answer_source"] == "cache" and out_cached["answer"] == verified_text
    assert any(st == "cache_hit" for st, _ in cache_stages)

    # Retries exhausted -> low_confidence=True and NOT cached in Redis!
    gen_counter["n"] = 0
    knobs["reflect_pass"] = [False, False, False]
    out_low = a2a_client.send_message(
        "rag",
        "answer_audit_query",
        {"skill": "answer_audit_query", "question": "Uncertain invoice detail?", "max_retries": 2},
    )
    assert out_low["low_confidence"] is True and out_low["attempts"] == 2
    # Repeat same question -> must NOT be served from cache!
    knobs["reflect_pass"] = [True]
    out_uncached = a2a_client.send_message(
        "rag",
        "answer_audit_query",
        {"skill": "answer_audit_query", "question": "Uncertain invoice detail?", "max_retries": 2},
    )
    assert out_uncached["answer_source"] != "cache"

    # Guarded SQL route (valid SELECT against allowed view) + UnsafeSQLError seamless fallback to Vector RAG
    knobs["route"] = "sql"
    knobs["sql"] = "SELECT count(*) FROM audit.v_invoice_summary"
    out_sql = a2a_client.send_message(
        "rag",
        "answer_audit_query",
        {"skill": "answer_audit_query", "question": "How many invoices total?"},
    )
    assert out_sql["route"] == "sql" and out_sql["answer_source"] == "sql" and out_sql["sql"]

    knobs["route"] = "sql"
    knobs["sql"] = "DROP TABLE audit.invoice_audit"  # blocked by SQL guard -> falls back to RAG!
    knobs["reflect_pass"] = [True]
    out_fb = a2a_client.send_message(
        "rag",
        "answer_audit_query",
        {"skill": "answer_audit_query", "question": "How many invoices should be dropped?"},
    )
    assert out_fb["route"] == "rag" and out_fb["answer_source"] == "rag"
    log.info("PASS [4/7]: Reflection-gated SSE, retry loop, cache hit, low_confidence no-cache, and SQL->RAG fallback verified")


# ------------------------------------------------------------------ 5. LangGraph Orchestrator A2A Server (HITL input-required!)
def test_orchestrator_a2a_hitl_input_required_resume_and_multihop(env, make_file, mcp_http_server: str):
    """Verify LangGraph orchestrator HITL pause/resume lifecycle and multi-hop RAG query.

    Submits `audit_invoice` over A2A JSON-RPC to reach `TASK_STATE_INPUT_REQUIRED`, sends
    a `manual_review` correction on the same `taskId` to produce report v2, approves the
    task to reach `TASK_STATE_COMPLETED` with Qdrant indexing, reads the snapshot via
    `get_task`, and delegates `ask_audit_assistant` across agents.
    """
    log.info("--- [5/7] LangGraph Orchestrator A2A Server: audit_invoice -> input-required -> manual_review -> approve -> completed ---")
    _, repo, _, knobs = env
    over = copy.deepcopy(CLEAN_INVOICE)
    over["line_items"][1].update(unit_price="11.00", total="660.00")
    over["header"].update(subtotal="1660.00", tax_amount="166.00", total_amount="1826.00")
    knobs["invoice"] = over

    pdf_path = make_file("a2a_hitl_test.pdf", b"%PDF-1.4 a2a-hitl")
    tok = mint_service_token(subject="external_auditor", audience="lg-invoice-auditor")
    hdrs = {"Authorization": f"Bearer {tok}", "A2A-Version": "1.0"}

    # Step 1: audit_invoice -> pauses at LangGraph interrupt() -> A2A TASK_STATE_INPUT_REQUIRED!
    r1 = httpx.post(
        f"{mcp_http_server}/a2a/v1/orchestrator",
        json={
            "jsonrpc": "2.0",
            "id": "orch-1",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "m-audit-1",
                    "role": "ROLE_USER",
                    "parts": [{"data": {"skill": "audit_invoice", "file_path": str(pdf_path)}}],
                }
            },
        },
        headers=hdrs,
        timeout=30.0,
    )
    assert r1.status_code == 200, r1.text
    task1 = r1.json()["result"]["task"]
    task_id = task1["id"]
    ctx_id = task1["contextId"]
    assert task1["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    art1 = task1["artifacts"][-1]["parts"][0]["data"]
    invoice_id = art1["invoice_id"]
    assert art1["awaiting_review"] is True and art1["review"]["review_cycle"] == 0
    log.info("  Step 1 input-required OK: task_id=%s invoice_id=%s", task_id, invoice_id)

    # Step 2: Follow-up SendMessage on SAME taskId with HumanDecision(manual_review + correction) -> returns to input-required!
    r2 = httpx.post(
        f"{mcp_http_server}/a2a/v1/orchestrator",
        json={
            "jsonrpc": "2.0",
            "id": "orch-2",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "m-audit-2",
                    "taskId": task_id,
                    "contextId": ctx_id,
                    "role": "ROLE_USER",
                    "parts": [{
                        "data": {
                            "action": "manual_review",
                            "reviewer": "alice",
                            "comment": "fixing unit price",
                            "corrections": [{"field_path": "line_items[2].unit_price", "corrected_value": "10.00"}],
                        }
                    }],
                }
            },
        },
        headers=hdrs,
        timeout=30.0,
    )
    assert r2.status_code == 200, r2.text
    task2 = r2.json()["result"]["task"]
    assert task2["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    art2 = task2["artifacts"][-1]["parts"][0]["data"]
    assert art2["review"]["review_cycle"] == 1 and art2["review"]["report"]["version"] == 2
    log.info("  Step 2 manual_review loop OK: report v2 awaiting review_cycle=1")

    # Step 3: Follow-up SendMessage on SAME taskId with approve -> finalizes + indexes Qdrant -> COMPLETED!
    r3 = httpx.post(
        f"{mcp_http_server}/a2a/v1/orchestrator",
        json={
            "jsonrpc": "2.0",
            "id": "orch-3",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "m-audit-3",
                    "taskId": task_id,
                    "contextId": ctx_id,
                    "role": "ROLE_USER",
                    "parts": [{"data": {"action": "approve", "reviewer": "alice", "comment": "verified"}}],
                }
            },
        },
        headers=hdrs,
        timeout=30.0,
    )
    assert r3.status_code == 200, r3.text
    task3 = r3.json()["result"]["task"]
    assert task3["status"]["state"] == "TASK_STATE_COMPLETED"
    art3 = task3["artifacts"][-1]["parts"][0]["data"]
    assert art3["final_decision"] == "approved" and art3["index_status"] == "indexed"

    # Step 4: GetTask verifies durable task snapshot
    got = a2a_client.get_task("orchestrator", task_id)
    assert got["id"] == task_id and got["status"]["state"] == "TASK_STATE_COMPLETED"

    # Step 5: Multi-hop ask_audit_assistant (Client -> lg-invoice-auditor -> adk-rag-agent -> mcp-rag)
    knobs["route"] = "rag"
    knobs["reflect_pass"] = [True]
    q_out = a2a_client.send_message(
        "orchestrator",
        "ask_audit_assistant",
        {"skill": "ask_audit_assistant", "question": "Summarize the approved invoice"},
    )
    assert q_out["answer"] and q_out["route"] == "rag"
    log.info("PASS [5/7]: LangGraph Orchestrator A2A HITL input-required -> resume -> completed & multi-hop query verified")


# ------------------------------------------------------------------ 6. Circuit Breaker & Zero-Regression Fallback
def test_circuit_breaker_local_fallback_and_a2a_disabled_parity(env, make_file, monkeypatch: pytest.MonkeyPatch):
    """Verify A2A circuit breaker opening, local LangGraph fallback, and `A2A_ENABLED=False`.

    Points RAG and validation URLs to an unreachable port, confirms 5 failures open the
    circuit breaker, then enables `A2A_FALLBACK_LOCAL` to verify `runner.ask` and
    `runner.ingest_file` fall back locally, and finally checks `A2A_ENABLED=False` parity.
    """
    log.info("--- [6/7] Circuit breaker (5 failures -> open), A2A_FALLBACK_LOCAL=true/false, and A2A_ENABLED=false ---")
    s = get_settings()
    a2a_client.reset_client_state()

    # Point RAG & Validation URLs to an unreachable closed port
    monkeypatch.setattr(s, "A2A_RAG_URL", "http://127.0.0.1:1/a2a/v1/rag")
    monkeypatch.setattr(s, "A2A_VALIDATION_URL", "http://127.0.0.1:1/a2a/v1/validation")
    monkeypatch.setattr(s, "A2A_FALLBACK_LOCAL", False)

    # 5 consecutive failures open the circuit breaker
    for _ in range(5):
        with pytest.raises(A2ATransportError):
            a2a_client.send_message("rag", "answer_audit_query", {"question": "test"}, timeout=1.0)
    assert a2a_client.CIRCUIT_BREAKER.state_for("http://127.0.0.1:1/a2a/v1/rag") == "open"

    # With A2A_FALLBACK_LOCAL=True, runner.ask() and runner.ingest_file() fall back cleanly to local LangGraph!
    monkeypatch.setattr(s, "A2A_FALLBACK_LOCAL", True)
    res_q = runner.ask("hello")
    assert res_q["route"] == "assistant" and res_q["answer"]

    res_inv = runner.ingest_file(make_file("fallback_ok.pdf", b"%PDF-1.4 fb"))
    assert res_inv["awaiting_review"] is True
    assert env[1].invoices[res_inv["invoice_id"]]["status"] == "awaiting_review"

    # With A2A_ENABLED=False, local LangGraph path runs directly with zero regressions
    monkeypatch.setattr(s, "A2A_ENABLED", False)
    res_off = runner.ask("hello")
    assert res_off["route"] == "assistant" and res_off["answer"]
    log.info("PASS [6/7]: Circuit breaker, local fallback, and A2A_ENABLED=false parity verified")


# ------------------------------------------------------------------ 7. FastAPI POST /query/stream SSE endpoint
def test_fastapi_query_stream_sse_endpoint(env, monkeypatch: pytest.MonkeyPatch):
    """Verify FastAPI `POST /query/stream` emits SSE status updates and a final result event.

    Streams a greeting query against `routes_mod.router` via `TestClient` and parses the
    `text/event-stream` lines to confirm at least one `status` event and one `result` event.
    """
    log.info("--- [7/7] FastAPI POST /query/stream proxies live A2A ADK RAG SSE stage updates + final QueryResponse ---")
    app = FastAPI()
    app.include_router(routes_mod.router)
    with TestClient(app) as client:
        with client.stream("POST", "/query/stream", json={"question": "hello"}) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers.get("content-type", "")
            events: list[tuple[str, dict[str, Any]]] = []
            ev_name = "message"
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    events.append((ev_name, json.loads(line[5:].strip())))

    status_evs = [d for name, d in events if name == "status"]
    result_evs = [d for name, d in events if name == "result"]
    assert len(status_evs) >= 1
    assert len(result_evs) == 1
    assert result_evs[0]["route"] == "assistant" and result_evs[0]["answer"]
    log.info("PASS [7/8]: POST /query/stream delivered %d status event(s) + 1 verified result event", len(status_evs))


# ------------------------------------------------------------------ 8. Cancel, Resubscribe, 429 Backpressure, Push & Scale-Out
def test_a2a_cancel_resubscribe_backpressure_push_and_scale_out(env, make_file, mcp_http_server: str, monkeypatch: pytest.MonkeyPatch):
    """Verify task cancellation, 429 backpressure, live resubscribe, signed push, and scoping.

    Exercises five operational controls against the live A2A HTTP server:
    (A) `CancelTask` on a paused `input_required` task, (B) HTTP 429 `RATE_LIMITED` when
    exceeding `A2A_MAX_CONCURRENT_TASKS`, (B2) `SubscribeToTask` SSE attachment to an
    in-flight RAG task, (C) HMAC-signed webhook delivery to a local HTTP listener, and
    (D) agent card filtering under `A2A_SERVE_AGENTS`.
    """
    log.info("--- [8/8] tasks/resubscribe, tasks/cancel, 429 concurrency backpressure, signed push & A2A_SERVE_AGENTS ---")
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from a2a.types import Task, TaskPushNotificationConfig, TaskState, TaskStatus
    from a2a.server.context import ServerCallContext
    from a2a_servers.common.auth import _get_hmac_secret
    from a2a_servers.common.push import SignedPushNotificationSender, verify_webhook_signature
    from a2a_servers.common.task_store import PostgresA2APushConfigStore
    from core_agents.rag_agents import rag as rag_mod

    s = get_settings()
    base = mcp_http_server
    tok_orch = mint_service_token(subject="external_auditor", audience="lg-invoice-auditor")
    tok_rag = mint_service_token(subject="langgraph_orchestrator", audience="adk-rag-agent")

    # A. tasks/resubscribe (SubscribeToTask) on an active input-required task
    pdf_path = make_file("a2a_resub.pdf", b"%PDF-1.4 resub")
    r_init = httpx.post(
        f"{base}/a2a/v1/orchestrator",
        json={
            "jsonrpc": "2.0",
            "id": "resub-init",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "m-resub",
                    "role": "ROLE_USER",
                    "parts": [{"data": {"skill": "audit_invoice", "file_path": str(pdf_path)}}],
                }
            },
        },
        headers={"Authorization": f"Bearer {tok_orch}", "A2A-Version": "1.0"},
        timeout=30.0,
    )
    assert r_init.status_code == 200
    paused_task_id = r_init.json()["result"]["task"]["id"]
    assert r_init.json()["result"]["task"]["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"

    # Cancel the paused input-required task cleanly via tasks/cancel (v0.3) / CancelTask (v1.0)
    r_cancel = httpx.post(
        f"{base}/a2a/v1/orchestrator",
        json={"jsonrpc": "2.0", "id": "c-1", "method": "CancelTask", "params": {"id": paused_task_id}},
        headers={"Authorization": f"Bearer {tok_orch}", "A2A-Version": "1.0"},
        timeout=10.0,
    )
    assert r_cancel.status_code == 200, r_cancel.text
    assert r_cancel.json()["result"]["status"]["state"] == "TASK_STATE_CANCELED"

    # B. Concurrency backpressure (A2A_MAX_CONCURRENT_TASKS=1 -> second simultaneous call returns 429!)
    entered = threading.Event()
    release = threading.Event()
    orig_match = rag_mod.match_default_response

    def _slow_greeting(q: str):
        if q.lower() == "slow_hello":
            entered.set()
            release.wait(timeout=5.0)
            return "Hello slow world!"
        return orig_match(q)

    monkeypatch.setattr(rag_mod, "match_default_response", _slow_greeting)
    monkeypatch.setattr(s, "A2A_MAX_CONCURRENT_TASKS", 1)

    res_holder: dict[str, Any] = {}

    def _first_call():
        res_holder["r1"] = httpx.post(
            f"{base}/a2a/v1/rag",
            json={
                "jsonrpc": "2.0",
                "id": "bp-1",
                "method": "SendMessage",
                "params": {"message": {"messageId": "m-bp-1", "role": "ROLE_USER", "parts": [{"text": "slow_hello"}]}},
            },
            headers={"Authorization": f"Bearer {tok_rag}", "A2A-Version": "1.0"},
            timeout=15.0,
        )

    t1 = threading.Thread(target=_first_call, daemon=True)
    t1.start()
    assert entered.wait(timeout=5.0), "first call did not enter handler"
    r_429 = httpx.post(
        f"{base}/a2a/v1/rag",
        json={
            "jsonrpc": "2.0",
            "id": "bp-2",
            "method": "SendMessage",
            "params": {"message": {"messageId": "m-bp-2", "role": "ROLE_USER", "parts": [{"text": "hello"}]}},
        },
        headers={"Authorization": f"Bearer {tok_rag}", "A2A-Version": "1.0"},
        timeout=5.0,
    )
    release.set()
    t1.join(timeout=10.0)
    assert r_429.status_code == 429 and r_429.json()["error"]["data"]["code"] == "RATE_LIMITED"
    assert res_holder["r1"].status_code == 200
    monkeypatch.setattr(s, "A2A_MAX_CONCURRENT_TASKS", 8)

    # B2. SubscribeToTask / tasks/resubscribe SSE on a live in-flight task!
    entered.clear()
    release.clear()
    stream1_events: list[dict[str, Any]] = []
    task_id_ready = threading.Event()
    inflight_task_id: dict[str, str] = {}

    def _stream_first():
        with httpx.stream(
            "POST",
            f"{base}/a2a/v1/rag",
            json={
                "jsonrpc": "2.0",
                "id": "sub-init",
                "method": "SendStreamingMessage",
                "params": {"message": {"messageId": "m-sub-1", "role": "ROLE_USER", "parts": [{"text": "slow_hello"}]}},
            },
            headers={"Authorization": f"Bearer {tok_rag}", "A2A-Version": "1.0", "Accept": "text/event-stream"},
            timeout=15.0,
        ) as resp:
            assert resp.status_code == 200
            for line in resp.iter_lines():
                if not line.startswith("data:"):
                    continue
                payload = json.loads(line[5:].strip())
                stream1_events.append(payload)
                res = payload.get("result") or {}
                tid = (res.get("task") or {}).get("id") or (res.get("statusUpdate") or {}).get("taskId")
                if tid and "id" not in inflight_task_id:
                    inflight_task_id["id"] = tid
                    task_id_ready.set()

    t_sub = threading.Thread(target=_stream_first, daemon=True)
    t_sub.start()
    assert entered.wait(timeout=5.0) and task_id_ready.wait(timeout=5.0), "in-flight SSE task did not emit taskId"

    resub_events: list[dict[str, Any]] = []

    def _resubscribe():
        with httpx.stream(
            "POST",
            f"{base}/a2a/v1/rag",
            json={
                "jsonrpc": "2.0",
                "id": "sub-2",
                "method": "SubscribeToTask",
                "params": {"id": inflight_task_id["id"]},
            },
            headers={"Authorization": f"Bearer {tok_rag}", "A2A-Version": "1.0", "Accept": "text/event-stream"},
            timeout=15.0,
        ) as resp:
            assert resp.status_code == 200, resp.read().decode("utf-8", errors="ignore")
            for line in resp.iter_lines():
                if line.startswith("data:"):
                    resub_events.append(json.loads(line[5:].strip()))

    t_resub = threading.Thread(target=_resubscribe, daemon=True)
    t_resub.start()
    time.sleep(0.15)
    release.set()
    t_sub.join(timeout=10.0)
    t_resub.join(timeout=10.0)
    assert len(stream1_events) >= 2
    assert len(resub_events) >= 1, "SubscribeToTask received no live SSE events"
    assert any(
        ((e.get("result") or {}).get("statusUpdate") or {}).get("status", {}).get("state") == "TASK_STATE_COMPLETED"
        or ((e.get("result") or {}).get("task") or {}).get("status", {}).get("state") == "TASK_STATE_COMPLETED"
        for e in resub_events
    ), f"SubscribeToTask missed completed event: {resub_events}"

    # C. Signed Push Notification webhook delivery with real local HTTP listener + HMAC verification
    received: list[tuple[dict[str, str], bytes]] = []

    class _HookHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            ln = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(ln)
            received.append(({k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            return

    httpd = HTTPServer(("127.0.0.1", 0), _HookHandler)
    hook_port = httpd.server_address[1]
    hook_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    hook_thread.start()
    try:
        monkeypatch.setattr(s, "A2A_PUSH_NOTIFICATIONS_ENABLED", True)
        monkeypatch.setattr(s, "A2A_PUSH_ALLOWED_HOSTS", "127.0.0.1")

        async def _send_hook():
            pstore = PostgresA2APushConfigStore(force_memory=True)
            ctx = ServerCallContext(state={})
            await pstore.set_info(
                "task-hook-1",
                TaskPushNotificationConfig(
                    id="cfg-hook",
                    task_id="task-hook-1",
                    url=f"http://127.0.0.1:{hook_port}/webhook",
                    token="verify-tok",
                ),
                ctx,
            )
            sender = SignedPushNotificationSender(pstore, timeout_seconds=3.0, max_retries=2)
            await sender.send_notification(
                "task-hook-1",
                Task(id="task-hook-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED)),
            )

        asyncio.run(_send_hook())
        assert len(received) == 1
        hdrs_got, raw_body = received[0]
        assert hdrs_got["x-a2a-task-id"] == "task-hook-1"
        assert hdrs_got["x-a2a-notification-token"] == "verify-tok"
        assert verify_webhook_signature(
            raw_body,
            timestamp=int(hdrs_got["x-a2a-timestamp"]),
            signature_header=hdrs_got["x-a2a-signature"],
            secret=_get_hmac_secret(),
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    # D. Horizontal scale-out scoping via A2A_SERVE_AGENTS=validation
    monkeypatch.setattr(s, "A2A_SERVE_AGENTS", "validation")
    r_val_ok = httpx.get(f"{base}/a2a/v1/validation/.well-known/agent-card.json", follow_redirects=False)
    r_rag_404 = httpx.get(f"{base}/a2a/v1/rag/.well-known/agent-card.json", follow_redirects=False)
    assert r_val_ok.status_code == 200 and r_rag_404.status_code == 404
    log.info("PASS [8/8]: tasks/cancel, 429 backpressure, HMAC-signed push webhook & A2A_SERVE_AGENTS scale-out verified")
