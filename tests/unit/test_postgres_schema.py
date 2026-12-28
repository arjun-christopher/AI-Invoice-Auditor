"""Unit & static schema tests for PostgreSQL DDL, Roles/Grants, Config DSNs,
Connection Pools, Advisory Locks, and Repository Helpers (Spec 6.2 & 3.4).

Verifies (offline, no live DB required — live DB tests run in tests/integration/test_postgres_live.py):
  1. All 5 PostgreSQL initdb scripts exist in ordered sequence (00_roles -> 10_erp ->
     15_erp_seed -> 20_audit -> 90_grants) with zero hardcoded secrets.
  2. Three schemas in one database: `agent` (owned by agent_app), `erp`, `audit`.
  3. Three least-privilege roles:
     - agent_app: read/write audit, owns agent, REVOKE ALL ON SCHEMA erp (Spec 3.4!)
     - erp_service: SELECT-only on erp
     - audit_reader: SELECT-only on audit, default_transaction_read_only=on, statement_timeout=5s
  4. Audit schema design rules (Spec 6.2):
     - Separate `audit.invoice_line_items` table with FK to `audit.invoice_audit`
     - Money columns use NUMERIC (never FLOAT/DOUBLE)
     - Date/time columns use DATE / TIMESTAMPTZ
     - Complete raw extracted text retained (`raw_text TEXT`)
     - Partial unique checksum index `ux_invoice_checksum_active` WHERE status <> 'failed'
     - Append-only triggers (`forbid_mutation`) on human_feedback, reports, discrepancies, file_events
     - `touch_updated_at` trigger on `invoice_audit`
     - `audit.v_invoice_summary` view
  5. config/config.py Settings fail-fast on missing secrets & safe URL-encoded DSNs.
  6. integrations/pool.py uninitialized guards & integrations/locks.py advisory lock behavior.
  7. integrations/repositories.py pure helpers (_value_at, new_decision_id).

Grouped log output: tests/unit/test_postgres_schema.log
"""
from __future__ import annotations

import logging
import re
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from pydantic import ValidationError

from config.config import Settings
from integrations import locks, pool, repositories
from tests.conftest import CLEAN_INVOICE
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_postgres_schema")

