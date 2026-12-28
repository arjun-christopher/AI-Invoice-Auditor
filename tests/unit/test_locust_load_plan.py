"""CI/CD-Ready Locust Performance & Load Plan Verification Suite.

Validates `tests/integration/locustfile.py` 100% offline using clean child processes
(avoiding in-process gevent monkey-patching conflicts with pytest/asyncio/ssl):
  1. Static AST audit of `tests/integration/locustfile.py`: confirms all 3 weighted
     user classes (`AuditorDashboardUser`, `A2ADiscoveryUser`, `ErpReadUser`),
     `@task` definitions, and the CI SLA exit-code listener exist.
  2. Child-process verification of `_enforce_ci_sla_thresholds`: confirms exit code
     stays 0 on healthy metrics and trips to 1 on high fail_ratio or p95 > SLA.
  3. Real headless Locust CLI load burst (`locust -f tests/integration/locustfile.py
     --headless -u 6 -r 6 -t 5s`) against an ephemeral local FastAPI/uvicorn ASGI
     server hosting the real Agent API router, asserting exit code 0 & 0% failures.

Grouped log output: tests/unit/test_locust_load_plan.log
"""

from __future__ import annotations

import ast
import importlib.util
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI

from api.routes import routes as routes_mod
from integrations import repositories as repo_mod
from integrations import vector_store
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_locust_load_plan")
ROOT = Path(__file__).resolve().parents[2]
LOCUSTFILE = ROOT / "tests/integration/locustfile.py"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module logs into the paired grouped log file for the test session."""
    with capture_logs_to(__file__, logger_names=("test_locust_load_plan",)) as path:
        log.info("=== START: Locust Performance & Load Plan Verification Tests ===")
        yield path
        log.info("=== END: Locust Performance & Load Plan Verification Tests ===")


def _free_port() -> int:
    """Bind an ephemeral localhost TCP socket and return an available port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _has_locust() -> bool:
    """Return True when the `locust` package is importable in the current environment."""
    return importlib.util.find_spec("locust") is not None


def _locust_env() -> dict[str, str]:
    """Return a shallow copy of `os.environ` for isolated Locust subprocess invocations."""
    env = dict(os.environ)
    # Keep locust's own site-packages cleanly resolvable in child subprocess
    return env


def test_locustfile_structure_user_classes_and_tasks():
    """Parse `locustfile.py` AST to confirm all 3 user classes, task methods, and SLA hook exist."""
    log.info("--- [1/3] Validate tests/integration/locustfile.py AST structure & user classes ---")
    assert LOCUSTFILE.is_file(), f"Missing locustfile: {LOCUSTFILE}"
    tree = ast.parse(LOCUSTFILE.read_text(encoding="utf-8"), filename=str(LOCUSTFILE))
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    for cls_name in ("AuditorDashboardUser", "A2ADiscoveryUser", "ErpReadUser"):
        assert cls_name in classes, f"Missing Locust user class {cls_name}"
        methods = [m for m in classes[cls_name].body if isinstance(m, ast.FunctionDef)]
        assert len(methods) >= 1, f"{cls_name} must define at least 1 @task method"

    fn_names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert "_enforce_ci_sla_thresholds" in fn_names
    log.info("PASS [1/3]: Verified 3 Locust user classes & CI SLA listener in locustfile.py")


