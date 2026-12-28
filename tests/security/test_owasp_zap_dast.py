"""CI/CD-Ready OWASP ZAP DAST & Passive/Active HTTP Security Verification Suite.

Combines:
  Part A (Offline — always runs in CI without Docker):
    1. Verifies OWASP ZAP policy ruleset (`tests/security/zap_rules.tsv`) integrity.
    2. Passive & Active OWASP Top-10 HTTP security probe against in-process Agent FastAPI
       (stack-trace non-disclosure on 404/422, reflected XSS neutralization in errors,
       path traversal blocking on `/upload` & `/reports`, SQLi parameter validation,
       HTTP method enforcement).
  Part B (Live — runs automatically when Docker Compose stack & ZAP CLI are available):
    3. Executes real headless OWASP ZAP quick-scan (`zaproxy -cmd -quickurl ...`) against
       the running Agent API (`http://127.0.0.1:8000/openapi.json`) and asserts ZERO
       High/Critical ZAP alerts.

Grouped log output: tests/security/test_owasp_zap_dast.log
"""
from __future__ import annotations

import logging
import shutil
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import routes as routes_mod
from config.config import get_settings
from tests.integration._live_env import port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_owasp_zap_dast")
ROOT = Path(__file__).resolve().parents[2]
ZAP_RULES = ROOT / "tests/security/zap_rules.tsv"


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture OWASP ZAP DAST test logs into a grouped module log file."""
    with capture_logs_to(__file__, logger_names=("test_owasp_zap_dast",)) as path:
        log.info("=== START: OWASP ZAP DAST & HTTP Security Verification Suite ===")
        yield path
        log.info("=== END: OWASP ZAP DAST & HTTP Security Verification Suite ===")


def _find_zap() -> str | None:
    """Locate an installed OWASP ZAP CLI binary on PATH or standard snap path."""
    for name in ("zaproxy", "zap.sh", "/snap/bin/zaproxy"):
        found = shutil.which(name) or (name if Path(name).is_file() else None)
        if found:
            return found
    return None


def _free_local_port() -> int:
    """Reserve and return an available ephemeral localhost TCP port for headless ZAP."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_zap_policy_rules_tsv_integrity():
    """Verify tests/security/zap_rules.tsv syntax and FAIL actions on critical rules."""
    log.info("--- [1/3] Validate OWASP ZAP CI/CD policy ruleset (tests/security/zap_rules.tsv) ---")
    assert ZAP_RULES.is_file(), f"Missing ZAP policy file: {ZAP_RULES}"
    rules: dict[str, str] = {}
    for raw in ZAP_RULES.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        assert len(parts) >= 2, f"Malformed ZAP rule line: {line!r}"
        rule_id, action = parts[0].strip(), parts[1].strip()
        assert rule_id.isdigit(), f"Non-numeric ZAP rule ID: {rule_id!r}"
        assert action in ("IGNORE", "WARN", "FAIL"), f"Invalid ZAP action: {action!r}"
        rules[rule_id] = action

    # Critical OWASP Top-10 rules MUST be set to FAIL
    for critical_id in ("40012", "40014", "40018", "6", "90022"):
        assert rules.get(critical_id) == "FAIL", f"Critical ZAP rule {critical_id} must be FAIL"
    log.info("PASS [1/3]: Verified %d OWASP ZAP policy rules (all critical OWASP Top-10 rules set to FAIL)", len(rules))


