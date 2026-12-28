"""Domain Server 3: ``mcp-rag`` (Indexing, Hybrid Retrieval, Reranking, SQL, Synthesis, Reflection, Cache).

Exposes all 5 spec-named RAG tools plus supporting router, SQL, and cache tools:
  * ``rag.index_invoice``           (Vector-Indexer Tool — keeps raw embeddings internal!)
  * ``rag.get_index_stats``         (Vector-Indexer Tool)
  * ``rag.cache_lookup``            (Query Cache Tool)
  * ``rag.cache_store``             (Query Cache Tool)
  * ``rag.contextualize_and_route`` (Query Router & Contextualizer)
  * ``rag.generate_and_run_sql``    (Guarded Read-Only SQL Tool via ``audit_reader``)
  * ``rag.retrieve_chunks``         (Semantic-Retriever Tool)
  * ``rag.rerank_and_augment``      (Chunk-Ranker Tool)
  * ``rag.synthesize_answer``       (Response-Synthesizer Tool)
  * ``rag.evaluate_and_rewrite``    (RAG-Evaluator Tool)
"""
from __future__ import annotations

import logging
from typing import Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from core_agents.domain import RetrievedChunk
from core_agents.rag_agents import chunking, rag, sql_tool
from config import prompts as prompts_mod
from config.config import get_settings
from config.rules import load_pipeline
from integrations import cache, guardrails, llm, repositories as repo, vector_store
from integrations.mcp_client import register_local_handler
from mcp_servers.common.middleware import AuditMCPMiddleware
from mcp_servers.common.schemas import (
    CacheLookupOutput,
    CacheStoreOutput,
    ContextualizeRouteOutput,
    EvaluateRewriteOutput,
    GenerateRunSqlOutput,
    IndexInvoiceOutput,
    IndexStatsOutput,
    RerankAugmentOutput,
    RetrieveChunksOutput,
    SynthesizeAnswerOutput,
    ToolValidationError,
)

log = logging.getLogger("mcp.rag")

mcp = FastMCP(
    name="mcp-rag",
    instructions=(
        "RAG, Vector Indexing, Hybrid Retrieval, Reranking, Guarded Read-Only SQL, "
        "Response Synthesis, and RAGAS Reflection tools for AI Invoice Auditor."
    ),
    middleware=[AuditMCPMiddleware("mcp-rag")],
)


# ---------------------------------------------------------------------------
# Tool implementations (also registered for zero-regression local fallback)
# ---------------------------------------------------------------------------
def _index_invoice(invoice_id: str, update_status: bool = True) -> IndexInvoiceOutput:
    """Atomically load from Postgres, chunk, embed internally, upsert to Qdrant, and invalidate cache."""
    iid = (invoice_id or "").strip()
    if not iid:
        raise ToolValidationError("invoice_id is required")

    data = repo.load_for_indexing(iid)
    status = data.get("status") or data.get("final_decision") or "pending"
    docs = chunking.build_documents(
        invoice_id=iid,
        english_text=data["english_text"],
        effective=data["effective"],
        report=data["report"],
        final_decision=data["final_decision"],
        final_reason=data["final_decision_reason"],
        status=status,
        file_name=data.get("file_name"),
        email_sender=data.get("email_sender"),
        email_subject=data.get("email_subject"),
        feedback=data.get("feedback"),
    )
    h = data["effective"].get("header", {})
    rag_cfg = load_pipeline().rag
    chunks = chunking.chunk_documents(
        iid,
        docs,
        vendor=h.get("vendor_name"),
        language=data["source_language"],
        invoice_no=h.get("invoice_no"),
        po_number=h.get("po_number"),
        vendor_id=h.get("vendor_id"),
        file_name=data.get("file_name"),
        status=status,
        chunk_size=rag_cfg.chunk_size,
        overlap=rag_cfg.chunk_overlap,
    )
    if not chunks:
        raise ValueError("nothing to index")
    # Raw embeddings stay strictly internal — never serialized over MCP JSON.
    vectors = llm.embed([c.chunk_text for c in chunks], input_type="search_document")
    written = vector_store.replace_invoice_points(iid, chunks, vectors)
    cache.bump_generation()
    if update_status:
        try:
            repo.set_index_status(iid, "indexed")
        except Exception:  # noqa: BLE001
            log.exception("could not set index_status for %s", iid)
    return IndexInvoiceOutput(index_status="indexed", indexed_points=written)