ROOT = Path(__file__).resolve().parents[2]
INITDB_DIR = ROOT / "deploy" / "postgres" / "initdb"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture schema, pool, and lock test logs into a per-module log file."""
    with capture_logs_to(__file__, logger_names=("test_postgres_schema", "integrations.pool", "integrations.locks")) as path:
        log.info("=== START: PostgreSQL Schema, Roles, Grants, Pool & Lock Unit Tests ===")
        yield path
        log.info("=== END: PostgreSQL Schema, Roles, Grants, Pool & Lock Unit Tests ===")


def test_initdb_scripts_order_and_no_hardcoded_secrets():
    """Verify all 5 PostgreSQL initdb scripts exist in numeric order with no literal passwords."""
    log.info("--- [1/7] PostgreSQL initdb script ordering and secret hygiene ---")
    expected = ["00_roles.sh", "10_erp_schema.sql", "15_erp_seed.sh", "20_audit_schema.sql", "90_grants.sh"]
    found = sorted(p.name for p in INITDB_DIR.iterdir() if p.is_file())
    log.info("  found initdb scripts: %s", found)
    assert found == expected

    for name in expected:
        text = (INITDB_DIR / name).read_text(encoding="utf-8")
        # Passwords must come from env vars, never literal hardcoded passwords
        assert not re.search(r"PASSWORD\s+'[^']{4,}'", text, re.IGNORECASE), f"Literal password in {name}"
    log.info("PASS [1/7]: All 5 ordered initdb scripts verified with zero hardcoded passwords")


def test_roles_and_grants_enforce_least_privilege_and_erp_boundary():
    """Verify ``00_roles.sh`` and ``90_grants.sh`` enforce schema ownership and role isolation.

    Checks creation of ``agent``, ``erp``, and ``audit`` schemas, read-only and timeout
    defaults on ``audit_reader``, and revocation of ``erp`` schema privileges from ``agent_app``.
    """
    log.info("--- [2/7] 00_roles.sh & 90_grants.sh enforce 3 schemas, 3 roles, and Spec 3.4 ERP boundary ---")
    roles_sql = (INITDB_DIR / "00_roles.sh").read_text(encoding="utf-8")
    grants_sql = (INITDB_DIR / "90_grants.sh").read_text(encoding="utf-8")

    for snippet in (
        "CREATE SCHEMA agent AUTHORIZATION",
        "CREATE SCHEMA erp;",
        "CREATE SCHEMA audit;",
        "REVOKE ALL ON SCHEMA public FROM PUBLIC;",
        "default_transaction_read_only = on;",
        "statement_timeout = '5s';",
    ):
        assert snippet in roles_sql, f"Missing in 00_roles.sh: {snippet}"

    for snippet in (
        'GRANT SELECT ON ALL TABLES IN SCHEMA erp TO :"erp_user";',
        'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA audit TO :"agent_user";',
        'GRANT SELECT ON ALL TABLES IN SCHEMA audit TO :"reader_user";',
        'REVOKE ALL ON SCHEMA erp FROM :"agent_user";',
    ):
        assert snippet in grants_sql, f"Missing in 90_grants.sh: {snippet}"
    log.info("PASS [2/7]: Least-privilege DB roles, read-only reader role, and ERP schema isolation verified")


def test_erp_schema_tables_keys_and_seed_script():
    """Verify ``10_erp_schema.sql`` uses exact NUMERIC types and ``15_erp_seed.sh`` loads JSON fixtures."""
    log.info("--- [3/7] 10_erp_schema.sql & 15_erp_seed.sh structure ---")
    erp_sql = (INITDB_DIR / "10_erp_schema.sql").read_text(encoding="utf-8")
    seed_sh = (INITDB_DIR / "15_erp_seed.sh").read_text(encoding="utf-8")

    for tbl in ("erp.vendors", "erp.skus", "erp.purchase_orders", "erp.po_line_items"):
        assert f"CREATE TABLE {tbl}" in erp_sql
    assert "FLOAT" not in erp_sql.upper() and "DOUBLE" not in erp_sql.upper()
    assert "NUMERIC(14,4)" in erp_sql and "NUMERIC(12,3)" in erp_sql and "NUMERIC(6,2)" in erp_sql
    for fn in ("vendors.json", "sku_master.json", "po_records.json"):
        assert fn in seed_sh
    log.info("PASS [3/7]: ERP schema tables, NUMERIC precision, and JSON seed loader verified")


def test_audit_schema_enforces_spec_6_2_capabilities():
    """Verify ``20_audit_schema.sql`` defines all required tables, view, types, indexes, and triggers.

    Checks exact NUMERIC/DATE/TEXT/JSONB column types, the partial unique active checksum index,
    four append-only mutation-blocking triggers, and the ``updated_at`` touch trigger.
    """
    log.info("--- [4/7] 20_audit_schema.sql: tables, NUMERIC/DATE/JSONB, raw_text, partial unique, append-only triggers, view ---")
    audit_sql = (INITDB_DIR / "20_audit_schema.sql").read_text(encoding="utf-8")

    for tbl in (
        "CREATE TABLE audit.invoice_audit",
        "CREATE TABLE audit.file_events",
        "CREATE TABLE audit.invoice_line_items",
        "CREATE TABLE audit.reports",
        "CREATE TABLE audit.discrepancies",
        "CREATE TABLE audit.human_feedback",
        "CREATE VIEW audit.v_invoice_summary",
    ):
        assert tbl in audit_sql, f"Missing: {tbl}"

    # Spec 6.2 data types & capabilities
    assert "FLOAT" not in audit_sql.upper() and "DOUBLE" not in audit_sql.upper()
    assert "raw_text                TEXT" in audit_sql
    assert "invoice_date            DATE" in audit_sql
    assert "total_amount            NUMERIC(14,2)" in audit_sql
    assert "extras                  JSONB" in audit_sql
    assert "CREATE UNIQUE INDEX ux_invoice_checksum_active" in audit_sql
    assert "WHERE status <> 'failed'" in audit_sql

    # All 4 append-only triggers + updated_at trigger
    for trg in (
        "trg_feedback_append_only BEFORE UPDATE OR DELETE ON audit.human_feedback",
        "trg_reports_append_only  BEFORE UPDATE OR DELETE ON audit.reports",
        "trg_discrep_append_only  BEFORE UPDATE OR DELETE ON audit.discrepancies",
        "trg_events_append_only   BEFORE UPDATE OR DELETE ON audit.file_events",
        "trg_invoice_touch BEFORE UPDATE ON audit.invoice_audit",
    ):
        assert trg in audit_sql, f"Missing trigger: {trg}"
    log.info("PASS [4/7]: Audit schema satisfies every Spec 6.2 requirement and append-only trigger invariant")


def test_settings_dsn_encoding_and_fail_fast_on_missing_secrets(monkeypatch: pytest.MonkeyPatch):
    """Verify ``Settings`` URL-encodes DSN credentials, loads env overrides, and fails fast if unset.

    Tests special-character password percent-encoding, ``SecretStr`` repr masking, empty defaults
    for optional model overrides, full environment loading, and ``ValidationError`` on missing keys.
    """
    log.info("--- [5/7] config/config.py Settings: safe DSN encoding, env-only models, and fail-fast on missing values ---")
    for env_key in ("LLM_CHAT_FALLBACKS", "EMBEDDING_EVAL_MODEL", "RERANK_MODEL"):
        monkeypatch.delenv(env_key, raising=False)

    s = Settings(
        POSTGRES_HOST="postgres",
        POSTGRES_PORT=5432,
        POSTGRES_DB="invoice_auditor",
        AGENT_DB_USER="agent_app",
        AGENT_DB_PASSWORD="a@b/c:d#1",  # type: ignore[arg-type]
        READER_DB_USER="audit_reader",
        READER_DB_PASSWORD="r@e/a:d#2",  # type: ignore[arg-type]
        AWS_REGION_NAME="us-east-1",
        LLM_REASONING_MODEL="fake",
        LLM_TRANSLATION_MODEL="fake",
        LLM_RAG_MODEL="fake",
        LLM_FAST_MODEL="fake",
        EMBEDDING_MODEL="fake",
    )
    assert "a%40b%2Fc%3Ad%231" in s.agent_dsn and s.agent_dsn.endswith("@postgres:5432/invoice_auditor")
    assert "r%40e%2Fa%3Ad%232" in s.reader_dsn
    # SecretStr hides password in repr
    assert "a@b/c:d#1" not in repr(s.AGENT_DB_PASSWORD)
    # Optional model overrides default to empty string (no hardcoded Bedrock model IDs in config.py)
    assert s.LLM_CHAT_FALLBACKS == ""
    assert s.EMBEDDING_EVAL_MODEL == ""
    assert s.RERANK_MODEL == ""

    # All required values & optional model overrides load cleanly from environment variables
    env_values = {
        "POSTGRES_DB": "env_db",
        "AGENT_DB_USER": "env_agent",
        "AGENT_DB_PASSWORD": "env_agent_pw",
        "READER_DB_USER": "env_reader",
        "READER_DB_PASSWORD": "env_reader_pw",
        "AWS_REGION_NAME": "us-east-1",
        "LLM_REASONING_MODEL": "bedrock/env-reasoning",
        "LLM_TRANSLATION_MODEL": "bedrock/env-translation",
        "LLM_RAG_MODEL": "bedrock/env-rag",
        "LLM_FAST_MODEL": "bedrock/env-fast",
        "LLM_CHAT_FALLBACKS": "bedrock/env-fb1,bedrock/env-fb2",
        "EMBEDDING_MODEL": "bedrock/env-embed",
        "EMBEDDING_EVAL_MODEL": "bedrock/env-eval-embed",
    }
    for k, v in env_values.items():
        monkeypatch.setenv(k, v)
    from_env = Settings()  # type: ignore[call-arg]
    assert from_env.LLM_FAST_MODEL == "bedrock/env-fast"
    assert from_env.LLM_CHAT_FALLBACKS == "bedrock/env-fb1,bedrock/env-fb2"
    assert from_env.EMBEDDING_EVAL_MODEL == "bedrock/env-eval-embed"

    # Missing LLM_FAST_MODEL alone fails fast with ValidationError
    monkeypatch.delenv("LLM_FAST_MODEL", raising=False)
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]

    # Missing all required secrets/models fails immediately with ValidationError
    for env_key in ("POSTGRES_DB", "AGENT_DB_USER", "AGENT_DB_PASSWORD", "READER_DB_USER", "READER_DB_PASSWORD",
                    "AWS_REGION_NAME", "LLM_REASONING_MODEL", "LLM_TRANSLATION_MODEL", "LLM_RAG_MODEL",
                    "LLM_FAST_MODEL", "EMBEDDING_MODEL"):
        monkeypatch.delenv(env_key, raising=False)
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]
    log.info("PASS [5/7]: Settings DSN encoding, SecretStr masking, env-only models, and fail-fast validation verified")


def test_pool_guards_and_advisory_lock_acquire_busy_release(monkeypatch: pytest.MonkeyPatch):
    """Verify uninitialized pool guards and PostgreSQL advisory lock acquire/unlock/busy behavior.

    Confirms pool getters raise ``RuntimeError`` and ``ping()`` returns ``False`` before
    initialization, then uses a fake pool/connection to verify ``locks.invoice_lock()``
    acquires and releases the lock or raises ``InvoiceBusyError`` when contested.
    """
    log.info("--- [6/7] integrations/pool.py guards & integrations/locks.py advisory lock lifecycle ---")
    monkeypatch.setattr(pool, "_agent", None)
    monkeypatch.setattr(pool, "_checkpointer", None)
    monkeypatch.setattr(pool, "_reader", None)

    with pytest.raises(RuntimeError, match="init_pools"):
        pool.get_agent_pool()
    with pytest.raises(RuntimeError, match="init_pools"):
        pool.get_checkpointer_pool()
    with pytest.raises(RuntimeError, match="init_pools"):
        pool.get_reader_pool()
    assert pool.ping() is False

    # Advisory lock acquire, unlock, and busy collision
    events: list[str] = []
    lock_available = {"ok": True}

    class FakeConn:
        autocommit = False

        def execute(self, sql: str, params=()):
            if "pg_try_advisory_lock" in sql:
                events.append(f"try:{params[0]}")
                return type("R", (), {"fetchone": lambda _s: {"ok": lock_available["ok"]}})()
            if "pg_advisory_unlock" in sql:
                events.append(f"unlock:{params[0]}")
            return None

    class FakePool:
        @contextmanager
        def connection(self):
            yield FakeConn()

    monkeypatch.setattr(locks, "get_agent_pool", lambda: FakePool())
    with locks.invoice_lock("inv-1"):
        events.append("inside")
    assert events == ["try:invoice:inv-1", "inside", "unlock:invoice:inv-1"]

    lock_available["ok"] = False
    with pytest.raises(locks.InvoiceBusyError, match="inv-1"):
        with locks.invoice_lock("inv-1"):
            pass
    log.info("PASS [6/7]: Pool uninitialized guards and advisory lock acquire/unlock/busy paths verified")


def test_repository_pure_helpers():
    """Verify ``_value_at()`` dotted/indexed lookup behavior and ``new_decision_id()`` UUID format."""
    log.info("--- [7/7] integrations/repositories.py pure helpers (_value_at, new_decision_id) ---")
    assert repositories._value_at(CLEAN_INVOICE, "header.total_amount") == "1760.00"
    assert repositories._value_at(CLEAN_INVOICE, "line_items[2].unit_price") == "10.00"
    assert repositories._value_at(CLEAN_INVOICE, "line_items[99].unit_price") is None
    assert repositories._value_at(CLEAN_INVOICE, "invalid.path") is None
    assert repositories._value_at(None, "header.total_amount") is None
    did = repositories.new_decision_id()
    assert str(uuid.UUID(did)) == did
    log.info("PASS [7/7]: Repository helper functions verified")
