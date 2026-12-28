#!/usr/bin/env bash
# ==============================================================================
# AI Invoice Auditor — Kubernetes Helm Deployment Helper (Minikube / Cloud)
# ==============================================================================
# Deploys the AI Invoice Auditor Helm chart (`./helm`) with basic HPA auto-scaling
# and automatic self-healing container recovery (liveness/readiness/startup probes,
# RollingUpdate maxUnavailable=0, and Helm `--atomic --cleanup-on-fail` rollback).
#
# Usage:
#   bash scripts/k8s_deploy.sh                               # Deploy to Minikube (invoice-auditor-staging)
#   bash scripts/k8s_deploy.sh --build-local                 # Build images inside Minikube Docker daemon + deploy
#   bash scripts/k8s_deploy.sh --image-prefix ghcr.io/org/invoice-auditor --image-tag sha-abc1234
#   bash scripts/k8s_deploy.sh --dry-run                     # Run `helm lint` + `helm template` with zero cluster writes
# ==============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

NAMESPACE="invoice-auditor-staging"
RELEASE="invoice-auditor"
CHART_DIR="./helm"
ENV_FILE=".env"
SKIP_SECRETS="false"
BUILD_LOCAL="false"
DRY_RUN="false"
WAIT_ROLLOUT="true"
TIMEOUT="5m"
IMAGE_PREFIX=""
IMAGE_TAG=""
PULL_POLICY="IfNotPresent"
ENABLE_AUTOSCALING="true"

usage() {
  cat <<'EOF'
Usage: bash scripts/k8s_deploy.sh [options]

Options:
  --namespace <name>       Target Kubernetes namespace (default: invoice-auditor-staging)
  --release <name>         Helm release name (default: invoice-auditor)
  --env-file <path>        Path to .env file for runtime Secret (default: .env)
  --skip-secrets           Skip creating invoice-auditor-secrets (e.g. ExternalSecrets)
  --build-local            Build custom images inside Minikube's Docker daemon before deploying
  --image-prefix <prefix>  Registry prefix for promoted images (e.g. ghcr.io/org/invoice-auditor)
  --image-tag <tag>        Image tag for promoted images (e.g. sha-1234567 or v1.0.0)
  --pull-policy <policy>   Image pullPolicy (default: IfNotPresent)
  --disable-autoscaling    Disable HorizontalPodAutoscaler resources
  --timeout <duration>     Helm --wait/--atomic timeout (default: 5m)
  --dry-run                Validate chart with `helm lint` and `helm template` only
  --no-wait                Deploy without --wait / --atomic blocking
  -h, --help               Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --namespace)           NAMESPACE="$2"; shift 2 ;;
    --release)             RELEASE="$2"; shift 2 ;;
    --env-file)            ENV_FILE="$2"; shift 2 ;;
    --skip-secrets)        SKIP_SECRETS="true"; shift ;;
    --build-local)         BUILD_LOCAL="true"; shift ;;
    --image-prefix)        IMAGE_PREFIX="$2"; shift 2 ;;
    --image-tag)           IMAGE_TAG="$2"; shift 2 ;;
    --pull-policy)         PULL_POLICY="$2"; shift 2 ;;
    --disable-autoscaling) ENABLE_AUTOSCALING="false"; shift ;;
    --timeout)             TIMEOUT="$2"; shift 2 ;;
    --dry-run)             DRY_RUN="true"; shift ;;
    --no-wait)             WAIT_ROLLOUT="false"; shift ;;
    -h|--help)             usage; exit 0 ;;
    *)                     echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

log() {
  printf '[k8s-helm] %s\n' "$*"
}

command -v helm >/dev/null 2>&1 || {
  echo "ERROR: helm CLI is required on PATH." >&2
  exit 1
}

# Build Helm --set overrides cleanly
HELM_SET_ARGS=(
  --set "autoscaling.enabled=${ENABLE_AUTOSCALING}"
  --set "images.agent.pullPolicy=${PULL_POLICY}"
  --set "images.mockErp.pullPolicy=${PULL_POLICY}"
  --set "images.streamlitUi.pullPolicy=${PULL_POLICY}"
)

if [[ -n "$IMAGE_PREFIX" && -n "$IMAGE_TAG" ]]; then
  HELM_SET_ARGS+=(
    --set "images.agent.repository=${IMAGE_PREFIX}/agent"
    --set "images.agent.tag=${IMAGE_TAG}"
    --set "images.mockErp.repository=${IMAGE_PREFIX}/mock-erp"
    --set "images.mockErp.tag=${IMAGE_TAG}"
    --set "images.streamlitUi.repository=${IMAGE_PREFIX}/streamlit-ui"
    --set "images.streamlitUi.tag=${IMAGE_TAG}"
  )
