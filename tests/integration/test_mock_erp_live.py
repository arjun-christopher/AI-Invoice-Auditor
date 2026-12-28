"""Live integration tests against the running mock-erp container (Spec 3.4 & 5).

Tests the real containerized mock-erp FastAPI service (port 8001 -> 8000) backed
by live PostgreSQL `erp` schema, PLUS real integrations/erp_client.py and
core_agents/business_validation.py talking to it over HTTP:
  1. GET /health -> 200 ok (connected to live Postgres `erp` schema).
  2. GET /pos, GET /vendors, GET /skus match data/ERP_mockdata/*.json.
  3. GET /po/{po_number} exact + case/space-insensitive + 404 unknown.
  4. GET /vendor/{vendor_id} & GET /sku/{item_code} exact + case-insensitive + 404.
  5. Real ErpClient + business_validation.enrich_from_po & validate_against_erp
     against live mock-erp (clean match, price mismatch, wrong currency, unknown PO).

Grouped log output: tests/integration/test_mock_erp_live.log
"""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

import httpx
import pytest

from core_agents.business_validation import enrich_from_po, validate_against_erp
from core_agents.domain import Action, ExtractedInvoice
from config.rules import load_pipeline, load_rules
from integrations.erp_client import ErpClient
from tests.conftest import CLEAN_INVOICE
from tests.integration._live_env import port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_mock_erp_live")

