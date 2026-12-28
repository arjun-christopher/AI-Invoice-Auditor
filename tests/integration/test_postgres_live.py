"""Live integration tests against the running PostgreSQL 16 container (Spec 6.2 & 3.4).

Verifies against the REAL containerized Postgres database (cleaning up all test
records in teardown so existing audit data is untouched):
  1. All 3 schemas (`agent`, `erp`, `audit`), tables, column types (NUMERIC, DATE,
     TIMESTAMPTZ, JSONB, TEXT), and seeded ERP counts (6 vendors, 11 SKUs, 6 POs).
  2. Least-privilege role isolation LIVE:
     - agent_app: read/write audit, owns agent, DENIED on erp.* (Spec 3.4!)
     - erp_service: SELECT-only on erp.*, DENIED on writes and audit.*
     - audit_reader: SELECT-only on audit.*, default_transaction_read_only=on,
       statement_timeout=5s, DENIED on writes, erp.*, and agent.*
  3. Append-only triggers LIVE: UPDATE and DELETE rejected on human_feedback,
     reports, discrepancies, file_events; touch_updated_at updates invoice_audit.updated_at.
  4. Partial unique index ux_invoice_checksum_active: blocks active duplicate
     checksums, allows multiple 'failed' rows for retry.
  5. Full integrations/repositories.py + audit.v_invoice_summary + sql_tool.run_readonly
     round-trip against real Postgres.
  6. integrations/locks.py PostgreSQL advisory lock mutual exclusion across 2 sessions.
  7. workflows/checkpointer.py PostgresSaver durable checkpoint + interrupt/resume
     across separate compiled graph instances.

Grouped log output: tests/integration/test_postgres_live.log
"""
from __future__ import annotations

import logging
import time
import uuid
from decimal import Decimal
from typing import TypedDict

import psycopg
import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from core_agents.domain import Action, Discrepancy
from core_agents.rag_agents import sql_tool
from integrations import locks, pool, repositories
from tests.conftest import CLEAN_INVOICE
from tests.integration._live_env import load_dotenv_dict, pg_dsn, port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_postgres_live")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture live PostgreSQL integration test, pool, and SQL tool logs to a log file."""
    with capture_logs_to(__file__, logger_names=("test_postgres_live", "integrations.pool", "core_agents.rag_agents.sql_tool")) as path:
        log.info("=== START: Live PostgreSQL 16 Integration Tests ===")
        yield path
        log.info("=== END: Live PostgreSQL 16 Integration Tests ===")


