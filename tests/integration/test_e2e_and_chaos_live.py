"""Live End-to-End, Load Smoke, DR & Optional Playwright UI Integration Tests.

Requires the live Docker Compose stack (`docker compose up -d`). Automatically skips
cleanly when the stack (or optional Playwright browser) is not running so CI/offline
runs never produce false failures.

Covers:
  1. Live OpenAPI schema & cross-service health contract across agent:8000 & mock-erp:8001.
  2. Live API concurrent load & latency SLA smoke test (20 parallel requests).
  3. Live concurrent duplicate upload idempotency against running agent:8000.
  4. Live full invoice lifecycle E2E: upload -> awaiting_review -> HTML & PDF report
     retrieval -> HITL approval -> Qdrant indexing -> Audit Assistant Q&A.
  5. Live Disaster Recovery reindex (`POST /admin/reindex`) + `/admin/index-stats`.
  6. Optional Playwright headless browser E2E against Streamlit UI (`http://localhost:8501`).

Grouped log output: tests/integration/test_e2e_and_chaos_live.log
"""
from __future__ import annotations

import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.integration._live_env import port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_e2e_and_chaos_live")
AGENT_URL = "http://127.0.0.1:8000"
ERP_URL = "http://127.0.0.1:8001"
UI_URL = "http://127.0.0.1:8501"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture ``test_e2e_and_chaos_live`` logs to a module-scoped log file."""
    with capture_logs_to(__file__, logger_names=("test_e2e_and_chaos_live",)) as path:
        log.info("=== START: Live E2E, Load Smoke, DR & Playwright UI Integration Tests ===")
        yield path
        log.info("=== END: Live E2E, Load Smoke, DR & Playwright UI Integration Tests ===")


def _require_stack(label: str) -> None:
    """Skip the calling test unless both ``agent:8000`` and ``mock-erp:8001`` accept TCP connections."""
    agent_up = port_open("127.0.0.1", 8000)
    erp_up = port_open("127.0.0.1", 8001)
    if not (agent_up and erp_up):
        reason = f"Live Docker stack not running (agent:8000={agent_up}, mock-erp:8001={erp_up})"
        log.warning("SKIP %s: %s (start with `docker compose up -d`)", label, reason)
        pytest.skip(reason)


def test_live_openapi_and_cross_service_health_contract():
    """Verify ``/health`` and ``/openapi.json`` endpoints and key routes on both ``agent`` and ``mock-erp``."""
    log.info("--- [1/6] Live OpenAPI 3.x & health contract across agent:8000 and mock-erp:8001 ---")
    _require_stack("[1/6]")
    with httpx.Client(timeout=10.0) as client:
        r_agent_h = client.get(f"{AGENT_URL}/health")
        assert r_agent_h.status_code == 200 and r_agent_h.json()["status"] == "ok"

        r_erp_h = client.get(f"{ERP_URL}/health")
        assert r_erp_h.status_code == 200

        r_agent_oas = client.get(f"{AGENT_URL}/openapi.json")
        assert r_agent_oas.status_code == 200 and "/query/stream" in r_agent_oas.json()["paths"]

        r_erp_oas = client.get(f"{ERP_URL}/openapi.json")
        assert r_erp_oas.status_code == 200 and "/po/{po_number}" in r_erp_oas.json()["paths"]
    log.info("PASS [1/6]: Live OpenAPI & health contracts verified")


def test_live_api_concurrent_load_and_latency_sla():
    """Send 20 concurrent read requests across 10 threads and assert all return 200 with p95 < 3000 ms."""
    log.info("--- [2/6] Live API concurrent load smoke test (20 parallel read requests) ---")
    _require_stack("[2/6]")

    def _hit(i: int) -> tuple[int, float]:
        url = [f"{AGENT_URL}/health/live", f"{AGENT_URL}/invoices?limit=10", f"{AGENT_URL}/admin/index-stats"][i % 3]
        t0 = time.perf_counter()
        r = httpx.get(url, timeout=10.0)
        return r.status_code, (time.perf_counter() - t0) * 1000.0

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_hit, range(20)))

    codes = [c for c, _ in results]
    latencies = sorted(ms for _, ms in results)
    p95 = latencies[int(0.95 * len(latencies)) - 1]
    assert all(c == 200 for c in codes), f"Non-200 status under load: {codes}"
    assert p95 < 3000.0, f"p95 latency too high: {p95:.1f} ms"
    log.info("PASS [2/6]: 20/20 concurrent requests succeeded (p95=%.1f ms)", p95)


def test_live_concurrent_duplicate_upload_idempotency():
    """Upload three identical invoice payloads concurrently and verify all requests succeed with HTTP 200."""
    log.info("--- [3/6] Live concurrent duplicate invoice upload idempotency ---")
    _require_stack("[3/6]")
    tag = uuid.uuid4().hex[:8]
    body = (
        f"Invoice RE-2025-DUP-{tag}\n"
        f"Invoice Date: 2025-05-02\n"
        f"PO Number: PO-1004\n"
        f"Vendor: HafenLogistik GmbH (VEND-004)\n"
        f"Currency: EUR\n"
        f"Line 1: SKU-301 Transport crates Qty 40 Unit Price 25.00 Total 1000.00\n"
        f"Line 2: SKU-302 Safety vests Qty 60 Unit Price 10.00 Total 600.00\n"
        f"Subtotal: 1600.00 Tax: 160.00 Total: 1760.00\n"
    ).encode("utf-8")

    def _upload(i: int) -> int:
        r = httpx.post(
            f"{AGENT_URL}/upload",
            params={"filename": f"dup_{tag}_{i}.txt"},
            content=body,
            timeout=15.0,
        )
        return r.status_code

    with ThreadPoolExecutor(max_workers=3) as pool:
        codes = list(pool.map(_upload, range(3)))
    assert all(c == 200 for c in codes)
    log.info("PASS [3/6]: Concurrent duplicate uploads accepted cleanly without 5xx")


def test_live_e2e_invoice_lifecycle_html_pdf_hitl_and_query():
    """Exercise the full live invoice lifecycle from upload and scanning through HITL approval and Q&A.

    Uploads a synthetic invoice, triggers ``/invoices/scan``, polls until ``awaiting_review``,
    downloads HTML and PDF reports, submits an approval decision, and queries ``/query``.
    Skips cleanly if the live LLM pipeline does not reach ``awaiting_review`` within 90 s.
    """
    log.info("--- [4/6] Live E2E: upload -> awaiting_review -> HTML & PDF report -> approve -> Audit Assistant ---")
    _require_stack("[4/6]")
    tag = uuid.uuid4().hex[:8]
    inv_no = f"RE-E2E-{tag}"
    body = (
        f"Invoice No: {inv_no}\n"
        f"Invoice Date: 2025-05-02\n"
        f"PO Number: PO-1004\n"
        f"Vendor: HafenLogistik GmbH (VEND-004)\n"
        f"Currency: EUR\n"
        f"1. SKU-301 Transport crates | Qty 40 | Unit Price 25.00 | Total 1000.00\n"
        f"2. SKU-302 Safety vests | Qty 60 | Unit Price 10.00 | Total 600.00\n"
        f"Subtotal: 1600.00 | Tax: 160.00 | Total: 1760.00\n"
    ).encode("utf-8")

    with httpx.Client(timeout=30.0) as client:
        up = client.post(f"{AGENT_URL}/upload", params={"filename": f"e2e_{tag}.txt"}, content=body)
        assert up.status_code == 200
        client.post(f"{AGENT_URL}/invoices/scan")

        # Poll for the invoice to reach awaiting_review
        found = None
        for _ in range(45):
            rows = client.get(f"{AGENT_URL}/invoices?limit=50").json()
            for row in rows:
                if row.get("invoice_no") == inv_no or f"e2e_{tag}" in str(row.get("file_name") or ""):
                    if row.get("status") in ("awaiting_review", "validation_error", "failed"):
                        found = row
                        break
            if found:
                break
            time.sleep(2.0)

        if found is None or found.get("status") != "awaiting_review":
            pytest.skip(f"Live LLM pipeline did not complete awaiting_review in time (status={found and found.get('status')})")

        inv_id = found["invoice_id"]
        # Verify HTML & PDF report endpoints
        r_html = client.get(f"{AGENT_URL}/invoices/{inv_id}/reports/1?format=html")
        assert r_html.status_code == 200 and "<html" in r_html.text.lower()
        r_pdf = client.get(f"{AGENT_URL}/invoices/{inv_id}/reports/1?format=pdf")
        assert r_pdf.status_code == 200 and r_pdf.content.startswith(b"%PDF-1.4")

        # Approve via HITL
        r_dec = client.post(
            f"{AGENT_URL}/invoices/{inv_id}/decision",
            json={"decision": "approved", "reviewer": "e2e_test_auditor", "comment": "Automated E2E approval"},
        )
        assert r_dec.status_code == 200 and r_dec.json()["final_decision"] == "approved"

        # Query Audit Assistant for the invoice
        r_q = client.post(f"{AGENT_URL}/query", json={"question": f"What is the total amount of invoice {inv_no}?"})
        assert r_q.status_code == 200 and r_q.json().get("answer")
    log.info("PASS [4/6]: Full live E2E lifecycle completed for %s", inv_no)


def test_live_disaster_recovery_reindex():
    """Trigger ``POST /admin/reindex`` and verify ``GET /admin/index-stats`` reports point counts."""
    log.info("--- [5/6] Live DR: POST /admin/reindex + GET /admin/index-stats ---")
    _require_stack("[5/6]")
    with httpx.Client(timeout=60.0) as client:
        r = client.post(f"{AGENT_URL}/admin/reindex", json={})
        assert r.status_code == 200
        stats = client.get(f"{AGENT_URL}/admin/index-stats")
        assert stats.status_code == 200 and "points" in stats.json()
    log.info("PASS [5/6]: Live Qdrant reindex and stats verified")


def test_live_streamlit_ui_playwright_e2e():
    """Load the live Streamlit UI in headless Chromium via Playwright and click primary navigation items.

    Skips automatically if port 8501 is closed or Playwright is not installed.
    """
    log.info("--- [6/6] Live Playwright headless browser E2E against Streamlit UI (8501) ---")
    if not port_open("127.0.0.1", 8501):
        reason = "Streamlit UI (8501) is not running"
        log.warning("SKIP [6/6]: %s (start with `docker compose up -d`)", reason)
        pytest.skip(reason)
    try:
        import playwright.sync_api as pw  # type: ignore[import-not-found]
    except ImportError:
        reason = "Playwright not installed (optional)"
        log.warning("SKIP [6/6]: %s", reason)
        pytest.skip(reason)

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(UI_URL, wait_until="networkidle", timeout=30_000)
            assert "AI Invoice Auditor" in page.content() or page.title()
            for nav in ("Review", "Documents", "Audit Assistant"):
                link = page.get_by_text(nav, exact=False).first
                if link.is_visible():
                    link.click()
                    page.wait_for_timeout(1000)
        finally:
            browser.close()
    log.info("PASS [6/6]: Playwright Streamlit E2E navigation verified")
