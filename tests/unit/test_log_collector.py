"""Unit tests for Structured Logging, Stdout Formatters, and Real-Time Log Collector.

Verifies:
  1. All 8 requested log categories exist and write datetime-named log files
     (YYYY-MM-DD_HH-MM-SS.log) under logs/<category>/.
  2. CategoryLogWriter collision handling, UTC midnight daily rotation,
     size-based rotation, retention cap, and session header/footer banners.
  3. Service-specific native log parsers (agent, mock-erp, streamlit, redis,
     postgres, qdrant) normalize cleanly to unified pipe-delimited format.
  4. Noise suppression (routine 200 OK /health, /health/live, /_stcore/health,
     /readyz, Qdrant ASCII art, Docker exec_* churn) while preserving 4xx/5xx,
     degraded probes, unhealthy events, and OOM/die alerts.
  5. Defensive secret redaction across both config/logging_utils.py and
     scripts/log_collector.py (Postgres/Redis DSNs, AWS keys, PASSWORD/SECRET).
  6. config/logging.json dictConfig validity, UtcFormatter UTC output, and
     streamlit_ui/lib/logging_utils.py idempotent handler initialization.
  7. End-to-end snapshot mode (--once) with mocked Docker/HTTP backends writes
     all 8 categories cleanly and stays resilient when a service is unreachable.

Grouped log output: tests/unit/test_log_collector.log
"""
from __future__ import annotations

import json
import logging
import logging.config
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from config.logging_utils import UtcFormatter, sanitize_log_message
from integrations import log_collector as lc
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_log_collector")

ROOT = Path(__file__).resolve().parents[2]
DATETIME_LOG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d{2})?\.log$")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module test logs into the paired grouped log file."""
    with capture_logs_to(__file__, logger_names=("test_log_collector",)) as path:
        log.info("=== START: Corporate Logging & Real-Time Log Collector Unit Tests ===")
        yield path
        log.info("=== END: Corporate Logging & Real-Time Log Collector Unit Tests ===")


def test_all_eight_category_subfolders_and_gitkeep_exist():
    """Verify `lc.CATEGORIES` matches the 11 log folders under `logs/` and each has `.gitkeep`."""
    log.info("--- [1/7] Verify all 11 category subfolders (8 core + mcp + a2a + guardrails) exist under logs/ from repo root ---")
    expected = ("system", "docker", "agent", "mcp", "a2a", "guardrails", "mock-erp", "streamlit", "redis", "postgres", "qdrant")
    assert lc.CATEGORIES == expected
    for cat in expected:
        folder = ROOT / "logs" / cat
        assert folder.is_dir(), f"Missing category directory: {folder}"
        assert (folder / ".gitkeep").is_file(), f"Missing .gitkeep in {folder}"
    log.info("PASS [1/7]: All 11 log category folders verified under logs/")


