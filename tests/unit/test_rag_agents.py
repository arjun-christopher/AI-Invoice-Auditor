"""Unit tests for ALL RAG & Query Sub-Agents (Spec 3.6 & 5.1).

Sub-services verified individually:
  1. Indexing / Chunking Agent   (core_agents/rag_agents/chunking.py + workflows/indexing:
                                  dual invoice/report docs, deterministic uuid5 point_id,
                                  chunk overlap, reindex, index_failed isolation)
  2. Query Router Agent          (core_agents/rag_agents/rag.py: regex SQL/RAG shortcuts,
                                  LLM classification, fallback to RAG on LLM error)
  3. Text-to-SQL & SQL Guard     (core_agents/rag_agents/sql_tool.py + rag.answer_from_rows:
                                  safe SELECT/CTE + LIMIT wrap, injection/write/schema
                                  blocks, READ ONLY txn + 5s timeout, _jsonable,
                                  SQL failure -> automatic RAG fallback)
  4. Retrieval Agent             (core_agents/rag_agents/rag.py retrieve(): search_query embed
                                  + Qdrant invoice_id & vendor filtering)
  5. Augmentation Agent          (core_agents/rag_agents/rag.py rerank_and_build_context():
                                  deduplication, optional litellm.rerank, reranker error
                                  fallback to vector order, [n] citations)
  6. Generation Agent            (core_agents/rag_agents/rag.py answer_from_context():
                                  grounded generation + empty context NOT_FOUND short-circuit)
  7. Reflection Agent & Rewriter (core_agents/rag_agents/rag.py reflect() & rewrite_query() +
                                  ragas_adapter.py GatewayRagasLLM & GatewayRagasEmbeddings:
                                  RAG Triad pass/fail/NaN, disabled/error bypass,
                                  async adapters, retry -> low_confidence not cached)

Grouped log output: tests/unit/test_rag_agents.log
"""
from __future__ import annotations

import asyncio
import logging
import math
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import litellm
import pytest
from pydantic import BaseModel

from core_agents.domain import RetrievedChunk, SourceType
from core_agents.rag_agents import chunking, rag, sql_tool
from core_agents.rag_agents.ragas_adapter import GatewayRagasEmbeddings, GatewayRagasLLM
from config.config import get_settings
from config.rules import load_pipeline
from integrations import cache, llm, vector_store
from tests.conftest import CLEAN_INVOICE
from tests.log_helper import capture_logs_to, preview
from workflows import runner
from workflows.indexing.graph import build_indexing_graph

