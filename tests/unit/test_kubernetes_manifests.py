"""Static validation tests for the Kubernetes Helm chart (`helm/`), basic auto-scaling,
and automatic container self-healing / atomic Helm rollback.

Validates Helm chart structure, `helm lint` + `helm template` rendering, non-root
security hardening, pinned image tags, CoreDNS service parity, NodePort UI exposure,
basic `autoscaling/v2` HPAs, liveness/readiness/startup probes + RollingUpdate
(`maxUnavailable: 0`, `maxSurge: 1`) self-healing, and `scripts/k8s_deploy.sh`.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
HELM_DIR = REPO_ROOT / "helm"
TEMPLATES_DIR = HELM_DIR / "templates"
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "k8s_deploy.sh"


def _render_helm(*extra_args: str) -> list[dict[str, Any]]:
    """Render ``helm template`` with optional ``--set`` flags and return parsed YAML docs."""
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm CLI not installed in this environment")
    cmd = [helm, "template", "invoice-auditor", str(HELM_DIR), *extra_args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"helm template failed: {proc.stderr}"
    docs = [doc for doc in yaml.safe_load_all(proc.stdout) if doc is not None]
    assert docs, "Expected rendered YAML documents from helm template"
    return docs


def _find_doc(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    """Return the first manifest matching ``kind`` and ``metadata.name``, or fail."""
    for doc in docs:
        if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name:
            return doc
    raise AssertionError(f"Resource {kind}/{name} not found")


# ---------------------------------------------------------------------------
# 1. Chart Layout, Lint, Render & Zero Hardcoded Secrets
# ---------------------------------------------------------------------------


def test_helm_chart_layout_and_legacy_kustomize_removed() -> None:
    """Verify `helm/` chart layout exists and legacy `deploy/k8s/` directory is removed."""
    assert not (REPO_ROOT / "deploy" / "k8s").exists(), "Legacy deploy/k8s/ should be replaced by helm/"
    assert (HELM_DIR / "Chart.yaml").is_file()
    assert (HELM_DIR / "values.yaml").is_file()

    expected_templates = {"configmap.yaml", "deployment.yaml", "service.yaml", "hpa.yaml"}
    actual_templates = {p.name for p in TEMPLATES_DIR.glob("*.yaml")}
    assert expected_templates.issubset(actual_templates)

    chart = yaml.safe_load((HELM_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["apiVersion"] == "v2"
    assert chart["type"] == "application"
    assert chart["name"] == "invoice-auditor"


def test_no_hardcoded_secrets_or_privileged_settings_in_helm_chart() -> None:
    """Scan all Helm chart YAML files for real secrets, docker.sock, hostPath, and privileged flags."""
    secret_re = re.compile(r"(AKIA[0-9A-Z]{16}|sk-lf-[0-9a-f-]{10,}|pk-lf-[0-9a-f-]{10,}|ghp_[A-Za-z0-9]{20,})")
    for path in sorted(HELM_DIR.rglob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        assert not secret_re.search(text), f"Possible real secret detected in {path}"
        non_comment = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        assert "/var/run/docker.sock" not in non_comment, f"docker.sock must NEVER be mounted ({path})"
        assert "hostPath" not in non_comment, f"hostPath must not be used ({path})"
        assert "privileged: true" not in non_comment, f"privileged container forbidden ({path})"


def test_helm_lint_and_template_render_cleanly() -> None:
    """Run `helm lint` and `helm template` and verify rendered Kubernetes resource count."""
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm CLI not installed in this environment")
    lint = subprocess.run([helm, "lint", str(HELM_DIR)], capture_output=True, text=True, check=False)
    assert lint.returncode == 0, f"helm lint failed: {lint.stdout}\n{lint.stderr}"

    docs = _render_helm()
    assert len(docs) >= 16  # 1 ConfigMap + 6 Deployments + 6 Services + 3 HPAs


# ---------------------------------------------------------------------------
# 2. Non-Root Hardening, Pinned Images, Resources & Container Self-Healing
# ---------------------------------------------------------------------------


def test_all_helm_deployments_enforce_hardening_and_container_self_healing() -> None:
    """Verify all 6 Deployments have pinned images, non-root hardening, probes, and self-healing."""
    docs = _render_helm()
    deployments = [d for d in docs if d.get("kind") == "Deployment"]
    dep_names = {d["metadata"]["name"] for d in deployments}
    assert dep_names == {"postgres", "qdrant", "redis", "mock-erp", "agent", "streamlit-ui"}

    for dep in deployments:
        name = dep["metadata"]["name"]
        pod_spec = dep["spec"]["template"]["spec"]

        assert pod_spec.get("restartPolicy") == "Always", f"{name} must set restartPolicy: Always"
        assert pod_spec.get("automountServiceAccountToken") is False, f"{name} must disable SA token automount"
        pod_sc = pod_spec.get("securityContext", {})
        assert pod_sc.get("runAsNonRoot") is True
        assert pod_sc.get("seccompProfile", {}).get("type") == "RuntimeDefault"

        c = pod_spec["containers"][0]
        image = c["image"]
        assert ":" in image and not image.endswith(":latest"), f"{name} must pin image tag: {image}"

        sc = c.get("securityContext", {})
        assert sc.get("runAsNonRoot") is True
        assert sc.get("allowPrivilegeEscalation") is False
        assert sc.get("readOnlyRootFilesystem") is True
        assert "ALL" in sc.get("capabilities", {}).get("drop", [])

        res = c.get("resources", {})
        for section in ("requests", "limits"):
            assert res.get(section, {}).get("cpu"), f"{name} missing {section}.cpu"
            assert res.get(section, {}).get("memory"), f"{name} missing {section}.memory"

        # Every container has startup, readiness, and liveness probes for automatic failure detection
        assert "startupProbe" in c, f"{name} missing startupProbe"
        assert "readinessProbe" in c, f"{name} missing readinessProbe"
        assert "livenessProbe" in c, f"{name} missing livenessProbe"

    # Stateless application deployments use zero-downtime RollingUpdate for healthy replacement
    for stateless in ("agent", "mock-erp", "streamlit-ui"):
        dep = _find_doc(docs, "Deployment", stateless)
        strategy = dep["spec"]["strategy"]
        assert strategy["type"] == "RollingUpdate"
        assert strategy["rollingUpdate"]["maxUnavailable"] == 0
        assert strategy["rollingUpdate"]["maxSurge"] == 1
        assert dep["spec"]["minReadySeconds"] >= 5


# ---------------------------------------------------------------------------
# 3. Services, ConfigMap CoreDNS Parity & Image Override Parameterization
# ---------------------------------------------------------------------------


def test_services_configmap_and_image_overrides() -> None:
    """Verify ClusterIP/NodePort Services, ConfigMap CoreDNS URLs, and `--set` overrides."""
    docs = _render_helm(
        "--set",
        "images.agent.repository=ghcr.io/org/invoice-auditor/agent",
        "--set",
        "images.agent.tag=sha-1234567",
        "--set",
        "imagePullSecrets[0]=ghcr-registry-secret",
    )

    cm = _find_doc(docs, "ConfigMap", "invoice-auditor-config")["data"]
    assert cm["POSTGRES_HOST"] == "postgres"
    assert cm["QDRANT_URL"] == "http://qdrant:6333"
    assert cm["REDIS_URL"] == "redis://redis:6379/0"
    assert cm["ERP_BASE_URL"] == "http://mock-erp:8000"
    assert cm["AGENT_URL"] == "http://agent:8000"
    assert cm["STREAMLIT_URL"] == "http://streamlit-ui:8501"
    assert cm["LOG_COLLECTOR_ENABLED"] == "false"

    ui_svc = _find_doc(docs, "Service", "streamlit-ui")["spec"]
    assert ui_svc["type"] == "NodePort"
    assert ui_svc["ports"][0]["port"] == 8501
    assert ui_svc["ports"][0]["nodePort"] == 30501

    for internal in ("postgres", "qdrant", "redis", "mock-erp", "agent"):
        svc = _find_doc(docs, "Service", internal)["spec"]
        assert svc["type"] == "ClusterIP"

    agent_dep = _find_doc(docs, "Deployment", "agent")
    agent_spec = agent_dep["spec"]["template"]["spec"]
    assert agent_spec["containers"][0]["image"] == "ghcr.io/org/invoice-auditor/agent:sha-1234567"
    assert agent_spec["imagePullSecrets"] == [{"name": "ghcr-registry-secret"}]


def test_envfrom_configmap_overrides_secret_defaults() -> None:
    """Verify `configMapRef` follows `secretRef` in `envFrom` so K8s runtime config wins over `.env` defaults."""
    docs = _render_helm()
    for app_name in ("agent", "mock-erp", "streamlit-ui"):
        dep = _find_doc(docs, "Deployment", app_name)
        env_from = dep["spec"]["template"]["spec"]["containers"][0]["envFrom"]
        kinds = [next(iter(entry.keys())) for entry in env_from]
        assert kinds == [
            "secretRef",
            "configMapRef",
        ], f"{app_name} must list secretRef before configMapRef so ConfigMap overrides .env defaults"


# ---------------------------------------------------------------------------
# 4. Basic HorizontalPodAutoscaler (HPA) Scaling & Toggle
# ---------------------------------------------------------------------------


def test_basic_autoscaling_hpas_and_toggle() -> None:
    """Verify `autoscaling/v2` HPAs render for stateless services and obey `autoscaling.enabled`."""
    docs = _render_helm()
    expected = {
        "agent-hpa": ("agent", 1, 4, 70, 80),
        "mock-erp-hpa": ("mock-erp", 1, 4, 70, 80),
        "streamlit-ui-hpa": ("streamlit-ui", 1, 3, 70, 80),
    }
    for hpa_name, (target, min_r, max_r, cpu_pct, mem_pct) in expected.items():
        hpa = _find_doc(docs, "HorizontalPodAutoscaler", hpa_name)
        assert hpa["apiVersion"] == "autoscaling/v2"
        spec = hpa["spec"]
        assert spec["scaleTargetRef"]["name"] == target
        assert spec["minReplicas"] == min_r
        assert spec["maxReplicas"] == max_r
        metrics = {m["resource"]["name"]: m["resource"]["target"]["averageUtilization"] for m in spec["metrics"]}
        assert metrics == {"cpu": cpu_pct, "memory": mem_pct}

    disabled_docs = _render_helm("--set", "autoscaling.enabled=false")
    assert all(d.get("kind") != "HorizontalPodAutoscaler" for d in disabled_docs)


# ---------------------------------------------------------------------------
# 5. Helm Deployment Helper Script (`scripts/k8s_deploy.sh`)
# ---------------------------------------------------------------------------


def test_k8s_deploy_helper_script_syntax_and_atomic_helm_flags() -> None:
    """Verify `scripts/k8s_deploy.sh` passes `bash -n`, uses `--atomic`, and supports `--dry-run`."""
    assert DEPLOY_SCRIPT.is_file()
    proc = subprocess.run(["bash", "-n", str(DEPLOY_SCRIPT)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr

    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "helm upgrade --install" in text
    assert "--atomic" in text
    assert "--cleanup-on-fail" in text
    assert "helm history" in text

    if shutil.which("helm"):
        dry = subprocess.run(
            ["bash", str(DEPLOY_SCRIPT), "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert dry.returncode == 0, dry.stderr
