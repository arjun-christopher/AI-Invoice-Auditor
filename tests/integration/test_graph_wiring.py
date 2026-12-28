"""End-to-end graph tests with real validation/reporting/chunking (see conftest.py).

Grouped log output: tests/integration/test_graph_wiring.log
"""
from __future__ import annotations

import copy
import json
import logging

import pytest

from config.config import get_settings
from workflows import runner
from core_agents.domain import HumanDecision
from tests.conftest import CLEAN_INVOICE, FakeErp
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_graph_wiring")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture workflow and test logs for this module into a grouped log file."""
    with capture_logs_to(
        __file__,
        logger_names=(
            "test_graph_wiring",
            "workflows.runner",
            "workflows.ingestion.nodes",
            "workflows.validation.nodes",
            "workflows.indexing.nodes",
            "workflows.query.nodes",
        ),
    ) as path:
        log.info("=== START: End-to-End LangGraph Wiring Integration Tests ===")
        yield path
        log.info("=== END: End-to-End LangGraph Wiring Integration Tests ===")


@pytest.fixture(autouse=True)
def _log_each_test(request):
    """Log the start and completion of each test case using its pytest node name."""
    log.info("--- RUN: %s ---", request.node.name)
    yield
    log.info("PASS: %s", request.node.name)


def decide(invoice_id, action, corrections=None):
    """Submit a HumanDecision for an invoice awaiting review and return runner output."""
    return runner.submit_decision(invoice_id, HumanDecision(action=action, reviewer="tester",
                                                            corrections=corrections or []))


def overpriced():
    """Return a deep copy of CLEAN_INVOICE with a +10% unit price increase on line 2."""
    inv = copy.deepcopy(CLEAN_INVOICE)
    inv["line_items"][1].update(unit_price="11.00", total="660.00")
    inv["header"].update(subtotal="1660.00", tax_amount="166.00", total_amount="1826.00")
    return inv


def test_clean_invoice_recommends_approve_then_indexes(env, make_file):
    """Verify a clean invoice recommends approval, derives vendor_id, and indexes on approve."""
    _, repo, calls, _ = env
    # Ingest a matching invoice and verify initial review state and file archival.
    res = runner.ingest_file(make_file())
    inv = res["invoice_id"]
    assert res["awaiting_review"] and res["review"]["system_recommendation"] == "approve"
    assert repo.reports[0]["discrepancies"] == []
    assert (get_settings().PROCESSED_DIR / "invoice.pdf").exists()
    report_file = json.loads(open(repo.reports[0]["json_path"]).read())
    assert report_file["invoice"]["header"]["vendor_id"] == "VEND-004"        # derived from the PO
    # Approve the review and confirm vector upsert and cache generation bump run.
    out = decide(inv, "approve")
    assert out["final_decision"] == "approved" and out["index_status"] == "indexed"
    assert "upsert" in calls.names and "bump" in calls.names


def test_price_deviation_needs_review_and_correction_fixes_it(env, make_file):
    """Verify a price mismatch triggers manual_review and reviewer corrections resolve it.

    Checks that applying field corrections re-validates to an approve recommendation
    while preserving the original extracted invoice values in the repository.
    """
    graph, repo, _, knobs = env
    knobs["invoice"] = overpriced()
    knobs["lang"] = ("de", 0.99)
    inv = runner.ingest_file(make_file("rechnung.docx"))["invoice_id"]
    first = repo.reports[0]
    assert first["recommendation"] == "manual_review"
    assert [d.check_code for d in first["discrepancies"]] == ["price_mismatch"]
    out = decide(inv, "manual_review", [
        {"field_path": "line_items[2].unit_price", "corrected_value": "10.00"},
        {"field_path": "line_items[2].total", "corrected_value": "600.00"},
        {"field_path": "header.subtotal", "corrected_value": "1600.00"},
        {"field_path": "header.tax_amount", "corrected_value": "160.00"},
        {"field_path": "header.total_amount", "corrected_value": "1760.00"}])
    assert out["awaiting_review"] and out["review"]["system_recommendation"] == "approve"
    assert repo.invoices[inv]["extracted"]["line_items"][1]["unit_price"] == "11.00"   # never overwritten
    assert decide(inv, "approve")["final_decision"] == "approved"