def test_category_log_writer_datetime_naming_rotation_and_retention(tmp_path: Path):
    """Verify `CategoryLogWriter` timestamp naming, size/daily rotation, retention cap, and dedup.

    Writes records across synthetic UTC timestamps to trigger size rotation, midnight rollover,
    pruning to `max_files=2`, session banner output, and `_01` same-second collision suffixing.
    """
    log.info("--- [2/7] CategoryLogWriter datetime naming, daily/size rotation, and retention cap ---")
    t0 = datetime(2026, 11, 23, 10, 15, 0, tzinfo=UTC)
    writer = lc.CategoryLogWriter(tmp_path, "agent", max_bytes=450, max_files=2, session_dt=t0)
    first_path = writer.current_path
    assert first_path.parent == tmp_path / "agent"
    assert first_path.name == "2026-11-23_10-15-00.log"
    assert DATETIME_LOG_RE.match(first_path.name)

    # Write a record triggering size rotation (header alone is ~410 bytes)
    t1 = datetime(2026, 11, 23, 10, 15, 5, tzinfo=UTC)
    writer.write(lc.LogRecord(lc.format_utc_ts(t1), "INFO", "agent", "app", "event=startup_ready"), now=t1)
    assert writer.current_path != first_path
    assert writer.current_path.name == "2026-11-23_10-15-05.log"

    # Trigger daily UTC rollover -> retention cap (max_files=2) should prune oldest file
    t2 = datetime(2026, 11, 24, 0, 0, 1, tzinfo=UTC)
    writer.write(lc.LogRecord(lc.format_utc_ts(t2), "INFO", "agent", "app", "event=new_day"), now=t2)
    writer.close(reason="unit_test")

    remaining = sorted((tmp_path / "agent").glob("*.log"))
    log.info("  rotated files kept=%s", [p.name for p in remaining])
    assert len(remaining) == 2
    assert remaining[-1].name == "2026-11-24_00-00-01.log"
    content = remaining[-1].read_text(encoding="utf-8")
    assert "AI Invoice Auditor — Corporate Standard Runtime Log" in content
    assert "event=new_day" in content
    assert "reason=unit_test" in content

    # Same-second collision creates safe _01 suffix instead of overwriting
    w_dup = lc.CategoryLogWriter(tmp_path, "agent", max_bytes=0, max_files=0, session_dt=t2)
    assert w_dup.current_path.name == "2026-11-24_00-00-01_01.log"
    w_dup.close()
    log.info("PASS [2/7]: Datetime filename, collision suffix, rotation, and retention verified")


def test_native_parsers_across_all_six_services():
    """Verify `normalize_service_line` parses agent, mock-erp, streamlit, redis, postgres, and qdrant logs."""
    log.info("--- [3/7] Native log parsers for agent, mock-erp, streamlit, redis, postgres, qdrant ---")
    # Agent (structured + legacy)
    rec_ag_corp = lc.normalize_service_line(
        "agent",
        "2026-11-23T10:00:01.123456Z 2026-11-23T10:00:01.123Z | INFO    | agent        | api.http                  | method=POST path=/upload status=200 duration_ms=12.4",
    )
    assert rec_ag_corp and rec_ag_corp.service == "agent" and rec_ag_corp.component == "api.http" and rec_ag_corp.level == "INFO"

    rec_ag_legacy = lc.normalize_service_line(
        "agent",
        "2026-11-23T08:21:46.972481020Z 2026-11-23 08:21:46,972 INFO integrations.pool postgres pools ready",
    )
    assert rec_ag_legacy and rec_ag_legacy.timestamp == "2026-11-23T08:21:46.972Z" and rec_ag_legacy.component == "integrations.pool"

    # Mock-ERP (real lookup kept, 200 /health filtered)
    rec_erp = lc.normalize_service_line(
        "mock-erp",
        '2026-11-23T10:05:00.100Z 2026-11-23T10:05:00.100Z | WARNING | mock-erp     | mock_erp.http             | method=GET path=/po/PO-9999 status=404 duration_ms=1.8',
    )
    assert rec_erp and rec_erp.level == "WARNING" and "PO-9999" in rec_erp.message

    # Streamlit
    rec_st = lc.normalize_service_line(
        "streamlit",
        "2026-11-23T08:21:29.787Z 2026-11-23 08:21:29.787 Uvicorn server started on 0.0.0.0:8501",
    )
    assert rec_st and rec_st.service == "streamlit" and rec_st.component == "streamlit.server"

    # Redis (notice *, warning #, signal-handler)
    rec_rd_info = lc.normalize_service_line(
        "redis",
        "2026-11-23T08:17:27.150149124Z 1:M 23 Nov 2026 08:17:27.149 * Ready to accept connections tcp",
    )
    rec_rd_warn = lc.normalize_service_line(
        "redis",
        "2026-11-23T08:17:27.150149124Z 1:M 23 Nov 2026 08:17:27.149 # WARNING Memory overcommit must be enabled",
    )
    rec_rd_exit = lc.normalize_service_line(
        "redis",
        "2026-11-23T08:19:54.517Z 1:M 23 Nov 2026 08:19:54.517 # Redis is now ready to exit, bye bye...",
    )
    assert rec_rd_info and rec_rd_info.level == "INFO" and "Ready to accept" in rec_rd_info.message
    assert rec_rd_warn and rec_rd_warn.level == "WARNING"
    assert rec_rd_exit and rec_rd_exit.level == "INFO"

    # Postgres (server, checkpoint, graceful shutdown disconnect, real error)
    rec_pg_cp = lc.normalize_service_line(
        "postgres",
        "2026-11-23T08:26:27.120807987Z 2026-11-23 08:26:27.120 UTC [27] LOG:  checkpoint complete: wrote 3 buffers",
    )
    rec_pg_sd = lc.normalize_service_line(
        "postgres",
        "2026-11-23T08:19:54.440Z 2026-11-23 08:19:54.440 UTC [33] FATAL:  terminating connection due to administrator command",
    )
    rec_pg_err = lc.normalize_service_line(
        "postgres",
        "2026-11-23T08:26:30.001Z 2026-11-23 08:26:30.001 UTC [42] ERROR:  permission denied for schema erp",
    )
    assert rec_pg_cp and rec_pg_cp.component == "postgres.checkpoint" and rec_pg_cp.level == "INFO"
    assert rec_pg_sd and rec_pg_sd.level == "WARNING"
    assert rec_pg_err and rec_pg_err.level == "ERROR" and "[pid=42]" in rec_pg_err.message

    # Qdrant (ANSI stripped + condensed HTTP + storage module)
    rec_qd_http = lc.normalize_service_line(
        "qdrant",
        '2026-11-23T08:21:47.039963Z \x1b[2m2026-11-23T08:21:47.039689Z\x1b[0m  INFO actix_web::middleware::logger: 172.18.0.4 "GET /collections HTTP/1.1" 200 78 "-" "python-client/1.17.1" 0.003587',
    )
    assert rec_qd_http and rec_qd_http.component == "qdrant.http" and "duration_ms=3.6" in rec_qd_http.message
    assert "\x1b[" not in rec_qd_http.format_line()
    log.info("PASS [3/7]: All 6 service log parsers verified")


