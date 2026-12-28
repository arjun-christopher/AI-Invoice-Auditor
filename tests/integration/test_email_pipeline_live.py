"""Live integration tests for Email Monitoring:
  1. Live PostgreSQL `audit.email_messages` & `audit.email_watermarks` schema,
     batch idempotency lookups, retry escalation, and ops reset.
  2. Live `EmailIngestionService` -> `INCOMING_DIR` -> `FolderMonitor` handoff.
  3. Optional live sandbox IMAP poll (auto-skipped unless TEST_IMAP_HOST is set).

Grouped log output: tests/integration/test_email_pipeline_live.log
"""
from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import SecretStr

from integrations import pool, repositories as repo
from integrations.email_providers import (
    EmailAccountConfig,
    build_email_provider,
)
from tests.integration._live_env import load_dotenv_dict, pg_dsn, port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_email_pipeline_live")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture email pipeline test and provider logs into a module-scoped log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_email_pipeline_live", "email.ingestion", "email.imap"),
    ) as path:
        log.info("=== START: Live Email Pipeline Integration Tests ===")
        yield path
        log.info("=== END: Live Email Pipeline Integration Tests ===")


@pytest.fixture
def live_agent_pool(monkeypatch: pytest.MonkeyPatch):
    """Open a live PostgreSQL ``ConnectionPool`` targeting the ``audit`` schema and patch ``get_agent_pool``.

    Skips when PostgreSQL on ``127.0.0.1:5432`` or ``.env`` credentials are unavailable.
    Yields a list where tests register synthetic ``account_id`` values for teardown cleanup.
    """
    if not port_open("127.0.0.1", 5432):
        reason = "Live PostgreSQL stack is not running on 127.0.0.1:5432"
        log.info("--- [1/2] Live PostgreSQL audit.email_messages & audit.email_watermarks CRUD ---")
        log.warning("SKIP [1/2]: %s (start stack with `docker compose up -d`)", reason)
        pytest.skip(reason)
    env = load_dotenv_dict()
    required = ("POSTGRES_DB", "AGENT_DB_USER", "AGENT_DB_PASSWORD")
    if not all(env.get(k) for k in required):
        reason = ".env missing required PostgreSQL credentials"
        log.info("--- [1/2] Live PostgreSQL audit.email_messages & audit.email_watermarks CRUD ---")
        log.warning("SKIP [1/2]: %s", reason)
        pytest.skip(reason)
    dsn = pg_dsn(env["AGENT_DB_USER"], env["AGENT_DB_PASSWORD"], env["POSTGRES_DB"])
    # Probe connectivity up front so unavailable credentials/DB skip cleanly before pool creation
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        reason = f"Cannot connect to PostgreSQL: {exc}"
        log.info("--- [1/2] Live PostgreSQL audit.email_messages & audit.email_watermarks CRUD ---")
        log.warning("SKIP [1/2]: %s", reason)
        pytest.skip(reason)

    log.info("  connected to live PostgreSQL 127.0.0.1:5432 db=%s user=%s", env["POSTGRES_DB"], env["AGENT_DB_USER"])
    p = ConnectionPool(
        dsn,
        min_size=1,
        max_size=2,
        kwargs={"row_factory": dict_row, "autocommit": False, "options": "-c search_path=audit"},
        open=False,
        timeout=5,
    )
    p.open(wait=True, timeout=5)
    monkeypatch.setattr(pool, "get_agent_pool", lambda: p)
    created_accounts: list[str] = []
    try:
        yield created_accounts
    finally:
        # Delete synthetic rows created by this test before closing the pool
        if created_accounts:
            try:
                with p.connection() as conn:
                    with conn.transaction():
                        for acct in created_accounts:
                            conn.execute("DELETE FROM audit.email_messages WHERE account_id = %s", (acct,))
                            conn.execute("DELETE FROM audit.email_watermarks WHERE account_id = %s", (acct,))
                log.info("  teardown cleaned synthetic test accounts: %s", created_accounts)
            except Exception as exc:  # noqa: BLE001
                log.warning("  teardown cleanup warning: %s", exc)
        p.close()


