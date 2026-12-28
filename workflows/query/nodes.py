"""Query subgraph nodes routing RAG, SQL, caching, and reflection via FastMCP (``mcp-rag``).

Implements the full query pipeline: question normalization/contextualization, response caching,
SQL-vs-RAG routing, SQL generation and execution with RAG fallback, vector retrieval and
augmentation, answer synthesis, reflection-driven query rewriting, and error handling.
"""
from __future__ import annotations

import logging
from typing import Any

from langgraph.graph import END

from core_agents.rag_agents import rag
from config.config import get_settings
from config.rules import load_pipeline
from integrations import cache, mcp_client
from workflows.common import error_record, guarded

log = logging.getLogger(__name__)
State = dict[str, Any]

QUERY_FAILED = "failed"
NOT_FOUND = rag.NOT_FOUND


def _guard(step: str):
    """Build a node error-guard decorator that records failures under ``query_status`` and ``query_errors``."""
    return guarded(step, status_key="query_status", fail_value=QUERY_FAILED, errors_key="query_errors")


def _ctx(state: State) -> dict[str, Any]:
    """Build the MCP call context dictionary carrying the active invoice filter, if any."""
    return {
        "invoice_id": state.get("filter_invoice_id") or "",
    }


@_guard("prepare_query")
def prepare_query(state: State) -> State:
    """Validate and normalize the question, contextualize follow-ups, and initialize query state.

    Calls ``rag.contextualize_and_route`` in ``contextualize_only`` mode. If the tool returns a
    direct conversational or guardrail ``default_reply``, populates an assistant response immediately;
    otherwise stores the standalone question, computes a cache key, and resets downstream fields.
    """
    rules = load_pipeline().rag
    raw_question = " ".join((state.get("question") or "").split())
    if not raw_question:
        raise ValueError("question is empty")
    if len(raw_question) > rules.max_question_chars:
        raise ValueError(f"question longer than {rules.max_question_chars} characters")

    # Resolve follow-up pronouns/context and detect conversational or guardrail-blocked inputs.
    res = mcp_client.call_tool(
        "rag",
        "rag.contextualize_and_route",
        {
            "question": raw_question,
            "chat_history": state.get("chat_history") or [],
            "invoice_id": state.get("filter_invoice_id"),
            "contextualize_only": True,
        },
        agent_role="query_router_agent",
        context=_ctx(state),
    )
    default_reply = res.get("default_reply")
    if default_reply is not None:
        # Short-circuit state for direct assistant replies or guardrail blocks (no cache/RAG needed).
        route_reason = res.get("route_reason") or "default conversational response"
        log.info(
            "event=query_short_circuit route=assistant reason=%r guardrail_blocked=%s",
            route_reason, route_reason.startswith("guardrail_blocked:"),
        )
        return {
            "question": res.get("standalone_question") or raw_question,
            "original_question": raw_question,
            "search_query": res.get("standalone_question") or raw_question,
            "was_contextualized": False,
            "cache_key": "",
            "cache_hit": False,
            "llm_cache_hit": False,
            "generation_attempts": 0,
            "low_confidence": False,
            "grounding_passed": True,
            "guardrail_blocked": route_reason.startswith("guardrail_blocked:"),
            "query_status": "ok",
            "route": "assistant",
            "route_reason": route_reason,
            "answer": default_reply,
            "answer_source": "assistant",
            "sql": None,
            "sql_error": None,
            "sql_rows": [],
            "sql_context": None,
            "retrieved": [],
            "context_chunks": [],
            "citations": [],
            "rag_prompt": None,
        }

    # Build a deterministic cache key scoped by standalone question, filters, and active RAG model.
    question = res["standalone_question"]
    was_contextualized = bool(res.get("was_contextualized"))
    key = cache.make_key(
        question,
        invoice_id=state.get("filter_invoice_id"),
        vendor=state.get("filter_vendor"),
        model=get_settings().LLM_RAG_MODEL,
    )
    log.info(
        "event=query_prepared contextualized=%s chars=%d invoice_filter=%s vendor_filter=%s cache_key=%s",
        was_contextualized, len(question), state.get("filter_invoice_id") or "-",
        state.get("filter_vendor") or "-", key[-12:],
    )
    return {
        "question": question,
        "original_question": raw_question,
        "search_query": question,
        "was_contextualized": was_contextualized,
        "cache_key": key,
        "cache_hit": False,
        "llm_cache_hit": False,
        "generation_attempts": 0,
        "low_confidence": False,
        "query_status": "ok",
        "sql": None,
        "sql_error": None,
        "sql_rows": [],
        "sql_context": None,
        "retrieved": [],
        "context_chunks": [],
        "citations": [],
        "rag_prompt": None,
    }