def test_wrong_currency_recommends_reject(env, make_file):
    """Verify an invoice with an unaccepted/mismatched currency recommends rejection."""
    _, repo, _, knobs = env
    inv = copy.deepcopy(CLEAN_INVOICE)
    inv["header"]["currency"] = "USD"
    knobs["invoice"] = inv
    runner.ingest_file(make_file())
    assert repo.reports[0]["recommendation"] == "reject"
    assert "currency_mismatch" in [d.check_code for d in repo.reports[0]["discrepancies"]]


def test_low_translation_confidence_blocks_auto_approve(env, make_file, monkeypatch):
    """Verify low translation confidence forces manual_review instead of approve."""
    _, repo, _, knobs = env
    from core_agents import translation
    knobs["lang"] = ("es", 0.9)
    monkeypatch.setattr(translation, "translate_to_english",
                        lambda t, s: translation.TranslationResult(text=t, confidence=0.80, model="fake"))
    runner.ingest_file(make_file())
    assert repo.reports[0]["recommendation"] == "manual_review"
    assert "translation confidence" in repo.reports[0]["reasons"][0]


def test_metadata_is_attached(env, make_file):
    """Verify matching email metadata JSON in METADATA_DIR is attached to the invoice."""
    _, repo, _, _ = env
    (get_settings().METADATA_DIR / "m.json").write_text(json.dumps(
        {"sender": "a@b.de", "subject": "Rechnung - Bestellung PO-1004", "language": "de",
         "attachments": ["INV_DE_004.docx"]}))
    inv = runner.ingest_file(make_file("INV_DE_004.docx"))["invoice_id"]
    assert repo.invoices[inv]["metadata"]["sender"] == "a@b.de"


def test_duplicate_content_is_skipped(env, make_file):
    """Verify identical file bytes under a new filename are detected as duplicate and skipped."""
    _, repo, calls, _ = env
    first = runner.ingest_file(make_file("a.pdf", b"same bytes"))
    second = runner.ingest_file(make_file("renamed.pdf", b"same bytes"))
    assert second["status"] == "duplicate" and calls.names.count("extract") == 1
    assert any(e["event"] == "duplicate" for e in repo.events)
    assert first["invoice_id"] in repo.invoices and second["invoice_id"] not in repo.invoices


def test_extraction_failure_goes_to_failed_folder_and_can_retry(env, make_file):
    """Verify extraction errors move the file to FAILED_DIR and allow subsequent retry."""
    _, repo, _, knobs = env
    knobs["extract_fail"] = True
    res = runner.ingest_file(make_file("x.pdf", b"bytes"))
    assert res["status"] == "failed" and len(res["errors"]) == 1
    assert (get_settings().FAILED_DIR / "x.pdf").exists()
    knobs["extract_fail"] = False
    assert runner.ingest_file(make_file("x.pdf", b"bytes"))["awaiting_review"]


def test_manual_review_loop_is_bounded(env, make_file):
    """Verify repeated manual_review decisions cap at 3 cycles and then auto-reject."""
    _, repo, _, knobs = env
    knobs["invoice"] = overpriced()
    inv = runner.ingest_file(make_file())["invoice_id"]
    # Cycle through the allowed review iterations, producing a new report each time.
    for cycle in range(3):
        out = decide(inv, "manual_review")
        assert out["awaiting_review"] and out["review"]["review_cycle"] == cycle + 1
    assert len(repo.reports) == 4
    # One additional manual_review exceeds the bound and terminates the interrupt.
    out = decide(inv, "manual_review")
    assert out["final_decision"] == "auto_rejected" and repo.invoices[inv]["status"] == "auto_rejected"
    with pytest.raises(runner.NotAwaitingReviewError):
        decide(inv, "approve")