def test_noise_filtering_and_docker_event_normalization():
    """Verify routine 200 health probes and exec churn drop while 503 probes and lifecycle events stay."""
    log.info("--- [4/7] Routine healthcheck noise suppressed; degraded probes & Docker lifecycle preserved ---")
    # Suppressed noise
    assert lc.normalize_service_line("mock-erp", '2026-11-23T10:00:00Z INFO:     127.0.0.1:50000 - "GET /health HTTP/1.1" 200 OK') is None
    assert lc.normalize_service_line("agent", '2026-11-23T10:00:00Z INFO: 127.0.0.1 - "GET /health/live HTTP/1.1" 200 OK') is None
    assert lc.normalize_service_line("qdrant", '2026-11-23T10:00:00Z 2026-11-23T10:00:00.000Z INFO actix_web::middleware::logger: 127.0.0.1 "GET /readyz HTTP/1.1" 200 20 "-" "-" 0.001') is None
    assert lc.normalize_service_line("qdrant", r"2026-11-23T05:49:21.643Z \__, |\__,_|_|  \__,_|_| |_|\__|") is None
    assert lc.normalize_service_line("streamlit", "2026-11-23T10:00:00Z    ") is None

    # Degraded 503 healthcheck MUST be preserved!
    rec_503 = lc.normalize_service_line("mock-erp", '2026-11-23T10:00:00Z INFO:     127.0.0.1:50000 - "GET /health HTTP/1.1" 503 Service Unavailable')
    assert rec_503 is not None and "503" in rec_503.message

    # Docker exec_* healthcheck churn suppressed; health_status / die / start preserved
    rec_exec, _ = lc.normalize_docker_event({"Type": "container", "Action": "exec_start: pg_isready", "Actor": {"Attributes": {"name": "postgres"}}})
    assert rec_exec is None

    rec_unhealthy, mirror_u = lc.normalize_docker_event({
        "Type": "container", "Action": "health_status: unhealthy", "time": 1795428000,
        "Actor": {"Attributes": {"name": "agent", "image": "agent:v2.2.1"}},
    })
    assert rec_unhealthy is not None and rec_unhealthy.level == "ERROR" and mirror_u is True

    rec_start, mirror_s = lc.normalize_docker_event({
        "Type": "container", "Action": "start", "time": 1795428001,
        "Actor": {"Attributes": {"name": "agent", "image": "agent:v2.2.1"}},
    })
    assert rec_start is not None and rec_start.level == "INFO" and mirror_s is True
    log.info("PASS [4/7]: Noise suppression and Docker event severity mapping verified")


