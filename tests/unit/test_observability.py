"""Unit tests for Real-Time Observability (Langfuse Cloud OTel,
Prometheus /metrics, W3C traceparent correlation, Privacy Masking, Prompt
Lineage, and Prometheus/Grafana Provisioning Assets).

Covers:
  1. Fail-open initialization & zero-overhead no-op when disabled or keys unset.
  2. Privacy masking across ``masked``, ``metadata_only``, and ``full`` modes
     (AWS keys, Langfuse ``sk-lf-*``, DSNs, IBAN/email PII while preserving
     ``INV-*`` / ``PO-*`` / ``VEND-*`` / ``SKU-*`` business IDs + truncation).
  3. Langfuse v5 trace, span, generation, token/cost extraction, and online
     score recording (RAGAS Triad, translation confidence, guardrails, HITL).
  4. Prompt & persona SHA-256 content lineage helpers (``config/prompts.py``).
  5. W3C ``traceparent`` / ``X-Request-ID`` / ``X-Trace-ID`` propagation across
     FastAPI middleware (``agent``), ``ErpClient``, ``mock-erp``, A2A, and FastMCP.
  6. Prometheus ``GET /metrics``, ``GET /admin/observability-status``, and
     non-blocking ``observability`` section in ``GET /health`` (both ``agent``
     and ``mock-erp``).
  7. Static validation of ``deploy/observability/prometheus/{prometheus,alerts}.yml``
     and ``deploy/observability/grafana/`` provisioning + dashboard JSON.

Grouped log output: tests/unit/test_observability.log
"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from a2a_servers.common.telemetry import (
    a2a_client_span,
    a2a_server_span,
    bind_correlation,
    build_correlation_from_headers,
)
from api.routes import routes as routes_mod
from config import prompts as prompts_mod
from config.config import get_settings
from config.logging_utils import sanitize_log_message
from integrations import observability as obs
from integrations.guardrails.telemetry import record_guardrail_event
from mcp_servers.common.middleware import open_tool_span
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_observability")
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture test and observability logs into a per-module log file for this test suite."""
    with capture_logs_to(
        __file__,
        logger_names=("test_observability", "observability"),
    ) as path:
        log.info("=== START: Enterprise Observability Unit Tests ===")
        yield path
        log.info("=== END: Enterprise Observability Unit Tests ===")


@pytest.fixture(autouse=True)
def _clean_observability_state():
    """Reset global observability client state before and after each test case."""
    obs.reset_observability_for_tests(client=None, active=False)
    yield
    obs.reset_observability_for_tests(client=None, active=False)


class _FakeObservation:
    """In-memory handle returned by _FakeLangfuseClient.start_as_current_observation."""

    def __init__(self, record: dict[str, Any]) -> None:
        """Bind this handle to the mutable observation record dictionary."""
        self.record = record

    def update(self, **kwargs: Any) -> "_FakeObservation":
        """Append keyword updates to the underlying observation record and return self."""
        self.record.setdefault("updates", []).append(kwargs)
        return self


class _FakeLangfuseClient:
    """In-memory double matching the Langfuse SDK v5 public API."""

    def __init__(self) -> None:
        """Initialize empty observation/score logs and lifecycle flags."""
        self.observations: list[dict[str, Any]] = []
        self.scores: list[dict[str, Any]] = []
        self.flushed = False
        self.shut_down = False
        self._active_trace_id: str | None = None

    @contextmanager
    def start_as_current_observation(self, **kwargs: Any):
        """Record an observation, temporarily activate its trace ID, and yield a _FakeObservation."""
        rec = dict(kwargs)
        tc = kwargs.get("trace_context") or {}
        prev = self._active_trace_id
        if tc.get("trace_id"):
            self._active_trace_id = tc["trace_id"]
        self.observations.append(rec)
        try:
            yield _FakeObservation(rec)
        finally:
            self._active_trace_id = prev

    def get_current_trace_id(self) -> str | None:
        """Return the active trace ID from the innermost open observation context, if any."""
        return self._active_trace_id

    def get_trace_url(self, *, trace_id: str | None = None) -> str:
        """Build a synthetic Langfuse Cloud URL for the explicit or active trace ID."""
        tid = trace_id or self._active_trace_id or "none"
        return f"https://cloud.langfuse.com/trace/{tid}"

    def score_current_trace(self, **kwargs: Any) -> None:
        """Record an evaluation score attached to the currently active trace."""
        self.scores.append({"via": "current_trace", "trace_id": self._active_trace_id, **kwargs})

    def create_score(self, **kwargs: Any) -> None:
        """Record a standalone evaluation score created via create_score."""
        self.scores.append({"via": "create_score", **kwargs})

    def flush(self) -> None:
        """Mark pending telemetry buffers as flushed."""
        self.flushed = True

    def shutdown(self) -> None:
        """Mark the fake client as shut down."""
        self.shut_down = True


