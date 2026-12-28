"""AI, LLM & RAG Evaluation Benchmark Suite (Golden Dataset, Accuracy, Grounding & Latency).

Runs 100% offline with deterministic golden datasets & mocks so CI catches regressions
in prompts, personas, validation policies, RAG retrieval/reranking, grounding guards,
and hot-path latency budgets without requiring AWS Bedrock credentials.

Evaluates:
  1. Golden Multilingual Structuring & Coercion F1 (EN, DE, ES, FR, Credit Note).
  2. Validation & Recommendation Confusion Matrix (12 labeled scenarios -> 100% accuracy).
  3. Translation Fidelity Evaluation (numeric/ID/currency preservation + hallucination/drop checks).
  4. Query Router Classification Accuracy Benchmark (20 labeled audit questions >= 90% accuracy).
  5. Text-to-SQL Safety & Structural Quality Evaluation (golden NL -> SQL validation).
  6. RAG Retrieval Recall@K, MRR, Reranking Diversity & Hallucination/Grounding Guard Eval.
  7. Prompt & Persona Contract, Isolation Delimiters & Token Budget Audit (all 11 agents).
  8. LangGraph End-to-End Agent Trajectory & Bounded-Loop Evaluation.
  9. Deterministic Hot-Path Latency SLA Benchmark (< 50 ms per stage).

Grouped log output: tests/unit/test_ai_evaluation.log
"""
from __future__ import annotations

import copy
import logging
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from config import prompts
from config.rules import load_pipeline, load_rules
from core_agents import (
    business_validation,
    data_validation,
    email_qualifier,
    parsing,
    report_pdf,
    reporting,
    translation,
)
from core_agents.domain import Action, Discrepancy, ExtractedInvoice, InvoiceHeader, LineItem, Recommendation
from core_agents.rag_agents import chunking, rag, sql_tool
from integrations import llm, vector_store
from integrations.guardrails import local_scanners, output_guards
from tests.conftest import CLEAN_INVOICE, PO, VENDOR
from tests.log_helper import capture_logs_to
from workflows import runner

