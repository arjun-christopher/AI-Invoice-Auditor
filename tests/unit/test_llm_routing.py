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

from config.config import get_settings
from config.rules import load_pipeline, load_rules
from core_agents import business_validation, data_validation, parsing, reporting, translation
from core_agents.domain import ExtractedInvoice
from core_agents.rag_agents import rag, sql_tool
from core_agents.rag_agents.ragas_adapter import GatewayRagasEmbeddings
from integrations import llm, ollama_setup
from tests.conftest import CLEAN_INVOICE, PO, SKUS, VENDOR
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_llm_routing")

HAIKU = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
COHERE_CHAT = "bedrock/cohere.command-r-plus-v1:0"
NOVA = "bedrock/global.amazon.nova-2-lite-v1:0"
COHERE_EMBED = "bedrock/cohere.embed-english-v3"
TITAN_EMBED = "bedrock/amazon.titan-embed-text-v1"
OLLAMA_TRANS = "ollama_chat/gemma3:1b-it-q8_0"
OLLAMA_GEN = "ollama_chat/qwen3:1.7b"
OLLAMA_EMBED = "ollama/snowflake-arctic-embed2"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module test and LLM router logs into the paired grouped log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_llm_routing", "integrations.llm"),
    ) as path:
        log.info("=== START: LiteLLM Routing & Failover Unit Tests ===")
        yield path
        log.info("=== END: LiteLLM Routing & Failover Unit Tests ===")


def _resp(content: str, model: str = "") -> Any:
    """Build a minimal LiteLLM-compatible chat completion response stub."""
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


def _emb_resp(n: int, dim: int, model: str = "") -> Any:
    """Build a minimal LiteLLM-compatible embedding response with `n` vectors of size `dim`."""
    return SimpleNamespace(
        model=model,
        data=[{"embedding": [0.25] * dim} for _ in range(n)],
    )


@pytest.fixture
def bedrock_settings(monkeypatch: pytest.MonkeyPatch):
    """Configure Settings with 3 Bedrock chat models, 2 Bedrock embed models, and no Ollama.

    Resets router and active Ollama base state before yielding and again during teardown so
    each test starts from a deterministic Bedrock-only router configuration.
    """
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
    monkeypatch.setattr(s, "OLLAMA_API_BASE", "")
    monkeypatch.setattr(s, "LLM_OLLAMA_TRANSLATION_MODEL", "")
    monkeypatch.setattr(s, "LLM_OLLAMA_FALLBACK_MODEL", "")
    monkeypatch.setattr(s, "OLLAMA_EMBEDDING_MODEL", "")
    ollama_setup.set_active_ollama_base(None)
    llm.reset_router()
    yield s
    ollama_setup.set_active_ollama_base(None)
    llm.reset_router()


def test_normalize_model_id():
    """Verify `_normalize_model_id` prefixes bare Bedrock IDs while keeping prefixes and aliases."""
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
    """Verify each logical task tier and bare model ID routes to its configured primary model."""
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
        summary["strategy"],
        len(summary["chat_models"]),
        summary["embed_vector_store"],
        summary["embed_eval_chain"],
    )


