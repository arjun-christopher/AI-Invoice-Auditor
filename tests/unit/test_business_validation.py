"""Unit tests for the Business Validation Agent and ERP HTTP Client (Spec 3.4).

Sub-services verified:
  1. core_agents/business_validation.py (enrich_from_po + validate_against_erp: PO lookup,
                                    vendor ID & fuzzy name checks, currency check,
                                    line matching by item_code or description,
                                    qty/price/tax tolerances & boundaries, SKU lookup,
                                    unbilled PO lines, ErpUnavailableError propagation)
  2. integrations/erp_client.py    (HTTP calls to /po, /vendor, /sku, /health;
                                    per-session caching; 404 -> None; 5xx & transport
                                    retries -> ErpUnavailableError; URL quoting)

Grouped log output: tests/unit/test_business_validation.log
"""
from __future__ import annotations

import copy
import logging
from typing import Any

import httpx
import pytest

from core_agents.business_validation import enrich_from_po, validate_against_erp
from core_agents.domain import Action, ExtractedInvoice
from config.rules import load_pipeline, load_rules
from integrations import erp_client, llm
from integrations.erp_client import ErpClient, ErpUnavailableError
from tests.conftest import CLEAN_INVOICE, PO, SKUS, VENDOR
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_business_validation")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture business validation and ERP client test logs to a module log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_business_validation", "core_agents.business_validation", "integrations.erp_client"),
    ) as path:
        log.info("=== START: Business Validation Agent & ERP HTTP Client Unit Tests ===")
        yield path
        log.info("=== END: Business Validation Agent & ERP HTTP Client Unit Tests ===")


class StubErp:
    """In-memory ERP client stub serving PO, vendor, and SKU fixtures for unit tests."""

    def __init__(self, *, pos=None, vendors=None, skus=None, down=False):
        """Initialize lookup tables with deep-copied defaults or simulate an outage."""
        self.pos = pos if pos is not None else {"PO-1004": copy.deepcopy(PO)}
        self.vendors = vendors if vendors is not None else {"VEND-004": copy.deepcopy(VENDOR)}
        self.skus = skus if skus is not None else copy.deepcopy(SKUS)
        self.down = down

    def get_po(self, po: str):
        """Return the PO record for po, or raise ErpUnavailableError when down."""
        if self.down:
            raise ErpUnavailableError("mock-erp unreachable")
        return self.pos.get(po)

    def get_vendor(self, vid: str):
        """Return the vendor record for vid, or raise ErpUnavailableError when down."""
        if self.down:
            raise ErpUnavailableError("mock-erp unreachable")
        return self.vendors.get(vid)

    def get_sku(self, code: str):
        """Return the SKU record for code, or raise ErpUnavailableError when down."""
        if self.down:
            raise ErpUnavailableError("mock-erp unreachable")
        return self.skus.get(code)


def _inv(**header_updates) -> ExtractedInvoice:
    """Build a fresh ExtractedInvoice from CLEAN_INVOICE with header overrides."""
    data = copy.deepcopy(CLEAN_INVOICE)
    data["header"]["vendor_id"] = "VEND-004"
    data["header"].update(header_updates)
    return ExtractedInvoice.model_validate(data)


def test_enrich_from_po_fills_missing_vendor_id_without_overwriting():
    """Verify enrich_from_po fills a missing vendor_id and keeps an existing one.

    Confirms derived metadata records the PO source when vendor_id is populated, while
    a non-empty vendor_id on the invoice header is left untouched.
    """
    log.info("--- [1/10] enrich_from_po populates missing vendor_id and preserves existing value ---")
    erp = StubErp()

    # Missing vendor_id -> filled from PO and recorded in extras["derived"]
    inv_missing = ExtractedInvoice.model_validate(CLEAN_INVOICE)
    assert inv_missing.header.vendor_id is None
    enriched = enrich_from_po(inv_missing, erp)  # type: ignore[arg-type]
    log.info("  enriched vendor_id=%s | derived=%s", enriched.header.vendor_id, enriched.extras.get("derived"))
    assert enriched.header.vendor_id == "VEND-004"
    assert "PO-1004" in enriched.extras["derived"]["vendor_id"]

    # Already has vendor_id -> untouched
    inv_existing = _inv(vendor_id="VEND-999")
    kept = enrich_from_po(inv_existing, erp)  # type: ignore[arg-type]
    assert kept.header.vendor_id == "VEND-999"
    log.info("PASS [1/10]: enrich_from_po fills empty vendor_id only")


