"""Unit tests for the Agent FastAPI HTTP API, Health Checks, Upload, Document Viewer,
and HTML/JSON Report Delivery (Spec 3.5, 4, 5, 8.2).

Tests all 16 endpoints in api/routes/routes.py + api/routes/health.py:
  - GET  /health/live & GET /health (200 healthy vs 503 degraded + wait_for_dependencies fail-fast)
  - POST /invoices/scan (200 vs 409 when monitor disabled)
  - GET  /invoices (status/vendor/limit/offset filters) & GET /invoices/{id} (200/404/422)
  - GET  /invoices/{id}/review (200/404)
  - POST /invoices/{id}/decision (200/404/409/422)
  - POST /invoices/{id}/revalidate (200/404/409)
  - GET  /invoices/{id}/reports & GET /invoices/{id}/reports/{v}?format=html|json
    (including text/html delivery for Streamlit UI & path-traversal protection -> 404)
  - GET  /invoices/{id}/file & GET /invoices/{id}/pages/{n} (PDF/PNG -> PNG + X-Page-Count; DOCX -> 404)
  - POST /upload?filename=... (atomic write, sanitization, collision rename, 422 guards)
  - POST /query, POST /admin/reindex, GET /admin/index-stats

Grouped log output: tests/unit/test_agent_api.log
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from core_agents import reporting
from core_agents.domain import Recommendation
from api.routes import health as health_mod
from api.routes import routes as routes_mod
from config.config import get_settings
from config.rules import load_rules
from integrations import repositories as repo_mod
from integrations import vector_store
from integrations.locks import InvoiceBusyError
from tests.conftest import CLEAN_INVOICE, PO, VENDOR
from tests.log_helper import capture_logs_to
from tests.unit.test_extraction import _make_digital_pdf
from workflows import runner

log = logging.getLogger("test_agent_api")

INV_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture API test, route, and health logs into a module-level log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_agent_api", "api.routes.routes", "api.routes.health"),
    ) as path:
        log.info("=== START: Agent FastAPI HTTP API & HTML Report Delivery Unit Tests ===")
        yield path
        log.info("=== END: Agent FastAPI HTTP API & HTML Report Delivery Unit Tests ===")


@pytest.fixture
def api_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Build a FastAPI TestClient on routes_mod.router with isolated tmp_path dirs.

    Redirects incoming, processed, failed, metadata, and reports settings directories
    into tmp_path and attaches a stub monitor on app.state. Yields (client, app, settings).
    """
    s = get_settings()
    for attr in ("INCOMING_DIR", "PROCESSED_DIR", "FAILED_DIR", "METADATA_DIR", "REPORTS_DIR"):
        d = tmp_path / attr.lower()
        d.mkdir(exist_ok=True)
        monkeypatch.setattr(s, attr, d)

    app = FastAPI()
    app.include_router(routes_mod.router)
    app.state.monitor = SimpleNamespace(is_alive=lambda: True, scan_once=lambda: 2)
    with TestClient(app) as client:
        yield client, app, s


