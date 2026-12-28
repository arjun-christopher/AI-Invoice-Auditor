"""Integration tests verifying YAML personas end-to-end through the real LangGraph
workflows down to the LiteLLM message payload (`role="system"` + `role="user"`).

Unlike tests/integration/test_graph_wiring.py (which mocks out agent functions),
this suite runs the REAL agent implementations (translation, parsing, reporting,
query router, SQL generation, SQL answer, RAG answer, query rewriter, and RAGAS
reflection judge) through the REAL compiled main graph, mocking ONLY the
external network/LLM boundary (`litellm.completion`) so we verify the exact
system-role persona messages delivered to AWS Bedrock via LiteLLM.

Grouped log output: tests/integration/test_persona_pipeline.log
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

import litellm
import pytest

from core_agents import parsing, reporting, translation
from core_agents.domain import HumanDecision
from core_agents.rag_agents import rag, sql_tool
from core_agents.rag_agents.ragas_adapter import GatewayRagasLLM
from config import prompts
from integrations import llm
from tests.conftest import CLEAN_INVOICE
from tests.log_helper import capture_logs_to, preview
from workflows import runner

log = logging.getLogger("test_persona_pipeline")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture workflow and agent logs for the persona pipeline suite to a log file."""
    with capture_logs_to(
        __file__,
        logger_names=(
            "test_persona_pipeline",
            "workflows.ingestion.nodes",
            "workflows.validation.nodes",
            "workflows.query.nodes",
            "core_agents.translation",
            "core_agents.parsing",
            "core_agents.reporting",
            "core_agents.rag_agents.rag",
            "core_agents.rag_agents.sql_tool",
        ),
    ) as path:
        log.info("=== START: End-to-End Persona Pipeline Integration Tests ===")
        yield path
        log.info("=== END: End-to-End Persona Pipeline Integration Tests ===")


def _fake_litellm_resp(content: str) -> Any:
    """Build a minimal object matching LiteLLM's choices[0].message.content shape."""
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _identify_persona(system_text: str) -> str:
    """Match a LiteLLM system message against configured YAML personas and return its name."""
    for name in (
        "translator",
        "invoice_parser",
        "data_validator",
        "business_validator",
        "report_summarizer",
        "query_router",
        "sql_analyst",
        "sql_answer_analyst",
        "rag_auditor",
        "query_rewriter",
        "reflection_judge",
    ):
        if system_text == prompts.persona(name):
            return name
    return "UNKNOWN"


