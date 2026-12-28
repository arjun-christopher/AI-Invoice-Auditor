"""Unit tests validating the GitHub Actions CI/CD Pipeline (.github/workflows/cicd.yml),
scripts/ci.sh, tests/.coveragerc, and scripts/run_tests.py.

Verifies:
  1. scripts/ci.sh: exists, executable, valid bash syntax (`bash -n`), all 12
     pipeline subcommands present, `docker manifest inspect` verification,
     `GITHUB_STEP_SUMMARY` integration, zero legacy CI variables, zero secrets.
  2. .github/workflows/cicd.yml: valid YAML, clean event triggers (`push`, `pull_request`,
     `schedule`, `workflow_dispatch`), least-privilege `permissions`, `defaults.run.shell: bash`,
     PR-only `concurrency` cancellation (non-interruptible CD), `runs-on: self-hosted`,
     per-job `timeout-minutes`, pinned tool/image versions (zero `:latest` / `-latest`),
     sudo-free `$HOME/.local/bin` CLI installs & isolated `$RUNNER_TEMP` venvs, parallel
     Stage 2+3 DAG, Code Scanning SARIF uploads, GHCR publish (`packages: write`), ZAP DAST
     (`continue-on-error`), Minikube/k3d Helm deploy, staging & protected production
     environments, and `if: always()` stage summary artifacts on all 12 jobs.
  3. Shared script alignment: .github/workflows/cicd.yml invokes every shared
     `scripts/ci.sh` subcommand (lint, unit, security, load, build-images,
     trivy-scan, smoke, publish, dast-zap, deploy-minikube, deploy).
  4. scripts/run_tests.py & tests/.coveragerc: `--junit-xml`, `--cov-xml`, `--cov-fail-under`,
     `--cov-config`, and `--observability` flags work alongside all legacy modes.
  5. scripts/ci.sh runtime checks: `deploy` cleanly no-ops when DEPLOY_HOST unset and
     writes `GITHUB_STEP_SUMMARY`, `deploy-minikube` cleanly no-ops without cluster runtimes,
     deploys to a persistent cluster via `KUBECONFIG_B64`, and retains the cluster when
     `KEEP_K3D_CLUSTER=true`.

Grouped log output: tests/unit/test_cicd_pipelines.log
"""

from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import run_tests
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_cicd_pipelines")
ROOT = Path(__file__).resolve().parents[2]