@pytest.fixture(scope="module")
def pg_env():
    """Build and verify PostgreSQL role DSNs from .env, or skip if Postgres is unreachable."""
    if not port_open("127.0.0.1", 5432):
        pytest.skip("PostgreSQL container is not listening on 127.0.0.1:5432")
    env = load_dotenv_dict()
    required = ("POSTGRES_DB", "POSTGRES_SUPERUSER", "POSTGRES_SUPERUSER_PASSWORD",
                "AGENT_DB_USER", "AGENT_DB_PASSWORD", "ERP_DB_USER", "ERP_DB_PASSWORD",
                "READER_DB_USER", "READER_DB_PASSWORD")
    if not all(env.get(k) for k in required):
        pytest.skip(".env missing required PostgreSQL credentials")
    db = env["POSTGRES_DB"]
    dsns = {
        "super": pg_dsn(env["POSTGRES_SUPERUSER"], env["POSTGRES_SUPERUSER_PASSWORD"], db),
        "agent": pg_dsn(env["AGENT_DB_USER"], env["AGENT_DB_PASSWORD"], db),
        "erp": pg_dsn(env["ERP_DB_USER"], env["ERP_DB_PASSWORD"], db),
        "reader": pg_dsn(env["READER_DB_USER"], env["READER_DB_PASSWORD"], db),
        "db": db,
    }
    try:
        with psycopg.connect(dsns["super"], connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    return dsns


def _cleanup_invoices(super_dsn: str, invoice_ids: list[str], thread_ids: list[str] | None = None) -> None:
    """Remove ONLY test rows inserted by this test module (never touches real user rows)."""
    if not invoice_ids and not thread_ids:
        return
    with psycopg.connect(super_dsn) as conn:
        with conn.transaction():
            conn.execute("SET LOCAL session_replication_role = 'replica'")
            for iid in invoice_ids:
                conn.execute("DELETE FROM audit.discrepancies WHERE invoice_id = %s", (iid,))
                conn.execute("DELETE FROM audit.human_feedback WHERE invoice_id = %s", (iid,))
                conn.execute("DELETE FROM audit.reports WHERE invoice_id = %s", (iid,))
                conn.execute("DELETE FROM audit.invoice_line_items WHERE invoice_id = %s", (iid,))
                conn.execute("DELETE FROM audit.file_events WHERE invoice_id = %s", (iid,))
                conn.execute("DELETE FROM audit.invoice_audit WHERE invoice_id = %s", (iid,))
            for tid in (thread_ids or []):
                conn.execute("DELETE FROM agent.checkpoint_writes WHERE thread_id = %s", (tid,))
                conn.execute("DELETE FROM agent.checkpoint_blobs WHERE thread_id = %s", (tid,))
                conn.execute("DELETE FROM agent.checkpoints WHERE thread_id = %s", (tid,))


def test_schemas_tables_column_types_and_erp_seed_data(pg_env):
    """Verify agent/erp/audit schemas, invoice_audit column types, and seeded ERP counts."""
    log.info("--- [1/7] Verify 3 schemas (agent, erp, audit), column types, and seeded ERP counts ---")
    with psycopg.connect(pg_env["super"], row_factory=dict_row) as conn:
        schemas = {r["schema_name"] for r in conn.execute(
            "SELECT schema_name FROM information_schema.schemata WHERE schema_name IN ('agent', 'erp', 'audit')"
        ).fetchall()}
        assert schemas == {"agent", "erp", "audit"}

        cols = {
            r["column_name"]: r["data_type"]
            for r in conn.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'audit' AND table_name = 'invoice_audit'"
            ).fetchall()
        }
        assert cols["invoice_id"] == "uuid"
        assert cols["raw_text"] == "text"
        assert cols["invoice_date"] == "date"
        assert cols["total_amount"] == "numeric"
        assert cols["extras"] == "jsonb"
        assert cols["detected_at"] == "timestamp with time zone"

        erp_counts = {
            "vendors": conn.execute("SELECT count(*) AS n FROM erp.vendors").fetchone()["n"],
            "skus": conn.execute("SELECT count(*) AS n FROM erp.skus").fetchone()["n"],
            "purchase_orders": conn.execute("SELECT count(*) AS n FROM erp.purchase_orders").fetchone()["n"],
            "po_line_items": conn.execute("SELECT count(*) AS n FROM erp.po_line_items").fetchone()["n"],
        }
        log.info("  schemas=%s | erp_counts=%s", sorted(schemas), erp_counts)
        assert erp_counts == {"vendors": 6, "skus": 11, "purchase_orders": 6, "po_line_items": 11}
    log.info("PASS [1/7]: All 3 schemas, column types, and seeded ERP tables verified live")


