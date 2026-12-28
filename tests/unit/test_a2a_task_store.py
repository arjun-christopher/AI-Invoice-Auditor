"""Unit tests for Durable PostgreSQL A2A Task Store, Event Log, Push Config Store,
Idempotency Keys, TTL Pruning, and Cooperative Cancellation Registry
(see docs/features/a2a_protocol.md).

Grouped log output: tests/unit/test_a2a_task_store.log
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from a2a.server.context import ServerCallContext
from a2a.types import ListTasksRequest, Task, TaskPushNotificationConfig, TaskState, TaskStatus

from a2a_servers.common import task_store as ts_mod
from a2a_servers.common.task_store import (
    ActiveTaskCancelRegistry,
    PostgresA2APushConfigStore,
    PostgresA2ATaskStore,
    ensure_a2a_tables,
)
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_a2a_task_store")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture A2A task store test logs into the module log file."""
    with capture_logs_to(__file__, logger_names=("test_a2a_task_store", "a2a.task_store")) as path:
        log.info("=== START: A2A Task Store, Events, Idempotency, Push & TTL Unit Tests ===")
        yield path
        log.info("=== END: A2A Task Store, Events, Idempotency, Push & TTL Unit Tests ===")


def _make_task(task_id: str, context_id: str, state: int) -> Task:
    """Build a minimal A2A `Task` protobuf object with the given ID, context, and state."""
    return Task(id=task_id, context_id=context_id, status=TaskStatus(state=state))


# ------------------------------------------------------------------ 1. CRUD & List filtering
def test_task_store_crud_listing_and_idempotency():
    """Verify in-memory `PostgresA2ATaskStore` CRUD, filtering, pagination, and idempotency.

    Saves three tasks across contexts and states, checks `get`, `find_by_idempotency_key`,
    `list` filtering by `context_id` and `status`, two-page token pagination, and `delete`.
    """
    log.info("--- [1/4] PostgresA2ATaskStore CRUD, context/status list filters, pagination & idempotency ---")

    async def _run():
        store = PostgresA2ATaskStore("adk-validation-agent", force_memory=True)
        ctx1 = ServerCallContext(state={"skill_id": "validate_invoice", "invoice_id": "inv-1", "idempotency_key": "idem-abc"})
        ctx2 = ServerCallContext(state={"skill_id": "validate_invoice", "invoice_id": "inv-2"})

        t1 = _make_task("task-1", "ctx-A", TaskState.TASK_STATE_WORKING)
        t2 = _make_task("task-2", "ctx-A", TaskState.TASK_STATE_COMPLETED)
        t3 = _make_task("task-3", "ctx-B", TaskState.TASK_STATE_INPUT_REQUIRED)

        await store.save(t1, ctx1)
        await store.save(t2, ctx2)
        await store.save(t3, ctx2)

        got1 = await store.get("task-1", ctx1)
        assert got1 is not None and got1.id == "task-1" and got1.status.state == TaskState.TASK_STATE_WORKING

        # Idempotency lookup hits exact task
        found = await store.find_by_idempotency_key("idem-abc")
        assert found is not None and found.id == "task-1"
        assert await store.find_by_idempotency_key("nonexistent") is None

        # Filter by context_id & status & page_size
        by_ctx = await store.list(ListTasksRequest(context_id="ctx-A"), ctx1)
        assert by_ctx.total_size == 2 and {t.id for t in by_ctx.tasks} == {"task-1", "task-2"}

        by_state = await store.list(ListTasksRequest(status=TaskState.TASK_STATE_INPUT_REQUIRED), ctx1)
        assert by_state.total_size == 1 and by_state.tasks[0].id == "task-3"

        page1 = await store.list(ListTasksRequest(page_size=2), ctx1)
        assert len(page1.tasks) == 2 and page1.next_page_token == "2"
        page2 = await store.list(ListTasksRequest(page_size=2, page_token=page1.next_page_token), ctx1)
        assert len(page2.tasks) == 1 and page2.next_page_token == ""

        # Delete removes task cleanly
        await store.delete("task-1", ctx1)
        assert await store.get("task-1", ctx1) is None

    asyncio.run(_run())
    log.info("PASS [1/4]: TaskStore CRUD, listing, pagination, and idempotency verified")


