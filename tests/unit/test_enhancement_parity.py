"""Unit tests verifying core feature parity (translation cache, RAG reflection, CSV export).

Covers:
  1. Redis translation result caching (Spec 3.3 & 6.4: llm:{sha256(...)} key, hit skips LLM).
  2. RAG Reflection overall Triad average > 0.70 gate & max_attempts=3 (Spec 3.6).
  3. Formula-injection-safe CSV audit report export (Part I Sec 7: PDF/HTML/CSV) & API endpoint.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.rules import load_pipeline
from core_agents import reporting, translation
from core_agents.rag_agents import rag
from integrations import cache


def test_redis_translation_cache_hit_skips_llm_and_uses_spec_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify translation results cache under an ``llm:`` Redis key and skip repeat LLM calls.

    Injects an in-memory Redis double and a counting stub for ``_translate_page``, then
    translates the same German input twice to confirm the first call caches with a positive
    TTL and the second call returns the cached output without invoking the translator again.
    """
    store: dict[str, str] = {}

    # In-memory Redis double that asserts a positive expiration TTL on every write.
    class _FakeRedis:
        def get(self, key: str) -> str | None:
            return store.get(key)

        def set(self, key: str, value: str, ex: int | None = None) -> bool:
            assert ex and ex > 0
            store[key] = value
            return True

    monkeypatch.setattr(cache, "_client", lambda: _FakeRedis())
    monkeypatch.setattr("integrations.llm.last_served_model", lambda: "bedrock/cohere.command-r-plus-v1:0")

    calls = {"n": 0}

    def fake_translate_page(page: str, language_name: str, model: str) -> tuple[str, float]:
        calls["n"] += 1
        return "Invoice 1001 Total 250.00 EUR", 0.96

    monkeypatch.setattr(translation, "_translate_page", fake_translate_page)

    # First call misses cache, invokes _translate_page once, and stores the result under llm:*.
    src = "Rechnung 1001 Gesamt 250.00 EUR"
    r1 = translation.translate_to_english(src, "de")
    assert calls["n"] == 1
    assert r1.text == "Invoice 1001 Total 250.00 EUR"
    assert r1.confidence == 0.96
    assert any(k.startswith("llm:") for k in store)

    # Repeat identical translation -> served from Redis with ZERO new LLM calls
    r2 = translation.translate_to_english(src, "de")
    assert calls["n"] == 1
    assert r2.text == r1.text
    assert r2.confidence == r1.confidence