def test_chat_cascading_failover_order(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    """Verify chat completions fail over in configured fallback order without duplicate attempts.

    Simulates `RateLimitError` on selected Bedrock models across four failure combinations and
    checks the exact sequence of attempted deployments for each task tier.
    """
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
    """Verify deployment cooldown state is shared across different task tiers on the same router.

    Triggers repeated `ServiceUnavailableError` failures on Haiku until it enters cooldown, then
    confirms both `reasoning` and `fast` requests skip Haiku immediately.
    """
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
    """Verify Qdrant embedding routing, eval Titan-to-Cohere failover, and dimension enforcement.

    Checks `search_document`/`search_query` routing with Cohere `input_type`, `eval` routing to
    Titan with fallback to Cohere when Titan fails or is unset, and `LLMOutputError` on dim mismatch.
    """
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
    """Verify Titan primary embeddings enforce 1536-dim vectors, batch size 16, and no `input_type`."""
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
    """Verify unregistered model names bypass the LiteLLM router and call `litellm.completion` directly."""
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
    """Verify every agent entrypoint dispatches to its designated Bedrock chat or eval embed tier.

    Stubs `litellm.completion` and `litellm.embedding` to record called model IDs while invoking
    parsing, validation, SQL, translation, RAG, reporting, and RAGAS embedding entrypoints.
    """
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
        clean_inv,
        load_rules(),
        load_pipeline(),
        ocr_confidence=95.0,
        english_text="Invoice RE-2025-004 HafenLogistik GmbH EUR 1760.00",
    )
    agent_checks.append(("data_validation.validate_invoice_data", chat_calls[-1][0]))
    assert chat_calls[-1][0] == HAIKU

    # Minimal ERP stub supplying PO, vendor, and SKU fixtures for business validation dispatch
    class _StubErp:
        def get_po(self, _po: str):
            return PO

        def get_vendor(self, _v: str):
            return VENDOR

        def get_sku(self, code: str):
            return SKUS.get(code)

    business_validation.validate_against_erp(
        clean_inv,
        _StubErp(),
        load_rules(),
        load_pipeline(),  # type: ignore[arg-type]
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

    reporting.summarize(
        {
            "invoice": CLEAN_INVOICE,
            "recommendation": "approve",
            "reasons": ["all checks passed"],
            "discrepancies": [],
        }
    )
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
    """Verify new chat and eval embed models register and fail over via comma-separated config IDs.

    Overrides `LLM_REASONING_MODEL`, `LLM_CHAT_FALLBACKS`, and `EMBEDDING_EVAL_MODEL` with new bare
    Bedrock IDs, resets the router, and asserts full 5-model chat and 3-model eval embed failover.
    """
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
    """Verify `parse_json_object` extracts plain/fenced/prose JSON and rejects invalid or empty output."""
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
    """Verify `llm.embed` short-circuits on `[]` and splits >96 inputs into 96-item Cohere batches."""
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


def test_ollama_fallback_strictly_after_all_aws_models_fail_and_task_aligned(
    bedrock_settings, monkeypatch: pytest.MonkeyPatch
):
    """Verify Ollama models stay isolated from cloud chains and activate only after all AWS models fail.

    Checks task-aligned local routing (`gemma3` for translation with 1-shot plain-text wrapping and
    echo confidence penalty; `qwen3` with `think=False` for RAG/parsing) plus cross-Ollama failover.
    """
    log.info("--- [12/16] AWS-first routing & task-aligned Ollama fallback (gemma3=translation, qwen3=other) ---")
    monkeypatch.setattr(bedrock_settings, "OLLAMA_API_BASE", "http://ollama:11434")
    monkeypatch.setattr(bedrock_settings, "LLM_OLLAMA_TRANSLATION_MODEL", "gemma3:1b-it-q8_0")
    monkeypatch.setattr(bedrock_settings, "LLM_OLLAMA_FALLBACK_MODEL", "qwen3:1.7b")
    llm.reset_router()

    summary = llm.routing_summary()
    assert summary["ollama_models"] == [OLLAMA_TRANS, OLLAMA_GEN]
    assert summary["ollama_targets"] == {"translation": OLLAMA_TRANS, "default": OLLAMA_GEN}
    assert summary["ollama_fallbacks"][OLLAMA_TRANS] == [OLLAMA_GEN]
    assert summary["ollama_fallbacks"][OLLAMA_GEN] == [OLLAMA_TRANS]
    # Primary cloud fallback chains MUST contain AWS/cloud models ONLY (never Ollama)
    for cloud_m, fb_list in summary["chat_fallbacks"].items():
        assert all(
            not m.startswith(("ollama/", "ollama_chat/")) for m in fb_list
        ), f"Ollama leaked into cloud chain {cloud_m}: {fb_list}"

    # 1) When ANY AWS model succeeds (even via AWS failover), Ollama is NEVER called
    calls: list[dict[str, Any]] = []
    failing: set[str] = {COHERE_CHAT}

    def fake_comp(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        calls.append({"model": model, "messages": messages, **kw})
        if model in failing:
            raise litellm.ServiceUnavailableError(message="down", llm_provider="bedrock", model=model)
        if "Translate" in messages[-1]["content"]:
            return _resp(
                json.dumps({"translated_text": "Invoice FAC-2025-003 Total 374.00", "confidence": 0.96}), model=model
            )
        if "Parse the structured invoice" in messages[-1]["content"]:
            return _resp(json.dumps(CLEAN_INVOICE), model=model)
        return _resp(f"served:{model}", model=model)

    monkeypatch.setattr(litellm, "completion", fake_comp)

    res_aws = translation.translate_to_english("Factura FAC-2025-003 Total 374.00", "es")
    attempted_aws = [c["model"] for c in calls]
    assert attempted_aws == [COHERE_CHAT, HAIKU]
    assert res_aws.confidence == 0.96
    log.info("  AWS-healthy translation failover stayed on AWS: %s", attempted_aws)

    # 2) When ALL AWS models fail: translation -> gemma3:1b-it-q8_0 (1-shot plain-text translation wrapped to JSON)
    llm.reset_router()
    calls.clear()
    failing = {HAIKU, COHERE_CHAT, NOVA}
    res_gemma = translation.translate_to_english("Factura FAC-2025-003 Total 374.00", "es")
    attempted_trans = [c["model"] for c in calls]
    assert attempted_trans == [COHERE_CHAT, HAIKU, NOVA, OLLAMA_TRANS]
    assert calls[-1].get("api_base") == "http://ollama:11434"
    assert "response_format" not in calls[-1]
    assert "think" not in calls[-1]
    assert len(calls[-1]["messages"]) == 4  # system + 1-shot user/assistant + actual invoice user message
    assert res_gemma.model == OLLAMA_TRANS
    assert res_gemma.confidence == 0.96
    log.info("  All-AWS-down translation -> gemma3:1b-it-q8_0 (1-shot plain-text): %s", attempted_trans)

    # 2b) Plain-text translation from gemma3:1b-it-q8_0 is wrapped into JSON with honest confidence
    llm.reset_router()
    calls.clear()

    def fake_plain_gemma(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        calls.append({"model": model, "messages": messages, **kw})
        if model in failing:
            raise litellm.ServiceUnavailableError(message="down", llm_provider="bedrock", model=model)
        return _resp("Invoice Number: RE-2025-004\nTotal Amount: 1760,00 EUR", model=model)

    monkeypatch.setattr(litellm, "completion", fake_plain_gemma)
    res_de = translation.translate_to_english("Rechnungsnummer: RE-2025-004\nGesamtbetrag: 1760,00 EUR", "de")
    assert res_de.text == "Invoice Number: RE-2025-004\nTotal Amount: 1760,00 EUR"
    assert res_de.confidence == 0.90
    assert res_de.model == OLLAMA_TRANS
    assert "Rechnungsnummer: RE-10" in calls[-1]["messages"][1]["content"]

    # 2c) If Ollama echoes source text verbatim, confidence is lowered to 0.40 (forces manual review)
    monkeypatch.setattr(
        litellm,
        "completion",
        lambda *, model, messages, **kw: (
            (_ for _ in ()).throw(litellm.ServiceUnavailableError(message="down", llm_provider="bedrock", model=model))
            if model in failing
            else _resp("Rechnungsnummer: RE-2025-004\nGesamtbetrag: 1760,00 EUR", model=model)
        ),
    )
    res_echo = translation.translate_to_english("Rechnungsnummer: RE-2025-004\nGesamtbetrag: 1760,00 EUR", "de")
    assert res_echo.confidence == 0.40
    monkeypatch.setattr(litellm, "completion", fake_comp)

    # 3) When ALL AWS models fail: RAG (shares COHERE_CHAT primary!) -> qwen3:1.7b (NOT gemma3!) with think=False
    llm.reset_router()
    calls.clear()
    out_rag = rag.answer_from_context("Why was invoice RE-2025-004 flagged?", "[1] Invoice RE-2025-004 price mismatch.")
    attempted_rag = [c["model"] for c in calls]
    assert attempted_rag == [COHERE_CHAT, HAIKU, NOVA, OLLAMA_GEN]
    assert calls[-1].get("think") is False
    assert out_rag == f"served:{OLLAMA_GEN}"
    log.info("  All-AWS-down RAG (same primary as translation) -> qwen3:1.7b: %s", attempted_rag)

    # 4) When ALL AWS models fail: parsing (reasoning) -> qwen3:1.7b with json_object, think=False & capped max_tokens
    llm.reset_router()
    calls.clear()
    inv = parsing.parse_invoice("Invoice RE-2025-004 HafenLogistik GmbH EUR 1760.00")
    attempted_parse = [c["model"] for c in calls]
    assert attempted_parse == [HAIKU, COHERE_CHAT, NOVA, OLLAMA_GEN]
    assert calls[-1].get("response_format") == {"type": "json_object"}
    assert calls[-1].get("think") is False
    assert calls[-1].get("max_tokens", 9999) <= 1200
    assert inv.header.invoice_no == "RE-2025-004"
    log.info("  All-AWS-down parsing -> qwen3:1.7b: %s", attempted_parse)

    # 5) When ALL AWS models AND qwen3:1.7b fail -> last-resort failover to gemma3:1b-it-q8_0
    llm.reset_router()
    calls.clear()
    failing = {HAIKU, COHERE_CHAT, NOVA, OLLAMA_GEN}
    out_last = llm.complete("summarize report", model="fast")
    attempted_last = [c["model"] for c in calls]
    assert attempted_last == [NOVA, HAIKU, COHERE_CHAT, OLLAMA_GEN, OLLAMA_TRANS]
    assert out_last == f"served:{OLLAMA_TRANS}"
    log.info("  All-AWS + qwen3 down -> last-resort gemma3:1b-it-q8_0: %s", attempted_last)
    log.info("PASS [12/16]: Strict AWS-first and task-aligned Ollama fallback verified")


def test_ollama_failure_re_raises_original_cloud_error(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    """Verify that when both Bedrock and Ollama fail, the original Bedrock exception is re-raised."""
    log.info("--- [13/16] When both AWS and Ollama are unavailable, original cloud error surfaces cleanly ---")
    monkeypatch.setattr(bedrock_settings, "OLLAMA_API_BASE", "http://ollama:11434")
    monkeypatch.setattr(bedrock_settings, "LLM_OLLAMA_TRANSLATION_MODEL", OLLAMA_TRANS)
    monkeypatch.setattr(bedrock_settings, "LLM_OLLAMA_FALLBACK_MODEL", OLLAMA_GEN)
    llm.reset_router()

    def always_fail(*, model: str, messages: list[dict[str, str]], **kw: Any) -> Any:
        if model.startswith("bedrock/"):
            raise litellm.BadRequestError(message="Bedrock Operation not allowed", llm_provider="bedrock", model=model)
        raise litellm.APIConnectionError(message="Ollama unreachable", llm_provider="ollama_chat", model=model)

    monkeypatch.setattr(litellm, "completion", always_fail)
    with pytest.raises(litellm.BadRequestError, match="Operation not allowed"):
        llm.complete("test", model="reasoning")
    log.info("PASS [13/16]: Unavailable Ollama preserves original Bedrock exception")


def test_ollama_auto_setup_support_check_discovery_and_pull(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    """Verify `ensure_ollama_ready` handles low-RAM hosts, selective model pulls, and unreachable Ollama."""
    log.info("--- [14/16] Ollama auto-setup: system capability guard, endpoint discovery & model pull ---")
    monkeypatch.setattr(bedrock_settings, "OLLAMA_API_BASE", "http://host.docker.internal:11434")
    monkeypatch.setattr(bedrock_settings, "LLM_OLLAMA_TRANSLATION_MODEL", OLLAMA_TRANS)
    monkeypatch.setattr(bedrock_settings, "LLM_OLLAMA_FALLBACK_MODEL", OLLAMA_GEN)

    # 1) Unsupported host (low RAM) -> gracefully skips without raising
    monkeypatch.setattr(ollama_setup, "_detect_total_ram_gb", lambda: 1.5)
    monkeypatch.setattr(ollama_setup, "_detect_free_disk_gb", lambda _p=".": 20.0)
    res_low = ollama_setup.ensure_ollama_ready(bedrock_settings)
    assert res_low["status"] == "unsupported"
    log.info("  low-RAM host -> status=%s (%s)", res_low["status"], res_low["reason"])

    # 2) Supported host -> discovers working endpoint & pulls only the missing model
    monkeypatch.setattr(ollama_setup, "_detect_total_ram_gb", lambda: 16.0)
    monkeypatch.setattr(ollama_setup, "_detect_free_disk_gb", lambda _p=".": 40.0)
    pulled: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ollama_setup,
        "discover_ollama_endpoint",
        lambda _cfg: ("http://ollama:11434", ["gemma3:1b-it-q8_0"]),
    )
    monkeypatch.setattr(
        ollama_setup,
        "pull_ollama_model",
        lambda base, tag, **kw: (pulled.append((base, tag)), True)[1],
    )
    res_ok = ollama_setup.ensure_ollama_ready(bedrock_settings, pull_missing=True)
    assert res_ok["status"] == "ready"
    assert res_ok["base"] == "http://ollama:11434"
    assert pulled == [("http://ollama:11434", "qwen3:1.7b")]
    assert ollama_setup.get_active_ollama_base() == "http://ollama:11434"
    log.info("  supported host -> discovered=%s pulled=%s", res_ok["base"], pulled)

    # 3) No Ollama reachable -> returns unavailable cleanly without raising
    ollama_setup.set_active_ollama_base(None)
    monkeypatch.setattr(ollama_setup, "discover_ollama_endpoint", lambda _cfg: (None, []))
    res_none = ollama_setup.ensure_ollama_ready(bedrock_settings)
    assert res_none["status"] == "unavailable"
    log.info("PASS [14/16]: Ollama auto-setup capability check, discovery, and selective pull verified")


def test_ollama_embed_fallback_for_qdrant_and_ragas_eval(bedrock_settings, monkeypatch: pytest.MonkeyPatch):
    """Verify Ollama `snowflake-arctic-embed2` fallback for Qdrant indexing, search, and RAGAS eval.

    Confirms AWS-first execution, unprefixed document vs `query:` prefixed query inputs on Arctic,
    RAGAS eval failover after Titan and Cohere fail, and preservation of Bedrock errors when all fail.
    """
    log.info("--- [15/16] LiteLLM Router Ollama snowflake-arctic-embed2 fallback for Qdrant & RAGAS eval ---")
    monkeypatch.setattr(bedrock_settings, "OLLAMA_API_BASE", "http://ollama:11434")
    monkeypatch.setattr(bedrock_settings, "OLLAMA_EMBEDDING_MODEL", "snowflake-arctic-embed2")
    llm.reset_router()

    summary = llm.routing_summary()
    assert summary["ollama_embed_models"] == [OLLAMA_EMBED]

    calls: list[dict[str, Any]] = []
    fail_cloud = False
    fail_ollama = False

    def fake_emb(*, model: str, input: list[str], **kw: Any) -> Any:
        calls.append({"model": model, "input": list(input), **kw})
        if fail_cloud and model.startswith("bedrock/"):
            raise litellm.ServiceUnavailableError(message="bedrock embed down", llm_provider="bedrock", model=model)
        if fail_ollama and model.startswith("ollama/"):
            raise litellm.APIConnectionError(message="ollama down", llm_provider="ollama", model=model)
        dim = 1024 if ("snowflake-arctic-embed" in model or "cohere" in model) else 1536
        return _emb_resp(len(input), dim, model=model)

    monkeypatch.setattr(litellm, "embedding", fake_emb)

    # 1) When AWS Bedrock succeeds, Ollama snowflake-arctic-embed2 is NEVER called
    vecs_aws = llm.embed(["invoice chunk"], input_type="search_document")
    assert len(vecs_aws) == 1 and len(vecs_aws[0]) == 1024
    assert [c["model"] for c in calls] == [COHERE_EMBED]

    # 2) When Bedrock fails for search_document -> falls back to ollama/snowflake-arctic-embed2 (1024-dim, unprefixed doc)
    calls.clear()
    fail_cloud = True
    vecs_doc = llm.embed(["Invoice INV-2025-100"], input_type="search_document")
    assert len(vecs_doc) == 1 and len(vecs_doc[0]) == 1024
    assert [c["model"] for c in calls] == [COHERE_EMBED, OLLAMA_EMBED]
    assert calls[-1]["api_base"] == "http://ollama:11434"
    assert calls[-1]["input"] == ["Invoice INV-2025-100"]
    assert llm.last_embed_model() == OLLAMA_EMBED

    # 3) When Bedrock fails for search_query -> falls back to ollama/snowflake-arctic-embed2 with Arctic query prefix
    calls.clear()
    llm.reset_router()
    vecs_q = llm.embed(["Why was INV-2025-100 flagged?"], input_type="search_query")
    assert len(vecs_q) == 1 and len(vecs_q[0]) == 1024
    assert [c["model"] for c in calls] == [COHERE_EMBED, OLLAMA_EMBED]
    assert calls[-1]["input"] == ["query: Why was INV-2025-100 flagged?"]

    # 4) When ALL Bedrock eval embed models (Titan + Cohere) fail -> RAGAS eval falls back to snowflake-arctic-embed2
    calls.clear()
    llm.reset_router()
    ragas_emb = GatewayRagasEmbeddings()
    evec = ragas_emb.embed_text("What is the total amount?")
    assert len(evec) == 1024
    assert [c["model"] for c in calls] == [TITAN_EMBED, COHERE_EMBED, OLLAMA_EMBED]
    assert calls[-1]["input"] == ["query: What is the total amount?"]

    # 5) When both Bedrock AND Ollama fail -> surfaces original Bedrock exception cleanly
    calls.clear()
    llm.reset_router()
    fail_ollama = True
    with pytest.raises(litellm.ServiceUnavailableError, match="bedrock embed down"):
        llm.embed(["test"], input_type="search_query")
    log.info("PASS [15/16]: Ollama snowflake-arctic-embed2 fallback for Qdrant & RAGAS eval verified")


def test_qdrant_isolated_fallback_collection_and_ollama_setup_embed_pull(
    bedrock_settings, monkeypatch: pytest.MonkeyPatch
):
    """Verify Ollama fallback vectors use an isolated Qdrant collection and auto-pull the embed model.

    Exercises in-memory Qdrant upsert, search, and Bedrock re-index cleanup across the primary and
    `_ollama_1024` collections, then verifies `ensure_ollama_ready` pulls missing Arctic embeddings.
    """
    log.info(
        "--- [16/16] Isolated Qdrant invoices_ollama_1024 collection & ollama_setup auto-pull for snowflake-arctic-embed2 ---"
    )
    from core_agents.domain import IndexChunk, SourceType
    from integrations import vector_store

    monkeypatch.setattr(bedrock_settings, "QDRANT_URL", ":memory:")
    monkeypatch.setattr(bedrock_settings, "QDRANT_COLLECTION", "invoices_test_iso")
    monkeypatch.setattr(bedrock_settings, "EMBEDDING_DIM", 1024)
    monkeypatch.setattr(bedrock_settings, "OLLAMA_API_BASE", "http://host.docker.internal:11434")
    monkeypatch.setattr(bedrock_settings, "LLM_OLLAMA_TRANSLATION_MODEL", OLLAMA_TRANS)
    monkeypatch.setattr(bedrock_settings, "LLM_OLLAMA_FALLBACK_MODEL", OLLAMA_GEN)
    monkeypatch.setattr(bedrock_settings, "OLLAMA_EMBEDDING_MODEL", OLLAMA_EMBED)

    vector_store.get_client.cache_clear()
    vector_store.ensure_collection()

    # Upsert 1024-dim Ollama fallback vectors -> auto-creates isolated invoices_test_iso_ollama_1024 (no collision with Bedrock!)
    import uuid

    ch = IndexChunk(
        point_id=uuid.uuid4(),
        invoice_id="inv-ollama-1",
        source_type=SourceType.INVOICE,
        language="en",
        chunk_no=0,
        chunk_text="Invoice INV-OLLAMA-1 Acme Corp total 500 EUR",
        vendor="Acme Corp",
        invoice_no="INV-OLLAMA-1",
        status="approved",
    )
    v_ollama = [0.1] * 1024
    written = vector_store.replace_invoice_points("inv-ollama-1", [ch], [v_ollama], embed_model=OLLAMA_EMBED)
    assert written == 1
    client = vector_store.get_client()
    assert client.collection_exists("invoices_test_iso")
    assert client.collection_exists("invoices_test_iso_ollama_1024")
    assert client.count("invoices_test_iso", exact=True).count == 0
    assert client.count("invoices_test_iso_ollama_1024", exact=True).count == 1
    assert vector_store.count_points("inv-ollama-1") == 1

    # Searching with 1024-dim Ollama query vector hits the isolated Ollama collection without colliding with Bedrock primary
    hits = vector_store.search(v_ollama, top_k=5, query_text="Acme Corp INV-OLLAMA-1", embed_model=OLLAMA_EMBED)
    assert len(hits) == 1 and hits[0].invoice_id == "inv-ollama-1"

    # Re-indexing the same invoice back onto Bedrock 1024-dim cleans stale Ollama point (zero double-count)
    v_bedrock = [0.2] * 1024
    vector_store.replace_invoice_points("inv-ollama-1", [ch], [v_bedrock], embed_model=COHERE_EMBED)
    assert vector_store.count_points("inv-ollama-1") == 1
    assert client.count("invoices_test_iso", exact=True).count == 1
    assert client.count("invoices_test_iso_ollama_1024", exact=True).count == 0
    vector_store.get_client.cache_clear()

    # Verify ollama_setup auto-pulls snowflake-arctic-embed2 alongside gemma3:1b-it-q8_0 and qwen3:1.7b
    monkeypatch.setattr(ollama_setup, "_detect_total_ram_gb", lambda: 16.0)
    monkeypatch.setattr(ollama_setup, "_detect_free_disk_gb", lambda _p=".": 40.0)
    pulled: list[str] = []
    monkeypatch.setattr(
        ollama_setup,
        "discover_ollama_endpoint",
        lambda _cfg: ("http://ollama:11434", ["gemma3:1b-it-q8_0", "qwen3:1.7b"]),
    )
    monkeypatch.setattr(
        ollama_setup,
        "pull_ollama_model",
        lambda _base, tag, **kw: (pulled.append(tag), True)[1],
    )
    res = ollama_setup.ensure_ollama_ready(bedrock_settings, pull_missing=True)
    assert res["status"] == "ready"
    assert pulled == ["snowflake-arctic-embed2"]
    log.info("PASS [16/16]: Isolated Qdrant fallback collection & ollama_setup snowflake-arctic-embed2 pull verified")


def test_multimodal_vision_completion_and_env_example_model_alignment(
    bedrock_settings, monkeypatch: pytest.MonkeyPatch
):
    """Verify multimodal ``complete_vision()`` routing/encoding and spec §7 model alignment in ``.env.example``."""
    from pathlib import Path

    log.info("--- [17/17] Multimodal Bedrock complete_vision() routing and .env.example alignment ---")
    monkeypatch.setattr(bedrock_settings, "LLM_VISION_MODEL", NOVA)
    llm.reset_router()

    captured: list[dict[str, Any]] = []

    def fake_comp(*, model: str, messages: list[dict[str, Any]], **kw: Any) -> Any:
        captured.append({"model": model, "messages": messages})
        return _resp("INVOICE INV-VIS-900\nTOTAL 500.00 USD", model=model)

    monkeypatch.setattr(litellm, "completion", fake_comp)

    summary = llm.routing_summary()
    assert summary["vision_model"] == NOVA
    assert summary["task_aliases"]["vision"] == NOVA

    out = llm.complete_vision(
        "Transcribe this invoice",
        [(b"\x89PNG\r\n\x1a\nfake-png-bytes", "image/png")],
        model="vision",
        system="Exact OCR engine",
        task="vision_ocr",
    )
    assert "INV-VIS-900" in out
    assert llm.last_served_model() == NOVA
    assert len(captured) == 1 and captured[0]["model"] == NOVA
    user_blocks = captured[0]["messages"][-1]["content"]
    assert isinstance(user_blocks, list) and len(user_blocks) == 2
    assert user_blocks[0]["type"] == "text"
    assert user_blocks[1]["type"] == "image_url"
    assert user_blocks[1]["image_url"]["url"].startswith("data:image/png;base64,")

    # Guards: empty image list and unconfigured vision model fail loudly
    with pytest.raises(ValueError, match="at least one"):
        llm.complete_vision("Transcribe", [])
    monkeypatch.setattr(bedrock_settings, "LLM_VISION_MODEL", "")
    with pytest.raises(ValueError, match="LLM_VISION_MODEL"):
        llm.complete_vision("Transcribe", [(b"abc", "image/png")])

    # Spec §7 alignment check on .env.example (Nova Lite for reasoning/fast/vision, Command R+ for translation/RAG, Cohere Rerank)
    env_example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
    env_map = {
        line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
        for line in env_example.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert env_map["LLM_REASONING_MODEL"] == NOVA
    assert env_map["LLM_FAST_MODEL"] == NOVA
    assert env_map["LLM_VISION_MODEL"] == NOVA
    assert env_map["LLM_TRANSLATION_MODEL"] == COHERE_CHAT
    assert env_map["LLM_RAG_MODEL"] == COHERE_CHAT
    assert env_map["RERANK_MODEL"] == "bedrock/cohere.rerank-v3-5:0"
    log.info("PASS [17/17]: Multimodal Bedrock vision routing & .env.example alignment verified")