fi

if [[ "$DRY_RUN" == "true" ]]; then
  log "Dry-run: linting and rendering Helm chart '${CHART_DIR}'..."
  helm lint "$CHART_DIR" "${HELM_SET_ARGS[@]}"
  helm template "$RELEASE" "$CHART_DIR" --namespace "$NAMESPACE" "${HELM_SET_ARGS[@]}" >/dev/null
  log "Helm dry-run lint & template succeeded."
  exit 0
fi

command -v kubectl >/dev/null 2>&1 || {
  echo "ERROR: kubectl CLI is required on PATH." >&2
  exit 1
}

# Optional: build local images directly inside Minikube's Docker daemon
if [[ "$BUILD_LOCAL" == "true" ]]; then
  command -v minikube >/dev/null 2>&1 || {
    echo "ERROR: minikube CLI is required for --build-local." >&2
    exit 1
  }
  log "Checking Minikube cluster status..."
  minikube status
  kubectl get nodes
  log "Building custom images inside Minikube Docker daemon..."
  # shellcheck disable=SC2046
  eval "$(minikube docker-env)"
  DOCKER_BUILDKIT=1 docker build -t mock-erp:v2.0.2 -f mock_erp/Dockerfile ./mock_erp
  DOCKER_BUILDKIT=1 docker build -t streamlit-ui:v2.0.2 -f streamlit_ui/Dockerfile ./streamlit_ui
  DOCKER_BUILDKIT=1 docker build -t agent:v2.3.1 -f core_agents/Dockerfile .
fi

# Step 1: Idempotently create namespace
log "Ensuring namespace '${NAMESPACE}' exists..."
kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f -

# Step 2: Idempotently create runtime Secret from .env (unless --skip-secrets)
if [[ "$SKIP_SECRETS" != "true" ]]; then
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "ERROR: Secret source file '${ENV_FILE}' not found. Copy .env.example or pass --skip-secrets." >&2
    exit 1
  fi
  log "Syncing Secret/invoice-auditor-secrets from '${ENV_FILE}' into namespace '${NAMESPACE}'..."
  kubectl create secret generic invoice-auditor-secrets \
    --from-env-file="$ENV_FILE" \
    --namespace "$NAMESPACE" \
    --dry-run=client -o yaml | kubectl apply -f -
fi

# Step 3: Idempotently sync PostgreSQL initdb & ERP seed ConfigMaps from single-source repo dirs
if [[ -d deploy/postgres/initdb ]]; then
  log "Syncing ConfigMap/postgres-initdb from deploy/postgres/initdb/..."
  kubectl create configmap postgres-initdb \
    --from-file=deploy/postgres/initdb/ \
    --namespace "$NAMESPACE" \
    --dry-run=client -o yaml | kubectl apply -f -
fi

if [[ -d data/ERP_mockdata ]]; then
  log "Syncing ConfigMap/erp-seed-data from data/ERP_mockdata/..."
  kubectl create configmap erp-seed-data \
    --from-file=data/ERP_mockdata/ \
    --namespace "$NAMESPACE" \
    --dry-run=client -o yaml | kubectl apply -f -
fi

# Step 4: Deploy with Helm (--atomic rolls back automatically if any container fails health checks)
HELM_WAIT_ARGS=()
if [[ "$WAIT_ROLLOUT" == "true" ]]; then
  HELM_WAIT_ARGS+=(--wait --timeout "$TIMEOUT" --atomic --cleanup-on-fail)
fi

log "Deploying Helm release '${RELEASE}' into namespace '${NAMESPACE}'..."
helm upgrade --install "$RELEASE" "$CHART_DIR" \
  --namespace "$NAMESPACE" \
  --create-namespace \
  "${HELM_SET_ARGS[@]}" \
  "${HELM_WAIT_ARGS[@]}"

# Step 5: Verify running pods, services, HPAs, and Helm release history
log "Verifying pods, services, HPAs, and Helm history in namespace '${NAMESPACE}'..."
kubectl get pods,svc,hpa --namespace "$NAMESPACE"
helm history "$RELEASE" --namespace "$NAMESPACE"
log "Helm Kubernetes deployment complete."
