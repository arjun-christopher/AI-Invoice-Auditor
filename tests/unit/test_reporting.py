"""Unit tests for the Reporting Agent & HTML Report Generation (Spec 3.5).

Verifies:
  1. decide_recommendation() priority policy:
     reject > manual_review/flag > low translation confidence (<0.95) > approve;
     'info' items never block approval.
  2. build_report() JSON structure, discrepancy_summary toggle,
     include_translation_confidence toggle, severity enrichment.
  3. summarize() LLM prose summary + automatic template fallback on error/empty output.
  4. render_html() valid HTML5 layout, recommendation badges, discrepancy rows,
     ERP PO snapshot table, and strict XSS autoescaping.
  5. write_report_files() atomic write creating v<N>.json and v<N>.html cleanly.

Grouped log output: tests/unit/test_reporting.log
"""
from __future__ import annotations

import copy
import json
import logging
from decimal import Decimal
from pathlib import Path

import pytest

from core_agents import reporting
from core_agents.domain import Action, Discrepancy, Recommendation
from config.rules import load_rules
from integrations import llm
from tests.conftest import CLEAN_INVOICE, PO, VENDOR
from tests.log_helper import capture_logs_to, preview

log = logging.getLogger("test_reporting")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module-scoped logs from test_reporting and core_agents.reporting into one log file."""
    with capture_logs_to(__file__, logger_names=("test_reporting", "core_agents.reporting")) as path:
        log.info("=== START: Reporting Agent & HTML Report Generation Unit Tests ===")
        yield path
        log.info("=== END: Reporting Agent & HTML Report Generation Unit Tests ===")


def _disc(action: Action, check: str = "test_check", msg: str = "issue") -> Discrepancy:
    """Create a sample ERP Discrepancy with the given action, check code, and message."""
    return Discrepancy(source="erp", check_code=check, action=action, message=msg,
                       invoice_value="11.00", erp_value="10.00", deviation_pct=Decimal("10.0000"))


def test_decide_recommendation_full_priority_matrix():
    """Verify decide_recommendation enforces reject > manual_review/flag > low confidence > approve.

    Evaluates seven combinations of discrepancies and translation confidence against loaded rules,
    confirming info items do not block approval and every outcome includes at least one reason.
    """
    log.info("--- [1/6] decide_recommendation priority policy matrix ---")
    rules = load_rules()

    cases = [
        ("clean + English (None)", [], None, Recommendation.APPROVE),
        ("clean + conf 0.95 (exact threshold)", [], 0.95, Recommendation.APPROVE),
        ("clean + conf 0.94 (below threshold)", [], 0.94, Recommendation.MANUAL_REVIEW),
        ("info only does not block approve", [_disc(Action.INFO, "po_line_not_invoiced")], 0.99, Recommendation.APPROVE),
        ("flag blocks approve -> manual_review", [_disc(Action.FLAG, "missing_required_field")], 0.99, Recommendation.MANUAL_REVIEW),
        ("manual_review blocks approve", [_disc(Action.MANUAL_REVIEW, "price_mismatch")], 0.99, Recommendation.MANUAL_REVIEW),
        ("reject overrides flag & manual_review",
         [_disc(Action.FLAG), _disc(Action.MANUAL_REVIEW), _disc(Action.REJECT, "invalid_currency")],
         0.99, Recommendation.REJECT),
    ]
    for label, discs, conf, expected in cases:
        rec, reasons = reporting.decide_recommendation(discs, translation_confidence=conf, rules=rules)
        log.info("  %-42s -> rec=%-13s | reasons=%s", label, rec.value, reasons)
        assert rec == expected
        assert len(reasons) >= 1
    log.info("PASS [1/6]: All 7 recommendation policy branches verified")


def test_build_report_structure_and_config_toggles():
    """Verify build_report populates schema v1, severity, summary counts, and honors rules toggles.

    Builds a report with default rules to assert discrepancy_summary, translation_confidence, and
    severity mapping, then disables both optional reporting flags on a copied ruleset and confirms
    those keys are omitted.
    """
    log.info("--- [2/6] build_report schema v1, discrepancy summary, and reporting toggles ---")
    rules = load_rules()
    discs = [_disc(Action.MANUAL_REVIEW, "price_mismatch", "Line 2 price +10%"),
             _disc(Action.INFO, "po_line_not_invoiced", "PO line 3 not billed")]
    report = reporting.build_report(
        invoice_id="11111111-1111-1111-1111-111111111111",
        version=2,
        review_cycle=1,
        effective=CLEAN_INVOICE,
        discrepancies=discs,
        erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
        recommendation=Recommendation.MANUAL_REVIEW,
        reasons=["manual_review: Line 2 price +10%"],
        extraction_meta={"source_language": "de", "extraction_method": "pdfplumber",
                         "ocr_confidence": None, "translation_confidence": 0.97},
        rules=rules,
    )
    log.info("  schema_version=%s | version=%d | summary_counts=%s",
             report["schema_version"], report["version"], report["discrepancy_summary"])
    assert report["schema_version"] == 1
    assert report["discrepancy_summary"] == {"total": 2, "manual_review": 1, "info": 1}
    assert report["extraction"]["translation_confidence"] == 0.97
    assert report["discrepancies"][0]["severity"] == "major"
    assert report["discrepancies"][1]["severity"] == "info"

    # Toggle off optional reporting fields
    stripped_rules = rules.model_copy(deep=True)
    stripped_rules.reporting.include_translation_confidence = False
    stripped_rules.reporting.include_discrepancy_summary = False
    report2 = reporting.build_report(
        invoice_id="11111111-1111-1111-1111-111111111111",
        version=1, review_cycle=0, effective=CLEAN_INVOICE, discrepancies=discs,
        erp_snapshot={}, recommendation=Recommendation.MANUAL_REVIEW, reasons=["x"],
        extraction_meta={"source_language": "de", "translation_confidence": 0.97},
        rules=stripped_rules,
    )
    assert "translation_confidence" not in report2["extraction"]
    assert "discrepancy_summary" not in report2
    log.info("PASS [2/6]: build_report JSON payload and rules.yaml reporting flags verified")


def test_summarize_llm_success_and_template_fallback(monkeypatch: pytest.MonkeyPatch):
    """Verify summarize() returns LLM prose on success and falls back to template text on blank/error."""
    log.info("--- [3/6] summarize() uses LLM prose and falls back cleanly on LLM error or blank text ---")
    report = {
        "invoice": CLEAN_INVOICE,
        "recommendation": "manual_review",
        "reasons": ["manual_review: Line 2 price +10%"],
        "discrepancies": [{"check_code": "price_mismatch", "message": "Line 2 price +10%", "action": "manual_review"}],
        "discrepancy_summary": {"total": 1, "manual_review": 1},
    }

    monkeypatch.setattr(llm, "complete", lambda *a, **kw: "Invoice RE-2025-004 requires manual review due to a 10% price mismatch.")
    s_llm = reporting.summarize(report)
    assert "RE-2025-004" in s_llm and "10% price mismatch" in s_llm

    monkeypatch.setattr(llm, "complete", lambda *a, **kw: "   ")
    s_empty = reporting.summarize(report)
    assert "RE-2025-004" in s_empty and "1 discrepancy item(s)" in s_empty

    def boom(*a, **kw):
        raise RuntimeError("Bedrock timeout")

    monkeypatch.setattr(llm, "complete", boom)
    s_err = reporting.summarize(report)
    log.info("  LLM summary:      %s", preview(s_llm, 100))
    log.info("  Fallback summary: %s", preview(s_err, 100))
    assert "Recommendation: manual_review" in s_err
    log.info("PASS [3/6]: LLM summarization and deterministic fallback template verified")


def test_render_html_contains_all_sections_badges_and_erp_table():
    """Verify render_html and render_pdf output complete review and document views with all sections.

    Checks HTML5 doctype, recommendation/status badges, line items, discrepancy styling, ERP PO
    table, OCR/translation metadata, formatted source language, and pdfplumber-extracted PDF text.
    """
    log.info("--- [4/6] render_html generates complete standalone HTML5 audit report ---")
    rules = load_rules()
    report = reporting.build_report(
        invoice_id="22222222-2222-2222-2222-222222222222",
        version=1,
        review_cycle=0,
        effective=CLEAN_INVOICE,
        discrepancies=[_disc(Action.MANUAL_REVIEW, "price_mismatch", "Line 2 price deviation +10%")],
        erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
        recommendation=Recommendation.MANUAL_REVIEW,
        reasons=["manual_review: Line 2 price deviation +10%"],
        extraction_meta={"source_language": "de", "extraction_method": "tesseract",
                         "ocr_confidence": 88.5, "translation_confidence": 0.96},
        rules=rules,
    )
    report["summary"] = "Invoice flagged for unit price variance on SKU-302."
    html = reporting.render_html(report)

    log.info("  rendered HTML size=%d bytes", len(html))
    assert html.startswith("<!doctype html>")
    assert '<span class="badge manual_review">MANUAL_REVIEW</span>' in html
    assert "Invoice RE-2025-004" in html or "RE-2025-004" in html
    assert "HafenLogistik GmbH" in html
    assert "SKU-301" in html and "SKU-302" in html
    assert "price_mismatch" in html and 'class="manual_review-row"' in html
    assert "PO-1004" in html and "VEND-004" in html
    assert "OCR 88.5" in html and "0.96" in html
    assert "<tr><th>Source Language</th><td>German (de)</td></tr>" in html

    # Document view shows actual invoice status instead of recommendation as primary badge
    doc_html = reporting.render_html(report, invoice_status="awaiting_review", view="document")
    assert "Current Invoice Status" in doc_html
    assert '<span class="badge status-awaiting_review">AWAITING REVIEW</span>' in doc_html
    assert "System recommendation: Manual Review" in doc_html

    # Print-ready PDF export (both review and document views) readable by pdfplumber
    import io
    import pdfplumber

    pdf_review = reporting.render_pdf(report)
    pdf_doc = reporting.render_pdf(report, invoice_status="awaiting_review", view="document")
    assert pdf_review.startswith(b"%PDF-1.4") and pdf_doc.startswith(b"%PDF-1.4")
    with pdfplumber.open(io.BytesIO(pdf_review)) as pdf_r:
        text_r = "\n".join(p.extract_text() or "" for p in pdf_r.pages)
    with pdfplumber.open(io.BytesIO(pdf_doc)) as pdf_d:
        text_d = "\n".join(p.extract_text() or "" for p in pdf_d.pages)
    assert "HafenLogistik GmbH" in text_r and "MANUAL_REVIEW" in text_r and "PO-1004" in text_r
    assert "German (de)" in text_r and "German (de)" in text_d
    assert "AWAITING REVIEW" in text_d and "System recommendation: Manual Review" in text_d
    log.info("PASS [4/6]: Standalone HTML & PDF reports verified (review & document views, header, lines, discrepancies, ERP PO)")


def test_render_html_autoescapes_untrusted_invoice_xss():
    """Verify Jinja2 autoescaping neutralizes HTML/script payloads in vendor, line item, and summary."""
    log.info("--- [5/6] render_html autoescapes untrusted XSS payloads from invoice text ---")
    rules = load_rules()
    malicious = copy.deepcopy(CLEAN_INVOICE)
    malicious["header"]["vendor_name"] = '<script>alert("xss")</script> Evil Corp'
    malicious["line_items"][0]["description"] = '<img src=x onerror=alert(1)>'
    report = reporting.build_report(
        invoice_id="33333333-3333-3333-3333-333333333333",
        version=1, review_cycle=0, effective=malicious, discrepancies=[],
        erp_snapshot={}, recommendation=Recommendation.APPROVE, reasons=["ok"],
        extraction_meta={"source_language": "en", "extraction_method": "pdfplumber"},
        rules=rules,
    )
    report["summary"] = "<b>bold</b>"
    html = reporting.render_html(report)

    assert "<script>" not in html
    assert "&lt;script&gt;alert(&#34;xss&#34;)&lt;/script&gt;" in html
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&lt;b&gt;bold&lt;/b&gt;" in html
    log.info("PASS [5/6]: Jinja2 autoescape neutralizes all HTML/JS injection in report output")


def test_write_report_files_atomic_and_versioned(tmp_path: Path):
    """Verify write_report_files writes versioned JSON/HTML atomically without leaving .tmp files."""
    log.info("--- [6/6] write_report_files writes versioned JSON + HTML atomically with no .tmp leftovers ---")
    inv_id = "44444444-4444-4444-4444-444444444444"
    rep = {"invoice_id": inv_id, "version": 1, "recommendation": "approve", "total": Decimal("1760.00")}
    html = "<!doctype html><html><body>ok</body></html>"

    j1, h1 = reporting.write_report_files(tmp_path, inv_id, 1, rep, html)
    j2, h2 = reporting.write_report_files(tmp_path, inv_id, 2, {**rep, "version": 2}, html)

    folder = tmp_path / inv_id
    files_on_disk = sorted(p.name for p in folder.iterdir())
    log.info("  files written in %s: %s", folder.name, files_on_disk)
    assert files_on_disk == ["v1.html", "v1.json", "v2.html", "v2.json"]
    assert json.loads(Path(j1).read_text(encoding="utf-8"))["total"] == "1760.00"
    assert Path(h1).read_text(encoding="utf-8") == html
    assert Path(j2).exists() and Path(h2).exists()
    log.info("PASS [6/6]: Atomic versioned report files written cleanly with zero leftover temp files")
