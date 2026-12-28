#!/usr/bin/env python3
"""Cross-platform Auto-Bootstrapping Test Runner for AI Invoice Auditor (Manual & CI/CD).

Automatically checks and installs missing packages from ``tests/requirements.txt``
(and ``core_agents/requirements.txt`` if needed) before invoking ``pytest``, so any
developer or CI/CD runner can execute the full QA, Security, Load, and AI Eval suites
with a single command:

    python3 scripts/run_tests.py                  # Auto-install missing dev deps + run offline unit/QA/SAST/Load suites
    python3 scripts/run_tests.py --all            # Run all unit + security + integration/DAST suites
    python3 scripts/run_tests.py --unit           # Run tests/unit
    python3 scripts/run_tests.py --integration    # Run tests/integration
    python3 scripts/run_tests.py --qa             # Run ruff, black, mypy, pytest-cov, responses suites
    python3 scripts/run_tests.py --security       # Run Semgrep, Trivy, OWASP ZAP, Guardrails & Red-Team suites
    python3 scripts/run_tests.py --load           # Run Locust load plan verification
    python3 scripts/run_tests.py --cov            # Run tests/unit with full pytest-cov coverage report
    python3 scripts/run_tests.py --no-install ... # Skip auto-install (for pre-baked air-gapped CI images)
    python3 scripts/run_tests.py --check-deps     # Check installed vs missing packages/CLIs without running tests
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEV_REQUIREMENTS = ROOT / "tests" / "requirements.txt"
CORE_REQUIREMENTS = ROOT / "core_agents" / "requirements.txt"
DEFAULT_SEMGREP_VENV = Path.home() / ".cache" / "invoice-auditor" / "semgrep-venv"

# Map PyPI distribution names -> Python import module names
_IMPORT_NAME_MAP: dict[str, str] = {
    "pytest-cov": "pytest_cov",
    "python-docx": "docx",
    "pillow": "PIL",
    "pyyaml": "yaml",
    "pyjwt": "jwt",
    "qdrant-client": "qdrant_client",
    "imap-tools": "imap_tools",
    "guardrails-ai": "guardrails",
    "langchain-core": "langchain_core",
    "langchain-text-splitters": "langchain_text_splitters",
    "langgraph-checkpoint-postgres": "langgraph.checkpoint.postgres",
    "a2a-sdk": "a2a",
    "google-adk": "google.adk",
    "pydantic-settings": "pydantic_settings",
    "prometheus-client": "prometheus_client",
}

_SUITE_TARGETS: dict[str, list[str]] = {
    "unit": ["tests/unit"],
    "integration": ["tests/integration"],
    "all": ["tests/unit", "tests/security", "tests/integration"],
    "qa": [
        "tests/unit/test_code_quality_and_typing.py",
        "tests/unit/test_http_clients_responses.py",
        "tests/unit/test_validation_llm.py",
        "tests/unit/test_adk_model_and_bridge.py",
        "tests/unit/test_ollama_setup_and_llm_json.py",
        "tests/unit/test_a2a_client_and_mcp_registry.py",
    ],
    "security": [
        "tests/security",
    ],
    "load": [
        "tests/unit/test_locust_load_plan.py",
    ],
    "observability": [
        "tests/unit/test_observability.py",
        "tests/integration/test_observability_live.py",
    ],
}


def parse_requirement_packages(req_file: Path) -> list[str]:
    """Extract normalized package names from a requirements.txt file."""
    if not req_file.is_file():
        return []
    pkgs: list[str] = []
    for raw in req_file.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        name = re.split(r"[=<>!~;\[\s]", line, maxsplit=1)[0].strip().lower()
        if name:
            pkgs.append(name)
    return pkgs


def parse_isolated_sast_specs(req_file: Path | None = None) -> list[str]:
    """Extract pinned `# isolated-sast: <pkg==ver>` specs from tests/requirements.txt."""
    path = req_file or DEV_REQUIREMENTS
    if not path.is_file():
        return []
    specs: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*#\s*isolated-sast\s*:\s*(.+?)\s*$", raw, re.IGNORECASE)
        if m:
            for token in m.group(1).split():
                if token and not token.startswith("#"):
                    specs.append(token)
    return specs


def is_package_installed(pkg_name: str) -> bool:
    """Return True if a Python package is importable in the current interpreter."""
    mod = _IMPORT_NAME_MAP.get(pkg_name.lower(), pkg_name.lower().replace("-", "_"))
    try:
        return importlib.util.find_spec(mod) is not None
    except ModuleNotFoundError:
        return False


def find_missing_packages(req_file: Path) -> list[str]:
    """Return list of packages listed in ``req_file`` that are not importable."""
    return [pkg for pkg in parse_requirement_packages(req_file) if not is_package_installed(pkg)]


def detect_semgrep_cli() -> str | None:
    """Locate Semgrep CLI on PATH or inside the isolated invoice-auditor semgrep venv."""
    candidates = [
        shutil.which("semgrep"),
        str(DEFAULT_SEMGREP_VENV / "bin" / "semgrep"),
        str(DEFAULT_SEMGREP_VENV / "Scripts" / "semgrep.exe"),
        "/tmp/invoice-auditor-semgrep-venv/bin/semgrep",
        "/qa_site/bin/semgrep",
        "/tmp/qa_site/bin/semgrep",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def detect_uv_cli() -> str:
    """Locate the `uv` CLI binary (preferred fast installer matching Dockerfiles & CI/CD)."""
    candidates = (
        shutil.which("uv"),
        str(Path.home() / ".local" / "bin" / "uv"),
        str(Path.home() / ".cargo" / "bin" / "uv"),
        "/usr/local/bin/uv",
    )
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    return "uv"


def ensure_semgrep_cli(*, auto_install: bool = True, venv_dir: Path | None = None) -> str | None:
    """Ensure Semgrep is available in an isolated uv venv (prevents mcp==1.29.0 vs fastmcp mcp>=2 clash)."""
    existing = detect_semgrep_cli()
    sast_specs = parse_isolated_sast_specs(DEV_REQUIREMENTS)
    if existing or not auto_install or not sast_specs:
        return existing

    uv_bin = detect_uv_cli()
    target_venv = venv_dir or DEFAULT_SEMGREP_VENV
    print(f"[run_tests] Auto-installing isolated Semgrep ({', '.join(sast_specs)}) via uv into {target_venv} ...")
    create = subprocess.run([uv_bin, "venv", "--python", sys.executable, str(target_venv)], cwd=ROOT, check=False)
    if create.returncode != 0:
        print(f"[run_tests] Warning: could not create isolated Semgrep uv venv (exit {create.returncode})")
        return None
    py_bin = target_venv / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    inst = subprocess.run(
        [uv_bin, "pip", "install", "--python", str(py_bin), *sast_specs],
        cwd=ROOT,
        check=False,
    )
    if inst.returncode != 0:
        print(f"[run_tests] Warning: isolated Semgrep uv pip install failed (exit {inst.returncode})")
        return None
    return detect_semgrep_cli()


def detect_host_security_clis() -> dict[str, str | None]:
    """Detect optional host security CLIs (Semgrep, Trivy, OWASP ZAP)."""
    zap = shutil.which("zaproxy") or shutil.which("zap.sh")
    if not zap and Path("/snap/bin/zaproxy").is_file():
        zap = "/snap/bin/zaproxy"
    return {
        "semgrep": detect_semgrep_cli(),
        "trivy": shutil.which("trivy"),
        "zaproxy": zap,
    }


def ensure_test_dependencies(*, auto_install: bool = True, include_core: bool = False) -> list[str]:
    """Check and (optionally) auto-install missing packages from tests/requirements.txt."""
    missing_dev = find_missing_packages(DEV_REQUIREMENTS)
    missing_core = find_missing_packages(CORE_REQUIREMENTS) if include_core else []

    if not missing_dev and not missing_core:
        return []

    if not auto_install:
        return [*missing_core, *missing_dev]

    req_args: list[str] = []
    if missing_core:
        print(f"[run_tests] Installing missing core packages: {', '.join(missing_core)}")
        req_args.extend(["-r", str(CORE_REQUIREMENTS)])
    if missing_dev:
        print(f"[run_tests] Auto-installing missing dev/QA packages: {', '.join(missing_dev)}")
        req_args.extend(["-r", str(DEV_REQUIREMENTS)])

    uv_bin = detect_uv_cli()
    cmd = [uv_bin, "pip", "install", "--python", sys.executable, *req_args]
    try:
        res = subprocess.run(cmd, cwd=ROOT, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "uv CLI not found on PATH. Install uv (https://docs.astral.sh/uv/getting-started/installation/) "
            f"or run with --no-install after installing manually: {' '.join(cmd)}"
        ) from exc
    if res.returncode != 0:
        raise RuntimeError(f"Auto-install via uv pip failed (exit {res.returncode}). Run manually: {' '.join(cmd)}")
    return find_missing_packages(DEV_REQUIREMENTS)


def build_pytest_command(
    mode: str,
    *,
    with_cov: bool = False,
    junit_xml: str | None = None,
    cov_xml: str | None = None,
    cov_fail_under: int | None = None,
    cov_config: str | None = None,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Construct the exact pytest command for the chosen suite mode."""
    targets = _SUITE_TARGETS.get(mode, _SUITE_TARGETS["unit"])
    cmd = [sys.executable, "-m", "pytest", *targets, "-v"]
    if junit_xml:
        Path(junit_xml).parent.mkdir(parents=True, exist_ok=True)
        cmd.append(f"--junitxml={junit_xml}")
    if with_cov or cov_xml:
        cmd.extend(
            [
                "--cov=core_agents",
                "--cov=api",
                "--cov=integrations",
                "--cov=a2a_servers",
                "--cov=mcp_servers",
                "--cov=workflows",
                "--cov=mock_erp",
                "--cov-report=term-missing",
            ]
        )
        cfg_path = cov_config or ("tests/.coveragerc" if (ROOT / "tests" / ".coveragerc").is_file() else None)
        if cfg_path:
            cmd.append(f"--cov-config={cfg_path}")
        if cov_xml:
            Path(cov_xml).parent.mkdir(parents=True, exist_ok=True)
            cmd.append(f"--cov-report=xml:{cov_xml}")
        if cov_fail_under is not None:
            cmd.append(f"--cov-fail-under={cov_fail_under}")
    if extra_args:
        cmd.extend(extra_args)
    return cmd


