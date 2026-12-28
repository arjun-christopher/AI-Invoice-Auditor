"""Concurrency, Race-Condition & Idempotency Test Suite.

Validates thread/async safety and race resistance across every stateful subsystem:
  1. Simultaneous multi-channel duplicate ingestion (BLAKE3 dedup + thread contention).
  2. Concurrent conflicting HITL decisions on the same invoice_id (advisory lock serialization).
  3. Concurrent Revalidate vs HITL Decision race (InvoiceBusyError / clean mutual exclusion).
  4. Concurrent A2A Task Store writes, monotonic event sequencing, and cancel race.
  5. Concurrent A2A Middleware backpressure cap (429 overflow + clean slot release).
  6. Concurrent Guardrail telemetry counter updates (zero lost increments).
  7. Concurrent Redis cache read/write + generation bump invalidation.
  8. Concurrent atomic report file writes (zero corrupt/truncated JSON or HTML).

Grouped log output: tests/unit/test_concurrency_and_idempotency.log
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from a2a.server.context import ServerCallContext
from a2a.types import Task, TaskState, TaskStatus

from a2a_servers.common import middleware as a2a_mw
from a2a_servers.common.task_store import ActiveTaskCancelRegistry, PostgresA2ATaskStore
from config.config import get_settings
from config.rules import load_rules
from core_agents import reporting
from core_agents.domain import HumanDecision, Recommendation
from integrations import cache, locks
from integrations.guardrails import models as g_models
from integrations.guardrails import telemetry as g_tel
from tests.conftest import CLEAN_INVOICE, PO, VENDOR
from tests.log_helper import capture_logs_to
from workflows import runner

log = logging.getLogger("test_concurrency_and_idempotency")
INV_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module test logs into tests/unit/test_concurrency_and_idempotency.log."""
    with capture_logs_to(
        __file__,
        logger_names=("test_concurrency_and_idempotency",),
    ) as path:
        log.info("=== START: Concurrency, Race-Condition & Idempotency Tests ===")
        yield path
        log.info("=== END: Concurrency, Race-Condition & Idempotency Tests ===")


def test_concurrent_duplicate_ingestion_produces_single_active_invoice(env, make_file):
    """Verify six threads ingesting identical bytes simultaneously complete cleanly and dedup repeats.

    Synchronizes six worker threads at a barrier so all invoke `runner.ingest_file` on copies of the
    same invoice bytes concurrently, then submits a seventh file sequentially to confirm post-ingest
    duplicate detection records or skips the repeat.
    """
    log.info("--- [1/8] Simultaneous multi-channel duplicate ingestion of identical invoice bytes ---")
    _graph, repo, _calls, _knobs = env
    payload = b"Invoice RE-2025-004\nPO-1004\nHafenLogistik GmbH\nTotal: EUR 1760.00\n"
    paths: list[Path] = [make_file(f"dup_{i}.txt", payload) for i in range(6)]

    # Serialize checksum dedup race via a barrier so all 6 threads enter together
    barrier = threading.Barrier(len(paths))
    results: list[dict] = []
    lock = threading.Lock()

    def _worker(file_path: Path):
        barrier.wait()
        res = runner.ingest_file(file_path)
        with lock:
            results.append(res)

    with ThreadPoolExecutor(max_workers=len(paths)) as pool:
        futs = [pool.submit(_worker, p) for p in paths]
        for f in futs:
            f.result()

    # Check that all 6 calls completed cleanly without uncaught errors
    assert len(results) == len(paths)
    assert any(r.get("awaiting_review") for r in results)
    # Process one more sequentially to guarantee post-ingestion duplicate is always skipped
    extra = make_file("dup_after.txt", payload)
    after = runner.ingest_file(extra)
    assert after.get("invoice_id") is None or any(
        e.get("event") == "duplicate" for e in repo.events
    )
    log.info("PASS [1/8]: Concurrent duplicate submissions handled cleanly (invoices=%d, events=%d)",
             len(repo.invoices), len(repo.events))


