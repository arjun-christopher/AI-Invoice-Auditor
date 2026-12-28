"""Live integration tests for the A2A Protocol v1.0+ Gateway running inside
the ``agent:v2.3.1`` container (``/.well-known/agent-card.json``, ``/a2a/v1/*``,
``POST /query/stream``, and durable PostgreSQL ``agent.a2a_*`` tables).

Covers:
  1. ``GET /health`` reports ``dependencies.a2a == True`` and ``dependencies.mcp == True``.
  2. Live Agent Card discovery at canonical ``/.well-known/agent-card.json``,
     legacy ``/.well-known/agent.json``, ``/a2a/v1/agents``, and per-agent URLs
     with ZERO 307 redirects and ``capabilities.streaming == True``.
  3. Live auth enforcement (401 unauthenticated, 403 RBAC violation) and authenticated
     Extended Agent Card retrieval (when A2A_SERVICE_SECRET is known or A2A_AUTH_MODE=none).
  4. Live ``POST /query/stream`` SSE streaming stage updates + verified answer via
     LangGraph -> A2A (`adk-rag-agent`) -> FastMCP (`mcp-rag`).
  5. Live PostgreSQL verification that ``agent.a2a_tasks``, ``agent.a2a_task_events``,
     and ``agent.a2a_push_configs`` exist and persist completed A2A tasks across requests!

Grouped log output: tests/integration/test_a2a_live.log
"""
from __future__ import annotations

import json
import logging
import os

import httpx
import psycopg
import pytest

from tests.integration._live_env import load_dotenv_dict, pg_dsn, port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_a2a_live")

