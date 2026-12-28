"""Unit tests verifying persona wiring across all 11 LLM-invoking agents.

Each test invokes the real agent function while intercepting integrations.llm
(complete / complete_json) to confirm:
  - the exact expected YAML persona is passed as the LLM `system` message,
  - retries keep sending the system persona,
  - the prompt body does not duplicate the persona, and
  - the agent parses, validates, and returns the expected result cleanly.

Grouped log output: tests/unit/test_agent_personas.log
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel

from core_agents import business_validation, data_validation, parsing, reporting, translation
from core_agents.domain import Action, EmailMetadata, ExtractedInvoice
from core_agents.rag_agents import rag, sql_tool
from core_agents.rag_agents.ragas_adapter import GatewayRagasLLM
from config import prompts
from config.rules import load_pipeline, load_rules
from integrations import llm
from tests.conftest import CLEAN_INVOICE, PO, SKUS, VENDOR
from tests.log_helper import capture_logs_to, preview

log = logging.getLogger("test_agent_personas")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture persona test and core agent logger output to a module log file."""
    with capture_logs_to(
        __file__,
        logger_names=(
            "test_agent_personas",
            "core_agents.translation",
            "core_agents.parsing",
            "core_agents.data_validation",
            "core_agents.business_validation",
            "core_agents.reporting",
            "core_agents.rag_agents.rag",
            "core_agents.rag_agents.sql_tool",
        ),
    ) as path:
        log.info("=== START: Agent-to-Persona Wiring Unit Tests (11 LLM Agents) ===")
        yield path
        log.info("=== END: Agent-to-Persona Wiring Unit Tests (11 LLM Agents) ===")


def _record_call(calls: list[dict[str, Any]], kind: str, prompt: str, *, model: str,
                 system: str | None = None, **kwargs: Any) -> None:
    """Append an intercepted LLM call record to calls and log a prompt preview."""
    calls.append({"kind": kind, "prompt": prompt, "model": model, "system": system, **kwargs})
    log.info(
        "Captured llm.%s | model=%s | system_present=%s (%d chars) | prompt_preview=%s",
        kind, model, bool(system), len(system or ""), preview(prompt, 110),
    )


def test_translation_agent_uses_translator_persona_and_preserves_on_retry(monkeypatch: pytest.MonkeyPatch):
    """Verify translate_to_english sends translator.yaml on initial and retry calls.

    Forces a retry by returning an empty translation on the first stubbed LLM call and
    asserts both attempts carry the translator system persona and parse the retry result.
    """
    log.info("--- [1/9] Testing core_agents.translation.translate_to_english (translator.yaml) ---")
    calls: list[dict[str, Any]] = []
    attempts = {"n": 0}

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> dict[str, Any]:
        _record_call(calls, "complete_json", prompt, model=model, system=system, **kw)
        attempts["n"] += 1
        if attempts["n"] == 1:
            return {"translated_text": "", "confidence": 0.0}  # force retry on empty translation
        return {
            "translated_text": "Invoice RE-2025-004\nPO-1004\nHafenLogistik GmbH\nTotal: 1760.00 EUR",
            "confidence": 0.98,
        }

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    result = translation.translate_to_english(
        "Rechnung RE-2025-004\nBestellung PO-1004\nHafenLogistik GmbH\nGesamtbetrag: 1760,00 EUR",
        "de",
    )

    expected = prompts.persona("translator")
    assert len(calls) == 2
    assert all(c["system"] == expected for c in calls)
    assert result.confidence == 0.98
    assert "HafenLogistik GmbH" in result.text
    log.info("PASS [1/9]: translator persona sent on initial call + retry | confidence=%.2f", result.confidence)


def test_parsing_agent_uses_invoice_parser_persona_and_preserves_on_retry(monkeypatch: pytest.MonkeyPatch):
    """Verify parse_invoice sends invoice_parser.yaml across validation retries.

    Returns an invalid payload on the first call to trigger a retry, then returns
    CLEAN_INVOICE and confirms both calls include the invoice_parser system persona.
    """
    log.info("--- [2/11] Testing core_agents.parsing.parse_invoice (invoice_parser.yaml) ---")
    calls: list[dict[str, Any]] = []
    attempts = {"n": 0}

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> dict[str, Any]:
        _record_call(calls, "complete_json", prompt, model=model, system=system, **kw)
        attempts["n"] += 1
        if attempts["n"] == 1:
            return {"bad": "missing header"}  # force retry
        return CLEAN_INVOICE

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    meta = EmailMetadata(subject="Rechnung RE-2025-004 - Bestellung PO-1004", attachments=["INV_DE_004.pdf"])
    invoice = parsing.parse_invoice("Invoice RE-2025-004 HafenLogistik GmbH EUR 1760.00", metadata=meta)

    expected = prompts.persona("invoice_parser")
    assert len(calls) == 2
    assert all(c["system"] == expected for c in calls)
    assert invoice.header.invoice_no == "RE-2025-004"
    assert invoice.header.total_amount == Decimal("1760.00")
    assert len(invoice.line_items) == 2
    log.info("PASS [2/11]: invoice_parser persona sent on initial call + retry | parsed %s (%d lines)",
             invoice.header.invoice_no, len(invoice.line_items))


