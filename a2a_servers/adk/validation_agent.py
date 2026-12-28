"""Google ADK Specialist 1: ``adk-validation-agent`` (/a2a/v1/validation).

Executes multilingual invoice data validation, HTTP-bounded ERP PO/vendor/SKU
cross-verification, and audit report synthesis using genuine Google ADK runtime:
  * ``SequentialAgent`` + typed ADK ``BaseAgent`` stages inside ``Runner`` + ``InMemorySessionService``
  * ``McpToolset`` over Streamable HTTP -> ``/mcp/v1/validation``
    (``X-Agent-Role: adk_validation_agent``, ``X-Caller-Framework: google-adk``)
  * ``BedrockRouterLiteLLMClient`` / ``make_adk_model("fast")`` (zero Gemini keys)
  * Dynamic MCP personas (``persona://data_validator``, ``persona://business_validator``,
    ``persona://report_summarizer``)

Strict Write Isolation (ADR-001 & Spec Sec 5):
  * Read / validate / build-report ONLY (zero direct ``audit.*`` DB writes —
    ``val.persist_report_and_invalidate`` and ``val.record_human_decision`` are
    blocked both at ADK ``McpToolset`` ``tool_filter`` AND FastMCP ``ROLE_SCOPES``).
  * Strictly calls ``mock-erp:8000`` HTTP via ``mcp-validation`` (zero ``erp.*`` SQL).
  * ``ErpUnavailableError`` transitions the A2A Task directly to ``failed`` with
    typed error code ``ERP_UNAVAILABLE`` so LangGraph routes cleanly to
    ``validation_failed`` (``status=validation_error``) without masking via fallback.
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
from google.adk.agents import BaseAgent, SequentialAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.mcp_tool import McpToolset
from google.genai import types as genai_types
from pydantic import ConfigDict, PrivateAttr

from a2a_servers.adk.mcp_bridge import (
    ADK_VALIDATION_ALLOWED_TOOLS,
    build_adk_mcp_toolset,
    invoke_adk_mcp_tool,
    make_mcp_instruction_provider,
)
from a2a_servers.adk.model_adapter import make_adk_model
from a2a_servers.common.errors import map_exception_to_a2a_error
from a2a_servers.common.schemas import (
    CheckCompletenessTaskInput,
    CheckCompletenessTaskOutput,
    ValidateInvoiceTaskInput,
    ValidateInvoiceTaskOutput,
    VerifyErpMatchTaskInput,
    VerifyErpMatchTaskOutput,
    extract_message_payload,
    make_data_part,
    make_text_part,
)
from a2a_servers.common.task_store import ACTIVE_CANCEL_REGISTRY, PostgresA2ATaskStore, ensure_task_submitted
from a2a_servers.common.telemetry import a2a_server_span, bind_correlation, with_task_context
from config.config import get_settings
from config.rules import aload_pipeline_via_mcp, aload_rules_via_mcp

log = logging.getLogger("a2a.adk.validation")

VALIDATION_PERSONAS: dict[str, str] = {
    "data_validator": "data_validator",
    "business_validator": "business_validator",
    "report_summarizer": "report_summarizer",
}


def _status_event(
    author: str,
    invocation_id: str,
    stage: str,
    message: str,
    *,
    state_delta: dict[str, Any] | None = None,
) -> Event:
    """Build an ADK ``Event`` carrying A2A stage progress metadata and optional session state delta."""
    return Event(
        author=author,
        invocation_id=invocation_id,
        actions=EventActions(state_delta=dict(state_delta or {})),
        custom_metadata={"a2a_stage": stage, "a2a_status": message},
    )


def _check_cancel(cancel_event: asyncio.Event | None) -> None:
    """Raise ``asyncio.CancelledError`` if the caller requested cancellation for this task."""
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("A2A validation task canceled by caller")


# ---------------------------------------------------------------------------
# Google ADK SequentialAgent Stages (Deterministic Financial Validation)
# ---------------------------------------------------------------------------
class _CorrectionsOverlayAgent(BaseAgent):
    """ADK stage 1: overlays immutable human corrections and enriches ERP keys via MCP."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)

    def __init__(self, *, toolset: McpToolset, cancel_event: asyncio.Event | None = None) -> None:
        """Bind the validation ``McpToolset`` and optional cooperative cancellation event."""
        super().__init__(
            name="adk_corrections_overlay_agent",
            description="Applies immutable human feedback corrections and enriches missing ERP keys via mcp-validation.",
        )
        self._toolset = toolset
        self._cancel_event = cancel_event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Invoke ``val.apply_human_corrections`` and store effective invoice fields in session state."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        res = await invoke_adk_mcp_tool(
            self._toolset,
            "val.apply_human_corrections",
            {
                "invoice_id": st["invoice_id"],
                "extracted": st["extracted"],
                "enrich_from_erp": True,
            },
            invocation_context=ctx,
            domain="validation",
            agent_role="adk_validation_agent",
        )
        corrections = res.get("corrections", [])
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "corrections_overlay",
            f"ADK Validation Agent: Applied human corrections overlay ({len(corrections)} correction(s))",
            state_delta={
                "effective": res["effective"],
                "corrections": corrections,
            },
        )


