"""Unit tests for config-driven LiteLLM task routing, cascading failover,
shared cooldowns, embedding routing, and zero-code model extensibility.

Grouped log output: tests/unit/test_llm_routing.log
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

import litellm
import pytest

from agents import business_validation, data_validation, parsing, reporting, translation
from agents.domain import ExtractedInvoice
from agents.rag_agents import rag, sql_tool
from agents.rag_agents.ragas_adapter import GatewayRagasEmbeddings
from config.config import get_settings
from config.rules import load_pipeline, load_rules
from integrations import llm
from tests.conftest import CLEAN_INVOICE, PO, SKUS, VENDOR
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_llm_routing")

HAIKU = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
COHERE_CHAT = "bedrock/cohere.command-r-plus-v1:0"
NOVA = "bedrock/global.amazon.nova-2-lite-v1:0"
COHERE_EMBED = "bedrock/cohere.embed-english-v3"
TITAN_EMBED = "bedrock/amazon.titan-embed-text-v1"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    with capture_logs_to(
        __file__,
        logger_names=("test_llm_routing", "integrations.llm"),
    ) as path:
        log.info("=== START: LiteLLM Routing & Failover Unit Tests ===")
        yield path
        log.info("=== END: LiteLLM Routing & Failover Unit Tests ===")


def _resp(content: str, model: str = "") -> Any:
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


def _emb_resp(n: int, dim: int, model: str = "") -> Any:
    return SimpleNamespace(
        model=model,
        data=[{"embedding": [0.25] * dim} for _ in range(n)],
    )


@pytest.fixture
def bedrock_settings(monkeypatch: pytest.MonkeyPatch):
    """Configure Settings with the 3 Bedrock chat models and 2 Bedrock embed models."""
    s = get_settings()
    monkeypatch.setattr(s, "AWS_REGION_NAME", "us-east-1")
    monkeypatch.setattr(s, "LLM_REASONING_MODEL", HAIKU)
    monkeypatch.setattr(s, "LLM_TRANSLATION_MODEL", COHERE_CHAT)
    monkeypatch.setattr(s, "LLM_RAG_MODEL", COHERE_CHAT)
    monkeypatch.setattr(s, "LLM_FAST_MODEL", NOVA)
    monkeypatch.setattr(s, "LLM_CHAT_FALLBACKS", f"{HAIKU},{COHERE_CHAT},{NOVA}")
    monkeypatch.setattr(s, "EMBEDDING_MODEL", COHERE_EMBED)
    monkeypatch.setattr(s, "EMBEDDING_DIM", 1024)
    monkeypatch.setattr(s, "EMBEDDING_EVAL_MODEL", TITAN_EMBED)
    monkeypatch.setattr(s, "LLM_MAX_RETRIES", 0)
    monkeypatch.setattr(s, "LLM_ALLOWED_FAILS", 1)
    monkeypatch.setattr(s, "LLM_COOLDOWN_SECONDS", 60.0)
    monkeypatch.setattr(s, "LLM_ROUTING_STRATEGY", "latency-based-routing")
    llm.reset_router()
    yield s
    llm.reset_router()


def test_normalize_model_id():
    log.info("--- [1/11] Model ID normalization (Bedrock bare IDs, future providers, aliases, fakes) ---")
    cases = [
        ("global.amazon.nova-2-lite-v1:0", NOVA),
        ("us.anthropic.claude-haiku-4-5-20251001-v1:0", HAIKU),
        ("cohere.command-r-plus-v1:0", COHERE_CHAT),
        ("amazon.titan-embed-text-v1", TITAN_EMBED),
        ("cohere.embed-english-v3", COHERE_EMBED),
        ("deepseek.r1-v1:0", "bedrock/deepseek.r1-v1:0"),
        ("openai/gpt-4o-mini", "openai/gpt-4o-mini"),
        (HAIKU, HAIKU),
        ("reasoning", "reasoning"),
        ("fast", "fast"),
        ("fake", "fake"),
    ]
    for raw, expected in cases:
        actual = llm._normalize_model_id(raw)
        assert actual == expected
        log.info("  normalize(%r) -> %r", raw, actual)
    log.info("PASS [1/11]: All %d model ID normalization cases verified", len(cases))


def test_task_routing_selects_intended_primary_models(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [2/11] Primary task-tier routing (reasoning, translation, rag, fast, auto) ---")
    called: list[str] = []

    def fake_comp(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        called.append(model)
        return _resp("ok", model=model)

    monkeypatch.setattr(litellm, "completion", fake_comp)

    requests = [
        ("reasoning", HAIKU),
        ("translation", COHERE_CHAT),
        ("rag", COHERE_CHAT),
        ("fast", NOVA),
        ("auto", NOVA),
        ("global.amazon.nova-2-lite-v1:0", NOVA),
    ]
    for req_model, expected in requests:
        llm.complete("hi", model=req_model)
        log.info("  requested=%-32s -> routed=%s", req_model, called[-1])
        assert called[-1] == expected

    summary = llm.routing_summary()
    log.info(
        "PASS [2/11]: Active router summary | strategy=%s | chat_models=%d | embed_store=%s | eval_chain=%s",
        summary["strategy"], len(summary["chat_models"]), summary["embed_vector_store"], summary["embed_eval_chain"],
    )


def test_chat_cascading_failover_order(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [3/11] Cascading failover across all 3 chat models ---")
    failing: set[str] = set()
    attempted: list[str] = []

    def fake_comp(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        attempted.append(model)
        if model in failing:
            raise litellm.RateLimitError(message="throttled", llm_provider="bedrock", model=model)
        return _resp(f"from:{model}", model=model)

    monkeypatch.setattr(litellm, "completion", fake_comp)

    # 1) Reasoning (Haiku) fails -> Command R+
    failing = {HAIKU}
    out = llm.complete("extract", model=HAIKU)
    assert out == f"from:{COHERE_CHAT}"
    assert attempted == [HAIKU, COHERE_CHAT]
    log.info("  case 1 (Haiku throttled): attempted=%s -> served=%s", attempted, out)

    # 2) Reasoning (Haiku) AND Command R+ both fail -> Nova 2 Lite (no duplicate attempts)
    llm.reset_router()
    attempted.clear()
    failing = {HAIKU, COHERE_CHAT}
    out = llm.complete("extract", model="reasoning")
    assert out == f"from:{NOVA}"
    assert attempted == [HAIKU, COHERE_CHAT, NOVA]
    log.info("  case 2 (Haiku + Command R+ down): attempted=%s -> served=%s", attempted, out)

    # 3) Fast (Nova) + Haiku fail -> Command R+
    llm.reset_router()
    attempted.clear()
    failing = {NOVA, HAIKU}
    out = llm.complete("route", model="fast")
    assert out == f"from:{COHERE_CHAT}"
    assert attempted == [NOVA, HAIKU, COHERE_CHAT]
    log.info("  case 3 (Nova + Haiku down): attempted=%s -> served=%s", attempted, out)

    # 4) Translation (Command R+) fails -> Haiku
    llm.reset_router()
    attempted.clear()
    failing = {COHERE_CHAT}
    out = llm.complete("translate", model="translation")
    assert out == f"from:{HAIKU}"
    assert attempted == [COHERE_CHAT, HAIKU]
    log.info("  case 4 (Command R+ down): attempted=%s -> served=%s", attempted, out)
    log.info("PASS [3/11]: All 4 cascading failover chains verified with zero duplicate retries")


def test_shared_cooldown_skips_unhealthy_deployment_across_tasks(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [4/11] Shared deployment cooldown across tasks ---")
    failing = {HAIKU}
    attempted: list[str] = []

    def fake_comp(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        attempted.append(model)
        if model in failing:
            raise litellm.ServiceUnavailableError(message="unavailable", llm_provider="bedrock", model=model)
        return _resp(f"ok:{model}", model=model)

    monkeypatch.setattr(litellm, "completion", fake_comp)

    llm.complete("q1", model="reasoning")
    assert attempted == [HAIKU, COHERE_CHAT]
    log.info("  call 1 (reasoning, fail #1 on Haiku): attempted=%s", attempted)

    attempted.clear()
    llm.complete("q2", model="reasoning")
    assert attempted == [HAIKU, COHERE_CHAT]
    log.info("  call 2 (reasoning, fail #2 -> Haiku cooled down): attempted=%s", attempted)

    attempted.clear()
    llm.complete("q3", model="reasoning")
    assert attempted == [COHERE_CHAT]
    log.info("  call 3 (reasoning, Haiku skipped via cooldown): attempted=%s", attempted)

    failing.add(NOVA)
    attempted.clear()
    out = llm.complete("q4", model="fast")
    assert out == f"ok:{COHERE_CHAT}"
    assert attempted == [NOVA, COHERE_CHAT]
    log.info("  call 4 (fast, Nova fails & cooled-down Haiku skipped -> Command R+): attempted=%s", attempted)
    log.info("PASS [4/11]: Cooldown state verified as shared across reasoning and fast tasks")


def test_embedding_routing_qdrant_strict_and_eval_failover(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [5/11] Embedding routing (Qdrant strict Cohere + RAGAS eval Titan->Cohere failover) ---")
    seen: list[tuple[str, int, Any]] = []
    fail_titan = False

    def fake_emb(*, model: str, input: list[str], **kw: Any) -> Any:
        seen.append((model, len(input), kw.get("input_type")))
        if fail_titan and model == TITAN_EMBED:
            raise litellm.ServiceUnavailableError(message="titan down", llm_provider="bedrock", model=model)
        dim = 1024 if "cohere" in model else 1536
        return _emb_resp(len(input), dim, model=model)

    monkeypatch.setattr(litellm, "embedding", fake_emb)

    vecs = llm.embed(["chunk 1", "chunk 2"], input_type="search_document")
    assert len(vecs) == 2 and all(len(v) == 1024 for v in vecs)
    assert seen[-1] == (COHERE_EMBED, 2, "search_document")
    log.info("  search_document -> model=%s | batch=%d | input_type=%s | dim=%d", *seen[-1], len(vecs[0]))

    qvecs = llm.embed(["why was it flagged?"], input_type="search_query")
    assert len(qvecs) == 1 and len(qvecs[0]) == 1024
    assert seen[-1] == (COHERE_EMBED, 1, "search_query")
    log.info("  search_query    -> model=%s | batch=%d | input_type=%s | dim=%d", *seen[-1], len(qvecs[0]))

    evecs = llm.embed(["generated question"], input_type="eval")
    assert len(evecs) == 1 and len(evecs[0]) == 1536
    assert seen[-1] == (TITAN_EMBED, 1, None)
    log.info("  eval (primary)  -> model=%s | batch=%d | input_type=%s | dim=%d", *seen[-1], len(evecs[0]))

    seen.clear()
    fail_titan = True
    fb_vecs = llm.embed(["generated question"], input_type="eval")
    assert len(fb_vecs) == 1 and len(fb_vecs[0]) == 1024
    assert seen == [(TITAN_EMBED, 1, None), (COHERE_EMBED, 1, "search_query")]
    log.info("  eval (failover) -> attempted=%s | served_dim=%d", seen, len(fb_vecs[0]))

    # When EMBEDDING_EVAL_MODEL is unset/empty, eval cleanly falls back to EMBEDDING_MODEL
    seen.clear()
    monkeypatch.setattr(bedrock_settings, "EMBEDDING_EVAL_MODEL", "")
    llm.reset_router()
    empty_eval_vecs = llm.embed(["generated question"], input_type="eval")
    assert len(empty_eval_vecs) == 1 and len(empty_eval_vecs[0]) == 1024
    assert seen == [(COHERE_EMBED, 1, "search_query")]
    log.info("  eval (unset)    -> fell back directly to EMBEDDING_MODEL=%s", seen[0][0])

    monkeypatch.setattr(litellm, "embedding", lambda *, model, input, **kw: _emb_resp(len(input), 512, model=model))
    with pytest.raises(llm.LLMOutputError, match="EMBEDDING_DIM"):
        llm.embed(["bad dim"], input_type="search_query")
    log.info("  dim guard       -> raised LLMOutputError on dim=512 != EMBEDDING_DIM=1024")
    log.info("PASS [5/11]: Qdrant dim guard and eval Titan->Cohere failover verified")


def test_embedding_routing_when_titan_is_primary(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [6/11] Titan as primary Qdrant embedding model (1536-dim, bounded batch=16) ---")
    monkeypatch.setattr(bedrock_settings, "EMBEDDING_MODEL", TITAN_EMBED)
    monkeypatch.setattr(bedrock_settings, "EMBEDDING_DIM", 1536)
    llm.reset_router()

    batches: list[tuple[str, int, Any]] = []

    def fake_emb(*, model: str, input: list[str], **kw: Any) -> Any:
        batches.append((model, len(input), kw.get("input_type")))
        return _emb_resp(len(input), 1536, model=model)

    monkeypatch.setattr(litellm, "embedding", fake_emb)
    vecs = llm.embed([f"doc {i}" for i in range(20)], input_type="search_document")
    assert len(vecs) == 20 and all(len(v) == 1536 for v in vecs)
    assert batches == [(TITAN_EMBED, 16, None), (TITAN_EMBED, 4, None)]
    log.info("  embedded 20 docs in batches=%s (no Cohere input_type passed)", batches)
    log.info("PASS [6/11]: Titan primary embedding mode verified")


def test_non_routable_test_model_bypasses_router(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [7/11] Non-provider test model bypasses Router cleanly ---")
    called: list[str] = []

    def fake_comp(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        called.append(model)
        return _resp("direct", model=model)

    monkeypatch.setattr(litellm, "completion", fake_comp)
    assert llm.complete("hello", model="fake-test-model") == "direct"
    assert called == ["fake-test-model"]
    log.info("PASS [7/11]: Unregistered/test model %r bypassed Router directly", called[0])


def test_all_agents_dispatch_to_expected_bedrock_model_tiers(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [8/11] Agent-to-model tier dispatch across pipeline ---")
    chat_calls: list[tuple[str, str]] = []
    embed_calls: list[tuple[str, Any]] = []

    def fake_comp(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        user_msg = messages[-1]["content"]
        chat_calls.append((model, user_msg[:40]))
        if "Translate" in user_msg:
            return _resp(json.dumps({"translated_text": "Invoice 100", "confidence": 0.99}), model=model)
        if "Parse the structured invoice" in user_msg:
            return _resp(json.dumps(CLEAN_INVOICE), model=model)
        if "Review the structured invoice JSON" in user_msg:
            return _resp(json.dumps({"findings": []}), model=model)
        if "PostgreSQL SELECT" in user_msg:
            return _resp(json.dumps({"sql": "SELECT 1 FROM audit.v_invoice_summary"}), model=model)
        if "Classify the user's question" in user_msg:
            return _resp(json.dumps({"route": "rag", "reason": "needs context"}), model=model)
        if "Rewrite the question" in user_msg:
            return _resp(json.dumps({"query": "rewritten query"}), model=model)
        return _resp("concise answer [1]", model=model)

    def fake_emb(*, model: str, input: list[str], **kw: Any) -> Any:
        embed_calls.append((model, kw.get("input_type")))
        dim = 1024 if "cohere" in model else 1536
        return _emb_resp(len(input), dim, model=model)

    monkeypatch.setattr(litellm, "completion", fake_comp)
    monkeypatch.setattr(litellm, "embedding", fake_emb)

    agent_checks: list[tuple[str, str]] = []

    parsing.parse_invoice("Invoice RE-2025-004 HafenLogistik GmbH EUR 1760.00")
    agent_checks.append(("parsing.parse_invoice", chat_calls[-1][0]))
    assert chat_calls[-1][0] == HAIKU

    clean_inv = ExtractedInvoice.model_validate(CLEAN_INVOICE)
    clean_inv.header.vendor_id = "VEND-004"
    data_validation.validate_invoice_data(
        clean_inv, load_rules(), load_pipeline(), ocr_confidence=95.0,
        english_text="Invoice RE-2025-004 HafenLogistik GmbH EUR 1760.00",
    )
    agent_checks.append(("data_validation.validate_invoice_data", chat_calls[-1][0]))
    assert chat_calls[-1][0] == HAIKU

    class _StubErp:
        def get_po(self, _po: str): return PO
        def get_vendor(self, _v: str): return VENDOR
        def get_sku(self, code: str): return SKUS.get(code)

    business_validation.validate_against_erp(
        clean_inv, _StubErp(), load_rules(), load_pipeline(),  # type: ignore[arg-type]
    )
    agent_checks.append(("business_validation.validate_against_erp", chat_calls[-1][0]))
    assert chat_calls[-1][0] == HAIKU

    sql_tool.generate_sql("List approved invoices", invoice_id=None, max_rows=50)
    agent_checks.append(("sql_tool.generate_sql", chat_calls[-1][0]))
    assert chat_calls[-1][0] == HAIKU

    translation.translate_to_english("Rechnung 100", "de")
    agent_checks.append(("translation.translate_to_english", chat_calls[-1][0]))
    assert chat_calls[-1][0] == COHERE_CHAT

    rag.answer_from_context("Why flagged?", "[1] (invoice RE-1, report)\nMismatch.")
    agent_checks.append(("rag.answer_from_context", chat_calls[-1][0]))
    assert chat_calls[-1][0] == COHERE_CHAT

    reporting.summarize({
        "invoice": CLEAN_INVOICE,
        "recommendation": "approve",
        "reasons": ["all checks passed"],
        "discrepancies": [],
    })
    agent_checks.append(("reporting.summarize", chat_calls[-1][0]))
    assert chat_calls[-1][0] == NOVA

    rag.classify_question("Invoices from HafenLogistik in May?", invoice_id=None)
    agent_checks.append(("rag.classify_question", chat_calls[-1][0]))
    assert chat_calls[-1][0] == NOVA

    rag.answer_from_rows("How many?", "SELECT 1", [{"n": 1}], max_rows=50)
    agent_checks.append(("rag.answer_from_rows", chat_calls[-1][0]))
    assert chat_calls[-1][0] == NOVA

    rag.rewrite_query("Why failed?", "failed")
    agent_checks.append(("rag.rewrite_query", chat_calls[-1][0]))
    assert chat_calls[-1][0] == NOVA

    vec = GatewayRagasEmbeddings().embed_text("What is the invoice total?")
    assert len(vec) == 1536
    assert embed_calls[-1] == (TITAN_EMBED, None)
    agent_checks.append(("GatewayRagasEmbeddings", embed_calls[-1][0]))

    for agent_name, routed_model in agent_checks:
        log.info("  %-34s -> %s", agent_name, routed_model)
    log.info("PASS [8/11]: All %d agent entrypoints routed to their intended model tier", len(agent_checks))


def test_zero_code_extensibility_adding_future_models_via_config_only(
    bedrock_settings, monkeypatch: pytest.MonkeyPatch
):
    """Prove future chat & embed models can be added solely by adding model IDs in env/config."""
    log.info("--- [9/11] Zero-code extensibility: adding future chat & embed model IDs via config only ---")
    FUTURE_SONNET = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    FUTURE_DEEPSEEK = "deepseek.r1-v1:0"
    FUTURE_TITAN_V2 = "amazon.titan-embed-text-v2:0"

    # Add brand-new models purely via comma-separated model IDs (no bedrock/ prefix required!)
    monkeypatch.setattr(bedrock_settings, "LLM_REASONING_MODEL", f"{FUTURE_SONNET},{HAIKU}")
    monkeypatch.setattr(bedrock_settings, "LLM_CHAT_FALLBACKS", f"{HAIKU},{COHERE_CHAT},{NOVA},{FUTURE_DEEPSEEK}")
    monkeypatch.setattr(bedrock_settings, "EMBEDDING_EVAL_MODEL", f"{FUTURE_TITAN_V2},{TITAN_EMBED}")
    llm.reset_router()

    summary = llm.routing_summary()
    log.info("  registered chat models (%d): %s", len(summary["chat_models"]), summary["chat_models"])
    log.info("  registered eval embed chain: %s", summary["embed_eval_chain"])
    assert f"bedrock/{FUTURE_SONNET}" in summary["chat_models"]
    assert f"bedrock/{FUTURE_DEEPSEEK}" in summary["chat_models"]
    assert summary["embed_eval_chain"] == [f"bedrock/{FUTURE_TITAN_V2}", TITAN_EMBED, COHERE_EMBED]

    # Verify reasoning fails over: FUTURE_SONNET -> HAIKU -> COHERE_CHAT -> NOVA -> FUTURE_DEEPSEEK
    attempted_chat: list[str] = []

    def fake_comp(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        attempted_chat.append(model)
        if model != f"bedrock/{FUTURE_DEEPSEEK}":
            raise litellm.RateLimitError(message="throttled", llm_provider="bedrock", model=model)
        return _resp("served by future deepseek", model=model)

    monkeypatch.setattr(litellm, "completion", fake_comp)
    out = llm.complete("complex task", model=bedrock_settings.LLM_REASONING_MODEL)
    assert out == "served by future deepseek"
    assert attempted_chat == [
        f"bedrock/{FUTURE_SONNET}",
        HAIKU,
        COHERE_CHAT,
        NOVA,
        f"bedrock/{FUTURE_DEEPSEEK}",
    ]
    log.info("  chat failover chain verified (5 models): %s", attempted_chat)

    # Verify eval embed fails over: FUTURE_TITAN_V2 -> TITAN_EMBED -> COHERE_EMBED
    attempted_emb: list[str] = []

    def fake_emb(*, model: str, input: list[str], **kw: Any) -> Any:
        attempted_emb.append(model)
        if model != COHERE_EMBED:
            raise litellm.ServiceUnavailableError(message="down", llm_provider="bedrock", model=model)
        return _emb_resp(len(input), 1024, model=model)

    monkeypatch.setattr(litellm, "embedding", fake_emb)
    vecs = llm.embed(["check"], input_type="eval")
    assert len(vecs) == 1 and len(vecs[0]) == 1024
    assert attempted_emb == [f"bedrock/{FUTURE_TITAN_V2}", TITAN_EMBED, COHERE_EMBED]
    log.info("  eval embed failover chain verified (3 models): %s", attempted_emb)
    log.info("PASS [9/11]: Future chat & embed models added via model IDs alone with zero code changes")


def test_parse_json_object_and_llm_output_error_guards(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [10/11] parse_json_object (plain, fenced, prose-wrapped, invalid) & empty response guard ---")
    assert llm.parse_json_object('{"a": 1}') == {"a": 1}
    assert llm.parse_json_object('```json\n{"route": "sql"}\n```') == {"route": "sql"}
    assert llm.parse_json_object('Here is the JSON:\n{"ok": true}\nThanks!') == {"ok": True}

    for bad in ("no braces here", "[1, 2, 3]", "{broken: json}"):
        with pytest.raises(llm.LLMOutputError):
            llm.parse_json_object(bad)

    monkeypatch.setattr(litellm, "completion", lambda **kw: _resp("", model="fake-test-model"))
    with pytest.raises(llm.LLMOutputError, match="empty completion"):
        llm.complete("hi", model="fake-test-model")
    log.info("PASS [10/11]: JSON parsing tolerances and empty completion guards verified")


def test_embed_empty_list_and_cohere_batch_splitting(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    log.info("--- [11/11] embed() handles empty input [] and splits >96 Cohere batch cleanly ---")
    assert llm.embed([], input_type="search_document") == []

    batches: list[int] = []

    def fake_emb(*, model: str, input: list[str], **kw: Any) -> Any:
        batches.append(len(input))
        return _emb_resp(len(input), 1024, model=model)

    monkeypatch.setattr(litellm, "embedding", fake_emb)
    vecs = llm.embed([f"chunk {i}" for i in range(105)], input_type="search_document")
    log.info("  embedded 105 chunks in Cohere batches=%s", batches)
    assert len(vecs) == 105 and batches == [96, 9]
    log.info("PASS [11/11]: Empty embed short-circuit and Cohere 96-item batch splitting verified")
