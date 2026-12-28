"""Unit tests closing direct coverage gaps across API schemas/routes, A2A middleware &
telemetry, and RAI guardrail models & telemetry.

Covers:
  1. api/schemas.py strict Pydantic boundary validation (QueryRequest, RevalidateRequest,
     EmailAccountCreateRequest SecretStr redaction, PushSubscriptionRequest).
  2. api/routes/routes.py boundary & error codes (422 invalid UUIDs, pagination limits,
     PDF report download, monitor disabled 409, page out-of-range).
  3. a2a_servers/common/middleware.py legacy sessionId normalization, non-HTTP scope
     passthrough, malformed JSON handling, Content-Length & chunked 413, and 429
     backpressure slot release on downstream exception.
  4. a2a_servers/common/telemetry.py W3C traceparent, contextvar nesting, MCP header
     forwarding, and a2a_server_span / a2a_client_span metrics & error paths.
  5. integrations/guardrails/models.py & telemetry.py JSONB serialization, metric
     aggregation, correlation enrichment, and safe token sanitization.

Grouped log output: tests/unit/test_api_a2a_mcp_edge_cases.log
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from a2a_servers.common import middleware as a2a_mw
from a2a_servers.common import telemetry as a2a_tel
from api import schemas as api_schemas
from api.routes import routes as routes_mod
from config.config import get_settings
from config.rules import load_rules
from core_agents import reporting
from core_agents.domain import Recommendation
from integrations import repositories as repo_mod
from integrations.guardrails import models as g_models
from integrations.guardrails import telemetry as g_tel
from tests.conftest import CLEAN_INVOICE, PO, VENDOR
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_api_a2a_mcp_edge_cases")
INV_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture API, A2A audit, and guardrail audit logs into a module log file."""
    with capture_logs_to(
        __file__,
        logger_names=(
            "test_api_a2a_mcp_edge_cases",
            "a2a.audit",
            "guardrails.audit",
        ),
    ) as path:
        log.info("=== START: API / A2A Middleware / Telemetry / Guardrail Models Edge-Case Tests ===")
        yield path
        log.info("=== END: API / A2A Middleware / Telemetry / Guardrail Models Edge-Case Tests ===")