def route_after_prepare(state: State) -> str:
    """Route to ``query_failed`` on error, ``END`` on direct assistant reply, else ``check_cache``."""
    if state.get("query_status") == QUERY_FAILED:
        return "query_failed"
    if state.get("answer_source") == "assistant" and state.get("answer"):
        return END
    return "check_cache"


def check_cache(state: State) -> State:
    """Look up a cached answer via ``rag.cache_lookup`` and hydrate response fields on a hit."""
    res = mcp_client.call_tool(
        "rag",
        "rag.cache_lookup",
        {
            "question": state.get("question") or "",
            "invoice_id": state.get("filter_invoice_id"),
            "vendor": state.get("filter_vendor"),
            "model": get_settings().LLM_RAG_MODEL,
            "cache_key": state.get("cache_key") or None,
        },
        agent_role="query_cache_agent",
        context=_ctx(state),
    )
    hit = res.get("payload") if res.get("hit") else None
    if hit:
        log.info(
            "event=query_cache_hit route=%s citations=%d cache_key=%s",
            hit.get("route", "rag"), len(hit.get("citations", [])), (state.get("cache_key") or "-")[-12:],
        )
        return {
            "cache_hit": True,
            "answer": hit["answer"],
            "citations": hit.get("citations", []),
            "route": hit.get("route", "rag"),
            "answer_source": "cache",
        }
    log.info("event=query_cache_miss cache_key=%s", (state.get("cache_key") or "-")[-12:])
    return {"cache_hit": False}


def route_after_cache(state: State) -> str:
    """Finish immediately on a cache hit, or continue to ``route_query`` on a cache miss."""
    return END if state.get("cache_hit") else "route_query"


def route_query(state: State) -> State:
    """Classify the standalone question as ``sql`` or ``rag``, falling back to ``rag`` on error."""
    try:
        res = mcp_client.call_tool(
            "rag",
            "rag.contextualize_and_route",
            {
                "question": state["question"],
                "invoice_id": state.get("filter_invoice_id"),
                "route_only": True,
            },
            agent_role="query_router_agent",
            context=_ctx(state),
        )
        route = res.get("route", "rag")
        reason = res.get("route_reason", "")
    except Exception as exc:  # noqa: BLE001 - router failure must not fail the question
        log.warning("event=query_route_failed fallback=rag error=%s", exc)
        route, reason = "rag", "router error fallback"
    final_route = route if route in ("sql", "rag") else "rag"
    log.info("event=query_routed route=%s reason=%r", final_route, str(reason)[:160])
    return {"route": final_route, "route_reason": reason}


def route_by_kind(state: State) -> str:
    """Dispatch ``sql`` queries to ``generate_sql`` and all other queries to ``retrieve``."""
    return "generate_sql" if state.get("route") == "sql" else "retrieve"