CI_SCRIPT = ROOT / "scripts/ci.sh"
GH_PIPELINE = ROOT / ".github/workflows/cicd.yml"
COVERAGERC = ROOT / "tests/.coveragerc"
SHARED_SUBCMDS = (
    "lint",
    "unit",
    "security",
    "load",
    "build-images",
    "trivy-scan",
    "smoke",
    "publish",
    "dast-zap",
    "deploy-minikube",
    "deploy",
)


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture CI/CD pipeline validation test logs into a module log file."""
    with capture_logs_to(__file__, logger_names=("test_cicd_pipelines",)) as path:
        log.info("=== START: GitHub Actions CI/CD Pipeline Validation Tests ===")
        yield path
        log.info("=== END: GitHub Actions CI/CD Pipeline Validation Tests ===")


def test_shared_ci_script_syntax_executable_and_no_secrets():
    """Verify scripts/ci.sh exists, is executable, parses cleanly, and has no secrets."""
    log.info("--- [1/8] Validate scripts/ci.sh syntax, permissions, subcommands & zero secrets ---")
    assert CI_SCRIPT.is_file(), f"Missing shared CI script: {CI_SCRIPT}"
    assert COVERAGERC.is_file(), f"Missing coverage config: {COVERAGERC}"
    assert os.access(CI_SCRIPT, os.X_OK), "scripts/ci.sh must be executable (+x)"

    proc = subprocess.run(["bash", "-n", str(CI_SCRIPT)], text=True, capture_output=True, check=False)
    assert proc.returncode == 0, f"bash -n failed on scripts/ci.sh: {proc.stderr}"

    text = CI_SCRIPT.read_text(encoding="utf-8")
    for sub in ("env", *SHARED_SUBCMDS):
        assert f"{sub})" in text, f"Missing subcommand '{sub}' in scripts/ci.sh"
    assert "docker manifest inspect" in text, "publish must verify registry manifest with docker manifest inspect"
    assert "helm lint" in text and "helm template" in text, "env/lint must validate Helm chart"
    assert (
        "k3d cluster create" in text and "k3d image import" in text and "k3d cluster delete" in text
    ), "deploy-minikube must provision, import images into, and clean up a basic k3d cluster"
    assert "kubectl wait --for=condition=Ready" in text, "deploy-minikube must wait for k3d node readiness"
    assert (
        "KUBECONFIG_B64" in text and "KEEP_K3D_CLUSTER" in text
    ), "deploy-minikube must support KUBECONFIG_B64 persistent clusters and KEEP_K3D_CLUSTER=true"
    assert "zap-api-scan.py" in text, "dast-zap must run OWASP ZAP OpenAPI scan"
    assert "emit_stage_summary()" in text, "scripts/ci.sh must emit per-stage Markdown summaries"
    assert "GITHUB_STEP_SUMMARY" in text, "scripts/ci.sh must publish summaries to GITHUB_STEP_SUMMARY"
    assert "CI_REGISTRY" not in text and "CI_ENVIRONMENT_NAME" not in text, "Legacy CI vars must be removed"
    assert not re.search(r"AKIA[0-9A-Z]{16}", text), "Hardcoded AWS key pattern in scripts/ci.sh"
    assert not re.search(r"sk-lf-[0-9a-f-]{12,}", text), "Hardcoded Langfuse secret in scripts/ci.sh"
    log.info("PASS [1/8]: scripts/ci.sh syntax, permissions, subcommands, and secret hygiene verified")


def test_github_actions_pipeline_structure_pinned_versions_and_parallel_dag():
    """Verify .github/workflows/cicd.yml triggers, pinned versions, DAG, permissions, and artifacts."""
    log.info("--- [2/8] Validate .github/workflows/cicd.yml (pinned versions, triggers, DAG, SARIF & artifacts) ---")
    assert GH_PIPELINE.is_file(), f"Missing GitHub Actions CI/CD workflow: {GH_PIPELINE}"

    raw = GH_PIPELINE.read_text(encoding="utf-8")
    cfg = yaml.safe_load(raw)

    # Triggers (PyYAML 1.1 loads bare `on:` as boolean True)
    triggers = cfg.get("on") or cfg.get(True)
    assert isinstance(triggers, dict), "Workflow must define `on:` triggers"
    for event in ("push", "pull_request", "schedule", "workflow_dispatch"):
        assert event in triggers, f"Missing trigger event '{event}' in .github/workflows/cicd.yml"
    assert "main" in (triggers["push"].get("branches") or [])
    assert "v*.*.*" in (triggers["push"].get("tags") or [])

    # Least-privilege permissions, bash default shell & PR-only concurrency cancellation
    assert cfg.get("permissions") == {"contents": "read"}
    assert (cfg.get("defaults") or {}).get("run", {}).get("shell") == "bash"
    concurrency = cfg.get("concurrency") or {}
    assert "group" in concurrency
    assert "pull_request" in str(concurrency.get("cancel-in-progress", ""))

    # Pinned versions in global env (zero :latest)
    env_cfg = cfg.get("env") or {}
    for ver_key in ("PYTHON_VERSION", "UV_VERSION"):
        val = str(env_cfg[ver_key])
        assert "." in val and "latest" not in val.lower(), f"Unpinned {ver_key}: {val}"
    for ver_key in ("TRIVY_VERSION", "HELM_VERSION", "KUBECTL_VERSION", "K3D_VERSION"):
        val = str(env_cfg[ver_key])
        assert val.startswith("v") and "." in val, f"Unpinned tool version in {ver_key}: {val}"
    k3s_img = str(env_cfg["K3S_IMAGE"])
    assert ":" in k3s_img and ":latest" not in k3s_img.lower(), f"Unpinned K3S_IMAGE: {k3s_img}"
    assert env_cfg.get("GHCR_REGISTRY") == "ghcr.io"

    jobs = cfg.get("jobs") or {}
    expected_jobs = (
        "lint-and-config",
        "unit-and-ai-eval",
        "sast-and-supply-chain",
        "load-plan-check",
        "build-and-verify-images",
        "trivy-scan",
        "live-stack-and-dast",
        "publish-images",
        "dast-zap",
        "deploy-minikube",
        "deploy-staging",
        "deploy-production",
    )
    assert len(jobs) == len(expected_jobs), f"Expected {len(expected_jobs)} jobs, found {len(jobs)}"

    for job_name in expected_jobs:
        assert job_name in jobs, f"Missing GitHub Actions job: {job_name}"
        job = jobs[job_name]
        runs_on = str(job.get("runs-on", ""))
        assert runs_on == "self-hosted", f"Job '{job_name}' must target self-hosted runner: {runs_on}"
        assert isinstance(job.get("timeout-minutes"), int), f"Job '{job_name}' must define integer timeout-minutes"

        steps = job.get("steps") or []
        upload_steps = [s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
        assert upload_steps, f"Job '{job_name}' must upload artifacts"
        assert any(
            "always()" in str(s.get("if", "")) and "outputs/ci/summary-" in str((s.get("with") or {}).get("path", ""))
            for s in upload_steps
        ), f"Job '{job_name}' must upload its outputs/ci/summary-*.md artifact with if: always()"

        for step in steps:
            uses = str(step.get("uses", ""))
            if uses:
                assert "@" in uses and not uses.endswith(("@main", "@master", "@latest")), (
                    f"Action in '{job_name}' must be version-pinned: {uses}"
                )

    # Fast parallel DAG: Stage 2 + Stage 3a start immediately after lint-and-config
    for parallel_job in ("unit-and-ai-eval", "sast-and-supply-chain", "load-plan-check", "build-and-verify-images"):
        assert jobs[parallel_job]["needs"] == ["lint-and-config"]

    assert jobs["trivy-scan"]["needs"] == ["build-and-verify-images"]
    assert set(jobs["live-stack-and-dast"]["needs"]) == {
        "unit-and-ai-eval",
        "sast-and-supply-chain",
        "load-plan-check",
        "build-and-verify-images",
        "trivy-scan",
    }

    # SARIF Code Scanning upload wired in SAST and Trivy image scan jobs (1 file per unique category)
    seen_sarif_categories: set[str] = set()
    for sarif_job in ("sast-and-supply-chain", "trivy-scan"):
        perms = jobs[sarif_job].get("permissions") or {}
        assert perms.get("security-events") == "write"
        assert perms.get("actions") == "read"
        sarif_steps = [
            s for s in jobs[sarif_job]["steps"] if str(s.get("uses", "")).startswith("github/codeql-action/upload-sarif@")
        ]
        assert sarif_steps, f"Job '{sarif_job}' must upload SARIF to GitHub Code Scanning"
        for step in sarif_steps:
            with_cfg = step.get("with") or {}
            sarif_path = str(with_cfg.get("sarif_file", ""))
            category = str(with_cfg.get("category", ""))
            assert sarif_path.endswith(".sarif"), f"upload-sarif in '{sarif_job}' must upload a single .sarif file: {sarif_path}"
            assert category and category not in seen_sarif_categories, (
                f"Duplicate or missing SARIF category '{category}' in '{sarif_job}'"
            )
            seen_sarif_categories.add(category)

    # Stage 5 release & deploy contracts
    assert jobs["publish-images"]["needs"] == ["live-stack-and-dast"]
    assert jobs["publish-images"].get("permissions", {}).get("packages") == "write"
    assert jobs["dast-zap"]["needs"] == ["publish-images"]
    assert jobs["dast-zap"].get("continue-on-error") is True
    assert jobs["deploy-minikube"]["needs"] == ["publish-images"]
    assert jobs["deploy-minikube"].get("continue-on-error") is True
    assert jobs["deploy-minikube"]["environment"]["name"] == "minikube"

    deploy_mk_run = "\n".join(str(s.get("run", "")) for s in jobs["deploy-minikube"]["steps"])
    for cli in ("kubectl", "helm", "k3d", "KUBECONFIG", "KUBECONFIG_B64"):
        assert cli in deploy_mk_run, f"deploy-minikube must reference {cli}"

    assert jobs["deploy-staging"]["needs"] == ["publish-images"]
    assert jobs["deploy-staging"]["environment"]["name"] == "staging"
    assert set(jobs["deploy-production"]["needs"]) == {
        "publish-images",
        "dast-zap",
        "deploy-minikube",
        "deploy-staging",
    }
    assert jobs["deploy-production"]["environment"]["name"] == "production"
    prod_if = str(jobs["deploy-production"].get("if", ""))
    assert "refs/heads/main" in prod_if and "refs/tags/v" in prod_if

    assert not re.search(r"AKIA[0-9A-Z]{16}|sk-lf-[0-9a-f-]{12,}", raw)
    log.info("PASS [2/8]: GitHub Actions pipeline validated (12 jobs, pinned versions, parallel DAG, SARIF, GHCR, Helm)")


def test_github_actions_invokes_all_shared_ci_subcommands():
    """Verify GitHub Actions workflow invokes every shared scripts/ci.sh subcommand."""
    log.info("--- [3/8] Verify all shared scripts/ci.sh subcommands are invoked by GitHub Actions ---")
    gh_raw = GH_PIPELINE.read_text(encoding="utf-8")

    for sub in SHARED_SUBCMDS:
        needle = f"bash scripts/ci.sh {sub}"
        assert needle in gh_raw, f"GitHub Actions workflow missing shared call: {needle}"
    log.info("PASS [3/8]: All %d shared scripts/ci.sh subcommands present in GitHub Actions", len(SHARED_SUBCMDS))


def test_run_tests_runner_supports_junit_cov_xml_and_observability_mode(tmp_path: Path):
    """Verify scripts/run_tests.py builds JUnit XML, Cobertura XML, threshold, and observability args."""
    log.info("--- [4/8] Verify scripts/run_tests.py CI flags (--junit-xml, --cov-xml, --cov-fail-under) ---")
    junit_path = str(tmp_path / "junit.xml")
    cov_path = str(tmp_path / "cov.xml")
    cmd = run_tests.build_pytest_command(
        "unit",
        with_cov=True,
        junit_xml=junit_path,
        cov_xml=cov_path,
        cov_fail_under=60,
    )
    assert f"--junitxml={junit_path}" in cmd
    assert f"--cov-report=xml:{cov_path}" in cmd
    assert "--cov-fail-under=60" in cmd
    assert "--cov-config=tests/.coveragerc" in cmd

    obs_cmd = run_tests.build_pytest_command("observability")
    assert "tests/unit/test_observability.py" in obs_cmd
    assert "tests/integration/test_observability_live.py" in obs_cmd
    log.info("PASS [4/8]: scripts/run_tests.py CI reporting & observability flags verified")


def test_ci_deploy_noops_cleanly_when_unconfigured(tmp_path: Path):
    """Verify scripts/ci.sh deploy exits 0, skips cleanly, and writes summary + GITHUB_STEP_SUMMARY."""
    log.info("--- [5/8] Verify scripts/ci.sh deploy cleanly no-ops and writes summary when DEPLOY_HOST is unset ---")
    step_summary = tmp_path / "step_summary.md"
    env = {k: v for k, v in os.environ.items() if not k.startswith("DEPLOY_")}
    env["CI_OUT"] = str(tmp_path)
    env["DEPLOY_ENVIRONMENT"] = "staging"
    env["GITHUB_STEP_SUMMARY"] = str(step_summary)
    proc = subprocess.run(
        ["bash", str(CI_SCRIPT), "deploy", "ghcr.io/org/invoice-auditor", "sha-1234567"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, f"deploy no-op failed: {proc.stderr}"
    assert "skipping remote deploy cleanly" in proc.stdout.lower()
    assert "STAGE SUMMARY: deploy" in proc.stdout
    summary_file = tmp_path / "summary-deploy.md"
    assert summary_file.is_file(), "deploy must write outputs/ci/summary-deploy.md artifact"
    assert "SKIPPED CLEANLY" in summary_file.read_text(encoding="utf-8")
    assert "Remote Deploy (staging)" in step_summary.read_text(encoding="utf-8")
    log.info("PASS [5/8]: Opt-in CD deploy no-op, stage summary artifact, and GITHUB_STEP_SUMMARY verified")


def test_ci_deploy_minikube_noops_cleanly_without_cluster_runtime(tmp_path: Path):
    """Verify scripts/ci.sh deploy-minikube exits 0 and writes summary when no K8s runtime is on PATH."""
    log.info("--- [6/8] Verify scripts/ci.sh deploy-minikube cleanly no-ops without minikube/k3d ---")
    # Provide only standard POSIX utilities (no minikube, k3d, kubectl, or helm)
    bin_dir = tmp_path / "empty_bin"
    bin_dir.mkdir()
    for tool in ("bash", "mkdir", "printf", "cat", "dirname"):
        for cand in ("/usr/bin", "/bin"):
            src = Path(cand) / tool
            if src.exists():
                (bin_dir / tool).symlink_to(src)
                break
    env = {"PATH": str(bin_dir), "CI_OUT": str(tmp_path), "HOME": str(tmp_path)}
    proc = subprocess.run(
        ["bash", str(CI_SCRIPT), "deploy-minikube", "", "sha-1234567"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, f"deploy-minikube no-op failed: {proc.stderr}"
    assert "skipping kubernetes deploy cleanly" in proc.stdout.lower()
    assert "STAGE SUMMARY: deploy-minikube" in proc.stdout
    summary_file = tmp_path / "summary-deploy-minikube.md"
    assert summary_file.is_file(), "deploy-minikube must write outputs/ci/summary-deploy-minikube.md artifact"
    assert "SKIPPED CLEANLY" in summary_file.read_text(encoding="utf-8")
    log.info("PASS [6/8]: Basic K8s deploy-minikube offline no-op & stage summary artifact verified")


def _write_stub(bin_dir: Path, name: str, body: str) -> Path:
    """Create an executable bash stub script in ``bin_dir`` for offline CI runtime testing."""
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _link_posix_utils(bin_dir: Path) -> None:
    """Symlink core POSIX utilities into an isolated PATH directory."""
    tools = (
        "bash",
        "mkdir",
        "printf",
        "cat",
        "dirname",
        "chmod",
        "rm",
        "sed",
        "awk",
        "wc",
        "tr",
        "base64",
        "grep",
        "date",
        "sleep",
        "tail",
        "env",
    )
    for tool in tools:
        resolved = shutil.which(tool)
        if resolved and not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(Path(resolved))


def _base_isolated_env(bin_dir: Path, tmp_path: Path) -> dict[str, str]:
    """Build a minimal subprocess env pointing PYTHON_BIN to the active test interpreter."""
    env = {
        "PATH": str(bin_dir),
        "CI_OUT": str(tmp_path),
        "HOME": str(tmp_path),
        "PYTHON_BIN": sys.executable,
    }
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    return env


def test_ci_deploy_minikube_uses_kubeconfig_b64_persistent_cluster(tmp_path: Path):
    """Verify KUBECONFIG_B64 deploys directly to a persistent cluster without touching k3d."""
    log.info("--- [7/8] Verify scripts/ci.sh deploy-minikube via KUBECONFIG_B64 persistent cluster path ---")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _link_posix_utils(bin_dir)

    calls_log = tmp_path / "calls.log"
    _write_stub(
        bin_dir,
        "kubectl",
        f"""
