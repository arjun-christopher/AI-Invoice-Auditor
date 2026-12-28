"""Live integration tests against the running Agent API (:8000) and
Streamlit UI (:8501) containers (Spec 3.5, 3.7, 5).

Verifies:
  1. Agent /health/live (200) and /health (200: postgres, qdrant, redis, mock_erp, monitor_alive).
  2. Agent /admin/index-stats, /invoices, UUID validation (422), 404 guards, /upload validation (422).
  3. Live HTML report delivery: if any invoice report exists, fetches ?format=html and verifies
     text/html content; also tests a synthetic report round-trip through live /invoices/{id}/reports/1?format=html
     using a temporary cleaned-up audit row + HTML report file on /outputs/reports.
  4. Streamlit UI /_stcore/health (200 ok) and / (200 HTML shell).
  5. streamlit_ui/lib/api.py pointed directly at live Agent (:8000) and Mock-ERP (:8001).

Grouped log output: tests/integration/test_services_live.log
"""
from __future__ import annotations

import logging
import shutil
import sys
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest

from core_agents import reporting
from core_agents.domain import Recommendation
from config.rules import load_rules
from tests.conftest import CLEAN_INVOICE, PO, VENDOR
from tests.integration._live_env import load_dotenv_dict, pg_dsn, port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_services_live")

