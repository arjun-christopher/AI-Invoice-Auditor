"""Query nodes. Glue only (implemented); TODOs live in agents/rag_agents/rag.py
and agents/rag_agents/sql_tool.py."""
from __future__ import annotations

import logging
from typing import Any

from langgraph.graph import END

from config.config import get_settings
from workflows.common import error_record, guarded
from agents.domain import RetrievedChunk
from agents.rag_agents import rag, sql_tool
from integrations import cache
from config.rules import load_pipeline

log = logging.getLogger(__name__)
State = dict[str, Any]

QUERY_FAILED = "failed"
NOT_FOUND = rag.NOT_FOUND


def _guard(step: str):
    return guarded(step, status_key="query_status", fail_value=QUERY_FAILED, errors_key="query_errors")


@_guard("prepare_query")
def prepare_query(state: State) -> State:
    rules = load_pipeline().rag
    raw_question = " ".join((state.get("question") or "").split())
    if not raw_question:
        raise ValueError("question is empty")
    if len(raw_question) > rules.max_question_chars:
        raise ValueError(f"question longer than {rules.max_question_chars} characters")
    default_reply = rag.match_default_response(raw_question)
    if default_reply is not None:
        return {"question": raw_question, "original_question": raw_question, "search_query": raw_question,
                "cache_key": "", "cache_hit": False,
                "llm_cache_hit": False, "generation_attempts": 0, "low_confidence": False, "query_status": "ok",
                "route": "assistant", "route_reason": "default conversational response",
                "answer": default_reply, "answer_source": "assistant",
                "sql": None, "sql_error": None, "sql_rows": [], "sql_context": None,
                "retrieved": [], "context_chunks": [], "citations": [],
                "rag_prompt": None}
    chat_history = state.get("chat_history") or []
    question = rag.contextualize_question(raw_question, chat_history) if chat_history else raw_question
    key = cache.make_key(question, invoice_id=state.get("filter_invoice_id"),
                         vendor=state.get("filter_vendor"), model=get_settings().LLM_RAG_MODEL)
    return {"question": question, "original_question": raw_question, "search_query": question,
            "cache_key": key, "cache_hit": False,
            "llm_cache_hit": False, "generation_attempts": 0, "low_confidence": False, "query_status": "ok",
            "sql": None, "sql_error": None, "sql_rows": [], "sql_context": None,
            "retrieved": [], "context_chunks": [], "citations": [],
            "rag_prompt": None}


def route_after_prepare(state: State) -> str:
    if state.get("query_status") == QUERY_FAILED:
        return "query_failed"
    if state.get("answer_source") == "assistant" and state.get("answer"):
        return END
    return "check_cache"


def check_cache(state: State) -> State:
    hit = cache.get(state["cache_key"])
    if hit:
        return {"cache_hit": True, "answer": hit["answer"], "citations": hit.get("citations", []),
                "route": hit.get("route", "rag"), "answer_source": "cache"}
    return {"cache_hit": False}


def route_after_cache(state: State) -> str:
    return END if state.get("cache_hit") else "route_query"


def route_query(state: State) -> State:
    try:
        route, reason = rag.classify_question(state["question"], invoice_id=state.get("filter_invoice_id"))
    except Exception as exc:  # noqa: BLE001 - router failure must not fail the question
        log.warning("router failed, defaulting to rag: %s", exc)
        route, reason = "rag", "router error fallback"
    return {"route": route if route in ("sql", "rag") else "rag", "route_reason": reason}


def route_by_kind(state: State) -> str:
    return "generate_sql" if state.get("route") == "sql" else "retrieve"


def generate_sql(state: State) -> State:
    try:
        sql = sql_tool.generate_sql(state["question"], invoice_id=state.get("filter_invoice_id"),
                                    max_rows=load_pipeline().rag.sql_max_rows)
        return {"sql": sql}
    except Exception as exc:  # noqa: BLE001 - fall back to RAG
        log.warning("sql generation failed, falling back to rag: %s", exc)
        return {"sql": None, "sql_error": str(exc), "route": "rag"}


def route_after_sql_step(state: State) -> str:
    return "execute_sql" if state.get("sql") else "retrieve"


def execute_sql(state: State) -> State:
    try:
        rows = sql_tool.run_readonly(state["sql"], max_rows=load_pipeline().rag.sql_max_rows)
        return {"sql_rows": rows, "sql_error": None}
    except Exception as exc:  # noqa: BLE001 - unsafe / failing SQL -> RAG fallback
        log.warning("sql execution rejected/failed, falling back to rag: %s", exc)
        return {"sql_rows": [], "sql_error": str(exc), "route": "rag"}


def route_after_execute(state: State) -> str:
    return "retrieve" if state.get("sql_error") else "answer_from_sql"


@_guard("answer_from_sql")
def answer_from_sql(state: State) -> State:
    answer = rag.answer_from_rows(state["question"], state["sql"], state.get("sql_rows", []),
                                  load_pipeline().rag.sql_max_rows)
    return {"answer": answer, "answer_source": "sql", "reflection_passed": True}


@_guard("retrieve")
def retrieve(state: State) -> State:
    cfg = load_pipeline().rag
    query = state.get("search_query") or state["question"]
    chunks = rag.retrieve(
        query,
        invoice_id=state.get("filter_invoice_id"),
        vendor=state.get("filter_vendor"),
        top_k=cfg.top_k,
    )
    sql_ctx = state.get("sql_context")
    if sql_ctx is None:
        sql_ctx = rag.fetch_sql_context(
            state["question"],
            invoice_id=state.get("filter_invoice_id"),
            vendor=state.get("filter_vendor"),
        )
    return {
        "retrieved": [c.model_dump(mode="json") for c in chunks],
        "sql_context": sql_ctx,
    }