@pytest.fixture
def api_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create a FastAPI TestClient with tmp_path storage dirs and monitor disabled.

    Redirects all five storage settings directories into tmp_path, mounts routes_mod.router
    with app.state.monitor set to None, and yields (client, app, settings).
    """
    s = get_settings()
    for attr in ("INCOMING_DIR", "PROCESSED_DIR", "FAILED_DIR", "METADATA_DIR", "REPORTS_DIR"):
        d = tmp_path / attr.lower()
        d.mkdir(exist_ok=True)
        monkeypatch.setattr(s, attr, d)
    app = FastAPI()
    app.include_router(routes_mod.router)
    app.state.monitor = None
    with TestClient(app) as client:
        yield client, app, s


def test_api_schemas_strict_boundary_validation():
    """Verify Pydantic bounds and SecretStr redaction across API request schemas.

    Tests min/max length, UUID, list-size, role literal, port, connection, timeout,
    fetch criteria, and URL constraints on QueryRequest, ChatMessage, RevalidateRequest,
    EmailAccountCreateRequest, and PushSubscriptionRequest.
    """
    log.info("--- [1/8] api/schemas.py Pydantic boundary & SecretStr validation ---")
    # QueryRequest bounds
    with pytest.raises(ValidationError):
        api_schemas.QueryRequest(question="")
    with pytest.raises(ValidationError):
        api_schemas.QueryRequest(question="q" * 1001)
    with pytest.raises(ValidationError):
        api_schemas.QueryRequest(question="valid?", invoice_id="not-a-uuid")
    with pytest.raises(ValidationError):
        api_schemas.QueryRequest(
            question="valid?",
            history=[api_schemas.ChatMessage(role="user", content="hi")] * 21,
        )
    with pytest.raises(ValidationError):
        api_schemas.ChatMessage(role="system", content="hijack")  # type: ignore[arg-type]

    # RevalidateRequest bounds
    with pytest.raises(ValidationError):
        api_schemas.RevalidateRequest(requested_by="")
    with pytest.raises(ValidationError):
        api_schemas.RevalidateRequest(requested_by="auditor", reason="x" * 2001)

    # EmailAccountCreateRequest bounds + SecretStr repr safety
    acct = api_schemas.EmailAccountCreateRequest(
        email="ap@company.example",
        password="super-secret-app-password-999",
        port=993,
        connections=4,
    )
    assert "super-secret-app-password-999" not in repr(acct)
    with pytest.raises(ValidationError):
        api_schemas.EmailAccountCreateRequest(email="ap@c.com", password="p", port=70000)
    with pytest.raises(ValidationError):
        api_schemas.EmailAccountCreateRequest(email="ap@c.com", password="p", connections=17)
    with pytest.raises(ValidationError):
        api_schemas.EmailAccountCreateRequest(email="ap@c.com", password="p", idle_timeout_seconds=1.0)
    with pytest.raises(ValidationError):
        api_schemas.EmailAccountCreateRequest(email="ap@c.com", password="p", fetch_criteria="SEEN")  # type: ignore[arg-type]

    # PushSubscriptionRequest bounds
    with pytest.raises(ValidationError):
        api_schemas.PushSubscriptionRequest(url="http://")
    with pytest.raises(ValidationError):
        api_schemas.PushSubscriptionRequest(url="https://hooks.example/a2a", events=["*"] * 33)
    log.info("PASS [1/8]: All API schema bounds and SecretStr redaction verified")


def test_api_routes_validation_boundaries_and_pdf_report(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify API route 409/422 guards and PDF report generation endpoint.

    Checks 409 on /invoices/scan when monitor is disabled, 422 on invalid pagination and
    malformed UUID path parameters, and 200 application/pdf output for format=pdf.
    """
    log.info("--- [2/8] API routes 422 UUID/pagination guards, 409 disabled monitor, PDF report ---")
    client, _app, s = api_client

    # Disabled monitor -> 409
    assert client.post("/invoices/scan").status_code == 409

    # Pagination bounds -> 422
    assert client.get("/invoices?limit=0").status_code == 422
    assert client.get("/invoices?limit=501").status_code == 422
    assert client.get("/invoices?offset=-1").status_code == 422

    # Invalid UUID across invoice routes -> 422
    for method, path in [
        ("GET", "/invoices/not-a-uuid"),
        ("GET", "/invoices/not-a-uuid/review"),
        ("GET", "/invoices/not-a-uuid/reports"),
        ("GET", "/invoices/not-a-uuid/reports/1"),
        ("GET", "/invoices/not-a-uuid/file"),
        ("GET", "/invoices/not-a-uuid/pages/1"),
    ]:
        resp = client.request(method, path)
        assert resp.status_code == 422, f"{method} {path} returned {resp.status_code}"

    # PDF report download returns valid application/pdf bytes
    rep = reporting.build_report(
        invoice_id=INV_UUID,
        version=1,
        review_cycle=0,
        effective=CLEAN_INVOICE,
        discrepancies=[],
        erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
        recommendation=Recommendation.APPROVE,
        reasons=["All checks passed"],
        extraction_meta={"source_language": "en", "extraction_method": "pdfplumber"},
        rules=load_rules(),
    )
    json_path, html_path = reporting.write_report_files(
        s.REPORTS_DIR, INV_UUID, 1, rep, reporting.render_html(rep)
    )
    monkeypatch.setattr(
        repo_mod,
        "get_report",
        lambda inv_id, ver: {"json_path": str(json_path), "html_path": str(html_path)},
    )
    monkeypatch.setattr(repo_mod, "get_invoice_status", lambda inv_id: "approved")
    r_pdf = client.get(f"/invoices/{INV_UUID}/reports/1?format=pdf&view=document")
    assert r_pdf.status_code == 200
    assert r_pdf.headers["content-type"].startswith("application/pdf")
    assert r_pdf.content.startswith(b"%PDF-1.4")
    log.info("PASS [2/8]: API route validation boundaries and PDF report delivery verified")