def test_erp_down_then_revalidate(env, make_file):
    """Verify ERP outages set validation_error and allow revalidation on a new thread."""
    _, repo, _, _ = env
    FakeErp.down = True
    res = runner.ingest_file(make_file())
    inv = res["invoice_id"]
    assert res["status"] == "validation_error" and not res["awaiting_review"]
    FakeErp.down = False
    again = runner.revalidate(inv, requested_by="ops", reason="erp back")
    assert again["awaiting_review"] and again["thread_id"] != f"inv-{inv}"
    assert decide(inv, "approve")["final_decision"] == "approved"


def test_revalidate_refused_while_awaiting_review(env, make_file):
    """Verify revalidate() raises NotAwaitingReviewError if an invoice is awaiting review."""
    inv = runner.ingest_file(make_file())["invoice_id"]
    with pytest.raises(runner.NotAwaitingReviewError):
        runner.revalidate(inv, requested_by="ops", reason=None)


def test_corrections_only_with_manual_review():
    """Verify HumanDecision rejects corrections on approve and rejects unknown field paths."""
    with pytest.raises(ValueError):
        HumanDecision(action="approve", reviewer="x",
                      corrections=[{"field_path": "header.total_amount", "corrected_value": "1"}])
    with pytest.raises(ValueError):
        HumanDecision(action="manual_review", reviewer="x",
                      corrections=[{"field_path": "header.not_a_field", "corrected_value": "1"}])


def test_query_paths(env):
    """Verify query routing across RAG, answer cache, safe SQL, and unsafe-SQL RAG fallback."""
    _, _, calls, knobs = env
    assert runner.ask("why was it flagged?")["answer_source"] == "rag"
    assert runner.ask("why was it flagged?")["answer_source"] == "cache"
    knobs["route"] = "sql"
    knobs["sql"] = "SELECT count(*) AS n FROM audit.v_invoice_summary WHERE status = 'rejected'"
    assert runner.ask("how many rejected?")["answer_source"] == "sql"
    knobs["sql"] = "DELETE FROM audit.invoice_audit"
    assert runner.ask("delete all")["answer_source"] == "rag"          # unsafe SQL -> RAG fallback


def test_reflection_retry_then_low_confidence(env):
    """Verify failed reflection retries retrieval once, marks low_confidence, and skips cache."""
    _, _, calls, knobs = env
    knobs["reflect_pass"] = [False, False]
    out = runner.ask("vague question")
    assert out["low_confidence"] and calls.names.count("retrieve") == 2
    assert runner.ask("vague question")["answer_source"] != "cache"


def test_empty_question_fails_politely(env):
    """Verify whitespace-only questions fail cleanly with a polite fallback message."""
    out = runner.ask("   ")
    assert out["failed"] and out["answer"].startswith("Sorry")