def test_fail_open_when_unconfigured_or_disabled(monkeypatch: pytest.MonkeyPatch):
    """Verify observability falls back to safe no-op mode when keys are missing or disabled.

    Checks both ``noop_unconfigured`` (enabled without credentials) and ``disabled``
    states, confirming trace/span/generation context managers and score recording succeed.
    """
    log.info("--- [1/8] Fail-open initialization when keys unset or LANGFUSE_ENABLED=false ---")
    s = get_settings()
    monkeypatch.setattr(s, "LANGFUSE_ENABLED", True)
    monkeypatch.setattr(s, "LANGFUSE_PUBLIC_KEY", "")
    monkeypatch.setattr(s, "LANGFUSE_SECRET_KEY", None)

    assert obs.init_observability(force=True) is False
    health = obs.observability_health()
    assert health["enabled"] is False
    assert health["ready"] is True
    assert health["mode"] == "noop_unconfigured"
    assert health["langfuse_configured"] is False
    assert health["metrics_enabled"] is True

    # Context managers and score helpers must execute cleanly with zero errors in no-op mode
    with obs.start_trace("invoice.ingest", session_id="inv-1", input_data={"x": 1}) as trace:
        assert len(trace.trace_id) == 32
        with obs.start_span("node.extract") as sp:
            sp.update(output={"ok": True})
        with obs.start_generation("llm.parsing", model="bedrock/amazon.nova-lite-v1:0") as gen:
            gen.finish_generation(served_model="bedrock/amazon.nova-lite-v1:0", output={"ok": True})
        obs.record_score("translation_confidence", 0.95)

    monkeypatch.setattr(s, "LANGFUSE_ENABLED", False)
    assert obs.init_observability(force=True) is False
    assert obs.observability_health()["mode"] == "disabled"
    log.info("PASS [1/8]: Fail-open no-op observability verified")


def test_privacy_masking_and_secret_redaction():
    """Verify payload masking modes and log sanitization redact secrets/PII while keeping IDs.

    Tests ``masked`` (secrets, PII, and >16 KB truncation), ``metadata_only`` (key names only),
    ``full`` (secrets still scrubbed), and ``sanitize_log_message`` credential redaction.
    """
    log.info("--- [2/8] Privacy masking (masked / metadata_only / full) and secret redaction ---")
    sensitive = {
        "prompt": (
            "Invoice INV-2025-001 for PO-1004 vendor VEND-01 SKU-99. "
            "AWS key AKIAIOSFODNN7EXAMPLE, langfuse sk-lf-1234567890abcdef, "
            "dsn postgresql://auditor:TopSecret99@postgres:5432/auditdb, "
            "contact alice.vendor@example.com IBAN DE89370400440532013000"
        ),
        "long_blob": "A" * 20_000,
    }

    # masked mode: strips secrets AND PII, preserves INV-/PO-/VEND-/SKU-, truncates > 16KB
    masked = obs.mask_observability_payload(data=sensitive, mode="masked")
    assert "AKIAIOSFODNN7EXAMPLE" not in masked["prompt"]
    assert "sk-lf-1234567890abcdef" not in masked["prompt"]
    assert "TopSecret99" not in masked["prompt"]
    assert "alice.vendor@example.com" not in masked["prompt"]
    assert "DE89370400440532013000" not in masked["prompt"]
    assert "INV-2025-001" in masked["prompt"]
    assert "PO-1004" in masked["prompt"]
    assert "VEND-01" in masked["prompt"]
    assert "SKU-99" in masked["prompt"]
    assert "truncated" in masked["long_blob"]

    # metadata_only mode: strips content completely, keeps key names only
    meta_only = obs.mask_observability_payload(data=sensitive, mode="metadata_only")
    assert meta_only["_redacted"] == "metadata_only"
    assert "prompt" in meta_only["_keys"]

    # full mode: still NEVER leaks secrets
    full_mode = obs.mask_observability_payload(data=sensitive, mode="full")
    assert "AKIAIOSFODNN7EXAMPLE" not in full_mode["prompt"]
    assert "sk-lf-1234567890abcdef" not in full_mode["prompt"]
    assert "TopSecret99" not in full_mode["prompt"]

    # Logging sanitizer also redacts Langfuse & Grafana keys
    log_line = sanitize_log_message(
        "LANGFUSE_SECRET_KEY=sk-lf-abcdef1234567890 GRAFANA_ADMIN_PASSWORD=supersecret"
    )
    assert "sk-lf-abcdef1234567890" not in log_line
    assert "supersecret" not in log_line
    log.info("PASS [2/8]: Secret redaction, PII masking, and truncation verified")