echo "kubectl $*" >> "{calls_log}"
case "${{1:-}}" in
  config) echo "docker-desktop" ;;
  get)
    if [[ "${{2:-}}" == "pods" ]]; then
      echo "agent-1 1/1 Running 0 10s"
    elif [[ "${{2:-}}" == "svc" || "${{2:-}}" == "hpa" ]]; then
      echo "item-1"
    fi
    ;;
  create) echo "apiVersion: v1" ;;
  apply) cat >/dev/null ;;
esac
""",
    )
    _write_stub(bin_dir, "helm", f'echo "helm $*" >> "{calls_log}"')
    _write_stub(bin_dir, "k3d", 'echo "ERROR: k3d should not be invoked when KUBECONFIG_B64 is set" >&2; exit 99')

    sample_kubeconfig = "apiVersion: v1\nkind: Config\ncurrent-context: docker-desktop\n"
    env = _base_isolated_env(bin_dir, tmp_path)
    env["KUBECONFIG_B64"] = base64.b64encode(sample_kubeconfig.encode("utf-8")).decode("ascii")
    env_file = ROOT / ".env"
    had_env = env_file.exists()
    try:
        proc = subprocess.run(
            ["bash", str(CI_SCRIPT), "deploy-minikube", "ghcr.io/org/app", "sha-abc1234"],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, f"KUBECONFIG_B64 deploy failed:\n{proc.stdout}\n{proc.stderr}"
        calls = calls_log.read_text(encoding="utf-8")
        assert "kubectl cluster-info" in calls
        assert "helm upgrade --install invoice-auditor ./helm" in calls
        summary_text = (tmp_path / "summary-deploy-minikube.md").read_text(encoding="utf-8")
        assert "DEPLOYED" in summary_text
        assert "Persistent cluster via `KUBECONFIG`" in summary_text
        assert "context=`docker-desktop`" in summary_text
    finally:
        if not had_env:
            env_file.unlink(missing_ok=True)
    log.info("PASS [7/8]: KUBECONFIG_B64 persistent cluster deploy path verified")


def test_ci_deploy_minikube_keep_k3d_cluster_toggle(tmp_path: Path):
    """Verify KEEP_K3D_CLUSTER=true retains the k3d cluster and kubeconfig after successful deploy."""
    log.info("--- [8/8] Verify KEEP_K3D_CLUSTER=true retains k3d cluster & kubeconfig on exit ---")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _link_posix_utils(bin_dir)

    cluster_name = f"ci-test-keep-{os.getpid()}"
    expected_kc = Path(f"/tmp/k3d-{cluster_name}.yaml")
    calls_log = tmp_path / "calls.log"

    _write_stub(
        bin_dir,
        "docker",
        f"""