def test_clean_invoice_matches_erp_with_zero_discrepancies():
    """Verify a matching invoice yields zero discrepancies and a full ERP snapshot.

    Asserts the snapshot includes PO, vendor, both SKU entries, and expected_tax 160.00.
    """
    log.info("--- [2/10] Clean invoice against ERP returns 0 discrepancies + full snapshot ---")
    inv = _inv()
    discs, snap = validate_against_erp(inv, StubErp(), load_rules(), load_pipeline())  # type: ignore[arg-type]
    log.info("  discrepancies=%d | snapshot_po=%s | expected_tax=%s",
             len(discs), snap["po"]["po_number"], snap["expected_tax"])
    assert discs == []
    assert snap["po"]["po_number"] == "PO-1004"
    assert snap["vendor"]["vendor_id"] == "VEND-004"
    assert set(snap["skus"].keys()) == {"SKU-301", "SKU-302"}
    assert snap["expected_tax"] == "160.00"
    log.info("PASS [2/10]: Exact ERP match verified")


def test_po_missing_and_po_not_found():
    """Verify missing PO triggers manual_review and unknown PO triggers reject.

    Confirms validate_against_erp returns po_missing for po_number=None, po_not_found
    for an unrecognized PO, and sets snapshot['po'] to None in both cases.
    """
    log.info("--- [3/10] po_missing (manual_review) and po_not_found (reject) ---")
    rules, pipe = load_rules(), load_pipeline()
    erp = StubErp()

    d_missing, snap_m = validate_against_erp(_inv(po_number=None), erp, rules, pipe)  # type: ignore[arg-type]
    assert len(d_missing) == 1 and d_missing[0].check_code == "po_missing" and d_missing[0].action == Action.MANUAL_REVIEW
    assert snap_m["po"] is None

    d_nf, snap_nf = validate_against_erp(_inv(po_number="PO-9999"), erp, rules, pipe)  # type: ignore[arg-type]
    assert len(d_nf) == 1 and d_nf[0].check_code == "po_not_found" and d_nf[0].action == Action.REJECT
    assert snap_nf["po"] is None
    log.info("PASS [3/10]: Missing PO -> manual_review; unknown PO -> reject")


def test_vendor_mismatch_vendor_not_found_and_fuzzy_name_mismatch():
    """Verify vendor ID mismatch, fuzzy vendor name mismatch, and missing vendor master.

    Checks that a mismatched vendor_id produces vendor_mismatch (reject), a dissimilar
    vendor_name produces vendor_name_mismatch (flag), and an absent vendor master entry
    produces vendor_not_found (reject).
    """
    log.info("--- [4/10] vendor_mismatch (reject), vendor_not_found (reject), vendor_name_mismatch (flag) ---")
    rules, pipe = load_rules(), load_pipeline()

    # Wrong vendor_id + very different vendor_name
    d1, _ = validate_against_erp(_inv(vendor_id="VEND-999", vendor_name="Totally Different Corp"),
                                 StubErp(), rules, pipe)  # type: ignore[arg-type]
    codes1 = {d.check_code: d.action for d in d1}
    log.info("  wrong vendor_id & name -> %s", codes1)
    assert codes1["vendor_mismatch"] == Action.REJECT
    assert codes1["vendor_name_mismatch"] == Action.FLAG

    # PO vendor missing from vendor master
    d2, _ = validate_against_erp(_inv(), StubErp(vendors={}), rules, pipe)  # type: ignore[arg-type]
    assert any(d.check_code == "vendor_not_found" and d.action == Action.REJECT for d in d2)
    log.info("PASS [4/10]: Vendor ID, vendor master presence, and fuzzy name similarity checks verified")


def test_currency_mismatch_against_po_recommends_reject():
    """Verify currency differing from the PO currency produces currency_mismatch reject."""
    log.info("--- [5/10] Currency mismatch vs PO currency -> reject ---")
    d, _ = validate_against_erp(_inv(currency="USD"), StubErp(), load_rules(), load_pipeline())  # type: ignore[arg-type]
    assert len(d) == 1
    assert d[0].check_code == "currency_mismatch" and d[0].action == Action.REJECT
    assert d[0].invoice_value == "USD" and d[0].erp_value == "EUR"
    log.info("PASS [5/10]: PO currency authority enforced (USD vs EUR -> reject)")