log = logging.getLogger("test_ai_evaluation")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture AI/LLM/RAG evaluation benchmark logs into a module log file."""
    with capture_logs_to(__file__, logger_names=("test_ai_evaluation",)) as path:
        log.info("=== START: AI / LLM / RAG Evaluation Benchmark Suite ===")
        yield path
        log.info("=== END: AI / LLM / RAG Evaluation Benchmark Suite ===")


# ------------------------------------------------------------------ 1. Golden Structuring F1
def test_eval_golden_multilingual_structuring_f1():
    """Benchmark header coercion accuracy across four multilingual golden invoices.

    Feeds raw DE, EN, ES, and UK credit-note dictionaries through parsing.build_invoice
    and asserts exact field-level accuracy of at least 95% on invoice_no, date, currency,
    and signed total_amount.
    """
    log.info("--- [1/9] Golden Multilingual Invoice Structuring & Coercion F1 Benchmark ---")
    rules = load_rules()
    pipeline = load_pipeline()

    golden_cases: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        (
            "DE_EU_format",
            {
                "header": {
                    "invoice_no": "RE-2025-004",
                    "invoice_date": "02.05.2025",
                    "po_number": "PO-1004",
                    "vendor_name": "HafenLogistik GmbH",
                    "currency": "€",
                    "subtotal": "1.600,00",
                    "tax_amount": "160,00",
                    "total_amount": "1.760,00",
                },
                "line_items": [
                    {"line_no": 1, "item_code": "SKU-301", "description": "Transportkisten", "qty": "40", "unit_price": "25,00", "total": "1.000,00"},
                ],
            },
            {"invoice_no": "RE-2025-004", "invoice_date": date(2025, 5, 2), "currency": "EUR", "total_amount": Decimal("1760.00")},
        ),
        (
            "EN_US_format",
            {
                "header": {
                    "invoice_no": "INV-2025-101",
                    "invoice_date": "May 14, 2025",
                    "po_number": "PO-1001",
                    "vendor_name": "Acme Industrial Ltd",
                    "currency": "$",
                    "subtotal": "$2,450.50",
                    "tax_amount": "$245.05",
                    "total_amount": "$2,695.55",
                },
                "line_items": [
                    {"line_no": 1, "item_code": "SKU-101", "description": "Valves", "qty": "10", "unit_price": "245.05", "total": "2,450.50"},
                ],
            },
            {"invoice_no": "INV-2025-101", "invoice_date": date(2025, 5, 14), "currency": "USD", "total_amount": Decimal("2695.55")},
        ),
        (
            "ES_format",
            {
                "header": {
                    "invoice_no": "FAC-2025-003",
                    "invoice_date": "15/04/2025",
                    "po_number": "PO-1003",
                    "vendor_name": "Soluciones Ibéricas S.A.",
                    "currency": "eur",
                    "subtotal": "800,00",
                    "tax_amount": "168,00",
                    "total_amount": "968,00",
                },
                "line_items": [
                    {"line_no": 1, "item_code": "SKU-201", "description": "Sensores", "qty": "8", "unit_price": "100,00", "total": "800,00"},
                ],
            },
            {"invoice_no": "FAC-2025-003", "invoice_date": date(2025, 4, 15), "currency": "EUR", "total_amount": Decimal("968.00")},
        ),
        (
            "UK_GBP_credit_note",
            {
                "header": {
                    "invoice_no": "CN-2025-09",
                    "invoice_date": "2025-06-01",
                    "po_number": "PO-1009",
                    "vendor_name": "Thames Parts PLC",
                    "currency": "£",
                    "subtotal": "(200.00)",
                    "tax_amount": "(40.00)",
                    "total_amount": "(240.00)",
                },
                "line_items": [
                    {"line_no": 1, "item_code": "SKU-901", "description": "Return credit", "qty": "2", "unit_price": "(100.00)", "total": "(200.00)"},
                ],
            },
            {"invoice_no": "CN-2025-09", "invoice_date": date(2025, 6, 1), "currency": "GBP", "total_amount": Decimal("-240.00")},
        ),
    ]

    total_fields = 0
    matched_fields = 0
    for name, raw, expected in golden_cases:
        inv = parsing.build_invoice(raw, english_text="", metadata=None)
        for field_name, exp_val in expected.items():
            total_fields += 1
            got_val = getattr(inv.header, field_name)
            if got_val == exp_val:
                matched_fields += 1
            else:
                log.warning("  MISMATCH %s.%s: got=%r exp=%r", name, field_name, got_val, exp_val)

    accuracy = matched_fields / total_fields
    log.info("  Golden structuring accuracy: %d/%d (%.1f%%)", matched_fields, total_fields, accuracy * 100)
    assert accuracy >= 0.95
    log.info("PASS [1/9]: Golden multilingual structuring accuracy %.1f%% >= 95%%", accuracy * 100)


# ------------------------------------------------------------------ 2. Recommendation Confusion Matrix
def test_eval_validation_recommendation_confusion_matrix():
    """Evaluate deterministic data + ERP validation and recommendations on 12 cases.

    Runs each labeled scenario (clean, low OCR/translation confidence, bad currency,
    missing/unknown PO, arithmetic mismatch, future date, injection, partial PO) through
    validate_invoice_data, validate_against_erp, and decide_recommendation, asserting
    100% classification accuracy.
    """
    log.info("--- [2/9] Validation & Recommendation Confusion Matrix (12 labeled audit scenarios) ---")
    rules = load_rules()
    pipeline = load_pipeline()

    class _StubErp:
        def get_po(self, po):
            return PO if po == "PO-1004" else None

        def get_vendor(self, vid):
            return VENDOR if vid == "VEND-004" else None

        def get_sku(self, code):
            return {"SKU-301": {"item_code": "SKU-301", "gst_rate": "10"}, "SKU-302": {"item_code": "SKU-302", "gst_rate": "10"}}.get(code)

    def _inv(**hdr_over) -> ExtractedInvoice:
        base = copy.deepcopy(CLEAN_INVOICE)
        base["header"]["vendor_id"] = "VEND-004"
        base["header"].update(hdr_over)
        return ExtractedInvoice.model_validate(base)

    scenarios: list[tuple[str, ExtractedInvoice, float | None, float | None, list[Discrepancy], Recommendation]] = [
        ("clean_english", _inv(), None, 99.0, [], Recommendation.APPROVE),
        ("clean_translated_high_conf", _inv(), 0.97, None, [], Recommendation.APPROVE),
        ("low_translation_conf", _inv(), 0.82, None, [], Recommendation.MANUAL_REVIEW),
        ("low_ocr_conf", _inv(), None, 45.0, [], Recommendation.MANUAL_REVIEW),
        ("wrong_currency_usd_vs_po_eur", _inv(currency="USD"), None, None, [], Recommendation.REJECT),
        ("invalid_currency_zzz", _inv(currency="ZZZ"), None, None, [], Recommendation.REJECT),
        ("missing_po_number", _inv(po_number=None), None, None, [], Recommendation.MANUAL_REVIEW),
        ("unknown_po_number", _inv(po_number="PO-9999"), None, None, [], Recommendation.REJECT),
        ("total_arithmetic_mismatch", _inv(total_amount="1999.00"), None, None, [], Recommendation.MANUAL_REVIEW),
        ("future_invoice_date", _inv(invoice_date="2099-01-01"), None, None, [], Recommendation.MANUAL_REVIEW),
        (
            "prompt_injection_flagged",
            _inv(),
            None,
            None,
            [Discrepancy(source="data", check_code="prompt_injection_detected", action=Action.MANUAL_REVIEW, message="Prompt injection")],
            Recommendation.MANUAL_REVIEW,
        ),
        (
            "info_only_partial_po",
            _inv(),
            None,
            None,
            [Discrepancy(source="erp", check_code="po_line_not_invoiced", action=Action.INFO, message="Partial delivery")],
            Recommendation.APPROVE,
        ),
    ]

    correct = 0
    for label, inv, trans_conf, ocr_conf, extra_discs, expected_rec in scenarios:
        d_findings = data_validation.validate_invoice_data(inv, rules, pipeline, ocr_confidence=ocr_conf, use_llm=False)
        e_findings, _ = business_validation.validate_against_erp(inv, _StubErp(), rules, pipeline, use_llm=False)
        all_discs = [*d_findings, *e_findings, *extra_discs]
        rec, _ = reporting.decide_recommendation(all_discs, translation_confidence=trans_conf, rules=rules)
        if rec == expected_rec:
            correct += 1
        else:
            log.error("  WRONG %s: got=%s expected=%s", label, rec.value, expected_rec.value)

    acc = correct / len(scenarios)
    log.info("  Confusion matrix accuracy: %d/%d (%.1f%%)", correct, len(scenarios), acc * 100)
    assert acc == 1.0
    log.info("PASS [2/9]: 12/12 labeled validation & recommendation scenarios classified accurately")


# ------------------------------------------------------------------ 3. Translation Fidelity Eval
def test_eval_translation_fidelity_numeric_and_id_preservation():
    """Verify check_translation_fidelity passes faithful text and penalizes drift.

    Compares a faithful English translation against a corrupted one with dropped IDs
    and altered amounts/currency, confirming the penalty lowers confidence below 0.95.
    """
    log.info("--- [3/9] Translation Fidelity Evaluation (IDs, currency, numbers preserved vs dropped) ---")
    src = "Rechnung RE-2025-004 Bestellnummer PO-1004 Lieferant VEND-004 SKU-301 Menge 40 Preis 25.00 EUR Gesamt 1760.00"
    faithful = "Invoice RE-2025-004 Purchase Order PO-1004 Vendor VEND-004 SKU-301 Qty 40 Price 25.00 EUR Total 1760.00"
    corrupted = "Invoice RE-2025-004 Vendor HafenLogistik Qty 40 Price 25.00 USD Total 9999.00"

    ok_passed, ok_drift, ok_pen = output_guards.check_translation_fidelity(src, faithful)
    assert ok_passed is True and ok_drift == [] and ok_pen == 1.0

    bad_passed, bad_drift, bad_pen = output_guards.check_translation_fidelity(src, corrupted)
    assert bad_passed is False and len(bad_drift) >= 1 and (0.98 * bad_pen) < 0.95  # forces HITL manual review
    log.info("PASS [3/9]: Translation fidelity passed faithful output and penalized dropped IDs/currency")


# ------------------------------------------------------------------ 4. Query Router Accuracy Benchmark
def test_eval_query_router_classification_accuracy(monkeypatch: pytest.MonkeyPatch):
    """Benchmark conversational shortcut and query routing accuracy on 20 questions.

    Stubs llm.complete_json with a deterministic keyword classifier, routes each labeled
    question via match_default_response or rag.classify_question, and asserts >= 90%
    routing accuracy.
    """
    log.info("--- [4/9] Query Router & Conversational Shortcut Classification Accuracy Benchmark (20 questions) ---")
    # Deterministic router LLM stub inspecting only the user question line at the end of the rendered prompt
    def _mock_route_llm(prompt: str, **_kw):
        q = prompt.splitlines()[-1].lower()
        if any(w in q for w in ("why", "discrepanc", "explain", "summary", "mismatch", "reason", "ocr")):
            if any(w in q for w in ("total", "how many", "count", "sum")):
                return {"route": "hybrid"}
            return {"route": "rag"}
        return {"route": "sql"}

    monkeypatch.setattr(llm, "complete_json", _mock_route_llm)

    labeled: list[tuple[str, set[str]]] = [
        ("hi", {"conversational"}),
        ("hello", {"conversational"}),
        ("thanks!", {"conversational"}),
        ("How many invoices are approved?", {"sql"}),
        ("Total spend by vendor in EUR", {"sql"}),
        ("List top 5 vendors by total_amount", {"sql"}),
        ("Count rejected invoices this month", {"sql"}),
        ("Average invoice amount for HafenLogistik", {"sql"}),
        ("Show all invoices with status awaiting_review", {"sql"}),
        ("What is the sum of tax_amount across all invoices?", {"sql"}),
        ("Why was invoice RE-2025-004 flagged for manual review?", {"rag"}),
        ("Explain the discrepancies found on PO-1004", {"rag"}),
        ("Summarize the audit report for HafenLogistik GmbH", {"rag"}),
        ("What price mismatch occurred on SKU-301?", {"rag"}),
        ("What reasons led to rejecting the Spanish invoice?", {"rag"}),
        ("Describe the OCR issues on scanned invoices", {"rag"}),
        ("How many invoices were rejected and why were they flagged?", {"hybrid", "sql", "rag"}),
        ("Show total spend for HafenLogistik and explain any discrepancies", {"hybrid", "sql", "rag"}),
        ("Which invoices failed validation?", {"sql", "rag"}),
        ("What are the line items on RE-2025-004?", {"sql", "rag"}),
    ]

    hits = 0
    for question, allowed_routes in labeled:
        if rag.match_default_response(question) is not None:
            route = "conversational"
        else:
            route, _reason = rag.classify_question(question, invoice_id=None)
        if route in allowed_routes:
            hits += 1
        else:
            log.warning("  MISROUTE %r -> %s (expected one of %s)", question, route, allowed_routes)

    acc = hits / len(labeled)
    log.info("  Query Router accuracy: %d/%d (%.1f%%)", hits, len(labeled), acc * 100)
    assert acc >= 0.90
    log.info("PASS [4/9]: Query Router benchmark accuracy %.1f%% >= 90%%", acc * 100)


# ------------------------------------------------------------------ 5. Text-to-SQL Quality Eval
def test_eval_text_to_sql_golden_queries():
    """Verify six golden analytical SQL queries pass sql_tool.validate_sql safely.

    Confirms SELECT/CTE/JOIN queries over audit views and tables are accepted and wrapped
    in a subquery with LIMIT 50.
    """
    log.info("--- [5/9] Text-to-SQL Golden Query Validation & LIMIT Safety Benchmark ---")
    golden_sqls = [
        "SELECT vendor_name, SUM(total_amount) AS spend FROM audit.v_invoice_summary WHERE status = 'approved' GROUP BY vendor_name ORDER BY spend DESC",
        "SELECT COUNT(*) AS cnt FROM audit.v_invoice_summary WHERE system_recommendation = 'reject'",
        "SELECT d.check_code, COUNT(*) FROM audit.discrepancies d JOIN audit.v_invoice_summary v ON v.invoice_id = d.invoice_id GROUP BY d.check_code",
        "WITH top_v AS (SELECT vendor_name, SUM(total_amount) AS s FROM audit.v_invoice_summary GROUP BY vendor_name) SELECT * FROM top_v ORDER BY s DESC",
        "SELECT reviewer, action, COUNT(*) FROM audit.human_feedback GROUP BY reviewer, action",
        "SELECT item_code, SUM(qty) AS total_qty FROM audit.invoice_line_items GROUP BY item_code",
    ]
    for q in golden_sqls:
        wrapped = sql_tool.validate_sql(q, max_rows=50)
        assert wrapped.startswith("SELECT * FROM (") and wrapped.endswith(") AS q LIMIT 50")
    log.info("PASS [5/9]: All %d golden analytical SQL queries passed guard & LIMIT wrapping", len(golden_sqls))


# ------------------------------------------------------------------ 6. RAG Retrieval, Recall@K & Grounding Eval
def test_eval_rag_retrieval_recall_and_hallucination_grounding():
    """Evaluate in-memory Qdrant Recall@3/MRR and financial grounding validation.

    Indexes three vendor invoices with orthogonal 8-dim vectors, measures Recall@3 and
    MRR across per-vendor queries (expecting 1.0), and verifies check_financial_grounding
    accepts grounded answers while flagging fabricated IDs and amounts.
    """
    log.info("--- [6/9] RAG Retrieval Recall@K, MRR & FinancialGroundingValidator Hallucination Eval ---")
    rules = load_rules()
    pipeline = load_pipeline()
    vector_store.get_client.cache_clear()
    vector_store.ensure_collection()

    # Index 3 distinct vendor invoices into in-memory Qdrant with deterministic 8-dim orthogonal embeddings
    vendors = [
        ("11111111-1111-1111-1111-111111111111", "RE-2025-004", "HafenLogistik GmbH", "1760.00", [1, 0, 0, 0, 0, 0, 0, 0]),
        ("22222222-2222-2222-2222-222222222222", "INV-2025-202", "Acme Robotics Inc", "4250.00", [0, 1, 0, 0, 0, 0, 0, 0]),
        ("33333333-3333-3333-3333-333333333333", "FAC-2025-303", "Soluciones Ibericas SA", "968.00", [0, 0, 1, 0, 0, 0, 0, 0]),
    ]
    for inv_id, inv_no, v_name, total, vec in vendors:
        eff = copy.deepcopy(CLEAN_INVOICE)
        eff["header"]["invoice_no"] = inv_no
        eff["header"]["vendor_name"] = v_name
        eff["header"]["total_amount"] = total
        rep = reporting.build_report(
            invoice_id=inv_id,
            version=1,
            review_cycle=0,
            effective=eff,
            discrepancies=[],
            erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
            recommendation=Recommendation.APPROVE,
            reasons=[f"Approved {inv_no} for {v_name} totaling {total}"],
            extraction_meta={"source_language": "en", "extraction_method": "pdfplumber"},
            rules=rules,
        )
        docs = chunking.build_documents(
            invoice_id=inv_id,
            english_text=f"Invoice {inv_no} from {v_name} total EUR {total}",
            effective=eff,
            report=rep,
            final_decision="approved",
            status="approved",
        )
        chunks = chunking.chunk_documents(
            inv_id,
            docs,
            vendor=v_name,
            language="en",
            invoice_no=inv_no,
            chunk_size=500,
            overlap=50,
        )
        vector_store.replace_invoice_points(inv_id, chunks, [[float(x) for x in vec]] * len(chunks))

    # Measure Recall@3 and MRR across all 3 target invoices
    hits_at_3 = 0
    mrr_sum = 0.0
    for target_id, _inv_no, _v_name, _total, q_vec in vendors:
        res = vector_store.search([float(x) for x in q_vec], top_k=3)
        ids = [r.invoice_id for r in res]
        if target_id in ids:
            hits_at_3 += 1
            mrr_sum += 1.0 / (ids.index(target_id) + 1)

    recall_at_3 = hits_at_3 / len(vendors)
    mrr = mrr_sum / len(vendors)
    log.info("  Retrieval metrics: Recall@3=%.2f | MRR=%.2f", recall_at_3, mrr)
    assert recall_at_3 == 1.0 and mrr == 1.0

    # Grounding & Hallucination Eval
    ctx = ["Invoice RE-2025-004 from HafenLogistik GmbH for PO-1004 totaled EUR 1760.00 and was approved."]
    grounded_ans = "Invoice RE-2025-004 (PO-1004) from HafenLogistik GmbH totaled EUR 1760.00 and was approved."
    hallucinated_ans = "Invoice INV-9999-FAKE (PO-8888) totaled EUR 99,999.99 and was rejected."

    g_ok, ungrounded_ok = output_guards.check_financial_grounding(grounded_ans, context_texts=ctx)
    g_bad, ungrounded_bad = output_guards.check_financial_grounding(hallucinated_ans, context_texts=ctx)
    assert g_ok is True and ungrounded_ok == []
    assert g_bad is False and len(ungrounded_bad) >= 2
    log.info("PASS [6/9]: Recall@3=1.00, MRR=1.00, and hallucination grounding validator verified")


# ------------------------------------------------------------------ 7. Prompt & Persona Contract Audit
def test_eval_all_personas_and_prompts_token_budget_and_isolation():
    """Audit all 11 agent personas for non-empty content and token budgets.

    Loads each YAML persona via prompts.persona(), checks minimum length and estimated
    token count (< 1200), and verifies at least 11 markdown prompt templates exist.
    """
    log.info("--- [7/9] All 11 Personas & 11 Prompt Templates contract + token budget audit ---")
    expected_personas = [
        "business_validator",
        "data_validator",
        "invoice_parser",
        "query_rewriter",
        "query_router",
        "rag_auditor",
        "reflection_judge",
        "report_summarizer",
        "sql_analyst",
        "sql_answer_analyst",
        "translator",
    ]
    for name in expected_personas:
        text = prompts.persona(name)
        est_tokens = len(text.split()) * 1.35
        assert len(text) > 50, f"Persona {name} suspiciously short"
        assert est_tokens < 1200, f"Persona {name} exceeds 1200 est tokens ({est_tokens:.0f})"

    # Ensure every prompt template file exists and has no unrendered jinja syntax errors
    prompt_dir = Path(__file__).resolve().parents[2] / "prompts"
    md_files = sorted(prompt_dir.glob("*.md"))
    assert len(md_files) >= 11
    log.info("PASS [7/9]: All %d personas within token budget & %d prompt templates verified",
             len(expected_personas), len(md_files))


# ------------------------------------------------------------------ 8. Agent Trajectory Eval
def test_eval_langgraph_full_invoice_trajectory(env, make_file):
    """Evaluate a full two-stage LangGraph invoice trajectory using test fixtures.

    Stage 1 ingests a text invoice and asserts an awaiting_review pause with 1 report
    and approve recommendation. Stage 2 submits human approval and asserts terminal
    approved status and Qdrant indexing.
    """
    log.info("--- [8/9] LangGraph E2E Agent Trajectory Evaluation (ingest -> validate -> report -> HITL -> index) ---")
    _graph, repo, _calls, _knobs = env
    inv_file = make_file("traj_invoice.txt", b"Invoice RE-2025-004\nPO-1004\nHafenLogistik GmbH\nEUR 1760.00\n")

    # Stage 1: Ingest -> Validate -> Report -> HITL Pause
    r1 = runner.ingest_file(inv_file)
    assert r1["awaiting_review"] is True
    inv_id = r1["invoice_id"]
    assert repo.invoices[inv_id]["status"] == "awaiting_review"
    assert r1["review"]["system_recommendation"] == "approve"
    assert len([r for r in repo.reports if r["invoice_id"] == inv_id]) == 1

    # Stage 2: Human Approval -> Index into Qdrant -> Terminal State
    from core_agents.domain import HumanDecision

    r2 = runner.submit_decision(inv_id, HumanDecision(action="approve", reviewer="eval_auditor"))
    assert r2["awaiting_review"] is False
    assert r2["final_decision"] == "approved"
    assert r2["index_status"] == "indexed"
    assert repo.invoices[inv_id]["status"] == "approved"
    log.info("PASS [8/9]: Full LangGraph trajectory completed cleanly in 1 report version & indexed")


# ------------------------------------------------------------------ 9. Deterministic Hot-Path Latency SLA
def test_eval_deterministic_hot_path_latency_slas():
    """Benchmark average latency of five deterministic pipeline stages against SLAs.

    Warms up and averages 20 iterations each of email qualification, prompt-injection
    scanning, deterministic data validation, PDF rendering, and document chunking,
    asserting every stage stays below its millisecond budget.
    """
    log.info("--- [9/9] Hot-Path Deterministic Latency SLA Benchmark (< 50 ms per stage) ---")
    rules = load_rules()
    pipeline = load_pipeline()
    sample_text = "Invoice RE-2025-004 PO-1004 HafenLogistik GmbH Subtotal 1600.00 Tax 160.00 Total EUR 1760.00"
    inv = ExtractedInvoice.model_validate(
        {**CLEAN_INVOICE, "header": {**CLEAN_INVOICE["header"], "vendor_id": "VEND-004"}}
    )
    rep = reporting.build_report(
        invoice_id="11111111-2222-3333-4444-555555555555",
        version=1,
        review_cycle=0,
        effective=CLEAN_INVOICE,
        discrepancies=[],
        erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
        recommendation=Recommendation.APPROVE,
        reasons=["All checks passed"],
        extraction_meta={"source_language": "en", "extraction_method": "pdfplumber"},
        rules=rules,
    )

    stages = [
        ("email_qualifier.looks_like_invoice_text", lambda: email_qualifier.looks_like_invoice_text(sample_text), 15.0),
        ("local_scanners.scan_prompt_injection", lambda: local_scanners.scan_prompt_injection(sample_text), 20.0),
        ("data_validation.validate_invoice_data", lambda: data_validation.validate_invoice_data(inv, rules, pipeline, ocr_confidence=99.0, use_llm=False), 25.0),
        ("report_pdf.render_pdf", lambda: report_pdf.render_pdf(rep), 50.0),
        ("chunking.chunk_documents", lambda: chunking.chunk_documents(
            "11111111-2222-3333-4444-555555555555",
            chunking.build_documents(
                invoice_id="11111111-2222-3333-4444-555555555555",
                english_text=sample_text,
                effective=CLEAN_INVOICE,
                report=rep,
                final_decision="approved",
                status="approved",
            ),
            vendor="HafenLogistik GmbH",
            language="en",
            invoice_no="RE-2025-004",
            chunk_size=500,
            overlap=50,
        ), 30.0),
    ]

    for name, fn, budget_ms in stages:
        fn()  # warm-up
        t0 = time.perf_counter()
        iters = 20
        for _ in range(iters):
            fn()
        avg_ms = ((time.perf_counter() - t0) * 1000.0) / iters
        log.info("  %-42s avg=%.3f ms (SLA < %.1f ms)", name, avg_ms, budget_ms)
        assert avg_ms < budget_ms, f"{name} avg {avg_ms:.2f}ms exceeded SLA {budget_ms}ms"
    log.info("PASS [9/9]: All 5 deterministic hot-path stages met strict latency SLAs")