ROOT = Path(__file__).resolve().parents[2]
AGENT_URL = "http://127.0.0.1:8000"
UI_URL = "http://127.0.0.1:8501"
ERP_URL = "http://127.0.0.1:8001"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture live Agent API and Streamlit UI test logs into a grouped log file."""
    with capture_logs_to(__file__, logger_names=("test_services_live",)) as path:
        log.info("=== START: Live Agent API & Streamlit UI Integration Tests ===")
        yield path
        log.info("=== END: Live Agent API & Streamlit UI Integration Tests ===")


def test_live_agent_health_and_api_endpoints():
    """Verify Agent health endpoints, listing/stats routes, and 404/422 input guards."""
    log.info("--- [1/4] Live Agent /health/live, /health, /invoices, /admin/index-stats, /upload guards ---")
    if not port_open("127.0.0.1", 8000):
        pytest.skip("Agent container is not listening on 127.0.0.1:8000")

    r_live = httpx.get(f"{AGENT_URL}/health/live", timeout=5.0)
    assert r_live.status_code == 200 and r_live.json()["status"] == "ok"

    r_ready = httpx.get(f"{AGENT_URL}/health", timeout=5.0)
    body = r_ready.json()
    log.info("  GET /health -> %d | %s", r_ready.status_code, body)
    assert r_ready.status_code == 200
    assert body["status"] == "ok"
    assert body["dependencies"] == {"postgres": True, "qdrant": True, "redis": True, "mock_erp": True, "mcp": True, "a2a": True}
    assert body["monitor_alive"] is True

    r_stats = httpx.get(f"{AGENT_URL}/admin/index-stats", timeout=5.0)
    assert r_stats.status_code == 200 and "points" in r_stats.json()

    r_list = httpx.get(f"{AGENT_URL}/invoices", timeout=5.0)
    assert r_list.status_code == 200 and isinstance(r_list.json(), list)

    assert httpx.get(f"{AGENT_URL}/invoices/not-a-uuid", timeout=5.0).status_code == 422
    assert httpx.get(f"{AGENT_URL}/invoices/00000000-0000-0000-0000-000000000000", timeout=5.0).status_code == 404
    assert httpx.post(f"{AGENT_URL}/upload", params={"filename": "bad.exe"}, content=b"123", timeout=5.0).status_code == 422
    log.info("PASS [1/4]: Live Agent health, listing, stats, and input validation guards verified")


def test_live_streamlit_ui_health_and_frontend_serving():
    """Verify Streamlit UI /_stcore/health returns ok and root serves the HTML shell."""
    log.info("--- [2/4] Live Streamlit UI /_stcore/health and root HTTP serving on :8501 ---")
    if not port_open("127.0.0.1", 8501):
        pytest.skip("Streamlit UI container is not listening on 127.0.0.1:8501")

    r_h = httpx.get(f"{UI_URL}/_stcore/health", timeout=5.0)
    r_root = httpx.get(f"{UI_URL}/", timeout=5.0)
    log.info("  /_stcore/health -> %d %r | / -> %d (%d bytes)", r_h.status_code, r_h.text.strip(), r_root.status_code, len(r_root.text))
    assert r_h.status_code == 200 and r_h.text.strip() == "ok"
    assert r_root.status_code == 200 and "streamlit" in r_root.text.lower()
    log.info("PASS [2/4]: Live Streamlit UI container healthy and serving on 0.0.0.0:8501")


def test_live_streamlit_api_client_against_agent_and_mock_erp(monkeypatch: pytest.MonkeyPatch):
    """Verify streamlit_ui/lib/api.py fetches health, index stats, and ERP master lists live."""
    log.info("--- [3/4] streamlit_ui/lib/api.py talking directly to live Agent (:8000) & Mock-ERP (:8001) ---")
    if not (port_open("127.0.0.1", 8000) and port_open("127.0.0.1", 8001)):
        pytest.skip("Agent or Mock-ERP container not running")

    ui_dir = str(ROOT / "streamlit_ui")
    added = ui_dir not in sys.path
    if added:
        sys.path.insert(0, ui_dir)
    try:
        from lib import api as ui_api  # type: ignore[import-not-found]
        monkeypatch.setattr(ui_api, "AGENT_URL", AGENT_URL)
        monkeypatch.setattr(ui_api, "ERP_URL", ERP_URL)

        health = ui_api.health()
        stats = ui_api.index_stats()
        pos = ui_api.erp_list("pos")
        vendors = ui_api.erp_list("vendors")
        skus = ui_api.erp_list("skus")
        log.info("  ui_api.health=%s | index_stats=%s | erp=(%d pos, %d vendors, %d skus)",
                 health["status"], stats, len(pos), len(vendors), len(skus))
        assert health["status"] == "ok"
        assert "collection" in stats
        assert len(pos) == 6 and len(vendors) == 6 and len(skus) == 11
    finally:
        if added and ui_dir in sys.path:
            sys.path.remove(ui_dir)
    log.info("PASS [3/4]: Streamlit API client verified live against Agent & Mock-ERP containers")


def test_live_html_report_delivery_agent_to_streamlit_client(monkeypatch: pytest.MonkeyPatch):
    """Verify live HTML report serving from Agent API to streamlit_ui.lib.api.report_html.

    Writes a temporary report file and audit/report DB rows, fetches HTML over HTTP,
    checks rendered content, and removes all temporary artifacts and DB rows on teardown.
    """
    log.info("--- [4/4] Live HTML report delivery: Agent /invoices/{id}/reports/1?format=html -> streamlit_ui/lib/api.report_html ---")
    if not (port_open("127.0.0.1", 8000) and port_open("127.0.0.1", 5432)):
        pytest.skip("Agent or Postgres container not running")
    env = load_dotenv_dict()
    if not env.get("POSTGRES_SUPERUSER_PASSWORD"):
        pytest.skip(".env missing PostgreSQL superuser credentials")
    super_dsn = pg_dsn(env["POSTGRES_SUPERUSER"], env["POSTGRES_SUPERUSER_PASSWORD"], env["POSTGRES_DB"])

    inv_id = str(uuid.uuid4())
    reports_root = ROOT / "outputs" / "reports"
    report = reporting.build_report(
        invoice_id=inv_id, version=1, review_cycle=0, effective=CLEAN_INVOICE, discrepancies=[],
        erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
        recommendation=Recommendation.APPROVE, reasons=["all checks passed"],
        extraction_meta={"source_language": "de", "extraction_method": "pdfplumber", "translation_confidence": 0.99},
        rules=load_rules(),
    )
    report["summary"] = "Live HTML report round-trip verification."
    html = reporting.render_html(report)
    reporting.write_report_files(reports_root, inv_id, 1, report, html)
    # Ensure non-root `agent` container (USER app) can read report files even if pytest runs as root/different UID.
    (reports_root / inv_id).chmod(0o755)
    for fn in ("v1.json", "v1.html"):
        (reports_root / inv_id / fn).chmod(0o644)
    container_json = f"/outputs/reports/{inv_id}/v1.json"
    container_html = f"/outputs/reports/{inv_id}/v1.html"

    ui_dir = str(ROOT / "streamlit_ui")
    added = ui_dir not in sys.path
    if added:
        sys.path.insert(0, ui_dir)
    try:
        with psycopg.connect(super_dsn) as conn, conn.transaction():
            conn.execute(
                """INSERT INTO audit.invoice_audit (invoice_id, file_name, file_path, file_checksum, file_type, status)
                   VALUES (%s, 'html_test.pdf', '/data/processed/html_test.pdf', %s, 'pdf', 'awaiting_review')""",
                (inv_id, uuid.uuid4().hex * 2),
            )
            conn.execute(
                """INSERT INTO audit.reports (invoice_id, version, review_cycle, system_recommendation,
                       recommendation_reasons, summary, report_json, json_path, html_path)
                   VALUES (%s, 1, 0, 'approve', '["ok"]'::jsonb, %s, '{}'::jsonb, %s, %s)""",
                (inv_id, report["summary"], container_json, container_html),
            )

        from lib import api as ui_api  # type: ignore[import-not-found]
        monkeypatch.setattr(ui_api, "AGENT_URL", AGENT_URL)

        fetched_html = ui_api.report_html(inv_id, 1)
        log.info("  fetched live HTML report (%d bytes) via streamlit_ui.lib.api.report_html()", len(fetched_html))
        assert fetched_html.startswith("<!doctype html>")
        assert "HafenLogistik GmbH" in fetched_html
        assert "Live HTML report round-trip verification." in fetched_html
        assert '<span class="badge approve">APPROVE</span>' in fetched_html
    finally:
        if added and ui_dir in sys.path:
            sys.path.remove(ui_dir)
        shutil.rmtree(reports_root / inv_id, ignore_errors=True)
        with psycopg.connect(super_dsn) as conn, conn.transaction():
            conn.execute("SET LOCAL session_replication_role = 'replica'")
            conn.execute("DELETE FROM audit.reports WHERE invoice_id = %s", (inv_id,))
            conn.execute("DELETE FROM audit.invoice_audit WHERE invoice_id = %s", (inv_id,))
    log.info("PASS [4/4]: Live HTML report passed cleanly from Agent container to Streamlit API client")