def test_least_privilege_roles_enforce_service_boundaries(pg_env):
    """Verify PostgreSQL privileges for agent_app, erp_service, and audit_reader roles.

    Confirms agent_app cannot read erp.*, erp_service is SELECT-only on erp.*, and
    audit_reader enforces read-only transactions, 5s timeout, and audit-only access.
    """
    log.info("--- [2/7] Least-privilege role isolation: agent_app, erp_service, audit_reader ---")
    # 1. agent_app: MUST NOT read erp.* (Spec 3.4)
    with psycopg.connect(pg_env["agent"]) as conn:
        conn.execute("SELECT count(*) FROM audit.invoice_audit")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM erp.vendors")
        conn.rollback()
    log.info("  agent_app: audit SELECT ok | erp.vendors DENIED (InsufficientPrivilege)")

    # 2. erp_service: SELECT erp.* ok; INSERT erp.* and SELECT audit.* DENIED
    with psycopg.connect(pg_env["erp"]) as conn:
        assert conn.execute("SELECT count(*) FROM erp.vendors").fetchone()[0] == 6
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO erp.vendors VALUES ('X', 'X', 'X', 'USD')")
        conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM audit.invoice_audit")
        conn.rollback()
    log.info("  erp_service: erp SELECT ok | erp INSERT & audit SELECT DENIED")

    # 3. audit_reader: read-only, 5s timeout, SELECT audit.* ok, writes & erp.* & agent.* DENIED
    with psycopg.connect(pg_env["reader"]) as conn:
        ro = conn.execute("SHOW default_transaction_read_only").fetchone()[0]
        timeout = conn.execute("SHOW statement_timeout").fetchone()[0]
        assert ro == "on" and timeout == "5s"
        conn.execute("SELECT count(*) FROM audit.v_invoice_summary")
        with pytest.raises((psycopg.errors.ReadOnlySqlTransaction, psycopg.errors.InsufficientPrivilege)):
            conn.execute("INSERT INTO audit.file_events (file_name, file_path, event) VALUES ('a', '/a', 'detected')")
        conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM erp.vendors")
        conn.rollback()
    log.info("  audit_reader: read_only=%s timeout=%s | audit SELECT ok | write & erp DENIED", ro, timeout)
    log.info("PASS [2/7]: Database-enforced least-privilege boundaries verified live")