def test_langfuse_trace_span_generation_and_scores_with_mock_client(monkeypatch: pytest.MonkeyPatch):
    """Exercise nested trace, MCP, LLM generation, A2A, guardrail, and score recording.

    Injects ``_FakeLangfuseClient`` and a stub ``langfuse.propagate_attributes`` context
    manager, then verifies emitted observation names, propagated attributes, token usage
    extraction, online scores, health counters, and clean flush/shutdown.
    """
    log.info("--- [3/8] Langfuse v5 traces, nested spans, generations, scores & protocol hooks ---")
    fake = _FakeLangfuseClient()
    obs.reset_observability_for_tests(client=fake, active=True)

    # Stub langfuse.propagate_attributes if langfuse isn't installed in bare host env
    attr_calls: list[dict[str, Any]] = []

    @contextmanager
    def _fake_propagate(**kwargs: Any):
        attr_calls.append(kwargs)
        yield

    import sys
    import types

    if "langfuse" not in sys.modules:
        fake_mod = types.ModuleType("langfuse")
        fake_mod.propagate_attributes = _fake_propagate  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "langfuse", fake_mod)
    else:
        monkeypatch.setattr(sys.modules["langfuse"], "propagate_attributes", _fake_propagate)

    tid = "a" * 32
    with obs.start_trace(
        "invoice.ingest",
        session_id="inv-123",
        user_id="system:monitor",
        tags=["ingestion", "pdf"],
        metadata={"invoice_id": "inv-123"},
        input_data={"file": "INV_DE_004.pdf"},
        trace_id=tid,
    ) as trace:
        assert trace.trace_id == tid
        assert obs.get_current_trace_id() == tid
        assert obs.get_trace_url(tid) == f"https://cloud.langfuse.com/trace/{tid}"

        with open_tool_span(
            server="mcp-document",
            tool="doc.translate_to_english",
            agent_role="translation_agent",
            trace_id=tid,
            invoice_id="inv-123",
        ):
            with obs.start_generation(
                "llm.translation",
                model="bedrock/amazon.nova-lite-v1:0",
                input_data=[{"role": "user", "content": "Translate INV-001"}],
                model_parameters={"temperature": 0.0, "max_tokens": 1024},
            ) as gen:
                fake_resp = SimpleNamespace(
                    usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45, total_tokens=165)
                )
                usage, _ = obs.extract_usage_and_cost(fake_resp, "bedrock/amazon.nova-lite-v1:0")
                assert usage == {"input": 120, "output": 45, "total": 165}
                gen.finish_generation(
                    served_model="bedrock/amazon.nova-lite-v1:0",
                    output="Translated INV-001",
                    usage=usage,
                    cost_usd=0.00042,
                    failover=False,
                )

        with a2a_client_span(agent="adk-validation-agent", skill="validate_invoice", invoice_id="inv-123"):
            with a2a_server_span(
                agent="adk-validation-agent",
                skill="validate_invoice",
                task_id="t-1",
                context_id="c-1",
                target_framework="google-adk",
                invoice_id="inv-123",
            ):
                pass

        record_guardrail_event(
            event="guardrail_flagged",
            stage="document_input",
            decision="flag",
            detector="local_scanner",
            categories=["prompt_attack"],
            latency_ms=1.4,
            invoice_id="inv-123",
            trace_id=tid,
        )

        obs.record_score("rag_faithfulness", 0.92)
        obs.record_score("rag_reflection_passed", True)
        obs.record_score("hitl_decision", "approved", comment="looks good")

    # Verify every protocol span, propagated trace attribute, and online score was recorded
    names = [o["name"] for o in fake.observations]
    assert "invoice.ingest" in names
    assert "mcp.doc.translate_to_english" in names
    assert "llm.translation" in names
    assert "a2a.client.adk-validation-agent.validate_invoice" in names
    assert "a2a.server.adk-validation-agent" in names
    assert "guardrail.document_input" in names

    assert attr_calls and attr_calls[0]["session_id"] == "inv-123"
    assert attr_calls[0]["user_id"] == "system:monitor"

    score_names = {s["name"] for s in fake.scores}
    assert {"guardrail_verdict", "rag_faithfulness", "rag_reflection_passed", "hitl_decision"} <= score_names

    health = obs.observability_health()
    assert health["enabled"] is True
    assert health["active_traces_exported"] >= 1
    assert health["generations_recorded"] >= 1
    assert health["scores_recorded"] >= 4
    assert health["export_errors"] == 0

    obs.shutdown_observability()
    assert fake.flushed is True
    assert fake.shut_down is True
    log.info("PASS [3/8]: Full Langfuse v5 trace hierarchy, protocol hooks, and scores verified")


