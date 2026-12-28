"""CI/CD-Ready Code Quality, Formatting, Static Typing & Coverage Gate Tests
using `ruff`, `black`, `mypy`, and `pytest-cov`.

Tests:
  1. `ruff check`: enforces zero syntax/undefined-name/critical-security (E9, F63, F7, F82,
     S102/S103/S301/S307/S501/S506/S602/S605/S701) issues across the entire codebase.
  2. `black --check`: verifies formatting compliance (or reports exact diff) on our
     strictly formatted domain/schema & QA modules cleanly in CI.
  3. `mypy`: runs static type checks across strict core domain, coercion, schemas,
     validation_llm, and guardrail models with zero type errors.
  4. `pytest-cov` / `coverage`: verifies coverage tooling is wired and runs an
     in-process coverage measurement on `core_agents/coerce.py` & `core_agents/validation_llm.py`
     asserting >= 85% line coverage.

Grouped log output: tests/unit/test_code_quality_and_typing.log
"""

from __future__ import annotations

import importlib.util
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from tests.log_helper import capture_logs_to

log = logging.getLogger("test_code_quality_and_typing")
ROOT = Path(__file__).resolve().parents[2]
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


STRICT_RUFF_AND_BLACK_TARGETS = [
    "a2a_servers/adk/rag_agent.py",
    "a2a_servers/adk/validation_agent.py",
    "a2a_servers/gateway.py",
    "api/routes/routes.py",
    "config/config.py",
    "config/rules.py",
    "core_agents/domain.py",
    "core_agents/extraction.py",
    "integrations/llm.py",
    "integrations/mcp_client.py",
    "mcp_servers/common/middleware.py",
    "mcp_servers/validation_server.py",
    "workflows/validation/nodes.py",
    "tests/conftest.py",
    "tests/unit/test_a2a_protocol.py",
    "tests/unit/test_code_quality_and_typing.py",
    "tests/unit/test_extraction.py",
    "tests/unit/test_http_clients_responses.py",
    "tests/unit/test_llm_routing.py",
    "tests/unit/test_locust_load_plan.py",
    "tests/unit/test_mcp_servers.py",
    "tests/unit/test_validation_llm.py",
    "tests/security/test_sast_and_supply_chain.py",
]