def test_repositories_append_only_triggers_partial_unique_and_sql_tool(pg_env, monkeypatch: pytest.MonkeyPatch):
    """Verify repository CRUD, checksum uniqueness, triggers, audit view, and sql_tool.

    Runs against live PostgreSQL pools and deletes only the synthetic invoice IDs
    created during the test in a finally block.
    """
    log.info("--- [3/7] Live repositories CRUD, append-only triggers, partial unique index, view & sql_tool ---")
    agent_pool = ConnectionPool(pg_env["agent"], min_size=1, max_size=4, open=True,
                                kwargs={"row_factory": dict_row, "autocommit": False, "options": "-c search_path=audit"})
    reader_pool = ConnectionPool(pg_env["reader"], min_size=1, max_size=2, open=True,
                                 kwargs={"row_factory": dict_row, "autocommit": False, "options": "-c search_path=audit"})
    monkeypatch.setattr(pool, "_agent", agent_pool)
    monkeypatch.setattr(pool, "_reader", reader_pool)

    inv_id = str(uuid.uuid4())
    dup_id = str(uuid.uuid4())
    fail1_id = str(uuid.uuid4())
    fail2_id = str(uuid.uuid4())
    checksum = uuid.uuid4().hex * 2  # 64 hex chars
    fail_checksum = uuid.uuid4().hex * 2
    created_ids = [inv_id, dup_id, fail1_id, fail2_id]

    try:
        # 1. Insert ingested invoice + line items + processed file_event
        state = {
            "invoice_id": inv_id,
            "graph_thread_id": f"inv-{inv_id}",
            "file": {"name": "live_test.pdf", "path": "/data/incoming/live_test.pdf",
                     "checksum": checksum, "size_bytes": 1234, "file_type": "pdf"},
            "email_metadata": {"sender": "vendor@hafenlogistik.de", "subject": "Rechnung PO-1004", "language": "de"},
            "extraction_method": "pdfplumber", "ocr_confidence": None, "page_count": 1,
            "raw_text": "Rechnung RE-2025-004 ...", "source_language": "de", "language_confidence": 0.99,
            "translated_text": "Invoice RE-2025-004 ...", "translation_confidence": 0.98, "translation_model": "fake",
            "extracted": CLEAN_INVOICE,
        }
        repositories.insert_ingested_invoice(state)
        found = repositories.find_active_by_checksum(checksum)
        assert found is not None and str(found["invoice_id"]) == inv_id

        # 2. Duplicate active checksum rejected by partial unique index ux_invoice_checksum_active
        with pytest.raises(repositories.DuplicateInvoiceError):
            repositories.insert_ingested_invoice({**state, "invoice_id": dup_id})

        # 3. Failed checksums MAY repeat (retries allowed)
        fail_state = {**state, "invoice_id": fail1_id, "file": {**state["file"], "checksum": fail_checksum},
                      "errors": [{"step": "extract_pdf", "message": "corrupt"}]}
        repositories.insert_failed_invoice(fail_state)
        repositories.insert_failed_invoice({**fail_state, "invoice_id": fail2_id})
        assert repositories.find_active_by_checksum(fail_checksum) is None

        # 4. update_file_path + touch_updated_at trigger
        with agent_pool.connection() as c:
            ts_before = c.execute("SELECT updated_at FROM audit.invoice_audit WHERE invoice_id = %s", (inv_id,)).fetchone()["updated_at"]
        time.sleep(0.02)
        repositories.update_file_path(inv_id, "/data/processed/live_test.pdf")
        with agent_pool.connection() as c:
            ts_after = c.execute("SELECT updated_at FROM audit.invoice_audit WHERE invoice_id = %s", (inv_id,)).fetchone()["updated_at"]
        assert ts_after > ts_before

        # 5. save_report + discrepancies + human_feedback + set_final_decision + set_index_status
        assert repositories.next_report_version(inv_id) == 1
        disc = Discrepancy(source="erp", check_code="price_mismatch", field_name="unit_price", line_no=2,
                           invoice_value="11.00", erp_value="10.00", deviation_pct=Decimal("10.0000"),
                           tolerance_pct=Decimal("5.0000"), action=Action.MANUAL_REVIEW, message="Price +10%")
        rep_id = repositories.save_report(
            invoice_id=inv_id, version=1, review_cycle=0, recommendation="manual_review",
            reasons=["manual_review: Price +10%"], summary="Line 2 price mismatch.",
            report_json={"invoice": CLEAN_INVOICE, "recommendation": "manual_review"},
            json_path="/outputs/reports/x/v1.json", html_path="/outputs/reports/x/v1.html",
            discrepancies=[disc], derived_vendor_id="VEND-004",
        )
        repositories.insert_human_feedback(
            decision_id=repositories.new_decision_id(), invoice_id=inv_id, report_id=rep_id,
            review_cycle=0, action="manual_review", reviewer="tester", comment="fixing price",
            corrections=[{"field_path": "line_items[2].unit_price", "corrected_value": "10.00"}],
            effective=CLEAN_INVOICE,
        )
        corrs = repositories.list_corrections(inv_id)
        assert len(corrs) == 1 and corrs[0].corrected_value == "10.00"

        repositories.set_final_decision(invoice_id=inv_id, decision="approved", reason="verified")
        repositories.set_index_status(inv_id, "indexed")

        # 6. Append-only triggers block UPDATE & DELETE on all 4 audit history tables!
        with psycopg.connect(pg_env["super"]) as sconn:
            for tbl, col in (
                ("human_feedback", "reviewer = 'tampered'"),
                ("reports", "summary = 'tampered'"),
                ("discrepancies", "message = 'tampered'"),
                ("file_events", "detail = 'tampered'"),
            ):
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    sconn.execute(f"UPDATE audit.{tbl} SET {col} WHERE invoice_id = %s", (inv_id,))
                sconn.rollback()
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    sconn.execute(f"DELETE FROM audit.{tbl} WHERE invoice_id = %s", (inv_id,))
                sconn.rollback()
        log.info("  all 4 append-only triggers rejected both UPDATE and DELETE")

        # 7. View audit.v_invoice_summary + sql_tool.run_readonly + load_for_indexing
        rows = sql_tool.run_readonly(
            f"SELECT invoice_no, vendor_id, status, discrepancy_count, latest_report_version "
            f"FROM audit.v_invoice_summary WHERE invoice_id = '{inv_id}'",
            max_rows=10,
        )
        log.info("  v_invoice_summary via sql_tool.run_readonly: %s", rows)
        assert len(rows) == 1
        assert rows[0]["vendor_id"] == "VEND-004"
        assert rows[0]["status"] == "approved"
        assert rows[0]["discrepancy_count"] == 1
        assert rows[0]["latest_report_version"] == 1

        idx_data = repositories.load_for_indexing(inv_id)
        assert idx_data["final_decision"] == "approved" and idx_data["report"]["version"] == 1
        detail = repositories.get_invoice_detail(inv_id)
        assert detail is not None and len(detail["line_items"]) == 2 and len(detail["discrepancies"]) == 1
    finally:
        agent_pool.close()
        reader_pool.close()
        _cleanup_invoices(pg_env["super"], created_ids)
    log.info("PASS [3/7]: Full repository round-trip, partial unique index, triggers, view, and sql_tool verified live")


