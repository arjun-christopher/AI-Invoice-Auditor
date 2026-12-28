"""Unit tests for the Auto-Bootstrapping CI/CD & Manual Test Runner (scripts/run_tests.py).

Verifies:
  1. parse_requirement_packages(): extracts all pinned packages from tests/requirements.txt
     while ignoring comments and blank lines.
  2. find_missing_packages() & is_package_installed(): detects installed vs missing packages cleanly.
  3. ensure_test_dependencies(): auto-installs missing dev packages when auto_install=True and
     respects --no-install (returns missing list without calling pip).
  4. build_pytest_command(): produces exact pytest commands for unit, integration, all, qa,
     security, load, and --cov modes.
  5. CLI --check-deps mode: reports environment status cleanly without running pytest.

Grouped log output: tests/unit/test_run_tests_runner.log
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import run_tests
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_run_tests_runner")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module-scoped test_run_tests_runner logs into a single file."""
    with capture_logs_to(__file__, logger_names=("test_run_tests_runner",)) as path:
        log.info("=== START: Auto-Bootstrapping Test Runner (scripts/run_tests.py) Unit Tests ===")
        yield path
        log.info("=== END: Auto-Bootstrapping Test Runner (scripts/run_tests.py) Unit Tests ===")


def test_parse_requirement_packages_reads_all_pinned_dev_tools():
    """Verify tests/requirements.txt parses pinned dev tools and keeps semgrep in isolated-sast."""
    log.info("--- [1/6] Parse unified tests/requirements.txt (dev deps + isolated-sast directive) ---")
    assert not (run_tests.ROOT / "tests" / "requirements-sast.txt").exists(), "Single unified tests/requirements.txt expected"
    dev_pkgs = run_tests.parse_requirement_packages(run_tests.DEV_REQUIREMENTS)
    sast_specs = run_tests.parse_isolated_sast_specs(run_tests.DEV_REQUIREMENTS)
    log.info("  dev packages (%d): %s", len(dev_pkgs), dev_pkgs)
    log.info("  isolated-sast specs (%d): %s", len(sast_specs), sast_specs)
    for required in ("pytest", "pytest-cov", "ruff", "black", "mypy", "responses", "locust"):
        assert required in dev_pkgs, f"Missing {required} in tests/requirements.txt"
    # Semgrep pins mcp==1.29.0 which clashes with fastmcp's mcp>=2.x; verify it stays in # isolated-sast:
    assert "semgrep" not in dev_pkgs, "semgrep must stay isolated via # isolated-sast: directive"
    assert any(spec.startswith("semgrep==") for spec in sast_specs), "Missing pinned semgrep in # isolated-sast:"
    log.info("PASS [1/6]: Unified tests/requirements.txt (conflict-free dev + isolated SAST) verified")


def test_find_missing_packages_detects_missing_and_installed(tmp_path: Path):
    """Verify find_missing_packages ignores comments/installed packages and returns uninstalled names."""
    log.info("--- [2/6] Detect installed vs missing Python packages cleanly ---")
    req = tmp_path / "reqs.txt"
    req.write_text("# comment\npytest==9.2.0\nnonexistent-fake-pkg-xyz==1.0.0\n", encoding="utf-8")
    missing = run_tests.find_missing_packages(req)
    log.info("  missing detected: %s", missing)
    assert missing == ["nonexistent-fake-pkg-xyz"]
    log.info("PASS [2/6]: Installed vs missing package detection verified")


def test_ensure_test_dependencies_auto_install_and_no_install(monkeypatch: pytest.MonkeyPatch):
    """Verify ensure_test_dependencies skips pip when auto_install=False and runs uv pip when True."""
    log.info("--- [3/6] ensure_test_dependencies() respects auto_install=True vs auto_install=False ---")
    invoked: list[list[str]] = []

    monkeypatch.setattr(run_tests, "find_missing_packages", lambda _p: ["ruff", "black"])
    monkeypatch.setattr(
        run_tests.subprocess,
        "run",
        lambda cmd, **_kw: (invoked.append(cmd), SimpleNamespace(returncode=0))[1],
    )

    # auto_install=False (--no-install) never invokes pip
    still = run_tests.ensure_test_dependencies(auto_install=False)
    assert still == ["ruff", "black"] and invoked == []

    # auto_install=True invokes uv pip install --python <exe> -r tests/requirements.txt
    run_tests.ensure_test_dependencies(auto_install=True)
    assert len(invoked) == 1
    assert "uv" in Path(invoked[0][0]).name
    assert invoked[0][1:4] == ["pip", "install", "--python"]
    assert str(run_tests.DEV_REQUIREMENTS) in invoked[0]
    log.info("PASS [3/6]: Auto-install invokes uv pip when enabled and skips cleanly under --no-install")


def test_ensure_semgrep_cli_creates_isolated_venv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Verify ensure_semgrep_cli creates an isolated uv venv and installs pinned semgrep when enabled."""
    log.info("--- [4/6] ensure_semgrep_cli() auto-installs Semgrep into an isolated venv ---")
    calls: list[list[str]] = []
    fake_venv = tmp_path / "semgrep-venv"
    monkeypatch.setattr(run_tests, "detect_semgrep_cli", lambda: None)
    monkeypatch.setattr(
        run_tests.subprocess,
        "run",
        lambda cmd, **_kw: (calls.append(cmd), SimpleNamespace(returncode=0))[1],
    )

    assert run_tests.ensure_semgrep_cli(auto_install=False, venv_dir=fake_venv) is None
    assert calls == []

    run_tests.ensure_semgrep_cli(auto_install=True, venv_dir=fake_venv)
    assert len(calls) == 2
    assert "uv" in Path(calls[0][0]).name and "venv" in calls[0] and str(fake_venv) in calls[0]
    assert "uv" in Path(calls[1][0]).name and calls[1][1:4] == ["pip", "install", "--python"]
    assert any(arg.startswith("semgrep==") for arg in calls[1])
    log.info("PASS [4/6]: Isolated Semgrep uv venv auto-provisioning verified")


def test_build_pytest_command_modes_and_coverage_flag():
    """Verify build_pytest_command builds pytest commands for all modes, --cov flags, and extra args."""
    log.info("--- [5/6] build_pytest_command() across unit, integration, qa, security, load & --cov ---")
    for mode in ("unit", "integration", "all", "qa", "security", "load"):
        cmd = run_tests.build_pytest_command(mode)
        assert "-m" in cmd and "pytest" in cmd
        log.info("  mode=%-11s -> %s", mode, " ".join(cmd[3:]))

    cov_cmd = run_tests.build_pytest_command("unit", with_cov=True, extra_args=["-k", "validation"])
    assert "--cov=core_agents" in cov_cmd and "--cov-report=term-missing" in cov_cmd
    assert "-k" in cov_cmd and "validation" in cov_cmd
    log.info("PASS [5/6]: All pytest runner command modes and coverage flags verified")


def test_cli_check_deps_and_host_cli_detection(capsys: pytest.CaptureFixture[str]):
    """Verify main(['--check-deps']) prints Python and host security CLI status with exit code 0 or 1."""
    log.info("--- [6/6] CLI --check-deps reports Python & host CLI status cleanly ---")
    rc = run_tests.main(["--check-deps"])
    captured = capsys.readouterr().out
    log.info("  --check-deps rc=%d | output=%s", rc, " | ".join(captured.strip().splitlines()))
    assert "Python:" in captured and "Semgrep CLI:" in captured and "Trivy CLI:" in captured and "OWASP ZAP CLI:" in captured
    assert rc in (0, 1)
    log.info("PASS [6/6]: --check-deps CLI verified")