def test_prompt_and_persona_version_lineage():
    """Verify 8-hex-char SHA-256 prompt/persona version hashes and thread-local lineage capture.

    Confirms unknown names return ``"unknown"`` and that rendering a persona and prompt
    populates ``last_prompt_lineage()`` with matching names and hashes.
    """
    log.info("--- [4/8] Prompt & persona SHA-256 content lineage hashes ---")
    pv = prompts_mod.prompt_version("translation")
    perv = prompts_mod.persona_version("translator")
    assert len(pv) == 8 and all(c in "0123456789abcdef" for c in pv)
    assert len(perv) == 8 and all(c in "0123456789abcdef" for c in perv)
    assert prompts_mod.prompt_version("nonexistent_prompt_xyz") == "unknown"
    assert prompts_mod.persona_version("nonexistent_persona_xyz") == "unknown"

    # Calling render/persona records thread-local lineage automatically
    s = get_settings()
    orig_mcp = s.MCP_ENABLED
    try:
        s.MCP_ENABLED = False
        _ = prompts_mod.persona("translator")
        _ = prompts_mod.render("translation", source_language="German", text="Rechnung 100 EUR")
        lineage = prompts_mod.last_prompt_lineage()
        assert lineage["prompt_name"] == "translation"
        assert lineage["prompt_version"] == pv
        assert lineage["persona_name"] == "translator"
        assert lineage["persona_version"] == perv
    finally:
        s.MCP_ENABLED = orig_mcp
    log.info("PASS [4/8]: Prompt/persona version lineage verified (%s / %s)", pv, perv)


