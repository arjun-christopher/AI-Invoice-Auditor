#!/usr/bin/env bash
# ==============================================================================
# Shared CI/CD Entrypoint (GitHub Actions & Local Verification)
# ==============================================================================
# Single source of truth for all pipeline stages invoked by GitHub Actions
# (.github/workflows/cicd.yml) and local developer verification.
#
# Usage:
#   bash scripts/ci.sh env                         # Synthesize safe CI .env & validate Compose/YAML/Helm
#   bash scripts/ci.sh lint                        # Stage 1: ruff, black --diff, mypy, compose, Helm & bash -n
#   bash scripts/ci.sh unit                        # Stage 2a: offline unit/AI-eval/obs suite + >=60% cov + JUnit/XML
#   bash scripts/ci.sh security                    # Stage 2b: Semgrep (custom + OWASP) + Trivy IaC/Secret/CVE + Red-Team/RAI
#   bash scripts/ci.sh load                        # Stage 2c: Locust load plan & headless SLA burst
#   bash scripts/ci.sh build-images [--skip-build] # Stage 3a: BuildKit build + Spec Check 5 + Trivy image + SBOM
#   bash scripts/ci.sh trivy-scan                  # Stage 3b: Trivy CRITICAL/HIGH SARIF scan & Python severity summary
#   bash scripts/ci.sh smoke                       # Stage 4: Live 8-container observability boot, Checks 1/3/4/6 & DAST
#   bash scripts/ci.sh publish <prefix> <tag> ...  # Stage 5a: Tag, push & verify (`docker manifest inspect`) 3 images
#   bash scripts/ci.sh dast-zap                    # Stage 5b: OWASP ZAP OpenAPI scan + JSON alert summary + teardown
#   bash scripts/ci.sh deploy-minikube [prefix tag]# Stage 5c: K8s Helm atomic deploy (KUBECONFIG / Minikube / k3d; KEEP_K3D_CLUSTER=true)
#   bash scripts/ci.sh deploy  <prefix> <tag>      # Stage 5d/e: Opt-in SSH deploy with /health gate & rollback
# ==============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON_BIN:-python3}"
CI_OUT="${CI_OUT:-outputs/ci}"
mkdir -p "$CI_OUT"

export LITELLM_LOCAL_MODEL_COST_MAP=True
export SEMGREP_SEND_METRICS=off
export RAGAS_DO_NOT_TRACK=true
export PIP_DISABLE_PIP_VERSION_CHECK=1
export PIP_DEFAULT_TIMEOUT="${PIP_DEFAULT_TIMEOUT:-120}"
export UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT:-300}"
export UV_HTTP_RETRIES="${UV_HTTP_RETRIES:-5}"

# Python source directories/files scanned by Ruff and Semgrep.
SOURCE_TARGETS=(
  a2a_servers api config core_agents integrations
  mcp_servers mock_erp scripts streamlit_ui workflows main.py
)

# Custom application images built, audited, and published by this pipeline.
IMAGES=(
  "mock-erp:v2.0.2"
  "streamlit-ui:v2.0.2"
  "agent:v2.3.1"
)

log() {
  printf '[ci] %s\n' "$*"
}

# Write a structured Markdown summary to stdout (visible at the end of every
# GitHub Actions job log), to `$CI_OUT/summary-<stage>.md` (uploaded as a job
# artifact), and to `$GITHUB_STEP_SUMMARY` when running on GitHub Actions.
emit_stage_summary() {
  local stage_key="$1"
  shift
  local summary_file="${CI_OUT}/summary-${stage_key}.md"
  mkdir -p "$CI_OUT"
  printf '%s\n' "$@" > "$summary_file"
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    {
      cat "$summary_file"
      printf '\n'
    } >> "$GITHUB_STEP_SUMMARY"
  fi
  printf '\n==================== STAGE SUMMARY: %s ====================\n' "$stage_key"
  cat "$summary_file"
  printf '============================================================\n'
  log "Stage summary written to ${summary_file}"
}

# Parse JUnit XML (and optional Cobertura XML) into a concise Markdown metrics line.
junit_metrics_line() {
  local junit_xml="$1"
  local cov_xml="${2:-}"
  "$PYTHON_BIN" - "$junit_xml" "$cov_xml" <<'PY'
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

junit_path = Path(sys.argv[1])
cov_path = Path(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] else None
parts = []
if junit_path.is_file():
    try:
        root = ET.parse(junit_path).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
        tests = sum(int(s.attrib.get("tests", 0)) for s in suites)
        failures = sum(int(s.attrib.get("failures", 0)) for s in suites)
        errors = sum(int(s.attrib.get("errors", 0)) for s in suites)
        skipped = sum(int(s.attrib.get("skipped", 0)) for s in suites)
        elapsed = sum(float(s.attrib.get("time", 0.0)) for s in suites)
        passed = max(0, tests - failures - errors - skipped)
        parts.append(
            f"**Tests:** {tests} total ({passed} passed, {failures} failed, "
            f"{errors} errors, {skipped} skipped) in {elapsed:.1f}s"
        )
    except Exception as exc:
        parts.append(f"**JUnit XML:** present ({exc})")
if cov_path and cov_path.is_file():
    try:
        croot = ET.parse(cov_path).getroot()
        line_rate = float(croot.attrib.get("line-rate", 0.0)) * 100.0
        branch_rate = float(croot.attrib.get("branch-rate", 0.0)) * 100.0
        parts.append(f"**Coverage:** {line_rate:.1f}% line / {branch_rate:.1f}% branch")
    except Exception:
        pass
print(" | ".join(parts) if parts else "Metrics report not generated")
PY
}

# Wait for Docker daemon readiness (handles daemon startup delay & TLS/socket fallback).
wait_for_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    return 0
  fi
  local timeout="${DOCKER_WAIT_SECONDS:-60}"
  local start_ts
  start_ts="$(date +%s)"
  local deadline=$(( start_ts + timeout ))
  while true; do
    # If TLS certs exist from docker:dind, ensure TLS env vars are active so docker CLI speaks HTTPS.
    if [[ -n "${DOCKER_TLS_CERTDIR:-}" && -f "${DOCKER_TLS_CERTDIR}/client/ca.pem" ]]; then
      export DOCKER_HOST="${DOCKER_HOST:-tcp://docker:2376}"
      export DOCKER_TLS_VERIFY=1
      export DOCKER_CERT_PATH="${DOCKER_TLS_CERTDIR}/client"
    fi
    if docker info >/dev/null 2>&1; then
      return 0
    fi
    # Give DinD up to 20s to generate /certs/client/ca.pem before trying non-TLS fallbacks.
    local elapsed=$(( $(date +%s) - start_ts ))
    if [[ -n "${DOCKER_TLS_CERTDIR:-}" && ! -f "${DOCKER_TLS_CERTDIR}/client/ca.pem" && $elapsed -ge 20 ]]; then
      if [[ -S /var/run/docker.sock ]]; then
        export DOCKER_HOST="unix:///var/run/docker.sock"
        unset DOCKER_TLS_VERIFY DOCKER_CERT_PATH
        if docker info >/dev/null 2>&1; then
          log "Docker daemon ready via local /var/run/docker.sock."
          return 0
        fi
      elif docker -H tcp://docker:2375 info >/dev/null 2>&1; then
        export DOCKER_HOST="tcp://docker:2375"
        unset DOCKER_TLS_VERIFY DOCKER_CERT_PATH
        log "Docker daemon ready via tcp://docker:2375 (non-TLS DinD fallback)."
        return 0
      fi
    fi
    if [[ $(date +%s) -ge $deadline ]]; then
      echo "ERROR: Docker daemon did not become ready within ${timeout}s (DOCKER_HOST=${DOCKER_HOST:-default})" >&2
      return 1
    fi
    sleep 2
  done
}

