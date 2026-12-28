"""LangGraph Orchestrator A2A ``AgentExecutor`` (``lg-invoice-auditor`` at ``/a2a/v1/orchestrator``).

Bridges A2A Task lifecycles to our existing durable LangGraph ``workflows/runner.py``:
  * ``audit_invoice``        -> ``runner.ingest_file(confined_path)``; maps LangGraph ``interrupt()``
                                (``awaiting_review=True``) cleanly to A2A ``TASK_STATE_INPUT_REQUIRED``!
  * ``submit_hitl_decision`` -> ``runner.submit_decision(invoice_id, decision)`` (also works as a
                                follow-up ``message/send`` on the paused ``taskId`` with a HumanDecision
                                DataPart!); loops back to ``input-required`` on ``manual_review`` or
                                transitions to ``completed`` after finalization + Qdrant indexing!
  * ``revalidate_invoice``   -> ``runner.revalidate(...)``; transitions to ``input-required`` or ``failed``.
  * ``ask_audit_assistant``  -> ``runner.ask(...)`` (delegating over A2A to ``adk-rag-agent``,
                                proving multi-hop LangGraph -> Google ADK A2A orchestration!).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import Task, TaskState

from core_agents.domain import HumanDecision
from a2a_servers.common.errors import map_exception_to_a2a_error
from a2a_servers.common.schemas import (
    AuditInvoiceTaskInput,
    AuditQueryTaskInput,
    AuditQueryTaskOutput,
    AuditRunTaskOutput,
    PollEmailTaskInput,
    PollEmailTaskOutput,
    RevalidateTaskInput,
    SubmitDecisionTaskInput,
    extract_message_payload,
    extract_part_data,
    make_data_part,
    make_text_part,
)
from a2a_servers.common.task_store import ACTIVE_CANCEL_REGISTRY, PostgresA2ATaskStore, ensure_task_submitted
from a2a_servers.common.telemetry import a2a_server_span, bind_correlation, with_task_context
from integrations import mcp_client
from workflows import runner

log = logging.getLogger("a2a.langgraph.orchestrator")


def _extract_invoice_id_from_task(task: Task | None) -> str | None:
    """Return the most recent ``invoice_id`` found in task artifacts or status message parts."""
    if task is None:
        return None
    # Inspect artifacts in reverse order so the latest emitted invoice_id wins.
    for art in reversed(list(task.artifacts)):
        for part in art.parts:
            d = extract_part_data(part)
            if isinstance(d, dict) and d.get("invoice_id"):
                return str(d["invoice_id"])
    # Fall back to structured data parts attached to the current status message.
    if task.status and task.status.message:
        for part in task.status.message.parts:
            d = extract_part_data(part)
            if isinstance(d, dict) and d.get("invoice_id"):
                return str(d["invoice_id"])
    return None


class OrchestratorA2AExecutor(AgentExecutor):
    """A2A v1.0+ ``AgentExecutor`` exposing ``workflows/runner.py`` over JSON-RPC + SSE."""

    def __init__(self, task_store: PostgresA2ATaskStore) -> None:
        """Store the PostgreSQL task store used to persist task lifecycle events."""
        self.task_store = task_store

    def _parse_request(
        self, context: RequestContext
    ) -> tuple[
        str,
        AuditInvoiceTaskInput | SubmitDecisionTaskInput | RevalidateTaskInput | AuditQueryTaskInput | PollEmailTaskInput,
    ]:
        """Extract the skill name and validated input model from an A2A RequestContext.

        Handles follow-up HumanDecision messages on paused ``INPUT_REQUIRED`` tasks,
        plain-text audit queries, explicit ``skill`` identifiers, and payload-based
        skill inference. Raises ``ValueError`` when no supported skill can be resolved.
        """
        skill_id, data_dict, plain_text = extract_message_payload(context.message)
        cur_task = context.current_task

        # Follow-up message on a paused input-required HITL task!
        if cur_task is not None and cur_task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
            if isinstance(data_dict, dict):
                inferred_invoice_id = data_dict.get("invoice_id") or _extract_invoice_id_from_task(cur_task)
                if "decision" in data_dict:
                    payload = {
                        "skill": "submit_hitl_decision",
                        "invoice_id": inferred_invoice_id,
                        "decision": data_dict["decision"],
                    }
                    if data_dict.get("idempotency_key"):
                        payload["idempotency_key"] = data_dict["idempotency_key"]
                    return "submit_hitl_decision", SubmitDecisionTaskInput.model_validate(payload)
                if "action" in data_dict and "reviewer" in data_dict:
                    dec_fields = {
                        k: v for k, v in data_dict.items()
                        if k in ("action", "reviewer", "comment", "corrections")
                    }
                    payload = {
                        "skill": "submit_hitl_decision",
                        "invoice_id": inferred_invoice_id,
                        "decision": HumanDecision.model_validate(dec_fields).model_dump(mode="json"),
                    }
                    return "submit_hitl_decision", SubmitDecisionTaskInput.model_validate(payload)

        # Plain-text messages without a JSON DataPart default to audit Q&A.
        if data_dict is None:
            if plain_text:
                return "ask_audit_assistant", AuditQueryTaskInput(
                    skill="ask_audit_assistant",
                    question=plain_text,
                )
            raise ValueError("orchestrator requires a JSON DataPart or non-empty TextPart")

        # Resolve the target skill from metadata, explicit field, or payload keys.
        eff_skill = (skill_id or data_dict.get("skill") or "").strip()
        if not eff_skill:
            if "file_path" in data_dict:
                eff_skill = "audit_invoice"
            elif "decision" in data_dict:
                eff_skill = "submit_hitl_decision"
            elif "requested_by" in data_dict:
                eff_skill = "revalidate_invoice"
            elif "question" in data_dict or plain_text:
                eff_skill = "ask_audit_assistant"
            else:
                raise ValueError("unable to infer orchestrator skill; provide 'skill' in DataPart or message metadata")

        payload = dict(data_dict)
        payload["skill"] = eff_skill

        if eff_skill == "audit_invoice":
            return eff_skill, AuditInvoiceTaskInput.model_validate(payload)
        if eff_skill == "submit_hitl_decision":
            return eff_skill, SubmitDecisionTaskInput.model_validate(payload)
        if eff_skill == "revalidate_invoice":
            return eff_skill, RevalidateTaskInput.model_validate(payload)
        if eff_skill == "poll_email_inboxes":
            return eff_skill, PollEmailTaskInput.model_validate(payload)
        if eff_skill in ("ask_audit_assistant", "answer_audit_query", "explain_invoice_discrepancies"):
            payload["skill"] = "ask_audit_assistant"
            if "question" not in payload and plain_text:
                payload["question"] = plain_text
            return "ask_audit_assistant", AuditQueryTaskInput.model_validate(payload)
        raise ValueError(f"unsupported skill {eff_skill!r} on lg-invoice-auditor")

    async def _emit_run_result(
        self,
        *,
        updater: TaskUpdater,
        task_id: str,
        skill: str,
        raw_result: dict[str, Any],
        span_outcome: dict[str, Any],
    ) -> None:
        """Translate a runner result dict into A2A artifacts, status transitions, and task-store events.

        Maps ``awaiting_review`` to ``INPUT_REQUIRED``, ``validation_error``/``failed`` to
        ``TASK_STATE_FAILED``, and all other outcomes to ``completed``.
        """
        out = AuditRunTaskOutput(
            invoice_id=raw_result.get("invoice_id"),
            thread_id=str(raw_result.get("thread_id") or ""),
            status=raw_result.get("status"),
            awaiting_review=bool(raw_result.get("awaiting_review")),
            review=raw_result.get("review"),
            final_decision=raw_result.get("final_decision"),
            index_status=raw_result.get("index_status"),
            errors=list(raw_result.get("errors") or []),
            framework="langgraph",
        )
        out_dict = out.model_dump(mode="json")

        # Branch 1: Graph interrupted for human review -> pause A2A task as INPUT_REQUIRED.
        if out.awaiting_review:
            span_outcome["status"] = "input_required"
            art_meta = {
                "framework": "langgraph",
                "skill": skill,
                "invoice_id": out.invoice_id or "",
                "awaiting_review": True,
            }
            await updater.add_artifact(
                [make_data_part(out_dict)],
                name="invoice_review_request",
                metadata=art_meta,
                last_chunk=True,
            )
            await self.task_store.append_event(
                task_id, "artifact_update", {"name": "invoice_review_request", "metadata": art_meta}
            )
            rec = (out.review or {}).get("system_recommendation", "review")
            cycle = (out.review or {}).get("review_cycle", 0)
            msg_text = (
                f"Invoice {out.invoice_id} awaiting human auditor decision "
                f"(recommendation={rec}, review_cycle={cycle}). "
                "Send a follow-up message on this taskId with a HumanDecision DataPart."
            )
            await updater.requires_input(
                updater.new_agent_message([
                    make_text_part(msg_text),
                    make_data_part({
                        "invoice_id": out.invoice_id,
                        "thread_id": out.thread_id,
                        "review": out.review,
                    }),
                ])
            )
            await self.task_store.append_event(
                task_id,
                "status_update",
                {"state": "input_required", "invoice_id": out.invoice_id, "review_cycle": cycle},
            )
            return

        # Branch 2: Workflow terminated with a validation or execution failure -> mark task failed.
        if out.status in ("validation_error", "failed"):
            span_outcome["status"] = "failed"
            span_outcome["error_code"] = "VALIDATION_ERROR" if out.status == "validation_error" else "AUDIT_FAILED"
            err_msg = (out.errors[-1].get("message") if out.errors else None) or f"Audit ended with status={out.status}"
            await updater.add_artifact(
                [make_data_part(out_dict)],
                name="audit_run_result",
                metadata={"framework": "langgraph", "skill": skill, "status": out.status},
                last_chunk=True,
            )
            await updater.update_status(
                TaskState.TASK_STATE_FAILED,
                message=updater.new_agent_message([
                    make_text_part(str(err_msg)),
                    make_data_part(out_dict),
                ]),
                metadata={"status": out.status},
            )
            await self.task_store.append_event(
                task_id, "status_update", {"state": "failed", "status": out.status, "message": str(err_msg)}
            )
            return

        # Branch 3: Workflow completed cleanly -> attach final artifact and complete task.
        art_meta = {
            "framework": "langgraph",
            "skill": skill,
            "invoice_id": out.invoice_id or "",
            "status": out.status or "completed",
        }
        await updater.add_artifact(
            [make_data_part(out_dict)],
            name="audit_run_result",
            metadata=art_meta,
            last_chunk=True,
        )
        await self.task_store.append_event(
            task_id, "artifact_update", {"name": "audit_run_result", "metadata": art_meta}
        )
        done_text = (
            f"Invoice {out.invoice_id} completed: status={out.status}, "
            f"final_decision={out.final_decision or '-'}, index_status={out.index_status or '-'}"
        )
        await updater.complete(updater.new_agent_message([make_text_part(done_text)]))
        await self.task_store.append_event(
            task_id, "status_update", {"state": "completed", "status": out.status}
        )

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Run one A2A orchestrator task by dispatching to ``workflows.runner`` or FastMCP.

        Registers the active asyncio task for cancellation, binds correlation and OTel
        server telemetry, executes the resolved skill in a worker thread, and publishes
        A2A status updates, artifacts, and error or cancellation states.
        """
        task_id = str(context.task_id or "")
        context_id = str(context.context_id or "")
        updater = TaskUpdater(event_queue, task_id, context_id)
        ACTIVE_CANCEL_REGISTRY.register(task_id, asyncio.current_task())

        skill = "audit_invoice"
        invoice_id: str | None = None
        corr = with_task_context(task_id=task_id, context_id=context_id)

        with bind_correlation(corr):
            with a2a_server_span(
                agent="lg-invoice-auditor",
                skill=skill,
                task_id=task_id,
                context_id=context_id,
                target_framework="langgraph",
                mode="stream",
            ) as span_outcome:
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

                    await updater.start_work(
                        updater.new_agent_message([make_text_part(f"LangGraph Orchestrator: Executing {skill}...")])
                    )
                    await self.task_store.append_event(
                        task_id, "status_update", {"state": "working", "stage": "started", "skill": skill}
                    )

                    # Dispatch blocking workflow or MCP calls via asyncio.to_thread.
                    if isinstance(req, AuditInvoiceTaskInput):
                        confined = req.resolved_confined_path()
                        await updater.update_status(
                            TaskState.TASK_STATE_WORKING,
                            message=updater.new_agent_message([
                                make_text_part(f"LangGraph Orchestrator: Running ingestion & ADK validation for {confined.name}...")
                            ]),
                            metadata={"stage": "ingesting_and_validating", "framework": "langgraph"},
                        )
                        res = await asyncio.to_thread(runner.ingest_file, confined)
                        await self._emit_run_result(
                            updater=updater,
                            task_id=task_id,
                            skill=skill,
                            raw_result=res,
                            span_outcome=span_outcome,
                        )
                    elif isinstance(req, SubmitDecisionTaskInput):
                        await updater.update_status(
                            TaskState.TASK_STATE_WORKING,
                            message=updater.new_agent_message([
                                make_text_part(
                                    f"LangGraph Orchestrator: Resuming HITL checkpoint for {req.invoice_id} "
                                    f"(action={req.decision.action.value})..."
                                )
                            ]),
                            metadata={"stage": "resuming_hitl", "framework": "langgraph"},
                        )
                        res = await asyncio.to_thread(runner.submit_decision, req.invoice_id, req.decision)
                        await self._emit_run_result(
                            updater=updater,
                            task_id=task_id,
                            skill=skill,
                            raw_result=res,
                            span_outcome=span_outcome,
                        )
                    elif isinstance(req, RevalidateTaskInput):
                        await updater.update_status(
                            TaskState.TASK_STATE_WORKING,
                            message=updater.new_agent_message([
                                make_text_part(f"LangGraph Orchestrator: Starting fresh revalidation for {req.invoice_id}...")
                            ]),
                            metadata={"stage": "revalidating", "framework": "langgraph"},
                        )
                        res = await asyncio.to_thread(
                            runner.revalidate,
                            req.invoice_id,
                            requested_by=req.requested_by,
                            reason=req.reason,
                        )
                        await self._emit_run_result(
                            updater=updater,
                            task_id=task_id,
                            skill=skill,
                            raw_result=res,
                            span_outcome=span_outcome,
                        )
                    elif isinstance(req, PollEmailTaskInput):
                        await updater.update_status(
                            TaskState.TASK_STATE_WORKING,
                            message=updater.new_agent_message([
                                make_text_part(
                                    f"LangGraph Orchestrator: Polling email inbox(es) "
                                    f"(account_id={req.account_id or 'all'}) via FastMCP..."
                                )
                            ]),
                            metadata={"stage": "polling_email_inboxes", "framework": "langgraph"},
                        )
                        mcp_payload: dict[str, Any] = {}
                        if req.account_id:
                            mcp_payload["account_id"] = req.account_id
                        if req.batch_limit is not None:
                            mcp_payload["batch_limit"] = req.batch_limit
                        raw_poll = await asyncio.to_thread(
                            mcp_client.call_tool,
                            "document",
                            "doc.poll_email_inboxes",
                            mcp_payload,
                            agent_role="monitor_agent",
                        )
                        out_p = PollEmailTaskOutput(**raw_poll, framework="langgraph")
                        art_meta = {
                            "framework": "langgraph",
                            "skill": skill,
                            "account_id": out_p.account_id,
                            "saved_files": out_p.saved_files,
                        }
                        await updater.add_artifact(
                            [make_data_part(out_p.model_dump(mode="json"))],
                            name="email_poll_result",
                            metadata=art_meta,
                            last_chunk=True,
                        )
                        await self.task_store.append_event(
                            task_id, "artifact_update", {"name": "email_poll_result", "metadata": art_meta}
                        )
                        done_text = (
                            f"Email poll completed (account={out_p.account_id}): "
                            f"fetched={out_p.fetched}, processed={out_p.processed}, "
                            f"saved_files={out_p.saved_files}, duplicates={out_p.duplicates}, "
                            f"discarded={out_p.discarded}"
                        )
                        await updater.complete(updater.new_agent_message([make_text_part(done_text)]))
                        await self.task_store.append_event(
                            task_id, "status_update", {"state": "completed", "saved_files": out_p.saved_files}
                        )
                    else:
                        # ask_audit_assistant -> delegates via runner.ask() (which calls adk-rag-agent over A2A)
                        await updater.update_status(
                            TaskState.TASK_STATE_WORKING,
                            message=updater.new_agent_message([
                                make_text_part("LangGraph Orchestrator: Delegating audit question to ADK RAG Specialist...")
                            ]),
                            metadata={"stage": "delegating_to_adk_rag", "framework": "langgraph"},
                        )
                        history_payload = [t.model_dump() for t in req.history] or None
                        raw_q = await asyncio.to_thread(
                            runner.ask,
                            req.question,
                            invoice_id=req.invoice_id,
                            vendor=req.vendor,
                            history=history_payload,
                        )
                        out_q = AuditQueryTaskOutput(
                            answer=str(raw_q.get("answer") or ""),
                            route=str(raw_q.get("route") or "rag"),
                            answer_source=str(raw_q.get("answer_source") or "rag"),
                            citations=list(raw_q.get("citations") or []),
                            sql=raw_q.get("sql"),
                            reflection_scores=dict(raw_q.get("reflection_scores") or {}),
                            low_confidence=bool(raw_q.get("low_confidence", False)),
                            failed=bool(raw_q.get("failed", False)),
                            attempts=int(raw_q.get("attempts", 1)),
                            framework=str(raw_q.get("framework") or "google-adk"),
                        )
                        art_meta = {
                            "framework": out_q.framework,
                            "orchestrator": "langgraph",
                            "route": out_q.route,
                            "answer_source": out_q.answer_source,
                        }
                        await updater.add_artifact(
                            [
                                make_text_part(out_q.answer),
                                make_data_part(out_q.model_dump(mode="json")),
                            ],
                            name="audit_query_answer",
                            metadata=art_meta,
                            last_chunk=True,
                        )
                        await self.task_store.append_event(
                            task_id, "artifact_update", {"name": "audit_query_answer", "metadata": art_meta}
                        )
                        await updater.complete(updater.new_agent_message([make_text_part(out_q.answer)]))
                        await self.task_store.append_event(
                            task_id, "status_update", {"state": "completed", "stage": "completed"}
                        )
                except asyncio.CancelledError:
                    span_outcome["status"] = "canceled"
                    await updater.cancel(
                        updater.new_agent_message([make_text_part("LangGraph Orchestrator task canceled")])
                    )
                    await self.task_store.append_event(
                        task_id, "status_update", {"state": "canceled", "stage": "canceled"}
                    )
                except Exception as exc:  # noqa: BLE001
                    await ensure_task_submitted(context, event_queue, skill_id=skill, invoice_id=invoice_id)
                    err = map_exception_to_a2a_error(exc)
                    span_outcome["status"] = "failed"
                    span_outcome["error_code"] = err["code"]
                    log.warning(
                        "event=a2a_orchestrator_failed task_id=%s skill=%s code=%s error=%s",
                        task_id, skill, err["code"], err["message"],
                    )
                    await updater.update_status(
                        TaskState.TASK_STATE_FAILED,
                        message=updater.new_agent_message([
                            make_text_part(err["message"]),
                            make_data_part({"error": err}),
                        ]),
                        metadata={"error": err},
                    )
                    await self.task_store.append_event(
                        task_id, "status_update", {"state": "failed", "error": err}
                    )
                finally:
                    ACTIVE_CANCEL_REGISTRY.unregister(task_id)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Signal cooperative cancellation for an in-flight orchestrator task and record the event."""
        task_id = str(context.task_id or "")
        context_id = str(context.context_id or "")
        ACTIVE_CANCEL_REGISTRY.request_cancel(task_id)
        updater = TaskUpdater(event_queue, task_id, context_id)
        await updater.cancel(updater.new_agent_message([make_text_part("Cancellation requested for Orchestrator task")]))
        await self.task_store.append_event(task_id, "status_update", {"state": "canceled", "stage": "canceled"})