def _get_index_stats(invoice_id: str | None = None) -> IndexStatsOutput:
    """Return the Qdrant collection name and indexed point count (globally or per invoice)."""
    s = get_settings()
    pts = vector_store.count_points(invoice_id) if invoice_id else vector_store.count_points()
    return IndexStatsOutput(collection=s.QDRANT_COLLECTION, points=int(pts))


def _cache_lookup(
    question: str = "",
    invoice_id: str | None = None,
    vendor: str | None = None,
    model: str | None = None,
    cache_key: str | None = None,
) -> CacheLookupOutput:
    """Compute or reuse a Redis cache key and return whether a cached RAG/SQL payload exists."""
    key = cache_key or cache.make_key(
        question,
        invoice_id=invoice_id,
        vendor=vendor,
        model=model or get_settings().LLM_RAG_MODEL,
    )
    hit = cache.get(key)
    return CacheLookupOutput(cache_key=key, hit=hit is not None, payload=hit)


def _cache_store(
    cache_key: str = "",
    payload: dict[str, Any] | None = None,
    ttl_seconds: int | None = None,
    rag_prompt: str | None = None,
    llm_answer: str | None = None,
) -> CacheStoreOutput:
    """Persist a query result payload and/or rendered RAG prompt answer into Redis with TTL.

    Skips caching ``rag.NOT_FOUND`` responses so unanswered queries are not pinned in cache.
    """
    ttl = int(ttl_seconds if ttl_seconds is not None else load_pipeline().rag.cache_ttl_seconds)
    stored = False
    if cache_key and payload:
        cache.put(cache_key, payload, ttl)
        stored = True
    if rag_prompt and llm_answer and llm_answer != rag.NOT_FOUND:
        cache.put_llm_response(rag_prompt, llm_answer, ttl)
        stored = True
    return CacheStoreOutput(stored=stored)


def _contextualize_and_route(
    question: str,
    chat_history: list[dict[str, str]] | None = None,
    invoice_id: str | None = None,
    contextualize_only: bool = False,
    route_only: bool = False,
) -> ContextualizeRouteOutput:
    """Validate, sanitize, contextualize, and classify a user question into ``sql`` or ``rag``.

    Runs input guardrails and default conversational reply matching unless ``route_only`` is set,
    rewrites follow-up questions against ``chat_history``, and falls back to ``rag`` on router errors.
    """
    rules = load_pipeline().rag
    raw_question = " ".join((question or "").split())
    if not raw_question:
        raise ToolValidationError("question is empty")
    if len(raw_question) > rules.max_question_chars:
        raise ToolValidationError(f"question longer than {rules.max_question_chars} characters")

    history = chat_history or []
    if not route_only:
        # Q1 + Q2: RAI input guardrail (invisible chars, secrets, topical scope, prompt injection/jailbreak, moderation)
        # Runs BEFORE cache, routing, SQL generation, or Bedrock calls across both LangGraph & Google ADK.
        q_gr = guardrails.check_query_input(
            raw_question,
            chat_history=chat_history,
            invoice_id=invoice_id,
        )
        if not q_gr.allowed:
            return ContextualizeRouteOutput(
                standalone_question=q_gr.sanitized_question,
                was_contextualized=False,
                default_reply=q_gr.refusal_message,
                route="assistant",
                route_reason=f"guardrail_blocked:{q_gr.block_reason or 'policy'}",
            )
        raw_question = q_gr.sanitized_question or raw_question
        history = q_gr.sanitized_history

        default_reply = rag.match_default_response(raw_question)
        if default_reply is not None:
            return ContextualizeRouteOutput(
                standalone_question=raw_question,
                was_contextualized=False,
                default_reply=default_reply,
                route="assistant",
                route_reason="default conversational response",
            )

    # Rewrite follow-up questions into standalone form when prior conversation turns exist.
    standalone = (
        rag.contextualize_question(raw_question, history)
        if (history and not route_only)
        else raw_question
    )
    was_ctx = " ".join(standalone.lower().split()) != " ".join(raw_question.lower().split())

    if contextualize_only:
        return ContextualizeRouteOutput(
            standalone_question=standalone,
            was_contextualized=was_ctx,
            default_reply=None,
            route="rag",
            route_reason="",
        )

    try:
        route, reason = rag.classify_question(standalone, invoice_id=invoice_id)
    except Exception as exc:  # noqa: BLE001 - router failure must not fail the question
        log.warning("router failed, defaulting to rag: %s", exc)
        route, reason = "rag", "router error fallback"
    return ContextualizeRouteOutput(
        standalone_question=standalone,
        was_contextualized=was_ctx,
        default_reply=None,
        route="sql" if route == "sql" else "rag",
        route_reason=reason,
    )