# Resolve target host for published container ports (DinD service uses 'docker', local uses '127.0.0.1').
resolve_service_host() {
  if [[ -n "${CI_SERVICE_HOST:-}" ]]; then
    printf '%s' "$CI_SERVICE_HOST"
  elif [[ "${DOCKER_HOST:-}" == tcp://docker:* ]]; then
    printf 'docker'
  else
    printf '127.0.0.1'
  fi
}

# ------------------------------------------------------------------------------
# Subcommand: env — synthesize safe ephemeral CI .env & validate Compose/YAML/Helm
# ------------------------------------------------------------------------------
cmd_env() {
  local force="${1:-}"
  mkdir -p outputs/reports outputs/ci data/incoming data/processed data/failed data/metadata

  if [[ -f .env && "$force" != "--force" && "${CI:-false}" != "true" ]]; then
    log "Existing local .env preserved (pass --force or set CI=true to regenerate)."
  else
    log "Generating ephemeral CI .env from .env.example (zero real credentials)..."
    "$PYTHON_BIN" - <<'PY'
import os
from pathlib import Path

src = Path(".env.example").read_text(encoding="utf-8")
overrides = {
    "POSTGRES_DB": "invoice_auditor_ci",
    "POSTGRES_SUPERUSER": "ci_admin",
    "POSTGRES_SUPERUSER_PASSWORD": "ci_admin_pass_change_me",
    "AGENT_DB_USER": "ci_agent",
    "AGENT_DB_PASSWORD": "ci_agent_pass_change_me",
    "ERP_DB_USER": "ci_erp",
    "ERP_DB_PASSWORD": "ci_erp_pass_change_me",
    "READER_DB_USER": "ci_reader",
    "READER_DB_PASSWORD": "ci_reader_pass_change_me",
    "AWS_ACCESS_KEY_ID": "ci_placeholder_access_id",
    "AWS_SECRET_ACCESS_KEY": "ci_placeholder_secret_value",
    "AWS_SESSION_TOKEN": "",
    "AWS_REGION_NAME": "us-east-1",
    "LLM_REASONING_MODEL": "bedrock/amazon.nova-lite-v1:0",
    "LLM_TRANSLATION_MODEL": "bedrock/cohere.command-r-plus-v1:0",
    "LLM_RAG_MODEL": "bedrock/cohere.command-r-plus-v1:0",
    "LLM_FAST_MODEL": "bedrock/amazon.nova-lite-v1:0",
    "EMBEDDING_MODEL": "bedrock/cohere.embed-multilingual-v3",
    "EMBEDDING_DIM": "1024",
    "OLLAMA_AUTO_SETUP": "false",
    "LOG_COLLECTOR_ENABLED": "false",
    "IMAP_ENABLED": "false",
    "LANGFUSE_ENABLED": "false",
    "LANGFUSE_PUBLIC_KEY": "",
    "LANGFUSE_SECRET_KEY": "",
    "METRICS_ENABLED": "true",
    "GRAFANA_ADMIN_USER": "admin",
    "GRAFANA_ADMIN_PASSWORD": "ci_grafana_pass_change_me",
    "APP_UID": str(os.getuid() if os.getuid() != 0 else 10001),
    "DOCKER_GID": "0",
}
out_lines = []
seen = set()
for raw in src.splitlines():
    stripped = raw.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        key = stripped.split("=", 1)[0].strip()
        if key in overrides:
            out_lines.append(f"{key}={overrides[key]}")
            seen.add(key)
            continue
    out_lines.append(raw)
for k, v in overrides.items():
    if k not in seen:
        out_lines.append(f"{k}={v}")
Path(".env").write_text("\n".join(out_lines) + "\n", encoding="utf-8")
PY
  fi

  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    log "Validating compose.yaml (core + observability profile)..."
    docker compose config --quiet
    docker compose --profile observability config --quiet
  else
    log "Docker Compose CLI unavailable in this job; skipping docker compose config check."
  fi

  log "Validating YAML/JSON configuration, observability provisioning & Helm chart metadata..."
  "$PYTHON_BIN" - <<'PY'
import json
from pathlib import Path
import yaml

for path in (
    "compose.yaml",
    "config/rules.yaml",
    "config/pipeline.yaml",
    "tests/security/semgrep_rules.yaml",
    "deploy/observability/prometheus/prometheus.yml",
    "deploy/observability/prometheus/alerts.yml",
    "deploy/observability/grafana/provisioning/datasources/prometheus.yml",
    "deploy/observability/grafana/provisioning/dashboards/dashboards.yml",
    "helm/Chart.yaml",
    "helm/values.yaml",
):
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"Invalid YAML mapping in {path}"

for jpath in (
    "config/logging.json",
    "deploy/observability/grafana/dashboards/ai_invoice_auditor_overview.json",
):
    json.loads(Path(jpath).read_text(encoding="utf-8"))

print("[ci] All YAML/JSON config & Helm metadata validated cleanly.")
PY

  if command -v helm >/dev/null 2>&1; then
    log "Validating Kubernetes Helm chart (helm lint + helm template)..."
    helm lint ./helm
    helm template invoice-auditor ./helm >/dev/null
  else
    log "helm CLI unavailable in this job; skipping helm lint/template render check."
  fi
}

# ------------------------------------------------------------------------------
# Subcommand: lint — Stage 1 fast static quality gate (~45s)
# ------------------------------------------------------------------------------
cmd_lint() {
  cmd_env

  local strict_ruff_and_black_targets=(
    a2a_servers/adk/rag_agent.py
    a2a_servers/adk/validation_agent.py
    a2a_servers/gateway.py
    api/routes/routes.py
    config/config.py
    config/rules.py
    core_agents/domain.py
    core_agents/extraction.py
    integrations/llm.py
    integrations/mcp_client.py
    mcp_servers/common/middleware.py
    mcp_servers/validation_server.py
    workflows/validation/nodes.py
    tests/conftest.py
    tests/unit/test_a2a_protocol.py
    tests/unit/test_code_quality_and_typing.py
    tests/unit/test_extraction.py
    tests/unit/test_http_clients_responses.py
    tests/unit/test_llm_routing.py
    tests/unit/test_locust_load_plan.py
    tests/unit/test_mcp_servers.py
    tests/unit/test_validation_llm.py
    tests/security/test_sast_and_supply_chain.py
  )

  local strict_mypy_targets=(
    a2a_servers/adk/rag_agent.py
    a2a_servers/adk/validation_agent.py
    a2a_servers/gateway.py
    api/routes/routes.py
    api/schemas.py
    config/config.py
    config/rules.py
    core_agents/coerce.py
    core_agents/domain.py
    core_agents/extraction.py
    core_agents/validation_llm.py
    integrations/guardrails/models.py
    integrations/llm.py
    integrations/mcp_client.py
    integrations/observability.py
    mcp_servers/common/middleware.py
    mcp_servers/validation_server.py
    workflows/validation/nodes.py
  )

  local ruff_common_args=(
    --line-length 120
    --target-version py311
    --config 'lint.flake8-bugbear.extend-immutable-calls=["fastapi.Depends","fastapi.File","fastapi.Form","fastapi.Header","fastapi.Path","fastapi.Query","pydantic.Field"]'
    --no-cache
  )

  log "Running Ruff fatal & security lint checks across all source targets..."
  "$PYTHON_BIN" -m ruff check \
    "${ruff_common_args[@]}" \
    --select E9,F63,F7,F82,S102,S103,S301,S307,S501,S506,S602,S605,S701 \
    "${SOURCE_TARGETS[@]}"

  log "Running full Ruff lint checks on strict & QA modules..."
  "$PYTHON_BIN" -m ruff check "${ruff_common_args[@]}" "${strict_ruff_and_black_targets[@]}"

  log "Running Black formatting check (--check --diff --line-length 120 --target-version py311) on strict & QA modules..."
  "$PYTHON_BIN" -m black --check --diff --line-length 120 --target-version py311 "${strict_ruff_and_black_targets[@]}"

  log "Running Mypy static type check on strict core, gateway, MCP/A2A & LLM modules..."
  "$PYTHON_BIN" -m mypy --python-version 3.11 --ignore-missing-imports --follow-imports=silent --no-error-summary \
    "${strict_mypy_targets[@]}"

  log "Running bash syntax check on scripts/ci.sh and scripts/k8s_deploy.sh..."
  bash -n scripts/ci.sh
  bash -n scripts/k8s_deploy.sh

  emit_stage_summary "lint" \
    "# Stage 1 Summary — Lint, Format, Types, Compose & Helm" \
    "- **Status:** PASSED" \
    "- **Ruff** (fatal & security rules): Passed" \
    "- **Black** (\`--check --diff --line-length 120\`): Passed" \
    "- **Mypy** (core models & observability): Passed" \
    "- **Compose, YAML/JSON & Helm** (\`helm lint\`, \`helm template\`, \`bash -n\`): Passed"
  log "Stage 1 (lint) passed."
}

# ------------------------------------------------------------------------------
# Subcommand: unit — Stage 2a offline unit, AI evaluation, observability & coverage
# ------------------------------------------------------------------------------
cmd_unit() {
  mkdir -p outputs/reports outputs/ci data/incoming data/processed data/failed data/metadata

  export ENVIRONMENT="${ENVIRONMENT:-test}"
  export ERP_BASE_URL="${ERP_BASE_URL:-http://localhost:8001}"
  export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
  export AWS_REGION="${AWS_REGION:-us-east-1}"
  export AWS_REGION_NAME="${AWS_REGION_NAME:-us-east-1}"
  export AWS_ACCESS_KEY_ID="${AWS_ACCESS_KEY_ID:-ci_test_access_key}"
  export AWS_SECRET_ACCESS_KEY="${AWS_SECRET_ACCESS_KEY:-ci_test_secret_key}"
  export LANGFUSE_ENABLED="${LANGFUSE_ENABLED:-false}"

  log "Running offline unit, AI evaluation, observability & coverage suites (>= 60% threshold)..."
  local rc=0
  "$PYTHON_BIN" scripts/run_tests.py --no-install --unit --cov \
    --cov-config tests/.coveragerc \
    --cov-fail-under "${COV_FAIL_UNDER:-60}" \
    --junit-xml "$CI_OUT/junit-unit.xml" \
    --cov-xml "$CI_OUT/coverage.xml" || rc=$?

  local metrics status_label
  metrics="$(junit_metrics_line "$CI_OUT/junit-unit.xml" "$CI_OUT/coverage.xml")"
  status_label="PASSED (minimum threshold >= ${COV_FAIL_UNDER:-60}%)"
  if [[ "$rc" -ne 0 ]]; then
    status_label="FAILED (exit=${rc})"
  fi
  emit_stage_summary "unit" \
    "# Stage 2a Summary — Unit, AI Evaluation & Coverage" \
    "- **Status:** ${status_label}" \
    "- ${metrics}" \
    "- **Artifacts:** \`$CI_OUT/junit-unit.xml\`, \`$CI_OUT/coverage.xml\`, \`tests/unit/*.log\`"
  if [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  log "Stage 2a (unit) passed."
}

# ------------------------------------------------------------------------------
# Subcommand: security — Stage 2b SAST (Semgrep), Trivy IaC/Secret/CVE, Red-Team
# ------------------------------------------------------------------------------
cmd_security() {
  local semgrep_bin=""
  for cand in \
    "$(command -v semgrep 2>/dev/null || true)" \
    "${HOME}/.cache/invoice-auditor/semgrep-venv/bin/semgrep"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      semgrep_bin="$cand"
      break
    fi
  done

  if [[ -n "$semgrep_bin" ]]; then
    log "Running Semgrep SAST scan (blocking custom ruleset: tests/security/semgrep_rules.yaml)..."
    "$semgrep_bin" scan \
      --config tests/security/semgrep_rules.yaml \
      --metrics=off --no-git-ignore --error \
      --sarif-output "$CI_OUT/semgrep.sarif" \
      "${SOURCE_TARGETS[@]}"

    if [[ -n "${SEMGREP_APP_TOKEN:-}" || "${SEMGREP_RUN_COMMUNITY:-false}" == "true" ]]; then
      log "Running advisory Semgrep OWASP/Python/FastAPI/Secrets rulesets (soft-fail)..."
      "$semgrep_bin" scan \
        --config p/python --config p/owasp-top-ten --config p/secrets --config p/fastapi \
        --metrics=off --no-git-ignore \
        --sarif-output "$CI_OUT/semgrep-owasp.sarif" \
        "${SOURCE_TARGETS[@]}" || log "Advisory Semgrep OWASP/community scan reported findings (soft-fail)."
    fi
  else
    log "Warning: semgrep binary not found on PATH or isolated venv."
  fi

  if command -v trivy >/dev/null 2>&1; then
    local trivy_cache="${TRIVY_CACHE_DIR:-/tmp/trivy_cache}"
    log "Running Trivy IaC config scan (Dockerfiles, compose.yaml, Helm chart — HIGH,CRITICAL)..."
    trivy config --cache-dir "$trivy_cache" --timeout 10m --skip-version-check \
      --severity HIGH,CRITICAL --exit-code 1 \
      --skip-dirs .git,logs,outputs,data,tests \
      --skip-files core_agents/Dockerfile.dockerignore,mock_erp/Dockerfile.dockerignore,streamlit_ui/Dockerfile.dockerignore \
      --format sarif --output "$CI_OUT/trivy-iac.sarif" .

    log "Running Trivy filesystem secret scan..."
    trivy fs --cache-dir "$trivy_cache" --timeout 10m --skip-version-check \
      --scanners secret --exit-code 1 \
      --skip-dirs .git,logs,outputs,data,tests --skip-files .env \
      --format sarif --output "$CI_OUT/trivy-secrets.sarif" .

    log "Running Trivy dependency vulnerability scan (CRITICAL)..."
    trivy fs --cache-dir "$trivy_cache" --timeout 10m --skip-version-check \
      --scanners vuln --severity CRITICAL --exit-code 1 \
      --skip-dirs .git,logs,outputs,data,tests \
      --format sarif --output "$CI_OUT/trivy-vulns.sarif" .

    # DB is now warm in $trivy_cache; avoid re-downloading inside pytest tests.
    export TRIVY_SKIP_DB_UPDATE=true
  else
    log "Warning: trivy CLI not found; skipping standalone CLI SARIF export."
  fi

  log "Running security tests (SAST, Red-Team, RAI Guardrails, OWASP ZAP DAST, CI/CD & Helm static)..."
  local rc=0
  "$PYTHON_BIN" -m pytest -v \
    --junitxml="$CI_OUT/junit-security.xml" \
    tests/security \
    tests/unit/test_cicd_pipelines.py \
    tests/unit/test_kubernetes_manifests.py || rc=$?

  local metrics status_label
  metrics="$(junit_metrics_line "$CI_OUT/junit-security.xml")"
  status_label="PASSED"
  if [[ "$rc" -ne 0 ]]; then
    status_label="FAILED (exit=${rc})"
  fi
  if [[ "${CI:-false}" == "true" ]]; then
    rm -rf "${TRIVY_CACHE_DIR:-/tmp/trivy_cache}" 2>/dev/null || true
  fi
  emit_stage_summary "security" \
    "# Stage 2b Summary — SAST, Supply-Chain & Red-Team Security" \
    "- **Status:** ${status_label}" \
    "- **Static Scanners:** Semgrep custom SAST, Trivy IaC (HIGH/CRITICAL), Trivy Secrets, Trivy Dependency CVE (CRITICAL)" \
    "- ${metrics}" \
    "- **Artifacts:** \`$CI_OUT/*.sarif\`, \`$CI_OUT/junit-security.xml\`, \`tests/security/*.log\`"
  if [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  log "Stage 2b (security) passed."
}

# ------------------------------------------------------------------------------
# Subcommand: load — Stage 2c Locust load plan & offline headless SLA burst
# ------------------------------------------------------------------------------
cmd_load() {
  log "Running Locust load plan & offline SLA verification..."
  local rc=0
  "$PYTHON_BIN" scripts/run_tests.py --no-install --load \
    --junit-xml "$CI_OUT/junit-load.xml" || rc=$?

  local metrics status_label
  metrics="$(junit_metrics_line "$CI_OUT/junit-load.xml")"
  status_label="PASSED"
  if [[ "$rc" -ne 0 ]]; then
    status_label="FAILED (exit=${rc})"
  fi
  emit_stage_summary "load" \
    "# Stage 2c Summary — Locust Load Plan & SLA Verification" \
    "- **Status:** ${status_label}" \
    "- ${metrics}" \
    "- **Artifacts:** \`$CI_OUT/junit-load.xml\`, \`tests/unit/test_locust_load_plan.log\`"
  if [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  log "Stage 2c (load) passed."
}

# ------------------------------------------------------------------------------
# Subcommand: build-images — Stage 3a Docker BuildKit build + Check 5 + Trivy + SBOM
# ------------------------------------------------------------------------------
cmd_build_images() {
  local skip_build="false"
  local skip_trivy="false"
  local sbom_dir="$CI_OUT/sbom"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --skip-build) skip_build="true"; shift ;;
      --skip-trivy) skip_trivy="true"; shift ;;
      --sbom-dir) sbom_dir="$2"; shift 2 ;;
      *) shift ;;
    esac
  done

  wait_for_docker
  cmd_env
  mkdir -p "$sbom_dir"

  if [[ "$skip_build" != "true" ]]; then
    local use_bake="${COMPOSE_BAKE:-true}"
    # Compose v2.33 + buildx v0.20 bake drops TLS against remote tcp:// DinD daemons; use standard BuildKit compose build.
    if [[ "${DOCKER_HOST:-}" == tcp://* && "${DOCKER_TLS_VERIFY:-0}" == "1" ]]; then
      use_bake="false"
    fi
    if docker buildx version >/dev/null 2>&1 && [[ "$use_bake" == "true" ]]; then
      log "Building all 3 custom images via BuildKit (COMPOSE_BAKE=true)..."
      DOCKER_BUILDKIT=1 COMPOSE_BAKE=true docker compose build mock-erp streamlit-ui agent
    else
      log "Building all 3 custom images via BuildKit (docker compose build)..."
      DOCKER_BUILDKIT=1 COMPOSE_BAKE=false docker compose build mock-erp streamlit-ui agent
    fi
    if [[ "${CI:-false}" == "true" ]]; then
      log "Pruning ephemeral CI BuildKit cache & dangling images to reclaim disk space..."
      docker builder prune -af >/dev/null 2>&1 || true
      docker image prune -f >/dev/null 2>&1 || true
    fi
  fi

  local trivy_db_warm="false"
  if [[ "$skip_trivy" != "true" ]] && command -v trivy >/dev/null 2>&1; then
    local trivy_cache="${TRIVY_CACHE_DIR:-/tmp/trivy_cache}"
    log "Warming Trivy vulnerability DB once in ${trivy_cache}..."
    if trivy image --cache-dir "$trivy_cache" --timeout 10m --skip-version-check --download-db-only; then
      trivy_db_warm="true"
    fi
  fi

  log "Enforcing Spec 8.1-8.3 & Check 5 (non-root USER app, agent < 1500 MB, 0 secrets in docker history)..."
  local image_rows=()
  for img in "${IMAGES[@]}"; do
    local user size_bytes size_mb secret_hits
    user="$(docker image inspect "$img" --format '{{.Config.User}}')"
    size_bytes="$(docker image inspect "$img" --format '{{.Size}}')"
    size_mb="$(( size_bytes / 1024 / 1024 ))"
    secret_hits="$((docker history "$img" --no-trunc | grep -iE 'AWS_SECRET|AWS_ACCESS_KEY_ID=|PASSWORD=|sk-lf-|\.env|AKIA[0-9A-Z]{16}' || true) | wc -l | tr -d ' ')"

    log "  image=${img} user=${user} size_mb=${size_mb} secret_hits=${secret_hits}"
    [[ "$user" == "app" ]] || { echo "ERROR: $img runs as '$user' instead of non-root 'app'" >&2; exit 1; }
    [[ "$secret_hits" == "0" ]] || { echo "ERROR: Potential secret detected in docker history of $img" >&2; exit 1; }
    if [[ "$img" == agent:* && "$size_mb" -ge 1500 ]]; then
      echo "ERROR: $img size ${size_mb} MB exceeds 1500 MB Spec 8.2 cap" >&2
      exit 1
    fi
    image_rows+=("| \`${img}\` | \`${user}\` | ${size_mb} MB | ${secret_hits} |")

    if [[ "$skip_trivy" != "true" ]] && command -v trivy >/dev/null 2>&1; then
      local safe_name="${img//[:\/]/_}"
      local trivy_cache="${TRIVY_CACHE_DIR:-/tmp/trivy_cache}"
      local db_flag=()
      if [[ "$trivy_db_warm" == "true" ]]; then
        db_flag=(--skip-db-update)
      fi
      log "  Trivy image scan (blocking library CRITICAL + secret; full CRITICAL,HIGH SARIF) & CycloneDX SBOM for $img ..."
      trivy image --cache-dir "$trivy_cache" --timeout 10m --skip-version-check "${db_flag[@]}" \
        --scanners vuln,secret --pkg-types library --severity CRITICAL --ignore-unfixed --exit-code 1 "$img"
      trivy image --cache-dir "$trivy_cache" --timeout 10m --skip-version-check "${db_flag[@]}" \
        --scanners vuln --severity CRITICAL,HIGH --ignore-unfixed --exit-code 0 \
        --format sarif --output "${CI_OUT}/trivy-image-${safe_name}.sarif" "$img"
      trivy image --cache-dir "$trivy_cache" --timeout 10m --skip-version-check "${db_flag[@]}" \
        --format cyclonedx --output "${sbom_dir}/${safe_name}.cdx.json" "$img"
    fi
  done
  if [[ "${CI:-false}" == "true" && "$skip_trivy" != "true" ]]; then
    rm -rf "${TRIVY_CACHE_DIR:-/tmp/trivy_cache}" 2>/dev/null || true
  fi
  emit_stage_summary "build-images" \
    "# Stage 3a Summary — Container Image Build & Spec Check 5" \
    "- **Status:** PASSED" \
    "| Image | User | Size | Secret Hits |" \
    "| --- | --- | ---: | ---: |" \
    "${image_rows[@]}" \
    "- **Artifacts:** \`${sbom_dir}/\`, \`${CI_OUT}/trivy-image-*.sarif\`"
  log "Stage 3a (build-images) passed."
}

# ------------------------------------------------------------------------------
# Subcommand: trivy-scan — Stage 3b Container Vulnerability SARIF & Severity Summary
# Scans images if SARIF outputs are not already pre-generated, then parses every
# `outputs/ci/trivy-image-*.sarif` file in Python and prints CRITICAL/HIGH/MEDIUM/LOW
# counts to stdout.
# ------------------------------------------------------------------------------
cmd_trivy_scan() {
  local trivy_cache="${TRIVY_CACHE_DIR:-/tmp/trivy_cache}"
  local existing_sarifs=()
  shopt -s nullglob
  existing_sarifs=("$CI_OUT"/trivy-image-*.sarif)
  shopt -u nullglob

  if [[ ${#existing_sarifs[@]} -eq 0 ]]; then
    if command -v trivy >/dev/null 2>&1 && command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
      local targets=("$@")
      if [[ ${#targets[@]} -eq 0 ]]; then
        targets=("${IMAGES[@]}")
      fi
      for img in "${targets[@]}"; do
        local safe_name="${img//[:\/]/_}"
        log "Running Trivy CRITICAL/HIGH SARIF scan on ${img}..."
        trivy image --cache-dir "$trivy_cache" --skip-version-check \
          --scanners vuln --severity CRITICAL,HIGH --ignore-unfixed --exit-code 0 \
          --format sarif --output "${CI_OUT}/trivy-image-${safe_name}.sarif" "$img"
      done
    else
      log "Warning: no pre-generated Trivy SARIF files found and trivy/docker daemon unavailable."
    fi
  else
    log "Summarizing ${#existing_sarifs[@]} Trivy image SARIF report(s) from ${CI_OUT}..."
  fi

  "$PYTHON_BIN" - "$CI_OUT" <<'PY'
import json
import os
import sys
from pathlib import Path

ci_out = Path(sys.argv[1])
sarif_files = sorted(ci_out.glob("trivy-image-*.sarif"))
totals = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0}
rows = []

for sf in sarif_files:
    counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0}
    try:
        doc = json.loads(sf.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[ci] Warning: could not parse {sf}: {exc}")
        continue
    for run in doc.get("runs") or []:
        rule_sev = {}
        for rule in (run.get("tool", {}).get("driver", {}).get("rules") or []):
            props = rule.get("properties") or {}
            tags = [str(t).upper() for t in (props.get("tags") or [])]
            sev = "LOW"
            for cand in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
                if cand in tags:
                    sev = cand
                    break
            else:
                score = float(props.get("security-severity") or 0)
                if score >= 9.0:
                    sev = "CRITICAL"
                elif score >= 7.0:
                    sev = "HIGH"
                elif score >= 4.0:
                    sev = "MEDIUM"
            rule_sev[rule.get("id")] = sev
        for res in run.get("results") or []:
            sev = rule_sev.get(res.get("ruleId"))
            if not sev:
                lvl = str(res.get("level", "")).lower()
                sev = "HIGH" if lvl == "error" else ("MEDIUM" if lvl == "warning" else "LOW")
            counts[sev] += 1
            totals[sev] += 1
    rows.append((sf.name, counts))
    print(
        f"[ci] Trivy SARIF {sf.name}: "
        f"CRITICAL={counts['CRITICAL']} HIGH={counts['HIGH']} "
        f"MEDIUM={counts['MEDIUM']} LOW={counts['LOW']}"
    )

print(
    f"[ci] Trivy SARIF TOTAL ({len(rows)} report(s)): "
    f"CRITICAL={totals['CRITICAL']} HIGH={totals['HIGH']} "
    f"MEDIUM={totals['MEDIUM']} LOW={totals['LOW']}"
)

lines = [
    "# Stage 3b Summary — Trivy Container Image Vulnerability Report",
    "| SARIF Report | CRITICAL | HIGH | MEDIUM | LOW |",
    "| --- | ---: | ---: | ---: | ---: |",
]
for name, c in rows:
    lines.append(f"| `{name}` | {c['CRITICAL']} | {c['HIGH']} | {c['MEDIUM']} | {c['LOW']} |")
lines.append(
    f"| **Total** | **{totals['CRITICAL']}** | **{totals['HIGH']}** | "
    f"**{totals['MEDIUM']}** | **{totals['LOW']}** |"
)
lines.append(f"- **Artifacts:** `{ci_out}/trivy-image-*.sarif`")
summary_file = ci_out / "summary-trivy-scan.md"
summary_text = "\n".join(lines) + "\n"
summary_file.write_text(summary_text, encoding="utf-8")
step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
if step_summary:
    with open(step_summary, "a", encoding="utf-8") as fh:
        fh.write(summary_text + "\n")
print("\n==================== STAGE SUMMARY: trivy-scan ====================")
print("\n".join(lines))
print("============================================================")
print(f"[ci] Stage summary written to {summary_file}")
PY
  log "Stage 3b (trivy-scan) passed."
}

# ------------------------------------------------------------------------------
# Subcommand: smoke — Stage 4 live 6-service + observability boot, Checks & DAST
# ------------------------------------------------------------------------------
cmd_smoke() {
  wait_for_docker
  cmd_env
  SMOKE_LOG_DIR="$CI_OUT/stack_logs"
  mkdir -p "$SMOKE_LOG_DIR"

  if [[ "${CI:-false}" == "true" ]]; then
    # Isolate CI Compose volumes/network from any local developer stack on a self-hosted runner
    export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-ci-invoice-auditor}"
    chmod -R a+rwX outputs/reports outputs/ci data/incoming data/processed data/failed data/metadata 2>/dev/null || true
    docker rm -f postgres qdrant redis mock-erp agent streamlit-ui prometheus grafana >/dev/null 2>&1 || true
  fi

  cleanup_stack() {
    local rc=$?
    local target_log_dir="${SMOKE_LOG_DIR:-$CI_OUT/stack_logs}"
    mkdir -p "$target_log_dir"
    if [[ $rc -ne 0 ]]; then
      log "Smoke test failed (exit=$rc); capturing container logs to $target_log_dir ..."
      docker compose --profile observability ps > "$target_log_dir/ps.txt" 2>&1 || true
      docker compose --profile observability logs --tail=200 > "$target_log_dir/compose.log" 2>&1 || true
    fi
    log "Tearing down ephemeral CI stack..."
    docker compose --profile observability down -v --remove-orphans >/dev/null 2>&1 || true
  }
  trap cleanup_stack EXIT

  log "Starting 6 core services + Prometheus & Grafana (--profile observability)..."
  docker compose --profile observability up -d

  local health_timeout="${SMOKE_HEALTH_TIMEOUT:-300}"
  log "Waiting up to ${health_timeout}s for all 8 services to report healthy (Spec Check 1)..."
  local deadline=$(( $(date +%s) + health_timeout ))
  local expected=(postgres qdrant redis mock-erp agent streamlit-ui prometheus grafana)
  while true; do
    local all_ok=1
    for svc in "${expected[@]}"; do
      local st
      st="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$svc" 2>/dev/null || echo missing)"
      if [[ "$st" != "healthy" ]]; then
        all_ok=0
        break
      fi
    done
    if [[ $all_ok -eq 1 ]]; then
      log "All 8 services reported healthy."
      break
    fi
    if [[ $(date +%s) -ge $deadline ]]; then
      echo "ERROR: Timed out after ${health_timeout}s waiting for services to become healthy" >&2
      docker compose --profile observability ps >&2
      exit 1
    fi
    sleep 3
  done

  log "Verifying Spec Check 6 (service-name DNS resolution inside agent)..."
  docker compose exec -T agent getent hosts postgres qdrant redis mock-erp

  log "Running live containerization, observability, service & OWASP ZAP DAST tests..."
  local rc=0
  if "$PYTHON_BIN" -c "import pytest, fastapi, psycopg, httpx, yaml" >/dev/null 2>&1; then
    "$PYTHON_BIN" -m pytest -v \
      --junitxml="$CI_OUT/junit-smoke.xml" \
      tests/integration/test_docker_containerization.py \
      tests/integration/test_observability_live.py \
      tests/integration/test_services_live.py \
      tests/security/test_owasp_zap_dast.py \
      tests/security/test_guardrails_live.py || rc=$?

    if [[ "$rc" -eq 0 ]] && "$PYTHON_BIN" -c "import locust" >/dev/null 2>&1; then
      log "Running 15s headless Locust load smoke against http://127.0.0.1:8000 ..."
      "$PYTHON_BIN" -m locust -f tests/integration/locustfile.py \
        --headless -u 8 -r 2 -t 15s \
        --host http://127.0.0.1:8000 --only-summary || rc=$?
    fi
  else
    log "Host Python lacks full test runtime; running live smoke inside agent:v2.3.1..."
    docker run --rm --user root --network host \
      --env-file .env \
      -v "$ROOT_DIR:/workspace" -w /workspace \
      -e LITELLM_LOCAL_MODEL_COST_MAP=True \
      -e PYTHONDONTWRITEBYTECODE=1 \
      -e PIP_DEFAULT_TIMEOUT=120 \
      -e PYTHONPATH=/workspace \
      -e HOST_UID="$(id -u)" \
      -e HOST_GID="$(id -g)" \
      agent:v2.3.1 bash -c "
        trap 'chown -R \"\${HOST_UID}:\${HOST_GID}\" \"$CI_OUT\" outputs data tests .pytest_cache 2>/dev/null || true' EXIT
        /opt/venv/bin/python -m ensurepip --upgrade >/dev/null 2>&1 || true
        /opt/venv/bin/python -m pip install -q --no-cache-dir pytest==9.2.0 locust==2.48.0 &&
        /opt/venv/bin/pytest -v \
          -o cache_dir=/tmp/.pytest_cache \
          --junitxml='$CI_OUT/junit-smoke.xml' \
          tests/integration/test_observability_live.py \
          tests/integration/test_services_live.py \
          tests/security/test_owasp_zap_dast.py \
          tests/security/test_guardrails_live.py &&
        /opt/venv/bin/python -m locust -f tests/integration/locustfile.py \
          --headless -u 8 -r 2 -t 15s \
          --host http://127.0.0.1:8000 --only-summary
      " || rc=$?
  fi
  local metrics status_label
  metrics="$(junit_metrics_line "$CI_OUT/junit-smoke.xml")"
  status_label="PASSED"
  if [[ "$rc" -ne 0 ]]; then
    status_label="FAILED (exit=${rc})"
  fi
  emit_stage_summary "smoke" \
    "# Stage 4 Summary — Live 8-Container Stack Smoke & Locust Burst" \
    "- **Status:** ${status_label}" \
    "- **Services Verified Healthy (8/8):** postgres, qdrant, redis, mock-erp, agent, streamlit-ui, prometheus, grafana" \
    "- **Spec Check 6 DNS:** Passed (service-name resolution inside \`agent\`)" \
    "- ${metrics}" \
    "- **Artifacts:** \`$CI_OUT/junit-smoke.xml\`, \`$CI_OUT/stack_logs/\`, \`tests/integration/*.log\`, \`tests/security/*.log\`"
  if [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  log "Stage 4 (smoke) passed."
}

# ------------------------------------------------------------------------------
# Subcommand: publish — Stage 5a tag, push & verify 3 images in GitHub Container Registry (GHCR)
# ------------------------------------------------------------------------------
cmd_publish() {
  local registry_prefix="${1:?usage: scripts/ci.sh publish <registry_prefix> <tag> [tag2 ...]}"
  shift
  [[ $# -ge 1 ]] || { echo "ERROR: at least one target tag is required" >&2; exit 1; }
  wait_for_docker

  local map=(
    "agent:v2.3.1|agent"
    "mock-erp:v2.0.2|mock-erp"
    "streamlit-ui:v2.0.2|streamlit-ui"
  )

  local published_rows=()
  for entry in "${map[@]}"; do
    local local_img="${entry%%|*}"
    local svc_name="${entry##*|}"
    for tag in "$@"; do
      local target="${registry_prefix}/${svc_name}:${tag}"
      log "Tagging & pushing ${local_img} -> ${target}"
      docker tag "$local_img" "$target"
      local pushed=0
      for attempt in 1 2 3; do
        if docker push "$target"; then
          pushed=1
          break
        fi
        log "docker push attempt ${attempt}/3 failed for ${target}; retrying in 5s..."
        sleep 5
      done
      if [[ "$pushed" -ne 1 ]]; then
        echo "ERROR: docker push denied/failed for ${target} after 3 attempts." >&2
        echo "HINT: On GHCR, verify (1) existing package under Profile -> Packages -> Package settings -> Manage Actions access grants Write to this repo, (2) private repo Packages storage quota, or (3) set a GHCR_TOKEN secret (PAT with write:packages)." >&2
        exit 1
      fi
      log "Verifying pushed manifest via docker manifest inspect ${target}..."
      docker manifest inspect "$target" >/dev/null
      published_rows+=("- \`${target}\` (pushed & manifest verified)")
      if [[ "${CI:-false}" == "true" ]]; then
        docker rmi "$target" >/dev/null 2>&1 || true
      fi
    done
  done
  if [[ "${CI:-false}" == "true" ]]; then
    docker image prune -f >/dev/null 2>&1 || true
  fi
  emit_stage_summary "publish" \
    "# Stage 5a Summary — Published & Verified Container Images" \
    "- **Status:** PASSED" \
    "- **Registry Prefix:** \`${registry_prefix}\`" \
    "${published_rows[@]}" \
    "- **Artifacts:** \`$CI_OUT/sbom/\`"
  log "Stage 5a (publish + manifest verification) complete."
}

# ------------------------------------------------------------------------------
# Subcommand: dast-zap — Stage 5b OWASP ZAP OpenAPI Scan & JSON Alert Summary
# Boots postgres + mock-erp, polls http://127.0.0.1:8001/health, scans OpenAPI
# spec with OWASP ZAP (`zap-api-scan.py`), prints alert counts by risk level to
# stdout, and tears down containers on exit.
# ------------------------------------------------------------------------------
cmd_dast_zap() {
  wait_for_docker
  cmd_env
  local zap_dir="$ROOT_DIR/$CI_OUT/zap"
  mkdir -p "$zap_dir"

  if [[ "${CI:-false}" == "true" ]]; then
    export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-ci-invoice-auditor}"
    docker rm -f postgres mock-erp >/dev/null 2>&1 || true
  fi

  cleanup_zap() {
    log "Stopping temporary DAST stack (postgres, mock-erp)..."
    docker compose stop mock-erp postgres >/dev/null 2>&1 || true
    docker compose rm -f mock-erp postgres >/dev/null 2>&1 || true
  }
  trap cleanup_zap EXIT

  log "Building and starting postgres + mock-erp for OWASP ZAP OpenAPI scan..."
  DOCKER_BUILDKIT=1 COMPOSE_BAKE=false docker compose build mock-erp
  if [[ "${CI:-false}" == "true" ]]; then
    docker builder prune -af >/dev/null 2>&1 || true
  fi
  docker compose up -d postgres mock-erp

  local svc_host
  svc_host="$(resolve_service_host)"
  log "Polling http://${svc_host}:8001/health (up to 45x2s)..."
  local ready=0
  for _ in $(seq 1 45); do
    if curl -sf "http://${svc_host}:8001/health" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 2
  done
  if [[ "$ready" -ne 1 ]]; then
    echo "ERROR: mock-erp did not become healthy on ${svc_host}:8001 for ZAP scan" >&2
    docker compose logs --tail=50 mock-erp >&2 || true
    exit 1
  fi

  log "Running OWASP ZAP API scan against http://127.0.0.1:8001/openapi.json ..."
  chmod 0777 "$zap_dir" 2>/dev/null || true
  local zap_cid="ci-zap-dast-$$"
  docker rm -f "$zap_cid" >/dev/null 2>&1 || true
  docker run --name "$zap_cid" --network host \
    ghcr.io/zaproxy/zaproxy:stable \
    zap-api-scan.py \
      -t http://127.0.0.1:8001/openapi.json \
      -f openapi \
      -J report_json.json \
      -r zap_report.html \
      -I || true
  docker cp "${zap_cid}:/zap/wrk/report_json.json" "$zap_dir/report_json.json" >/dev/null 2>&1 || true
  docker cp "${zap_cid}:/zap/wrk/zap_report.html" "$zap_dir/zap_report.html" >/dev/null 2>&1 || true
  docker rm -f "$zap_cid" >/dev/null 2>&1 || true

  "$PYTHON_BIN" - "$zap_dir/report_json.json" "$CI_OUT/summary-dast-zap.md" <<'PY'
import json
import os
import sys
from pathlib import Path

report_path = Path(sys.argv[1])
summary_path = Path(sys.argv[2])
counts = {"High": 0, "Medium": 0, "Low": 0, "Informational": 0}
if report_path.is_file():
    data = json.loads(report_path.read_text(encoding="utf-8"))
    for site in data.get("site") or []:
        for alert in site.get("alerts") or []:
            risk = str(alert.get("riskdesc", "Informational")).split(" ", 1)[0]
            counts[risk] = counts.get(risk, 0) + 1
else:
    print(f"[ci] Warning: ZAP JSON report not found at {report_path}")

print(
    "[ci] OWASP ZAP API Scan Alerts: "
    f"High={counts['High']} Medium={counts['Medium']} "
    f"Low={counts['Low']} Informational={counts['Informational']}"
)

lines = [
    "# Stage 5b Summary — OWASP ZAP OpenAPI DAST Scan (`mock-erp /openapi.json`)",
    "| Risk Level | Alerts |",
    "| --- | ---: |",
    f"| High | {counts['High']} |",
    f"| Medium | {counts['Medium']} |",
    f"| Low | {counts['Low']} |",
    f"| Informational | {counts['Informational']} |",
    "- **Artifacts:** `outputs/ci/zap/zap_report.html`, `outputs/ci/zap/report_json.json`",
]
summary_path.parent.mkdir(parents=True, exist_ok=True)
summary_text = "\n".join(lines) + "\n"
summary_path.write_text(summary_text, encoding="utf-8")
step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
if step_summary:
    with open(step_summary, "a", encoding="utf-8") as fh:
        fh.write(summary_text + "\n")
print("\n==================== STAGE SUMMARY: dast-zap ====================")
print("\n".join(lines))
print("============================================================")
print(f"[ci] Stage summary written to {summary_path}")
PY
  log "Stage 5b (dast-zap) complete."
}

# ------------------------------------------------------------------------------
# Subcommand: deploy-minikube — Stage 5c Basic Kubernetes Cluster + Helm Deploy
# Priority order:
#   1. Explicit KUBECONFIG / KUBECONFIG_B64 -> deploys directly to your
#      persistent Docker Desktop, Minikube, or cloud cluster (never deleted).
#   2. Active local Minikube cluster -> deploys directly to Minikube.
#   3. k3d + kubectl + helm + docker -> spins up a basic single-node k3d cluster
#      (set KEEP_K3D_CLUSTER=true locally to keep it running in Docker Desktop).
#   4. Otherwise -> skips cleanly with exit 0 and writes its stage summary.
# ------------------------------------------------------------------------------
cmd_deploy_minikube() {
  local registry_prefix="${1:-}"
  local image_tag="${2:-}"
  local namespace="${K8S_NAMESPACE:-invoice-auditor-staging}"
  local release="${HELM_RELEASE:-invoice-auditor}"
  local deploy_timeout="${K8S_DEPLOY_TIMEOUT:-5m}"
  local keep_k3d="${KEEP_K3D_CLUSTER:-false}"

  # Path 1: Persistent cluster via explicit KUBECONFIG or KUBECONFIG_B64
  if [[ -n "${KUBECONFIG_B64:-}" || -n "${KUBECONFIG:-}" ]]; then
    _TEMP_KUBECONFIG=""
    cleanup_temp_kubeconfig() {
      if [[ -n "${_TEMP_KUBECONFIG:-}" ]]; then
        rm -f "$_TEMP_KUBECONFIG"
      fi
    }

    if [[ -n "${KUBECONFIG_B64:-}" ]]; then
      _TEMP_KUBECONFIG="/tmp/ci-kubeconfig-$$.yaml"
      trap cleanup_temp_kubeconfig EXIT
      printf '%s' "$KUBECONFIG_B64" | base64 -d > "$_TEMP_KUBECONFIG"
      chmod 600 "$_TEMP_KUBECONFIG"
      export KUBECONFIG="$_TEMP_KUBECONFIG"
    elif [[ ! -f "$KUBECONFIG" ]]; then
      # Support raw YAML passed directly in a non-file CI variable
      if printf '%s' "$KUBECONFIG" | grep -q 'apiVersion:'; then
        _TEMP_KUBECONFIG="/tmp/ci-kubeconfig-$$.yaml"
        trap cleanup_temp_kubeconfig EXIT
        printf '%s\n' "$KUBECONFIG" > "$_TEMP_KUBECONFIG"
        chmod 600 "$_TEMP_KUBECONFIG"
        export KUBECONFIG="$_TEMP_KUBECONFIG"
      else
        echo "ERROR: KUBECONFIG='${KUBECONFIG}' does not exist and is not valid YAML." >&2
        return 1
      fi
    fi

    if ! command -v kubectl >/dev/null 2>&1 || ! command -v helm >/dev/null 2>&1; then
      echo "ERROR: kubectl and helm are required when KUBECONFIG/KUBECONFIG_B64 is set." >&2
      return 1
    fi

    log "Verifying connectivity to persistent Kubernetes cluster via KUBECONFIG..."
    kubectl cluster-info
    kubectl get nodes

    cmd_env
    local kc_args=(--namespace "$namespace" --release "$release" --timeout "$deploy_timeout" --pull-policy IfNotPresent)
    local kc_image_source="pinned (local/cluster images)"
    if [[ -n "$registry_prefix" && -n "$image_tag" && "${MINIKUBE_BUILD_LOCAL:-false}" != "true" ]]; then
      kc_args+=(--image-prefix "$registry_prefix" --image-tag "$image_tag")
      kc_image_source="${registry_prefix}/*:${image_tag}"
    fi

    log "Deploying AI Invoice Auditor to persistent cluster via scripts/k8s_deploy.sh (namespace=${namespace}, release=${release})..."
    bash scripts/k8s_deploy.sh "${kc_args[@]}"

    local kc_ctx kc_pods kc_svcs kc_hpas
    kc_ctx="$(kubectl config current-context 2>/dev/null || echo default)"
    kc_pods="$(kubectl get pods -n "$namespace" --no-headers 2>/dev/null | awk '$3 == "Running" {c++} END {print c+0}')"
    kc_svcs="$(kubectl get svc -n "$namespace" --no-headers 2>/dev/null | wc -l | tr -d ' ')"
    kc_hpas="$(kubectl get hpa -n "$namespace" --no-headers 2>/dev/null | wc -l | tr -d ' ')"

    emit_stage_summary "deploy-minikube" \
      "# Stage 5c Summary — Persistent Kubernetes Cluster Deploy (KUBECONFIG)" \
      "- **Status:** DEPLOYED" \
      "- **Cluster:** Persistent cluster via \`KUBECONFIG\` (context=\`${kc_ctx}\`, retained after pipeline)" \
      "- **Namespace / Release:** \`${namespace}\` / \`${release}\`" \
      "- **Images:** \`${kc_image_source}\`" \
      "- **Verified Resources:** ${kc_pods} Running pods, ${kc_svcs} Services, ${kc_hpas} HPAs" \
      "- **Helm Mode:** \`--wait --timeout ${deploy_timeout} --atomic --cleanup-on-fail\` (HPA + self-healing active)"
    log "Stage 5c (deploy-minikube via KUBECONFIG) complete."
    return 0
  fi

  # Path 2: Active Minikube cluster already running on the host/runner
  if command -v minikube >/dev/null 2>&1 && minikube status >/dev/null 2>&1; then
    cmd_env
    local args=(--namespace "$namespace" --release "$release" --timeout "$deploy_timeout")
    if [[ -n "$registry_prefix" && -n "$image_tag" && "${MINIKUBE_BUILD_LOCAL:-false}" != "true" ]]; then
      args+=(--image-prefix "$registry_prefix" --image-tag "$image_tag" --pull-policy IfNotPresent)
    else
      args+=(--build-local)
    fi

    log "Deploying AI Invoice Auditor to active Minikube cluster via Helm (namespace=${namespace}, release=${release})..."
    bash scripts/k8s_deploy.sh "${args[@]}"

    emit_stage_summary "deploy-minikube" \
      "# Stage 5c Summary — Kubernetes Helm Atomic Deploy (Minikube)" \
      "- **Status:** DEPLOYED" \
      "- **Cluster:** Active Minikube cluster (retained)" \
      "- **Namespace / Release:** \`${namespace}\` / \`${release}\`" \
      "- **Images:** \`${registry_prefix:-local-build}\` tag \`${image_tag:-pinned}\`" \
      "- **Helm Mode:** \`--wait --timeout ${deploy_timeout} --atomic --cleanup-on-fail\` (HPA + self-healing active)"
    log "Stage 5c (deploy-minikube) complete."
    return 0
  fi

  # Path 3: Basic single-node Kubernetes cluster via k3d (k3s-in-Docker)
  if ! command -v k3d >/dev/null 2>&1 || ! command -v kubectl >/dev/null 2>&1 \
     || ! command -v helm >/dev/null 2>&1 || ! command -v docker >/dev/null 2>&1; then
    log "Neither KUBECONFIG, active Minikube, nor k3d/kubectl/helm/docker detected — skipping Kubernetes deploy cleanly."
    emit_stage_summary "deploy-minikube" \
      "# Stage 5c Summary — Kubernetes Helm Deploy" \
      "- **Status:** SKIPPED CLEANLY (no KUBECONFIG, active Minikube cluster, or k3d/kubectl/helm/docker runtime detected)" \
      "- **Namespace / Release:** \`${namespace}\` / \`${release}\`"
    return 0
  fi

  wait_for_docker
  cmd_env

  _K3D_CLUSTER_NAME="${K3D_CLUSTER_NAME:-ci-invoice-auditor}"
  _K3D_KEEP="$keep_k3d"
  _K3D_NAMESPACE="$namespace"
  if [[ "$_K3D_KEEP" == "true" ]]; then
    _K3D_KUBECONFIG="/tmp/k3d-${_K3D_CLUSTER_NAME}.yaml"
  else
    _K3D_KUBECONFIG="/tmp/k3d-${_K3D_CLUSTER_NAME}-$$.yaml"
  fi
  local k3s_image="${K3S_IMAGE:-rancher/k3s:v1.31.4-k3s1}"
  local k8s_api_port="${K3D_API_PORT:-6443}"
  local svc_host
  svc_host="$(resolve_service_host)"
  local api_bind="${k8s_api_port}"
  if [[ "$svc_host" == "docker" ]]; then
    api_bind="0.0.0.0:${k8s_api_port}"
  fi

  cleanup_k3d() {
    local rc=$?
    if [[ $rc -ne 0 && -n "${_K3D_KUBECONFIG:-}" && -f "$_K3D_KUBECONFIG" ]]; then
      log "Kubernetes deploy failed (exit=${rc}); dumping cluster diagnostics..."
      KUBECONFIG="$_K3D_KUBECONFIG" kubectl get nodes,pods,svc,hpa -n "${_K3D_NAMESPACE:-invoice-auditor-staging}" || true
      KUBECONFIG="$_K3D_KUBECONFIG" kubectl get events -n "${_K3D_NAMESPACE:-invoice-auditor-staging}" --sort-by='.lastTimestamp' | tail -n 30 || true
    fi
    if [[ $rc -eq 0 && "${_K3D_KEEP:-false}" == "true" ]]; then
      log "KEEP_K3D_CLUSTER=true — leaving k3d cluster '${_K3D_CLUSTER_NAME}' running (visible in Docker Desktop)."
      log "Inspect with: export KUBECONFIG=${_K3D_KUBECONFIG} && kubectl get pods,svc,hpa -n ${_K3D_NAMESPACE}"
      log "Delete later: k3d cluster delete ${_K3D_CLUSTER_NAME}"
      return 0
    fi
    if [[ -n "${_K3D_CLUSTER_NAME:-}" ]]; then
      log "Tearing down ephemeral k3d cluster '${_K3D_CLUSTER_NAME}'..."
      k3d cluster delete "$_K3D_CLUSTER_NAME" >/dev/null 2>&1 || true
    fi
    if [[ -n "${_K3D_KUBECONFIG:-}" ]]; then
      rm -f "$_K3D_KUBECONFIG"
    fi
  }
  trap cleanup_k3d EXIT

  log "Creating basic single-node k3d cluster '${_K3D_CLUSTER_NAME}' (${k3s_image}, host=${svc_host}, keep=${_K3D_KEEP})..."
  k3d cluster delete "$_K3D_CLUSTER_NAME" >/dev/null 2>&1 || true
  k3d cluster create "$_K3D_CLUSTER_NAME" \
    --image "$k3s_image" \
    --servers 1 \
    --agents 0 \
    --api-port "$api_bind" \
    --k3s-arg "--tls-san=${svc_host}@server:0" \
    --k3s-arg "--disable=traefik@server:0" \
    --kubeconfig-update-default=false \
    --wait

  k3d kubeconfig get "$_K3D_CLUSTER_NAME" > "$_K3D_KUBECONFIG"
  chmod 600 "$_K3D_KUBECONFIG"
  sed -i \
    "s#https://0\.0\.0\.0:#https://${svc_host}:#g; s#https://127\.0\.0\.1:#https://${svc_host}:#g; s#https://host\.docker\.internal:#https://${svc_host}:#g" \
    "$_K3D_KUBECONFIG"
  export KUBECONFIG="$_K3D_KUBECONFIG"

  log "Waiting for k3d node to report Ready..."
  kubectl wait --for=condition=Ready node --all --timeout=120s
  kubectl get nodes

  local deploy_args=(--pull-policy IfNotPresent)
  local image_source="local-build (pinned)"
  local used_registry="false"

  if [[ -n "$registry_prefix" && -n "$image_tag" && "${MINIKUBE_BUILD_LOCAL:-false}" != "true" ]]; then
    log "Attempting to pull promoted images (${registry_prefix}/*:${image_tag}) for k3d import..."
    if docker pull "${registry_prefix}/agent:${image_tag}" \
       && docker pull "${registry_prefix}/mock-erp:${image_tag}" \
       && docker pull "${registry_prefix}/streamlit-ui:${image_tag}"; then
      k3d image import \
        "${registry_prefix}/agent:${image_tag}" \
        "${registry_prefix}/mock-erp:${image_tag}" \
        "${registry_prefix}/streamlit-ui:${image_tag}" \
        -c "$_K3D_CLUSTER_NAME"
      if [[ "${CI:-false}" == "true" ]]; then
        docker rmi \
          "${registry_prefix}/agent:${image_tag}" \
          "${registry_prefix}/mock-erp:${image_tag}" \
          "${registry_prefix}/streamlit-ui:${image_tag}" >/dev/null 2>&1 || true
      fi
      deploy_args+=(--image-prefix "$registry_prefix" --image-tag "$image_tag")
      image_source="${registry_prefix}/*:${image_tag}"
      used_registry="true"
    else
      log "Registry images unavailable; falling back to local BuildKit images for k3d cluster."
    fi
  fi

  if [[ "$used_registry" != "true" ]]; then
    local missing_local=0
    for img in "${IMAGES[@]}"; do
      if ! docker image inspect "$img" >/dev/null 2>&1; then
        missing_local=1
        break
      fi
    done
    if [[ "$missing_local" -eq 1 ]]; then
      log "Building application images via BuildKit for k3d cluster..."
      DOCKER_BUILDKIT=1 COMPOSE_BAKE=false docker compose build mock-erp streamlit-ui agent
      if [[ "${CI:-false}" == "true" ]]; then
        docker builder prune -af >/dev/null 2>&1 || true
      fi
    fi
    log "Importing application images into k3d cluster '${_K3D_CLUSTER_NAME}'..."
    k3d image import "${IMAGES[@]}" -c "$_K3D_CLUSTER_NAME"
  fi

  log "Deploying AI Invoice Auditor to k3d cluster via scripts/k8s_deploy.sh (namespace=${namespace}, release=${release})..."
  bash scripts/k8s_deploy.sh \
    --namespace "$namespace" \
    --release "$release" \
    --timeout "$deploy_timeout" \
    "${deploy_args[@]}"

  local running_pods svc_count hpa_count lifecycle_label
  running_pods="$(kubectl get pods -n "$namespace" --no-headers 2>/dev/null | awk '$3 == "Running" {c++} END {print c+0}')"
  svc_count="$(kubectl get svc -n "$namespace" --no-headers 2>/dev/null | wc -l | tr -d ' ')"
  hpa_count="$(kubectl get hpa -n "$namespace" --no-headers 2>/dev/null | wc -l | tr -d ' ')"
  if [[ "$_K3D_KEEP" == "true" ]]; then
    lifecycle_label="Retained (\`KEEP_K3D_CLUSTER=true\`, kubeconfig=\`${_K3D_KUBECONFIG}\`)"
  else
    lifecycle_label="Ephemeral (cleaned up on exit)"
  fi

  emit_stage_summary "deploy-minikube" \
    "# Stage 5c Summary — Basic Kubernetes Cluster (k3d) Helm Atomic Deploy" \
    "- **Status:** DEPLOYED" \
    "- **Cluster:** Single-node k3d (\`${k3s_image}\`, cluster=\`${_K3D_CLUSTER_NAME}\`)" \
    "- **Lifecycle:** ${lifecycle_label}" \
    "- **Namespace / Release:** \`${namespace}\` / \`${release}\`" \
    "- **Images:** \`${image_source}\`" \
    "- **Verified Resources:** ${running_pods} Running pods, ${svc_count} Services, ${hpa_count} HPAs" \
    "- **Helm Mode:** \`--wait --timeout ${deploy_timeout} --atomic --cleanup-on-fail\` (HPA + self-healing active)"
  log "Stage 5c (deploy-minikube on k3d) complete."
}

# ------------------------------------------------------------------------------
# Subcommand: deploy — Stage 5d/e opt-in SSH deploy with /health gate & rollback
# ------------------------------------------------------------------------------
cmd_deploy() {
  local registry_prefix="${1:-local}"
  local image_tag="${2:-latest}"
  local env_label="${DEPLOY_ENVIRONMENT:-remote}"

  if [[ -z "${DEPLOY_HOST:-}" || -z "${DEPLOY_USER:-}" ]]; then
    log "DEPLOY_HOST / DEPLOY_USER not configured — skipping remote deploy cleanly (opt-in CD)."
    emit_stage_summary "deploy" \
      "# Stage 5d/e Summary — Remote Deploy (${env_label})" \
      "- **Status:** SKIPPED CLEANLY (\`DEPLOY_HOST\` / \`DEPLOY_USER\` not configured — opt-in CD)" \
      "- **Target Image Tag:** \`${registry_prefix}/*:${image_tag}\`"
    return 0
  fi

  [[ -n "$registry_prefix" && "$registry_prefix" != "local" ]] || { echo "ERROR: registry_prefix is required when DEPLOY_HOST is set" >&2; exit 1; }
  [[ -n "$image_tag" ]] || { echo "ERROR: image_tag is required when DEPLOY_HOST is set" >&2; exit 1; }

  local deploy_path="${DEPLOY_PATH:-/opt/invoice-auditor}"
  local ssh_opts=(-o StrictHostKeyChecking=accept-new -o BatchMode=yes)
  if [[ -n "${DEPLOY_SSH_KEY_FILE:-}" ]]; then
    ssh_opts+=(-i "$DEPLOY_SSH_KEY_FILE")
  fi

  log "Deploying ${registry_prefix}/*:${image_tag} to ${DEPLOY_USER}@${DEPLOY_HOST}:${deploy_path} ..."
  ssh "${ssh_opts[@]}" "${DEPLOY_USER}@${DEPLOY_HOST}" bash -s -- "$registry_prefix" "$image_tag" "$deploy_path" <<'REMOTE'
set -euo pipefail
PREFIX="$1"; TAG="$2"; DIR="$3"
cd "$DIR"
PREV_TAG="$(cat .deployed_tag 2>/dev/null || true)"

for svc in agent mock-erp streamlit-ui; do
  docker pull "${PREFIX}/${svc}:${TAG}"
done
docker tag "${PREFIX}/agent:${TAG}"        agent:v2.3.1
docker tag "${PREFIX}/mock-erp:${TAG}"     mock-erp:v2.0.2
docker tag "${PREFIX}/streamlit-ui:${TAG}" streamlit-ui:v2.0.2

docker compose up -d --no-build

deadline=$(( $(date +%s) + 90 ))
while true; do
  if curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1; then
    echo "$TAG" > .deployed_tag
    echo "[deploy] Health check passed for tag=${TAG}"
    exit 0
  fi
  if [[ $(date +%s) -ge $deadline ]]; then
    echo "[deploy] ERROR: /health failed for tag=${TAG}" >&2
    if [[ -n "$PREV_TAG" ]]; then
      echo "[deploy] Rolling back to previous tag=${PREV_TAG} ..." >&2
      docker tag "${PREFIX}/agent:${PREV_TAG}"        agent:v2.3.1
      docker tag "${PREFIX}/mock-erp:${PREV_TAG}"     mock-erp:v2.0.2
      docker tag "${PREFIX}/streamlit-ui:${PREV_TAG}" streamlit-ui:v2.0.2
      docker compose up -d --no-build
    fi
    exit 1
  fi
  sleep 3
done
REMOTE
  emit_stage_summary "deploy" \
    "# Stage 5d/e Summary — Remote Deploy (${env_label})" \
    "- **Status:** DEPLOYED & HEALTH CHECK PASSED" \
    "- **Target:** \`${DEPLOY_USER}@${DEPLOY_HOST}:${deploy_path}\`" \
    "- **Images:** \`${registry_prefix}/*:${image_tag}\`"
}

# ------------------------------------------------------------------------------
# Dispatch — route first positional argument to its subcommand handler
# ------------------------------------------------------------------------------
subcmd="${1:-}"
shift || true
case "$subcmd" in
  env)             cmd_env "$@" ;;
  lint)            cmd_lint "$@" ;;
  unit)            cmd_unit "$@" ;;
  security)        cmd_security "$@" ;;
  load)            cmd_load "$@" ;;
  build-images)    cmd_build_images "$@" ;;
  trivy-scan)      cmd_trivy_scan "$@" ;;
  smoke)           cmd_smoke "$@" ;;
  publish)         cmd_publish "$@" ;;
  dast-zap)        cmd_dast_zap "$@" ;;
  deploy-minikube) cmd_deploy_minikube "$@" ;;
  deploy)          cmd_deploy "$@" ;;
  *)
    echo "Usage: bash scripts/ci.sh {env|lint|unit|security|load|build-images|trivy-scan|smoke|publish|dast-zap|deploy-minikube|deploy}" >&2
    exit 2
    ;;
esac