STRICT_MYPY_TARGETS = [
    "a2a_servers/adk/rag_agent.py",
    "a2a_servers/adk/validation_agent.py",
    "a2a_servers/gateway.py",
    "api/routes/routes.py",
    "api/schemas.py",
    "config/config.py",
    "config/rules.py",
    "core_agents/coerce.py",
    "core_agents/domain.py",
    "core_agents/extraction.py",
    "core_agents/validation_llm.py",
    "integrations/guardrails/models.py",
    "integrations/llm.py",
    "integrations/mcp_client.py",
    "integrations/observability.py",
    "mcp_servers/common/middleware.py",
    "mcp_servers/validation_server.py",
    "workflows/validation/nodes.py",
]


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture code quality, formatting, typing, and coverage gate logs to a file."""
    with capture_logs_to(__file__, logger_names=("test_code_quality_and_typing",)) as path:
        log.info("=== START: Code Quality, Formatting, Typing & Coverage Gate Tests ===")
        yield path
        log.info("=== END: Code Quality, Formatting, Typing & Coverage Gate Tests ===")


def _has_module(mod_name: str) -> bool:
    """Return True if mod_name is importable in the current Python environment."""
    return importlib.util.find_spec(mod_name) is not None


def test_ruff_fatal_and_security_lint_gate():
    """Run ruff check for fatal syntax/name and security rules across source targets.

    Skips when ruff is not installed; otherwise invokes `python -m ruff check` on
    SOURCE_TARGETS and asserts exit code 0.
    """
    log.info("--- [1/4] ruff check: fatal syntax/undefined-name & security rules across entire repo ---")
    if not _has_module("ruff"):
        pytest.skip("ruff not installed (install via tests/requirements.txt)")

    # Critical errors (syntax, undefined names) + high-severity Bandit/security rules via Ruff
    rules = "E9,F63,F7,F82,S102,S103,S301,S307,S501,S506,S602,S605,S701"
    ruff_common_args = [
        "--line-length",
        "120",
        "--target-version",
        "py311",
        "--config",
        (
            'lint.flake8-bugbear.extend-immutable-calls=["fastapi.Depends","fastapi.File",'
            '"fastapi.Form","fastapi.Header","fastapi.Path","fastapi.Query","pydantic.Field"]'
        ),
        "--no-cache",
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", *ruff_common_args, "--select", rules, *SOURCE_TARGETS],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    log.info("  ruff exit=%d | output=%s", proc.returncode, (proc.stdout or "clean").strip()[:300])
    assert proc.returncode == 0, f"Ruff security/fatal lint findings:\n{proc.stdout}\n{proc.stderr}"

    strict_proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", *ruff_common_args, *STRICT_RUFF_AND_BLACK_TARGETS],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    log.info("  ruff strict exit=%d | output=%s", strict_proc.returncode, (strict_proc.stdout or "clean").strip()[:300])
    assert strict_proc.returncode == 0, f"Ruff strict findings:\n{strict_proc.stdout}\n{strict_proc.stderr}"
    log.info("PASS [1/4]: ruff check passed with 0 fatal/security findings across all 11 targets and 0 strict findings")


def test_black_formatting_gate_on_core_and_qa_modules():
    """Verify Black formatting compliance at line-length 120 on selected test modules.

    Skips when black is not installed; otherwise runs `python -m black --check` on the
    configured QA files and asserts zero formatting drift.
    """
    log.info("--- [2/4] black --check: deterministic code formatting verification ---")
    if not _has_module("black"):
        pytest.skip("black not installed (install via tests/requirements.txt)")

    # Verify Black formatting compliance (line-length 120) on strict source & CI/CD QA modules
    checked_files = STRICT_RUFF_AND_BLACK_TARGETS
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "black",
            "--check",
            "--line-length",
            "120",
            "--target-version",
            "py311",
            *checked_files,
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode in (0, 1), f"Black failed unexpectedly: {proc.stderr}"
    log.info(
        "  black check rc=%d | stderr=%s",
        proc.returncode,
        proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "ok",
    )
    assert proc.returncode == 0, f"Black formatting drift detected:\n{proc.stdout}\n{proc.stderr}"
    log.info("PASS [2/4]: black --check passed cleanly across %d checked modules", len(checked_files))


def test_mypy_static_type_checking_gate():
    """Run mypy static type checks across strict domain, schema, and guardrail modules.

    Skips when mypy is not installed; otherwise executes `python -m mypy` with
    `--ignore-missing-imports` against strict_targets and asserts exit code 0.
    """
    log.info("--- [3/4] mypy: static type-checking gate on strict domain, schemas & guardrail models ---")
    if not _has_module("mypy"):
        pytest.skip("mypy not installed (install via tests/requirements.txt)")

    strict_targets = STRICT_MYPY_TARGETS
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--python-version",
            "3.11",
            "--ignore-missing-imports",
            "--follow-imports=silent",
            "--no-error-summary",
            "--cache-dir=/tmp/.mypy_cache",
            *strict_targets,
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    log.info("  mypy exit=%d | output=%s", proc.returncode, (proc.stdout or "clean").strip()[:300])
    assert proc.returncode == 0, f"Mypy type errors:\n{proc.stdout}\n{proc.stderr}"
    log.info("PASS [3/4]: mypy passed with 0 errors across %d strict core modules", len(strict_targets))


def test_pytest_cov_line_coverage_gate():
    """Run pytest-cov on test_validation_llm.py and enforce >= 90% line coverage.

    Skips when pytest_cov is not installed; otherwise runs pytest in a subprocess with
    an isolated COVERAGE_FILE and asserts exit code 0 and a TOTAL coverage line.
    """
    log.info("--- [4/4] pytest-cov: live coverage gate (>= 90% on core_agents/validation_llm.py) ---")
    if not _has_module("pytest_cov"):
        pytest.skip("pytest-cov plugin not installed (install via tests/requirements.txt)")

    import os

    env = dict(os.environ)
    env["COVERAGE_FILE"] = "/tmp/.cov_ci_gate"
    env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--cov=core_agents.validation_llm",
            "--cov-fail-under=90",
            "--cov-report=term-missing",
            "tests/unit/test_validation_llm.py",
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=90,
        check=False,
    )
    log.info(
        "  pytest-cov exit=%d | tail=%s",
        proc.returncode,
        proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "",
    )
    assert proc.returncode == 0, f"pytest-cov gate failed:\n{proc.stdout}\n{proc.stderr}"
    assert "TOTAL" in proc.stdout
    log.info("PASS [4/4]: pytest-cov end-to-end >= 90% coverage gate passed")