def test_price_quantity_and_tax_tolerance_boundaries():
    """Verify exact tolerance boundaries pass while deviations above tolerance fail.

    Tests +5.00% unit price, 0% quantity, and +2.00% tax producing zero discrepancies,
    then confirms exceeding all three tolerances emits qty_mismatch, price_mismatch,
    and tax_mismatch with Action.MANUAL_REVIEW.
    """
    log.info("--- [6/10] Tolerance boundaries: price (+/-5%), quantity (0%), tax (+/-2%) ---")
    rules, pipe = load_rules(), load_pipeline()
    erp = StubErp()

    # Exact +5.00% unit price on SKU-301 (25.00 -> 26.25) and +2.00% tax -> PASSES
    boundary_ok = copy.deepcopy(CLEAN_INVOICE)
    boundary_ok["header"].update(vendor_id="VEND-004", subtotal="1650.00", tax_amount="168.30", total_amount="1818.30")
    boundary_ok["line_items"][0].update(unit_price="26.25", total="1050.00")
    # expected tax = 10% of (1050 + 600) = 165.00; 168.30 is +2.00% exactly
    d_ok, _ = validate_against_erp(ExtractedInvoice.model_validate(boundary_ok), erp, rules, pipe)  # type: ignore[arg-type]
    log.info("  exact boundary (+5.00%% price, 0%% qty, +2.00%% tax) -> %d findings", len(d_ok))
    assert d_ok == []

    # Exceeding all 3 tolerances: price +6%, qty +2.5% (41 vs 40), tax +5%
    over = copy.deepcopy(CLEAN_INVOICE)
    over["header"].update(vendor_id="VEND-004", subtotal="1686.50", tax_amount="177.50", total_amount="1864.00")
    over["line_items"][0].update(qty="41", unit_price="26.50", total="1086.50")
    d_over, _ = validate_against_erp(ExtractedInvoice.model_validate(over), erp, rules, pipe)  # type: ignore[arg-type]
    codes = {d.check_code: (d.action, str(d.deviation_pct)) for d in d_over}
    log.info("  exceeded tolerances -> %s", codes)
    assert codes["qty_mismatch"][0] == Action.MANUAL_REVIEW
    assert codes["price_mismatch"][0] == Action.MANUAL_REVIEW
    assert codes["tax_mismatch"][0] == Action.MANUAL_REVIEW
    log.info("PASS [6/10]: Exact tolerance boundaries pass; deviations beyond tolerance produce discrepancies")


def test_line_matching_by_description_unmatched_item_unknown_sku_and_partial_invoice():
    """Verify description line fallback, unknown items/SKUs, partial PO, and missing tax.

    Checks matching a line without item_code by description, flagging an extra SKU as
    item_not_on_po, reporting unbilled PO lines as po_line_not_invoiced (info), detecting
    missing SKU master entries, and flagging tax_missing when taxable SKUs lack tax.
    """
    log.info("--- [7/10] Description fallback matching, item_not_on_po, sku_not_found, po_line_not_invoiced ---")
    rules, pipe = load_rules(), load_pipeline()

    # Line 1 matched by description (item_code missing), Line 2 unknown on PO; PO line 2 not invoiced (info)
    data = copy.deepcopy(CLEAN_INVOICE)
    data["header"]["vendor_id"] = "VEND-004"
    data["line_items"] = [
        {"line_no": 1, "item_code": None, "description": "Transportkisten", "qty": "40", "unit_price": "25.00", "total": "1000.00"},
        {"line_no": 2, "item_code": "SKU-999", "description": "Extra item", "qty": "1", "unit_price": "50.00", "total": "50.00"},
    ]
    d1, _ = validate_against_erp(ExtractedInvoice.model_validate(data), StubErp(), rules, pipe)  # type: ignore[arg-type]
    codes1 = {d.check_code: d.action for d in d1}
    log.info("  description fallback + unknown item + partial PO -> %s", codes1)
    assert codes1["item_not_on_po"] == Action.MANUAL_REVIEW
    assert codes1["po_line_not_invoiced"] == Action.INFO

    # SKU missing from SKU master
    d2, _ = validate_against_erp(_inv(), StubErp(skus={"SKU-301": SKUS["SKU-301"]}), rules, pipe)  # type: ignore[arg-type]
    assert any(d.check_code == "sku_not_found" and d.invoice_value == "SKU-302" for d in d2)

    # Missing tax_amount when SKUs carry GST -> tax_missing (flag)
    d3, _ = validate_against_erp(_inv(tax_amount=None), StubErp(), rules, pipe)  # type: ignore[arg-type]
    assert any(d.check_code == "tax_missing" and d.action == Action.FLAG for d in d3)
    log.info("PASS [7/10]: Description fallback, unknown item/SKU, partial PO info, and missing tax verified")