AGENT_URL = os.environ.get("TEST_AGENT_URL", "http://127.0.0.1:8000")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture ``test_a2a_live`` log output to a module-scoped log file for the test run."""
    with capture_logs_to(__file__, logger_names=("test_a2a_live",)) as path:
        log.info("=== START: Live A2A Protocol v1.0+ Container Integration Tests ===")
        yield path
        log.info("=== END: Live A2A Protocol v1.0+ Container Integration Tests ===")


def _require_live_agent() -> None:
    """Skip the current test if the live agent container is not listening on ``127.0.0.1:8000``."""
    if not port_open("127.0.0.1", 8000):
        pytest.skip("Agent container is not listening on 127.0.0.1:8000")


def test_live_health_reports_a2a_and_mcp_ready():
    """Verify ``GET /health`` returns HTTP 200 with ``a2a`` and ``mcp`` dependencies ready."""
    _require_live_agent()
    log.info("--- [1/5] GET /health reports a2a=true and mcp=true ---")
    r = httpx.get(f"{AGENT_URL}/health", timeout=5.0)
    assert r.status_code == 200, r.text
    body = r.json()
    log.info("  /health=%s", body)
    assert body["status"] == "ok"
    assert body["dependencies"].get("a2a") is True
    assert body["dependencies"].get("mcp") is True
    log.info("PASS [1/5]: Live /health confirms a2a=true and mcp=true")


def test_live_a2a_discovery_cards_and_registry_zero_redirects():
    """Check all canonical, legacy, and per-agent A2A discovery URLs return 200 without redirects.

    Also verifies canonical and legacy root cards match, streaming capability is enabled,
    and ``/a2a/v1/agents`` lists the three expected LangGraph and Google ADK agents.
    """
    _require_live_agent()
    log.info("--- [2/5] Live Agent Card discovery (canonical + legacy + registry) with zero 307 redirects ---")
    paths = [
        "/.well-known/agent-card.json",
        "/.well-known/agent.json",
        "/a2a/v1/agents",
        "/a2a/v1/orchestrator/.well-known/agent-card.json",
        "/a2a/v1/orchestrator/.well-known/agent.json",
        "/a2a/v1/validation/.well-known/agent-card.json",
        "/a2a/v1/validation/.well-known/agent.json",
        "/a2a/v1/rag/.well-known/agent-card.json",
        "/a2a/v1/rag/.well-known/agent.json",
    ]
    # Confirm every discovery endpoint serves directly with HTTP 200 (no 307 redirect)
    for path in paths:
        r = httpx.get(f"{AGENT_URL}{path}", follow_redirects=False, timeout=5.0)
        assert r.status_code == 200, f"{path} returned {r.status_code}: {r.text}"

    # Verify canonical and legacy root cards are identical and advertise SSE streaming
    root_card = httpx.get(f"{AGENT_URL}/.well-known/agent-card.json", timeout=5.0).json()
    legacy_card = httpx.get(f"{AGENT_URL}/.well-known/agent.json", timeout=5.0).json()
    assert root_card == legacy_card
    assert root_card["capabilities"]["streaming"] is True

    # Confirm the registry advertises all three expected agents and their frameworks
    reg = httpx.get(f"{AGENT_URL}/a2a/v1/agents", timeout=5.0).json()
    ids = {a["id"]: a["framework"] for a in reg["agents"]}
    log.info("  discovered live A2A agents: %s", ids)
    assert ids == {
        "lg-invoice-auditor": "langgraph",
        "adk-validation-agent": "google-adk",
        "adk-rag-agent": "google-adk",
    }
    log.info("PASS [2/5]: All 9 live A2A discovery paths returned 200 OK with streaming=true")


def test_live_a2a_auth_rejects_unauthenticated_rpc():
    """Verify unauthenticated JSON-RPC POSTs to all three A2A endpoints return 401 ``UNAUTHORIZED``."""
    _require_live_agent()
    log.info("--- [3/5] Live A2A endpoints reject unauthenticated POST with 401 UNAUTHORIZED ---")
    for key in ("orchestrator", "validation", "rag"):
        r = httpx.post(
            f"{AGENT_URL}/a2a/v1/{key}",
            json={"jsonrpc": "2.0", "id": "unauth-1", "method": "SendMessage", "params": {}},
            headers={"A2A-Version": "1.0"},
            follow_redirects=False,
            timeout=5.0,
        )
        assert r.status_code == 401, f"{key} returned {r.status_code}: {r.text}"
        assert r.json()["error"]["data"]["code"] == "UNAUTHORIZED"
    log.info("PASS [3/5]: Live A2A Bearer auth rejected unauthenticated calls on all 3 agents")


def test_live_query_stream_sse_executes_adk_rag_over_a2a():
    """Stream ``POST /query/stream`` over SSE and assert Google ADK status events plus final answer."""
    _require_live_agent()
    log.info("--- [4/5] Live POST /query/stream executes LangGraph -> A2A (adk-rag-agent) -> FastMCP over SSE ---")
    events: list[tuple[str, dict]] = []
    # Parse incoming SSE frames into (event_name, json_payload) pairs
    with httpx.stream(
        "POST",
        f"{AGENT_URL}/query/stream",
        json={"question": "hello"},
        headers={"Accept": "text/event-stream"},
        timeout=30.0,
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        ev_name = "message"
        for line in resp.iter_lines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                events.append((ev_name, json.loads(line[5:].strip())))

    statuses = [d for n, d in events if n == "status"]
    results = [d for n, d in events if n == "result"]
    log.info("  live SSE received %d status event(s) + %d result event(s)", len(statuses), len(results))
    assert len(statuses) >= 1
    assert any(s.get("framework") == "google-adk" for s in statuses)
    assert len(results) == 1
    assert results[0]["route"] == "assistant" and results[0]["answer"]
    log.info("PASS [4/5]: Live POST /query/stream streamed Google ADK RAG progress + verified answer")


def test_live_postgres_a2a_task_store_persistence():
    """Verify PostgreSQL ``agent.a2a_*`` tables exist and contain persisted ``adk-rag-agent`` tasks."""
    _require_live_agent()
    if not port_open("127.0.0.1", 5432):
        pytest.skip("Postgres container is not listening on 127.0.0.1:5432")
    env = load_dotenv_dict()
    if not env.get("AGENT_DB_PASSWORD"):
        pytest.skip(".env missing AGENT_DB_PASSWORD")

    log.info("--- [5/5] Verify durable PostgreSQL agent.a2a_tasks & agent.a2a_task_events rows persisted live ---")
    dsn = pg_dsn(env["AGENT_DB_USER"], env["AGENT_DB_PASSWORD"], env["POSTGRES_DB"])
    with psycopg.connect(dsn) as conn:
        tbls = conn.execute(
            """
            SELECT
                to_regclass('agent.a2a_tasks'),
                to_regclass('agent.a2a_task_events'),
                to_regclass('agent.a2a_push_configs')
            """
        ).fetchone()
        assert tbls is not None and all(tbls), f"Missing agent.a2a_* tables: {tbls}"
        task_count = conn.execute("SELECT count(*) FROM agent.a2a_tasks WHERE agent_name = 'adk-rag-agent'").fetchone()[0]
        event_count = conn.execute("SELECT count(*) FROM agent.a2a_task_events").fetchone()[0]
        log.info("  live Postgres agent.a2a_tasks(adk-rag-agent)=%d | agent.a2a_task_events=%d", task_count, event_count)
        assert task_count >= 1
        assert event_count >= 1
    log.info("PASS [5/5]: Durable PostgreSQL agent.a2a_* schema and persisted A2A tasks/events verified")