class _DataValidationAgent(BaseAgent):
    """ADK stage 2: executes rules.yaml completeness, arithmetic, and semantic checks via MCP."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)

    def __init__(self, *, toolset: McpToolset, cancel_event: asyncio.Event | None = None) -> None:
        """Bind the validation ``McpToolset`` and optional cooperative cancellation event."""
        super().__init__(
            name="adk_data_validation_agent",
            description="Executes rules.yaml deterministic completeness/arithmetic checks + semantic review via mcp-validation.",
        )
        self._toolset = toolset
        self._cancel_event = cancel_event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Invoke ``val.check_invoice_data`` and write data discrepancies to session state."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        res = await invoke_adk_mcp_tool(
            self._toolset,
            "val.check_invoice_data",
            {
                "effective": st["effective"],
                "ocr_confidence": st.get("ocr_confidence"),
                "english_text": st.get("english_text") or None,
            },
            invocation_context=ctx,
            domain="validation",
            agent_role="adk_validation_agent",
        )
        findings = res.get("discrepancies", [])
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "data_validation",
            f"ADK Validation Agent: Completed rules.yaml data validation ({len(findings)} finding(s))",
            state_delta={"data_discrepancies": findings},
        )


class _BusinessValidationAgent(BaseAgent):
    """ADK stage 3: cross-checks invoice headers and line items against ERP HTTP APIs via MCP."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)

    def __init__(self, *, toolset: McpToolset, cancel_event: asyncio.Event | None = None) -> None:
        """Bind the validation ``McpToolset`` and optional cooperative cancellation event."""
        super().__init__(
            name="adk_business_validation_agent",
            description="Reconciles invoice header/line items strictly via mock-erp HTTP endpoints through mcp-validation.",
        )
        self._toolset = toolset
        self._cancel_event = cancel_event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Invoke ``val.validate_against_erp`` and record business discrepancies and ERP snapshot."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        res = await invoke_adk_mcp_tool(
            self._toolset,
            "val.validate_against_erp",
            {"effective": st["effective"]},
            invocation_context=ctx,
            domain="validation",
            agent_role="adk_validation_agent",
        )
        findings = res.get("discrepancies", [])
        delta: dict[str, Any] = {
            "business_discrepancies": findings,
            "erp_snapshot": res.get("erp_snapshot", {}),
        }
        if res.get("enriched_effective"):
            delta["effective"] = res["enriched_effective"]
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "erp_business_validation",
            f"ADK Validation Agent: Completed ERP PO/vendor/SKU matching ({len(findings)} discrepancy(ies))",
            state_delta=delta,
        )