@_guard("augment")
def augment(state: State) -> State:
    cfg = load_pipeline().rag
    chunks = [RetrievedChunk.model_validate(c) for c in state.get("retrieved", [])]
    sql_ctx = state.get("sql_context")
    if not chunks and not sql_ctx:
        return {"context": "", "citations": [], "context_chunks": []}
    # Expand rerank_top_n only when multiple specific invoices were explicitly targeted
    # (e.g. multi-invoice follow-up from previous chat), preserving cfg.rerank_top_n otherwise.
    ent = rag.extract_query_entities(state["question"])
    explicit_targets = len(ent["invoice_nos"]) + len(ent["file_names"]) + len(ent["po_numbers"])
    effective_top_n = max(cfg.rerank_top_n, min(explicit_targets * 2, 10)) if explicit_targets >= 2 else cfg.rerank_top_n
    context, citations, context_chunks = rag.build_augmented_context(
        state["question"],
        chunks,
        effective_top_n,
        sql_context=sql_ctx,
        min_rerank_score=cfg.min_rerank_score,
        max_per_invoice=cfg.max_context_chunks_per_invoice,
    )
    return {"context": context, "citations": citations, "context_chunks": context_chunks}


@_guard("generate")
def generate(state: State) -> State:
    attempts = state.get("generation_attempts", 0) + 1
    if not state.get("context"):
        return {"answer": NOT_FOUND, "answer_source": "rag", "generation_attempts": attempts,
                "rag_prompt": None, "llm_cache_hit": False}
    chat_history = state.get("chat_history") or []
    chat_ctx = rag.format_chat_history(chat_history, max_turns=6, max_chars_per_turn=1200) if chat_history else None
    prompt = rag.render_rag_prompt(state["question"], state["context"], chat_context=chat_ctx)
    # On attempt 1, serve directly from Redis `llm:{sha256(prompt)}` when present
    # (uses cached data only — skips both generation and RAGAS reflection LLM calls).
    # On miss or retry (attempts > 1), generate fresh and defer caching until
    # `cache_answer` runs after RAGAS reflection passes.
    if attempts == 1:
        cached = cache.get_llm_response(prompt)
        if cached is not None:
            return {"answer": rag.strip_inline_citations(cached), "answer_source": "cache",
                    "generation_attempts": attempts, "rag_prompt": prompt, "llm_cache_hit": True}
    if chat_ctx:
        try:
            answer = rag.answer_from_context(
                state["question"],
                state["context"],
                chat_context=chat_ctx,
                use_cache=False,
                write_cache=False,
            )
        except TypeError:
            answer = rag.answer_from_context(
                state["question"],
                state["context"],
                use_cache=False,
                write_cache=False,
            )
    else:
        answer = rag.answer_from_context(
            state["question"],
            state["context"],
            use_cache=False,
            write_cache=False,
        )
    return {"answer": answer, "answer_source": "rag", "generation_attempts": attempts,
            "rag_prompt": prompt, "llm_cache_hit": False}


def reflect(state: State) -> State:
    if state.get("answer") == NOT_FOUND or state.get("llm_cache_hit"):
        return {"reflection_passed": True, "reflection_scores": {}}
    try:
        # Evaluate RAGAS against the EXACT deduplicated/reranked (+ SQL) context blocks
        # actually passed to `generate()`, not the raw un-reranked retrieval list.
        contexts = state.get("context_chunks") or [c["text"] for c in state.get("retrieved", [])]
        result = rag.reflect(state["question"], state["answer"], contexts)
        return {"reflection_passed": result.passed, "reflection_scores": result.scores}
    except Exception as exc:  # noqa: BLE001 - reflection never blocks an answer
        log.warning("reflection failed, accepting answer: %s", exc)
        return {"reflection_passed": True, "reflection_scores": {}}


def route_after_reflect(state: State) -> str:
    if state.get("reflection_passed"):
        return "cache_answer"
    if state.get("generation_attempts", 0) < load_pipeline().rag.reflection.max_attempts:
        return "rewrite_query"
    return "low_confidence"


def rewrite_query(state: State) -> State:
    prev = state.get("search_query") or state["question"]
    scores = state.get("reflection_scores") or None
    try:
        try:
            q = rag.rewrite_query(state["question"], prev, reflection_scores=scores)
        except TypeError:
            q = rag.rewrite_query(state["question"], prev)
    except Exception:  # noqa: BLE001
        q = state["question"]
    return {"search_query": q}


def cache_answer(state: State) -> State:
    ttl = load_pipeline().rag.cache_ttl_seconds
    cache.put(state["cache_key"], {"answer": state["answer"], "citations": state.get("citations", []),
                                   "route": state.get("route")}, ttl)
    if (not state.get("llm_cache_hit") and state.get("rag_prompt")
            and state.get("answer") and state.get("answer") != NOT_FOUND):
        cache.put_llm_response(state["rag_prompt"], state["answer"], ttl)
    return {}


def low_confidence(state: State) -> State:
    return {"low_confidence": True}


def query_failed(state: State) -> State:
    err = (state.get("query_errors") or [{"message": "unknown error"}])[-1]
    return {"answer": f"Sorry, the question could not be answered: {err['message']}",
            "answer_source": "rag", "query_status": QUERY_FAILED,
            "query_errors": state.get("query_errors") or [error_record("query", RuntimeError("unknown"))]}