def test_erp_unavailable_error_propagates_never_swallowed():
    """Verify ErpUnavailableError propagates out of validate_against_erp unchanged."""
    log.info("--- [8/10] ErpUnavailableError propagates cleanly so graph marks validation_error ---")
    with pytest.raises(ErpUnavailableError):
        validate_against_erp(_inv(), StubErp(down=True), load_rules(), load_pipeline())  # type: ignore[arg-type]
    log.info("PASS [8/10]: ErpUnavailableError propagated without swallowing")


def test_erp_client_http_endpoints_caching_404_and_url_quoting():
    """Verify ErpClient endpoint routing, per-client caching, 404 None, and URL escaping.

    Uses httpx.MockTransport to record raw paths and confirms /health, /po, /vendor,
    and /sku lookups work, repeated hits (including 404s) use the cache, and slashes in
    SKU codes are percent-encoded.
    """
    log.info("--- [9/10] ErpClient HTTP calls (/po, /vendor, /sku, /health), caching, 404 -> None, URL quoting ---")
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raw_path = request.url.raw_path.decode()
        hits.append(raw_path)
        if raw_path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if raw_path == "/po/PO-1004":
            return httpx.Response(200, json=PO)
        if raw_path == "/vendor/VEND-004":
            return httpx.Response(200, json=VENDOR)
        if raw_path == "/sku/SKU-301":
            return httpx.Response(200, json=SKUS["SKU-301"])
        if raw_path == "/sku/SKU%2F1":
            return httpx.Response(200, json={"item_code": "SKU/1", "gst_rate": "5"})
        return httpx.Response(404, json={"detail": "not found"})

    client = ErpClient(base_url="http://mock-erp:8000", timeout=2.0)
    client._client = httpx.Client(base_url="http://mock-erp:8000", transport=httpx.MockTransport(handler))
    try:
        assert client.health() is True
        assert client.get_po("PO-1004")["vendor_id"] == "VEND-004"
        assert client.get_po("PO-1004")["vendor_id"] == "VEND-004"  # cached: no 2nd HTTP call
        assert client.get_vendor("VEND-004")["country"] == "Germany"
        assert client.get_sku("SKU-301")["gst_rate"] == "10"
        assert client.get_sku("SKU/1")["item_code"] == "SKU/1"
        assert client.get_po("PO-UNKNOWN") is None
        assert client.get_po("PO-UNKNOWN") is None  # 404 cached too
    finally:
        client.close()

    log.info("  HTTP paths invoked (deduped by cache): %s", hits)
    assert hits.count("/po/PO-1004") == 1
    assert hits.count("/po/PO-UNKNOWN") == 1
    assert "/sku/SKU%2F1" in hits
    log.info("PASS [9/10]: ErpClient endpoints, caching, 404 handling, and URL escaping verified")