def test_rag_llm_prompt_cache_reused_after_answer_cache_miss_and_skipped_on_low_confidence(env, monkeypatch):
    """Verify two-tier RAG caching across answer cache and prompt-hash LLM cache.

    Confirms that clearing Layer 1 (`rag:answer:*`) still serves verified replies from
    Layer 2 (`llm:{sha256(prompt)}`) without invoking generation or reflection LLMs,
    and that low-confidence replies are never persisted to the Layer 2 prompt cache.
    """
    from core_agents.rag_agents import rag
    from integrations import cache, llm

    _, _, calls, knobs = env
    # Exercise real answer_from_context through the compiled query graph with a fake LLM
    llm_calls = {"n": 0}
    reflect_calls = {"n": 0}
    llm_store: dict[str, tuple[str, int]] = {}
    ans_store: dict[str, dict] = {}

    def fake_complete(prompt: str, **kw):
        llm_calls["n"] += 1
        return f"Grounded RAG reply #{llm_calls['n']} for RE-2025-004 [1]."

    def counting_reflect(q, a, ctx):
        reflect_calls["n"] += 1
        passed = knobs["reflect_pass"].pop(0) if knobs["reflect_pass"] else False
        return rag.ReflectionResult(scores={"faithfulness": 1.0 if passed else 0.1}, passed=passed)

    monkeypatch.setattr(rag, "answer_from_context",
                        lambda q, c, *, use_cache=True, write_cache=True: _real_answer_from_context(
                            q, c, use_cache=use_cache, write_cache=write_cache))
    monkeypatch.setattr(rag, "reflect", counting_reflect)
    monkeypatch.setattr(llm, "complete", fake_complete)
    monkeypatch.setattr(cache, "get", lambda k: ans_store.get(k))
    monkeypatch.setattr(cache, "put", lambda k, v, ttl: ans_store.__setitem__(k, v))
    monkeypatch.setattr(cache, "get_llm_response", lambda p: llm_store.get(cache.make_llm_key(p), (None, 0))[0])
    monkeypatch.setattr(cache, "put_llm_response",
                        lambda p, r, ttl: llm_store.__setitem__(cache.make_llm_key(p), (r, ttl)))

    # 1) First call passes reflection -> caches both rag:answer:* and llm:{sha256(prompt)} with TTL
    knobs["reflect_pass"] = [True]
    out1 = runner.ask("why was RE-2025-004 flagged?")
    assert out1["answer"] == "Grounded RAG reply #1 for RE-2025-004."
    assert out1["answer_source"] == "rag"
    assert llm_calls["n"] == 1 and reflect_calls["n"] == 1
    assert len(llm_store) == 1
    stored_key, (stored_ans, stored_ttl) = next(iter(llm_store.items()))
    assert stored_key.startswith("llm:") and len(stored_key) == len("llm:") + 64
    assert stored_ans == out1["answer"] and stored_ttl > 0

    # 2) Clear top-level rag:answer:* (simulating bump_generation on an unrelated invoice):
    #    identical retrieved chunks -> same prompt -> serves strictly from llm:{sha256(prompt)}
    #    with 0 generation LLM calls AND 0 RAGAS reflection LLM calls, and repopulates rag:answer:*!
    ans_store.clear()
    out2 = runner.ask("why was RE-2025-004 flagged?")
    assert out2["answer"] == out1["answer"]
    assert out2["answer_source"] == "cache"
    assert llm_calls["n"] == 1 and reflect_calls["n"] == 1
    assert len(ans_store) == 1

    # 3) Next repeat hits top-level rag:answer:* directly (0 retrieve, 0 LLM, 0 reflection calls)
    retrieves_before = calls.names.count("retrieve")
    out3 = runner.ask("why was RE-2025-004 flagged?")
    assert out3["answer"] == out1["answer"] and out3["answer_source"] == "cache"
    assert calls.names.count("retrieve") == retrieves_before
    assert llm_calls["n"] == 1 and reflect_calls["n"] == 1

    # 4) Low-confidence answer (reflection fails all attempts) -> NEVER written to llm:{sha256(prompt)}
    knobs["reflect_pass"] = [False, False]
    out_low = runner.ask("ungrounded question?")
    assert out_low["low_confidence"] is True
    assert len(llm_store) == 1  # still only the verified prompt from step 1