ROOT = Path(__file__).resolve().parents[2]
ERP_URL = "http://127.0.0.1:8001"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture live mock-erp test and ERP client logs into a grouped log file."""
    with capture_logs_to(__file__, logger_names=("test_mock_erp_live", "integrations.erp_client")) as path:
        log.info("=== START: Live Mock-ERP Container Integration Tests ===")
        yield path
        log.info("=== END: Live Mock-ERP Container Integration Tests ===")


@pytest.fixture(scope="module")
def live_erp_url() -> str:
    """Return the live mock-erp base URL, or skip if port 8001 is not open."""
    if not port_open("127.0.0.1", 8001):
        pytest.skip("mock-erp container is not listening on 127.0.0.1:8001")
    return ERP_URL


def test_live_mock_erp_health_and_seed_collections(live_erp_url: str):
    """Verify mock-erp /health and confirm /pos, /vendors, /skus match seed JSON counts."""
    log.info("--- [1/4] Live mock-erp /health, /pos, /vendors, /skus match ERP_mockdata JSON ---")
    r_h = httpx.get(f"{live_erp_url}/health", timeout=5.0)
    assert r_h.status_code == 200 and r_h.json() == {"status": "ok", "postgres": True}

    pos = httpx.get(f"{live_erp_url}/pos", timeout=5.0).json()
    vendors = httpx.get(f"{live_erp_url}/vendors", timeout=5.0).json()
    skus = httpx.get(f"{live_erp_url}/skus", timeout=5.0).json()

    expected_pos = json.loads((ROOT / "data/ERP_mockdata/po_records.json").read_text(encoding="utf-8"))
    expected_vendors = json.loads((ROOT / "data/ERP_mockdata/vendors.json").read_text(encoding="utf-8"))
    expected_skus = json.loads((ROOT / "data/ERP_mockdata/sku_master.json").read_text(encoding="utf-8"))

    log.info("  live counts: pos=%d vendors=%d skus=%d", len(pos), len(vendors), len(skus))
    assert len(pos) == len(expected_pos) == 6
    assert len(vendors) == len(expected_vendors) == 6
    assert len(skus) == len(expected_skus) == 11
    log.info("PASS [1/4]: Live mock-erp health and all seeded ERP master collections verified")


def test_live_mock_erp_po_vendor_sku_lookups_and_404s(live_erp_url: str):
    """Verify case/space-insensitive PO, vendor, and SKU lookups plus 404 on unknown IDs."""
    log.info("--- [2/4] Live mock-erp /po/{po}, /vendor/{vid}, /sku/{code} lookups & 404s ---")
    for variant in ("PO-1004", "po-1004", "PO 1004"):
        r = httpx.get(f"{live_erp_url}/po/{variant}", timeout=5.0)
        assert r.status_code == 200 and r.json()["po_number"] == "PO-1004" and r.json()["vendor_id"] == "VEND-004"
    assert httpx.get(f"{live_erp_url}/po/PO-DOES-NOT-EXIST", timeout=5.0).status_code == 404

    rv = httpx.get(f"{live_erp_url}/vendor/vend-004", timeout=5.0)
    assert rv.status_code == 200 and rv.json()["vendor_name"] == "HafenLogistik GmbH"
    assert httpx.get(f"{live_erp_url}/vendor/VEND-999", timeout=5.0).status_code == 404

    rs = httpx.get(f"{live_erp_url}/sku/sku-301", timeout=5.0)
    assert rs.status_code == 200 and float(rs.json()["gst_rate"]) == 10.0
    assert httpx.get(f"{live_erp_url}/sku/SKU-999", timeout=5.0).status_code == 404
    log.info("PASS [2/4]: Case/space-insensitive PO, vendor, SKU lookups and 404s verified live")


def test_live_erp_client_against_container(live_erp_url: str):
    """Verify ErpClient health, PO, vendor, SKU, and missing-PO calls against mock-erp."""
    log.info("--- [3/4] Real integrations/erp_client.py ErpClient calling live mock-erp ---")
    with ErpClient(base_url=live_erp_url, timeout=5.0) as client:
        assert client.health() is True
        po = client.get_po("PO-1003")
        vendor = client.get_vendor("VEND-003")
        sku = client.get_sku("SKU-201")
        missing = client.get_po("PO-9999")
    log.info("  PO-1003 vendor=%s | vendor_name=%s | SKU-201 gst=%s | missing=%s",
             po["vendor_id"], vendor["vendor_name"], sku["gst_rate"], missing)
    assert po["vendor_id"] == "VEND-003"
    assert "Transporte" in vendor["vendor_name"]
    assert float(sku["gst_rate"]) == 10.0
    assert missing is None
    log.info("PASS [3/4]: ErpClient verified end-to-end against live mock-erp container")


def test_business_validation_against_live_mock_erp(live_erp_url: str):
    """Verify enrich_from_po and validate_against_erp against live mock-erp data.

    Exercises clean match, +10% price mismatch, wrong currency, and unknown PO scenarios.
    """
    log.info("--- [4/4] Business Validation Agent running against live mock-erp HTTP API ---")
    rules, pipe = load_rules(), load_pipeline()
    with ErpClient(base_url=live_erp_url, timeout=5.0) as erp:
        # 1. Clean invoice enriched with vendor_id from live PO-1004 -> 0 discrepancies
        inv = enrich_from_po(ExtractedInvoice.model_validate(CLEAN_INVOICE), erp)
        assert inv.header.vendor_id == "VEND-004"
        d_clean, snap = validate_against_erp(inv, erp, rules, pipe)
        assert d_clean == [] and snap["vendor"]["vendor_name"] == "HafenLogistik GmbH"

        # 2. Overpriced line item (+10%) -> price_mismatch
        over = copy.deepcopy(CLEAN_INVOICE)
        over["header"].update(vendor_id="VEND-004", subtotal="1660.00", tax_amount="166.00", total_amount="1826.00")
        over["line_items"][1].update(unit_price="11.00", total="660.00")
        d_price, _ = validate_against_erp(ExtractedInvoice.model_validate(over), erp, rules, pipe)
        assert [d.check_code for d in d_price] == ["price_mismatch"]

        # 3. Wrong currency -> currency_mismatch (reject)
        wrong_cur = copy.deepcopy(CLEAN_INVOICE)
        wrong_cur["header"].update(vendor_id="VEND-004", currency="USD")
        d_cur, _ = validate_against_erp(ExtractedInvoice.model_validate(wrong_cur), erp, rules, pipe)
        assert any(d.check_code == "currency_mismatch" and d.action == Action.REJECT for d in d_cur)

        # 4. Unknown PO -> po_not_found (reject)
        bad_po = copy.deepcopy(CLEAN_INVOICE)
        bad_po["header"].update(vendor_id="VEND-004", po_number="PO-9999")
        d_po, _ = validate_against_erp(ExtractedInvoice.model_validate(bad_po), erp, rules, pipe)
        assert [d.check_code for d in d_po] == ["po_not_found"] and d_po[0].action == Action.REJECT
    log.info("PASS [4/4]: Clean match, price mismatch, currency mismatch, and unknown PO verified against live mock-erp")