def main(argv: list[str] | None = None) -> int:
    """Parse CLI flags, bootstrap missing test/SAST dependencies, and run pytest.

    Supports suite selection flags (unit, integration, all, qa, security, load, observability),
    optional coverage/JUnit XML output, dependency inspection, and forwarding extra pytest args.
    Returns the subprocess exit code (0 on success).
    """
    parser = argparse.ArgumentParser(description="Auto-bootstrapping CI/CD & manual test runner for AI Invoice Auditor")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--unit", action="store_true", help="Run all offline unit/eval/QA/SAST/Load tests (default)")
    group.add_argument("--integration", action="store_true", help="Run integration & live E2E/DAST tests")
    group.add_argument("--all", action="store_true", help="Run unit, security, and integration suites")
    group.add_argument("--qa", action="store_true", help="Run ruff/black/mypy/pytest-cov/responses + agent/tool/LLM suites")
    group.add_argument("--security", action="store_true", help="Run Semgrep, Trivy, OWASP ZAP, Guardrails & Red-Team suites")
    group.add_argument("--load", action="store_true", help="Run Locust load & SLA verification suite")
    group.add_argument("--observability", action="store_true", help="Run Langfuse/Prometheus/Grafana observability suites")
    parser.add_argument("--cov", action="store_true", help="Include pytest-cov coverage report across all packages")
    parser.add_argument("--junit-xml", default=None, help="Write JUnit XML report for CI/CD PR/MR widgets")
    parser.add_argument("--cov-xml", default=None, help="Write Cobertura XML coverage report for CI/CD")
    parser.add_argument("--cov-fail-under", type=int, default=None, help="Minimum line/branch coverage threshold (%%)")
    parser.add_argument("--cov-config", default=None, help="Path to coverage config file (default: tests/.coveragerc)")
    parser.add_argument("--no-install", action="store_true", help="Do not auto-install missing packages (air-gapped CI)")
    parser.add_argument("--install-core", action="store_true", help="Also auto-install core_agents/requirements.txt if missing")
    parser.add_argument("--install-semgrep", action="store_true", help="Install isolated Semgrep from tests/requirements.txt and exit")
    parser.add_argument("--check-deps", action="store_true", help="Check installed vs missing dependencies and exit")
    args, extra = parser.parse_known_args(argv)

    if args.install_semgrep:
        bin_path = ensure_semgrep_cli(auto_install=True)
        return 0 if bin_path else 1

    mode = "unit"
    for candidate in ("integration", "all", "qa", "security", "load", "observability"):
        if getattr(args, candidate):
            mode = candidate
            break

    clis = detect_host_security_clis()
    if args.check_deps:
        missing_dev = find_missing_packages(DEV_REQUIREMENTS)
        print(f"Python:         {sys.executable}")
        print(f"Missing dev:    {missing_dev or 'none (all installed)'}")
        print(f"Semgrep CLI:    {clis['semgrep'] or 'not installed (auto-installed into isolated venv on run)'}")
        print(f"Trivy CLI:      {clis['trivy'] or 'not installed (optional on dev; install in CI)'}")
        print(f"OWASP ZAP CLI:  {clis['zaproxy'] or 'not installed (optional on dev; install in CI)'}")
        return 0 if not missing_dev else 1

    still_missing = ensure_test_dependencies(auto_install=not args.no_install, include_core=args.install_core)
    if still_missing:
        print(f"[run_tests] Note: skipped optional packages not installed: {', '.join(still_missing)}")

    semgrep_bin = clis["semgrep"]
    if not semgrep_bin and mode in ("unit", "all", "security"):
        semgrep_bin = ensure_semgrep_cli(auto_install=not args.no_install)

    print(
        f"[run_tests] Security CLIs -> semgrep={semgrep_bin or 'missing'} | "
        f"trivy={clis['trivy'] or 'missing'} | zaproxy={clis['zaproxy'] or 'missing'}"
    )

    # Keep LiteLLM offline cost mapping enabled and prepend isolated Semgrep venv to PATH if found.
    env = dict(os.environ)
    env.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    if semgrep_bin:
        semgrep_dir = str(Path(semgrep_bin).parent)
        if semgrep_dir not in env.get("PATH", "").split(os.pathsep):
            env["PATH"] = f"{semgrep_dir}{os.pathsep}{env.get('PATH', '')}"
    cmd = build_pytest_command(
        mode,
        with_cov=args.cov,
        junit_xml=args.junit_xml,
        cov_xml=args.cov_xml,
        cov_fail_under=args.cov_fail_under,
        cov_config=args.cov_config,
        extra_args=extra,
    )
    print(f"[run_tests] Executing: {' '.join(cmd)}")
    res = subprocess.run(cmd, cwd=ROOT, env=env, check=False)

    print(
        "[run_tests] Paired human-readable test logs are saved next to each test file under "
        "tests/unit/*.log, tests/security/*.log, and tests/integration/*.log"
    )
    return res.returncode


if __name__ == "__main__":
    raise SystemExit(main())