log = logging.getLogger("test_rag_agents")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module-scoped logs from RAG, SQL, indexing, and query loggers into a single file."""
    with capture_logs_to(
        __file__,
        logger_names=(
            "test_rag_agents",
            "core_agents.rag_agents.rag",
            "core_agents.rag_agents.sql_tool",
            "workflows.indexing.nodes",
            "workflows.query.nodes",
        ),
    ) as path:
        log.info("=== START: RAG & Query Sub-Agents Unit Tests (All 7 Sub-Services) ===")
        yield path
        log.info("=== END: RAG & Query Sub-Agents Unit Tests (All 7 Sub-Services) ===")


# ------------------------------------------------------------------ 1. Indexing & Chunking
def test_chunking_builds_invoice_and_report_docs_with_deterministic_ids():
    """Verify build_documents and chunk_documents produce dual docs and stable uuid5 chunk IDs.

    Builds invoice and report source documents from sample text and report metadata, chunks them
    twice with identical parameters, and asserts that source types, metadata fields, and point IDs
    match deterministically across runs.
    """
    log.info("--- [1/10] Indexing/Chunking Agent: dual documents, overlap splitting, deterministic uuid5 IDs ---")
    inv_id = "11111111-2222-3333-4444-555555555555"
    report = {
        "summary": "Unit price on SKU-302 exceeded PO by 10%.",
        "system_recommendation": "manual_review",
        "report_json": {
            "recommendation": "manual_review",
            "reasons": ["manual_review: Line 2 price mismatch"],
            "discrepancies": [{"action": "manual_review", "check_code": "price_mismatch", "message": "11.00 vs 10.00"}],
        },
    }
    docs = chunking.build_documents(
        invoice_id=inv_id,
        english_text="Invoice RE-2025-004 HafenLogistik GmbH " + ("line detail text " * 60),
        effective=CLEAN_INVOICE,
        report=report,
        final_decision="approved",
        final_reason="verified with vendor",
    )
    assert [d["source_type"] for d in docs] == [SourceType.INVOICE, SourceType.REPORT]
    assert "price_mismatch" in docs[1]["text"] and "verified with vendor" in docs[1]["text"]

    chunks_a = chunking.chunk_documents(inv_id, docs, vendor="HafenLogistik GmbH", language="de",
                                        invoice_no="RE-2025-004", chunk_size=300, overlap=50)
    chunks_b = chunking.chunk_documents(inv_id, docs, vendor="HafenLogistik GmbH", language="de",
                                        invoice_no="RE-2025-004", chunk_size=300, overlap=50)

    log.info("  docs=%d | chunks=%d | invoice_chunks=%d | report_chunks=%d",
             len(docs), len(chunks_a),
             sum(1 for c in chunks_a if c.source_type == SourceType.INVOICE),
             sum(1 for c in chunks_a if c.source_type == SourceType.REPORT))
    assert len(chunks_a) >= 3
    assert [c.point_id for c in chunks_a] == [c.point_id for c in chunks_b]  # deterministic uuid5
    assert all(c.vendor == "HafenLogistik GmbH" and c.language == "de" and c.invoice_no == "RE-2025-004" for c in chunks_a)
    log.info("PASS [1/10]: Dual invoice+report documents, chunking, and deterministic uuid5 IDs verified")


def test_indexing_subgraph_and_failure_isolation(env, make_file, monkeypatch: pytest.MonkeyPatch):
    """Verify indexing errors do not revert a human approval and that runner.reindex recovers points.

    Forces llm.embed to raise during submit_decision to confirm final_decision remains approved
    while index_status is recorded as index_failed, then restores embeddings and checks that
    runner.reindex repopulates Qdrant points from Postgres state.
    """
    log.info("--- [2/10] Indexing Subgraph: full indexing + index_failed isolation + runner.reindex ---")
    _, repo, calls, _ = env
    inv_id = runner.ingest_file(make_file("idx.pdf", b"idx-bytes"))["invoice_id"]
    from core_agents.domain import HumanDecision

    # Force embedding error during initial indexing -> final decision MUST still stand as approved!
    monkeypatch.setattr(llm, "embed", lambda texts, input_type: (_ for _ in ()).throw(RuntimeError("Bedrock embed down")))
    out = runner.submit_decision(inv_id, HumanDecision(action="approve", reviewer="alice"))
    log.info("  with embed down -> final_decision=%s | index_status=%s", out["final_decision"], out["index_status"])
    assert out["final_decision"] == "approved"
    assert out["index_status"] == "index_failed"
    assert repo.invoices[inv_id]["index_status"] == "index_failed"

    # Restore embeddings -> POST /admin/reindex (runner.reindex) rebuilds cleanly from Postgres!
    monkeypatch.setattr(llm, "embed", lambda texts, input_type: [[0.5] * 8 for _ in texts])
    reindexed = runner.reindex(inv_id)
    log.info("  after runner.reindex -> %s | qdrant_points=%d", reindexed, vector_store.count_points(inv_id))
    assert reindexed["index_status"] == "indexed"
    assert reindexed["indexed_points"] >= 2
    assert vector_store.count_points(inv_id) == reindexed["indexed_points"]
    log.info("PASS [2/10]: Indexing failure isolated from final decision; reindex rebuilt Qdrant from Postgres")


# ------------------------------------------------------------------ 2. Query Router Agent
def test_query_router_regex_shortcuts_llm_and_fallback(monkeypatch: pytest.MonkeyPatch):
    """Verify classify_question regex fast paths, LLM routing for ambiguous queries, and RAG fallback.

    Stubs llm.complete_json to count invocations and simulate a timeout, confirming that regex-matched
    queries skip the LLM, ambiguous queries delegate to it, and exceptions fall back to the rag route.
    """
    log.info("--- [3/10] Query Router Agent: regex shortcuts, LLM routing, and error fallback ---")
    llm_called = {"n": 0}

    def fake_complete_json(prompt: str, **kw: Any):
        llm_called["n"] += 1
        return {"route": "sql", "reason": "structured vendor filter"}

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)

    # Regex shortcuts do NOT call LLM
    r_why, _ = rag.classify_question("Why was invoice RE-2025-004 flagged?", invoice_id=None)
    r_cnt, _ = rag.classify_question("How many invoices were approved?", invoice_id=None)
    assert r_why == "rag" and r_cnt == "sql" and llm_called["n"] == 0

    # Ambiguous phrasing exercises LLM router
    r_llm, reason = rag.classify_question("Invoices from HafenLogistik in May 2025", invoice_id=None)
    assert r_llm == "sql" and llm_called["n"] == 1 and "structured" in reason

    # LLM failure falls back conservatively to RAG
    monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("router timeout")))
    r_fb, fb_reason = rag.classify_question("HafenLogistik May activity", invoice_id=None)
    log.info("  why=%s | count=%s | llm=%s | fallback=%s (%s)", r_why, r_cnt, r_llm, r_fb, fb_reason)
    assert r_fb == "rag" and "fallback" in fb_reason
    log.info("PASS [3/10]: Query Router regex, LLM classification, and conservative RAG fallback verified")


# ------------------------------------------------------------------ 3. Text-to-SQL & SQL Guard
def test_sql_guard_whitelist_and_injection_defense():
    """Verify validate_sql wraps allowed SELECT/CTE queries with LIMIT and rejects unsafe SQL.

    Tests whitelisted audit views/tables and CTEs against max_rows wrapping, and asserts that
    multi-statement SQL, comments, DDL/DML, non-whitelisted tables, pg_sleep, SELECT INTO, and COPY
    all raise UnsafeSQLError.
    """
    log.info("--- [4/10] Text-to-SQL Guard: whitelisted relations, CTEs, and injection defense ---")
    safe_queries = [
        "SELECT count(*) FROM audit.v_invoice_summary WHERE status = 'approved'",
        "SELECT vendor_name, SUM(total_amount) FROM v_invoice_summary GROUP BY vendor_name",
        "WITH d AS (SELECT invoice_id FROM audit.discrepancies WHERE action = 'reject') SELECT count(*) FROM d",
        "SELECT reviewer, field_path FROM audit.human_feedback",
        "SELECT item_code, qty FROM audit.invoice_line_items;",
    ]
    for q in safe_queries:
        wrapped = sql_tool.validate_sql(q, max_rows=200)
        assert wrapped.endswith("AS q LIMIT 200")
        log.info("  ALLOW: %s", preview(q, 80))

    unsafe_queries = [
        "",
        "SELECT 1; SELECT 2",
        "SELECT * FROM audit.v_invoice_summary -- bypass",
        "SELECT /* comment */ * FROM audit.v_invoice_summary",
        "INSERT INTO audit.human_feedback VALUES (1)",
        "UPDATE audit.invoice_audit SET status='approved'",
        "DELETE FROM audit.discrepancies",
        "DROP TABLE audit.reports",
        "SELECT * FROM erp.vendors",
        "SELECT * FROM agent.checkpoints",
        "SELECT * FROM audit.invoice_audit",
        "SELECT pg_sleep(10) FROM audit.v_invoice_summary",
        "SELECT * INTO audit.copy_tbl FROM audit.v_invoice_summary",
        "COPY audit.discrepancies TO '/tmp/leak.csv'",
    ]
    for bad in unsafe_queries:
        with pytest.raises(sql_tool.UnsafeSQLError):
            sql_tool.validate_sql(bad, max_rows=50)
    log.info("PASS [4/10]: %d safe queries wrapped with LIMIT; all %d unsafe/forbidden queries blocked",
             len(safe_queries), len(unsafe_queries))


def test_sql_run_readonly_enforces_read_only_txn_and_jsonable(monkeypatch: pytest.MonkeyPatch):
    """Verify run_readonly applies a read-only transaction, 5s timeout, LIMIT, and JSON conversion.

    Replaces get_reader_pool with an in-memory fake pool that records executed SQL statements and
    returns Decimal and date values, checking statement order and string serialization in output rows.
    """
    log.info("--- [5/10] sql_tool.run_readonly sets READ ONLY transaction, 5s timeout, and JSON-safe values ---")
    executed: list[str] = []

    class FakeCursor:
        def fetchall(self):
            return [{"vendor": "HafenLogistik GmbH", "total": Decimal("1760.00"), "inv_date": date(2025, 5, 2)}]

    class FakeConn:
        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql: str):
            executed.append(sql)
            return FakeCursor()

    class FakePool:
        @contextmanager
        def connection(self):
            yield FakeConn()

    monkeypatch.setattr(sql_tool, "get_reader_pool", lambda: FakePool())
    rows = sql_tool.run_readonly("SELECT vendor_name, total_amount, invoice_date FROM audit.v_invoice_summary", max_rows=25)
    log.info("  executed=%s | rows=%s", executed, rows)
    assert executed[0] == "SET TRANSACTION READ ONLY"
    assert executed[1] == "SET LOCAL statement_timeout = '5s'"
    assert executed[2].endswith("LIMIT 25")
    assert rows == [{"vendor": "HafenLogistik GmbH", "total": "1760.00", "inv_date": "2025-05-02"}]
    log.info("PASS [5/10]: Read-only transaction guard, timeout, and Decimal/date JSON serialization verified")


# ------------------------------------------------------------------ 4. Retrieval Agent
def test_retrieval_agent_embeds_query_and_filters_qdrant(monkeypatch: pytest.MonkeyPatch):
    """Verify retrieve uses search_query embeddings, enforces metadata filters, and falls back to BM25.

    Populates two invoices in Qdrant with orthogonal vectors, confirms invoice_id and vendor filters
    return only matching chunks with input_type='search_query', then fails llm.embed to verify sparse
    BM25 fallback still returns matching chunks.
    """
    log.info("--- [6/10] Retrieval Agent: embeds with input_type='search_query' and filters Qdrant ---")
    vector_store.get_client.cache_clear()
    vector_store.ensure_collection()

    inv1, inv2 = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    docs1 = chunking.build_documents(invoice_id=inv1, english_text="German invoice crates", effective=CLEAN_INVOICE,
                                     report={"summary": "Price mismatch on SKU-302", "report_json": {}},
                                     final_decision="approved")
    docs2 = chunking.build_documents(invoice_id=inv2, english_text="Spanish invoice boxes",
                                     effective={**CLEAN_INVOICE, "header": {**CLEAN_INVOICE["header"], "vendor_name": "Transporte Iberico"}},
                                     report={"summary": "Approved cleanly", "report_json": {}},
                                     final_decision="approved")
    c1 = chunking.chunk_documents(inv1, docs1, vendor="HafenLogistik GmbH", language="de", invoice_no="RE-1", chunk_size=800, overlap=100)
    c2 = chunking.chunk_documents(inv2, docs2, vendor="Transporte Iberico", language="es", invoice_no="ES-1", chunk_size=800, overlap=100)
    vector_store.replace_invoice_points(inv1, c1, [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]] * len(c1))
    vector_store.replace_invoice_points(inv2, c2, [[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]] * len(c2))

    seen_input_types: list[str] = []

    def fake_embed(texts: list[str], *, input_type: str):
        seen_input_types.append(input_type)
        return [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(llm, "embed", fake_embed)

    res_inv = rag.retrieve("price mismatch", invoice_id=inv1, vendor=None, top_k=5)
    res_vendor = rag.retrieve("boxes", invoice_id=None, vendor="Transporte Iberico", top_k=5)
    log.info("  input_types=%s | filtered_by_invoice=%d | filtered_by_vendor=%d",
             seen_input_types, len(res_inv), len(res_vendor))
    assert seen_input_types == ["search_query", "search_query"]
    assert len(res_inv) >= 1 and all(c.invoice_id == inv1 for c in res_inv)
    assert len(res_vendor) >= 1 and all(c.vendor == "Transporte Iberico" for c in res_vendor)

    # When Bedrock dense embedding fails, retrieve() degrades cleanly to offline BM25 sparse search
    monkeypatch.setattr(
        llm,
        "embed",
        lambda texts, input_type: (_ for _ in ()).throw(RuntimeError("Bedrock Operation not allowed")),
    )
    res_bm25 = rag.retrieve("price mismatch SKU-302", invoice_id=inv1, vendor=None, top_k=5)
    assert len(res_bm25) >= 1 and all(c.invoice_id == inv1 for c in res_bm25)
    log.info("PASS [6/10]: Retrieval Agent embeds query, enforces filters, and degrades to offline BM25 when embed fails")


# ------------------------------------------------------------------ 5. Augmentation Agent
def test_augmentation_agent_dedup_rerank_and_fallback(monkeypatch: pytest.MonkeyPatch):
    """Verify rerank_and_build_context deduplication, optional reranking, error fallback, and citations.

    Feeds chunks containing a whitespace duplicate across three cases: reranker disabled (vector
    order), reranker enabled via stubbed litellm.rerank (reordered top_n), and reranker raising an
    exception (fallback to deduplicated vector order).
    """
    log.info("--- [7/10] Augmentation Agent: dedup, reranker reordering, reranker error fallback, citations ---")
    chunks = [
        RetrievedChunk(point_id="p1", score=0.90, text="Chunk A: unit price 11.00 vs 10.00", invoice_id="i1",
                       source_type=SourceType.REPORT, invoice_no="RE-1"),
        RetrievedChunk(point_id="p1-dup", score=0.88, text="Chunk A:   unit price 11.00 vs 10.00", invoice_id="i1",
                       source_type=SourceType.REPORT, invoice_no="RE-1"),  # duplicate after whitespace norm
        RetrievedChunk(point_id="p2", score=0.85, text="Chunk B: HafenLogistik GmbH invoice text", invoice_id="i1",
                       source_type=SourceType.INVOICE, invoice_no="RE-1"),
        RetrievedChunk(point_id="p3", score=0.80, text="Chunk C: ERP PO-1004 details", invoice_id="i1",
                       source_type=SourceType.REPORT, invoice_no="RE-1"),
    ]

    # Case A: No reranker -> deduped vector order capped at top_n=2
    monkeypatch.setattr(get_settings(), "RERANK_MODEL", "")
    ctx_a, cit_a = rag.rerank_and_build_context("price mismatch", chunks, top_n=2)
    assert len(cit_a) == 2 and cit_a[0]["excerpt"].startswith("Chunk A") and cit_a[1]["excerpt"].startswith("Chunk B")
    assert "[1] (invoice RE-1, report)" in ctx_a and "[2] (invoice RE-1, invoice)" in ctx_a

    # Case B: RERANK_MODEL set -> litellm.rerank reorders (puts Chunk C first!)
    monkeypatch.setattr(get_settings(), "RERANK_MODEL", "bedrock/cohere.rerank-v3-5:0")
    monkeypatch.setattr(litellm, "rerank", lambda **kw: SimpleNamespace(results=[{"index": 2}, {"index": 0}]))
    ctx_b, cit_b = rag.rerank_and_build_context("ERP PO-1004", chunks, top_n=2)
    assert cit_b[0]["excerpt"].startswith("Chunk C") and cit_b[1]["excerpt"].startswith("Chunk A")

    # Case C: Reranker fails -> gracefully falls back to deduped vector order
    monkeypatch.setattr(litellm, "rerank", lambda **kw: (_ for _ in ()).throw(RuntimeError("rerank 503")))
    _, cit_c = rag.rerank_and_build_context("ERP PO-1004", chunks, top_n=2)
    assert cit_c[0]["excerpt"].startswith("Chunk A")
    log.info("  vector_order_top1=%s | reranked_top1=%s | fallback_top1=%s",
             cit_a[0]["excerpt"][:15], cit_b[0]["excerpt"][:15], cit_c[0]["excerpt"][:15])
    log.info("PASS [7/10]: Augmentation dedup, reranking, fallback, and [n] citation formatting verified")


# ------------------------------------------------------------------ 6. Generation Agent
def test_generation_agent_grounded_answer_and_empty_context_short_circuit(monkeypatch: pytest.MonkeyPatch):
    """Verify answer_from_context empty-context short-circuiting, citation stripping, and prompt cache.

    Monkeypatches llm.complete and cache get/put helpers to verify that blank context returns
    NOT_FOUND without calling the LLM, non-empty context caches under llm:{sha256(prompt)} with
    configured TTL, identical inputs hit cache, and changed context misses cache.
    """
    log.info("--- [8/10] Generation Agent: grounded answer, llm:{sha256(prompt)} cache w/ TTL, & empty-context short-circuit ---")
    calls = {"n": 0}
    llm_cache: dict[str, tuple[str, int]] = {}

    def fake_complete(prompt: str, **kw: Any) -> str:
        calls["n"] += 1
        return "Invoice RE-2025-004 was flagged for a 10% price mismatch on SKU-302 [1]."

    monkeypatch.setattr(llm, "complete", fake_complete)
    monkeypatch.setattr(cache, "get_llm_response", lambda p: llm_cache.get(cache.make_llm_key(p), (None, 0))[0])
    monkeypatch.setattr(cache, "put_llm_response",
                        lambda p, r, ttl: llm_cache.__setitem__(cache.make_llm_key(p), (r, ttl)))

    assert rag.answer_from_context("Why flagged?", "") == rag.NOT_FOUND
    assert calls["n"] == 0 and not llm_cache

    ctx = "[1] (invoice RE-2025-004, report)\nPrice mismatch +10%."
    ans = rag.answer_from_context("Why flagged?", ctx)
    expected_key = cache.make_llm_key(rag.render_rag_prompt("Why flagged?", ctx))
    assert calls["n"] == 1 and "RE-2025-004" in ans and "[1]" not in ans
    assert expected_key.startswith("llm:") and llm_cache[expected_key] == (ans, load_pipeline().rag.cache_ttl_seconds)

    # Identical (question, context) -> hits llm:{sha256(prompt)} with 0 additional LLM calls
    ans_cached = rag.answer_from_context("Why flagged?", ctx)
    assert ans_cached == ans and calls["n"] == 1

    # Changed context -> new prompt hash -> misses cache and calls LLM
    ans_new = rag.answer_from_context("Why flagged?", "[1] (invoice RE-2025-004, report)\nQuantity mismatch.")
    assert ans_new == ans and calls["n"] == 2
    log.info("PASS [8/10]: Generation Agent grounded answer, llm:{sha256(prompt)} caching w/ TTL, and blank-context short-circuit verified")


# ------------------------------------------------------------------ 7. Reflection (RAGAS) & Query Rewriter
def test_reflection_agent_ragas_triad_thresholds_nan_and_bypass(monkeypatch: pytest.MonkeyPatch):
    """Verify reflect() RAGAS threshold gating, NaN normalization, and NOT_FOUND/error bypasses.

    Stubs rag._ragas_scores across five scenarios: NOT_FOUND or empty context bypass, passing Triad
    scores, sub-threshold faithfulness failure, NaN metric mapped to -1.0 without failing, and
    runtime errors bypassed with empty scores.
    """
    log.info("--- [9/10] Reflection Agent: RAGAS Triad pass, fail, NaN handling, NOT_FOUND/error bypass ---")
    # Bypass on NOT_FOUND or empty contexts
    assert rag.reflect("q", rag.NOT_FOUND, ["ctx"]).passed is True
    assert rag.reflect("q", "some answer", []).passed is True

    # All 3 Triad metrics above thresholds -> passed=True
    async def scores_pass(q, a, ctx):
        return {"faithfulness": 0.92, "context_relevance": 0.85, "answer_relevancy": 0.88}

    monkeypatch.setattr(rag, "_ragas_scores", scores_pass)
    r_pass = rag.reflect("Why flagged?", "Price mismatch [1].", ["Price mismatch +10%."])
    assert r_pass.passed is True and r_pass.scores["faithfulness"] == 0.92

    # Faithfulness below 0.70 -> passed=False
    async def scores_fail(q, a, ctx):
        return {"faithfulness": 0.40, "context_relevance": 0.90, "answer_relevancy": 0.85}

    monkeypatch.setattr(rag, "_ragas_scores", scores_fail)
    r_fail = rag.reflect("Why flagged?", "Hallucinated reason.", ["Price mismatch +10%."])
    assert r_fail.passed is False and r_fail.scores["faithfulness"] == 0.4

    # NaN metric recorded as -1.0 and counts as passed
    async def scores_nan(q, a, ctx):
        return {"faithfulness": math.nan, "context_relevance": 0.80, "answer_relevancy": 0.80}

    monkeypatch.setattr(rag, "_ragas_scores", scores_nan)
    r_nan = rag.reflect("q", "a", ["ctx"])
    assert r_nan.passed is True and r_nan.scores["faithfulness"] == -1.0

    # Exception in RAGAS -> never blocks answer
    async def scores_err(q, a, ctx):
        raise RuntimeError("RAGAS timeout")

    monkeypatch.setattr(rag, "_ragas_scores", scores_err)
    r_err = rag.reflect("q", "a", ["ctx"])
    assert r_err.passed is True and r_err.scores == {}
    log.info("  pass=%s | fail=%s | nan=%s | error_bypass=%s",
             r_pass.model_dump(), r_fail.model_dump(), r_nan.model_dump(), r_err.model_dump())
    log.info("PASS [9/10]: RAGAS Triad threshold gating, NaN normalization, and error bypass verified")


def test_ragas_adapters_async_and_query_rewriter_fallback(monkeypatch: pytest.MonkeyPatch):
    """Verify async GatewayRagasLLM/GatewayRagasEmbeddings adapters and rewrite_query error fallback.

    Stubs llm.complete_json and llm.embed, executes agenerate, aembed_text, and aembed_texts inside
    asyncio.run, then checks rewrite_query returns rewritten text on success and the original query
    when the LLM raises.
    """
    log.info("--- [10/10] GatewayRagasLLM/Embeddings async adapters + rewrite_query fallback ---")

    class ScoreSchema(BaseModel):
        score: float

    monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: {"score": 0.91})
    monkeypatch.setattr(llm, "embed", lambda texts, input_type: [[0.1, 0.2, 0.3] for _ in texts])

    judge = GatewayRagasLLM("fake")
    emb = GatewayRagasEmbeddings()

    async def _run():
        v = await judge.agenerate("judge this", ScoreSchema)
        e1 = await emb.aembed_text("hello")
        e2 = await emb.aembed_texts(["a", "b"])
        return v, e1, e2

    verdict, vec1, vecs2 = asyncio.run(_run())
    assert verdict.score == 0.91 and len(vec1) == 3 and len(vecs2) == 2

    # Query rewriter success + error fallback
    monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: {"query": "RE-2025-004 price mismatch report"})
    assert rag.rewrite_query("Why failed?", "failed") == "RE-2025-004 price mismatch report"

    monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("down")))
    assert rag.rewrite_query("Why failed?", "failed") == "Why failed?"
    log.info("PASS [10/10]: Async RAGAS adapters and query rewriter verified")


# ------------------------------------------------------------------ 8. Default conversational responses
def test_default_conversational_responses_and_domain_query_isolation(env, monkeypatch: pytest.MonkeyPatch):
    """Verify match_default_response handles greetings/help without intercepting audit queries.

    Checks positive conversational prompts and negative invoice/audit prompts (including ones with
    leading greetings), then runs runner.ask with LLM/SQL/embed patched to fail to confirm zero
    backend calls on the assistant short-circuit route.
    """
    log.info("--- [11/11] Default Audit Assistant responses: zero-LLM short-circuit + real audit query isolation ---")
    # Verify every default intent returns an accurate, non-empty reply
    positive_cases = [
        ("hi", "Audit Assistant"),
        ("Hello!", "Audit Assistant"),
        ("good morning", "Audit Assistant"),
        ("what is your name?", "Audit Assistant"),
        ("who are you?", "Audit Assistant"),
        ("what are your capabilities?", "Counts, Totals & Lists"),
        ("how would you assist me?", "Counts, Totals & Lists"),
        ("what can you do", "Counts, Totals & Lists"),
        ("Hi, what can you do?", "Counts, Totals & Lists"),
        ("help", "Counts, Totals & Lists"),
        ("what questions can i ask?", "How many invoices"),
        ("how do you work?", "Structured Analytics"),
        ("what file formats and languages do you support?", ".pdf"),
        ("how are you?", "ready to help"),
        ("who built you?", "AI Invoice Auditor"),
        ("thank you!", "welcome"),
        ("bye", "Goodbye"),
        ("ok", "Ready whenever"),
    ]
    for prompt, expected_substr in positive_cases:
        reply = rag.match_default_response(prompt)
        assert reply is not None and expected_substr in reply, f"Failed on {prompt!r}: got {reply!r}"

    # Real invoice / audit queries (even with a leading greeting!) MUST NEVER be intercepted
    negative_cases = [
        "How many invoices were approved?",
        "Hi, how many invoices were rejected?",
        "Hello, why was invoice RE-2025-004 flagged?",
        "What is the total amount from HafenLogistik GmbH?",
        "List all invoices awaiting review",
        "Tell me about PO-1004",
        "Thanks, now show discrepancies on SKU-301",
    ]
    for prompt in negative_cases:
        assert rag.match_default_response(prompt) is None, f"Falsely intercepted domain query: {prompt!r}"

    # End-to-end through query subgraph: zero LLM / SQL / Qdrant calls
    def fail_if_called(*a, **kw):
        raise AssertionError("LLM/SQL/Qdrant must not be called for default assistant messages")

    monkeypatch.setattr(llm, "complete", fail_if_called)
    monkeypatch.setattr(llm, "complete_json", fail_if_called)
    monkeypatch.setattr(llm, "embed", fail_if_called)
    monkeypatch.setattr(sql_tool, "run_readonly", fail_if_called)

    res = runner.ask("What are your capabilities?")
    assert res["failed"] is False
    assert res["route"] == "assistant"
    assert res["answer_source"] == "assistant"
    assert res["low_confidence"] is False
    assert res["sql"] is None and res["citations"] == []
    assert "Counts, Totals & Lists" in (res["answer"] or "")
    log.info("PASS [11/11]: Default conversational responses short-circuit cleanly without stealing audit queries")


# ------------------------------------------------------------------ 9. Enhanced RAG accuracy features
def test_contextual_chunk_headers_with_status_and_rich_report_content():
    """Verify build_documents and chunk_documents include rich report details and contextual headers.

    Constructs a report with discrepancy deviations, ERP PO snapshot, and reviewer feedback, checks
    those details appear in the report document, and asserts every emitted chunk starts with a header
    carrying invoice number, PO number, and status metadata.
    """
    log.info("--- [12/15] Contextual headers (including status) on every chunk + rich report content ---")
    inv_id = "99999999-2222-3333-4444-555555555555"
    report = {
        "summary": "Unit price variance on SKU-302.",
        "system_recommendation": "manual_review",
        "report_json": {
            "recommendation": "manual_review",
            "reasons": ["manual_review: Line 2 price mismatch"],
            "discrepancies": [{
                "source": "erp",
                "check_code": "price_mismatch",
                "field_name": "unit_price",
                "line_no": 2,
                "invoice_value": "11.00",
                "erp_value": "10.00",
                "deviation_pct": "10.0",
                "tolerance_pct": "2.0",
                "action": "manual_review",
                "message": "Line 2 unit price exceeds PO by 10%",
            }],
            "erp_snapshot": {
                "po": {
                    "po_number": "PO-1004",
                    "vendor_id": "VEND-004",
                    "line_items": [{"line_no": 2, "item_code": "SKU-302", "description": "Safety vests",
                                    "qty": "60", "unit_price": "10.00", "currency": "EUR"}],
                },
                "skus": {"SKU-302": {"gst_rate": "10.00"}},
            },
        },
    }
    feedback = [
        {"reviewer": "alice", "action": "manual_review", "comment": "Confirmed vendor typo"},
        {"reviewer": "alice", "action": "manual_review", "field_path": "line_items[2].unit_price",
         "original_value": "11.00", "corrected_value": "10.00"},
    ]
    docs = chunking.build_documents(
        invoice_id=inv_id,
        english_text="Invoice RE-2025-004 " + ("detailed clause about logistics delivery " * 30),
        effective={**CLEAN_INVOICE, "header": {**CLEAN_INVOICE["header"], "vendor_id": "VEND-004"}},
        report=report,
        final_decision="approved",
        final_reason="corrected and verified",
        status="approved",
        file_name="INV_DE_004.pdf",
        email_sender="ap@hafen.de",
        email_subject="Rechnung RE-2025-004",
        feedback=feedback,
    )
    assert "invoice=11.00 vs erp=10.00" in docs[1]["text"]
    assert "deviation=10.0%, tol 2.0%" in docs[1]["text"]
    assert "ERP PO PO-1004" in docs[1]["text"]
    assert "Confirmed vendor typo" in docs[1]["text"]
    assert "Status: approved." in docs[1]["text"]

    chunks = chunking.chunk_documents(
        inv_id, docs,
        vendor="HafenLogistik GmbH", language="de", invoice_no="RE-2025-004",
        po_number="PO-1004", vendor_id="VEND-004", file_name="INV_DE_004.pdf", status="approved",
        chunk_size=320, overlap=40,
    )
    assert len(chunks) >= 4
    for c in chunks:
        first_line = c.chunk_text.splitlines()[0]
        assert "Invoice RE-2025-004" in first_line
        assert "PO PO-1004" in first_line
        assert "Status approved" in first_line
        assert c.status == "approved" and c.po_number == "PO-1004" and c.vendor_id == "VEND-004"
    log.info("PASS [12/15]: Every chunk carries contextual header with status & rich report details")


def test_entity_extraction_and_auto_filtered_hybrid_retrieval(monkeypatch: pytest.MonkeyPatch):
    """Verify extract_query_entities parses identifiers/flags and auto-scopes rag.retrieve in Qdrant.

    Checks extraction of invoice_nos, po_numbers, vendor_ids, sku_codes, file_names, statuses, and
    broad analytical flags, then indexes two invoices with identical vectors to confirm retrieve()
    returns only the invoice matching the extracted invoice number.
    """
    log.info("--- [13/15] Entity extraction & automatic metadata filtering + hybrid RRF retrieval ---")
    ent = rag.extract_query_entities("Why was invoice INV-1005 (PO-1005, VEND-005, SKU-402, INV_EN_005_scan.png) rejected?")
    assert ent["invoice_nos"] == ["INV-1005"]
    assert ent["po_numbers"] == ["PO-1005"]
    assert ent["vendor_ids"] == ["VEND-005"]
    assert ent["sku_codes"] == ["SKU-402"]
    assert ent["file_names"] == ["INV_EN_005_scan.png"]
    assert ent["statuses"] == ["rejected"]
    assert ent["preferred_source"] == "report"
    assert ent["is_broad_analytical"] is False

    broad = rag.extract_query_entities("Summarize all rejected invoices and explain their discrepancies")
    assert broad["is_broad_analytical"] is True
    assert broad["statuses"] == ["rejected"]
    assert broad["focus_discrepancies"] is True

    # Verify auto-extracted invoice_no scopes Qdrant search to the matching invoice cleanly
    vector_store.get_client.cache_clear()
    vector_store.ensure_collection()
    inv1, inv2 = "aaaaaaaa-1111-0000-0000-000000000001", "bbbbbbbb-2222-0000-0000-000000000002"
    c1 = chunking.chunk_documents(
        inv1, [{"source_type": SourceType.REPORT, "text": "Flagged for missing item_code on Express Boxes."}],
        vendor="SwiftMove Couriers", language="en", invoice_no="INV-1005", po_number="PO-1005",
        status="rejected", chunk_size=800, overlap=100,
    )
    c2 = chunking.chunk_documents(
        inv2, [{"source_type": SourceType.REPORT, "text": "Approved with zero discrepancies."}],
        vendor="HafenLogistik GmbH", language="de", invoice_no="RE-2025-004", po_number="PO-1004",
        status="approved", chunk_size=800, overlap=100,
    )
    same = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    vector_store.replace_invoice_points(inv1, c1, [same] * len(c1))
    vector_store.replace_invoice_points(inv2, c2, [same] * len(c2))
    monkeypatch.setattr(llm, "embed", lambda texts, input_type: [same for _ in texts])

    hits = rag.retrieve("Why was INV-1005 flagged?", invoice_id=None, vendor=None, top_k=5)
    assert len(hits) == 1 and hits[0].invoice_id == inv1 and hits[0].invoice_no == "INV-1005"
    log.info("PASS [13/15]: Entity extraction auto-scoped hybrid retrieval to INV-1005 only")


def test_rerank_score_threshold_diversity_cap_and_sql_context_injection(monkeypatch: pytest.MonkeyPatch):
    """Verify build_augmented_context SQL injection, per-invoice diversity cap, and score thresholding.

    Confirms sql_context is prepended as citation 1 and max_per_invoice preserves cross-invoice
    diversity without reranking, then enables litellm.rerank to verify chunks below min_rerank_score
    are filtered out.
    """
    log.info("--- [14/15] Rerank score gating, multi-invoice diversity cap, and SQL+RAG context injection ---")
    chunks = [
        RetrievedChunk(point_id="1", score=0.95, text="Inv1 chunk 1", invoice_id="i1", source_type=SourceType.REPORT, invoice_no="INV-1", status="rejected"),
        RetrievedChunk(point_id="2", score=0.92, text="Inv1 chunk 2", invoice_id="i1", source_type=SourceType.INVOICE, invoice_no="INV-1", status="rejected"),
        RetrievedChunk(point_id="3", score=0.90, text="Inv1 chunk 3", invoice_id="i1", source_type=SourceType.INVOICE, invoice_no="INV-1", status="rejected"),
        RetrievedChunk(point_id="4", score=0.85, text="Inv2 chunk 1", invoice_id="i2", source_type=SourceType.REPORT, invoice_no="INV-2", status="approved"),
    ]
    # Diversity cap max_per_invoice=2 ensures Inv2 is included in top_n=3
    monkeypatch.setattr(get_settings(), "RERANK_MODEL", "")
    sql_ctx = {"text": "Verified audit database records:\nInvoice INV-1: status=rejected", "invoice_id": "i1", "invoice_no": "INV-1"}
    ctx, cits, ctx_texts = rag.build_augmented_context(
        "compare invoices", chunks, top_n=3, sql_context=sql_ctx, max_per_invoice=2,
    )
    assert cits[0]["source_type"] == "sql_context"
    assert "(verified audit database, sql_context)" in ctx
    assert "status rejected" in ctx
    assert len(ctx_texts) == 4  # 1 SQL context + 3 reranked chunks
    assert {c["invoice_id"] for c in cits[1:]} == {"i1", "i2"}

    # Reranker score threshold drops low-relevance chunks
    monkeypatch.setattr(get_settings(), "RERANK_MODEL", "cohere.rerank-v3-5:0")
    monkeypatch.setattr(
        litellm,
        "rerank",
        lambda **kw: SimpleNamespace(results=[
            {"index": 3, "relevance_score": 0.82},
            {"index": 0, "relevance_score": 0.05},  # below min_rerank_score=0.15
        ]),
    )
    _, cits_gated, texts_gated = rag.build_augmented_context(
        "check Inv2", chunks, top_n=3, min_rerank_score=0.15,
    )
    assert len(cits_gated) == 1 and cits_gated[0]["invoice_id"] == "i2" and cits_gated[0]["score"] == 0.82
    assert texts_gated == ["Inv2 chunk 1"]
    log.info("PASS [14/15]: Rerank threshold, diversity cap, and SQL context injection verified")


def test_reflection_evaluates_exact_reranked_context_not_raw_retrieved(env, monkeypatch: pytest.MonkeyPatch):
    """Verify the query graph passes exact augmented context_chunks to reflect() and scores to rewrite.

    Stubs retrieve, fetch_sql_context, reflect, and rewrite_query during runner.ask so reflection
    fails on pass 1 and passes on pass 2, asserting reflect receives SQL context plus the top-N
    reranked chunks (excluding dropped tail chunks) and rewrite_query receives pass-1 scores.
    """
    log.info("--- [15/15] Reflection bug fix: RAGAS receives exact reranked/augmented context_chunks ---")
    from workflows.query import nodes as qnodes

    raw_chunks = [
        RetrievedChunk(point_id=f"p{i}", score=0.9 - i * 0.05, text=f"Chunk text {i}", invoice_id=f"inv-{i}",
                       source_type=SourceType.REPORT, invoice_no=f"INV-{i}")
        for i in range(6)
    ]
    monkeypatch.setattr(rag, "retrieve", lambda q, **kw: raw_chunks)
    monkeypatch.setattr(rag, "fetch_sql_context", lambda q, **kw: {"text": "SQL verified fact", "invoice_id": "inv-0", "invoice_no": "INV-0"})

    seen_reflect_contexts: list[list[str]] = []
    seen_rewrite_scores: list[dict[str, float] | None] = []

    def capture_reflect(q: str, a: str, contexts: list[str]) -> rag.ReflectionResult:
        seen_reflect_contexts.append(list(contexts))
        if len(seen_reflect_contexts) == 1:
            return rag.ReflectionResult(scores={"faithfulness": 0.45, "context_relevance": 0.30}, passed=False)
        return rag.ReflectionResult(scores={"faithfulness": 0.95, "context_relevance": 0.90}, passed=True)

    def capture_rewrite(q: str, prev: str, *, reflection_scores: dict[str, float] | None = None) -> str:
        seen_rewrite_scores.append(reflection_scores)
        return prev + " refined"

    monkeypatch.setattr(rag, "reflect", capture_reflect)
    monkeypatch.setattr(rag, "rewrite_query", capture_rewrite)

    out = runner.ask("Why were these invoices flagged?")
    assert not out["low_confidence"]
    assert len(seen_reflect_contexts) == 2
    # rerank_top_n is 5 (+1 SQL context = 6) rather than raw retrieved without SQL context;
    # confirm exact SQL context + capped reranked chunks were passed to RAGAS reflect.
    assert seen_reflect_contexts[0][0] == "SQL verified fact"
    assert len(seen_reflect_contexts[0]) == 1 + load_pipeline().rag.rerank_top_n
    assert "Chunk text 5" not in seen_reflect_contexts[0]  # 6th raw chunk was dropped by rerank_top_n=5
    assert seen_rewrite_scores == [{"faithfulness": 0.45, "context_relevance": 0.30}]
    log.info("PASS [15/15]: Reflection evaluated exact augmented context_chunks and passed scores to query rewriter")


def test_sql_tool_entity_resolution_and_hybrid_context_injection(monkeypatch: pytest.MonkeyPatch):
    """Verify fetch_sql_context formats structured context in both entity-targeted and broad modes.

    Provides a fake read-only connection pool returning summary, discrepancy, line item, and human
    feedback rows, then checks mode and rendered text for a single-invoice question and a broad
    analytical summary question.
    """
    log.info("--- [16/16] sql_tool.resolve_entities & fetch_structured_context (entity + broad analytical modes) ---")
    executed_queries: list[tuple[str, Any]] = []

    class FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class FakeConn:
        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql: str, params: Any = None):
            executed_queries.append((sql, params))
            low = sql.lower()
            if "group by status" in low:
                return FakeCursor([{"status": "rejected", "cnt": 2, "sum_amount": Decimal("500.00")}])
            if "group by check_code" in low:
                return FakeCursor([{"check_code": "price_mismatch", "action": "reject", "cnt": 2}])
            if "from audit.v_invoice_summary" in low:
                return FakeCursor([{
                    "invoice_id": "11111111-2222-3333-4444-555555555555",
                    "file_name": "INV_EN_005_scan.png",
                    "status": "rejected",
                    "invoice_no": "INV-1005",
                    "invoice_date": date(2025, 5, 25),
                    "po_number": "PO-1005",
                    "vendor_id": "VEND-005",
                    "vendor_name": "SwiftMove Couriers",
                    "currency": "USD",
                    "subtotal": Decimal("232.50"),
                    "tax_amount": Decimal("23.25"),
                    "total_amount": Decimal("255.75"),
                    "system_recommendation": "manual_review",
                    "final_decision": "rejected",
                    "final_decision_reason": "item not on PO",
                    "review_cycle": 1,
                    "email_sender": "billing@swiftmove.com",
                    "discrepancy_count": 2,
                    "reject_discrepancy_count": 1,
                    "latest_report_summary": "Express Boxes missing from PO-1005.",
                }])
            if "from audit.discrepancies" in low:
                return FakeCursor([{
                    "source": "erp", "check_code": "item_not_on_po", "field_name": "item_code",
                    "line_no": 2, "invoice_value": "Express Boxes", "erp_value": None,
                    "deviation_pct": None, "tolerance_pct": None, "action": "manual_review",
                    "message": "Line 2 (Express Boxes) is not on PO PO-1005",
                }])
            if "from audit.invoice_line_items" in low:
                return FakeCursor([{
                    "line_no": 2, "item_code": None, "description": "Express Boxes",
                    "qty": Decimal("25"), "unit_price": Decimal("4.50"), "total": Decimal("112.50"),
                }])
            if "from audit.human_feedback" in low:
                return FakeCursor([{
                    "action": "reject", "field_path": None, "original_value": None,
                    "corrected_value": None, "reviewer": "auditor", "comment": "Unapproved item",
                }])
            return FakeCursor([])

    class FakePool:
        @contextmanager
        def connection(self):
            yield FakeConn()

    monkeypatch.setattr(sql_tool, "get_reader_pool", lambda: FakePool())

    # Entity-targeted mode
    ent_ctx = rag.fetch_sql_context("Why was INV-1005 rejected?")
    assert ent_ctx is not None and ent_ctx["mode"] == "entity"
    assert "Invoice INV-1005" in ent_ctx["text"]
    assert "Status: rejected" in ent_ctx["text"]
    assert "item_not_on_po" in ent_ctx["text"]
    assert "Unapproved item" in ent_ctx["text"]

    # Broad analytical-explanatory mode
    broad_ctx = rag.fetch_sql_context("Summarize all rejected invoices and explain why")
    assert broad_ctx is not None and broad_ctx["mode"] == "broad"
    assert "Status totals: rejected=2" in broad_ctx["text"]
    assert "price_mismatch [reject] x2" in broad_ctx["text"]
    assert "INV-1005" in broad_ctx["text"]
    log.info("PASS [16/16]: Entity-targeted and broad analytical SQL context injection verified")


def test_multiturn_chat_contextualization_preserves_full_prior_context(monkeypatch: pytest.MonkeyPatch):
    """Verify multi-turn contextualization detection, duplicate trimming, safety net, and retrieval.

    Tests needs_contextualization on follow-up vs standalone prompts, effective_chat_history
    duplicate stripping, contextualize_question plural completeness guard and timeout fallback, and
    multi-invoice Qdrant retrieval returning all three referenced invoices.
    """
    log.info("--- [17/17] Multi-turn chat contextualization preserves ALL entities from prior chat ---")
    history = [
        {"role": "user", "content": "Summarize the approved invoices"},
        {
            "role": "assistant",
            "content": (
                "Three invoices are approved: FAC-2025-003 (PO-1003, Transporte Iberico), "
                "RE-2025-004 (PO-1004, HafenLogistik GmbH), and INV_EN_006_malformed.pdf (PO-1006, OceanFreight)."
            ),
        },
    ]

    assert rag.needs_contextualization("Give me line items for all of them", history) is True
    assert rag.needs_contextualization("Why was it rejected?", history) is True
    assert rag.needs_contextualization("Why was it awaiting review?", history) is True
    assert rag.needs_contextualization("What are their totals?", history) is True
    assert rag.needs_contextualization("How many of them were approved?", history) is True
    assert rag.needs_contextualization("Line items?", history) is True
    assert rag.needs_contextualization("Who is the vendor?", history) is True
    assert rag.needs_contextualization("Compare INV-1005 with the previous one", history) is True

    # Standalone questions MUST NOT trigger unnecessary LLM contextualization (preserves Redis cache hits)
    assert rag.needs_contextualization("Why was INV-1005 rejected?", history) is False
    assert rag.needs_contextualization("Why was RE-2025-004 flagged and what are its discrepancies?", history) is False
    assert rag.needs_contextualization("How many invoices were approved?", history) is False
    assert rag.needs_contextualization("Summarize all rejected invoices and explain their discrepancies", history) is False
    assert rag.needs_contextualization("Explain all discrepancies across all processed invoices in detail", history) is False
    assert rag.needs_contextualization("Why were the invoices flagged and what discrepancies were detected?", history) is False

    # Immediate verbatim duplicate follow-up strips the trailing duplicate pair (while "tell me more" keeps it)
    dup_history = [
        *history,
        {"role": "user", "content": "Give me line items for all of them"},
        {"role": "assistant", "content": "Very large line items breakdown..."},
    ]
    assert rag.effective_chat_history("Give me line items for all of them", dup_history) == history
    assert len(rag.effective_chat_history("Tell me more", dup_history)) == len(dup_history)

    # Case 1: LLM omits one invoice from a plural "all of them" follow-up -> safety net appends it!
    monkeypatch.setattr(
        llm,
        "complete_json",
        lambda *a, **kw: {"question": "Give me line items for FAC-2025-003 and RE-2025-004"},
    )
    resolved = rag.contextualize_question("Give me line items for all of them", history)
    assert "FAC-2025-003" in resolved and "RE-2025-004" in resolved and "INV_EN_006_malformed.pdf" in resolved

    # Case 2: LLM unavailable -> deterministic fallback still carries over all identifiers
    monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("timeout")))
    fallback = rag.contextualize_question("What are their totals?", history)
    assert "FAC-2025-003" in fallback and "RE-2025-004" in fallback and "INV_EN_006_malformed.pdf" in fallback

    # Case 3: Multi-invoice Qdrant retrieval fetches ALL referenced invoices (not just 1)
    vector_store.get_client.cache_clear()
    vector_store.ensure_collection()
    same = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    for idx, (iid, ino, fname) in enumerate([
        ("11111111-1111-1111-1111-111111111111", "FAC-2025-003", "INV_ES_003.pdf"),
        ("22222222-2222-2222-2222-222222222222", "RE-2025-004", "INV_DE_004.pdf"),
        ("33333333-3333-3333-3333-333333333333", None, "INV_EN_006_malformed.pdf"),
        ("44444444-4444-4444-4444-444444444444", "INV-1005", "INV_EN_005_scan.png"),
    ]):
        chunks = chunking.chunk_documents(
            iid,
            [{"source_type": SourceType.REPORT, "text": f"Report for {ino or fname}"}],
            vendor=f"Vendor {idx}", language="en", invoice_no=ino, file_name=fname,
            status="approved" if idx < 3 else "rejected", chunk_size=800, overlap=100,
        )
        vector_store.replace_invoice_points(iid, chunks, [same] * len(chunks))

    monkeypatch.setattr(llm, "embed", lambda texts, input_type: [same for _ in texts])
    hits = rag.retrieve(
        "Give me line items for FAC-2025-003, RE-2025-004, and INV_EN_006_malformed.pdf",
        invoice_id=None,
        vendor=None,
        top_k=5,
    )
    hit_ids = {h.invoice_id for h in hits}
    assert hit_ids == {
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
        "33333333-3333-3333-3333-333333333333",
    }
    log.info("PASS [17/17]: Multi-turn contextualization, plural completeness guard, and multi-invoice retrieval verified")
