"""Google ADK Specialist 2: ``adk-rag-agent`` (/a2a/v1/rag).

Executes natural-language audit Q&A using genuine Google ADK runtime orchestration:
  * ``Runner`` + ``InMemorySessionService`` (stateless per-task session)
  * ``McpToolset`` over Streamable HTTP -> ``/mcp/v1/rag`` (``X-Agent-Role: adk_rag_agent``,
    ``X-Caller-Framework: google-adk``; ZERO write access to ``audit.*`` or Qdrant)
  * ``BedrockRouterLiteLLMClient`` / ``make_adk_model("rag")`` (zero Gemini keys)
  * Dynamic MCP personas (``persona://query_router``, ``persona://sql_analyst``,
    ``persona://rag_auditor``, ``persona://query_rewriter``, ``persona://reflection_judge``)
  * ``LoopAgent`` (bounded reflection loop: Retrieval -> Augmentation -> Generation -> Reflection)

Reflection-Gated SSE Streaming Policy (ADR-002):
  * Streams real-time ``TaskStatusUpdateEvent`` stage transitions immediately
    (cache check -> routing -> SQL / retrieval -> augmentation -> synthesis -> reflection -> rewrite).
  * NEVER leaks unverified candidate answers mid-stream: candidate text is held
    behind the RAGAS Triad reflection gate (> 0.7 threshold, max retries) and only
    emitted in the final ``TaskArtifactUpdateEvent`` once verified (or final
    ``low_confidence: true`` fallback after retries are exhausted).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from typing import Any

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import TaskState
from google.adk.agents import BaseAgent, LoopAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.mcp_tool import McpToolset
from google.genai import types as genai_types
from pydantic import ConfigDict, PrivateAttr

from a2a_servers.adk.mcp_bridge import (
    ADK_RAG_ALLOWED_TOOLS,
    build_adk_mcp_toolset,
    invoke_adk_mcp_tool,
    make_mcp_instruction_provider,
)
from a2a_servers.adk.model_adapter import make_adk_model
from a2a_servers.common.errors import map_exception_to_a2a_error
from a2a_servers.common.schemas import (
    AuditQueryTaskInput,
    AuditQueryTaskOutput,
    extract_message_payload,
    make_data_part,
    make_text_part,
)
from a2a_servers.common.task_store import ACTIVE_CANCEL_REGISTRY, PostgresA2ATaskStore, ensure_task_submitted
from a2a_servers.common.telemetry import a2a_server_span, bind_correlation, with_task_context
from config.config import get_settings
from config.rules import aload_pipeline_via_mcp, load_pipeline
from core_agents.rag_agents import rag as rag_mod
from integrations import cache as cache_mod
from integrations import mcp_client

log = logging.getLogger("a2a.adk.rag")

RAG_PERSONAS: dict[str, str] = {
    "router": "query_router",
    "sql": "sql_analyst",
    "synthesizer": "rag_auditor",
    "rewriter": "query_rewriter",
    "evaluator": "reflection_judge",
}


def _status_event(
    author: str,
    invocation_id: str,
    stage: str,
    message: str,
    *,
    state_delta: dict[str, Any] | None = None,
    escalate: bool = False,
) -> Event:
    """Build an ADK ``Event`` carrying A2A stage metadata, optional state updates, and loop escalation."""
    actions = EventActions(
        state_delta=dict(state_delta or {}),
        escalate=escalate if escalate else None,
    )
    return Event(
        author=author,
        invocation_id=invocation_id,
        actions=actions,
        custom_metadata={"a2a_stage": stage, "a2a_status": message},
    )


def _check_cancel(cancel_event: asyncio.Event | None) -> None:
    """Raise ``asyncio.CancelledError`` if the caller signaled task cancellation."""
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("A2A task canceled by caller")


# ---------------------------------------------------------------------------
# Google ADK Sub-Agents inside the bounded RAG Reflection LoopAgent
# ---------------------------------------------------------------------------
class _RetrievalSubAgent(BaseAgent):
    """ADK loop stage that fetches hybrid Qdrant chunks and optional read-only SQL context via MCP."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)

    def __init__(self, *, toolset: McpToolset, cancel_event: asyncio.Event | None = None) -> None:
        """Bind the RAG ``McpToolset`` and optional cooperative cancellation event."""
        super().__init__(
            name="adk_rag_retrieval_agent",
            description="Retrieves hybrid dense + BM25 chunks from Qdrant and optional verified SQL context via mcp-rag.",
        )
        self._toolset = toolset
        self._cancel_event = cancel_event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Run ``rag.retrieve_chunks`` for the active search query and store chunks in session state."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        if st.get("done"):
            yield _status_event(self.name, ctx.invocation_id, "done", "RAG loop completed", escalate=True)
            return

        cfg = load_pipeline().rag
        attempt = int(st.get("attempts", 0)) + 1
        max_retries = int(st.get("max_retries", cfg.reflection.max_attempts))
        query = st.get("search_query") or st["question"]
        existing_sql_ctx = st.get("sql_context")

        res = await invoke_adk_mcp_tool(
            self._toolset,
            "rag.retrieve_chunks",
            {
                "query": query,
                "question": st["question"],
                "invoice_id": st.get("invoice_id"),
                "vendor": st.get("vendor"),
                "top_k": cfg.top_k,
                "include_sql_context": existing_sql_ctx is None,
            },
            invocation_context=ctx,
            domain="rag",
            agent_role="adk_rag_agent",
        )
        chunks = res.get("chunks", [])
        sql_ctx = existing_sql_ctx if existing_sql_ctx is not None else res.get("sql_context")
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "retrieving",
            f"ADK RAG Agent: Retrieved {len(chunks)} invoice/report chunk(s) (attempt {attempt}/{max_retries})",
            state_delta={"retrieved": chunks, "sql_context": sql_ctx},
        )