def generate_sql(state: State) -> State:
    """Generate a read-only SQL query via MCP, falling back to ``route="rag"`` if generation fails."""
    try:
        res = mcp_client.call_tool(
            "rag",
            "rag.generate_and_run_sql",
            {
                "question": state["question"],
                "invoice_id": state.get("filter_invoice_id"),
                "max_rows": load_pipeline().rag.sql_max_rows,
                "mode": "generate",
            },
            agent_role="sql_agent",
            context=_ctx(state),
        )
        sql_text = res.get("sql")
        log.info("event=sql_generated chars=%d has_sql=%s", len(sql_text or ""), bool(sql_text))
        return {"sql": sql_text}
    except Exception as exc:  # noqa: BLE001 - fall back to RAG
        log.warning("event=sql_generation_failed fallback=rag error=%s", exc)
        return {"sql": None, "sql_error": str(exc), "route": "rag"}


def route_after_sql_step(state: State) -> str:
    """Proceed to ``execute_sql`` when SQL was generated, otherwise fall back to ``retrieve``."""
    return "execute_sql" if state.get("sql") else "retrieve"


def execute_sql(state: State) -> State:
    """Execute the generated SQL query with row limits, falling back to RAG on error or rejection."""
    try:
        res = mcp_client.call_tool(
            "rag",
            "rag.generate_and_run_sql",
            {
                "sql": state["sql"],
                "max_rows": load_pipeline().rag.sql_max_rows,
                "mode": "execute",
            },
            agent_role="sql_agent",
            context=_ctx(state),
        )
        rows = res.get("rows", [])
        log.info("event=sql_executed rows=%d", len(rows))
        return {"sql_rows": rows, "sql_error": None}
    except Exception as exc:  # noqa: BLE001 - unsafe / failing SQL -> RAG fallback
        log.warning("event=sql_execution_failed fallback=rag error=%s", exc)
        return {"sql_rows": [], "sql_error": str(exc), "route": "rag"}


def route_after_execute(state: State) -> str:
    """Fall back to ``retrieve`` if SQL execution set ``sql_error``, else route to ``answer_from_sql``."""
    return "retrieve" if state.get("sql_error") else "answer_from_sql"


@_guard("answer_from_sql")
def answer_from_sql(state: State) -> State:
    """Synthesize a natural-language answer from the executed SQL query and returned rows."""
    res = mcp_client.call_tool(
        "rag",
        "rag.synthesize_answer",
        {
            "mode": "sql",
            "question": state["question"],
            "sql": state["sql"],
            "sql_rows": state.get("sql_rows", []),
            "max_rows": load_pipeline().rag.sql_max_rows,
        },
        agent_role="generation_agent",
        context=_ctx(state),
    )
    return {"answer": res["answer"], "answer_source": "sql", "reflection_passed": True}


@_guard("retrieve")
def retrieve(state: State) -> State:
    """Retrieve top-k document chunks for ``search_query`` and fetch optional SQL context once."""
    cfg = load_pipeline().rag
    query = state.get("search_query") or state["question"]
    existing_sql_ctx = state.get("sql_context")
    res = mcp_client.call_tool(
        "rag",
        "rag.retrieve_chunks",
        {
            "query": query,
            "question": state["question"],
            "invoice_id": state.get("filter_invoice_id"),
            "vendor": state.get("filter_vendor"),
            "top_k": cfg.top_k,
            "include_sql_context": existing_sql_ctx is None,
        },
        agent_role="retrieval_agent",
        context=_ctx(state),
    )
    chunks = res.get("chunks", [])
    top_score = max((float(c.get("score", 0.0)) for c in chunks), default=0.0)
    log.info(
        "event=rag_retrieved chunks=%d top_score=%.4f has_sql_context=%s invoice_filter=%s vendor_filter=%s",
        len(chunks),
        top_score,
        bool(existing_sql_ctx if existing_sql_ctx is not None else res.get("sql_context")),
        state.get("filter_invoice_id") or "-",
        state.get("filter_vendor") or "-",
    )
    return {
        "retrieved": chunks,
        "sql_context": existing_sql_ctx if existing_sql_ctx is not None else res.get("sql_context"),
    }