def _generate_and_run_sql(
    question: str = "",
    invoice_id: str | None = None,
    max_rows: int | None = None,
    sql: str | None = None,
    mode: Literal["both", "generate", "execute"] = "both",
) -> GenerateRunSqlOutput:
    """Generate and/or execute a read-only PostgreSQL query under the ``audit_reader`` role.

    Validates ``max_rows`` within [1, 500] and enforces two-layer read-only SQL checks in execute mode.
    """
    eff_max = int(max_rows if max_rows is not None else load_pipeline().rag.sql_max_rows)
    if eff_max < 1 or eff_max > 500:
        raise ToolValidationError("max_rows must be between 1 and 500")

    generated_sql = sql
    if mode in ("both", "generate"):
        if not (question or "").strip():
            raise ToolValidationError("question is required to generate SQL")
        generated_sql = sql_tool.generate_sql(question, invoice_id=invoice_id, max_rows=eff_max)
        if mode == "generate":
            return GenerateRunSqlOutput(sql=generated_sql, rows=[], error=None)

    if not (generated_sql or "").strip():
        raise ToolValidationError("sql is required for execute mode")
    # 2-layer SQL guard (validate_sql + audit_reader SET TRANSACTION READ ONLY)
    rows = sql_tool.run_readonly(generated_sql, max_rows=eff_max)
    return GenerateRunSqlOutput(sql=generated_sql, rows=rows, error=None)


def _retrieve_chunks(
    query: str,
    question: str | None = None,
    invoice_id: str | None = None,
    vendor: str | None = None,
    source_type: str | None = None,
    language: str | None = None,
    top_k: int | None = None,
    include_sql_context: bool = True,
) -> RetrieveChunksOutput:
    """Run hybrid dense+BM25 Qdrant retrieval with optional metadata filters and SQL context."""
    cfg = load_pipeline().rag
    eff_top_k = int(top_k if top_k is not None else cfg.top_k)
    retrieve_kwargs: dict[str, Any] = {
        "invoice_id": invoice_id,
        "vendor": vendor,
        "top_k": eff_top_k,
    }
    if source_type is not None:
        retrieve_kwargs["source_type"] = source_type
    if language is not None:
        retrieve_kwargs["language"] = language
    chunks = rag.retrieve(query, **retrieve_kwargs)
    sql_ctx: dict[str, Any] | None = None
    if include_sql_context:
        sql_ctx = rag.fetch_sql_context(
            question or query,
            invoice_id=invoice_id,
            vendor=vendor,
        )
    return RetrieveChunksOutput(
        chunks=[c.model_dump(mode="json") for c in chunks],
        sql_context=sql_ctx,
    )