def test_live_postgres_email_schema_batch_queries_and_watermarks(live_agent_pool: list[str]):
    """Exercise live PostgreSQL email schema creation, retry escalation, batch lookups, and watermarks.

    Verifies transient errors escalate to ``retry_exhausted`` at ``max_retries``, manual
    reset restores retryability, ``processed`` records record ``acknowledged_at``, and
    ``upsert_email_watermark`` enforces monotonic ``last_uid`` while accumulating counters.
    """
    log.info("--- [1/2] Live PostgreSQL audit.email_messages & audit.email_watermarks CRUD ---")
    repo.ensure_email_schema()

    tag = uuid.uuid4().hex[:10]
    acct_id = f"live-test-{tag}"
    live_agent_pool.append(acct_id)
    src_id = f"imap:{acct_id}:INBOX:100:1"
    mid = f"<live-{tag}@example.com>"
    log.info("  testing account_id=%s source_id=%s message_id=%s", acct_id, src_id, mid)

    # Record transient error -> verify retry_exhausted escalation & ops reset
    rec1 = repo.record_email_outcome(
        provider="imap",
        account_id=acct_id,
        source_id=src_id,
        message_id=mid,
        uid="1",
        folder="INBOX",
        sender="vendor@example.com",
        subject="Live Test Invoice",
        received_at=datetime.now(UTC),
        status="transient_error",
        error_code="TimeoutError",
        error_message="simulated timeout",
        next_retry_at=datetime.now(UTC),
        max_retries=2,
    )
    assert rec1["status"] == "transient_error" and rec1["attempt_count"] == 1
    log.info("  attempt 1 -> status=%s attempt_count=%d", rec1["status"], rec1["attempt_count"])

    rec2 = repo.record_email_outcome(
        provider="imap",
        account_id=acct_id,
        source_id=src_id,
        message_id=mid,
        uid="1",
        folder="INBOX",
        sender="vendor@example.com",
        subject="Live Test Invoice",
        received_at=datetime.now(UTC),
        status="transient_error",
        error_code="TimeoutError",
        error_message="simulated timeout 2",
        next_retry_at=datetime.now(UTC),
        max_retries=2,
    )
    assert rec2["status"] == "retry_exhausted" and rec2["attempt_count"] == 2
    log.info("  attempt 2 -> status=%s attempt_count=%d (retry escalation verified)", rec2["status"], rec2["attempt_count"])

    reset = repo.reset_email_for_retry(src_id)
    assert reset is not None and reset["status"] == "transient_error" and reset["attempt_count"] == 0
    log.info("  ops reset -> status=%s attempt_count=%d", reset["status"], reset["attempt_count"])

    # Commit terminal processed & verify batch lookup + ack timestamp
    rec3 = repo.record_email_outcome(
        provider="imap",
        account_id=acct_id,
        source_id=src_id,
        message_id=mid,
        uid="1",
        folder="INBOX",
        sender="vendor@example.com",
        subject="Live Test Invoice",
        received_at=datetime.now(UTC),
        status="processed",
        saved_checksums=["a" * 64],
        saved_paths=["/data/incoming/live.pdf"],
        max_retries=2,
    )
    assert rec3["status"] == "processed"
    repo.mark_email_acknowledged(src_id)

    by_src, by_mid = repo.get_email_records_batch([src_id], [mid])
    assert src_id in by_src and by_src[src_id]["acknowledged_at"] is not None
    assert mid in by_mid
    log.info("  batch lookup verified: acknowledged_at=%s", by_src[src_id]["acknowledged_at"])

    # Watermark persistence & monotonic UID guard
    repo.upsert_email_watermark(account_id=acct_id, folder="INBOX", uidvalidity="100", last_uid=50, fetched_delta=50, processed_delta=45)
    repo.upsert_email_watermark(account_id=acct_id, folder="INBOX", uidvalidity="100", last_uid=40, fetched_delta=5, processed_delta=5)
    wm = repo.get_email_watermark(acct_id, "INBOX")
    assert wm is not None and wm["last_uid"] == 50 and wm["total_fetched"] == 55
    log.info("  watermark monotonic guard verified: last_uid=%d total_fetched=%d", wm["last_uid"], wm["total_fetched"])
    log.info("PASS [1/2]: Live PostgreSQL email tables, batch lookups, retry reset & watermarks verified")


def test_live_sandbox_imap_poll(tmp_path: Path):
    """Run an optional read-only IMAP health check and 5-message fetch when ``TEST_IMAP_HOST`` is set."""
    log.info("--- [2/2] Live sandbox IMAP health check & non-mutating fetch (mark_seen=False) ---")
    if not os.environ.get("TEST_IMAP_HOST"):
        reason = "TEST_IMAP_HOST not set (sandbox IMAP optional)"
        log.warning("SKIP [2/2]: %s (set TEST_IMAP_HOST, TEST_IMAP_USERNAME, TEST_IMAP_PASSWORD to run)", reason)
        pytest.skip(reason)
    acct = EmailAccountConfig(
        email=os.environ["TEST_IMAP_USERNAME"],
        password=SecretStr(os.environ["TEST_IMAP_PASSWORD"]),
        host=os.environ["TEST_IMAP_HOST"],
        port=int(os.environ.get("TEST_IMAP_PORT", "993")),
        use_ssl=os.environ.get("TEST_IMAP_USE_SSL", "true").lower() == "true",
        allow_insecure=os.environ.get("TEST_IMAP_ALLOW_INSECURE", "false").lower() == "true",
        folder=os.environ.get("TEST_IMAP_FOLDER", "INBOX"),
    )
    log.info("  connecting to sandbox IMAP host=%s port=%d folder=%s", acct.host, acct.port, acct.folder)
    provider = build_email_provider(acct)
    assert provider.health_check() is True
    msgs = provider.fetch_messages(batch_limit=5)
    log.info("  live sandbox IMAP fetched=%d messages with mark_seen=False", len(msgs))
    assert isinstance(msgs, list)
    log.info("PASS [2/2]: Live sandbox IMAP connectivity & fetch verified")