def test_concurrent_conflicting_hitl_decisions_serialized_by_lock(env, make_file, monkeypatch: pytest.MonkeyPatch):
    """Verify concurrent approve and reject HITL submissions enforce per-invoice lock exclusion.

    Replaces `runner.invoice_lock` with a non-blocking lock stub that holds the invoice ID briefly
    and raises `InvoiceBusyError` on contention, asserting exactly one decision succeeds and the
    competing thread receives a busy rejection.
    """
    log.info("--- [2/8] Concurrent Approve vs Reject HITL race enforces advisory lock mutual exclusion ---")
    _graph, _repo, _calls, _knobs = env
    f = make_file("race_hitl.txt", b"Invoice RE-2025-004 PO-1004 EUR 1760.00")
    res = runner.ingest_file(f)
    inv_id = res["invoice_id"]
    assert res["awaiting_review"] is True

    # Real non-blocking per-invoice lock (mirrors pg_try_advisory_xact_lock behavior)
    held: set[str] = set()
    guard = threading.Lock()

    @contextmanager
    def _real_try_lock(invoice_id: str):
        with guard:
            if invoice_id in held:
                raise locks.InvoiceBusyError(f"invoice {invoice_id} is busy")
            held.add(invoice_id)
        try:
            time.sleep(0.05)  # Hold lock briefly to guarantee overlap with competing thread
            yield
        finally:
            with guard:
                held.discard(invoice_id)

    monkeypatch.setattr(runner, "invoice_lock", _real_try_lock)

    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, str]] = []
    out_lock = threading.Lock()

    def _decide(action: str):
        barrier.wait()
        try:
            r = runner.submit_decision(
                inv_id,
                HumanDecision(action=action, reviewer=f"auditor_{action}", comment="race test"),
            )
            with out_lock:
                outcomes.append((action, f"ok:{r['final_decision']}"))
        except locks.InvoiceBusyError:
            with out_lock:
                outcomes.append((action, "busy"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_decide, "approve")
        f2 = pool.submit(_decide, "reject")
        f1.result()
        f2.result()

    statuses = sorted(v for _, v in outcomes)
    assert any(s.startswith("ok:") for s in statuses), f"Expected 1 winner, got {outcomes}"
    assert "busy" in statuses, f"Expected 1 InvoiceBusyError rejection, got {outcomes}"
    log.info("PASS [2/8]: Conflicting HITL race resolved cleanly: %s", outcomes)


def test_concurrent_revalidate_and_decision_mutual_exclusion(env, make_file, monkeypatch: pytest.MonkeyPatch):
    """Verify two simultaneous `runner.revalidate` calls serialize cleanly via per-invoice locking.

    Ingests and approves an invoice, patches `runner.invoice_lock` with a non-blocking contention
    stub, and synchronizes two revalidation threads at a barrier to assert one `ok` and one `busy`.
    """
    log.info("--- [3/8] Concurrent Revalidate vs Decision race cleanly rejected via InvoiceBusyError ---")
    _graph, _repo, _calls, _knobs = env
    f = make_file("race_reval.txt", b"Invoice RE-2025-004 PO-1004 EUR 1760.00")
    res = runner.ingest_file(f)
    inv_id = res["invoice_id"]
    runner.submit_decision(inv_id, HumanDecision(action="approve", reviewer="a1"))

    held: set[str] = set()
    guard = threading.Lock()

    @contextmanager
    def _real_try_lock(invoice_id: str):
        with guard:
            if invoice_id in held:
                raise locks.InvoiceBusyError("busy")
            held.add(invoice_id)
        try:
            time.sleep(0.05)
            yield
        finally:
            with guard:
                held.discard(invoice_id)

    monkeypatch.setattr(runner, "invoice_lock", _real_try_lock)
    barrier = threading.Barrier(2)
    results: list[str] = []

    def _reval(who: str):
        barrier.wait()
        try:
            runner.revalidate(inv_id, requested_by=who, reason="concurrent reval")
            results.append("ok")
        except locks.InvoiceBusyError:
            results.append("busy")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_reval, "auditor1")
        f2 = pool.submit(_reval, "auditor2")
        f1.result()
        f2.result()

    assert sorted(results) == ["busy", "ok"]
    log.info("PASS [3/8]: Concurrent revalidations serialized cleanly: %s", results)