# ------------------------------------------------------------------ 2. Event sequencing & TTL pruning
def test_task_events_replay_and_ttl_pruning():
    """Verify ordered task event replay via `after_seq` and terminal-only TTL pruning.

    Appends three events to a completed task, asserts strictly increasing sequence IDs and
    filtered replay from `after_seq`, then advances the clock by 10 days to verify only
    terminal tasks are pruned while working tasks remain stored.
    """
    log.info("--- [2/4] Ordered event append/replay (after_seq) and TTL expiration pruning ---")

    async def _run():
        store = PostgresA2ATaskStore("adk-rag-agent", force_memory=True)
        ctx = ServerCallContext(state={})
        t_done = _make_task("task-done", "ctx-1", TaskState.TASK_STATE_COMPLETED)
        t_live = _make_task("task-live", "ctx-1", TaskState.TASK_STATE_WORKING)
        await store.save(t_done, ctx)
        await store.save(t_live, ctx)

        s1 = await store.append_event("task-done", "status_update", {"stage": "cache_check"})
        s2 = await store.append_event("task-done", "status_update", {"stage": "retrieving"})
        s3 = await store.append_event("task-done", "artifact_update", {"name": "audit_query_answer"})
        assert s1 < s2 < s3

        all_evs = await store.list_events("task-done", after_seq=0)
        assert [e["seq"] for e in all_evs] == [s1, s2, s3]

        replay_evs = await store.list_events("task-done", after_seq=s1)
        assert [e["seq"] for e in replay_evs] == [s2, s3]

        # Not expired yet
        assert await store.prune_expired_tasks(now=datetime.now(UTC)) == 0
        # 10 days later -> terminal task pruned, active working task retained!
        future = datetime.now(UTC) + timedelta(days=10)
        pruned = await store.prune_expired_tasks(now=future)
        assert pruned == 1
        assert await store.get("task-done", ctx) is None
        assert await store.get("task-live", ctx) is not None

    asyncio.run(_run())
    log.info("PASS [2/4]: Event replay sequencing and terminal-only TTL pruning verified")


# ------------------------------------------------------------------ 3. Push Config Store & Cancel Registry
def test_push_config_store_and_active_cancel_registry():
    """Verify `PostgresA2APushConfigStore` CRUD and `ActiveTaskCancelRegistry` cancellation.

    Tests saving, reading, dispatching, and deleting a task push config in memory, then
    registers an active asyncio worker task and confirms `request_cancel` sets the cancel
    flag and cancels the coroutine with `asyncio.CancelledError`.
    """
    log.info("--- [3/4] PostgresA2APushConfigStore lifecycle & ActiveTaskCancelRegistry cooperative cancel ---")

    async def _run():
        pstore = PostgresA2APushConfigStore(force_memory=True)
        ctx = ServerCallContext(state={})
        cfg = TaskPushNotificationConfig(id="cfg-1", task_id="task-1", url="https://hooks.example.com/a2a", token="top-secret-tok")
        saved = await pstore.set_info("task-1", cfg, ctx)
        assert saved.id == "cfg-1" and saved.task_id == "task-1"

        got = await pstore.get_info("task-1", ctx)
        assert len(got) == 1 and got[0].url == "https://hooks.example.com/a2a"
        dispatch = await pstore.get_info_for_dispatch("task-1")
        assert len(dispatch) == 1

        await pstore.delete_info("task-1", ctx, config_id="cfg-1")
        assert await pstore.get_info("task-1", ctx) == []

        # Cooperative cancellation registry
        reg = ActiveTaskCancelRegistry()
        canceled_seen = asyncio.Event()

        async def _worker():
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                canceled_seen.set()
                raise

        worker_task = asyncio.create_task(_worker())
        await asyncio.sleep(0)
        flag = reg.register("t-cancel", worker_task)
        assert not reg.is_canceled("t-cancel")
        assert reg.request_cancel("t-cancel") is True
        assert flag.is_set() and reg.is_canceled("t-cancel")
        with pytest.raises(asyncio.CancelledError):
            await worker_task
        assert canceled_seen.is_set()
        reg.unregister("t-cancel")

    asyncio.run(_run())
    log.info("PASS [3/4]: Push config CRUD and cooperative cancellation verified")