def test_health_live_ready_and_wait_for_dependencies_fail_fast(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify /health/live, /health degraded states, and startup dependency timeout.

    Checks 200 responses when dependencies and monitor are healthy, 503 responses when
    a dependency or monitor thread fails, and RuntimeError on wait_for_dependencies()
    timeout using a monkeypatched monotonic clock.
    """
    log.info("--- [1/9] GET /health/live, GET /health (200 vs 503), and wait_for_dependencies fail-fast ---")
    client, app, s = api_client

    r_live = client.get("/health/live")
    assert r_live.status_code == 200 and r_live.json()["status"] == "ok"

    deps = {"postgres": True, "qdrant": True, "redis": True, "mock_erp": True}
    monkeypatch.setattr(routes_mod, "check_dependencies", lambda: dict(deps))
    r_ok = client.get("/health")
    assert r_ok.status_code == 200 and r_ok.json()["status"] == "ok" and r_ok.json()["monitor_alive"] is True

    # Dependency down -> 503 degraded
    deps["redis"] = False
    r_dep_down = client.get("/health")
    assert r_dep_down.status_code == 503 and r_dep_down.json()["status"] == "degraded"

    # Monitor thread dead -> 503 degraded
    deps["redis"] = True
    app.state.monitor = SimpleNamespace(is_alive=lambda: False, scan_once=lambda: 0)
    r_mon_down = client.get("/health")
    assert r_mon_down.status_code == 503 and r_mon_down.json()["monitor_alive"] is False

    # wait_for_dependencies fails fast with RuntimeError when timeout exceeded
    monkeypatch.setattr(s, "STARTUP_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(health_mod, "check_dependencies", lambda: {"postgres": False, "qdrant": True, "redis": True, "mock_erp": True})
    clock = {"now": 0.0}
    monkeypatch.setattr(health_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(health_mod.time, "sleep", lambda sec: clock.__setitem__("now", clock["now"] + sec))
    with pytest.raises(RuntimeError, match="dependencies unreachable"):
        health_mod.wait_for_dependencies()
    log.info("PASS [1/9]: Liveness, readiness (200/503), and fail-fast startup dependency wait verified")


def test_scan_list_and_get_invoice_endpoints(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify manual scan, filtered invoice listing, and invoice detail lookup routes.

    Tests POST /invoices/scan with active vs disabled monitor (200 vs 409), GET /invoices
    query filter forwarding, and GET /invoices/{id} 200, 404, and 422 UUID validation.
    """
    log.info("--- [2/9] POST /invoices/scan, GET /invoices, GET /invoices/{id} ---")
    client, app, _ = api_client

    assert client.post("/invoices/scan").json() == {"submitted": 2}
    app.state.monitor = None
    assert client.post("/invoices/scan").status_code == 409

    monkeypatch.setattr(repo_mod, "list_invoices",
                        lambda **kw: [{"invoice_id": INV_UUID, "status": kw["status"] or "approved", "vendor_name": kw["vendor"]}])
    r_list = client.get("/invoices", params={"status": "approved", "vendor": "Hafen", "limit": 10, "offset": 0})
    assert r_list.status_code == 200 and r_list.json()[0]["invoice_id"] == INV_UUID

    monkeypatch.setattr(repo_mod, "get_invoice_detail", lambda iid: {"invoice": {"invoice_id": iid}} if iid == INV_UUID else None)
    assert client.get(f"/invoices/{INV_UUID}").status_code == 200
    assert client.get("/invoices/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/invoices/not-a-uuid").status_code == 422
    log.info("PASS [2/9]: Scan, filtered listing, detail lookup, 404, and UUID 422 guard verified")


def test_review_decision_and_revalidate_endpoints(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify HITL review retrieval, decision submission, and revalidation endpoints.

    Stubs runner methods to test 200 success paths, 404 missing reviews, 422 schema
    rejection when corrections accompany an approve action, and 409 lock/state conflicts.
    """
    log.info("--- [3/9] GET /review, POST /decision, POST /revalidate (200, 404, 409, 422) ---")
    client, _, _ = api_client
    run_res = {"invoice_id": INV_UUID, "thread_id": f"inv-{INV_UUID}", "status": "approved",
               "awaiting_review": False, "final_decision": "approved", "index_status": "indexed", "errors": []}

    monkeypatch.setattr(runner, "get_pending_review", lambda iid: {"type": "invoice_review", "invoice_id": iid} if iid == INV_UUID else None)
    assert client.get(f"/invoices/{INV_UUID}/review").status_code == 200
    assert client.get("/invoices/00000000-0000-0000-0000-000000000000/review").status_code == 404

    monkeypatch.setattr(runner, "submit_decision", lambda iid, d: run_res)
    r_dec = client.post(f"/invoices/{INV_UUID}/decision", json={"action": "approve", "reviewer": "alice", "comment": "ok"})
    assert r_dec.status_code == 200 and r_dec.json()["final_decision"] == "approved"

    # Corrections with approve -> 422 validation error
    r_bad = client.post(f"/invoices/{INV_UUID}/decision", json={
        "action": "approve", "reviewer": "alice",
        "corrections": [{"field_path": "header.total_amount", "corrected_value": "100"}],
    })
    assert r_bad.status_code == 422

    # Busy lock / NotAwaitingReviewError -> 409
    monkeypatch.setattr(runner, "submit_decision", lambda iid, d: (_ for _ in ()).throw(InvoiceBusyError("locked")))
    assert client.post(f"/invoices/{INV_UUID}/decision", json={"action": "approve", "reviewer": "alice"}).status_code == 409

    # Revalidate 200 & 409
    monkeypatch.setattr(runner, "revalidate", lambda iid, **kw: {**run_res, "status": "awaiting_review", "awaiting_review": True})
    r_rev = client.post(f"/invoices/{INV_UUID}/revalidate", json={"requested_by": "ops", "reason": "ERP updated"})
    assert r_rev.status_code == 200 and r_rev.json()["awaiting_review"] is True

    monkeypatch.setattr(runner, "revalidate", lambda iid, **kw: (_ for _ in ()).throw(runner.NotAwaitingReviewError("already awaiting")))
    assert client.post(f"/invoices/{INV_UUID}/revalidate", json={"requested_by": "ops"}).status_code == 409
    log.info("PASS [3/9]: Review, decision, and revalidate endpoints + HTTP error codes verified")


def test_html_and_json_report_delivery_and_path_traversal_guard(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify report listing, HTML/JSON/PDF delivery, and path-traversal blocking.

    Writes real version-1 JSON and HTML report files under REPORTS_DIR, confirms all
    three format downloads plus 404 on unknown versions, and verifies that a report path
    escaping REPORTS_DIR is rejected with 404.
    """
    log.info("--- [4/9] Report delivery: GET /reports/{v}?format=html|json & path-traversal protection ---")
    client, _, s = api_client

    report = reporting.build_report(
        invoice_id=INV_UUID, version=1, review_cycle=0, effective=CLEAN_INVOICE, discrepancies=[],
        erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
        recommendation=Recommendation.APPROVE, reasons=["all checks passed"],
        extraction_meta={"source_language": "de", "extraction_method": "pdfplumber", "translation_confidence": 0.98},
        rules=load_rules(),
    )
    report["summary"] = "Clean invoice ready for approval."
    html_str = reporting.render_html(report)
    json_path, html_path = reporting.write_report_files(s.REPORTS_DIR, INV_UUID, 1, report, html_str)

    monkeypatch.setattr(repo_mod, "list_reports", lambda iid: [{"id": 1, "version": 1, "system_recommendation": "approve"}])
    monkeypatch.setattr(
        repo_mod,
        "get_report",
        lambda iid, v: {"json_path": json_path, "html_path": html_path} if (iid == INV_UUID and v == 1) else None,
    )

    assert len(client.get(f"/invoices/{INV_UUID}/reports").json()) == 1

    r_html = client.get(f"/invoices/{INV_UUID}/reports/1", params={"format": "html"})
    log.info("  GET /reports/1?format=html -> status=%d content-type=%s bytes=%d",
             r_html.status_code, r_html.headers["content-type"], len(r_html.text))
    assert r_html.status_code == 200
    assert r_html.headers["content-type"].startswith("text/html")
    assert "<!doctype html>" in r_html.text and "HafenLogistik GmbH" in r_html.text and "APPROVE" in r_html.text

    r_json = client.get(f"/invoices/{INV_UUID}/reports/1", params={"format": "json"})
    assert r_json.status_code == 200 and r_json.headers["content-type"].startswith("application/json")
    assert r_json.json()["recommendation"] == "approve"

    r_pdf = client.get(f"/invoices/{INV_UUID}/reports/1", params={"format": "pdf"})
    assert r_pdf.status_code == 200 and r_pdf.headers["content-type"].startswith("application/pdf")
    assert r_pdf.content.startswith(b"%PDF-1.4")

    assert client.get(f"/invoices/{INV_UUID}/reports/99").status_code == 404

    # Path traversal outside REPORTS_DIR MUST be blocked (404)!
    secret_file = s.REPORTS_DIR.parent / "secret.html"
    secret_file.write_text("SECRET", encoding="utf-8")
    monkeypatch.setattr(repo_mod, "get_report", lambda iid, v: {"json_path": str(secret_file), "html_path": str(secret_file)})
    r_escape = client.get(f"/invoices/{INV_UUID}/reports/1", params={"format": "html"})
    assert r_escape.status_code == 404
    log.info("PASS [4/9]: HTML & JSON report endpoints and path-traversal protection verified")


def test_file_download_and_page_image_endpoints(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify raw file downloads and per-page PNG rendering across document types.

    Creates sample PDF, PNG, DOCX, and TXT files in PROCESSED_DIR, switches the stubbed
    repository record between them, and asserts raw downloads, X-Page-Count headers,
    and 404 responses for out-of-range pages or non-renderable formats.
    """
    log.info("--- [5/9] GET /invoices/{id}/file and GET /invoices/{id}/pages/{n} (PDF, PNG, DOCX) ---")
    client, _, s = api_client

    pdf_path = s.PROCESSED_DIR / "doc.pdf"
    pdf_path.write_bytes(_make_digital_pdf(["INVOICE RE-2025-004"]))
    png_path = s.PROCESSED_DIR / "scan.png"
    Image.new("RGB", (120, 80), "white").save(png_path, format="PNG")
    docx_path = s.PROCESSED_DIR / "word.docx"
    docx_path.write_bytes(b"PK-dummy-docx")
    txt_path = s.PROCESSED_DIR / "note.txt"
    txt_path.write_text("Invoice No: INV-2025-01\nTotal: $100.00\n", encoding="utf-8")

    info_map = {
        "pdf": {"file_name": "doc.pdf", "file_path": str(pdf_path), "file_type": "pdf"},
        "png": {"file_name": "scan.png", "file_path": str(png_path), "file_type": "png"},
        "docx": {"file_name": "word.docx", "file_path": str(docx_path), "file_type": "docx"},
        "txt": {"file_name": "note.txt", "file_path": str(txt_path), "file_type": "txt"},
    }
    current = {"kind": "pdf"}
    monkeypatch.setattr(repo_mod, "get_file_info", lambda iid: info_map[current["kind"]] if iid == INV_UUID else None)

    r_dl = client.get(f"/invoices/{INV_UUID}/file")
    assert r_dl.status_code == 200 and r_dl.content.startswith(b"%PDF-1.4")

    r_pdf_p1 = client.get(f"/invoices/{INV_UUID}/pages/1")
    assert r_pdf_p1.status_code == 200 and r_pdf_p1.headers["content-type"] == "image/png"
    assert r_pdf_p1.headers["x-page-count"] == "1"
    assert client.get(f"/invoices/{INV_UUID}/pages/2").status_code == 404

    current["kind"] = "png"
    r_png_p1 = client.get(f"/invoices/{INV_UUID}/pages/1")
    assert r_png_p1.status_code == 200 and r_png_p1.headers["content-type"] == "image/png"
    assert client.get(f"/invoices/{INV_UUID}/pages/2").status_code == 404

    current["kind"] = "docx"
    assert client.get(f"/invoices/{INV_UUID}/pages/1").status_code == 404

    current["kind"] = "txt"
    r_txt_dl = client.get(f"/invoices/{INV_UUID}/file")
    assert r_txt_dl.status_code == 200 and b"INV-2025-01" in r_txt_dl.content
    assert client.get(f"/invoices/{INV_UUID}/pages/1").status_code == 404
    log.info("PASS [5/9]: Original file download and PDF/PNG/DOCX/TXT page rendering endpoints verified")


def test_upload_sanitization_collision_rename_and_validation(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify POST /upload filename sanitization, collision renaming, and 422 guards.

    Confirms traversal segments and unsafe characters are stripped, duplicate uploads
    receive unique suffixes, JSON/TXT files are accepted, and disallowed extensions,
    empty bodies, and payloads over MAX_FILE_SIZE_MB return 422.
    """
    log.info("--- [6/9] POST /upload sanitization, collision suffixing, and 422 guards ---")
    client, _, s = api_client

    # Traversal characters stripped via Path(filename).name + _SAFE_NAME regex
    r1 = client.post("/upload", params={"filename": "../../evil$invoice?.pdf"}, content=b"%PDF-1.4 one")
    assert r1.status_code == 200
    name1 = r1.json()["stored_as"]
    assert name1 == "evil_invoice_.pdf" and (s.INCOMING_DIR / name1).read_bytes() == b"%PDF-1.4 one"

    # Second upload with same name gets random suffix (no overwrite)
    r2 = client.post("/upload", params={"filename": "../../evil$invoice?.pdf"}, content=b"%PDF-1.4 two")
    name2 = r2.json()["stored_as"]
    assert r2.status_code == 200 and name2 != name1 and (s.INCOMING_DIR / name2).exists()

    # Metadata .json and plain text .txt accepted
    r_meta = client.post("/upload", params={"filename": "email.json"}, content=b'{"attachments":["a.pdf"]}')
    assert r_meta.status_code == 200
    r_txt = client.post("/upload", params={"filename": "invoice.txt"}, content=b"Invoice No: INV-1\nTotal: $10.00")
    assert r_txt.status_code == 200 and r_txt.json()["stored_as"] == "invoice.txt"

    # Rejected cases -> 422: bad extension, empty payload, oversized payload
    assert client.post("/upload", params={"filename": "shell.sh"}, content=b"echo hi").status_code == 422
    assert client.post("/upload", params={"filename": "empty.pdf"}, content=b"").status_code == 422
    assert client.post("/upload", params={"filename": "empty.txt"}, content=b"").status_code == 422
    monkeypatch.setattr(s, "MAX_FILE_SIZE_MB", 1)
    assert client.post("/upload", params={"filename": "big.pdf"}, content=b"x" * (1024 * 1024 + 1)).status_code == 422
    assert client.post("/upload", params={"filename": "big.txt"}, content=b"x" * (1024 * 1024 + 1)).status_code == 422
    log.info("  stored_1=%s | stored_2=%s | 422 guards passed", name1, name2)
    log.info("PASS [6/9]: Upload sanitization, collision protection, and size/type validation verified")


def test_query_endpoint(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify POST /query delegates to runner.ask and validates invoice_id format.

    Confirms a valid query returns the stubbed QueryResponse fields and an invalid UUID
    invoice_id triggers a 422 validation error.
    """
    log.info("--- [7/9] POST /query delegates to runner.ask and validates QueryRequest/QueryResponse ---")
    client, _, _ = api_client
    monkeypatch.setattr(
        runner,
        "ask",
        lambda q, invoice_id=None, vendor=None: {
            "answer": "Invoice RE-2025-004 was approved [1].",
            "route": "rag",
            "answer_source": "rag",
            "citations": [{"n": 1, "invoice_id": INV_UUID}],
            "sql": None,
            "reflection_scores": {"faithfulness": 0.95},
            "low_confidence": False,
            "failed": False,
        },
    )
    r = client.post("/query", json={"question": "Why was RE-2025-004 approved?", "invoice_id": INV_UUID})
    assert r.status_code == 200 and r.json()["answer_source"] == "rag" and r.json()["reflection_scores"]["faithfulness"] == 0.95
    assert client.post("/query", json={"question": "hi", "invoice_id": "bad-uuid"}).status_code == 422
    log.info("PASS [7/9]: POST /query verified")


def test_admin_reindex_and_index_stats(api_client, monkeypatch: pytest.MonkeyPatch):
    """Verify POST /admin/reindex (bulk and single) and GET /admin/index-stats.

    Stubs repository listing, runner.reindex outcomes (one success and one failure), and
    vector_store.count_points to assert request, indexed, failed, and point counts.
    """
    log.info("--- [8/9] POST /admin/reindex (single & full rebuild) and GET /admin/index-stats ---")
    client, _, _ = api_client
    monkeypatch.setattr(repo_mod, "list_indexable_invoice_ids", lambda: [INV_UUID, "22222222-2222-2222-2222-222222222222"])
    monkeypatch.setattr(
        runner,
        "reindex",
        lambda iid: {"invoice_id": iid, "index_status": "indexed" if iid == INV_UUID else "index_failed", "indexed_points": 2},
    )
    monkeypatch.setattr(vector_store, "count_points", lambda: 42)

    r_all = client.post("/admin/reindex", json={})
    assert r_all.status_code == 200 and r_all.json()["requested"] == 2 and r_all.json()["indexed"] == 1 and len(r_all.json()["failed"]) == 1

    r_one = client.post("/admin/reindex", json={"invoice_id": INV_UUID})
    assert r_one.status_code == 200 and r_one.json()["requested"] == 1 and r_one.json()["indexed"] == 1

    r_stats = client.get("/admin/index-stats")
    assert r_stats.status_code == 200 and r_stats.json()["points"] == 42
    log.info("PASS [8/9]: Admin reindex & index-stats endpoints verified")


def test_health_check_dependencies_aggregates_all_four_services(monkeypatch: pytest.MonkeyPatch):
    """Verify check_dependencies() aggregates probe status across all backend services.

    Stubs Postgres, Redis, Qdrant, and ErpClient probes (with Redis down) and confirms
    the returned status dictionary matches expected booleans plus optional MCP/A2A keys.
    """
    log.info("--- [9/9] check_dependencies() probes postgres, qdrant, redis, and mock_erp ---")
    monkeypatch.setattr(health_mod.pool, "ping", lambda: True)
    monkeypatch.setattr(health_mod.cache, "ping", lambda: False)
    monkeypatch.setattr(health_mod.vector_store, "get_client", lambda: SimpleNamespace(get_collections=lambda: []))

    # Minimal context-manager stub matching ErpClient's `with ErpClient() as erp:` usage
    class StubErpClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def health(self):
            return True

    monkeypatch.setattr(health_mod, "ErpClient", StubErpClient)
    deps = health_mod.check_dependencies()
    log.info("  dependency probe result: %s", deps)
    expected = {"postgres": True, "qdrant": True, "redis": False, "mock_erp": True}
    if health_mod.get_settings().MCP_ENABLED:
        expected["mcp"] = True
    if health_mod.get_settings().A2A_ENABLED:
        expected["a2a"] = True
    assert deps == expected
    log.info("PASS [9/9]: Dependency health aggregator verified across all 4 services + FastMCP + A2A")