@_guard("augment")
def augment(state: State) -> State:
    """Rerank retrieved chunks and combine them with SQL context into prompt text and citations."""
    chunks = state.get("retrieved", [])
    sql_ctx = state.get("sql_context")
    if not chunks and not sql_ctx:
        return {"context": "", "citations": [], "context_chunks": []}
    res = mcp_client.call_tool(
        "rag",
        "rag.rerank_and_augment",
        {
            "question": state["question"],
            "chunks": chunks,
            "sql_context": sql_ctx,
        },
        agent_role="augmentation_agent",
        context=_ctx(state),
    )
    context_str = res.get("context", "")
    citations = res.get("citations", [])
    context_chunks = res.get("context_chunks", [])
    log.info(
        "event=rag_augmented input_chunks=%d selected_chunks=%d citations=%d context_chars=%d",
        len(chunks), len(context_chunks), len(citations), len(context_str),
    )
    return {
        "context": context_str,
        "citations": citations,
        "context_chunks": context_chunks,
    }


@_guard("generate")
def generate(state: State) -> State:
    """Generate a grounded RAG answer from augmented context and optional follow-up chat history.

    Increments ``generation_attempts``. Returns ``NOT_FOUND`` without calling the LLM when no
    context is available; otherwise calls ``rag.synthesize_answer`` in ``rag`` mode.
    """
    attempts = state.get("generation_attempts", 0) + 1
    if not state.get("context"):
        return {
            "answer": NOT_FOUND,
            "answer_source": "rag",
            "generation_attempts": attempts,
            "rag_prompt": None,
            "llm_cache_hit": False,
        }
    chat_history = state.get("chat_history") or []
    # Only include chat history in the RAG prompt for genuine contextualized follow-ups.
    use_chat_ctx = bool(state.get("was_contextualized") and chat_history)
    eff_history = (
        rag.effective_chat_history(state.get("original_question") or state["question"], chat_history)
        if use_chat_ctx
        else []
    )
    chat_ctx = rag.format_chat_history(eff_history, max_turns=6, max_chars_per_turn=1200) if eff_history else None
    res = mcp_client.call_tool(
        "rag",
        "rag.synthesize_answer",
        {
            "mode": "rag",
            "question": state["question"],
            "context": state["context"],
            "chat_context": chat_ctx,
            "attempt": attempts,
        },
        agent_role="generation_agent",
        context=_ctx(state),
    )
    log.info(
        "event=rag_generated attempt=%d source=%s llm_cache_hit=%s answer_chars=%d",
        attempts, res["answer_source"], bool(res.get("llm_cache_hit")), len(res.get("answer") or ""),
    )
    return {
        "answer": res["answer"],
        "answer_source": res["answer_source"],
        "generation_attempts": attempts,
        "rag_prompt": res.get("rag_prompt"),
        "llm_cache_hit": bool(res.get("llm_cache_hit")),
    }


def reflect(state: State) -> State:
    """Evaluate answer grounding via ``rag.evaluate_and_rewrite``, accepting on errors or cache hits."""
    if state.get("answer") == NOT_FOUND or state.get("llm_cache_hit"):
        return {"reflection_passed": True, "reflection_scores": {}}
    try:
        contexts = state.get("context_chunks") or [c["text"] for c in state.get("retrieved", [])]
        res = mcp_client.call_tool(
            "rag",
            "rag.evaluate_and_rewrite",
            {
                "question": state["question"],
                "answer": state["answer"],
                "context_chunks": contexts,
                "rewrite_on_fail": False,
                "llm_cache_hit": bool(state.get("llm_cache_hit")),
            },
            agent_role="reflection_agent",
            context=_ctx(state),
        )
        passed = bool(res.get("passed", True))
        scores = res.get("scores", {})
        log.info(
            "event=rag_reflected attempt=%d passed=%s avg=%.3f faithfulness=%s context_rel=%s answer_rel=%s",
            state.get("generation_attempts", 1),
            passed,
            float(scores.get("overall_avg", scores.get("average", 0.0)) or 0.0),
            scores.get("faithfulness", "-"),
            scores.get("context_relevance", "-"),
            scores.get("answer_relevancy", "-"),
        )
        return {
            "reflection_passed": passed,
            "reflection_scores": scores,
        }
    except Exception as exc:  # noqa: BLE001 - reflection never blocks an answer
        log.warning("event=rag_reflection_failed fallback=accept error=%s", exc)
        return {"reflection_passed": True, "reflection_scores": {}}