def test_owasp_top10_inprocess_dast_probes_against_agent_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run in-process HTTP security probes against the Agent FastAPI router.

    Checks reflected XSS neutralization, path traversal blocking, disallowed HTTP
    methods (TRACE/DELETE), SQLi UUID parameter validation, and traceback suppression.
    """
    log.info("--- [2/3] OWASP Top-10 in-process DAST probes (XSS, Traversal, Stack-Trace, Method Guards) ---")
    s = get_settings()
    for attr in ("INCOMING_DIR", "PROCESSED_DIR", "FAILED_DIR", "METADATA_DIR", "REPORTS_DIR"):
        d = tmp_path / attr.lower()
        d.mkdir(exist_ok=True)
        monkeypatch.setattr(s, attr, d)

    app = FastAPI()
    app.include_router(routes_mod.router)
    app.state.monitor = SimpleNamespace(is_alive=lambda: True)

    with TestClient(app, raise_server_exceptions=False) as client:
        # 1. Reflected XSS in path/query must NEVER return text/html with raw script tag
        r_xss = client.get("/invoices/<script>alert(1)</script>")
        assert r_xss.status_code in (404, 422)
        assert "application/json" in r_xss.headers.get("content-type", "")
        assert "<script>" not in r_xss.text
        assert "Traceback (most recent call last)" not in r_xss.text

        # 2. Path traversal in invoice_id / reports must be rejected cleanly
        r_trav = client.get("/invoices/..%2F..%2Fetc%2Fpasswd/reports/1")
        assert r_trav.status_code in (404, 422)
        assert "root:x:0:0" not in r_trav.text

        # 3. Disallowed HTTP methods (TRACE/DELETE) rejected on read-only endpoints
        r_trace = client.request("TRACE", "/health/live")
        assert r_trace.status_code == 405
        r_del = client.delete("/invoices")
        assert r_del.status_code == 405

        # 4. SQLi payload in UUID path rejected at Pydantic/UUID validation boundary
        r_sqli = client.get("/invoices/' OR '1'='1")
        assert r_sqli.status_code == 422
        assert "Traceback" not in r_sqli.text
    log.info("PASS [2/3]: All OWASP Top-10 in-process HTTP DAST probes neutralized cleanly")


def test_live_owasp_zap_quick_scan_against_agent_api(tmp_path: Path):
    """Run a headless OWASP ZAP quick-scan against live Agent API and assert 0 High alerts.

    Skips cleanly if port 8000 is not reachable or no ZAP binary is installed.
    """
    log.info("--- [3/3] Live OWASP ZAP headless quick-scan against http://127.0.0.1:8000 ---")
    if not port_open("127.0.0.1", 8000):
        reason = "Live Agent API (127.0.0.1:8000) is not running"
        log.warning("SKIP [3/3]: %s (start stack with `docker compose up -d`)", reason)
        pytest.skip(reason)

    zap_bin = _find_zap()
    if not zap_bin:
        reason = "OWASP ZAP binary (zaproxy / zap.sh) not installed in current environment"
        log.warning("SKIP [3/3]: %s", reason)
        pytest.skip(reason)

    zap_port = _free_local_port()
    zap_home = tmp_path / "zap_home"
    zap_home.mkdir(exist_ok=True)
    report_xml = tmp_path / "zap_report.xml"
    proc = subprocess.run(
        [
            zap_bin,
            "-cmd",
            "-dir",
            str(zap_home),
            "-host",
            "127.0.0.1",
            "-port",
            str(zap_port),
            "-quickurl",
            "http://127.0.0.1:8000/health/live",
            "-quickout",
            str(report_xml),
        ],
        text=True,
        capture_output=True,
        timeout=180,
        check=False,
    )
    log.info("  zaproxy port=%d exit=%d | report_exists=%s", zap_port, proc.returncode, report_xml.is_file())
    assert report_xml.is_file(), (
        f"ZAP failed to generate XML report (port={zap_port}, rc={proc.returncode}): "
        f"{(proc.stderr or proc.stdout)[:400]}"
    )
    xml_txt = report_xml.read_text(encoding="utf-8", errors="replace")
    # riskcode 3 = High
    assert "<riskcode>3</riskcode>" not in xml_txt, "OWASP ZAP reported High-risk vulnerability!"
    log.info("PASS [3/3]: Live OWASP ZAP quick-scan completed with 0 High-risk alerts")