def test_agent_metrics_admin_status_and_health_endpoints(monkeypatch: pytest.MonkeyPatch):
    """Verify agent ``/health``, ``/admin/observability-status``, and ``/metrics`` endpoints.

    Mounts ``_AccessLogMiddleware`` and the API router on a test FastAPI app, emits sample
    invoice/LLM/RAG/HITL metrics, checks W3C ``traceparent`` to ``X-Trace-ID`` echo, ensures
    admin status omits secrets, and asserts expected Prometheus metric families are exposed.
    """
    log.info("--- [5/8] Agent GET /metrics, GET /admin/observability-status, GET /health & X-Trace-ID ---")
    import importlib.util

    # Dynamically load main.py to grab _AccessLogMiddleware without starting the full server
    spec = importlib.util.spec_from_file_location("agent_main_obs_test", ROOT / "main.py")
    assert spec and spec.loader
    agent_main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent_main)
    _AccessLogMiddleware = agent_main._AccessLogMiddleware

    app = FastAPI()
    app.add_middleware(_AccessLogMiddleware)
    app.include_router(routes_mod.router)
    app.state.monitor = SimpleNamespace(is_alive=lambda: True)
    app.state.email_monitor = None
    monkeypatch.setattr(
        routes_mod,
        "check_dependencies",
        lambda: {"postgres": True, "qdrant": True, "redis": True, "mock_erp": True},
    )

    obs.observe_invoice(status="awaiting_review", recommendation="manual_review", source_language="de")
    obs.observe_llm(
        task="translation",
        model_served="bedrock/amazon.nova-lite-v1:0",
        outcome="ok",
        failover=False,
        duration_seconds=0.85,
        usage={"input": 100, "output": 50},
        cost_usd=0.0002,
    )
    obs.observe_rag_query(route="rag", answer_source="rag", cache_hit=False, low_confidence=False)
    obs.observe_rag_score(metric="faithfulness", score=0.91)
    obs.observe_hitl_decision(action="approve")

    with TestClient(app) as client:
        incoming_tid = "b" * 32
        r_health = client.get(
            "/health",
            headers={
                "traceparent": f"00-{incoming_tid}-1234567890abcdef-01",
                "X-Request-ID": "req-obs-001",
            },
        )
        assert r_health.status_code == 200
        assert r_health.headers.get("X-Trace-ID") == incoming_tid
        assert r_health.headers.get("X-Request-ID") == "req-obs-001"
        body = r_health.json()
        assert body["status"] == "ok"
        assert "observability" in body and body["observability"]["ready"] is True

        r_admin = client.get("/admin/observability-status")
        assert r_admin.status_code == 200
        admin_body = r_admin.json()
        assert "langfuse_base_url" in admin_body
        assert "secret" not in json.dumps(admin_body).lower()

        r_metrics = client.get("/metrics")
        assert r_metrics.status_code == 200
        text = r_metrics.text
        for metric_name in (
            "invoice_auditor_http_requests_total",
            "invoice_auditor_http_request_duration_seconds",
            "invoice_auditor_invoices_processed_total",
            "invoice_auditor_llm_calls_total",
            "invoice_auditor_llm_tokens_total",
            "invoice_auditor_rag_queries_total",
            "invoice_auditor_rag_reflection_score",
            "invoice_auditor_hitl_decisions_total",
        ):
            assert metric_name in text, f"Missing metric {metric_name} in /metrics"

    log.info("PASS [5/8]: Agent /metrics, /admin/observability-status, /health & W3C trace header propagation verified")


def test_erp_client_propagates_w3c_traceparent(monkeypatch: pytest.MonkeyPatch):
    """Verify ErpClient injects bound W3C ``traceparent`` and ``X-Request-ID`` headers.

    Replaces the underlying HTTP ``get`` method with a header-capturing stub, binds an
    inbound correlation context, calls ``get_po()``, and validates outbound headers.
    """
    log.info("--- [6/8] ErpClient propagates W3C traceparent & X-Request-ID to mock-erp ---")
    from integrations.erp_client import ErpClient

    captured_headers: dict[str, str] = {}

    class _FakeResp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"po_number": "PO-1004", "vendor_id": "V001", "line_items": []}

    client = ErpClient(base_url="http://mock-erp:8000", timeout=2.0)

    def _fake_get(path: str, headers: dict[str, str] | None = None, **_: Any):
        captured_headers.update(headers or {})
        return _FakeResp()

    monkeypatch.setattr(client._client, "get", _fake_get)
    corr = build_correlation_from_headers(
        {"traceparent": f"00-{'c' * 32}-abcdef0123456789-01", "x-request-id": "req-erp-77"}
    )
    with bind_correlation(corr):
        po = client.get_po("PO-1004")

    client.close()
    assert po is not None and po["po_number"] == "PO-1004"
    assert captured_headers.get("traceparent", "").startswith(f"00-{'c' * 32}-")
    assert captured_headers.get("X-Request-ID") == "req-erp-77"
    log.info("PASS [6/8]: ErpClient W3C traceparent propagation verified")