def test_locust_ci_sla_threshold_listener_in_clean_subprocess():
    """Verify `_enforce_ci_sla_thresholds` in a subprocess to avoid in-process gevent patching.

    Runs an inline Python script that feeds healthy, high-fail-ratio, and high-p95 stats stubs
    into the listener and asserts the expected `process_exit_code` values (0 vs 1).
    """
    log.info("--- [2/3] Verify _enforce_ci_sla_thresholds in clean subprocess (healthy vs fail_ratio vs p95) ---")
    if not _has_locust():
        pytest.skip("locust not installed (install via tests/requirements.txt)")

    code = """
from types import SimpleNamespace
from tests.integration import locustfile

def _env(n, fail_ratio, p95):
    return SimpleNamespace(
        stats=SimpleNamespace(total=SimpleNamespace(
            num_requests=n,
            fail_ratio=fail_ratio,
            get_response_time_percentile=lambda _p: p95,
        )),
        process_exit_code=0,
    )

e_ok = _env(100, 0.0, 120.0)
locustfile._enforce_ci_sla_thresholds(e_ok)
assert e_ok.process_exit_code == 0

e_err = _env(100, 0.10, 120.0)
locustfile._enforce_ci_sla_thresholds(e_err)
assert e_err.process_exit_code == 1

e_slow = _env(100, 0.0, 9999.0)
locustfile._enforce_ci_sla_thresholds(e_slow)
assert e_slow.process_exit_code == 1
print("SLA_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=_locust_env(),
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0 and "SLA_OK" in proc.stdout, f"Subprocess failed:\n{proc.stdout}\n{proc.stderr}"
    log.info("PASS [2/3]: CI/CD Locust SLA threshold listener enforced error & p95 latency gates")


def test_locust_headless_cli_burst_against_ephemeral_agent_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Run a 5-second headless Locust CLI burst against an ephemeral local FastAPI server.

    Stubs repository, vector store, and runner calls behind the real Agent API router plus A2A
    discovery endpoints, starts uvicorn on a free port, and asserts exit code 0 with 0 failures.
    """
    log.info("--- [3/3] Run real headless Locust CLI burst (6 users, 5s) against ephemeral Agent FastAPI ---")
    if not _has_locust():
        pytest.skip("locust not installed (install via tests/requirements.txt)")

    monkeypatch.setattr(
        repo_mod,
        "list_invoices",
        lambda **kw: [{"invoice_id": "11111111-2222-3333-4444-555555555555", "status": "approved"}],
    )
    monkeypatch.setattr(vector_store, "count_points", lambda *_a, **_kw: 42)
    monkeypatch.setattr(
        routes_mod.runner,
        "ask",
        lambda q, **kw: {"answer": "Hello!", "route": "conversational", "answer_source": "default"},
    )

    app = FastAPI()
    app.include_router(routes_mod.router)
    app.state.monitor = SimpleNamespace(is_alive=lambda: True)

    @app.get("/.well-known/agent-card.json")
    def _card():
        return {"name": "lg-invoice-auditor", "version": "1.0.0"}

    @app.get("/a2a/v1/agents")
    def _agents():
        return {"agents": ["orchestrator", "validation", "rag"]}

    # Start an ephemeral uvicorn server in a daemon thread and wait until ready
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()

    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "Ephemeral FastAPI server failed to start"

    csv_prefix = tmp_path / "locust_ci"
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "locust",
                "-f",
                str(LOCUSTFILE),
                "--headless",
                "-u",
                "6",
                "-r",
                "6",
                "-t",
                "5s",
                "--host",
                f"http://127.0.0.1:{port}",
                "--csv",
                str(csv_prefix),
                "--only-summary",
            ],
            cwd=ROOT,
            env=_locust_env(),
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        log.info("  locust CLI exit=%d | summary_tail=%s", proc.returncode, (proc.stderr or proc.stdout).strip()[-280:])
        assert proc.returncode == 0, f"Headless Locust burst failed:\n{proc.stdout}\n{proc.stderr}"
        # Parse Locust's aggregated CSV row and confirm requests succeeded with zero failures
        stats_csv = Path(f"{csv_prefix}_stats.csv")
        assert stats_csv.is_file(), "Locust did not write CSV stats report"
        rows = [ln.split(",") for ln in stats_csv.read_text(encoding="utf-8").splitlines() if ln.strip()]
        agg = next((r for r in rows if len(r) > 3 and r[1] == "Aggregated"), None)
        assert agg is not None
        req_count, fail_count = int(agg[2]), int(agg[3])
        log.info("  Locust CSV Aggregated: requests=%d failures=%d", req_count, fail_count)
        assert req_count >= 5 and fail_count == 0
    finally:
        server.should_exit = True
        t.join(timeout=5)
    log.info("PASS [3/3]: Headless Locust CLI load burst passed with 0%% failures and CSV artifacts")