def _rerank_and_augment(
    question: str,
    chunks: list[dict[str, Any]],
    sql_context: dict[str, Any] | None = None,
    top_n: int | None = None,
) -> RerankAugmentOutput:
    """Validate retrieved chunks, compute effective ``top_n``, and build reranked context with citations.

    Automatically expands ``top_n`` up to 10 when the query explicitly names multiple invoices, files,
    or purchase orders so multi-target comparisons retain sufficient evidence.
    """
    cfg = load_pipeline().rag
    validated = [RetrievedChunk.model_validate(c) for c in chunks]
    if not validated and not sql_context:
        return RerankAugmentOutput(context="", citations=[], context_chunks=[])

    if top_n is not None:
        effective_top_n = int(top_n)
    else:
        ent = rag.extract_query_entities(question)
        explicit_targets = len(ent["invoice_nos"]) + len(ent["file_names"]) + len(ent["po_numbers"])
        effective_top_n = (
            max(cfg.rerank_top_n, min(explicit_targets * 2, 10))
            if explicit_targets >= 2
            else cfg.rerank_top_n
        )

    context, citations, context_chunks = rag.build_augmented_context(
        question,
        validated,
        effective_top_n,
        sql_context=sql_context,
        min_rerank_score=cfg.min_rerank_score,
        max_per_invoice=cfg.max_context_chunks_per_invoice,
    )
    return RerankAugmentOutput(
        context=context,
        citations=citations,
        context_chunks=context_chunks,
    )


def _synthesize_answer(
    mode: Literal["rag", "sql"],
    question: str,
    context: str | None = None,
    sql: str | None = None,
    sql_rows: list[dict[str, Any]] | None = None,
    chat_context: str | None = None,
    attempt: int = 1,
    max_rows: int | None = None,
) -> SynthesizeAnswerOutput:
    """Synthesize a guardrailed answer from either SQL result rows or retrieved RAG context.

    Checks the Redis LLM prompt cache on attempt 1 in RAG mode before calling the LLM, and runs
    output guardrails on every returned answer.
    """
    if mode == "sql":
        eff_max = int(max_rows if max_rows is not None else load_pipeline().rag.sql_max_rows)
        answer = rag.answer_from_rows(question, sql or "", sql_rows or [], eff_max)
        out_gr = guardrails.check_llm_output(answer, sql_rows=sql_rows or [], mode="sql")
        return SynthesizeAnswerOutput(
            answer=out_gr.sanitized_text,
            answer_source="sql",
            rag_prompt=None,
            llm_cache_hit=False,
        )

    if not context:
        return SynthesizeAnswerOutput(
            answer=rag.NOT_FOUND,
            answer_source="rag",
            rag_prompt=None,
            llm_cache_hit=False,
        )

    # On the initial attempt, serve a cached prompt response if available (re-checked by guardrails).
    prompt = rag.render_rag_prompt(question, context, chat_context=chat_context)
    if attempt == 1:
        cached = cache.get_llm_response(prompt)
        if cached is not None:
            cleaned_cached = rag.strip_inline_citations(cached)
            out_gr = guardrails.check_llm_output(cleaned_cached, context_chunks=[context], mode="rag")
            return SynthesizeAnswerOutput(
                answer=out_gr.sanitized_text,
                answer_source="cache",
                rag_prompt=prompt,
                llm_cache_hit=True,
            )

    if chat_context:
        try:
            answer = rag.answer_from_context(
                question,
                context,
                chat_context=chat_context,
                use_cache=False,
                write_cache=False,
            )
        except TypeError:
            answer = rag.answer_from_context(
                question,
                context,
                use_cache=False,
                write_cache=False,
            )
    else:
        answer = rag.answer_from_context(
            question,
            context,
            use_cache=False,
            write_cache=False,
        )
    out_gr = guardrails.check_llm_output(answer, context_chunks=[context], mode="rag")
    return SynthesizeAnswerOutput(
        answer=out_gr.sanitized_text,
        answer_source="rag",
        rag_prompt=prompt,
        llm_cache_hit=False,
    )