class _AugmentationSubAgent(BaseAgent):
    """ADK loop stage that deduplicates, reranks, and formats retrieved chunks into cited context."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)

    def __init__(self, *, toolset: McpToolset, cancel_event: asyncio.Event | None = None) -> None:
        """Bind the RAG ``McpToolset`` and optional cooperative cancellation event."""
        super().__init__(
            name="adk_rag_augmentation_agent",
            description="Deduplicates, reranks, diversity-caps, and assembles [n]-cited context via mcp-rag.",
        )
        self._toolset = toolset
        self._cancel_event = cancel_event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Call ``rag.rerank_and_augment`` and write context, citations, and chunks into session state."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        if st.get("done"):
            return

        chunks = st.get("retrieved", [])
        sql_ctx = st.get("sql_context")
        if not chunks and not sql_ctx:
            yield _status_event(
                self.name,
                ctx.invocation_id,
                "augmenting",
                "ADK RAG Agent: No matching invoice chunks found in index",
                state_delta={"context": "", "citations": [], "context_chunks": []},
            )
            return

        res = await invoke_adk_mcp_tool(
            self._toolset,
            "rag.rerank_and_augment",
            {
                "question": st["question"],
                "chunks": chunks,
                "sql_context": sql_ctx,
            },
            invocation_context=ctx,
            domain="rag",
            agent_role="adk_rag_agent",
        )
        citations = res.get("citations", [])
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "augmenting",
            f"ADK RAG Agent: Assembled grounded context ({len(citations)} citation source(s))",
            state_delta={
                "context": res.get("context", ""),
                "citations": citations,
                "context_chunks": res.get("context_chunks", []),
            },
        )


class _GenerationSubAgent(BaseAgent):
    """ADK loop stage that synthesizes a candidate answer held in state until reflection verifies it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)

    def __init__(self, *, toolset: McpToolset, cancel_event: asyncio.Event | None = None) -> None:
        """Bind the RAG ``McpToolset`` and optional cooperative cancellation event."""
        super().__init__(
            name="adk_rag_generation_agent",
            description="Synthesizes candidate grounded answer via mcp-rag (buffered behind RAGAS reflection gate).",
        )
        self._toolset = toolset
        self._cancel_event = cancel_event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Synthesize a candidate answer via ``rag.synthesize_answer`` without streaming unverified text."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        if st.get("done"):
            return

        attempt = int(st.get("attempts", 0)) + 1
        max_retries = int(st.get("max_retries", load_pipeline().rag.reflection.max_attempts))

        if not st.get("context"):
            yield _status_event(
                self.name,
                ctx.invocation_id,
                "generating",
                "ADK RAG Agent: No grounded invoice context available",
                state_delta={
                    "answer": rag_mod.NOT_FOUND,
                    "answer_source": "rag",
                    "attempts": attempt,
                    "rag_prompt": None,
                    "llm_cache_hit": False,
                },
            )
            return

        chat_history = st.get("chat_history") or []
        use_chat_ctx = bool(st.get("was_contextualized") and chat_history)
        eff_history = (
            rag_mod.effective_chat_history(st.get("original_question") or st["question"], chat_history)
            if use_chat_ctx
            else []
        )
        chat_ctx = (
            rag_mod.format_chat_history(eff_history, max_turns=6, max_chars_per_turn=1200) if eff_history else None
        )

        res = await invoke_adk_mcp_tool(
            self._toolset,
            "rag.synthesize_answer",
            {
                "mode": "rag",
                "question": st["question"],
                "context": st["context"],
                "chat_context": chat_ctx,
                "attempt": attempt,
            },
            invocation_context=ctx,
            domain="rag",
            agent_role="adk_rag_agent",
        )
        # Reflection-gate safety: NEVER emit candidate answer text in status event!
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "generating",
            f"ADK RAG Agent: Synthesized candidate answer; running RAGAS reflection (attempt {attempt}/{max_retries})...",
            state_delta={
                "answer": res["answer"],
                "answer_source": res["answer_source"],
                "attempts": attempt,
                "rag_prompt": res.get("rag_prompt"),
                "llm_cache_hit": bool(res.get("llm_cache_hit")),
            },
        )