def test_defensive_secret_redaction_in_agent_and_collector():
    """Verify both `sanitize_log_message` and `lc.redact_secrets` mask DSN passwords, AWS keys, and secrets."""
    log.info("--- [5/7] Secret redaction in config/logging_utils.py and scripts/log_collector.py ---")
    sample = (
        "connect postgresql://agent_app:S3cr3t!Pass@postgres:5432/db "
        "AWS_SECRET_ACCESS_KEY=abcd1234efgh AKIAIOSFODNN7EXAMPLE PASSWORD=topsecret"
    )
    for fn in (sanitize_log_message, lc.redact_secrets):
        redacted = fn(sample)
        assert "S3cr3t!Pass" not in redacted
        assert "abcd1234efgh" not in redacted
        assert "AKIAIOSFODNN7EXAMPLE" not in redacted
        assert "topsecret" not in redacted
        assert "postgresql://agent_app:***@postgres:5432/db" in redacted
        assert "AKIA***REDACTED***" in redacted
    log.info("PASS [5/7]: Credential redaction verified across both agent and collector")


def test_logging_json_config_and_streamlit_logger_idempotency():
    """Verify `config/logging.json` settings, `UtcFormatter` redaction, and idempotent Streamlit loggers."""
    log.info("--- [6/7] config/logging.json dictConfig + UtcFormatter + streamlit_ui/lib/logging_utils.py ---")
    cfg = json.loads((ROOT / "config" / "logging.json").read_text(encoding="utf-8"))
    assert cfg["handlers"]["stdout"]["stream"] == "ext://sys.stdout"
    assert cfg["formatters"]["default"]["()"] == "config.logging_utils.UtcFormatter"
    assert cfg["loggers"]["uvicorn.access"]["level"] == "WARNING"

    # Format a sample LogRecord via UtcFormatter
    fmt = UtcFormatter(fmt=cfg["formatters"]["default"]["format"], datefmt=cfg["formatters"]["default"]["datefmt"])
    rec = logging.LogRecord("api.http", logging.INFO, __file__, 1, "method=GET path=/invoices status=200 PASSWORD=nope", (), None)
    rendered = fmt.format(rec)
    assert " | INFO    | agent        | api.http" in rendered
    assert "PASSWORD=***" in rendered and "nope" not in rendered

    # Streamlit logger idempotency across simulated reruns
    ui_dir = str(ROOT / "streamlit_ui")
    added = ui_dir not in sys.path
    if added:
        sys.path.insert(0, ui_dir)
    try:
        from lib import logging_utils as st_log  # type: ignore[import-not-found]
        l1 = st_log.get_logger("dashboard")
        l2 = st_log.get_logger("review")
        parent = logging.getLogger("streamlit_ui")
        assert len(parent.handlers) == 1
        assert parent.propagate is False
        assert l1.name == "streamlit_ui.dashboard" and l2.name == "streamlit_ui.review"
    finally:
        if added and ui_dir in sys.path:
            sys.path.remove(ui_dir)
    log.info("PASS [6/7]: config/logging.json and streamlit_ui logger verified")