class _ReportingSynthesisAgent(BaseAgent):
    """ADK stage 4: computes recommendation, summary, and JSON/HTML report artifacts without DB writes."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _toolset: McpToolset = PrivateAttr()
    _cancel_event: asyncio.Event | None = PrivateAttr(default=None)

    def __init__(self, *, toolset: McpToolset, cancel_event: asyncio.Event | None = None) -> None:
        """Bind the validation ``McpToolset`` and optional cooperative cancellation event."""
        super().__init__(
            name="adk_reporting_specialist_agent",
            description="Computes deterministic recommendation, LLM executive summary, and JSON/HTML report artifacts (zero DB writes).",
        )
        self._toolset = toolset
        self._cancel_event = cancel_event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        """Combine data and ERP findings, call ``val.decide_and_build_report``, and save ``report_bundle``."""
        _check_cancel(self._cancel_event)
        st = ctx.session.state
        combined = [*st.get("data_discrepancies", []), *st.get("business_discrepancies", [])]
        args: dict[str, Any] = {
            "invoice_id": st["invoice_id"],
            "review_cycle": int(st.get("review_cycle", 0)),
            "effective": st["effective"],
            "discrepancies": combined,
            "erp_snapshot": st.get("erp_snapshot", {}),
            "extraction_meta": {
                "source_language": st.get("source_language"),
                "extraction_method": st.get("extraction_method"),
                "ocr_confidence": st.get("ocr_confidence"),
                "translation_confidence": st.get("translation_confidence"),
            },
        }
        if st.get("version") is not None:
            args["version"] = int(st["version"])

        built = await invoke_adk_mcp_tool(
            self._toolset,
            "val.decide_and_build_report",
            args,
            invocation_context=ctx,
            domain="validation",
            agent_role="adk_validation_agent",
        )
        yield _status_event(
            self.name,
            ctx.invocation_id,
            "report_synthesis",
            f"ADK Validation Agent: Synthesized report v{built['version']} (recommendation={built['recommendation']})",
            state_delta={
                "discrepancies": combined,
                "report_bundle": built,
            },
        )


def build_adk_validation_pipeline(
    *,
    toolset: McpToolset,
    cancel_event: asyncio.Event | None = None,
) -> SequentialAgent:
    """Build the 4-stage Google ADK ``SequentialAgent`` validation & report synthesis pipeline."""
    return SequentialAgent(
        name="adk_validation_agent",
        description="Google ADK SequentialAgent executing corrections overlay, data validation, ERP matching, and report synthesis.",
        sub_agents=[
            _CorrectionsOverlayAgent(toolset=toolset, cancel_event=cancel_event),
            _DataValidationAgent(toolset=toolset, cancel_event=cancel_event),
            _BusinessValidationAgent(toolset=toolset, cancel_event=cancel_event),
            _ReportingSynthesisAgent(toolset=toolset, cancel_event=cancel_event),
        ],
    )


# ---------------------------------------------------------------------------
# A2A AgentExecutor for ``adk-validation-agent``
# ---------------------------------------------------------------------------
class ValidationA2AExecutor(AgentExecutor):
    """A2A v1.0+ ``AgentExecutor`` running the Google ADK Validation Specialist."""

    def __init__(self, task_store: PostgresA2ATaskStore) -> None:
        """Store the task repository and pre-wire the validation ADK model and MCP persona providers."""
        self.task_store = task_store
        self.adk_model = make_adk_model("fast")
        self.instruction_providers = {
            k: make_mcp_instruction_provider("validation", persona, agent_role="adk_validation_agent")
            for k, persona in VALIDATION_PERSONAS.items()
        }

    def _parse_request(
        self, context: RequestContext
    ) -> tuple[str, ValidateInvoiceTaskInput | CheckCompletenessTaskInput | VerifyErpMatchTaskInput]:
        """Parse the incoming JSON DataPart and validate it against the requested skill input schema."""
        skill_id, data_dict, _ = extract_message_payload(context.message)
        if not isinstance(data_dict, dict):
            raise TypeError("adk-validation-agent requires a JSON DataPart payload")
        eff_skill = (skill_id or data_dict.get("skill") or "validate_invoice").strip()
        payload = dict(data_dict)
        payload["skill"] = eff_skill

        if eff_skill == "check_invoice_completeness":
            return eff_skill, CheckCompletenessTaskInput.model_validate(payload)
        if eff_skill == "verify_erp_match":
            return eff_skill, VerifyErpMatchTaskInput.model_validate(payload)
        if eff_skill == "validate_invoice":
            return eff_skill, ValidateInvoiceTaskInput.model_validate(payload)
        raise ValueError(f"unsupported skill {eff_skill!r} on adk-validation-agent")

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Execute a validation skill via Google ADK ``Runner`` and stream progress and final artifact.

        Supports ``validate_invoice``, ``check_invoice_completeness``, and ``verify_erp_match``,
        enforcing idempotency replay, cooperative cancellation, and typed error status updates.
        """
        task_id = str(context.task_id or "")
        context_id = str(context.context_id or "")
        updater = TaskUpdater(event_queue, task_id, context_id)
        cancel_ev = ACTIVE_CANCEL_REGISTRY.register(task_id, asyncio.current_task())

        skill = "validate_invoice"
        invoice_id: str | None = None
        corr = with_task_context(task_id=task_id, context_id=context_id)

        with (
            bind_correlation(corr),
            a2a_server_span(
                agent="adk-validation-agent",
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
                invoice_id = getattr(req, "invoice_id", None)
                span_outcome["invoice_id"] = invoice_id
                if invoice_id:
                    corr = with_task_context(task_id=task_id, context_id=context_id, invoice_id=invoice_id)

                await ensure_task_submitted(
                    context,
                    event_queue,
                    skill_id=skill,
                    invoice_id=invoice_id,
                    idempotency_key=getattr(req, "idempotency_key", None),
                )

                # Idempotency check on full validate_invoice requests
                idemp_key = getattr(req, "idempotency_key", None)
                if idemp_key:
                    existing = await self.task_store.find_by_idempotency_key(idemp_key)
                    if (
                        existing is not None
                        and existing.status.state == TaskState.TASK_STATE_COMPLETED
                        and existing.artifacts
                    ):
                        await updater.start_work(
                            updater.new_agent_message([make_text_part("Returning idempotent cached validation bundle")])
                        )
                        for art in existing.artifacts:
                            await updater.add_artifact(
                                list(art.parts),
                                name=art.name or "validation_report_bundle",
                                last_chunk=True,
                            )
                        await updater.complete()
                        return

                await updater.start_work(
                    updater.new_agent_message([make_text_part(f"ADK Validation Agent: Starting {skill}...")])
                )
                await self.task_store.append_event(
                    task_id, "status_update", {"state": "working", "stage": "started", "skill": skill}
                )

                toolset = build_adk_mcp_toolset(
                    "validation",
                    agent_role="adk_validation_agent",
                    allowed_tools=ADK_VALIDATION_ALLOWED_TOOLS,
                    timeout=float(get_settings().A2A_TIMEOUT_VALIDATION_SECONDS),
                )
                try:
                    with bind_correlation(corr):
                        # Consume read-only MCP config resources (`audit://config/rules` & `audit://config/pipeline`)
                        # under least-privilege `adk_validation_agent` role (`config:read` scope).
                        mcp_ctx = {
                            "invoice_id": invoice_id or "",
                            "caller_framework": "google-adk",
                        }
                        active_rules = await aload_rules_via_mcp(
                            agent_role="adk_validation_agent",
                            context=mcp_ctx,
                        )
                        active_pipeline = await aload_pipeline_via_mcp(
                            agent_role="adk_validation_agent",
                            context=mcp_ctx,
                        )
                        session_service = InMemorySessionService()

                        if isinstance(req, CheckCompletenessTaskInput):
                            adk_agent: BaseAgent = _DataValidationAgent(toolset=toolset, cancel_event=cancel_ev)
                            init_state: dict[str, Any] = {
                                "effective": req.effective,
                                "ocr_confidence": req.ocr_confidence,
                                "english_text": req.english_text,
                            }
                        elif isinstance(req, VerifyErpMatchTaskInput):
                            adk_agent = _BusinessValidationAgent(toolset=toolset, cancel_event=cancel_ev)
                            init_state = {"effective": req.effective}
                        else:
                            adk_agent = build_adk_validation_pipeline(toolset=toolset, cancel_event=cancel_ev)
                            init_state = {
                                "invoice_id": req.invoice_id,
                                "extracted": req.extracted,
                                "english_text": req.english_text,
                                "ocr_confidence": req.ocr_confidence,
                                "source_language": req.source_language,
                                "translation_confidence": req.translation_confidence,
                                "extraction_method": req.extraction_method,
                                "review_cycle": req.review_cycle,
                                "version": req.version,
                            }
                        init_state["mcp_policy_summary"] = {
                            "accepted_currencies": list(active_rules.accepted_currencies),
                            "max_review_cycles": active_pipeline.review.max_review_cycles,
                        }

                        adk_session_id = corr.session_id or context_id or task_id
                        await session_service.create_session(
                            app_name="adk_validation_agent",
                            user_id="a2a_caller",
                            session_id=adk_session_id,
                            state=init_state,
                        )
                        adk_runner = Runner(
                            agent=adk_agent,
                            app_name="adk_validation_agent",
                            session_service=session_service,
                        )
                        user_content = genai_types.Content(
                            role="user",
                            parts=[genai_types.Part(text=f"Execute {skill} for invoice {invoice_id or 'inline'}")],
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
                            app_name="adk_validation_agent",
                            user_id="a2a_caller",
                            session_id=adk_session_id,
                        )
                        st = final_session.state if final_session is not None else {}
                finally:
                    await toolset.close()

                if isinstance(req, CheckCompletenessTaskInput):
                    out_model: Any = CheckCompletenessTaskOutput(
                        discrepancies=list(st.get("data_discrepancies") or []),
                        framework="google-adk",
                    )
                    art_name = "completeness_check_result"
                    done_msg = f"Completed completeness check ({len(out_model.discrepancies)} finding(s))"
                elif isinstance(req, VerifyErpMatchTaskInput):
                    out_model = VerifyErpMatchTaskOutput(
                        discrepancies=list(st.get("business_discrepancies") or []),
                        erp_snapshot=dict(st.get("erp_snapshot") or {}),
                        enriched_effective=dict(st.get("effective") or req.effective),
                        framework="google-adk",
                    )
                    art_name = "erp_match_result"
                    done_msg = f"Completed ERP verification ({len(out_model.discrepancies)} discrepancy(ies))"
                else:
                    built = dict(st.get("report_bundle") or {})
                    out_model = ValidateInvoiceTaskOutput(
                        invoice_id=req.invoice_id,
                        effective=dict(st.get("effective") or {}),
                        corrections=list(st.get("corrections") or []),
                        data_discrepancies=list(st.get("data_discrepancies") or []),
                        business_discrepancies=list(st.get("business_discrepancies") or []),
                        discrepancies=list(st.get("discrepancies") or []),
                        erp_snapshot=dict(st.get("erp_snapshot") or {}),
                        version=int(built["version"]),
                        recommendation=str(built["recommendation"]),
                        reasons=list(built.get("reasons") or []),
                        summary=str(built.get("summary") or ""),
                        json_path=str(built["json_path"]),
                        html_path=str(built["html_path"]),
                        report=dict(built.get("report") or {}),
                        framework="google-adk",
                    )
                    art_name = "validation_report_bundle"
                    done_msg = (
                        f"Validation complete: report v{out_model.version}, "
                        f"recommendation={out_model.recommendation}"
                    )

                art_meta = {
                    "framework": "google-adk",
                    "skill": skill,
                    "invoice_id": invoice_id or "",
                }
                await updater.add_artifact(
                    [make_data_part(out_model.model_dump(mode="json"))],
                    name=art_name,
                    metadata=art_meta,
                    last_chunk=True,
                )
                await self.task_store.append_event(
                    task_id,
                    "artifact_update",
                    {"name": art_name, "metadata": art_meta, "lastChunk": True},
                )
                await updater.complete(updater.new_agent_message([make_text_part(done_msg)]))
                await self.task_store.append_event(
                    task_id, "status_update", {"state": "completed", "stage": "completed"}
                )
            except asyncio.CancelledError:
                span_outcome["status"] = "canceled"
                await updater.cancel(updater.new_agent_message([make_text_part("ADK Validation Agent task canceled")]))
                await self.task_store.append_event(task_id, "status_update", {"state": "canceled", "stage": "canceled"})
            except Exception as exc:  # noqa: BLE001
                await ensure_task_submitted(context, event_queue, skill_id=skill, invoice_id=invoice_id)
                err = map_exception_to_a2a_error(exc)
                span_outcome["status"] = "failed"
                span_outcome["error_code"] = err["code"]
                log.warning(
                    "event=adk_validation_task_failed task_id=%s invoice_id=%s code=%s error=%s",
                    task_id,
                    invoice_id or "-",
                    err["code"],
                    err["message"],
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
        """Signal cooperative cancellation for a running validation task and log a canceled event."""
        task_id = str(context.task_id or "")
        context_id = str(context.context_id or "")
        ACTIVE_CANCEL_REGISTRY.request_cancel(task_id)
        updater = TaskUpdater(event_queue, task_id, context_id)
        await updater.cancel(
            updater.new_agent_message([make_text_part("Cancellation requested for ADK Validation task")])
        )
        await self.task_store.append_event(task_id, "status_update", {"state": "canceled", "stage": "canceled"})