def test_erp_client_retries_5xx_and_transport_errors(monkeypatch: pytest.MonkeyPatch):
    """Verify ErpClient retries transient 5xx and transport failures up to 3 attempts.

    Confirms two 503 responses followed by 200 succeed on attempt 3, while persistent
    ConnectError exhausts 3 attempts, raises ErpUnavailableError, and makes health() False.
    """
    log.info("--- [10/10] ErpClient retries 5xx/transport errors (3 attempts) and raises ErpUnavailableError ---")
    monkeypatch.setattr(erp_client.time, "sleep", lambda _s: None)

    # Case A: Transient 503 twice, then 200 on 3rd attempt -> succeeds!
    attempts_a = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        attempts_a["n"] += 1
        if attempts_a["n"] < 3:
            return httpx.Response(503, text="service busy")
        return httpx.Response(200, json=PO)

    c1 = ErpClient(base_url="http://mock-erp:8000", timeout=1.0)
    c1._client = httpx.Client(base_url="http://mock-erp:8000", transport=httpx.MockTransport(flaky))
    try:
        res = c1.get_po("PO-1004")
        assert res["po_number"] == "PO-1004" and attempts_a["n"] == 3
    finally:
        c1.close()

    # Case B: Persistent TransportError -> 3 attempts then ErpUnavailableError, health() -> False
    attempts_b = {"n": 0}

    def broken(request: httpx.Request) -> httpx.Response:
        attempts_b["n"] += 1
        raise httpx.ConnectError("connection refused")

    c2 = ErpClient(base_url="http://mock-erp:8000", timeout=1.0)
    c2._client = httpx.Client(base_url="http://mock-erp:8000", transport=httpx.MockTransport(broken))
    try:
        with pytest.raises(ErpUnavailableError, match="unavailable"):
            c2.get_vendor("VEND-004")
        assert attempts_b["n"] == 3
        assert c2.health() is False
    finally:
        c2.close()
    log.info("PASS [10/10]: Retry recovery (attempt 3) and exhausted failure -> ErpUnavailableError verified")


def test_llm_semantic_erp_review_augments_deterministic_checks_and_fails_soft(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify hybrid LLM ERP validation, action clamping, PO skip, and fail-soft path.

    Tests three cases: (1) LLM semantic findings are prefixed and disallowed reject
    actions are clamped to flag, (2) missing/unknown PO skips the LLM call entirely,
    and (3) LLM exceptions fail soft without dropping deterministic ERP findings.
    """
    log.info("--- [11/11] Hybrid LLM business validation: semantic ERP anomalies, action clamp, PO skip & fail-soft ---")
    rules, pipe = load_rules(), load_pipeline()
    erp = StubErp()

    # Case 1: Clean numeric PO match, but LLM detects a semantic line-item description/UoM conflict
    # and attempts an unauthorized 'reject' which must be clamped to 'flag'.
    calls = {"n": 0}

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw):
        calls["n"] += 1
        assert "PO-1004" in prompt and "HafenLogistik GmbH" in prompt
        return {
            "findings": [
                {
                    "check_code": "description_mismatch",
                    "field_name": "description",
                    "line_no": 1,
                    "invoice_value": "Luxury executive desks",
                    "erp_value": "Transportkisten",
                    "action": "manual_review",
                    "message": "Line 1 bills 'Luxury executive desks' under SKU-301, whereas PO-1004 specifies 'Transportkisten'.",
                },
                {
                    "check_code": "llm_vendor_anomaly",
                    "field_name": "vendor_name",
                    "line_no": None,
                    "invoice_value": "HafenLogistik GmbH",
                    "erp_value": "HafenLogistik GmbH",
                    "action": "reject",  # disallowed -> clamped to 'flag'
                    "message": "Test clamping of disallowed reject action.",
                },
            ]
        }

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    discs, snap = validate_against_erp(_inv(), erp, rules, pipe)  # type: ignore[arg-type]
    assert calls["n"] == 1
    assert snap["po"]["po_number"] == "PO-1004"
    assert len(discs) == 2
    assert all(d.source == "erp" for d in discs)
    assert discs[0].check_code == "llm_description_mismatch" and discs[0].action == Action.MANUAL_REVIEW
    assert discs[0].line_no == 1 and discs[0].erp_value == "Transportkisten"
    assert discs[1].check_code == "llm_vendor_anomaly" and discs[1].action == Action.FLAG

    # Case 2: Missing/unknown PO skips LLM completely (0 extra calls)
    calls["n"] = 0
    d_nf, _ = validate_against_erp(_inv(po_number="PO-9999"), erp, rules, pipe)  # type: ignore[arg-type]
    assert [d.check_code for d in d_nf] == ["po_not_found"]
    assert calls["n"] == 0

    # Case 3: LLM outage fails soft and preserves deterministic ERP findings (e.g., currency_mismatch)
    def broken_llm(*a, **kw):
        raise RuntimeError("Bedrock throttled")

    monkeypatch.setattr(llm, "complete_json", broken_llm)
    d_cur, _ = validate_against_erp(_inv(currency="USD"), erp, rules, pipe)  # type: ignore[arg-type]
    assert [d.check_code for d in d_cur] == ["currency_mismatch"] and d_cur[0].action == Action.REJECT
    log.info("PASS [11/11]: Hybrid LLM business validation verified end to end")
