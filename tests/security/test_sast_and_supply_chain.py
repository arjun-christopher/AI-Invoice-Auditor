"""CI/CD-Ready SAST (`semgrep`) & Container/Supply-Chain Security (`trivy`) Test Suite.

Runs real security scanners offline / in CI:
  1. `semgrep`: executes custom ruleset `tests/security/semgrep_rules.yaml` across all
     11 source packages and asserts ZERO blocking security findings.
  2. `trivy config`: scans all 3 Dockerfiles (`core_agents/Dockerfile`,
     `mock_erp/Dockerfile`, `streamlit_ui/Dockerfile`) and `compose.yaml` for
     HIGH/CRITICAL IaC misconfigurations.
  3. `trivy fs --scanners secret`: scans tracked repository files (excluding gitignored
     `.env` and runtime artifacts) and asserts ZERO leaked secrets/credentials.
  4. `trivy fs --scanners vuln`: verifies dependency manifest scanning works cleanly
     against all 3 `requirements.txt` files and logs any actionable findings.

Grouped log output: tests/security/test_sast_and_supply_chain.log
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.log_helper import capture_logs_to

log = logging.getLogger("test_sast_and_supply_chain")
ROOT = Path(__file__).resolve().parents[2]
SEMGREP_RULES = ROOT / "tests/security/semgrep_rules.yaml"
SOURCE_TARGETS = [
    "a2a_servers",
    "api",
    "config",
    "core_agents",
    "integrations",
    "mcp_servers",
    "mock_erp",
    "scripts",
    "streamlit_ui",
    "workflows",
    "main.py",
]


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture SAST and Trivy test log output into the module log file."""
    with capture_logs_to(__file__, logger_names=("test_sast_and_supply_chain",)) as path:
        log.info("=== START: SAST (Semgrep) & Container/Supply-Chain (Trivy) Security Tests ===")
        yield path
        log.info("=== END: SAST (Semgrep) & Container/Supply-Chain (Trivy) Security Tests ===")


def _find_semgrep() -> tuple[str | None, dict[str, str]]:
    """Locate the `semgrep` binary and build an isolated subprocess environment.

    Checks PATH and known cache/venv install locations, disables Semgrep telemetry,
    prepends the binary directory to PATH, and adjusts PYTHONPATH when running from
    an auxiliary `qa_site` or dedicated `semgrep-venv`. Returns `(path_or_none, env)`.
    """
    env = dict(os.environ)
    env["SEMGREP_SEND_METRICS"] = "off"
    candidates = (
        shutil.which("semgrep"),
        str(Path.home() / ".cache" / "invoice-auditor" / "semgrep-venv" / "bin" / "semgrep"),
        "/tmp/invoice-auditor-semgrep-venv/bin/semgrep",
        "/qa_site/bin/semgrep",
        "/tmp/qa_site/bin/semgrep",
    )
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            bin_dir = str(Path(candidate).parent)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            # Isolate semgrep's own site-packages when running from an auxiliary qa_site
            if "/qa_site/" in candidate:
                env["PYTHONPATH"] = str(Path(candidate).parents[1])
            elif "semgrep-venv" in candidate:
                env.pop("PYTHONPATH", None)
            return candidate, env
    return None, env


def _find_trivy() -> str | None:
    """Return the resolved path to the `trivy` CLI binary on PATH, or None."""
    return shutil.which("trivy")