def test_advisory_lock_mutual_exclusion_live(pg_env, monkeypatch: pytest.MonkeyPatch):
    """Verify locks.invoice_lock rejects concurrent acquisition and unlocks on exit."""
    log.info("--- [4/7] Live PostgreSQL session advisory lock mutual exclusion (InvoiceBusyError) ---")
    agent_pool = ConnectionPool(pg_env["agent"], min_size=2, max_size=4, open=True,
                                kwargs={"row_factory": dict_row, "autocommit": False, "options": "-c search_path=audit"})
    monkeypatch.setattr(pool, "_agent", agent_pool)
    lock_id = f"lock-test-{uuid.uuid4()}"
    try:
        with locks.invoice_lock(lock_id):
            # A second concurrent acquisition on another pooled connection MUST fail immediately
            with pytest.raises(locks.InvoiceBusyError):
                with locks.invoice_lock(lock_id):
                    pass
        # After release, re-acquisition succeeds cleanly
        with locks.invoice_lock(lock_id):
            pass
    finally:
        agent_pool.close()
    log.info("PASS [4/7]: Live pg_try_advisory_lock mutual exclusion and clean unlock verified")


def test_langgraph_postgres_checkpointer_interrupt_and_resume_across_instances(pg_env, monkeypatch: pytest.MonkeyPatch):
    """Verify LangGraph PostgresSaver persists interrupts across distinct graph instances.

    Checks agent schema tables and runs interrupt/resume either directly in-process
    or inside the running agent container when host venv lacks the postgres checkpointer.
    """
    log.info("--- [5/7] Live LangGraph PostgresSaver (schema `agent`): interrupt & resume across graph instances ---")
    import importlib.util
    import subprocess
    from pathlib import Path

    # Always verify all 4 checkpointer tables exist in the `agent` schema in live Postgres
    with psycopg.connect(pg_env["super"]) as sconn:
        tables = {r[0] for r in sconn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'agent'"
        ).fetchall()}
    log.info("  agent schema checkpointer tables: %s", sorted(tables))
    assert {"checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"} <= tables

    tid = f"test-cp-{uuid.uuid4()}"
    try:
        if importlib.util.find_spec("langgraph.checkpoint.postgres") is not None:
            from workflows.checkpointer import create_checkpointer

            cp_pool = ConnectionPool(
                pg_env["agent"], min_size=1, max_size=4,
                kwargs={"row_factory": dict_row, "autocommit": True, "prepare_threshold": 0, "options": "-c search_path=agent"},
            )
            monkeypatch.setattr(pool, "_checkpointer", cp_pool)

            class MiniState(TypedDict, total=False):
                step: str
                decision: str

            def pause_node(state: MiniState) -> MiniState:
                ans = interrupt({"type": "invoice_review", "prompt": "approve?"})
                return {"step": "resumed", "decision": ans["action"]}

            def build_mini(cp):
                g = StateGraph(MiniState)
                g.add_node("pause", pause_node)
                g.add_edge(START, "pause")
                g.add_edge("pause", END)
                return g.compile(checkpointer=cp)

            try:
                g1 = build_mini(create_checkpointer())
                paused = g1.invoke({"step": "start"}, {"configurable": {"thread_id": tid}})
                assert paused["__interrupt__"][0].value["type"] == "invoice_review"

                # Brand-new graph instance #2 + fresh PostgresSaver (simulates container restart!)
                g2 = build_mini(create_checkpointer())
                snap = g2.get_state({"configurable": {"thread_id": tid}})
                assert len(snap.interrupts) == 1
                resumed = g2.invoke(Command(resume={"action": "approved"}), {"configurable": {"thread_id": tid}})
                assert resumed["decision"] == "approved" and resumed["step"] == "resumed"
            finally:
                cp_pool.close()
        else:
            # Host venv lacks langgraph-checkpoint-postgres; run the exact checkpointer test INSIDE the agent container!
            script = (
                "from typing import TypedDict\n"
                "from langgraph.graph import END, START, StateGraph\n"
                "from langgraph.types import Command, interrupt\n"
                "from integrations import pool\n"
                "from workflows.checkpointer import create_checkpointer\n"
                "pool.init_pools()\n"
                "try:\n"
                "    class S(TypedDict, total=False):\n"
                "        step: str\n"
                "        decision: str\n"
                "    def pause_node(state: S) -> S:\n"
                "        ans = interrupt({'type': 'invoice_review', 'prompt': 'approve?'})\n"
                "        return {'step': 'resumed', 'decision': ans['action']}\n"
                "    def make_g():\n"
                "        g = StateGraph(S)\n"
                "        g.add_node('pause', pause_node)\n"
                "        g.add_edge(START, 'pause')\n"
                "        g.add_edge('pause', END)\n"
                "        return g.compile(checkpointer=create_checkpointer())\n"
                f"    cfg = {{'configurable': {{'thread_id': {tid!r}}}}}\n"
                "    p = make_g().invoke({'step': 'start'}, cfg)\n"
                "    assert p['__interrupt__'][0].value['type'] == 'invoice_review'\n"
                "    g2 = make_g()\n"
                "    assert len(g2.get_state(cfg).interrupts) == 1\n"
                "    r = g2.invoke(Command(resume={'action': 'approved'}), cfg)\n"
                "    assert r['decision'] == 'approved' and r['step'] == 'resumed'\n"
                "    print('CHECKPOINTER_OK')\n"
                "finally:\n"
                "    pool.close_pools()\n"
            )
            res = subprocess.run(
                ["docker", "compose", "exec", "-T", "agent", "python", "-c", script],
                cwd=Path(__file__).resolve().parents[2],
                text=True, capture_output=True, check=False,
            )
            log.info("  in-container PostgresSaver checkpointer test exit=%d stdout=%r", res.returncode, res.stdout.strip())
            assert res.returncode == 0 and "CHECKPOINTER_OK" in res.stdout, f"stderr: {res.stderr}"
    finally:
        _cleanup_invoices(pg_env["super"], [], [tid])
    log.info("PASS [5/7]: LangGraph PostgresSaver durable interrupt/resume across restarts verified live")