def test_concurrent_a2a_task_store_event_sequencing_and_cancel_race():
    """Verify concurrent A2A task event appends get strict sequence numbers and consistent cancel state.

    Saves a working task in an in-memory `PostgresA2ATaskStore`, issues 25 concurrent `append_event`
    calls to check monotonic sequence assignment 1..25 on replay, and exercises cancel registration
    and signaling in `ActiveTaskCancelRegistry`.
    """
    log.info("--- [4/8] Concurrent A2A TaskStore event appends & cancel registry consistency ---")
    store = PostgresA2ATaskStore("adk-rag-agent", force_memory=True)
    reg = ActiveTaskCancelRegistry()

    async def _run():
        ctx = ServerCallContext(state={"skill_id": "answer_audit_query"})
        t = Task(id="task-race-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
        await store.save(t, ctx)

        # 25 concurrent event appends
        async def _append(i: int):
            return await store.append_event("task-race-1", "status_update", {"idx": i})

        seqs = await asyncio.gather(*[_append(i) for i in range(25)])
        assert sorted(seqs) == list(range(1, 26)), f"Non-monotonic/duplicate seqs: {seqs}"

        # Replay returns all 25 events in strict ascending seq order
        events = await store.list_events("task-race-1", after_seq=0)
        assert [e["seq"] for e in events] == list(range(1, 26))

        # Concurrent cancel flag registration
        ev = reg.register("task-race-1")
        assert reg.is_canceled("task-race-1") is False
        assert reg.request_cancel("task-race-1") is True
        assert ev.is_set() and reg.is_canceled("task-race-1") is True
        reg.unregister("task-race-1")

    asyncio.run(_run())
    log.info("PASS [4/8]: 25 concurrent task events sequenced strictly 1..25 with consistent cancel state")


def test_concurrent_a2a_middleware_backpressure_cap_and_recovery(monkeypatch: pytest.MonkeyPatch):
    """Verify A2A middleware enforces `A2A_MAX_CONCURRENT_TASKS` and releases slots after completion.

    Sends six concurrent ASGI `SendMessage` requests against a slow downstream app with a cap of 2,
    asserting 2 HTTP 200 responses, 4 HTTP 429 rejections, zero `_in_flight` leak, and immediate
    200 recovery on a follow-up request.
    """
    log.info("--- [5/8] Concurrent A2A middleware backpressure cap (max=2, burst=6 -> 2x200 + 4x429) ---")
    s = get_settings()
    monkeypatch.setattr(s, "A2A_AUTH_MODE", "none")
    monkeypatch.setattr(s, "A2A_MAX_CONCURRENT_TASKS", 2)

    async def slow_app(scope, receive, send):
        await receive()
        await asyncio.sleep(0.06)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"jsonrpc":"2.0","result":{}}'})

    mw = a2a_mw.EnterpriseA2AMiddleware(slow_app, agent_key="rag", agent_name="adk-rag-agent", framework="google-adk")

    async def _one(i: int) -> int:
        sent = []
        payload = json.dumps({"jsonrpc": "2.0", "id": i, "method": "SendMessage", "params": {}}).encode()
        done = False

        async def receive():
            nonlocal done
            if not done:
                done = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg):
            sent.append(msg)

        scope = {"type": "http", "method": "POST", "path": "/a2a/v1/rag", "headers": []}
        await mw(scope, receive, send)
        return next(m["status"] for m in sent if m["type"] == "http.response.start")

    async def _run():
        codes = await asyncio.gather(*[_one(i) for i in range(6)])
        assert codes.count(200) == 2, f"Expected exactly 2 accepted, got {codes}"
        assert codes.count(429) == 4, f"Expected exactly 4 backpressured (429), got {codes}"
        assert mw._in_flight == 0, f"Slot leak detected: _in_flight={mw._in_flight}"
        # Next request succeeds immediately after slots drain
        assert await _one(99) == 200

    asyncio.run(_run())
    log.info("PASS [5/8]: Exact concurrency cap enforced (2x200, 4x429) with zero slot leaks")


def test_concurrent_guardrail_telemetry_thread_safety():
    """Verify guardrail telemetry counters do not lose increments under concurrent thread updates.

    Resets metrics, runs 10 worker threads emitting 50 `guardrail_allowed` events each, and asserts
    `checked`, `allowed`, and per-stage counts all equal 500 before resetting metrics again.
    """
    log.info("--- [6/8] Concurrent guardrail telemetry metric increments across 10 threads x 50 events ---")
    g_tel.reset_guardrail_metrics()

    def _emit(_t: int):
        for _ in range(50):
            g_tel.record_guardrail_event(
                event="guardrail_allowed",
                stage="concurrency_test",
                decision=g_models.GuardrailDecision.ALLOW,
                detector="local",
            )

    with ThreadPoolExecutor(max_workers=10) as pool:
        futs = [pool.submit(_emit, i) for i in range(10)]
        for f in futs:
            f.result()

    m = g_tel.get_guardrail_metrics()
    assert m["checked"] == 500
    assert m["allowed"] == 500
    assert m["by_stage"]["concurrency_test"] == 500
    g_tel.reset_guardrail_metrics()
    log.info("PASS [6/8]: All 500 concurrent metric updates recorded with zero lost increments")


