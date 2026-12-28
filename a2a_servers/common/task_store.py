"""Durable PostgreSQL A2A Task, Event & Push Config Store (``agent`` schema, native ``psycopg``).

Uses the existing ``integrations/pool.py`` checkpointer pool (``agent_app`` role,
``search_path=agent``) with zero SQLAlchemy dependency. Automatically falls back
to a thread-safe in-memory backend when Postgres pools are not initialized (e.g.
offline unit tests) so every test exercises the exact same contract.

Schema (see docs/features/a2a_protocol.md):
  * ``agent.a2a_tasks``              — durable A2A Task snapshots + idempotency keys + TTL
  * ``agent.a2a_task_events``        — ordered status/artifact event log for ``tasks/resubscribe`` replay
  * ``agent.a2a_push_configs``       — per-task push notification webhook registrations (hashed token only)
  * ``agent.a2a_push_subscriptions`` — global project-wide invoice & A2A webhook subscriptions (hashed token only)
  * ``agent.a2a_push_deliveries``    — push notification delivery audit log (status, HTTP code, attempts)
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from a2a.server.context import ServerCallContext
from a2a.server.tasks.push_notification_config_store import PushNotificationConfigStore
from a2a.server.tasks.task_store import TaskStore
from a2a.types import ListTasksRequest, ListTasksResponse, Task, TaskPushNotificationConfig, TaskState, TaskStatus
from google.protobuf import json_format, struct_pb2, timestamp_pb2

from a2a_servers.common.push import hash_push_token
from a2a_servers.common.telemetry import get_current_correlation
from config.config import get_settings
from integrations import pool

log = logging.getLogger("a2a.task_store")

_TERMINAL_STATES = frozenset({
    TaskState.TASK_STATE_COMPLETED,
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_CANCELED,
    TaskState.TASK_STATE_REJECTED,
})

_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS agent.a2a_tasks (
        task_id           VARCHAR(128) PRIMARY KEY,
        context_id        VARCHAR(128) NOT NULL,
        agent_name        VARCHAR(64)  NOT NULL,
        skill_id          VARCHAR(64),
        state             VARCHAR(32)  NOT NULL,
        caller_framework  VARCHAR(32)  NOT NULL DEFAULT 'unknown',
        invoice_id        VARCHAR(64),
        idempotency_key   VARCHAR(128),
        task_json         JSONB        NOT NULL,
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        expires_at        TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_a2a_tasks_context_id ON agent.a2a_tasks (context_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_a2a_tasks_agent_state ON agent.a2a_tasks (agent_name, state)",
    "CREATE INDEX IF NOT EXISTS idx_a2a_tasks_invoice_id ON agent.a2a_tasks (invoice_id) WHERE invoice_id IS NOT NULL",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_a2a_tasks_idempotency
        ON agent.a2a_tasks (agent_name, idempotency_key) WHERE idempotency_key IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS agent.a2a_task_events (
        seq               BIGSERIAL    PRIMARY KEY,
        task_id           VARCHAR(128) NOT NULL REFERENCES agent.a2a_tasks(task_id) ON DELETE CASCADE,
        event_type        VARCHAR(32)  NOT NULL,
        event_json        JSONB        NOT NULL,
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_a2a_task_events_task_seq ON agent.a2a_task_events (task_id, seq ASC)",
    """
    CREATE TABLE IF NOT EXISTS agent.a2a_push_configs (
        task_id           VARCHAR(128) NOT NULL REFERENCES agent.a2a_tasks(task_id) ON DELETE CASCADE,
        config_id         VARCHAR(128) NOT NULL,
        url               TEXT         NOT NULL,
        token_hash        VARCHAR(128),
        auth_scheme       VARCHAR(32),
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        PRIMARY KEY (task_id, config_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent.a2a_push_subscriptions (
        subscription_id   VARCHAR(128) PRIMARY KEY,
        name              VARCHAR(128) NOT NULL DEFAULT '',
        url               TEXT         NOT NULL,
        events            JSONB        NOT NULL DEFAULT '["*"]'::jsonb,
        token_hash        VARCHAR(128),
        auth_scheme       VARCHAR(32),
        active            BOOLEAN      NOT NULL DEFAULT true,
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent.a2a_push_deliveries (
        delivery_id       VARCHAR(128) PRIMARY KEY,
        source            VARCHAR(32)  NOT NULL,
        event_type        VARCHAR(64)  NOT NULL,
        task_id           VARCHAR(128),
        invoice_id        VARCHAR(64),
        subscription_id   VARCHAR(128),
        url               TEXT         NOT NULL,
        status            VARCHAR(32)  NOT NULL,
        http_status       INTEGER,
        attempts          INTEGER      NOT NULL DEFAULT 1,
        error_message     TEXT,
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_a2a_push_deliveries_created ON agent.a2a_push_deliveries (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_a2a_push_deliveries_invoice ON agent.a2a_push_deliveries (invoice_id) WHERE invoice_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_a2a_push_deliveries_task ON agent.a2a_push_deliveries (task_id) WHERE task_id IS NOT NULL",
)


def _state_name(state: int) -> str:
    """Convert a protobuf ``TaskState`` enum integer to its lowercase state name."""
    raw = TaskState.Name(state) if state in TaskState.values() else "TASK_STATE_UNSPECIFIED"
    return raw.removeprefix("TASK_STATE_").lower()


def _task_to_dict(task: Task) -> dict[str, Any]:
    """Serialize a protobuf ``Task`` into a camelCase JSON-compatible dictionary."""
    return json_format.MessageToDict(task, preserving_proto_field_name=False)


def _dict_to_task(data: dict[str, Any]) -> Task:
    """Deserialize a task dictionary into a protobuf ``Task``, ignoring unknown fields."""
    task = Task()
    json_format.ParseDict(data, task, ignore_unknown_fields=True)
    return task


async def ensure_task_submitted(
    context: Any,
    event_queue: Any,
    *,
    skill_id: str | None = None,
    invoice_id: str | None = None,
    idempotency_key: str | None = None,
) -> None:
    """Enqueue an initial ``Task(state=SUBMITTED)`` when starting a brand-new A2A task.

    Required by ``a2a-sdk`` v1.x ``DefaultRequestHandlerV2`` before any
    ``TaskStatusUpdateEvent`` or ``TaskArtifactUpdateEvent`` is emitted, and
    populates ``Task.metadata`` so ``PostgresA2ATaskStore`` indexes ``skill_id``,
    ``invoice_id``, ``idempotency_key``, and ``caller_framework`` immediately.
    """
    if getattr(context, "current_task", None) is not None:
        return
    if getattr(context, "_a2a_initial_task_enqueued", False):
        return
    setattr(context, "_a2a_initial_task_enqueued", True)
    task_id = str(getattr(context, "task_id", "") or "")
    context_id = str(getattr(context, "context_id", "") or "")
    corr = get_current_correlation()
    eff_session_id = corr.session_id or context_id
    meta_dict: dict[str, Any] = {
        "caller_framework": corr.caller_framework,
        "request_id": corr.request_id,
        "trace_id": corr.trace_id,
    }
    if eff_session_id:
        meta_dict["session_id"] = eff_session_id
    if skill_id:
        meta_dict["skill_id"] = skill_id
    if invoice_id or corr.invoice_id:
        meta_dict["invoice_id"] = invoice_id or corr.invoice_id
    if idempotency_key:
        meta_dict["idempotency_key"] = idempotency_key

    msg = getattr(context, "message", None)
    if msg is not None:
        ref_ids = [str(r) for r in (getattr(msg, "reference_task_ids", None) or []) if str(r).strip()]
        if ref_ids:
            meta_dict["reference_task_ids"] = ref_ids

    meta_struct = struct_pb2.Struct()
    json_format.ParseDict(meta_dict, meta_struct)
    ts = timestamp_pb2.Timestamp()
    ts.FromDatetime(datetime.now(UTC))

    kwargs: dict[str, Any] = {
        "id": task_id,
        "context_id": context_id,
        "status": TaskStatus(state=TaskState.TASK_STATE_SUBMITTED, timestamp=ts),
        "metadata": meta_struct,
    }
    if msg is not None:
        kwargs["history"] = [msg]
    await event_queue.enqueue_event(Task(**kwargs))


def _extract_task_meta(task: Task, context: ServerCallContext | None) -> tuple[str | None, str | None, str | None, str]:
    """Return ``(skill_id, invoice_id, idempotency_key, caller_framework)``."""
    meta = json_format.MessageToDict(task.metadata) if (task.metadata and len(task.metadata.fields) > 0) else {}
    ctx_state = (context.state if context is not None and isinstance(context.state, dict) else {}) or {}
    corr = get_current_correlation()

    skill_id = meta.get("skill_id") or meta.get("skill") or ctx_state.get("skill_id")
    invoice_id = meta.get("invoice_id") or ctx_state.get("invoice_id") or corr.invoice_id or None
    idempotency_key = meta.get("idempotency_key") or ctx_state.get("idempotency_key")
    caller_framework = (
        meta.get("caller_framework")
        or ctx_state.get("caller_framework")
        or corr.caller_framework
        or "unknown"
    )
    return (
        str(skill_id)[:64] if skill_id else None,
        str(invoice_id)[:64] if invoice_id else None,
        str(idempotency_key)[:128] if idempotency_key else None,
        str(caller_framework)[:32],
    )


def _get_pool_or_none():
    """Return the initialized PostgreSQL checkpointer pool, or ``None`` if unavailable."""
    try:
        return pool.get_checkpointer_pool()
    except RuntimeError:
        return None


def ensure_a2a_tables() -> bool:
    """Create all 5 ``agent.a2a_*`` task, event, and push notification tables idempotently."""
    pg_pool = _get_pool_or_none()
    if pg_pool is None:
        return False
    with pg_pool.connection(timeout=10) as conn:
        for stmt in _DDL_STATEMENTS:
            conn.execute(stmt)
    log.info(
        "event=a2a_tables_ready schema=agent "
        "tables=a2a_tasks,a2a_task_events,a2a_push_configs,a2a_push_subscriptions,a2a_push_deliveries"
    )
    return True


def check_a2a_tables_ready() -> bool:
    """Health-check probe verifying all 5 ``agent.a2a_*`` tables are reachable."""
    pg_pool = _get_pool_or_none()
    if pg_pool is None:
        return False
    try:
        with pg_pool.connection(timeout=3) as conn:
            row = conn.execute(
                """
                SELECT
                    to_regclass('agent.a2a_tasks')              AS t1,
                    to_regclass('agent.a2a_task_events')        AS t2,
                    to_regclass('agent.a2a_push_configs')       AS t3,
                    to_regclass('agent.a2a_push_subscriptions') AS t4,
                    to_regclass('agent.a2a_push_deliveries')    AS t5
                """
            ).fetchone()
            return bool(row and row["t1"] and row["t2"] and row["t3"] and row.get("t4") and row.get("t5"))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Cooperative Active-Task Registry (for ``tasks/cancel``)
# ---------------------------------------------------------------------------
class ActiveTaskCancelRegistry:
    """Tracks in-flight asyncio tasks by ``task_id`` for cooperative cancellation."""

    def __init__(self) -> None:
        """Initialize thread-safe registries for active ``asyncio.Task`` handles and cancel flags."""
        self._lock = threading.Lock()
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_flags: dict[str, asyncio.Event] = {}

    def register(self, task_id: str, async_task: asyncio.Task[Any] | None = None) -> asyncio.Event:
        """Register ``task_id`` and an optional ``asyncio.Task``, returning its cancellation event."""
        ev = asyncio.Event()
        with self._lock:
            self._cancel_flags[task_id] = ev
            if async_task is not None:
                self._tasks[task_id] = async_task
        return ev

    def unregister(self, task_id: str) -> None:
        """Remove ``task_id`` from the active task and cancellation flag registries."""
        with self._lock:
            self._tasks.pop(task_id, None)
            self._cancel_flags.pop(task_id, None)

    def request_cancel(self, task_id: str) -> bool:
        """Signal cooperative cancellation and cancel any running ``asyncio.Task`` for ``task_id``."""
        with self._lock:
            ev = self._cancel_flags.get(task_id)
            atask = self._tasks.get(task_id)
        found = False
        if ev is not None:
            ev.set()
            found = True
        if atask is not None and not atask.done():
            atask.cancel()
            found = True
        return found

    def is_canceled(self, task_id: str) -> bool:
        """Return ``True`` if cooperative cancellation has been triggered for ``task_id``."""
        with self._lock:
            ev = self._cancel_flags.get(task_id)
            return bool(ev is not None and ev.is_set())


ACTIVE_CANCEL_REGISTRY = ActiveTaskCancelRegistry()


# ---------------------------------------------------------------------------
# Durable PostgreSQL Task Store (with seamless in-memory fallback for unit tests)
# ---------------------------------------------------------------------------
class PostgresA2ATaskStore(TaskStore):
    """Durable A2A ``TaskStore`` backed by PostgreSQL ``agent.a2a_tasks`` + ``agent.a2a_task_events``.

    Automatically falls back to an in-memory store when ``integrations.pool`` has
    not been initialized (offline unit tests) or when ``force_memory=True``.
    """

    def __init__(self, agent_name: str, *, force_memory: bool = False) -> None:
        """Initialize the task store for ``agent_name`` with optional forced in-memory storage."""
        self.agent_name = agent_name
        self._force_memory = force_memory
        self._mem_lock = threading.RLock()
        self._mem_tasks: dict[str, dict[str, Any]] = {}
        self._mem_events: dict[str, list[dict[str, Any]]] = {}
        self._mem_seq: int = 0
        self._last_prune: float = 0.0
        self._push_store: PostgresA2APushConfigStore | None = None

    def attach_push_store(self, push_store: PostgresA2APushConfigStore) -> None:
        """Link a push config store so inline ``SendMessage`` push configs flush to SQL once the task row exists."""
        self._push_store = push_store

    def _pool(self):
        """Return the PostgreSQL connection pool, or ``None`` when operating in memory mode."""
        if self._force_memory:
            return None
        return _get_pool_or_none()

    def ensure_tables(self) -> bool:
        """Ensure PostgreSQL A2A tables exist, returning ``True`` immediately in memory mode."""
        if self._force_memory:
            return True
        return ensure_a2a_tables()

    def _compute_expires_at(self, state: int) -> datetime | None:
        """Compute the UTC retention deadline for terminal task states, or ``None`` if non-terminal."""
        if state not in _TERMINAL_STATES:
            return None
        hours = int(get_settings().A2A_TASK_RETENTION_HOURS)
        return datetime.now(UTC) + timedelta(hours=hours)

    def _save_sync(self, task: Task, context: ServerCallContext | None) -> None:
        """Synchronously upsert a ``Task`` snapshot in PostgreSQL or memory and flush push configs."""
        task_dict = _task_to_dict(task)
        state_str = _state_name(task.status.state)
        skill_id, invoice_id, idemp_key, caller_fw = _extract_task_meta(task, context)
        expires_at = self._compute_expires_at(task.status.state)
        now = datetime.now(UTC)

        pg_pool = self._pool()
        if pg_pool is None:
            with self._mem_lock:
                existing = self._mem_tasks.get(task.id)
                created_at = existing["created_at"] if existing else now
                self._mem_tasks[task.id] = {
                    "task_id": task.id,
                    "context_id": task.context_id,
                    "agent_name": self.agent_name,
                    "skill_id": skill_id or (existing["skill_id"] if existing else None),
                    "state": state_str,
                    "caller_framework": caller_fw,
                    "invoice_id": invoice_id or (existing["invoice_id"] if existing else None),
                    "idempotency_key": idemp_key or (existing["idempotency_key"] if existing else None),
                    "task_json": task_dict,
                    "created_at": created_at,
                    "updated_at": now,
                    "expires_at": expires_at,
                }
            return

        # Upsert task snapshot while preserving previously indexed metadata columns if omitted.
        with pg_pool.connection(timeout=10) as conn:
            conn.execute(
                """
                INSERT INTO agent.a2a_tasks (
                    task_id, context_id, agent_name, skill_id, state,
                    caller_framework, invoice_id, idempotency_key,
                    task_json, created_at, updated_at, expires_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, now(), now(), %s)
                ON CONFLICT (task_id) DO UPDATE SET
                    context_id       = EXCLUDED.context_id,
                    skill_id         = COALESCE(EXCLUDED.skill_id, agent.a2a_tasks.skill_id),
                    state            = EXCLUDED.state,
                    caller_framework = EXCLUDED.caller_framework,
                    invoice_id       = COALESCE(EXCLUDED.invoice_id, agent.a2a_tasks.invoice_id),
                    idempotency_key  = COALESCE(EXCLUDED.idempotency_key, agent.a2a_tasks.idempotency_key),
                    task_json        = EXCLUDED.task_json,
                    updated_at       = now(),
                    expires_at       = EXCLUDED.expires_at
                """,
                (
                    task.id,
                    task.context_id,
                    self.agent_name,
                    skill_id,
                    state_str,
                    caller_fw,
                    invoice_id,
                    idemp_key,
                    json.dumps(task_dict),
                    expires_at,
                ),
            )
        # Flush any inline push configs queued before the parent task row existed.
        if self._push_store is not None:
            self._push_store.flush_pending_for_task_sync(task.id)

    async def save(self, task: Task, context: ServerCallContext) -> None:
        """Asynchronously persist ``task`` by offloading ``_save_sync`` to a worker thread."""
        await asyncio.to_thread(self._save_sync, task, context)

    def _get_sync(self, task_id: str) -> Task | None:
        """Synchronously fetch and deserialize a ``Task`` by ``task_id`` from PostgreSQL or memory."""
        pg_pool = self._pool()
        if pg_pool is None:
            with self._mem_lock:
                row = self._mem_tasks.get(task_id)
                if not row:
                    return None
                return _dict_to_task(row["task_json"])

        with pg_pool.connection(timeout=10) as conn:
            row = conn.execute(
                "SELECT task_json FROM agent.a2a_tasks WHERE task_id = %s",
                (task_id,),
            ).fetchone()
            if not row:
                return None
            raw = row["task_json"]
            if isinstance(raw, str):
                raw = json.loads(raw)
            return _dict_to_task(raw)

    async def get(self, task_id: str, context: ServerCallContext) -> Task | None:
        """Asynchronously retrieve a ``Task`` by ``task_id`` via a worker thread."""
        return await asyncio.to_thread(self._get_sync, task_id)

    def _list_sync(self, params: ListTasksRequest) -> ListTasksResponse:
        """Synchronously list paginated tasks for this agent filtered by context and state."""
        page_size = params.page_size if params.page_size > 0 else 50
        page_size = min(page_size, 200)
        offset = int(params.page_token) if (params.page_token and params.page_token.isdigit()) else 0
        ctx_filter = (params.context_id or "").strip() or None
        status_filter = _state_name(params.status) if params.status != TaskState.TASK_STATE_UNSPECIFIED else None

        pg_pool = self._pool()
        if pg_pool is None:
            with self._mem_lock:
                rows = [
                    r for r in self._mem_tasks.values()
                    if r["agent_name"] == self.agent_name
                    and (ctx_filter is None or r["context_id"] == ctx_filter)
                    and (status_filter is None or r["state"] == status_filter)
                ]
                rows.sort(key=lambda r: r["created_at"], reverse=True)
                total = len(rows)
                page_rows = rows[offset : offset + page_size]
                tasks = [_dict_to_task(r["task_json"]) for r in page_rows]
        else:
            clauses = ["agent_name = %s"]
            args: list[Any] = [self.agent_name]
            if ctx_filter:
                clauses.append("context_id = %s")
                args.append(ctx_filter)
            if status_filter:
                clauses.append("state = %s")
                args.append(status_filter)
            where = " AND ".join(clauses)
            with pg_pool.connection(timeout=10) as conn:
                total_row = conn.execute(
                    f"SELECT count(*) AS cnt FROM agent.a2a_tasks WHERE {where}",
                    tuple(args),
                ).fetchone()
                total = int(total_row["cnt"]) if total_row else 0
                rows = conn.execute(
                    f"""
                    SELECT task_json FROM agent.a2a_tasks
                    WHERE {where}
                    ORDER BY created_at DESC
                    LIMIT %s OFFSET %s
                    """,
                    (*args, page_size, offset),
                ).fetchall()
                tasks = [
                    _dict_to_task(json.loads(r["task_json"]) if isinstance(r["task_json"], str) else r["task_json"])
                    for r in rows
                ]

        next_token = str(offset + len(tasks)) if (offset + len(tasks)) < total else ""
        return ListTasksResponse(
            tasks=tasks,
            next_page_token=next_token,
            page_size=page_size,
            total_size=total,
        )

    async def list(self, params: ListTasksRequest, context: ServerCallContext) -> ListTasksResponse:
        """Asynchronously list tasks matching ``params`` via a worker thread."""
        return await asyncio.to_thread(self._list_sync, params)

    def _delete_sync(self, task_id: str) -> None:
        """Synchronously delete a task (and its in-memory events) by ``task_id``."""
        pg_pool = self._pool()
        if pg_pool is None:
            with self._mem_lock:
                self._mem_tasks.pop(task_id, None)
                self._mem_events.pop(task_id, None)
            return
        with pg_pool.connection(timeout=10) as conn:
            conn.execute("DELETE FROM agent.a2a_tasks WHERE task_id = %s", (task_id,))

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Asynchronously delete a task by ``task_id`` via a worker thread."""
        await asyncio.to_thread(self._delete_sync, task_id)

    # ------------------------------------------------------------------
    # Extended Store Helpers (Idempotency, Event Log, Pruning)
    # ------------------------------------------------------------------
    def find_by_idempotency_key_sync(self, idempotency_key: str) -> Task | None:
        """Synchronously look up an existing task for this agent by ``idempotency_key``."""
        key = (idempotency_key or "").strip()
        if not key:
            return None
        pg_pool = self._pool()
        if pg_pool is None:
            with self._mem_lock:
                for row in self._mem_tasks.values():
                    if row["agent_name"] == self.agent_name and row.get("idempotency_key") == key:
                        return _dict_to_task(row["task_json"])
                return None

        with pg_pool.connection(timeout=10) as conn:
            row = conn.execute(
                """
                SELECT task_json FROM agent.a2a_tasks
                WHERE agent_name = %s AND idempotency_key = %s
                """,
                (self.agent_name, key),
            ).fetchone()
            if not row:
                return None
            raw = row["task_json"]
            return _dict_to_task(json.loads(raw) if isinstance(raw, str) else raw)

    async def find_by_idempotency_key(self, idempotency_key: str) -> Task | None:
        """Asynchronously look up an existing task by ``idempotency_key`` via a worker thread."""
        return await asyncio.to_thread(self.find_by_idempotency_key_sync, idempotency_key)

    def append_event_sync(self, task_id: str, event_type: str, event_payload: dict[str, Any]) -> int:
        """Synchronously append a task event to the event log and return its sequence number."""
        pg_pool = self._pool()
        if pg_pool is None:
            with self._mem_lock:
                self._mem_seq += 1
                seq = self._mem_seq
                self._mem_events.setdefault(task_id, []).append({
                    "seq": seq,
                    "task_id": task_id,
                    "event_type": event_type,
                    "event_json": event_payload,
                    "created_at": datetime.now(UTC).isoformat(),
                })
                return seq

        with pg_pool.connection(timeout=10) as conn:
            # Guard against FK violation if event arrives slightly before initial task save
            exists = conn.execute(
                "SELECT 1 FROM agent.a2a_tasks WHERE task_id = %s",
                (task_id,),
            ).fetchone()
            if not exists:
                return 0
            row = conn.execute(
                """
                INSERT INTO agent.a2a_task_events (task_id, event_type, event_json)
                VALUES (%s, %s, %s::jsonb)
                RETURNING seq
                """,
                (task_id, event_type, json.dumps(event_payload, default=str)),
            ).fetchone()
            return int(row["seq"]) if row else 0

    async def append_event(self, task_id: str, event_type: str, event_payload: dict[str, Any]) -> int:
        """Asynchronously append a task event to the event log via a worker thread."""
        return await asyncio.to_thread(self.append_event_sync, task_id, event_type, event_payload)

    def list_events_sync(self, task_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        """Synchronously return ordered task events with ``seq`` greater than ``after_seq``."""
        pg_pool = self._pool()
        if pg_pool is None:
            with self._mem_lock:
                events = self._mem_events.get(task_id, [])
                return [dict(e) for e in events if e["seq"] > after_seq]

        with pg_pool.connection(timeout=10) as conn:
            rows = conn.execute(
                """
                SELECT seq, task_id, event_type, event_json, created_at
                FROM agent.a2a_task_events
                WHERE task_id = %s AND seq > %s
                ORDER BY seq ASC
                """,
                (task_id, after_seq),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                ev = r["event_json"]
                if isinstance(ev, str):
                    ev = json.loads(ev)
                out.append({
                    "seq": int(r["seq"]),
                    "task_id": r["task_id"],
                    "event_type": r["event_type"],
                    "event_json": ev,
                    "created_at": r["created_at"].isoformat() if hasattr(r["created_at"], "isoformat") else str(r["created_at"]),
                })
            return out

    async def list_events(self, task_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        """Asynchronously return ordered task events after ``after_seq`` via a worker thread."""
        return await asyncio.to_thread(self.list_events_sync, task_id, after_seq=after_seq)

    def prune_expired_tasks_sync(self, *, now: datetime | None = None) -> int:
        """Delete terminal tasks whose ``expires_at`` has passed (automatic TTL pruning)."""
        cutoff = now or datetime.now(UTC)
        pg_pool = self._pool()
        if pg_pool is None:
            with self._mem_lock:
                expired = [
                    tid for tid, r in self._mem_tasks.items()
                    if r.get("expires_at") is not None and r["expires_at"] <= cutoff
                ]
                for tid in expired:
                    self._mem_tasks.pop(tid, None)
                    self._mem_events.pop(tid, None)
                return len(expired)

        with pg_pool.connection(timeout=10) as conn:
            cur = conn.execute(
                "DELETE FROM agent.a2a_tasks WHERE expires_at IS NOT NULL AND expires_at <= %s",
                (cutoff,),
            )
            return int(cur.rowcount or 0)

    async def prune_expired_tasks(self, *, now: datetime | None = None) -> int:
        """Asynchronously prune expired terminal tasks via a worker thread."""
        return await asyncio.to_thread(self.prune_expired_tasks_sync, now=now)


# ---------------------------------------------------------------------------
# Durable PostgreSQL Push Notification Config Store
# ---------------------------------------------------------------------------
class PostgresA2APushConfigStore(PushNotificationConfigStore):
    """Stores A2A push notification webhook configs in ``agent.a2a_push_configs``.

    Persists only ``token_hash`` (SHA-256) in PostgreSQL so raw webhook secrets are
    never stored in plaintext in the database, while caching live dispatch configs
    in memory for active webhook delivery.
    """

    def __init__(self, *, force_memory: bool = False) -> None:
        """Initialize the in-memory push config cache, lock, and pending SQL write set."""
        self._force_memory = force_memory
        self._lock = threading.RLock()
        self._configs: dict[str, dict[str, TaskPushNotificationConfig]] = {}
        self._pending_sql: set[tuple[str, str]] = set()

    def _pool(self):
        """Return the PostgreSQL connection pool, or ``None`` when operating in memory mode."""
        if self._force_memory:
            return None
        return _get_pool_or_none()

    def _persist_config_row(self, conn: Any, task_id: str, stored: TaskPushNotificationConfig) -> bool:
        """Upsert a push config row with a hashed token once the parent task row exists."""
        exists = conn.execute(
            "SELECT 1 FROM agent.a2a_tasks WHERE task_id = %s",
            (task_id,),
        ).fetchone()
        if not exists:
            return False
        tok = stored.token or (stored.authentication.credentials if stored.HasField("authentication") else "")
        scheme = stored.authentication.scheme if stored.HasField("authentication") else None
        conn.execute(
            """
            INSERT INTO agent.a2a_push_configs (task_id, config_id, url, token_hash, auth_scheme)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (task_id, config_id) DO UPDATE SET
                url         = EXCLUDED.url,
                token_hash  = EXCLUDED.token_hash,
                auth_scheme = EXCLUDED.auth_scheme
            """,
            (task_id, stored.id, stored.url, hash_push_token(tok), scheme),
        )
        return True

    def flush_pending_for_task_sync(self, task_id: str) -> int:
        """Persist any inline ``SendMessage`` push configs registered before ``agent.a2a_tasks`` row creation."""
        with self._lock:
            pending_ids = [cid for (tid, cid) in self._pending_sql if tid == task_id]
            configs = [self._configs.get(task_id, {}).get(cid) for cid in pending_ids]
        configs_clean = [c for c in configs if c is not None]
        if not configs_clean:
            return 0
        pg_pool = self._pool()
        if pg_pool is None:
            return 0
        flushed = 0
        with pg_pool.connection(timeout=10) as conn:
            for stored in configs_clean:
                if self._persist_config_row(conn, task_id, stored):
                    with self._lock:
                        self._pending_sql.discard((task_id, stored.id))
                    flushed += 1
        return flushed

    def _set_sync(self, task_id: str, cfg: TaskPushNotificationConfig) -> TaskPushNotificationConfig:
        """Synchronously save a push config in memory (max 10 per task) and PostgreSQL."""
        stored = TaskPushNotificationConfig()
        stored.CopyFrom(cfg)
        if not stored.id:
            stored.id = f"push-{uuid.uuid4().hex[:12]}"
        stored.task_id = task_id

        with self._lock:
            existing_for_task = self._configs.setdefault(task_id, {})
            if stored.id not in existing_for_task and len(existing_for_task) >= 10:
                raise ValueError("maximum 10 push notification configs per task exceeded")
            existing_for_task[stored.id] = stored

        pg_pool = self._pool()
        if pg_pool is not None:
            with pg_pool.connection(timeout=10) as conn:
                # Defer SQL write until task creation if the parent task row is not yet committed.
                if not self._persist_config_row(conn, task_id, stored):
                    with self._lock:
                        self._pending_sql.add((task_id, stored.id))
        out = TaskPushNotificationConfig()
        out.CopyFrom(stored)
        return out

    async def set_info(
        self,
        task_id: str,
        notification_config: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        """Asynchronously store a push notification config for ``task_id`` via a worker thread."""
        return await asyncio.to_thread(self._set_sync, task_id, notification_config)

    def _get_sync(self, task_id: str) -> list[TaskPushNotificationConfig]:
        """Synchronously return cached push configs for ``task_id``, falling back to PostgreSQL."""
        with self._lock:
            mem_list = list(self._configs.get(task_id, {}).values())
        if mem_list:
            return mem_list

        pg_pool = self._pool()
        if pg_pool is None:
            return []
        with pg_pool.connection(timeout=10) as conn:
            rows = conn.execute(
                "SELECT config_id, url, auth_scheme FROM agent.a2a_push_configs WHERE task_id = %s",
                (task_id,),
            ).fetchall()
            out: list[TaskPushNotificationConfig] = []
            for r in rows:
                cfg = TaskPushNotificationConfig(id=r["config_id"], task_id=task_id, url=r["url"])
                out.append(cfg)
            return out

    async def get_info(self, task_id: str, context: ServerCallContext) -> list[TaskPushNotificationConfig]:
        """Asynchronously retrieve push notification configs for ``task_id`` via a worker thread."""
        return await asyncio.to_thread(self._get_sync, task_id)

    async def get_info_for_dispatch(self, task_id: str) -> list[TaskPushNotificationConfig]:
        """Asynchronously fetch push configs for outbound webhook delivery without call context."""
        return await asyncio.to_thread(self._get_sync, task_id)

    def _delete_sync(self, task_id: str, config_id: str | None) -> None:
        """Synchronously delete one or all push notification configs for ``task_id``."""
        with self._lock:
            if config_id is None:
                self._configs.pop(task_id, None)
            elif task_id in self._configs:
                self._configs[task_id].pop(config_id, None)
                if not self._configs[task_id]:
                    self._configs.pop(task_id, None)

        pg_pool = self._pool()
        if pg_pool is None:
            return
        with pg_pool.connection(timeout=10) as conn:
            if config_id is None:
                conn.execute("DELETE FROM agent.a2a_push_configs WHERE task_id = %s", (task_id,))
            else:
                conn.execute(
                    "DELETE FROM agent.a2a_push_configs WHERE task_id = %s AND config_id = %s",
                    (task_id, config_id),
                )

    async def delete_info(
        self,
        task_id: str,
        context: ServerCallContext,
        config_id: str | None = None,
    ) -> None:
        """Asynchronously remove one or all push notification configs for ``task_id``."""
        await asyncio.to_thread(self._delete_sync, task_id, config_id)


# ---------------------------------------------------------------------------
# Global Project-Wide Push Subscription Store (agent.a2a_push_subscriptions)
# ---------------------------------------------------------------------------
class PostgresA2APushSubscriptionStore:
    """Durable project-wide webhook subscriptions for invoice lifecycle & A2A events.

    Stores only ``token_hash`` (SHA-256) in PostgreSQL while keeping runtime outbound
    delivery tokens strictly in memory.
    """

    def __init__(self, *, force_memory: bool = False) -> None:
        """Initialize the subscription cache, in-memory token map, and optional memory mode."""
        self._force_memory = force_memory
        self._lock = threading.RLock()
        self._subs: dict[str, dict[str, Any]] = {}
        self._tokens: dict[str, str] = {}

    def _pool(self):
        """Return the PostgreSQL connection pool, or ``None`` when operating in memory mode."""
        if self._force_memory:
            return None
        return _get_pool_or_none()

    def create(
        self,
        *,
        url: str,
        name: str = "",
        events: list[str] | None = None,
        token: str | None = None,
        auth_scheme: str | None = None,
        subscription_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a webhook subscription in memory and PostgreSQL with a hashed token."""
        sub_id = (subscription_id or f"sub-{uuid.uuid4().hex[:12]}").strip()
        clean_events = [str(e).strip() for e in (events or ["*"]) if str(e).strip()] or ["*"]
        now_iso = datetime.now(UTC).isoformat()
        tok_clean = (token or "").strip()
        tok_hash = hash_push_token(tok_clean)
        rec = {
            "subscription_id": sub_id,
            "name": (name or "").strip()[:128],
            "url": url.strip(),
            "events": clean_events,
            "has_token": bool(tok_clean),
            "auth_scheme": (auth_scheme or "").strip() or None,
            "active": True,
            "created_at": now_iso,
        }
        with self._lock:
            self._subs[sub_id] = dict(rec)
            if tok_clean:
                self._tokens[sub_id] = tok_clean
            else:
                self._tokens.pop(sub_id, None)

        pg_pool = self._pool()
        if pg_pool is not None:
            with pg_pool.connection(timeout=10) as conn:
                conn.execute(
                    """
                    INSERT INTO agent.a2a_push_subscriptions (
                        subscription_id, name, url, events, token_hash, auth_scheme, active
                    )
                    VALUES (%s, %s, %s, %s::jsonb, %s, %s, true)
                    ON CONFLICT (subscription_id) DO UPDATE SET
                        name        = EXCLUDED.name,
                        url         = EXCLUDED.url,
                        events      = EXCLUDED.events,
                        token_hash  = EXCLUDED.token_hash,
                        auth_scheme = EXCLUDED.auth_scheme,
                        active      = true
                    """,
                    (sub_id, rec["name"], rec["url"], json.dumps(clean_events), tok_hash, rec["auth_scheme"]),
                )
        return rec

    def list_all(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        """List stored push subscriptions (optionally active only), falling back to memory on DB error."""
        pg_pool = self._pool()
        if pg_pool is None:
            with self._lock:
                items = list(self._subs.values())
            return [dict(i) for i in items if (not active_only or i.get("active", True))]

        sql = (
            "SELECT subscription_id, name, url, events, token_hash, auth_scheme, active, created_at "
            "FROM agent.a2a_push_subscriptions"
        )
        if active_only:
            sql += " WHERE active = true"
        sql += " ORDER BY created_at DESC"
        try:
            with pg_pool.connection(timeout=10) as conn:
                rows = conn.execute(sql).fetchall()
        except Exception:  # noqa: BLE001
            with self._lock:
                items = list(self._subs.values())
            return [dict(i) for i in items if (not active_only or i.get("active", True))]

        out: list[dict[str, Any]] = []
        for r in rows:
            ev = r["events"]
            if isinstance(ev, str):
                ev = json.loads(ev)
            out.append({
                "subscription_id": r["subscription_id"],
                "name": r["name"] or "",
                "url": r["url"],
                "events": list(ev or ["*"]),
                "has_token": bool(r.get("token_hash")),
                "auth_scheme": r.get("auth_scheme"),
                "active": bool(r.get("active", True)),
                "created_at": r["created_at"].isoformat() if hasattr(r["created_at"], "isoformat") else str(r["created_at"]),
            })
        return out

    def get(self, subscription_id: str) -> dict[str, Any] | None:
        """Return the subscription record matching ``subscription_id``, or ``None`` if absent."""
        for item in self.list_all(active_only=False):
            if item["subscription_id"] == subscription_id:
                return item
        return None

    def get_runtime_token(self, subscription_id: str) -> str | None:
        """Return the in-memory plaintext delivery token for ``subscription_id``, if cached."""
        with self._lock:
            return self._tokens.get(subscription_id)

    def has_any_active(self) -> bool:
        """Return ``True`` if a default push URL or any active subscription is configured."""
        if (get_settings().A2A_PUSH_DEFAULT_URL or "").strip():
            return True
        with self._lock:
            if any(s.get("active", True) for s in self._subs.values()):
                return True
        pg_pool = self._pool()
        if pg_pool is None:
            return False
        try:
            with pg_pool.connection(timeout=3) as conn:
                row = conn.execute(
                    "SELECT 1 FROM agent.a2a_push_subscriptions WHERE active = true LIMIT 1"
                ).fetchone()
                return bool(row)
        except Exception:  # noqa: BLE001
            return False

    def matching_targets(self, event_type: str) -> list[dict[str, Any]]:
        """Return active subscriptions (plus optional ``A2A_PUSH_DEFAULT_URL``) matching ``event_type``."""
        targets: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        s = get_settings()
        default_url = (s.A2A_PUSH_DEFAULT_URL or "").strip()
        if default_url:
            targets.append({
                "subscription_id": "env-default",
                "url": default_url,
                "token": s.A2A_PUSH_DEFAULT_TOKEN.get_secret_value().strip() or None,
                "auth_scheme": None,
            })
            seen_urls.add(default_url)

        for sub in self.list_all(active_only=True):
            ev_list = sub.get("events") or ["*"]
            if "*" in ev_list or event_type in ev_list or any(
                e.endswith(".*") and event_type.startswith(e[:-1]) for e in ev_list
            ):
                if sub["url"] not in seen_urls:
                    targets.append({
                        "subscription_id": sub["subscription_id"],
                        "url": sub["url"],
                        "token": self.get_runtime_token(sub["subscription_id"]),
                        "auth_scheme": sub.get("auth_scheme"),
                    })
                    seen_urls.add(sub["url"])
        return targets

    def delete(self, subscription_id: str) -> bool:
        """Remove a subscription from memory and PostgreSQL; return ``True`` if any entry existed."""
        removed_mem = False
        with self._lock:
            if subscription_id in self._subs:
                self._subs.pop(subscription_id, None)
                removed_mem = True
            self._tokens.pop(subscription_id, None)

        pg_pool = self._pool()
        if pg_pool is None:
            return removed_mem
        with pg_pool.connection(timeout=10) as conn:
            cur = conn.execute(
                "DELETE FROM agent.a2a_push_subscriptions WHERE subscription_id = %s",
                (subscription_id,),
            )
            return bool(cur.rowcount) or removed_mem

    def clear_memory(self) -> None:
        """Clear all in-memory subscription records and runtime delivery tokens."""
        with self._lock:
            self._subs.clear()
            self._tokens.clear()


# ---------------------------------------------------------------------------
# Push Delivery Audit Log Store (agent.a2a_push_deliveries)
# ---------------------------------------------------------------------------
class PostgresA2APushDeliveryStore:
    """Records every push notification delivery attempt for observability & debugging."""

    def __init__(self, *, force_memory: bool = False, max_mem: int = 500) -> None:
        """Initialize the bounded in-memory delivery log buffer and optional memory mode."""
        self._force_memory = force_memory
        self._max_mem = max_mem
        self._lock = threading.RLock()
        self._records: list[dict[str, Any]] = []

    def _pool(self):
        """Return the PostgreSQL connection pool, or ``None`` when operating in memory mode."""
        if self._force_memory:
            return None
        return _get_pool_or_none()

    def record(
        self,
        *,
        delivery_id: str,
        source: str,
        event_type: str,
        url: str,
        status: str,
        task_id: str | None = None,
        invoice_id: str | None = None,
        subscription_id: str | None = None,
        http_status: int | None = None,
        attempts: int = 1,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        """Store a push delivery attempt in the bounded memory buffer and best-effort in PostgreSQL."""
        rec = {
            "delivery_id": delivery_id,
            "source": source[:32],
            "event_type": event_type[:64],
            "task_id": task_id[:128] if task_id else None,
            "invoice_id": invoice_id[:64] if invoice_id else None,
            "subscription_id": subscription_id[:128] if subscription_id else None,
            "url": url,
            "status": status[:32],
            "http_status": http_status,
            "attempts": int(attempts),
            "error_message": (error_message or "")[:500] or None,
            "created_at": datetime.now(UTC).isoformat(),
        }
        with self._lock:
            self._records.insert(0, rec)
            if len(self._records) > self._max_mem:
                del self._records[self._max_mem:]

        pg_pool = self._pool()
        if pg_pool is not None:
            try:
                with pg_pool.connection(timeout=5) as conn:
                    conn.execute(
                        """
                        INSERT INTO agent.a2a_push_deliveries (
                            delivery_id, source, event_type, task_id, invoice_id,
                            subscription_id, url, status, http_status, attempts, error_message
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (delivery_id) DO NOTHING
                        """,
                        (
                            rec["delivery_id"],
                            rec["source"],
                            rec["event_type"],
                            rec["task_id"],
                            rec["invoice_id"],
                            rec["subscription_id"],
                            rec["url"],
                            rec["status"],
                            rec["http_status"],
                            rec["attempts"],
                            rec["error_message"],
                        ),
                    )
            except Exception as exc:  # noqa: BLE001 - audit log failure must never break dispatch
                log.debug("event=a2a_push_delivery_log_skipped error=%s", exc)
        return rec

    def list_recent(
        self,
        *,
        limit: int = 50,
        invoice_id: str | None = None,
        task_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent push delivery attempts filtered by invoice, task, or status."""
        lim = max(1, min(int(limit), 200))
        pg_pool = self._pool()
        if pg_pool is None:
            with self._lock:
                items = list(self._records)
            if invoice_id:
                items = [r for r in items if r.get("invoice_id") == invoice_id]
            if task_id:
                items = [r for r in items if r.get("task_id") == task_id]
            if status:
                items = [r for r in items if r.get("status") == status]
            return items[:lim]

        clauses: list[str] = []
        args: list[Any] = []
        if invoice_id:
            clauses.append("invoice_id = %s")
            args.append(invoice_id)
        if task_id:
            clauses.append("task_id = %s")
            args.append(task_id)
        if status:
            clauses.append("status = %s")
            args.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with pg_pool.connection(timeout=10) as conn:
                rows = conn.execute(
                    f"""
                    SELECT delivery_id, source, event_type, task_id, invoice_id,
                           subscription_id, url, status, http_status, attempts,
                           error_message, created_at
                    FROM agent.a2a_push_deliveries
                    {where}
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (*args, lim),
                ).fetchall()
        except Exception:  # noqa: BLE001
            with self._lock:
                return list(self._records[:lim])

        return [
            {
                "delivery_id": r["delivery_id"],
                "source": r["source"],
                "event_type": r["event_type"],
                "task_id": r["task_id"],
                "invoice_id": r["invoice_id"],
                "subscription_id": r["subscription_id"],
                "url": r["url"],
                "status": r["status"],
                "http_status": r["http_status"],
                "attempts": int(r["attempts"]),
                "error_message": r["error_message"],
                "created_at": r["created_at"].isoformat() if hasattr(r["created_at"], "isoformat") else str(r["created_at"]),
            }
            for r in rows
        ]

    def clear_memory(self) -> None:
        """Clear all in-memory push delivery audit records."""
        with self._lock:
            self._records.clear()


PUSH_SUBSCRIPTION_STORE = PostgresA2APushSubscriptionStore()
PUSH_DELIVERY_STORE = PostgresA2APushDeliveryStore()