def test_semgrep_custom_sast_zero_findings():
    """Run Semgrep with the repository ruleset and assert zero ERROR findings.

    Executes `semgrep scan --json` across all entries in `SOURCE_TARGETS`, parses the
    JSON report, logs any blocking ERROR findings, and fails if any exist. Skips cleanly
    when `semgrep` is not installed.
    """
    log.info("--- [1/4] Semgrep SAST scan with tests/security/semgrep_rules.yaml ---")
    assert SEMGREP_RULES.is_file(), f"Missing Semgrep ruleset: {SEMGREP_RULES}"
    semgrep_bin, env = _find_semgrep()
    if not semgrep_bin:
        log.warning("SKIP [1/4]: semgrep CLI not installed")
        pytest.skip("semgrep CLI not installed (install via tests/requirements.txt)")

    proc = subprocess.run(
        [
            semgrep_bin,
            "scan",
            "--config",
            str(SEMGREP_RULES),
            "--metrics=off",
            "--no-git-ignore",
            "--json",
            *SOURCE_TARGETS,
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.stdout.strip(), f"Semgrep produced no JSON output: stderr={proc.stderr[:400]}"
    report = json.loads(proc.stdout)
    results = report.get("results") or []
    errors = [r for r in results if str(r.get("extra", {}).get("severity", "")).upper() == "ERROR"]
    log.info(
        "  semgrep scanned files=%d | total_findings=%d | blocking_errors=%d",
        len(report.get("paths", {}).get("scanned", [])),
        len(results),
        len(errors),
    )
    for r in errors:
        log.error(
            "  SEMGREP ERROR: %s:%s [%s] %s",
            r.get("path"),
            r.get("start", {}).get("line"),
            r.get("check_id"),
            r.get("extra", {}).get("message"),
        )
    assert errors == [], f"Blocking Semgrep SAST errors found: {len(errors)}"
    log.info("PASS [1/4]: Semgrep SAST scan clean (0 blocking security findings)")


def _trivy_cache_args(*, skip_db_update: bool = True) -> list[str]:
    """Return CLI arguments pointing Trivy at `TRIVY_CACHE_DIR` or `/tmp/trivy_cache`."""
    args = ["--cache-dir", os.environ.get("TRIVY_CACHE_DIR", "/tmp/trivy_cache"), "--timeout", "10m"]
    if skip_db_update and os.environ.get("TRIVY_SKIP_DB_UPDATE", "").strip().lower() in ("1", "true", "yes"):
        args.append("--skip-db-update")
    return args


def test_trivy_config_iac_dockerfiles_zero_high_critical():
    """Run `trivy config` on Dockerfiles and Compose manifests for HIGH/CRITICAL issues.

    Skips non-source directories and `.dockerignore` files, parses the JSON output,
    and asserts no misconfiguration entry has `Status == "FAIL"`. Skips if `trivy` is
    unavailable.
    """
    log.info("--- [2/4] Trivy IaC config scan on all 3 Dockerfiles & compose.yaml (HIGH/CRITICAL) ---")
    trivy = _find_trivy()
    if not trivy:
        log.warning("SKIP [2/4]: trivy binary not installed in current container/host")
        pytest.skip("trivy CLI not installed")

    proc = subprocess.run(
        [
            trivy,
            "config",
            *_trivy_cache_args(skip_db_update=False),
            "--skip-version-check",
            "--severity",
            "HIGH,CRITICAL",
            "--skip-dirs",
            ".git,logs,outputs,data,tests",
            "--skip-files",
            "core_agents/Dockerfile.dockerignore,mock_erp/Dockerfile.dockerignore,streamlit_ui/Dockerfile.dockerignore",
            "--format",
            "json",
            ".",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, f"Trivy config failed: {proc.stderr[:400]}"
    data = json.loads(proc.stdout or "{}")
    misconfigs = []
    for res in data.get("Results") or []:
        for m in res.get("Misconfigurations") or []:
            if m.get("Status") == "FAIL":
                misconfigs.append(f"{res.get('Target')}:{m.get('ID')}:{m.get('Severity')}:{m.get('Title')}")
    log.info("  trivy config targets=%d | high_critical_fails=%d", len(data.get("Results") or []), len(misconfigs))
    assert misconfigs == [], f"Trivy HIGH/CRITICAL IaC misconfigurations: {misconfigs}"
    log.info("PASS [2/4]: Trivy IaC scan passed with 0 HIGH/CRITICAL misconfigurations")


def test_trivy_fs_secret_scan_zero_leaked_secrets_in_tracked_files():
    """Run `trivy fs --scanners secret` and assert zero leaked credentials in source files.

    Excludes gitignored `.env` and runtime/test directories, parses the JSON scan
    results, and fails if any secret finding is reported. Skips if `trivy` is absent.
    """
    log.info("--- [3/4] Trivy filesystem secret scan (excludes gitignored .env & runtime dirs) ---")
    trivy = _find_trivy()
    if not trivy:
        log.warning("SKIP [3/4]: trivy binary not installed in current container/host")
        pytest.skip("trivy CLI not installed")

    proc = subprocess.run(
        [
            trivy,
            "fs",
            *_trivy_cache_args(),
            "--skip-version-check",
            "--scanners",
            "secret",
            "--skip-dirs",
            ".git,logs,outputs,data,tests",
            "--skip-files",
            ".env",
            "--format",
            "json",
            ".",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, f"Trivy secret scan failed: {proc.stderr[:400]}"
    data = json.loads(proc.stdout or "{}")
    secrets_found = []
    for res in data.get("Results") or []:
        for sec in res.get("Secrets") or []:
            secrets_found.append(f"{res.get('Target')}:{sec.get('StartLine')}:{sec.get('RuleID')}")
    log.info("  trivy secret scan findings=%d", len(secrets_found))
    assert secrets_found == [], f"Trivy detected leaked secrets in tracked files: {secrets_found}"
    log.info("PASS [3/4]: Trivy secret scan passed with 0 leaked secrets in tracked source files")


def test_trivy_fs_dependency_manifest_vuln_audit():
    """Run `trivy fs --scanners vuln` across requirements manifests for CRITICAL CVEs.

    Scans repository dependency files with `--severity CRITICAL`, collects any matching
    vulnerabilities from the JSON output, and asserts the list is empty. Skips if `trivy`
    is unavailable.
    """
    log.info("--- [4/4] Trivy dependency vulnerability audit across all 3 requirements.txt files ---")
    trivy = _find_trivy()
    if not trivy:
        log.warning("SKIP [4/4]: trivy binary not installed in current container/host")
        pytest.skip("trivy CLI not installed")

    proc = subprocess.run(
        [
            trivy,
            "fs",
            *_trivy_cache_args(),
            "--skip-version-check",
            "--scanners",
            "vuln",
            "--severity",
            "CRITICAL",
            "--skip-dirs",
            ".git,logs,outputs,data,tests",
            "--format",
            "json",
            ".",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, f"Trivy vuln scan failed: {proc.stderr[:400]}"
    data = json.loads(proc.stdout or "{}")
    criticals = []
    for res in data.get("Results") or []:
        for v in res.get("Vulnerabilities") or []:
            criticals.append(
                f"{res.get('Target')}:{v.get('PkgName')}=={v.get('InstalledVersion')}:{v.get('VulnerabilityID')}"
            )
    log.info("  trivy CRITICAL CVEs across requirements.txt: %d %s", len(criticals), criticals[:5])
    assert criticals == [], f"Trivy CRITICAL CVEs found in pinned dependencies: {criticals}"
    log.info("PASS [4/4]: Trivy dependency scan passed with 0 CRITICAL CVEs")
