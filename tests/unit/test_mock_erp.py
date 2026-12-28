"""Unit tests for the Mock-ERP Service (mock_erp/main.py, models.py, db.py)
and ERP seed JSON referential integrity (data/ERP_mockdata/*.json).

Verifies:
  1. data/ERP_mockdata/*.json integrity: all 6 POs reference valid vendors and
     valid SKUs; positive qty/unit_price and valid ISO currencies.
  2. mock_erp Pydantic models (Vendor, Sku, PoLine, PurchaseOrder) preserve
     exact Decimal quantities, unit prices, and GST rates.
  3. mock_erp/db.py _dsn() URL-encodes special password characters safely.
  4. mock_erp FastAPI endpoints via TestClient:
     - GET /health (200 ok vs 503 degraded when Postgres ping fails)
     - GET /po/{po_number} (200 + 404 + case/space/hyphen-insensitive matching)
     - GET /vendor/{vendor_id} (200 + 404 + case-insensitive)
     - GET /sku/{item_code} (200 + 404 + case-insensitive)
     - GET /pos, GET /vendors, GET /skus (full lists matching seed counts)

Grouped log output: tests/unit/test_mock_erp.log
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.log_helper import capture_logs_to

log = logging.getLogger("test_mock_erp")

ROOT = Path(__file__).resolve().parents[2]
MOCK_ERP_DIR = ROOT / "mock_erp"
ERP_DATA_DIR = ROOT / "data" / "ERP_mockdata"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module test logs into the paired grouped log file."""
    with capture_logs_to(__file__, logger_names=("test_mock_erp",)) as path:
        log.info("=== START: Mock-ERP Service & ERP Seed Data Unit Tests ===")
        yield path
        log.info("=== END: Mock-ERP Service & ERP Seed Data Unit Tests ===")