# ------------------------------------------------------------------ 4. Postgres SQL DDL & DML path
def test_postgres_ddl_and_dml_queries_with_stub_pool(monkeypatch: pytest.MonkeyPatch):
    """Verify PostgreSQL DDL/DML SQL statements via a stub pool and push store contracts.

    Monkeypatches `get_checkpointer_pool` with a stub connection recording executed SQL,
    asserts `ensure_a2a_tables` creates all five `agent.a2a_*` tables and idempotency index,
    runs task save/get/event/prune queries, and checks in-memory subscription and delivery
    store behavior including token redaction.
    """
    log.info("--- [4/4] Verify exact PostgreSQL DDL (agent.a2a_*) & SQL DML queries via stubbed psycopg pool ---")
    executed: list[tuple[str, Any]] = []
    stored_rows: dict[str, dict[str, Any]] = {}

    class StubCursor:
        def __init__(self, row=None, rows=None, rowcount=1):
            self._row = row
            self._rows = rows or []
            self.rowcount = rowcount

        def fetchone(self):
            return self._row

        def fetchall(self):
            return self._rows

    class StubConn:
        def execute(self, sql: str, params: Any = None):
            norm = " ".join(sql.split())
            executed.append((norm, params))
            if norm.startswith("INSERT INTO agent.a2a_tasks"):
                tid = params[0]
                stored_rows[tid] = {"task_json": json.loads(params[8]), "idempotency_key": params[7]}
                return StubCursor()
            if norm.startswith("SELECT task_json FROM agent.a2a_tasks WHERE task_id"):
                row = stored_rows.get(params[0])
                return StubCursor(row={"task_json": row["task_json"]} if row else None)
            if norm.startswith("SELECT 1 FROM agent.a2a_tasks"):
                return StubCursor(row={"?column?": 1} if params[0] in stored_rows else None)
            if norm.startswith("INSERT INTO agent.a2a_task_events"):
                return StubCursor(row={"seq": 7})
            if norm.startswith("SELECT to_regclass"):
                return StubCursor(row={
                    "t1": "agent.a2a_tasks",
                    "t2": "agent.a2a_task_events",
                    "t3": "agent.a2a_push_configs",
                    "t4": "agent.a2a_push_subscriptions",
                    "t5": "agent.a2a_push_deliveries",
                })
            if norm.startswith("DELETE FROM agent.a2a_tasks WHERE expires_at"):
                return StubCursor(rowcount=2)
            return StubCursor()

    class StubPool:
        @contextmanager
        def connection(self, timeout=10):
            yield StubConn()

    monkeypatch.setattr(ts_mod.pool, "get_checkpointer_pool", lambda: StubPool())

    assert ensure_a2a_tables() is True
    assert ts_mod.check_a2a_tables_ready() is True
    ddl_sql = "\n".join(sql for sql, _ in executed)
    assert "CREATE TABLE IF NOT EXISTS agent.a2a_tasks" in ddl_sql
    assert "CREATE TABLE IF NOT EXISTS agent.a2a_task_events" in ddl_sql
    assert "CREATE TABLE IF NOT EXISTS agent.a2a_push_configs" in ddl_sql
    assert "CREATE TABLE IF NOT EXISTS agent.a2a_push_subscriptions" in ddl_sql
    assert "CREATE TABLE IF NOT EXISTS agent.a2a_push_deliveries" in ddl_sql
    assert "uq_a2a_tasks_idempotency" in ddl_sql

    async def _run():
        store = PostgresA2ATaskStore("adk-validation-agent")
        ctx = ServerCallContext(state={"skill_id": "validate_invoice", "idempotency_key": "k-pg"})
        await store.save(_make_task("pg-1", "ctx-pg", TaskState.TASK_STATE_WORKING), ctx)
        got = await store.get("pg-1", ctx)
        assert got is not None and got.id == "pg-1"
        seq = await store.append_event("pg-1", "status_update", {"state": "working"})
        assert seq == 7
        assert await store.prune_expired_tasks() == 2

    asyncio.run(_run())

    # Verify global subscription store & delivery audit log store (in-memory contract)
    sub_store = ts_mod.PostgresA2APushSubscriptionStore(force_memory=True)
    sub = sub_store.create(
        name="ERP Alerts",
        url="https://hooks.example.com/erp",
        events=["invoice.awaiting_review", "invoice.approved"],
        token="secret-tok-1",
    )
    assert sub["has_token"] is True
    assert "secret-tok-1" not in json.dumps(sub)
    assert len(sub_store.matching_targets("invoice.awaiting_review")) == 1
    assert len(sub_store.matching_targets("invoice.duplicate")) == 0
    assert sub_store.delete(sub["subscription_id"]) is True

    dlv_store = ts_mod.PostgresA2APushDeliveryStore(force_memory=True)
    dlv_store.record(
        delivery_id="dlv-1",
        source="invoice_lifecycle",
        event_type="invoice.approved",
        invoice_id="inv-1",
        url="https://hooks.example.com/erp",
        status="delivered",
        http_status=200,
        attempts=1,
    )
    recent = dlv_store.list_recent(invoice_id="inv-1")
    assert len(recent) == 1 and recent[0]["status"] == "delivered"
    log.info("PASS [4/4]: PostgreSQL DDL, upsert, select, event insert, push subscription/delivery stores & pruning verified")