def _evaluate_and_rewrite(
    question: str,
    answer: str | None = None,
    context_chunks: list[str] | None = None,
    previous_query: str | None = None,
    reflection_scores: dict[str, float] | None = None,
    rewrite_on_fail: bool = False,
    rewrite_only: bool = False,
    llm_cache_hit: bool = False,
) -> EvaluateRewriteOutput:
    """Evaluate answer grounding via financial guardrails and RAGAS reflection, optionally rewriting queries.

    Bypasses reflection for ``NOT_FOUND`` or cached answers, fails open if RAGAS reflection errors,
    and rewrites the retrieval query when ``rewrite_only`` or ``rewrite_on_fail`` applies.
    """
    def _do_rewrite(scores: dict[str, float] | None) -> str:
        """Invoke ``rag.rewrite_query`` with backward-compatible signature fallback."""
        prev = previous_query or question
        try:
            try:
                return rag.rewrite_query(question, prev, reflection_scores=scores)
            except TypeError:
                return rag.rewrite_query(question, prev)
        except Exception:  # noqa: BLE001
            return question

    if rewrite_only:
        return EvaluateRewriteOutput(
            passed=False,
            scores=reflection_scores or {},
            rewritten_query=_do_rewrite(reflection_scores),
        )

    if answer == rag.NOT_FOUND or llm_cache_hit:
        return EvaluateRewriteOutput(passed=True, scores={}, rewritten_query=None)

    # Q3: Deterministic <5 ms Guardrails AI Financial Grounding pre-reflection check (AP-04).
    # Catches hallucinated invoice/PO/SKU IDs or monetary figures even if RAGAS fails open.
    gcfg = load_pipeline().guardrails
    if gcfg.enabled and gcfg.financial_grounding.enabled and context_chunks:
        out_gr = guardrails.check_llm_output(
            answer or "",
            context_chunks=context_chunks,
            mode="rag_reflection",
        )
        if not out_gr.grounding_passed and gcfg.financial_grounding.strict_fail_to_retry:
            gr_scores = {"financial_grounding": 0.0}
            rewritten = _do_rewrite(gr_scores) if rewrite_on_fail else None
            return EvaluateRewriteOutput(passed=False, scores=gr_scores, rewritten_query=rewritten)

    try:
        res = rag.reflect(question, answer or "", context_chunks or [])
        passed, scores = bool(res.passed), dict(res.scores)
    except Exception as exc:  # noqa: BLE001 - reflection never blocks an answer
        log.warning("reflection failed, accepting answer: %s", exc)
        return EvaluateRewriteOutput(passed=True, scores={}, rewritten_query=None)

    rewritten: str | None = None
    if not passed and rewrite_on_fail:
        rewritten = _do_rewrite(scores or None)
    return EvaluateRewriteOutput(passed=passed, scores=scores, rewritten_query=rewritten)


# ---------------------------------------------------------------------------
# FastMCP Tool Registrations (v1)
# ---------------------------------------------------------------------------
@mcp.tool(name="rag.index_invoice", description="Vector-Indexer Tool: atomically index an invoice into Qdrant.")
def rag_index_invoice(
    invoice_id: str = Field(min_length=1, max_length=128),
    update_status: bool = True,
) -> IndexInvoiceOutput:
    """FastMCP tool wrapper for ``_index_invoice``."""
    return _index_invoice(invoice_id=invoice_id, update_status=update_status)


@mcp.tool(name="rag.get_index_stats", description="Vector-Indexer Tool: return Qdrant collection point count.")
def rag_get_index_stats(
    invoice_id: str | None = Field(default=None, max_length=128),
) -> IndexStatsOutput:
    """FastMCP tool wrapper for ``_get_index_stats``."""
    return _get_index_stats(invoice_id=invoice_id)