def test_a2a_middleware_extract_and_normalize_session_id():
    """Verify legacy sessionId/session_id normalization in A2A RPC request bodies.

    Checks SendMessage params.sessionId migration into message.contextId and metadata,
    ListTasks session_id mapping to contextId, and X-Session-ID header fallback when
    params is not a dictionary.
    """
    log.info("--- [3/8] A2A middleware legacy sessionId -> contextId normalization ---")
    # 1. params.sessionId popped and mapped into message.contextId + metadata.sessionId
    body1 = {
        "method": "SendMessage",
        "params": {
            "sessionId": "sess-legacy-1",
            "message": {"parts": [{"data": {"skill": "validate_invoice", "invoice_id": INV_UUID}}]},
        },
    }
    method, skill, inv, sid, mutated = a2a_mw._extract_and_normalize_rpc_body(body1, {})
    assert method == "SendMessage" and skill == "validate_invoice" and inv == INV_UUID
    assert sid == "sess-legacy-1" and mutated is True
    assert "sessionId" not in body1["params"]
    assert body1["params"]["message"]["contextId"] == "sess-legacy-1"
    assert body1["params"]["message"]["metadata"]["sessionId"] == "sess-legacy-1"

    # 2. ListTasks maps legacy session_id -> contextId
    body2 = {"method": "ListTasks", "params": {"session_id": "sess-list-2"}}
    method2, _, _, sid2, mut2 = a2a_mw._extract_and_normalize_rpc_body(body2, {})
    assert method2 == "ListTasks" and sid2 == "sess-list-2" and mut2 is True
    assert body2["params"]["contextId"] == "sess-list-2"

    # 3. Header fallback X-Session-ID when params is not a dict
    body3 = {"method": "GetTask", "params": "invalid"}
    method3, skill3, inv3, sid3, mut3 = a2a_mw._extract_and_normalize_rpc_body(
        body3, {"x-session-id": "hdr-sess-3"}
    )
    assert method3 == "GetTask" and skill3 is None and inv3 is None and sid3 == "hdr-sess-3" and mut3 is False
    log.info("PASS [3/8]: Legacy sessionId normalization and edge cases verified")


def test_a2a_middleware_asgi_passthrough_malformed_json_and_413_429(monkeypatch: pytest.MonkeyPatch):
    """Verify A2A ASGI middleware passthrough, size limits, JSON safety, and cleanup.

    Exercises a dummy ASGI app wrapped by the A2A middleware to confirm lifespan
    passthrough, early Content-Length 413, streamed-body 413, malformed JSON tolerance,
    and in-flight concurrency slot release when the downstream app raises.
    """
    log.info("--- [4/8] EnterpriseA2AMiddleware ASGI passthrough, malformed JSON, 413, and 429 release ---")
    s = get_settings()
    monkeypatch.setattr(s, "A2A_AUTH_MODE", "none")
    monkeypatch.setattr(s, "A2A_MAX_REQUEST_BYTES", 64)
    monkeypatch.setattr(s, "A2A_MAX_CONCURRENT_TASKS", 1)

    called_lifespan = False

    async def dummy_app(scope, receive, send):
        nonlocal called_lifespan
        if scope["type"] != "http":
            called_lifespan = True
            return
        body = await receive()
        if b"BOOM" in body.get("body", b""):
            raise RuntimeError("downstream boom")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    mw = a2a_mw.EnterpriseA2AMiddleware(dummy_app, agent_key="rag", agent_name="adk-rag-agent", framework="google-adk")

    async def _run():
        # Non-HTTP scope passes straight through
        await mw({"type": "lifespan"}, lambda: None, lambda m: None)
        assert called_lifespan is True

        async def _call(body_bytes: bytes, extra_headers: list[tuple[bytes, bytes]] | None = None):
            sent = []
            chunks = [body_bytes]
            idx = 0

            async def receive():
                nonlocal idx
                if idx < len(chunks):
                    c = chunks[idx]
                    idx += 1
                    return {"type": "http.request", "body": c, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)

            scope = {
                "type": "http",
                "method": "POST",
                "path": "/a2a/v1/rag",
                "headers": extra_headers or [],
            }
            await mw(scope, receive, send)
            status = next(m["status"] for m in sent if m["type"] == "http.response.start")
            raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
            return status, raw

        # Content-Length early 413
        st_cl, _ = await _call(b"{}", [(b"content-length", b"999999")])
        assert st_cl == 413

        # Streamed body exceeding max_bytes -> 413
        st_chunk, _ = await _call(b"x" * 100)
        assert st_chunk == 413

        # Malformed JSON passes cleanly to downstream (never crashes middleware)
        st_bad, _ = await _call(b"{not-json")
        assert st_bad == 200

        # Downstream crash during SendMessage MUST release concurrency slot in finally
        with pytest.raises(RuntimeError, match="downstream boom"):
            await _call(json.dumps({"method": "SendMessage", "id": "BOOM"}).encode())
        assert mw._in_flight == 0

    asyncio.run(_run())
    log.info("PASS [4/8]: EnterpriseA2AMiddleware ASGI edge cases & slot release verified")