def test_mock_erp_metrics_and_trace_headers(monkeypatch: pytest.MonkeyPatch):
    """Verify mock-erp echoes W3C trace headers on 404 responses and exposes ``/metrics``.

    Loads ``mock_erp/main.py`` with stubbed database hooks, sends a request with W3C
    ``traceparent`` and ``X-Request-ID`` headers, and asserts ``service="mock-erp"`` metrics.
    """
    log.info("--- [7/8] mock-erp GET /metrics and W3C X-Trace-ID header echo ---")
    import sys

    mock_erp_dir = str(ROOT / "mock_erp")
    if mock_erp_dir not in sys.path:
        sys.path.insert(0, mock_erp_dir)
    import importlib

    spec = importlib.util.spec_from_file_location("mock_erp_main_obs_test", ROOT / "mock_erp" / "main.py")
    assert spec and spec.loader
    erp_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(erp_mod)
    monkeypatch.setattr(erp_mod.db, "open_pool", lambda: None)
    monkeypatch.setattr(erp_mod.db, "close_pool", lambda: None)
    monkeypatch.setattr(erp_mod.db, "ping", lambda: True)
    monkeypatch.setattr(erp_mod.db, "fetch_po", lambda po: None)

    with TestClient(erp_mod.app) as client:
        tid = "d" * 32
        r_po = client.get(
            "/po/PO-MISSING",
            headers={"traceparent": f"00-{tid}-0123456789abcdef-01", "X-Request-ID": "req-erp-404"},
        )
        assert r_po.status_code == 404
        assert r_po.headers.get("X-Trace-ID") == tid
        assert r_po.headers.get("X-Request-ID") == "req-erp-404"

        r_metrics = client.get("/metrics")
        assert r_metrics.status_code == 200
        assert "invoice_auditor_http_requests_total" in r_metrics.text
        assert 'service="mock-erp"' in r_metrics.text
    log.info("PASS [7/8]: mock-erp /metrics and X-Trace-ID echo verified")


def test_prometheus_and_grafana_provisioning_assets():
    """Statically validate Prometheus scrape configs, alert rules, and Grafana provisioning.

    Parses YAML and JSON files under ``deploy/observability/`` and asserts required scrape
    targets, all 6 SLO alert rules, default Prometheus datasource, and dashboard panel count.
    """
    log.info("--- [8/8] Static validation of Prometheus configs, SLO alert rules & Grafana dashboards ---")
    prom_cfg_path = ROOT / "deploy/observability/prometheus/prometheus.yml"
    alerts_path = ROOT / "deploy/observability/prometheus/alerts.yml"
    ds_path = ROOT / "deploy/observability/grafana/provisioning/datasources/prometheus.yml"
    dash_prov_path = ROOT / "deploy/observability/grafana/provisioning/dashboards/dashboards.yml"
    dash_json_path = ROOT / "deploy/observability/grafana/dashboards/ai_invoice_auditor_overview.json"

    for p in (prom_cfg_path, alerts_path, ds_path, dash_prov_path, dash_json_path):
        assert p.is_file(), f"Missing observability asset: {p}"

    prom_cfg = yaml.safe_load(prom_cfg_path.read_text(encoding="utf-8"))
    job_names = {j["job_name"] for j in prom_cfg["scrape_configs"]}
    assert {"agent", "mock-erp", "prometheus"} <= job_names
    targets = [
        t
        for j in prom_cfg["scrape_configs"]
        for sc in j.get("static_configs", [])
        for t in sc.get("targets", [])
    ]
    assert "agent:8000" in targets and "mock-erp:8000" in targets

    alerts = yaml.safe_load(alerts_path.read_text(encoding="utf-8"))
    alert_names = {r["alert"] for g in alerts["groups"] for r in g["rules"]}
    assert {
        "InvoiceAuditorTargetDown",
        "InvoiceAuditorHighHttp5xxRate",
        "InvoiceAuditorHighQueryLatencyP95",
        "InvoiceAuditorLLMFailoverSpike",
        "InvoiceAuditorLowRAGQuality",
        "InvoiceAuditorGuardrailBlockSpike",
    } <= alert_names

    ds_cfg = yaml.safe_load(ds_path.read_text(encoding="utf-8"))
    assert ds_cfg["datasources"][0]["url"] == "http://prometheus:9090"
    assert ds_cfg["datasources"][0]["isDefault"] is True

    dash_cfg = yaml.safe_load(dash_prov_path.read_text(encoding="utf-8"))
    assert dash_cfg["providers"][0]["options"]["path"] == "/var/lib/grafana/dashboards"

    dashboard = json.loads(dash_json_path.read_text(encoding="utf-8"))
    assert dashboard["uid"] == "ai-invoice-auditor-overview"
    assert len(dashboard["panels"]) >= 15
    log.info("PASS [8/8]: Prometheus config, 6 SLO alert rules, and Grafana provisioning/dashboard validated")