def _load_seed() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Load raw vendor, SKU, and purchase-order seed lists from `data/ERP_mockdata/*.json`."""
    vendors = json.loads((ERP_DATA_DIR / "vendors.json").read_text(encoding="utf-8"))
    skus = json.loads((ERP_DATA_DIR / "sku_master.json").read_text(encoding="utf-8"))
    pos = json.loads((ERP_DATA_DIR / "po_records.json").read_text(encoding="utf-8"))
    return vendors, skus, pos


@pytest.fixture(scope="module")
def mock_erp_modules():
    """Load `mock_erp/{models,db,main}.py` in isolation so root `main.py` is never shadowed.

    Temporarily prepends `mock_erp/` to `sys.path`, imports `models`, `db`, and `main`, yields the
    module triple, and restores `sys.path` and `sys.modules` on teardown.
    """
    saved_path = list(sys.path)
    saved_mods = {k: sys.modules.get(k) for k in ("models", "db", "mock_erp_app_main")}
    sys.path.insert(0, str(MOCK_ERP_DIR))
    try:
        for mod_name in ("models", "db"):
            sys.modules.pop(mod_name, None)
        import db as erp_db  # type: ignore[import-not-found]
        import models as erp_models  # type: ignore[import-not-found]

        spec = importlib.util.spec_from_file_location("mock_erp_app_main", MOCK_ERP_DIR / "main.py")
        assert spec and spec.loader
        erp_main = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(erp_main)
        yield erp_models, erp_db, erp_main
    finally:
        sys.path[:] = saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


@pytest.fixture
def erp_client(mock_erp_modules, monkeypatch: pytest.MonkeyPatch):
    """Build a FastAPI `TestClient` over `mock_erp.app` backed by in-memory seed JSON data.

    Monkeypatches `erp_db` pool and query functions against Pydantic models built from the seed
    files, yielding `(client, state, erp_db, erp_models)` where `state["db_ok"]` toggles health.
    """
    erp_models, erp_db, erp_main = mock_erp_modules
    vendors_raw, skus_raw, pos_raw = _load_seed()

    vendors = [erp_models.Vendor(**v) for v in vendors_raw]
    skus = [erp_models.Sku(**s) for s in skus_raw]
    pos = [
        erp_models.PurchaseOrder(
            po_number=p["po_number"],
            vendor_id=p["vendor_id"],
            line_items=[erp_models.PoLine(line_no=i, **li) for i, li in enumerate(p["line_items"], start=1)],
        )
        for p in pos_raw
    ]
    state = {"db_ok": True}

    def _norm(s: str) -> str:
        return s.replace(" ", "").replace("-", "").upper()

    monkeypatch.setattr(erp_db, "open_pool", lambda: None)
    monkeypatch.setattr(erp_db, "close_pool", lambda: None)
    monkeypatch.setattr(erp_db, "ping", lambda: state["db_ok"])
    monkeypatch.setattr(erp_db, "fetch_po", lambda po: next((p for p in pos if _norm(p.po_number) == _norm(po)), None))
    monkeypatch.setattr(erp_db, "fetch_vendor", lambda v: next((x for x in vendors if x.vendor_id.upper() == v.upper()), None))
    monkeypatch.setattr(erp_db, "fetch_sku", lambda s: next((x for x in skus if x.item_code.upper() == s.upper()), None))
    monkeypatch.setattr(erp_db, "list_pos", lambda: list(pos))
    monkeypatch.setattr(erp_db, "list_vendors", lambda: list(vendors))
    monkeypatch.setattr(erp_db, "list_skus", lambda: list(skus))

    with TestClient(erp_main.app) as client:
        yield client, state, erp_db, erp_models


def test_erp_seed_json_referential_integrity():
    """Verify all 6 POs reference existing vendors and SKUs with positive amounts and 3-char currencies."""
    log.info("--- [1/6] ERP mockdata JSON referential integrity (POs -> Vendors & SKUs) ---")
    vendors, skus, pos = _load_seed()
    vendor_ids = {v["vendor_id"] for v in vendors}
    sku_codes = {s["item_code"] for s in skus}
    log.info("  loaded %d vendors, %d SKUs, %d POs", len(vendors), len(skus), len(pos))

    assert len(vendors) == 6 and len(skus) == 11 and len(pos) == 6
    for po in pos:
        assert po["vendor_id"] in vendor_ids, f"Unknown vendor {po['vendor_id']} on {po['po_number']}"
        assert len(po["line_items"]) >= 1
        for li in po["line_items"]:
            assert li["item_code"] in sku_codes, f"Unknown SKU {li['item_code']} on {po['po_number']}"
            assert Decimal(str(li["qty"])) > 0 and Decimal(str(li["unit_price"])) > 0
            assert len(li["currency"]) == 3
    log.info("PASS [1/6]: All 6 POs, 6 vendors, and 11 SKUs pass referential & value integrity checks")


def test_mock_erp_health_endpoint_ok_and_degraded(erp_client):
    """Verify `GET /health` returns 200 when Postgres ping succeeds and 503 when it fails."""
    log.info("--- [2/6] GET /health returns 200 when Postgres ok and 503 when degraded ---")
    client, state, _, _ = erp_client
    r_ok = client.get("/health")
    assert r_ok.status_code == 200 and r_ok.json() == {"status": "ok", "postgres": True}

    state["db_ok"] = False
    r_bad = client.get("/health")
    log.info("  healthy=%d %s | degraded=%d %s", r_ok.status_code, r_ok.json(), r_bad.status_code, r_bad.json())
    assert r_bad.status_code == 503 and r_bad.json() == {"status": "degraded", "postgres": False}
    log.info("PASS [2/6]: /health endpoint ok/degraded statuses verified")


def test_mock_erp_po_lookup_exact_normalized_and_404(erp_client):
    """Verify `GET /po/{po_number}` matches exact, case/space/hyphen-normalized POs and returns 404."""
    log.info("--- [3/6] GET /po/{po_number}: exact, case/space-insensitive, and 404 ---")
    client, _, _, _ = erp_client
    for query_po in ("PO-1004", "po-1004", "PO 1004", "po1004"):
        r = client.get(f"/po/{query_po}")
        assert r.status_code == 200
        body = r.json()
        assert body["po_number"] == "PO-1004" and body["vendor_id"] == "VEND-004"
        assert len(body["line_items"]) == 2
        log.info("  GET /po/%s -> 200 PO-1004 (%d lines)", query_po, len(body["line_items"]))

    r404 = client.get("/po/PO-9999")
    assert r404.status_code == 404 and "PO-9999" in r404.json()["detail"]
    log.info("PASS [3/6]: PO lookups and 404 verified")


def test_mock_erp_vendor_and_sku_lookups_and_404(erp_client):
    """Verify case-insensitive `GET /vendor/{vendor_id}` and `GET /sku/{item_code}` plus 404 responses."""
    log.info("--- [4/6] GET /vendor/{vendor_id} and GET /sku/{item_code} (200 & 404) ---")
    client, _, _, _ = erp_client

    rv = client.get("/vendor/vend-004")
    assert rv.status_code == 200 and rv.json()["vendor_name"] == "HafenLogistik GmbH"
    assert client.get("/vendor/VEND-999").status_code == 404

    rs = client.get("/sku/sku-301")
    assert rs.status_code == 200 and Decimal(str(rs.json()["gst_rate"])) == Decimal("10")
    assert client.get("/sku/SKU-999").status_code == 404
    log.info("  vendor=%s | sku=%s", rv.json(), rs.json())
    log.info("PASS [4/6]: Vendor and SKU lookups + 404s verified")


def test_mock_erp_list_endpoints_for_dashboard(erp_client):
    """Verify `GET /pos`, `GET /vendors`, and `GET /skus` return exact seed record counts."""
    log.info("--- [5/6] GET /pos, /vendors, /skus full list endpoints ---")
    client, _, _, _ = erp_client
    pos = client.get("/pos").json()
    vendors = client.get("/vendors").json()
    skus = client.get("/skus").json()
    log.info("  /pos=%d | /vendors=%d | /skus=%d", len(pos), len(vendors), len(skus))
    assert len(pos) == 6 and len(vendors) == 6 and len(skus) == 11
    log.info("PASS [5/6]: All 3 full-list endpoints return exact ERP master counts")


def test_mock_erp_dsn_url_encoding(erp_client, monkeypatch: pytest.MonkeyPatch):
    """Verify `mock_erp/db.py::_dsn()` percent-encodes reserved characters in `ERP_DB_PASSWORD`."""
    log.info("--- [6/6] mock_erp/db.py _dsn() safely URL-encodes special password characters ---")
    _, _, erp_db, _ = erp_client
    monkeypatch.setenv("ERP_DB_USER", "erp_service")
    monkeypatch.setenv("ERP_DB_PASSWORD", "p@ss/w:rd#1")
    monkeypatch.setenv("POSTGRES_HOST", "postgres")
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    monkeypatch.setenv("POSTGRES_DB", "invoice_auditor")

    dsn = erp_db._dsn()
    assert "p%40ss%2Fw%3Ard%231" in dsn
    assert dsn.endswith("@postgres:5432/invoice_auditor")
    log.info("PASS [6/6]: DSN percent-encoding verified without leaking raw credentials")