def route_after_reflect(state: State) -> str:
    """Route to ``cache_answer`` on pass, ``rewrite_query`` if retries remain, or ``low_confidence``."""
    if state.get("reflection_passed"):
        return "cache_answer"
    if state.get("generation_attempts", 0) < load_pipeline().rag.reflection.max_attempts:
        return "rewrite_query"
    return "low_confidence"


def rewrite_query(state: State) -> State:
    """Rewrite ``search_query`` using prior reflection scores to improve the next retrieval attempt."""
    prev = state.get("search_query") or state["question"]
    scores = state.get("reflection_scores") or None
    try:
        res = mcp_client.call_tool(
            "rag",
            "rag.evaluate_and_rewrite",
            {
                "question": state["question"],
                "previous_query": prev,
                "reflection_scores": scores,
                "rewrite_only": True,
            },
            agent_role="reflection_agent",
            context=_ctx(state),
        )
        q = res.get("rewritten_query") or state["question"]
    except Exception:  # noqa: BLE001
        q = state["question"]
    log.info(
        "event=rag_query_rewritten attempt=%d changed=%s chars=%d",
        state.get("generation_attempts", 0), q != prev, len(q),
    )
    return {"search_query": q}


def cache_answer(state: State) -> State:
    """Persist eligible answers and RAG prompt-response pairs in the query cache via ``rag.cache_store``.

    Skips caching for low-confidence or guardrail-blocked responses, and omits LLM prompt caching
    when the response already came from the LLM cache or equals ``NOT_FOUND``.
    """
    if state.get("low_confidence") or state.get("guardrail_blocked"):
        return {}
    ttl = load_pipeline().rag.cache_ttl_seconds
    payload = (
        {
            "answer": state["answer"],
            "citations": state.get("citations", []),
            "route": state.get("route"),
        }
        if (state.get("cache_key") and state.get("answer"))
        else None
    )
    rag_prompt = (
        state.get("rag_prompt")
        if (not state.get("llm_cache_hit") and state.get("rag_prompt") and state.get("answer") and state.get("answer") != NOT_FOUND)
        else None
    )
    if payload or rag_prompt:
        mcp_client.call_tool(
            "rag",
            "rag.cache_store",
            {
                "cache_key": state.get("cache_key") or "",
                "payload": payload,
                "ttl_seconds": ttl,
                "rag_prompt": rag_prompt,
                "llm_answer": state.get("answer") if rag_prompt else None,
            },
            agent_role="query_cache_agent",
            context=_ctx(state),
        )
    return {}


def low_confidence(state: State) -> State:
    """Mark the query response as low-confidence after exhausting reflection retry attempts."""
    log.warning(
        "event=rag_low_confidence attempts=%d scores=%s",
        state.get("generation_attempts", 0), state.get("reflection_scores") or {},
    )
    return {"low_confidence": True}


def query_failed(state: State) -> State:
    """Format a fallback error answer from the latest entry in ``query_errors`` and mark the query failed."""
    err = (state.get("query_errors") or [{"message": "unknown error"}])[-1]
    log.error("event=query_failed step=%s error=%s", err.get("step", "query"), str(err.get("message", ""))[:240])
    return {
        "answer": f"Sorry, the question could not be answered: {err['message']}",
        "answer_source": "rag",
        "query_status": QUERY_FAILED,
        "query_errors": state.get("query_errors") or [error_record("query", RuntimeError("unknown"))],
    }