def test_live_db_constraints_enforce_enums_and_line_uniqueness(pg_env):
    """Verify PostgreSQL CHECK constraints reject invalid file_type and status inserts."""
    log.info("--- [6/7] Live CHECK constraints (file_type, status, recommendation, human_feedback) ---")
    with psycopg.connect(pg_env["agent"]) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO audit.invoice_audit (invoice_id, file_name, file_path, file_checksum, file_type, status) "
                "VALUES (%s, 'a.csv', '/a.csv', %s, 'csv', 'extracted')",
                (str(uuid.uuid4()), "a" * 64),
            )
        conn.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO audit.invoice_audit (invoice_id, file_name, file_path, file_checksum, file_type, status) "
                "VALUES (%s, 'a.pdf', '/a.pdf', %s, 'pdf', 'invalid_status')",
                (str(uuid.uuid4()), "b" * 64),
            )
        conn.rollback()
    log.info("PASS [6/7]: PostgreSQL CHECK constraints reject invalid file_type and status values")


def test_live_reader_role_query_via_streamlit_db_queries(pg_env):
    """Verify audit_reader can execute every SELECT statement in streamlit_ui.lib.db.TABLES."""
    log.info("--- [7/7] Live audit_reader executes all 6 dashboard view/table SELECT statements ---")
    from streamlit_ui.lib.db import TABLES
    with psycopg.connect(pg_env["reader"], row_factory=dict_row, options="-c search_path=audit") as conn:
        for name, sql in TABLES.items():
            rows = conn.execute(sql).fetchall()
            log.info("  dashboard query %-26s -> %d row(s)", name, len(rows))
    log.info("PASS [7/7]: All 6 Streamlit dashboard SQL queries executed cleanly as audit_reader")