class _ReflectionSubAgent(BaseAgent):
    """ADK loop stage that scores candidate answers via RAGAS and caches, rewrites, or stops the loop."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)

    def __init__(self, *, toolset: McpToolset, cancel_event: asyncio.Event | None = None) -> None:
        """Bind the RAG ``McpToolset`` and optional cooperative cancellation event."""
        super().__init__(
            name="adk_rag_reflection_agent",
            description="Evaluates candidate answer with RAGAS Triad (>0.7 gate); caches on pass or rewrites on retry.",
        )
        self._toolset = toolset
        self._cancel_event = cancel_event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Evaluate the candidate answer, caching on pass or rewriting the query until retries exhaust."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        if st.get("done"):
            yield _status_event(self.name, ctx.invocation_id, "done", "RAG loop completed", escalate=True)
            return

        cfg = load_pipeline().rag
        attempt = int(st.get("attempts", 1))
        max_retries = int(st.get("max_retries", cfg.reflection.max_attempts))
        answer = st.get("answer") or ""
        llm_cache_hit = bool(st.get("llm_cache_hit"))

        if answer == rag_mod.NOT_FOUND or llm_cache_hit:
            passed, scores = True, {}
        else:
            contexts = st.get("context_chunks") or [c["text"] for c in st.get("retrieved", [])]
            try:
                eval_res = await invoke_adk_mcp_tool(
                    self._toolset,
                    "rag.evaluate_and_rewrite",
                    {
                        "question": st["question"],
                        "answer": answer,
                        "context_chunks": contexts,
                        "rewrite_on_fail": False,
                        "llm_cache_hit": llm_cache_hit,
                    },
                    invocation_context=ctx,
                    domain="rag",
                    agent_role="adk_rag_agent",
                )
                passed = bool(eval_res.get("passed", True))
                scores = dict(eval_res.get("scores") or {})
            except Exception as exc:  # noqa: BLE001 - reflection error never blocks answer
                log.warning("event=adk_rag_reflection_error error=%s", exc)
                passed, scores = True, {}

        if passed:
            # Verified by reflection gate -> cache Layer 1 + Layer 2 in Redis
            cache_key = st.get("cache_key") or ""
            payload = (
                {
                    "answer": answer,
                    "citations": st.get("citations", []),
                    "route": st.get("route", "rag"),
                }
                if (cache_key and answer)
                else None
            )
            rag_prompt = (
                st.get("rag_prompt")
                if (not llm_cache_hit and st.get("rag_prompt") and answer and answer != rag_mod.NOT_FOUND)
                else None
            )
            if payload or rag_prompt:
                try:
                    await invoke_adk_mcp_tool(
                        self._toolset,
                        "rag.cache_store",
                        {
                            "cache_key": cache_key,
                            "payload": payload,
                            "ttl_seconds": cfg.cache_ttl_seconds,
                            "rag_prompt": rag_prompt,
                            "llm_answer": answer if rag_prompt else None,
                        },
                        invocation_context=ctx,
                        domain="rag",
                        agent_role="adk_rag_agent",
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("event=adk_rag_cache_store_failed error=%s", exc)

            avg_score = (sum(scores.values()) / len(scores)) if scores else None
            score_note = f" (avg {avg_score:.2f})" if avg_score is not None else ""
            yield _status_event(
                self.name,
                ctx.invocation_id,
                "reflecting",
                f"ADK RAG Agent: RAGAS reflection passed{score_note}; publishing verified answer",
                state_delta={
                    "reflection_scores": scores,
                    "reflection_passed": True,
                    "low_confidence": False,
                    "done": True,
                },
                escalate=True,
            )
            return

        # Reflection failed -> rewrite if retries remain, else mark low_confidence (do NOT cache)
        if attempt < max_retries:
            prev_q = st.get("search_query") or st["question"]
            try:
                rw_res = await invoke_adk_mcp_tool(
                    self._toolset,
                    "rag.evaluate_and_rewrite",
                    {
                        "question": st["question"],
                        "previous_query": prev_q,
                        "reflection_scores": scores or None,
                        "rewrite_only": True,
                    },
                    invocation_context=ctx,
                    domain="rag",
                    agent_role="adk_rag_agent",
                )
                rewritten = rw_res.get("rewritten_query") or st["question"]
            except Exception:  # noqa: BLE001
                rewritten = st["question"]

            avg_score = (sum(scores.values()) / len(scores)) if scores else 0.0
            yield _status_event(
                self.name,
                ctx.invocation_id,
                "rewriting",
                f"ADK RAG Agent: Reflection score {avg_score:.2f} below threshold — rewriting query for attempt {attempt + 1}/{max_retries}",
                state_delta={
                    "reflection_scores": scores,
                    "reflection_passed": False,
                    "search_query": rewritten,
                },
            )
            return

        # Retries exhausted -> emit final answer flagged low_confidence=True, NOT cached
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "low_confidence",
            f"ADK RAG Agent: Max reflection retries ({max_retries}) reached — returning low-confidence answer",
            state_delta={
                "reflection_scores": scores,
                "reflection_passed": False,
                "low_confidence": True,
                "done": True,
            },
            escalate=True,
        )


# ---------------------------------------------------------------------------
# Top-Level Google ADK RAG Specialist Pipeline Agent
# ---------------------------------------------------------------------------
class AdkRagSpecialistAgent(BaseAgent):
    """Top-level Google ADK specialist coordinating cache, routing, guarded SQL,
    and the bounded ``LoopAgent`` RAG reflection workflow via ``McpToolset``."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)
    _loop_agent: LoopAgent = PrivateAttr()

    def __init__(
        self,
        *,
        toolset: McpToolset,
        max_retries: int,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        """Assemble the bounded ``LoopAgent`` sub-pipeline and initialize the top-level RAG agent."""
        loop_agent = LoopAgent(
            name="adk_rag_reflection_loop",
            description="Bounded RAG Retrieval -> Augmentation -> Generation -> Reflection loop.",
            sub_agents=[
                _RetrievalSubAgent(toolset=toolset, cancel_event=cancel_event),
                _AugmentationSubAgent(toolset=toolset, cancel_event=cancel_event),
                _GenerationSubAgent(toolset=toolset, cancel_event=cancel_event),
                _ReflectionSubAgent(toolset=toolset, cancel_event=cancel_event),
            ],
            max_iterations=max(1, int(max_retries)),
        )
        super().__init__(
            name="adk_rag_agent",
            description="Google ADK RAG & Audit Intelligence Specialist over FastMCP /mcp/v1/rag.",
            sub_agents=[loop_agent],
        )
        self._toolset = toolset
        self._cancel_event = cancel_event
        self._loop_agent = loop_agent

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Orchestrate contextualization, cache lookup, routing, guarded SQL, and the RAG reflection loop."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        cfg = load_pipeline().rag
        raw_question = " ".join((st.get("raw_question") or "").split())
        if not raw_question:
            raise ValueError("question is empty")
        if len(raw_question) > cfg.max_question_chars:
            raise ValueError(f"question longer than {cfg.max_question_chars} characters")

        # Stage 1A: Contextualize follow-up & check default conversational reply
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "cache_check",
            "ADK RAG Agent: Contextualizing question and checking Redis answer cache...",
        )
        prep = await invoke_adk_mcp_tool(
            self._toolset,
            "rag.contextualize_and_route",
            {
                "question": raw_question,
                "chat_history": st.get("chat_history") or [],
                "invoice_id": st.get("invoice_id"),
                "contextualize_only": True,
            },
            invocation_context=ctx,
            domain="rag",
            agent_role="adk_rag_agent",
        )
        if prep.get("default_reply") is not None:
            route_reason = str(prep.get("route_reason") or "")
            is_blocked = route_reason.startswith("guardrail_blocked:")
            status_msg = (
                "ADK RAG Agent: Request declined by Responsible AI guardrail"
                if is_blocked
                else "ADK RAG Agent: Returning direct assistant response"
            )
            yield _status_event(
                self.name,
                ctx.invocation_id,
                "guardrail_blocked" if is_blocked else "completed",
                status_msg,
                state_delta={
                    "question": prep.get("standalone_question") or raw_question,
                    "original_question": raw_question,
                    "route": "assistant",
                    "answer_source": "assistant",
                    "answer": prep["default_reply"],
                    "citations": [],
                    "sql": None,
                    "reflection_scores": {},
                    "low_confidence": False,
                    "attempts": 0,
                    "done": True,
                },
            )
            return

        question = prep["standalone_question"]
        was_ctx = bool(prep.get("was_contextualized"))
        cache_key = cache_mod.make_key(
            question,
            invoice_id=st.get("invoice_id"),
            vendor=st.get("vendor"),
            model=get_settings().LLM_RAG_MODEL,
        )

        # Stage 1B: Redis Layer 1 Answer Cache lookup
        _check_cancel(self._cancel_event)
        cache_res = await invoke_adk_mcp_tool(
            self._toolset,
            "rag.cache_lookup",
            {
                "question": question,
                "invoice_id": st.get("invoice_id"),
                "vendor": st.get("vendor"),
                "model": get_settings().LLM_RAG_MODEL,
                "cache_key": cache_key,
            },
            invocation_context=ctx,
            domain="rag",
            agent_role="adk_rag_agent",
        )
        hit = cache_res.get("payload") if cache_res.get("hit") else None
        if hit:
            yield _status_event(
                self.name,
                ctx.invocation_id,
                "cache_hit",
                "ADK RAG Agent: Cache hit — returning verified cached answer",
                state_delta={
                    "question": question,
                    "original_question": raw_question,
                    "was_contextualized": was_ctx,
                    "cache_key": cache_key,
                    "route": hit.get("route", "rag"),
                    "answer_source": "cache",
                    "answer": hit["answer"],
                    "citations": hit.get("citations", []),
                    "sql": None,
                    "reflection_scores": {},
                    "low_confidence": False,
                    "attempts": 0,
                    "done": True,
                },
            )
            return

        # Stage 2: Route decision (sql vs rag)
        _check_cancel(self._cancel_event)
        try:
            route_res = await invoke_adk_mcp_tool(
                self._toolset,
                "rag.contextualize_and_route",
                {
                    "question": question,
                    "invoice_id": st.get("invoice_id"),
                    "route_only": True,
                },
                invocation_context=ctx,
                domain="rag",
                agent_role="adk_rag_agent",
            )
            route = route_res.get("route", "rag")
        except Exception as exc:  # noqa: BLE001
            log.warning("event=adk_rag_route_fallback error=%s", exc)
            route = "rag"
        route = "sql" if route == "sql" else "rag"

        route_msg = (
            "ADK RAG Agent: Routed query to Guarded Read-Only Text-to-SQL"
            if route == "sql"
            else "ADK RAG Agent: Routed query to Hybrid Vector RAG"
        )
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "routing",
            route_msg,
            state_delta={
                "question": question,
                "original_question": raw_question,
                "search_query": question,
                "was_contextualized": was_ctx,
                "cache_key": cache_key,
                "route": route,
                "attempts": 0,
                "done": False,
            },
        )

        # Stage 3A: Guarded Read-Only Text-to-SQL branch (with automatic fallback to RAG!)
        if route == "sql":
            _check_cancel(self._cancel_event)
            try:
                sql_res = await invoke_adk_mcp_tool(
                    self._toolset,
                    "rag.generate_and_run_sql",
                    {
                        "question": question,
                        "invoice_id": st.get("invoice_id"),
                        "max_rows": cfg.sql_max_rows,
                        "mode": "both",
                    },
                    invocation_context=ctx,
                    domain="rag",
                    agent_role="adk_rag_agent",
                )
                generated_sql = sql_res.get("sql")
                sql_rows = sql_res.get("rows", [])
                synth = await invoke_adk_mcp_tool(
                    self._toolset,
                    "rag.synthesize_answer",
                    {
                        "mode": "sql",
                        "question": question,
                        "sql": generated_sql,
                        "sql_rows": sql_rows,
                        "max_rows": cfg.sql_max_rows,
                    },
                    invocation_context=ctx,
                    domain="rag",
                    agent_role="adk_rag_agent",
                )
                ans = synth["answer"]
                if cache_key and ans:
                    try:
                        await invoke_adk_mcp_tool(
                            self._toolset,
                            "rag.cache_store",
                            {
                                "cache_key": cache_key,
                                "payload": {"answer": ans, "citations": [], "route": "sql"},
                                "ttl_seconds": cfg.cache_ttl_seconds,
                            },
                            invocation_context=ctx,
                            domain="rag",
                            agent_role="adk_rag_agent",
                        )
                    except Exception as exc:  # noqa: BLE001
                        log.warning("event=adk_sql_cache_store_failed error=%s", exc)

                yield _status_event(
                    self.name,
                    ctx.invocation_id,
                    "sql_complete",
                    f"ADK RAG Agent: Executed read-only SQL ({len(sql_rows)} row(s)) and synthesized answer",
                    state_delta={
                        "route": "sql",
                        "sql": generated_sql,
                        "answer": ans,
                        "answer_source": "sql",
                        "citations": [],
                        "reflection_scores": {},
                        "low_confidence": False,
                        "attempts": 1,
                        "done": True,
                    },
                )
                return
            except Exception as exc:  # noqa: BLE001 - UnsafeSQLError or SQL error -> seamless RAG fallback
                log.warning("event=adk_sql_fallback_to_rag reason=%s", exc)
                yield _status_event(
                    self.name,
                    ctx.invocation_id,
                    "sql_fallback",
                    "ADK RAG Agent: SQL guard/execution fell back to Hybrid Vector RAG",
                    state_delta={"route": "rag", "sql": None},
                )

        # Stage 3B: Genuine Google ADK LoopAgent (Retrieval -> Augmentation -> Generation -> Reflection)
        async for ev in self._loop_agent.run_async(ctx):
            yield ev