@mcp.tool(name="rag.cache_lookup", description="Query Cache Tool: look up cached RAG/SQL answer in Redis.")
def rag_cache_lookup(
    question: str = Field(default="", max_length=2000),
    invoice_id: str | None = Field(default=None, max_length=128),
    vendor: str | None = Field(default=None, max_length=256),
    model: str | None = Field(default=None, max_length=256),
    cache_key: str | None = Field(default=None, max_length=256),
) -> CacheLookupOutput:
    """FastMCP tool wrapper for ``_cache_lookup``."""
    return _cache_lookup(
        question=question,
        invoice_id=invoice_id,
        vendor=vendor,
        model=model,
        cache_key=cache_key,
    )


@mcp.tool(name="rag.cache_store", description="Query Cache Tool: store verified answer and/or LLM prompt response in Redis.")
def rag_cache_store(
    cache_key: str = Field(default="", max_length=256),
    payload: dict[str, Any] | None = None,
    ttl_seconds: int | None = Field(default=None, ge=0, le=86400 * 30),
    rag_prompt: str | None = None,
    llm_answer: str | None = None,
) -> CacheStoreOutput:
    """FastMCP tool wrapper for ``_cache_store``."""
    return _cache_store(
        cache_key=cache_key,
        payload=payload,
        ttl_seconds=ttl_seconds,
        rag_prompt=rag_prompt,
        llm_answer=llm_answer,
    )


@mcp.tool(name="rag.contextualize_and_route", description="Query Router & Contextualizer: resolve follow-ups and route sql vs rag.")
def rag_contextualize_and_route(
    question: str = Field(min_length=1, max_length=2000),
    chat_history: list[dict[str, str]] | None = None,
    invoice_id: str | None = Field(default=None, max_length=128),
    contextualize_only: bool = False,
    route_only: bool = False,
) -> ContextualizeRouteOutput:
    """FastMCP tool wrapper for ``_contextualize_and_route``."""
    return _contextualize_and_route(
        question=question,
        chat_history=chat_history,
        invoice_id=invoice_id,
        contextualize_only=contextualize_only,
        route_only=route_only,
    )


@mcp.tool(name="rag.generate_and_run_sql", description="Guarded SQL Tool: generate and execute read-only SQL as audit_reader.")
def rag_generate_and_run_sql(
    question: str = Field(default="", max_length=2000),
    invoice_id: str | None = Field(default=None, max_length=128),
    max_rows: int | None = Field(default=None, ge=1, le=500),
    sql: str | None = Field(default=None, max_length=8000),
    mode: Literal["both", "generate", "execute"] = "both",
) -> GenerateRunSqlOutput:
    """FastMCP tool wrapper for ``_generate_and_run_sql``."""
    return _generate_and_run_sql(
        question=question,
        invoice_id=invoice_id,
        max_rows=max_rows,
        sql=sql,
        mode=mode,
    )


@mcp.tool(name="rag.retrieve_chunks", description="Semantic-Retriever Tool: hybrid dense+BM25 Qdrant search with optional SQL context.")
def rag_retrieve_chunks(
    query: str = Field(min_length=1, max_length=2000),
    question: str | None = Field(default=None, max_length=2000),
    invoice_id: str | None = Field(default=None, max_length=128),
    vendor: str | None = Field(default=None, max_length=256),
    source_type: str | None = Field(default=None, max_length=64),
    language: str | None = Field(default=None, max_length=32),
    top_k: int | None = Field(default=None, ge=1, le=100),
    include_sql_context: bool = True,
) -> RetrieveChunksOutput:
    """FastMCP tool wrapper for ``_retrieve_chunks``."""
    return _retrieve_chunks(
        query=query,
        question=question,
        invoice_id=invoice_id,
        vendor=vendor,
        source_type=source_type,
        language=language,
        top_k=top_k,
        include_sql_context=include_sql_context,
    )