def test_multiturn_large_response_hits_both_cache_layers_without_extra_llm_calls(env, monkeypatch):
    """Regression test for multi-turn cache miss after a large response:
    repeating a standalone question with prior chat history (including a large previous
    answer) must hit Layer 1 (`rag:answer:*`) with 0 LLM calls, and after a generation bump
    must hit Layer 2 (`llm:{sha256(prompt)}`) with 0 generation & 0 RAGAS calls.
    """
    from core_agents.rag_agents import rag
    from integrations import cache, llm

    _, _, calls, knobs = env
    contextualize_llm_calls = {"n": 0}
    gen_llm_calls = {"n": 0}
    reflect_calls = {"n": 0}
    ans_store: dict[str, dict] = {}
    llm_store: dict[str, tuple[str, int]] = {}

    large_answer = "\n".join(
        f"- Invoice RE-2025-{i:04d} (PO-{1000 + i}, HafenLogistik GmbH): Flagged for +10% unit price variance."
        for i in range(60)
    )
    assert len(large_answer) > 5000

    def counting_complete_json(prompt: str, **kw):
        contextualize_llm_calls["n"] += 1
        return {"question": "Rewritten differently each time"}

    def counting_complete(prompt: str, **kw):
        gen_llm_calls["n"] += 1
        return large_answer

    def counting_reflect(q, a, ctx):
        reflect_calls["n"] += 1
        return rag.ReflectionResult(scores={"faithfulness": 0.95}, passed=True)

    monkeypatch.setattr(rag, "answer_from_context", _real_answer_from_context)
    monkeypatch.setattr(rag, "reflect", counting_reflect)
    monkeypatch.setattr(llm, "complete_json", counting_complete_json)
    monkeypatch.setattr(llm, "complete", counting_complete)
    monkeypatch.setattr(cache, "get", lambda k: ans_store.get(k))
    monkeypatch.setattr(cache, "put", lambda k, v, ttl: ans_store.__setitem__(k, v))
    monkeypatch.setattr(cache, "get_llm_response", lambda p: llm_store.get(cache.make_llm_key(p), (None, 0))[0])
    monkeypatch.setattr(cache, "put_llm_response",
                        lambda p, r, ttl: llm_store.__setitem__(cache.make_llm_key(p), (r, ttl)))

    prior_history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "Hello! I'm the Audit Assistant."},
    ]
    question = "Why were the invoices flagged and what discrepancies were detected?"

    # 1) First time asked with prior history -> runs RAG once, caches both Layer 1 and Layer 2
    out1 = runner.ask(question, history=prior_history)
    assert out1["answer"] == large_answer
    assert out1["answer_source"] == "rag"
    assert contextualize_llm_calls["n"] == 0
    assert gen_llm_calls["n"] == 1 and reflect_calls["n"] == 1

    # 2) Repeat the EXACT SAME question with the LARGE response now in chat_history:
    #    MUST hit Layer 1 (`rag:answer:*`) with 0 contextualize, 0 retrieve, 0 generation, 0 RAGAS calls!
    grown_history = [
        *prior_history,
        {"role": "user", "content": question},
        {"role": "assistant", "content": large_answer[:4000]},
    ]
    retrieves_before = calls.names.count("retrieve")
    out2 = runner.ask(question, history=grown_history)
    assert out2["answer"] == large_answer
    assert out2["answer_source"] == "cache"
    assert calls.names.count("retrieve") == retrieves_before
    assert contextualize_llm_calls["n"] == 0
    assert gen_llm_calls["n"] == 1 and reflect_calls["n"] == 1

    # 3) Simulate generation bump on an unrelated invoice (Layer 1 cleared):
    #    Repeating with grown_history MUST hit Layer 2 (`llm:{sha256(prompt)}`) with 0 gen & 0 RAGAS calls!
    ans_store.clear()
    out3 = runner.ask(question, history=grown_history)
    assert out3["answer"] == large_answer
    assert out3["answer_source"] == "cache"
    assert contextualize_llm_calls["n"] == 0
    assert gen_llm_calls["n"] == 1 and reflect_calls["n"] == 1
    assert len(ans_store) == 1  # Layer 1 repopulated


from core_agents.rag_agents.rag import answer_from_context as _real_answer_from_context  # noqa: E402