def test_no_spurious_langfuse_active_span_warnings_outside_otel_context(caplog: pytest.LogCaptureFixture):
    """Verify real-OTel clients are not queried for active spans before a root span is opened.

    Langfuse SDK v5 logs ``Context error: No active span in current context`` whenever
    ``get_current_trace_id()`` or ``score_current_trace()`` runs with ``INVALID_SPAN``.
    Confirms our OTel guard prevents those calls when no span is active while still
    preserving explicit ``trace_id`` score creation and active-span lookups.
    """
    log.info("--- [9/9] Zero spurious Langfuse 'No active span in current context' warnings ---")
    calls: list[str] = []

    class _OtelStrictLangfuseClient(_FakeLangfuseClient):
        def _get_current_otel_span(self):
            calls.append("_get_current_otel_span")
            return None

        def get_current_trace_id(self) -> str | None:
            calls.append("get_current_trace_id")
            return super().get_current_trace_id()

        def score_current_trace(self, **kwargs: Any) -> None:
            calls.append("score_current_trace")
            super().score_current_trace(**kwargs)

    strict = _OtelStrictLangfuseClient()
    obs.reset_observability_for_tests(client=strict, active=True)

    with caplog.at_level(logging.WARNING, logger="langfuse"):
        # No active OTel span: get_current_trace_id & standalone record_score must NOT hit OTel-warning SDK methods
        tid = obs.get_current_trace_id()
        assert len(tid) == 32
        obs.record_score("orphan_score", 1.0)
        assert calls == []
        assert strict.scores == []

        # Explicit trace_id still creates a score via create_score()
        obs.record_score("explicit_score", 0.9, trace_id="e" * 32)
        assert len(strict.scores) == 1
        assert strict.scores[0]["via"] == "create_score"

        # Root start_trace + nested start_span + guardrail span run cleanly with zero warnings
        with obs.start_trace("email.ingest", session_id="acct-1") as tr:
            assert len(tr.trace_id) == 32
            obs.record_guardrail_span(
                {
                    "guardrail.stage": "email_ingestion",
                    "guardrail.decision": "flag",
                    "guardrail.detector": "lakera",
                    "guardrail.categories": ["moderated_content"],
                }
            )

    langfuse_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("langfuse") and "No active span" in r.getMessage()
    ]
    assert langfuse_warnings == []
    assert calls == []
    log.info("PASS [9/9]: Active OTel span guard prevents spurious Langfuse context warnings")


def test_traceparent_propagation_and_background_poll_span_suppression():
    """Verify remote traceparent attaches parent_span_id across HTTP hops and doc.scan_incoming is suppressed."""
    assert obs._should_export_span(SimpleNamespace(name="doc.scan_incoming")) is False
    assert obs._should_export_span(SimpleNamespace(name="mcp.doc.scan_incoming")) is False
    assert obs._should_export_span(SimpleNamespace(name="tools/list")) is False
    assert obs._should_export_span(SimpleNamespace(name="audit_assistant.query")) is True
    assert obs._should_export_span(SimpleNamespace(name="a2a.server.adk-rag-agent")) is True
    assert obs._should_export_span(SimpleNamespace(name="guardrail.query_input")) is True

    tid = "a" * 32
    sid = "b" * 16
    assert obs.parse_traceparent(f"00-{tid}-{sid}-01") == (tid, sid)
    assert obs.parse_traceparent("invalid") == (None, None)

    class _RemoteOtelFakeClient(_FakeLangfuseClient):
        def _get_current_otel_span(self):
            return None

    fake = _RemoteOtelFakeClient()
    obs.reset_observability_for_tests(client=fake, active=True)

    # Background doc.scan_incoming must NOT create a Langfuse span
    with open_tool_span(
        server="document",
        tool="doc.scan_incoming",
        agent_role="monitor_agent",
        trace_id=tid,
        invoice_id="-",
        traceparent=f"00-{tid}-{sid}-01",
    ):
        pass
    assert fake.observations == []

    # Real MCP tool attaches incoming trace_id + parent_span_id when no active OTel span exists
    with open_tool_span(
        server="rag",
        tool="rag.contextualize_and_route",
        agent_role="adk_rag_agent",
        trace_id=tid,
        invoice_id="-",
        traceparent=f"00-{tid}-{sid}-01",
    ):
        pass
    assert len(fake.observations) == 1
    assert fake.observations[0]["name"] == "mcp.rag.contextualize_and_route"
    assert fake.observations[0]["trace_context"] == {"trace_id": tid, "parent_span_id": sid}

    # Exiting a root trace flushes Langfuse spans automatically
    assert fake.flushed is False
    with obs.start_trace("audit_assistant.query", trace_id=tid):
        pass
    assert fake.flushed is True