@mcp.tool(name="rag.rerank_and_augment", description="Chunk-Ranker Tool: deduplicate, rerank, diversity-cap, and build grounded context.")
def rag_rerank_and_augment(
    question: str = Field(min_length=1, max_length=2000),
    chunks: list[dict[str, Any]] = Field(default_factory=list, max_length=200),
    sql_context: dict[str, Any] | None = None,
    top_n: int | None = Field(default=None, ge=1, le=50),
) -> RerankAugmentOutput:
    """FastMCP tool wrapper for ``_rerank_and_augment``."""
    return _rerank_and_augment(
        question=question,
        chunks=chunks,
        sql_context=sql_context,
        top_n=top_n,
    )


@mcp.tool(name="rag.synthesize_answer", description="Response-Synthesizer Tool: synthesize grounded RAG or SQL answers with LLM prompt cache.")
def rag_synthesize_answer(
    mode: Literal["rag", "sql"],
    question: str = Field(min_length=1, max_length=2000),
    context: str | None = None,
    sql: str | None = None,
    sql_rows: list[dict[str, Any]] | None = None,
    chat_context: str | None = None,
    attempt: int = Field(default=1, ge=1, le=10),
    max_rows: int | None = Field(default=None, ge=1, le=500),
) -> SynthesizeAnswerOutput:
    """FastMCP tool wrapper for ``_synthesize_answer``."""
    return _synthesize_answer(
        mode=mode,
        question=question,
        context=context,
        sql=sql,
        sql_rows=sql_rows,
        chat_context=chat_context,
        attempt=attempt,
        max_rows=max_rows,
    )


@mcp.tool(name="rag.evaluate_and_rewrite", description="RAG-Evaluator Tool: RAGAS faithfulness/relevance reflection and query rewriting.")
def rag_evaluate_and_rewrite(
    question: str = Field(min_length=1, max_length=2000),
    answer: str | None = None,
    context_chunks: list[str] | None = None,
    previous_query: str | None = Field(default=None, max_length=2000),
    reflection_scores: dict[str, float] | None = None,
    rewrite_on_fail: bool = False,
    rewrite_only: bool = False,
    llm_cache_hit: bool = False,
) -> EvaluateRewriteOutput:
    """FastMCP tool wrapper for ``_evaluate_and_rewrite``."""
    return _evaluate_and_rewrite(
        question=question,
        answer=answer,
        context_chunks=context_chunks,
        previous_query=previous_query,
        reflection_scores=reflection_scores,
        rewrite_on_fail=rewrite_on_fail,
        rewrite_only=rewrite_only,
        llm_cache_hit=llm_cache_hit,
    )


# ---------------------------------------------------------------------------
# Versioned Domain MCP Prompts (Dynamic Context Rendering via prompts_mod)
# ---------------------------------------------------------------------------
@mcp.prompt(name="persona://query_router", description="System persona prompt from config/personas/query_router.yaml")
async def prompt_persona_query_router() -> str:
    """Return the ``query_router`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("query_router")


@mcp.prompt(name="persona://query_rewriter", description="System persona prompt from config/personas/query_rewriter.yaml")
async def prompt_persona_query_rewriter() -> str:
    """Return the ``query_rewriter`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("query_rewriter")


@mcp.prompt(name="persona://sql_analyst", description="System persona prompt from config/personas/sql_analyst.yaml")
async def prompt_persona_sql_analyst() -> str:
    """Return the ``sql_analyst`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("sql_analyst")


@mcp.prompt(
    name="persona://sql_answer_analyst",
    description="System persona prompt from config/personas/sql_answer_analyst.yaml",
)
async def prompt_persona_sql_answer_analyst() -> str:
    """Return the ``sql_answer_analyst`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("sql_answer_analyst")


@mcp.prompt(name="persona://rag_auditor", description="System persona prompt from config/personas/rag_auditor.yaml")
async def prompt_persona_rag_auditor() -> str:
    """Return the ``rag_auditor`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("rag_auditor")


@mcp.prompt(
    name="persona://reflection_judge",
    description="System persona prompt from config/personas/reflection_judge.yaml",
)
async def prompt_persona_reflection_judge() -> str:
    """Return the ``reflection_judge`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("reflection_judge")


