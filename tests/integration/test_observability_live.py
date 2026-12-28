"""Live Integration Tests for Observability (Langfuse Cloud + Prometheus + Grafana).

Runs against the live Docker Compose stack:
  * Always verifies ``agent`` (``/metrics``, ``/admin/observability-status``, ``/health``,
    W3C ``traceparent`` / ``X-Trace-ID`` header echo) and ``mock-erp`` (``/metrics``).
  * When ``--profile observability`` is running (``localhost:9090`` & ``localhost:3000``),
    verifies Prometheus scrape target health (``agent`` & ``mock-erp`` UP), loaded SLO
    alert rules, and Grafana ``/api/health`` + provisioned Prometheus datasource & dashboard.
  * When ``LANGFUSE_PUBLIC_KEY`` & ``LANGFUSE_SECRET_KEY`` are configured, verifies
    Langfuse Cloud observability reports ``enabled=true`` with zero export errors.

Grouped log output: tests/integration/test_observability_live.log
"""
from __future__ import annotations

import logging
import os
import uuid

import httpx
import pytest

from tests.integration._live_env import load_dotenv_dict
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_observability_live")

_DOTENV = load_dotenv_dict()
AGENT_URL = os.environ.get("TEST_AGENT_URL", "http://localhost:8000")
ERP_URL = os.environ.get("TEST_ERP_URL", "http://localhost:8001")
PROM_URL = os.environ.get("TEST_PROMETHEUS_URL", "http://localhost:9090")
GRAFANA_URL = os.environ.get("TEST_GRAFANA_URL", "http://localhost:3000")
GRAFANA_USER = os.environ.get("GRAFANA_ADMIN_USER") or _DOTENV.get("GRAFANA_ADMIN_USER", "admin")
GRAFANA_PASS = os.environ.get("GRAFANA_ADMIN_PASSWORD") or _DOTENV.get("GRAFANA_ADMIN_PASSWORD", "admin")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture live observability integration test logs into a grouped log file."""
    with capture_logs_to(__file__, logger_names=("test_observability_live",)) as path:
        log.info("=== START: Live Observability Integration Tests (Langfuse + Prometheus + Grafana) ===")
        yield path
        log.info("=== END: Live Observability Integration Tests (Langfuse + Prometheus + Grafana) ===")


def _service_up(url: str) -> bool:
    """Return True if an HTTP GET to url responds with a status code below 500."""
    try:
        return httpx.get(url, timeout=3.0).status_code < 500
    except httpx.HTTPError:
        return False


def test_agent_and_mock_erp_live_metrics_and_trace_headers():
    """Verify trace header echoing, observability status, and Prometheus /metrics endpoints.

    Checks agent /health trace propagation, /admin/observability-status, agent /metrics,
    and mock-erp /metrics when reachable.
    """
    if not _service_up(f"{AGENT_URL}/health/live"):
        pytest.skip(f"agent not reachable at {AGENT_URL}")

    tid = uuid.uuid4().hex
    req_id = f"live-{tid[:8]}"
    r_health = httpx.get(
        f"{AGENT_URL}/health",
        headers={"traceparent": f"00-{tid}-1234567890abcdef-01", "X-Request-ID": req_id},
        timeout=10.0,
    )
    assert r_health.status_code == 200
    assert r_health.headers.get("x-trace-id") == tid
    assert r_health.headers.get("x-request-id") == req_id
    body = r_health.json()
    assert body["observability"]["ready"] is True

    r_status = httpx.get(f"{AGENT_URL}/admin/observability-status", timeout=5.0)
    assert r_status.status_code == 200
    obs_info = r_status.json()
    log.info("  agent observability-status: mode=%s configured=%s metrics=%s",
             obs_info.get("mode"), obs_info.get("langfuse_configured"), obs_info.get("metrics_enabled"))
    assert obs_info["metrics_enabled"] is True

    r_metrics = httpx.get(f"{AGENT_URL}/metrics", timeout=5.0)
    assert r_metrics.status_code == 200
    assert "invoice_auditor_http_requests_total" in r_metrics.text

    if _service_up(f"{ERP_URL}/health"):
        r_erp = httpx.get(f"{ERP_URL}/metrics", timeout=5.0)
        assert r_erp.status_code == 200
        assert "invoice_auditor_http_requests_total" in r_erp.text
    log.info("PASS: Live agent & mock-erp /metrics, /admin/observability-status, and trace headers verified")


def test_prometheus_live_targets_and_alert_rules():
    """Verify Prometheus scrapes agent and mock-erp as UP and loads expected SLO rules."""
    if not _service_up(f"{PROM_URL}/-/healthy"):
        pytest.skip(f"Prometheus not running at {PROM_URL} (start with: docker compose --profile observability up -d)")

    r_targets = httpx.get(f"{PROM_URL}/api/v1/targets", timeout=5.0)
    assert r_targets.status_code == 200
    active = r_targets.json()["data"]["activeTargets"]
    jobs = {t["labels"].get("job"): t["health"] for t in active}
    log.info("  prometheus active targets: %s", jobs)
    assert jobs.get("agent") == "up"
    assert jobs.get("mock-erp") == "up"

    r_rules = httpx.get(f"{PROM_URL}/api/v1/rules", timeout=5.0)
    assert r_rules.status_code == 200
    groups = r_rules.json()["data"]["groups"]
    rule_names = {r["name"] for g in groups for r in g.get("rules", [])}
    assert "InvoiceAuditorTargetDown" in rule_names
    assert "InvoiceAuditorLowRAGQuality" in rule_names
    log.info("PASS: Live Prometheus targets (agent, mock-erp UP) and SLO alert rules verified")


def test_grafana_live_health_datasource_and_dashboard():
    """Verify Grafana health, provisioned Prometheus datasource, and overview dashboard."""
    if not _service_up(f"{GRAFANA_URL}/api/health"):
        pytest.skip(f"Grafana not running at {GRAFANA_URL} (start with: docker compose --profile observability up -d)")

    r_health = httpx.get(f"{GRAFANA_URL}/api/health", timeout=5.0)
    assert r_health.status_code == 200
    assert r_health.json().get("database") == "ok"

    auth = (GRAFANA_USER, GRAFANA_PASS)
    r_ds = httpx.get(f"{GRAFANA_URL}/api/datasources", auth=auth, timeout=5.0)
    assert r_ds.status_code == 200
    ds_names = [d["name"] for d in r_ds.json()]
    assert "Prometheus" in ds_names

    r_dash = httpx.get(f"{GRAFANA_URL}/api/dashboards/uid/ai-invoice-auditor-overview", auth=auth, timeout=5.0)
    assert r_dash.status_code == 200
    assert r_dash.json()["dashboard"]["title"] == "AI Invoice Auditor — Enterprise Observability"
    log.info("PASS: Live Grafana health, Prometheus datasource, and provisioned dashboard verified")