def test_rag_reflection_requires_overall_average_above_0_7_and_max_3_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify RAG reflection enforces ``overall_avg_min == 0.70`` and ``max_attempts == 3``.

    Checks pipeline config thresholds, then stubs ``rag._ragas_scores`` with a borderline
    score set (individual floors met, mean 0.65) that must fail and a higher score set
    (mean 0.767) that must pass.
    """
    cfg = load_pipeline().rag.reflection
    assert cfg.overall_avg_min == pytest.approx(0.70)
    assert cfg.max_attempts == 3

    # Each metric passes its individual floor (0.70, 0.70, 0.55) BUT overall average = 0.65 <= 0.70 -> must FAIL
    async def borderline_avg_fail(q: str, a: str, ctx: list[str]) -> dict[str, float]:
        return {"faithfulness": 0.70, "answer_relevancy": 0.70, "context_relevance": 0.55}

    monkeypatch.setattr(rag, "_ragas_scores", borderline_avg_fail)
    monkeypatch.setattr("integrations.llm.last_served_model", lambda: "bedrock/amazon.nova-lite-v1:0")
    res_fail = rag.reflect("q", "a", ["ctx"])
    assert res_fail.passed is False

    # Overall average = 0.767 > 0.70 and all individual metrics above floors -> PASS
    async def good_avg_pass(q: str, a: str, ctx: list[str]) -> dict[str, float]:
        return {"faithfulness": 0.80, "answer_relevancy": 0.80, "context_relevance": 0.70}

    monkeypatch.setattr(rag, "_ragas_scores", good_avg_pass)
    res_pass = rag.reflect("q", "a", ["ctx"])
    assert res_pass.passed is True


def test_csv_report_rendering_formula_safety_and_api_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify CSV report rendering completeness, formula safety, and FastAPI endpoint serving.

    Renders a fixture report containing an ``=HYPERLINK(...)`` vendor name, negative
    percentage variance, missing header/line fields, discrepancy metadata, recommendation
    reasons, and an ERP PO snapshot, then exercises ``GET /invoices/{id}/reports/1?format=csv&view=document``.
    """
    inv_id = str(uuid.uuid4())
    report: dict[str, Any] = {
        "invoice_id": inv_id,
        "version": 1,
        "review_cycle": 0,
        "generated_at": "2026-12-18T11:30:00Z",
        "recommendation": "manual_review",
        "reasons": [
            "manual_review: Price exceeds ERP PO tolerance",
            "flag: Required header field 'due_date' is missing",
        ],
        "summary": "Unit price variance detected on line 1.",
        "discrepancy_summary": {"total": 3, "manual_review": 1, "flag": 2},
        "extraction": {
            "source_language": "de",
            "extraction_method": "pdfplumber",
            "ocr_confidence": None,
            "translation_confidence": 0.94,
        },
        "invoice": {
            "header": {
                "invoice_no": "INV-9001",
                "invoice_date": "2026-12-01",
                "due_date": None,
                "vendor_name": "=HYPERLINK(\"http://evil\")",
                "vendor_id": "VEND-100",
                "po_number": "PO-555",
                "currency": "EUR",
                "subtotal": "100.00",
                "tax_amount": "19.00",
                "total_amount": "119.00",
            },
            "line_items": [
                {
                    "line_no": 1,
                    "item_code": "SKU-01",
                    "description": "Freight Pallet",
                    "qty": "2",
                    "unit_price": "50.00",
                    "total": "100.00",
                }
            ],
        },
        "erp_snapshot": {
            "po": {
                "po_number": "PO-555",
                "vendor_id": "VEND-100",
                "line_items": [
                    {
                        "line_no": 1,
                        "item_code": "SKU-01",
                        "description": "Freight Pallet",
                        "qty": "2",
                        "unit_price": "45.00",
                        "currency": "EUR",
                    }
                ],
            },
            "vendor": {
                "vendor_id": "VEND-100",
                "vendor_name": "=CMD('calc')",
                "country": "DE",
                "currency": "EUR",
            },
        },
        "discrepancies": [
            {
                "action": "manual_review",
                "source": "erp",
                "check_code": "unit_price_variance",
                "field_name": "unit_price",
                "line_no": 1,
                "invoice_value": "50.00",
                "erp_value": "45.00",
                "deviation_pct": "-11.11",
                "tolerance_pct": "5.0",
                "severity": "major",
                "message": "Price exceeds ERP PO tolerance",
            },
            {
                "action": "flag",
                "source": "data",
                "check_code": "missing_required_field",
                "field_name": "due_date",
                "line_no": None,
                "invoice_value": None,
                "erp_value": None,
                "deviation_pct": None,
                "tolerance_pct": None,
                "severity": "minor",
                "message": "Required header field 'due_date' is missing",
            },
            {
                "action": "flag",
                "source": "data",
                "check_code": "missing_required_field",
                "field_name": "item_code",
                "line_no": 2,
                "invoice_value": None,
                "erp_value": None,
                "deviation_pct": None,
                "tolerance_pct": None,
                "severity": "minor",
                "message": "Line 2 missing required field 'item_code'",
            },
        ],
    }

    csv_text = reporting.render_csv(report, invoice_status="awaiting_review", view="document")
    assert "\r\n" in csv_text
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert rows[0] == ["SECTION", "FIELD", "VALUE"]
    summary_map = {r[1]: r[2] for r in rows if r and r[0] == "SUMMARY"}
    assert summary_map["invoice_no"] == "INV-9001"
    assert summary_map["source_language"] == "German (de)"
    assert summary_map["translation_confidence"] == "0.94"
    assert summary_map["discrepancy_count"] == "3"
    assert summary_map["discrepancies_reject"] == "0"
    assert summary_map["discrepancies_manual_review"] == "1"
    assert summary_map["discrepancies_flag"] == "2"
    assert summary_map["discrepancies_info"] == "0"
    assert summary_map["missing_fields"] == "due_date; line 2: item_code"
    assert "Price exceeds ERP PO tolerance" in summary_map["recommendation_reasons"]
    # Formula injection neutralized with leading apostrophe
    assert summary_map["vendor_name"].startswith("'=HYPERLINK")

    # Discrepancy rows preserve DEVIATION_PCT at index 7 and include tolerance/field/severity
    disc_header = next(r for r in rows if r and r[0] == "SECTION" and len(r) > 3 and r[1] == "ACTION")
    assert disc_header == [
        "SECTION", "ACTION", "SOURCE", "CHECK_CODE", "LINE_NO",
        "INVOICE_VALUE", "ERP_VALUE", "DEVIATION_PCT", "TOLERANCE_PCT",
        "FIELD_NAME", "SEVERITY", "DETAILS",
    ]
    disc_rows = [r for r in rows if r and r[0] == "DISCREPANCY"]
    assert len(disc_rows) == 3
    assert disc_rows[0][7] == "-11.11"
    assert disc_rows[0][8] == "5.0"
    assert disc_rows[0][9] == "unit_price"
    assert disc_rows[0][10] == "major"

    # ERP PO Reference section + PO line items with formula safety
    erp_po_map = {r[1]: r[2] for r in rows if r and r[0] == "ERP_PO"}
    assert erp_po_map["po_number"] == "PO-555"
    assert erp_po_map["vendor_id"] == "VEND-100"
    assert erp_po_map["vendor_name"].startswith("'=CMD")
    assert erp_po_map["vendor_country"] == "DE"
    assert erp_po_map["vendor_currency"] == "EUR"
    erp_po_lines = [r for r in rows if r and r[0] == "ERP_PO_LINE"]
    assert erp_po_lines == [["ERP_PO_LINE", "1", "SKU-01", "Freight Pallet", "2", "45.00", "EUR"]]

    # Verify untranslated (None) confidence and empty ERP snapshot fallback
    minimal_report = {
        **report,
        "extraction": {**report["extraction"], "source_language": "en", "translation_confidence": None},
        "erp_snapshot": {},
    }
    minimal_rows = list(csv.reader(io.StringIO(reporting.render_csv(minimal_report))))
    minimal_summary = {r[1]: r[2] for r in minimal_rows if r and r[0] == "SUMMARY"}
    assert minimal_summary["source_language"] == "English (en)"
    assert minimal_summary["translation_confidence"] == "not translated"
    minimal_erp_po = {r[1]: r[2] for r in minimal_rows if r and r[0] == "ERP_PO"}
    assert "No matching purchase order" in minimal_erp_po["status"]

    # Verify FastAPI endpoint GET /invoices/{id}/reports/1?format=csv
    from api.routes import routes

    reports_dir = tmp_path / "reports"
    inv_dir = reports_dir / inv_id
    inv_dir.mkdir(parents=True)
    json_path = inv_dir / "v1.json"
    html_path = inv_dir / "v1.html"
    json_path.write_text(json.dumps(report), encoding="utf-8")
    html_path.write_text("<html></html>", encoding="utf-8")

    monkeypatch.setattr(routes, "get_settings", lambda: type("S", (), {"REPORTS_DIR": reports_dir})())
    monkeypatch.setattr(
        routes.repo,
        "get_report",
        lambda iid, ver: {
            "json_path": str(json_path),
            "html_path": str(html_path),
            "report_json": report,
        },
    )
    monkeypatch.setattr(routes.repo, "get_invoice_status", lambda iid: "awaiting_review")

    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    resp = client.get(f"/invoices/{inv_id}/reports/1?format=csv&view=document")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "audit_report_v1.csv" in resp.headers["content-disposition"]
    assert "INV-9001" in resp.text and "unit_price_variance" in resp.text and "ERP_PO_LINE" in resp.text