@mcp.prompt(
    name="template://query_contextualize",
    description="Render prompts/query_contextualize.md with dynamic conversation history and follow-up question.",
)
async def prompt_template_query_contextualize(history: str, question: str) -> str:
    """Render the ``query_contextualize`` prompt template with conversation history and question."""
    return prompts_mod.render_local("query_contextualize", history=history, question=question)


@mcp.prompt(
    name="template://query_router",
    description="Render prompts/query_router.md with dynamic user question.",
)
async def prompt_template_query_router(question: str) -> str:
    """Render the ``query_router`` prompt template with the user's question."""
    return prompts_mod.render_local("query_router", question=question)


@mcp.prompt(
    name="template://query_rewrite",
    description="Render prompts/query_rewrite.md with dynamic question, previous query, and reflection feedback.",
)
async def prompt_template_query_rewrite(
    question: str,
    previous_query: str,
    reflection_feedback: str = "",
) -> str:
    """Render the ``query_rewrite`` prompt template with prior query and reflection feedback."""
    return prompts_mod.render_local(
        "query_rewrite",
        question=question,
        previous_query=previous_query,
        reflection_feedback=reflection_feedback,
    )


@mcp.prompt(
    name="template://rag_answer",
    description="Render prompts/rag_answer.md with dynamic audit context, question, and optional chat context.",
)
async def prompt_template_rag_answer(
    context: str,
    question: str,
    chat_context: str = "",
) -> str:
    """Render the ``rag_answer`` prompt template with audit context, question, and optional chat context."""
    if chat_context:
        return prompts_mod.render_local("rag_answer", context=context, question=question, chat_context=chat_context)
    return prompts_mod.render_local("rag_answer", context=context, question=question)


@mcp.prompt(
    name="template://sql_generation",
    description="Render prompts/sql_generation.md with dynamic audit schema, limits, date, optional invoice_id, and question.",
)
async def prompt_template_sql_generation(
    schema: str,
    max_rows: str,
    today: str,
    question: str,
    invoice_id: str = "",
) -> str:
    """Render the ``sql_generation`` prompt template with schema, row cap, date, and question."""
    return prompts_mod.render_local(
        "sql_generation",
        schema=schema,
        max_rows=max_rows,
        today=today,
        invoice_id=invoice_id or None,
        question=question,
    )


@mcp.prompt(
    name="template://sql_answer",
    description="Render prompts/sql_answer.md with dynamic SQL query, row cap, result rows JSON, and question.",
)
async def prompt_template_sql_answer(
    sql: str,
    max_rows: str,
    rows: str,
    question: str,
) -> str:
    """Render the ``sql_answer`` prompt template with executed SQL, row cap, rows JSON, and question."""
    return prompts_mod.render_local(
        "sql_answer",
        sql=sql,
        max_rows=max_rows,
        rows=rows,
        question=question,
    )


# Register local handlers for zero-regression fallback (MCP_ENABLED=false / MCP_FALLBACK_LOCAL=true)
for _name, _fn in (
    ("rag.index_invoice", _index_invoice),
    ("rag.get_index_stats", _get_index_stats),
    ("rag.cache_lookup", _cache_lookup),
    ("rag.cache_store", _cache_store),
    ("rag.contextualize_and_route", _contextualize_and_route),
    ("rag.generate_and_run_sql", _generate_and_run_sql),
    ("rag.retrieve_chunks", _retrieve_chunks),
    ("rag.rerank_and_augment", _rerank_and_augment),
    ("rag.synthesize_answer", _synthesize_answer),
    ("rag.evaluate_and_rewrite", _evaluate_and_rewrite),
):
    register_local_handler(_name, _fn)