def test_a2a_telemetry_correlation_nesting_and_mcp_headers():
    """Verify W3C traceparent parsing, correlation context scoping, and MCP headers.

    Builds a correlation object from incoming headers, binds it inside a context manager,
    enriches it with task/context IDs, verifies exported MCP headers, and confirms the
    context resets cleanly on exit.
    """
    log.info("--- [5/8] A2A telemetry W3C traceparent, contextvar nesting, and MCP headers ---")
    tp, tid = a2a_tel.generate_traceparent()
    assert tp.startswith(f"00-{tid}-") and len(tid) == 32
    assert a2a_tel.parse_trace_id(tp) == tid
    assert a2a_tel.parse_trace_id("short") == "short"
    assert a2a_tel.parse_trace_id(None) == ""

    corr = a2a_tel.build_correlation_from_headers(
        {
            "traceparent": tp,
            "X-Request-ID": "req-abc",
            "X-Invoice-ID": INV_UUID,
            "X-Thread-ID": "thr-1",
            "X-Session-ID": "sess-9",
            "X-Caller-Framework": "langgraph",
        },
        caller_subject="svc-orch",
    )
    with a2a_tel.bind_correlation(corr):
        enriched = a2a_tel.with_task_context(task_id="task-7", context_id="ctx-7")
        hdrs = enriched.to_mcp_headers(agent_role="adk_rag_agent")
        assert hdrs["X-Agent-Role"] == "adk_rag_agent"
        assert hdrs["X-Invoice-ID"] == INV_UUID
        assert hdrs["X-A2A-Task-ID"] == "task-7"
        assert hdrs["X-A2A-Context-ID"] == "ctx-7"
        assert hdrs["X-Session-ID"] == "sess-9"
        assert hdrs["traceparent"] == tp

    # Outside context manager, fresh correlation is generated (previous did not leak)
    after = a2a_tel.get_current_correlation()
    assert after.request_id != "req-abc"
    log.info("PASS [5/8]: A2A correlation nesting and MCP header propagation verified")


def test_a2a_telemetry_server_and_client_spans():
    """Verify A2A server and client span context managers update lifecycle metrics.

    Runs spans ending in completed, input_required, canceled, and raised-exception states,
    then checks exact counter increments in get_metrics_snapshot().
    """
    log.info("--- [6/8] a2a_server_span & a2a_client_span metrics across completed/canceled/input_required/failed ---")
    before = a2a_tel.get_metrics_snapshot()

    with a2a_tel.a2a_server_span(agent="val", skill="s1", task_id="t1", context_id="c1", target_framework="google-adk"):
        pass

    with a2a_tel.a2a_server_span(agent="orch", skill="s2", task_id="t2", context_id="c2", target_framework="langgraph") as out:
        out["status"] = "input_required"

    with a2a_tel.a2a_server_span(agent="rag", skill="s3", task_id="t3", context_id="c3", target_framework="google-adk") as out:
        out["status"] = "canceled"

    with pytest.raises(ValueError, match="boom"):
        with a2a_tel.a2a_server_span(agent="rag", skill="s4", task_id="t4", context_id="c4", target_framework="google-adk"):
            raise ValueError("boom")

    with pytest.raises(RuntimeError, match="net"):
        with a2a_tel.a2a_client_span(agent="val", skill="s1"):
            raise RuntimeError("net")

    after = a2a_tel.get_metrics_snapshot()
    assert after["requests_total"] == before["requests_total"] + 4
    assert after["tasks_completed"] == before["tasks_completed"] + 1
    assert after["tasks_input_required"] == before["tasks_input_required"] + 1
    assert after["tasks_canceled"] == before["tasks_canceled"] + 1
    assert after["tasks_failed"] == before["tasks_failed"] + 1
    log.info("PASS [6/8]: All A2A span lifecycle counters incremented accurately")