def test_snapshot_mode_writes_all_eight_categories_and_survives_unreachable_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify `LogCollector.run_once()` writes all 11 categories when one backend service is down.

    Mocks Docker CLI and HTTP health/stats endpoints with Redis unreachable, then asserts all
    category files exist with valid headers, health summaries, and mirrored MCP/A2A/guardrail logs.
    """
    log.info("--- [7/7] LogCollector --once snapshot mode across all 8 categories (with 1 service degraded) ---")

    def fake_run_cmd(cmd: list[str], *, timeout: float = 5.0):
        if cmd[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(cmd, 0, "engine=28.0.0 api=1.48 os=linux/amd64\n", "")
        if cmd[:3] == ["docker", "ps", "-a"]:
            rows = [
                json.dumps({"Names": "agent", "Image": "agent:v2.2.1", "State": "running", "Status": "Up 2 hours (healthy)"}),
                json.dumps({"Names": "postgres", "Image": "postgres:16", "State": "running", "Status": "Up 2 hours (healthy)"}),
            ]
            return subprocess.CompletedProcess(cmd, 0, "\n".join(rows) + "\n", "")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, "agent\npostgres\n", "")
        if cmd[:2] == ["docker", "stats"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "Name": "agent", "CPUPerc": "0.42%", "MemUsage": "180MiB / 8GiB", "MemPerc": "2.2%", "PIDs": "14", "NetIO": "1MB / 2MB",
            }) + "\n", "")
        if cmd[:2] == ["docker", "network"]:
            return subprocess.CompletedProcess(cmd, 0, "audit-net driver=bridge scope=local\n", "")
        if cmd[:2] == ["docker", "volume"]:
            return subprocess.CompletedProcess(cmd, 0, "invoice-auditor_pgdata\ninvoice-auditor_qdrant_data\n", "")
        if cmd[:2] == ["docker", "logs"]:
            target = cmd[-1]
            if target == "redis":
                return subprocess.CompletedProcess(cmd, 1, "", "Error: container redis paused")
            if target == "postgres":
                return subprocess.CompletedProcess(cmd, 0, "2026-11-23T08:21:27.042Z 2026-11-23 08:21:27.042 UTC [1] LOG:  database system is ready\n", "")
            if target == "agent":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    "2026-11-23T08:21:47.100Z 2026-11-23T08:21:47.100Z | INFO    | agent        | mcp.audit                 | event=mcp_tool_call server=mcp-rag tool=rag.retrieve_chunks agent=retrieval_agent status=ok duration_ms=12.4\n"
                    "2026-11-23T08:21:47.200Z 2026-11-23T08:21:47.200Z | INFO    | agent        | a2a.audit                 | event=a2a_task_complete agent=adk-rag-agent skill=answer_audit_query status=completed duration_ms=42.1\n"
                    "2026-11-23T08:21:47.300Z 2026-11-23T08:21:47.300Z | WARNING | agent        | guardrails.audit          | event=guardrail_blocked stage=query_input decision=block detector=local categories=prompt_attack findings=1\n",
                    "",
                )
            return subprocess.CompletedProcess(cmd, 0, f"2026-11-23T08:21:47.100Z 2026-11-23 08:21:47,100 INFO {target} started cleanly\n", "")
        if cmd[:3] == ["docker", "exec", "redis"]:
            return subprocess.CompletedProcess(cmd, 1, "", "container unreachable")
        if cmd[:3] == ["docker", "exec", "postgres"]:
            return subprocess.CompletedProcess(cmd, 0, "invoice_auditor|12 MB|5|1|7|10|4\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_http_get(url: str, *, timeout: float = 3.0):
        if ":8000/health" in url:
            return 200, json.dumps({"status": "ok", "monitor_alive": True, "dependencies": {"postgres": True, "qdrant": True, "redis": False, "mock_erp": True}})
        if ":8001/health" in url:
            return 200, json.dumps({"status": "ok", "postgres": True})
        if ":8501/_stcore/health" in url:
            return 200, "ok"
        if ":6333/readyz" in url:
            return 200, "all shards are ready"
        if url.endswith("/collections"):
            return 200, json.dumps({"result": {"collections": [{"name": "invoices"}]}})
        if "/collections/invoices" in url:
            return 200, json.dumps({"result": {"status": "green", "points_count": 18, "segments_count": 2}})
        return 404, "not found"

    monkeypatch.setattr(lc, "_run_cmd", fake_run_cmd)
    monkeypatch.setattr(lc, "_http_get", fake_http_get)

    collector = lc.LogCollector(logs_dir=tmp_path, project="invoice-auditor", tail="50")
    paths = collector.run_once()

    assert set(paths.keys()) == set(lc.CATEGORIES)
    for cat, path in paths.items():
        assert path.is_file(), f"Expected log file for {cat}"
        assert path.parent == tmp_path / cat
        assert DATETIME_LOG_RE.match(path.name), f"Bad datetime filename: {path.name}"
        text = path.read_text(encoding="utf-8")
        assert f"# Category  : {cat}" in text
        assert "snapshot_complete" in text

    # Unified system log contains chronologically merged entries including degraded redis warning
    sys_text = paths["system"].read_text(encoding="utf-8")
    assert "event=health_summary" in sys_text
    assert "redis=unreachable" in sys_text
    assert "audit_invoices=7" in paths["postgres"].read_text(encoding="utf-8")
    assert "points=18" in paths["qdrant"].read_text(encoding="utf-8")
    assert "docker.stats" in paths["docker"].read_text(encoding="utf-8")
    assert "event=mcp_tool_call" in paths["mcp"].read_text(encoding="utf-8")
    assert "event=a2a_task_complete" in paths["a2a"].read_text(encoding="utf-8")
    assert "event=guardrail_blocked" in paths["guardrails"].read_text(encoding="utf-8")
    log.info("PASS [7/7]: Snapshot mode wrote all 11 datetime log files cleanly with MCP + A2A + Guardrails mirroring & graceful degraded-service handling")


def test_docker_multiplexed_stream_decoder_and_api_stats_formatter():
    """Verify Docker 8-byte multiplexed frame decoding across partial chunks and `/stats` formatting."""
    log.info("--- [8/8] Docker Engine multiplexed stream decoder & /stats JSON formatter ---")
    import io
    import struct

    frame1 = b"2026-11-23T11:20:00.100Z line one\n"
    frame2_part1 = b"2026-11-23T11:20:01.200Z line "
    frame2_part2 = b"two\n"
    wire = (
        struct.pack(">BxxxI", 1, len(frame1)) + frame1
        + struct.pack(">BxxxI", 2, len(frame2_part1)) + frame2_part1
        + struct.pack(">BxxxI", 2, len(frame2_part2)) + frame2_part2
    )
    decoded = list(lc.decode_docker_multiplexed_stream(io.BytesIO(wire)))
    assert decoded == ["2026-11-23T11:20:00.100Z line one", "2026-11-23T11:20:01.200Z line two"]

    stats_line = lc.format_docker_api_stats(
        "agent",
        {
            "cpu_stats": {"cpu_usage": {"total_usage": 200_000_000}, "system_cpu_usage": 2_000_000_000, "online_cpus": 2},
            "precpu_stats": {"cpu_usage": {"total_usage": 100_000_000}, "system_cpu_usage": 1_000_000_000},
            "memory_stats": {"usage": 200 * 1024 * 1024, "limit": 4 * 1024 * 1024 * 1024, "stats": {"inactive_file": 0}},
            "pids_stats": {"current": 16},
            "networks": {"eth0": {"rx_bytes": 2048, "tx_bytes": 1024}},
        },
    )
    assert "container=agent" in stats_line and "cpu=20.00%" in stats_line and "pids=16" in stats_line
    log.info("PASS [8/8]: Docker Engine multiplexed framing and stats formatter verified")