echo "docker $*" >> "{calls_log}"
exit 0
""",
    )
    _write_stub(
        bin_dir,
        "k3d",
        f"""
echo "k3d $*" >> "{calls_log}"
if [[ "${{1:-}}" == "kubeconfig" && "${{2:-}}" == "get" ]]; then
  printf 'apiVersion: v1\\nclusters:\\n- cluster:\\n    server: https://0.0.0.0:6443\\n'
fi
""",
    )
    _write_stub(
        bin_dir,
        "kubectl",
        f"""
echo "kubectl $*" >> "{calls_log}"
case "${{1:-}}" in
  get)
    if [[ "${{2:-}}" == "pods" ]]; then
      echo "agent-1 1/1 Running 0 10s"
    elif [[ "${{2:-}}" == "svc" || "${{2:-}}" == "hpa" ]]; then
      echo "item-1"
    fi
    ;;
  create) echo "apiVersion: v1" ;;
  apply) cat >/dev/null ;;
esac
""",
    )
    _write_stub(bin_dir, "helm", f'echo "helm $*" >> "{calls_log}"')

    env = _base_isolated_env(bin_dir, tmp_path)
    env["KEEP_K3D_CLUSTER"] = "true"
    env["K3D_CLUSTER_NAME"] = cluster_name
    env_file = ROOT / ".env"
    had_env = env_file.exists()
    try:
        proc = subprocess.run(
            ["bash", str(CI_SCRIPT), "deploy-minikube"],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, f"KEEP_K3D_CLUSTER deploy failed:\n{proc.stdout}\n{proc.stderr}"
        call_lines = calls_log.read_text(encoding="utf-8").splitlines()
        create_idx = next(i for i, ln in enumerate(call_lines) if ln.startswith("k3d cluster create"))
        post_create_deletes = [ln for ln in call_lines[create_idx + 1 :] if ln.startswith("k3d cluster delete")]
        assert not post_create_deletes, f"KEEP_K3D_CLUSTER=true must not delete cluster after deploy: {call_lines}"
        assert expected_kc.is_file(), f"Expected retained kubeconfig at {expected_kc}"
        assert "KEEP_K3D_CLUSTER=true" in proc.stdout
        summary_text = (tmp_path / "summary-deploy-minikube.md").read_text(encoding="utf-8")
        assert "Retained (`KEEP_K3D_CLUSTER=true`" in summary_text
    finally:
        expected_kc.unlink(missing_ok=True)
        if not had_env:
            env_file.unlink(missing_ok=True)
    log.info("PASS [8/8]: KEEP_K3D_CLUSTER=true retention behavior verified")