def test_ingestion_validation_reporting_pipeline_sends_all_personas_to_litellm(
    env, make_file, monkeypatch: pytest.MonkeyPatch
):
    """Run a German invoice through ingestion -> translation -> parsing -> ERP/data
    validation -> LLM report summary -> human approval -> Qdrant indexing."""
    log.info("--- Integration Test 1: Ingestion + Validation + Reporting + Indexing ---")
    _, repo, calls, knobs = env
    knobs["lang"] = ("de", 0.99)

    # Restore REAL agent functions + real llm.complete so they flow all the way to litellm.completion!
    monkeypatch.setattr(translation, "translate_to_english", _ORIGINAL["translate_to_english"])
    monkeypatch.setattr(parsing, "parse_invoice", _ORIGINAL["parse_invoice"])
    monkeypatch.setattr(llm, "complete", _ORIGINAL["llm_complete"])

    observed: list[dict[str, Any]] = []

    def fake_litellm_completion(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        assert len(messages) == 2
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        persona_name = _identify_persona(messages[0]["content"])
        observed.append({"persona": persona_name, "model": model, "user": messages[1]["content"]})
        log.info(
            "LiteLLM call #%d | persona=%s | model=%s | user_preview=%s",
            len(observed), persona_name, model, preview(messages[1]["content"], 100),
        )
        if persona_name == "translator":
            return _fake_litellm_resp(json.dumps({
                "translated_text": "INVOICE RE-2025-004 PO-1004 HafenLogistik GmbH EUR 1760.00",
                "confidence": 0.98,
            }))
        if persona_name == "invoice_parser":
            return _fake_litellm_resp(json.dumps(CLEAN_INVOICE))
        if persona_name in ("data_validator", "business_validator"):
            return _fake_litellm_resp(json.dumps({"findings": []}))
        if persona_name == "report_summarizer":
            return _fake_litellm_resp(
                "Invoice RE-2025-004 from HafenLogistik GmbH (EUR 1,760.00) passed all data and ERP checks "
                "against PO-1004 with no discrepancies, supporting approval."
            )
        raise AssertionError(f"Unexpected persona in ingestion/validation flow: {persona_name}")

    monkeypatch.setattr(litellm, "completion", fake_litellm_completion)

    res = runner.ingest_file(make_file("INV_DE_004.pdf"))
    invoice_id = res["invoice_id"]
    assert res["awaiting_review"]
    assert res["review"]["system_recommendation"] == "approve"
    assert [o["persona"] for o in observed] == [
        "translator",
        "invoice_parser",
        "data_validator",
        "business_validator",
        "report_summarizer",
    ]
    assert "HafenLogistik GmbH" in repo.reports[0]["summary"]

    decided = runner.submit_decision(invoice_id, HumanDecision(action="approve", reviewer="auditor-1"))
    assert decided["final_decision"] == "approved"
    assert decided["index_status"] == "indexed"
    assert "upsert" in calls.names
    log.info(
        "PASS Test 1: Full invoice lifecycle verified | personas_invoked=%s | final_decision=%s | index_status=%s",
        [o["persona"] for o in observed], decided["final_decision"], decided["index_status"],
    )


def test_query_pipeline_sql_and_rag_with_reflection_retry_sends_all_personas_to_litellm(
    env, monkeypatch: pytest.MonkeyPatch
):
    """Run real query agents through the compiled query subgraph:
      - SQL path: query_router -> sql_analyst -> sql_answer_analyst
      - RAG path with reflection retry: query_router -> rag_auditor -> reflection_judge -> query_rewriter -> rag_auditor
    """
    log.info("--- Integration Test 2: Query Subgraph (SQL + RAG + Reflection Retry) ---")
    monkeypatch.setattr(llm, "complete", _ORIGINAL["llm_complete"])
    monkeypatch.setattr(rag, "classify_question", _ORIGINAL["classify_question"])
    monkeypatch.setattr(sql_tool, "generate_sql", _ORIGINAL["generate_sql"])
    monkeypatch.setattr(rag, "answer_from_rows", _ORIGINAL["answer_from_rows"])
    monkeypatch.setattr(rag, "answer_from_context", _ORIGINAL["answer_from_context"])
    monkeypatch.setattr(rag, "rewrite_query", _ORIGINAL["rewrite_query"])

    observed: list[dict[str, Any]] = []
    rag_attempts = {"n": 0}

    def fake_litellm_completion(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        assert len(messages) == 2
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        persona_name = _identify_persona(messages[0]["content"])
        observed.append({"persona": persona_name, "model": model, "user": messages[1]["content"]})
        log.info(
            "LiteLLM call #%d | persona=%s | model=%s | user_preview=%s",
            len(observed), persona_name, model, preview(messages[1]["content"], 100),
        )
        if persona_name == "query_router":
            q = messages[1]["content"].rsplit("Question:", 1)[-1].lower()
            route = "sql" if "status" in q else "rag"
            return _fake_litellm_resp(json.dumps({"route": route, "reason": f"routed to {route}"}))
        if persona_name == "sql_analyst":
            return _fake_litellm_resp(json.dumps({
                "sql": "SELECT count(*) AS n FROM audit.v_invoice_summary WHERE status = 'approved'"
            }))
        if persona_name == "sql_answer_analyst":
            return _fake_litellm_resp("There is 1 approved invoice in the audit database.")
        if persona_name == "rag_auditor":
            rag_attempts["n"] += 1
            return _fake_litellm_resp(
                f"Attempt {rag_attempts['n']}: Invoice RE-2025-004 was approved with no discrepancies [1]."
            )
        if persona_name == "query_rewriter":
            return _fake_litellm_resp(json.dumps({
                "query": "RE-2025-004 HafenLogistik GmbH audit report approval discrepancies"
            }))
        if persona_name == "reflection_judge":
            return _fake_litellm_resp(json.dumps({"passed": True, "score": 0.95}))
        raise AssertionError(f"Unexpected persona in query flow: {persona_name}")

    monkeypatch.setattr(litellm, "completion", fake_litellm_completion)

    # 2A. SQL path (question avoids regex hints so query_router LLM is invoked)
    sql_out = runner.ask("Invoices with approved status for HafenLogistik?")
    assert sql_out["answer_source"] == "sql"
    assert "1 approved invoice" in sql_out["answer"]
    sql_personas = [o["persona"] for o in observed]
    assert sql_personas == ["query_router", "sql_analyst", "sql_answer_analyst"]
    log.info("Verified SQL query path personas: %s", sql_personas)

    # 2B. RAG path with 1 failed reflection -> query_rewriter -> 2nd rag_auditor attempt (passes)
    from pydantic import BaseModel

    class JudgeOut(BaseModel):
        passed: bool
        score: float

    reflect_calls = {"n": 0}

    def real_judge_reflect(question: str, answer: str, contexts: list[str]) -> rag.ReflectionResult:
        reflect_calls["n"] += 1
        judge = GatewayRagasLLM("fake-judge")
        out = judge.generate(f"Judge answer for: {question}", JudgeOut)
        passed = reflect_calls["n"] >= 2 and out.passed
        return rag.ReflectionResult(scores={"faithfulness": out.score if passed else 0.3}, passed=passed)

    monkeypatch.setattr(rag, "reflect", real_judge_reflect)

    start_idx = len(observed)
    rag_out = runner.ask("HafenLogistik GmbH invoice RE-2025-004 audit notes?")
    assert rag_out["answer_source"] == "rag"
    assert not rag_out["low_confidence"]
    rag_personas = [o["persona"] for o in observed[start_idx:]]
    assert rag_personas == [
        "query_router",
        "rag_auditor",
        "reflection_judge",
        "query_rewriter",
        "rag_auditor",
        "reflection_judge",
    ]
    log.info("PASS Test 2: Full Query SQL + RAG + Reflection pipeline verified | rag_personas=%s", rag_personas)


def test_llm_validation_findings_flow_through_reporting_html_pdf_and_indexing(
    env, make_file, monkeypatch: pytest.MonkeyPatch
):
    """Verify semantic LLM findings from BOTH validation agents propagate cleanly through
    reporting, recommendation, HTML/PDF rendering, HITL approval, and Qdrant indexing."""
    log.info("--- Integration Test 3: Hybrid LLM Validation Findings End-to-End ---")
    _, repo, calls, knobs = env
    knobs["lang"] = ("en", 0.99)
    monkeypatch.setattr(parsing, "parse_invoice", _ORIGINAL["parse_invoice"])
    monkeypatch.setattr(llm, "complete", _ORIGINAL["llm_complete"])

    def fake_litellm_completion(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        persona_name = _identify_persona(messages[0]["content"])
        if persona_name == "invoice_parser":
            return _fake_litellm_resp(json.dumps(CLEAN_INVOICE))
        if persona_name == "data_validator":
            return _fake_litellm_resp(json.dumps({
                "findings": [
                    {
                        "check_code": "llm_unmapped_charge",
                        "field_name": "total_amount",
                        "line_no": None,
                        "invoice_value": "1760.00",
                        "expected_value": "1710.00",
                        "action": "flag",
                        "message": "Invoice text references a 50.00 EUR discount not reflected in totals.",
                    }
                ]
            }))
        if persona_name == "business_validator":
            return _fake_litellm_resp(json.dumps({
                "findings": [
                    {
                        "check_code": "llm_description_mismatch",
                        "field_name": "description",
                        "line_no": 1,
                        "invoice_value": "Transport crates",
                        "erp_value": "Transportkisten",
                        "action": "manual_review",
                        "message": "Confirm unit packaging semantics match PO-1004 line 1.",
                    }
                ]
            }))
        if persona_name == "report_summarizer":
            return _fake_litellm_resp(
                "Invoice RE-2025-004 passed numeric rules but LLM semantic review flagged a discount note and line 1 check."
            )
        raise AssertionError(f"Unexpected persona: {persona_name}")

    monkeypatch.setattr(litellm, "completion", fake_litellm_completion)

    res = runner.ingest_file(make_file("INV_HYBRID.pdf"))
    invoice_id = res["invoice_id"]
    assert res["awaiting_review"]
    assert res["review"]["system_recommendation"] == "manual_review"
    report_row = repo.reports[0]
    codes = [d.check_code for d in report_row["discrepancies"]]
    assert codes == ["llm_unmapped_charge", "llm_description_mismatch"]

    # Confirm HTML and PDF rendering handle LLM findings cleanly without crashing
    html_out = reporting.render_html(report_row["report_json"])
    pdf_out = reporting.render_pdf(report_row["report_json"])
    assert "llm_unmapped_charge" in html_out and "llm_description_mismatch" in html_out
    assert pdf_out.startswith(b"%PDF-1.4")

    # Confirm HITL approval and Qdrant indexing succeed cleanly
    decided = runner.submit_decision(invoice_id, HumanDecision(action="approve", reviewer="auditor-1"))
    assert decided["final_decision"] == "approved" and decided["index_status"] == "indexed"
    assert "upsert" in calls.names
    log.info("PASS Test 3: Hybrid LLM findings propagated cleanly through report, HTML, PDF, HITL, and Qdrant")


# Capture unpatched references at import time so integration tests can bypass conftest's higher-level mocks.
_ORIGINAL = {
    "translate_to_english": translation.translate_to_english,
    "parse_invoice": parsing.parse_invoice,
    "llm_complete": llm.complete,
    "classify_question": rag.classify_question,
    "generate_sql": sql_tool.generate_sql,
    "answer_from_rows": rag.answer_from_rows,
    "answer_from_context": rag.answer_from_context,
    "rewrite_query": rag.rewrite_query,
}