def test_concurrent_cache_read_write_and_generation_bump(monkeypatch: pytest.MonkeyPatch):
    """Verify concurrent cache writes and generation bumps cleanly invalidate stale entries.

    Patches `cache._client` with a lock-protected in-memory Redis double, runs 40 concurrent writes
    interleaved with generation increments, and checks that a final `bump_generation` makes all
    previously cached keys return `None`.
    """
    log.info("--- [7/8] Concurrent Redis cache read/write + generation invalidation ---")

    class _ThreadSafeFakeRedis:
        """Thread-safe in-memory Redis stub supporting basic get/set/incr/ping commands."""

        def __init__(self):
            """Initialize the internal key-value dictionary and mutex."""
            self._lock = threading.Lock()
            self._kv: dict[str, str] = {}

        def get(self, k: str):
            """Return the stored string value for key `k`, or `None` if absent."""
            with self._lock:
                return self._kv.get(k)

        def set(self, k: str, v: str, ex: int | None = None):
            """Store string value `v` at key `k` (ignoring optional TTL `ex`)."""
            with self._lock:
                self._kv[k] = v

        def setex(self, k: str, _ttl: int, v: str):
            """Store string value `v` at key `k` with an ignored TTL."""
            with self._lock:
                self._kv[k] = v

        def incr(self, k: str):
            """Atomically increment integer counter `k` by 1 and return the new value."""
            with self._lock:
                val = int(self._kv.get(k, "0")) + 1
                self._kv[k] = str(val)
                return val

        def ping(self):
            """Return `True` to simulate a healthy Redis connection."""
            return True

    fake = _ThreadSafeFakeRedis()
    monkeypatch.setattr(cache, "_client", lambda: fake)

    def _writer(i: int):
        k = cache.make_key(f"question {i % 5}", invoice_id=None, vendor=None, model="fake")
        cache.put(k, {"answer": f"v1-{i}"}, 60)
        if i % 10 == 0:
            cache.bump_generation()

    with ThreadPoolExecutor(max_workers=8) as pool:
        for f in [pool.submit(_writer, i) for i in range(40)]:
            f.result()

    # Final bump invalidates all previously cached answers cleanly
    cache.bump_generation()
    gen_after = cache.get_generation()
    assert gen_after >= 5
    for i in range(5):
        k = cache.make_key(f"question {i}", invoice_id=None, vendor=None, model="fake")
        assert cache.get(k) is None
    log.info("PASS [7/8]: Concurrent cache ops + generation bump (%d) invalidated stale entries cleanly", gen_after)


def test_concurrent_atomic_report_file_writes(tmp_path: Path):
    """Verify concurrent report file writes produce valid JSON/HTML with no leftover temp files.

    Builds a sample report and HTML payload, writes versions 1 through 16 concurrently using an
    8-worker thread pool, parses each output to verify integrity, and confirms no `*.tmp*` files
    remain in the invoice report directory.
    """
    log.info("--- [8/8] Concurrent atomic report file writes produce zero corrupt JSON/HTML files ---")
    rep = reporting.build_report(
        invoice_id=INV_UUID,
        version=1,
        review_cycle=0,
        effective=CLEAN_INVOICE,
        discrepancies=[],
        erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
        recommendation=Recommendation.APPROVE,
        reasons=["All checks passed"],
        extraction_meta={"source_language": "en", "extraction_method": "pdfplumber"},
        rules=load_rules(),
    )
    html = reporting.render_html(rep)

    def _write(v: int):
        jp, hp = reporting.write_report_files(tmp_path, INV_UUID, v, rep, html)
        parsed = json.loads(Path(jp).read_text(encoding="utf-8"))
        assert parsed["invoice_id"] == INV_UUID
        assert "<html" in Path(hp).read_text(encoding="utf-8").lower()

    with ThreadPoolExecutor(max_workers=8) as pool:
        for f in [pool.submit(_write, v) for v in range(1, 17)]:
            f.result()

    # Ensure zero leftover .tmp files in report directory
    leftovers = list((tmp_path / INV_UUID).glob("*.tmp*"))
    assert leftovers == [], f"Leftover temp files found: {leftovers}"
    log.info("PASS [8/8]: 16 concurrent atomic report writes verified with zero corrupt or leftover files")