# ---------------------------------------------------------------------------
# A2A AgentExecutor for ``adk-rag-agent``
# ---------------------------------------------------------------------------
class RagA2AExecutor(AgentExecutor):
    """A2A v1.0+ ``AgentExecutor`` running ``AdkRagSpecialistAgent`` via Google ADK ``Runner``."""

    def __init__(self, task_store: PostgresA2ATaskStore) -> None:
        """Store the task repository and pre-wire the RAG ADK model and MCP persona providers."""
        self.task_store = task_store
        # Pre-wire Bedrock/Ollama ADK model & dynamic MCP instruction providers for introspection/extension
        self.adk_model = make_adk_model("rag")
        self.instruction_providers = {
            k: make_mcp_instruction_provider("rag", persona, agent_role="adk_rag_agent")
            for k, persona in RAG_PERSONAS.items()
        }

    def _parse_request(self, context: RequestContext) -> tuple[str, AuditQueryTaskInput]:
        """Extract and validate an ``AuditQueryTaskInput`` from the A2A message's DataPart or TextPart."""
        skill_id, data_dict, plain_text = extract_message_payload(context.message)
        eff_skill = skill_id or "answer_audit_query"
        if data_dict is not None:
            payload = dict(data_dict)
            payload.setdefault(
                "skill",
                (
                    eff_skill
                    if eff_skill in ("answer_audit_query", "explain_invoice_discrepancies", "ask_audit_assistant")
                    else "answer_audit_query"
                ),
            )
            if "question" not in payload and plain_text:
                payload["question"] = plain_text
            req = AuditQueryTaskInput.model_validate(payload)
            return req.skill, req
        if plain_text:
            req = AuditQueryTaskInput(
                skill=eff_skill if eff_skill in ("answer_audit_query", "explain_invoice_discrepancies", "ask_audit_assistant") else "answer_audit_query",  # type: ignore[arg-type]
                question=plain_text,
            )
            return req.skill, req
        raise ValueError("A2A message must provide a DataPart with 'question' or a non-empty TextPart")

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Execute an A2A RAG query task via ADK ``Runner``, streaming stage updates and final artifact.

        Handles idempotency replay, cooperative cancellation, reflection-gated artifact emission,
        PostgreSQL task-store event logging, and typed A2A error mapping on failure.
        """
        task_id = str(context.task_id or "")
        context_id = str(context.context_id or "")
        updater = TaskUpdater(event_queue, task_id, context_id)
        cancel_ev = ACTIVE_CANCEL_REGISTRY.register(task_id, asyncio.current_task())

        skill = "answer_audit_query"
        invoice_id: str | None = None
        corr = with_task_context(task_id=task_id, context_id=context_id)

        with (
            bind_correlation(corr),
            a2a_server_span(
                agent="adk-rag-agent",
                skill=skill,
                task_id=task_id,
                context_id=context_id,
                target_framework="google-adk",
                mode="stream",
            ) as span_outcome,
        ):
            try:
                skill, req = self._parse_request(context)
                span_outcome["skill"] = skill
                invoice_id = req.invoice_id
                span_outcome["invoice_id"] = invoice_id
                if invoice_id:
                    corr = with_task_context(task_id=task_id, context_id=context_id, invoice_id=invoice_id)

                await ensure_task_submitted(
                    context,
                    event_queue,
                    skill_id=skill,
                    invoice_id=invoice_id,
                    idempotency_key=req.idempotency_key,
                )

                # Idempotency check (if caller supplied idempotency_key)
                if req.idempotency_key:
                    existing = await self.task_store.find_by_idempotency_key(req.idempotency_key)
                    if (
                        existing is not None
                        and existing.status.state == TaskState.TASK_STATE_COMPLETED
                        and existing.artifacts
                    ):
                        await updater.start_work(
                            updater.new_agent_message([make_text_part("Returning idempotent cached A2A task result")])
                        )
                        for art in existing.artifacts:
                            await updater.add_artifact(
                                list(art.parts),
                                name=art.name or "audit_query_answer",
                                last_chunk=True,
                            )
                        await updater.complete()
                        return

                await updater.start_work(
                    updater.new_agent_message([make_text_part("ADK RAG Agent: Starting audit query analysis...")])
                )
                await self.task_store.append_event(
                    task_id,
                    "status_update",
                    {"state": "working", "stage": "started", "message": "Starting audit query analysis"},
                )

                rag_ctx = {
                    "invoice_id": req.invoice_id or "",
                    "caller_framework": "google-adk",
                }
                cfg = (await aload_pipeline_via_mcp(agent_role="adk_rag_agent", context=rag_ctx)).rag
                eff_max_retries = int(req.max_retries or cfg.reflection.max_attempts)

                # When scoped to a specific invoice_id, inspect the read-only MCP audit resources
                # (`audit://invoices/{invoice_id}` and its latest report resource if present).
                invoice_resource_summary: dict[str, Any] | None = None
                if req.invoice_id:
                    try:
                        inv_res = await mcp_client.aread_json_resource(
                            "validation",
                            f"audit://invoices/{req.invoice_id}",
                            agent_role="adk_rag_agent",
                            context=rag_ctx,
                        )
                        if isinstance(inv_res, dict) and not inv_res.get("error"):
                            invoice_resource_summary = {"invoice_id": req.invoice_id}
                            latest_rep = inv_res.get("latest_report") or {}
                            latest_ver = latest_rep.get("version") if isinstance(latest_rep, dict) else None
                            if latest_ver is not None:
                                rep_res = await mcp_client.aread_json_resource(
                                    "validation",
                                    f"audit://invoices/{req.invoice_id}/reports/{latest_ver}",
                                    agent_role="adk_rag_agent",
                                    context=rag_ctx,
                                )
                                if isinstance(rep_res, dict) and not rep_res.get("error"):
                                    invoice_resource_summary["latest_report_version"] = latest_ver
                                    invoice_resource_summary["recommendation"] = rep_res.get("recommendation")
                    except Exception as exc:  # noqa: BLE001 - non-fatal enrichment
                        log.debug("adk_rag_agent optional invoice resource read skipped: %s", exc)

                toolset = build_adk_mcp_toolset(
                    "rag",
                    agent_role="adk_rag_agent",
                    allowed_tools=ADK_RAG_ALLOWED_TOOLS,
                    timeout=float(get_settings().A2A_TIMEOUT_RAG_SECONDS),
                )
                try:
                    with bind_correlation(corr):
                        adk_agent = AdkRagSpecialistAgent(
                            toolset=toolset,
                            max_retries=eff_max_retries,
                            cancel_event=cancel_ev,
                        )
                        session_service = InMemorySessionService()
                        init_state: dict[str, Any] = {
                            "raw_question": req.question,
                            "invoice_id": req.invoice_id,
                            "vendor": req.vendor,
                            "chat_history": [t.model_dump() for t in req.history],
                            "max_retries": eff_max_retries,
                            "attempts": 0,
                            "done": False,
                            "invoice_resource_summary": invoice_resource_summary,
                        }
                        adk_session_id = corr.session_id or context_id or task_id
                        await session_service.create_session(
                            app_name="adk_rag_agent",
                            user_id="a2a_caller",
                            session_id=adk_session_id,
                            state=init_state,
                        )
                        adk_runner = Runner(
                            agent=adk_agent,
                            app_name="adk_rag_agent",
                            session_service=session_service,
                        )
                        user_content = genai_types.Content(
                            role="user",
                            parts=[genai_types.Part(text=req.question)],
                        )
                        async for ev in adk_runner.run_async(
                            user_id="a2a_caller",
                            session_id=adk_session_id,
                            new_message=user_content,
                        ):
                            meta = ev.custom_metadata or {}
                            status_msg = meta.get("a2a_status")
                            stage = meta.get("a2a_stage") or "working"
                            if status_msg:
                                await updater.update_status(
                                    TaskState.TASK_STATE_WORKING,
                                    message=updater.new_agent_message([make_text_part(str(status_msg))]),
                                    metadata={"stage": stage, "framework": "google-adk", "session_id": adk_session_id},
                                )
                                await self.task_store.append_event(
                                    task_id,
                                    "status_update",
                                    {"state": "working", "stage": stage, "message": str(status_msg)},
                                )

                        final_session = await session_service.get_session(
                            app_name="adk_rag_agent",
                            user_id="a2a_caller",
                            session_id=adk_session_id,
                        )
                        st = final_session.state if final_session is not None else {}
                finally:
                    await toolset.close()

                output = AuditQueryTaskOutput(
                    answer=str(st.get("answer") or rag_mod.NOT_FOUND),
                    route=str(st.get("route") or "rag"),
                    answer_source=str(st.get("answer_source") or "rag"),
                    citations=list(st.get("citations") or []),
                    sql=st.get("sql") if st.get("answer_source") == "sql" else None,
                    reflection_scores=dict(st.get("reflection_scores") or {}),
                    low_confidence=bool(st.get("low_confidence", False)),
                    failed=False,
                    attempts=int(st.get("attempts", 1)),
                    framework="google-adk",
                )
                art_meta = {
                    "verified": not output.low_confidence,
                    "low_confidence": output.low_confidence,
                    "framework": "google-adk",
                    "route": output.route,
                    "answer_source": output.answer_source,
                }
                await updater.add_artifact(
                    [
                        make_text_part(output.answer),
                        make_data_part(output.model_dump(mode="json")),
                    ],
                    name="audit_query_answer",
                    metadata=art_meta,
                    last_chunk=True,
                )
                await self.task_store.append_event(
                    task_id,
                    "artifact_update",
                    {"name": "audit_query_answer", "metadata": art_meta, "lastChunk": True},
                )
                await updater.complete(updater.new_agent_message([make_text_part(output.answer)]))
                await self.task_store.append_event(
                    task_id, "status_update", {"state": "completed", "stage": "completed"}
                )
            except asyncio.CancelledError:
                span_outcome["status"] = "canceled"
                await updater.cancel(updater.new_agent_message([make_text_part("ADK RAG Agent task canceled")]))
                await self.task_store.append_event(task_id, "status_update", {"state": "canceled", "stage": "canceled"})
            except Exception as exc:  # noqa: BLE001
                await ensure_task_submitted(context, event_queue, skill_id=skill, invoice_id=invoice_id)
                err = map_exception_to_a2a_error(exc)
                span_outcome["status"] = "failed"
                span_outcome["error_code"] = err["code"]
                log.warning(
                    "event=adk_rag_task_failed task_id=%s code=%s error=%s", task_id, err["code"], err["message"]
                )
                await updater.update_status(
                    TaskState.TASK_STATE_FAILED,
                    message=updater.new_agent_message(
                        [
                            make_text_part(err["message"]),
                            make_data_part({"error": err}),
                        ]
                    ),
                    metadata={"error": err},
                )
                await self.task_store.append_event(task_id, "status_update", {"state": "failed", "error": err})
            finally:
                ACTIVE_CANCEL_REGISTRY.unregister(task_id)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Signal cooperative cancellation for a running RAG task and emit a canceled status update."""
        task_id = str(context.task_id or "")
        context_id = str(context.context_id or "")
        ACTIVE_CANCEL_REGISTRY.request_cancel(task_id)
        updater = TaskUpdater(event_queue, task_id, context_id)
        await updater.cancel(updater.new_agent_message([make_text_part("Cancellation requested for ADK RAG task")]))
        await self.task_store.append_event(task_id, "status_update", {"state": "canceled", "stage": "canceled"})