def test_reporting_agent_uses_report_summarizer_persona(monkeypatch: pytest.MonkeyPatch):
    """Verify reporting.summarize sends report_summarizer.yaml as the system message.

    Stubs llm.complete and checks that the persona is passed in system without being
    duplicated inside the user prompt body.
    """
    log.info("--- [3/9] Testing core_agents.reporting.summarize (report_summarizer.yaml) ---")
    calls: list[dict[str, Any]] = []

    def fake_complete(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> str:
        _record_call(calls, "complete", prompt, model=model, system=system, **kw)
        return "Invoice RE-2025-004 from HafenLogistik GmbH passed all data and ERP checks; approval is recommended."

    monkeypatch.setattr(llm, "complete", fake_complete)
    report = {
        "invoice": CLEAN_INVOICE,
        "recommendation": "approve",
        "reasons": ["no discrepancies; all checks passed"],
        "discrepancies": [],
    }
    summary = reporting.summarize(report)

    expected = prompts.persona("report_summarizer")
    assert len(calls) == 1
    assert calls[0]["system"] == expected
    assert "You are Audit Report Summarizer" not in calls[0]["prompt"]
    assert "RE-2025-004" in summary
    log.info("PASS [3/9]: report_summarizer persona sent as system message (no prompt duplication) | summary='%s'",
             summary)


def test_query_router_uses_query_router_persona(monkeypatch: pytest.MonkeyPatch):
    """Verify rag.classify_question sends query_router.yaml when invoking the LLM.

    Uses a question that bypasses regex shortcuts so llm.complete_json is called, then
    checks the system persona and returned route/reason pair.
    """
    log.info("--- [4/9] Testing core_agents.rag_agents.rag.classify_question (query_router.yaml) ---")
    calls: list[dict[str, Any]] = []

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> dict[str, Any]:
        _record_call(calls, "complete_json", prompt, model=model, system=system, **kw)
        return {"route": "sql", "reason": "Asks for invoice status filtering by vendor."}

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    # Question intentionally avoids the regex shortcuts so it exercises the LLM router.
    route, reason = rag.classify_question("Invoices from HafenLogistik GmbH in May 2025?", invoice_id=None)

    expected = prompts.persona("query_router")
    assert len(calls) == 1
    assert calls[0]["system"] == expected
    assert route == "sql"
    assert reason
    log.info("PASS [4/9]: query_router persona verified | route=%s | reason='%s'", route, reason)


def test_sql_tool_uses_sql_analyst_persona(monkeypatch: pytest.MonkeyPatch):
    """Verify sql_tool.generate_sql uses sql_analyst.yaml and produces valid SQL.

    Intercepts llm.complete_json to assert the system persona, then passes the generated
    SELECT statement through sql_tool.validate_sql to confirm LIMIT wrapping.
    """
    log.info("--- [5/9] Testing core_agents.rag_agents.sql_tool.generate_sql (sql_analyst.yaml) ---")
    calls: list[dict[str, Any]] = []
    generated = "SELECT invoice_no, total_amount, currency FROM audit.v_invoice_summary WHERE status = 'approved'"

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> dict[str, Any]:
        _record_call(calls, "complete_json", prompt, model=model, system=system, **kw)
        return {"sql": generated}

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    sql = sql_tool.generate_sql("List approved invoices", invoice_id=None, max_rows=50)
    guarded = sql_tool.validate_sql(sql, max_rows=50)

    expected = prompts.persona("sql_analyst")
    assert len(calls) == 1
    assert calls[0]["system"] == expected
    assert sql == generated
    assert guarded.endswith("LIMIT 50")
    log.info("PASS [5/9]: sql_analyst persona verified | validated SQL: %s", guarded)


def test_sql_answer_uses_sql_answer_analyst_persona(monkeypatch: pytest.MonkeyPatch):
    """Verify rag.answer_from_rows uses sql_answer_analyst.yaml without duplication.

    Stubs llm.complete with a formatted summary string and confirms the persona is sent
    in system and omitted from the prompt body.
    """
    log.info("--- [6/9] Testing core_agents.rag_agents.rag.answer_from_rows (sql_answer_analyst.yaml) ---")
    calls: list[dict[str, Any]] = []

    def fake_complete(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> str:
        _record_call(calls, "complete", prompt, model=model, system=system, **kw)
        return "There is 1 approved invoice (RE-2025-004) totaling EUR 1,760.00."

    monkeypatch.setattr(llm, "complete", fake_complete)
    answer = rag.answer_from_rows(
        "How many approved invoices?",
        "SELECT invoice_no, total_amount, currency FROM audit.v_invoice_summary WHERE status = 'approved'",
        [{"invoice_no": "RE-2025-004", "total_amount": "1760.00", "currency": "EUR"}],
        max_rows=50,
    )

    expected = prompts.persona("sql_answer_analyst")
    assert len(calls) == 1
    assert calls[0]["system"] == expected
    assert "You are Audit Data Analyst" not in calls[0]["prompt"]
    assert "EUR 1,760.00" in answer
    log.info("PASS [6/9]: sql_answer_analyst persona verified | answer='%s'", answer)


def test_rag_answer_uses_rag_auditor_persona(monkeypatch: pytest.MonkeyPatch):
    """Verify rag.answer_from_context uses rag_auditor.yaml and skips empty context.

    Checks system persona delivery, citation cleanup in the returned answer, and that
    whitespace-only context returns rag.NOT_FOUND without calling the LLM.
    """
    log.info("--- [7/9] Testing core_agents.rag_agents.rag.answer_from_context (rag_auditor.yaml) ---")
    calls: list[dict[str, Any]] = []

    def fake_complete(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> str:
        _record_call(calls, "complete", prompt, model=model, system=system, **kw)
        return "Invoice RE-2025-004 was flagged due to a 10% unit price mismatch on SKU-302 [1]."

    monkeypatch.setattr(llm, "complete", fake_complete)
    context = "[1] (invoice RE-2025-004, report)\nLine 2 (SKU-302): unit price 11.00 vs PO 10.00 (+10.00%)."
    answer = rag.answer_from_context("Why was RE-2025-004 flagged?", context)

    expected = prompts.persona("rag_auditor")
    assert len(calls) == 1
    assert calls[0]["system"] == expected
    assert "You are Senior AP Audit Assistant" not in calls[0]["prompt"]
    assert "RE-2025-004" in answer and "[1]" not in answer
    assert rag.answer_from_context("Anything?", "   ") == rag.NOT_FOUND
    assert len(calls) == 1  # empty context does not call LLM
    log.info("PASS [7/9]: rag_auditor persona verified + empty-context short-circuit | answer='%s'", answer)


def test_query_rewriter_uses_query_rewriter_persona(monkeypatch: pytest.MonkeyPatch):
    """Verify rag.rewrite_query sends query_rewriter.yaml and returns the new query.

    Stubs llm.complete_json to return an expanded search query and asserts the expected
    system persona is attached.
    """
    log.info("--- [8/9] Testing core_agents.rag_agents.rag.rewrite_query (query_rewriter.yaml) ---")
    calls: list[dict[str, Any]] = []

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> dict[str, Any]:
        _record_call(calls, "complete_json", prompt, model=model, system=system, **kw)
        return {"query": "RE-2025-004 HafenLogistik GmbH discrepancy price mismatch manual_review"}

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    rewritten = rag.rewrite_query("Why did RE-2025-004 fail?", "RE-2025-004 fail")

    expected = prompts.persona("query_rewriter")
    assert len(calls) == 1
    assert calls[0]["system"] == expected
    assert "RE-2025-004" in rewritten
    log.info("PASS [8/9]: query_rewriter persona verified | rewritten='%s'", rewritten)


def test_ragas_adapter_uses_reflection_judge_persona_and_preserves_on_retry(monkeypatch: pytest.MonkeyPatch):
    """Verify GatewayRagasLLM sends reflection_judge.yaml across schema retries.

    Returns a schema-invalid payload on attempt 1 to trigger a Pydantic retry, then
    confirms both LLM calls include reflection_judge and return a parsed DummyVerdict.
    """
    log.info("--- [9/9] Testing core_agents.rag_agents.ragas_adapter.GatewayRagasLLM (reflection_judge.yaml) ---")
    calls: list[dict[str, Any]] = []
    attempts = {"n": 0}

    class DummyVerdict(BaseModel):
        faithful: bool
        reason: str

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> dict[str, Any]:
        _record_call(calls, "complete_json", prompt, model=model, system=system, **kw)
        attempts["n"] += 1
        if attempts["n"] == 1:
            return {"wrong_key": 123}  # trigger ValidationError retry
        return {"faithful": True, "reason": "All claims match retrieved context [1]."}

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    judge = GatewayRagasLLM("fake-judge-model")
    verdict = judge.generate("Evaluate faithfulness of the answer.", DummyVerdict)

    expected = prompts.persona("reflection_judge")
    assert len(calls) == 2
    assert all(c["system"] == expected for c in calls)
    assert verdict.faithful is True
    log.info("PASS [9/11]: reflection_judge persona sent on initial call + retry | verdict=%s",
             verdict.model_dump())


def test_data_validation_agent_uses_data_validator_persona(monkeypatch: pytest.MonkeyPatch):
    """Verify validate_invoice_data sends data_validator.yaml and parses LLM findings.

    Runs data validation on CLEAN_INVOICE with a stubbed LLM finding and confirms the
    system persona is passed without prompt duplication and mapped to Action.FLAG.
    """
    log.info("--- [10/11] Testing core_agents.data_validation.validate_invoice_data (data_validator.yaml) ---")
    calls: list[dict[str, Any]] = []

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> dict[str, Any]:
        _record_call(calls, "complete_json", prompt, model=model, system=system, **kw)
        return {
            "findings": [
                {
                    "check_code": "llm_unmapped_charge",
                    "field_name": "total_amount",
                    "line_no": None,
                    "invoice_value": "1760.00",
                    "expected_value": "1710.00",
                    "action": "flag",
                    "message": "Invoice text mentions a 50 EUR credit discount not reflected in header totals.",
                }
            ]
        }

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    inv = ExtractedInvoice.model_validate(CLEAN_INVOICE)
    inv.header.vendor_id = "VEND-004"
    findings = data_validation.validate_invoice_data(
        inv, load_rules(), load_pipeline(), ocr_confidence=95.0,
        english_text="Invoice RE-2025-004 ... Loyalty credit discount: -50.00 EUR",
    )

    expected = prompts.persona("data_validator")
    assert len(calls) == 1
    assert calls[0]["system"] == expected
    assert "You are Invoice Data Validation Auditor" not in calls[0]["prompt"]
    assert len(findings) == 1
    assert findings[0].check_code == "llm_unmapped_charge"
    assert findings[0].action == Action.FLAG
    log.info("PASS [10/11]: data_validator persona verified | finding=%s", findings[0].check_code)


def test_business_validation_agent_uses_business_validator_persona(monkeypatch: pytest.MonkeyPatch):
    """Verify validate_against_erp sends business_validator.yaml and parses findings.

    Uses an in-memory ERP stub and stubbed LLM response to confirm the system persona
    is sent without prompt duplication and the finding maps to Action.MANUAL_REVIEW.
    """
    log.info("--- [11/11] Testing core_agents.business_validation.validate_against_erp (business_validator.yaml) ---")
    calls: list[dict[str, Any]] = []

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any) -> dict[str, Any]:
        _record_call(calls, "complete_json", prompt, model=model, system=system, **kw)
        return {
            "findings": [
                {
                    "check_code": "llm_description_mismatch",
                    "field_name": "description",
                    "line_no": 1,
                    "invoice_value": "Luxury office chairs",
                    "erp_value": "Transportkisten",
                    "action": "manual_review",
                    "message": "Line 1 item code matches SKU-301, but description conflicts with ERP PO.",
                }
            ]
        }

    class _StubErp:
        def get_po(self, _po: str): return PO
        def get_vendor(self, _v: str): return VENDOR
        def get_sku(self, code: str): return SKUS.get(code)

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    inv = ExtractedInvoice.model_validate(CLEAN_INVOICE)
    inv.header.vendor_id = "VEND-004"
    findings, _ = business_validation.validate_against_erp(
        inv, _StubErp(), load_rules(), load_pipeline(),  # type: ignore[arg-type]
    )

    expected = prompts.persona("business_validator")
    assert len(calls) == 1
    assert calls[0]["system"] == expected
    assert "You are ERP Business Validation Auditor" not in calls[0]["prompt"]
    assert len(findings) == 1
    assert findings[0].check_code == "llm_description_mismatch"
    assert findings[0].action == Action.MANUAL_REVIEW
    log.info("PASS [11/11]: business_validator persona verified | finding=%s", findings[0].check_code)