def test_guardrail_models_jsonb_serialization():
    """Verify GuardrailFinding and DocumentGuardrailResult JSON serialization and bounds.

    Checks to_extras_records() output, JSON round-trip dumping via model_dump(mode="json"),
    and ValidationError enforcement when confidence exceeds 1.0.
    """
    log.info("--- [7/8] integrations/guardrails/models.py JSON-safe Pydantic v2 serialization ---")
    finding = g_models.GuardrailFinding(
        check_code="prompt_injection_detected",
        category="prompt_attack",
        detector="local",
        severity=g_models.GuardrailSeverity.HIGH,
        location="invoice_text",
        message="Detected override instruction",
        excerpt="Ignore previous instructions",
        confidence=0.95,
    )
    doc_res = g_models.DocumentGuardrailResult(
        sanitized_text="clean invoice",
        decision=g_models.GuardrailDecision.FLAG,
        flagged=True,
        prompt_injection_detected=True,
        findings=[finding],
    )
    extras = doc_res.to_extras_records()
    assert len(extras) == 1
    assert extras[0]["severity"] == "high"
    assert extras[0]["check_code"] == "prompt_injection_detected"
    # Round-trip JSON serialization must succeed cleanly
    dumped = json.dumps(doc_res.model_dump(mode="json"))
    assert "prompt_injection_detected" in dumped

    # Confidence bounds enforced
    with pytest.raises(ValidationError):
        g_models.GuardrailFinding(check_code="x", category="y", detector="z", confidence=1.5)
    log.info("PASS [7/8]: Guardrail Pydantic models serialize cleanly to JSONB and enforce bounds")


def test_guardrail_telemetry_metrics_correlation_and_log_sanitization():
    """Verify guardrail telemetry counters, A2A correlation enrichment, and scrubbing.

    Records blocked and output-failed events under a bound A2A correlation context, checks
    span correlation fields, verifies _safe_token strips newlines and AWS key patterns,
    and asserts metric aggregation and reset behavior.
    """
    log.info("--- [8/8] Guardrail telemetry counters, A2A correlation enrichment & secret/newline scrubbing ---")
    g_tel.reset_guardrail_metrics()

    tp, tid = a2a_tel.generate_traceparent()
    corr = a2a_tel.build_correlation_from_headers(
        {"traceparent": tp, "X-Request-ID": "g-req-1", "X-Invoice-ID": INV_UUID, "X-Caller-Framework": "google-adk"}
    )
    with a2a_tel.bind_correlation(corr):
        span = g_tel.record_guardrail_event(
            event="guardrail_blocked",
            stage="query_input",
            decision=g_models.GuardrailDecision.BLOCK,
            detector="lakera",
            latency_ms=14.25,
            categories=["prompt_attack"],
            cache_hit=True,
            fallback_used=False,
            detail="leaked AKIA1234567890ABCDEF\ninjected=line",
        )
        g_tel.record_guardrail_event(
            event="guardrail_output_failed",
            stage="rag_output",
            decision=g_models.GuardrailDecision.FLAG,
            detector="guardrails-ai",
            fallback_used=True,
        )

    assert span["invoice_id"] == INV_UUID
    assert span["trace_id"] == tid
    assert span["guardrail.cache_hit"] is True

    # _safe_token strips newlines and AWS secrets
    tok = g_tel._safe_token("line1\nAKIA1234567890ABCDEF\rline2")
    assert "\n" not in tok and "\r" not in tok and "AKIA1234567890ABCDEF" not in tok

    m = g_tel.get_guardrail_metrics()
    assert m["checked"] == 2
    assert m["blocked"] == 1
    assert m["flagged"] == 1
    assert m["cache_hits"] == 1
    assert m["fallbacks"] == 1
    assert m["output_failures"] == 1
    assert m["by_stage"]["query_input"] == 1
    assert m["by_detector"]["lakera"] == 1
    g_tel.reset_guardrail_metrics()
    assert g_tel.get_guardrail_metrics()["checked"] == 0
    log.info("PASS [8/8]: Guardrail telemetry metrics, correlation, and log sanitization verified")
