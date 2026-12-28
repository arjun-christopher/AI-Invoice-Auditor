# Kubernetes Deployment (Helm), Basic Auto-Scaling & Container Self-Healing

> **Implementation Status:** **IMPLEMENTED & VERIFIED** (Helm v2 Chart — Basic CI/CD `k3d` Cluster, Minikube & Cloud Kubernetes Ready)
> **Helm Chart:** [helm/](../../helm/) · **Deploy Helper:** [scripts/k8s_deploy.sh](../../scripts/k8s_deploy.sh) · **CI/CD Stage 5c:** [.github/workflows/cicd.yml](../../.github/workflows/cicd.yml) (`deploy-minikube`) · **Automated Tests:** [tests/unit/test_kubernetes_manifests.py](../../tests/unit/test_kubernetes_manifests.py)

---

## 1. Overview & Architecture

AI Invoice Auditor deploys to Kubernetes (Minikube or managed EKS/GKE/AKS clusters) through a single self-contained **Helm v2 chart** ([helm/](../../helm/)) with:
- **Zero application code changes:** ClusterIP Services match Docker Compose hostnames (`postgres`, `qdrant`, `redis`, `mock-erp`, `agent`, `streamlit-ui`) through CoreDNS, and Streamlit UI is exposed on `NodePort 30501 -> 8501`.
- **Basic Horizontal Auto-Scaling (HPA):** `autoscaling/v2` HorizontalPodAutoscalers automatically scale stateless workloads (`agent`, `mock-erp`, `streamlit-ui`) based on CPU and memory utilization.
- **Automatic Container Self-Healing & Atomic Helm Rollback:**
  1. **Runtime Self-Healing:** Every workload sets `restartPolicy: Always`, `startupProbe`, `readinessProbe`, and `livenessProbe`. When a container crashes, hangs, or fails health checks, Kubernetes immediately stops routing traffic to the failing pod and automatically deploys a healthy replacement container. Stateless deployments enforce `strategy: RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`) and `minReadySeconds: 10` so a new healthy container is verified before terminating an old one.
  2. **Helm Atomic Rollback:** Every Helm upgrade runs with `--wait --timeout 5m --atomic --cleanup-on-fail`. If a newly deployed container fails readiness/liveness checks during an upgrade, Helm automatically rolls back to the last known healthy release revision.

```mermaid
flowchart TB
    USER["Auditor Browser / API Client"]
    UI_SVC["Service: streamlit-ui<br/>NodePort 30501 -> 8501"]

    subgraph NS["Namespace: invoice-auditor-staging (Helm Release: invoice-auditor)"]
        subgraph APP["Auto-Scaled & Self-Healing Deployments (HPA + RollingUpdate maxUnavailable=0)"]
            UI["Deployment: streamlit-ui<br/>HPA: 1..3 (70% CPU / 80% RAM)<br/>Probes: /_stcore/health"]
            AG["Deployment: agent<br/>HPA: 1..4 (70% CPU / 80% RAM)<br/>Probes: /health/live & /health"]
            ERP["Deployment: mock-erp<br/>HPA: 1..4 (70% CPU / 80% RAM)<br/>Probes: /health"]
        end

        subgraph DATA["Core Data Workloads (Self-Healing Probes + restartPolicy: Always)"]
            PG[("Deployment: postgres (postgres:16)<br/>:5432 · pg_isready probes")]
            QD[("Deployment: qdrant (v1.17.1)<br/>:6333/:6334 · /readyz & /healthz")]
            RD[("Deployment: redis (redis:7)<br/>:6379 · 256MB LRU · redis-cli ping")]
        end

        CM["ConfigMap: invoice-auditor-config"]
        SEC["Secret: invoice-auditor-secrets<br/>(from .env or CI/external secrets)"]
    end

    USER --> UI_SVC --> UI
    UI --> AG & ERP
    UI -.-> PG
    AG --> ERP & PG & QD & RD
    ERP --> PG
    CM -.-> APP & PG
    SEC -.-> APP & PG
```

---

## 2. Helm Chart Structure (`helm/`)

```text
helm/
├── Chart.yaml                  # Helm v2 application chart (version 0.1.0, appVersion 2.3.1)
├── values.yaml                 # Configurable images, replicas, services, resources, env, selfHealing & HPA
└── templates/
    ├── configmap.yaml          # Non-secret env vars (`invoice-auditor-config`)
    ├── deployment.yaml         # 6 hardened Deployments with probes, restartPolicy: Always & RollingUpdate
    ├── service.yaml            # Parameterized ClusterIP Services + NodePort 30501 for streamlit-ui
    └── hpa.yaml                # Basic autoscaling/v2 HPAs for agent, mock-erp & streamlit-ui
```

### Key Configuration (`helm/values.yaml`)

| Section | Defaults | Purpose |
|---|---|---|
| `images.*` | `agent:v2.3.1`, `mock-erp:v2.0.2`, `streamlit-ui:v2.0.2`, `postgres:16`, `qdrant/qdrant:v1.17.1`, `redis:7` | Pinned image repositories, tags, and `pullPolicy: IfNotPresent` (override via `--set` for GHCR or private registries) |
| `imagePullSecrets` | `[]` | Attach private registry pull secrets (e.g. `--set imagePullSecrets[0]=ghcr-registry-secret`) |
| `service.*` | Internal `ClusterIP`; `streamlit-ui` `NodePort 30501 -> 8501` | Fully parameterized service types and ports |
| `selfHealing` | `restartPolicy: Always`, `minReadySeconds: 10`, `maxUnavailable: 0`, `maxSurge: 1` | Guarantees zero-downtime replacement and automatic healthy container recovery |
| `autoscaling` | `enabled: true` — `agent` (`1..4`), `mock-erp` (`1..4`), `streamlit-ui` (`1..3`) at `70%` CPU / `80%` RAM | Basic built-in HorizontalPodAutoscaler (toggle with `--set autoscaling.enabled=false`) |
| `env` | CoreDNS URLs, model routing, `LOG_COLLECTOR_ENABLED=false`, `METRICS_ENABLED=true`, MCP/A2A/Guardrails flags | Rendered once into `ConfigMap/invoice-auditor-config` with zero duplicated env keys |

---

## 3. Security Hardening (Trivy IaC: 0 HIGH / 0 CRITICAL)

All 4 Helm templates pass **`trivy config --severity HIGH,CRITICAL --exit-code 1 ./helm`** with **0 findings**:
- **Non-Root & Read-Only Root Filesystem:** `runAsNonRoot: true`, explicit non-root `runAsUser`/`runAsGroup`/`fsGroup`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `seccompProfile.type: RuntimeDefault`.
- **No ServiceAccount Token Automount:** `automountServiceAccountToken: false` on every pod.
- **No Host Docker Socket or `hostPath`:** `LOG_COLLECTOR_ENABLED=false` in Kubernetes; logs stream natively to `kubectl logs`.
- **Pinned Immutable Tags:** Zero `:latest` tags across all 6 containers.
- **Runtime Secrets Outside Git:** Secrets are injected at deploy time via `Secret/invoice-auditor-secrets` (created from `.env` locally or external secret managers in cloud clusters).

---

## 4. Basic Auto-Scaling & Container Failure Self-Healing

### 4.1 Basic HorizontalPodAutoscaler (`helm/templates/hpa.yaml`)

Requires standard Kubernetes `metrics-server` (`minikube addons enable metrics-server` locally; pre-installed on EKS/GKE/AKS):

| Deployment | HPA Name | Min Replicas | Max Replicas | CPU Target | Memory Target |
|---|---|---:|---:|---:|---:|
| `agent` | `agent-hpa` | `1` | `4` | `70%` | `80%` |
| `mock-erp` | `mock-erp-hpa` | `1` | `4` | `70%` | `80%` |
| `streamlit-ui` | `streamlit-ui-hpa` | `1` | `3` | `70%` | `80%` |

### 4.2 Automatic Healthy Container Replacement

| Failure Scenario | Automatic Recovery Behavior |
|---|---|
| **Container process crashes or exits** | Kubelet restarts the container immediately (`restartPolicy: Always`); Kubernetes Deployment controller guarantees desired healthy replica count. |
| **Container hangs / deadlocks** | `livenessProbe` (`/health/live`, `/health`, `/_stcore/health`, `pg_isready`, `redis-cli ping`, `/healthz`) fails after threshold -> kubelet kills the unhealthy container and starts a fresh healthy container automatically. |
| **Pod is deleted or node fails** | Deployment ReplicaSet immediately schedules and deploys a new healthy pod; `readinessProbe` gates Service routing until the replacement passes health checks. |
| **Bad image / broken config pushed via Helm** | `helm upgrade --install --wait --timeout 5m --atomic --cleanup-on-fail` detects probe failure and **automatically rolls back** to the previous healthy Helm release revision. |

---

## 5. Step-by-Step Deployment Guide (Minikube & Helm)

### 5.1 Local Minikube Deployment (Persistent Cluster Visible in Docker)

```bash
# 1. Start Minikube and enable metrics-server (for basic HPA auto-scaling)
#    Native Linux Docker Engine (recommended, >= 8 GB RAM):
minikube start --driver=docker --cpus=4 --memory=6144
#    Docker Desktop with <= 4 GB VM allocation:
# minikube start --driver=docker --cpus=2 --memory=3072
minikube addons enable metrics-server

# 2a. Fast path if images are already built on your host Docker daemon: load & deploy
for img in mock-erp:v2.0.2 streamlit-ui:v2.0.2 agent:v2.3.1 postgres:16 qdrant/qdrant:v1.17.1 redis:7; do
  minikube image load "$img"
done
bash scripts/k8s_deploy.sh

# 2b. Or build images directly inside Minikube's Docker daemon and deploy with Helm (--atomic)
bash scripts/k8s_deploy.sh --build-local

# Or run the exact Helm commands manually:
eval "$(minikube docker-env)"
DOCKER_BUILDKIT=1 docker build -t mock-erp:v2.0.2 -f mock_erp/Dockerfile ./mock_erp
DOCKER_BUILDKIT=1 docker build -t streamlit-ui:v2.0.2 -f streamlit_ui/Dockerfile ./streamlit_ui
DOCKER_BUILDKIT=1 docker build -t agent:v2.3.1 -f core_agents/Dockerfile .

kubectl create namespace invoice-auditor-staging --dry-run=client -o yaml | kubectl apply -f -
kubectl create secret generic invoice-auditor-secrets \
  --from-env-file=.env \
  --namespace invoice-auditor-staging \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap postgres-initdb --from-file=deploy/postgres/initdb/ \
  --namespace invoice-auditor-staging --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap erp-seed-data --from-file=data/ERP_mockdata/ \
  --namespace invoice-auditor-staging --dry-run=client -o yaml | kubectl apply -f -

helm upgrade --install invoice-auditor ./helm \
  --namespace invoice-auditor-staging \
  --create-namespace \
  --set images.agent.pullPolicy=IfNotPresent \
  --set images.mockErp.pullPolicy=IfNotPresent \
  --set images.streamlitUi.pullPolicy=IfNotPresent \
  --wait --timeout 5m --atomic --cleanup-on-fail

# 3. Verify pods, services, HPAs, and Helm history
kubectl get pods,svc,hpa -n invoice-auditor-staging
helm history invoice-auditor -n invoice-auditor-staging

# 4. Access Streamlit UI via NodePort 30501
minikube service streamlit-ui -n invoice-auditor-staging --url
```

### 5.2 Deploying Promoted Registry Images (GitHub Container Registry — GHCR)

```bash
# Optional: create pull secret for private GHCR packages
kubectl create secret docker-registry ghcr-registry-secret \
  --docker-server=ghcr.io \
  --docker-username=<github-user> \
  --docker-password=<ghcr-pat> \
  --namespace invoice-auditor-staging \
  --dry-run=client -o yaml | kubectl apply -f -

# Deploy exact CI-scanned SHA tag using the helper script
bash scripts/k8s_deploy.sh \
  --namespace invoice-auditor-staging \
  --image-prefix ghcr.io/<owner>/<repo> \
  --image-tag sha-abc1234 \
  --pull-policy Always
```

### 5.3 Basic Cluster at the End of CI/CD (`KUBECONFIG` / `k3d` / Minikube)

At the end of the GitHub Actions CI/CD pipeline (Stage 5c, `deploy-minikube` in [`.github/workflows/cicd.yml`](../../.github/workflows/cicd.yml)), `scripts/ci.sh deploy-minikube` automatically deploys and verifies the full Helm chart using the following priority order:

1. **Persistent Cluster via `KUBECONFIG` / `KUBECONFIG_B64` (Visible After CI):** Set a GitHub Actions Secret `KUBECONFIG` or base64-encoded `KUBECONFIG_B64` (`kubectl config view --raw --flatten | base64 -w0`) pointing to a running Docker Desktop, Minikube, or cloud cluster. CI deploys directly into that cluster via `scripts/k8s_deploy.sh` and leaves it running after the pipeline ends.
2. **Active Minikube Cluster:** If `minikube` is already running on the runner/host, it deploys directly to Minikube.
3. **Basic Single-Node `k3d` Cluster (Default Fallback):** Otherwise, it creates a lightweight single-node `k3d` cluster (`rancher/k3s:v1.31.4-k3s1`, `--servers 1 --agents 0 --disable=traefik`, with `metrics-server` built in), imports the 3 app images (pulled from GHCR `ghcr.io/<owner>/<repo>` when available, or built locally via BuildKit), deploys `./helm` via `scripts/k8s_deploy.sh` (`--wait --timeout 5m --atomic --cleanup-on-fail`), logs Running pods/Services/HPAs/Helm history into `outputs/ci/summary-deploy-minikube.md` and `$GITHUB_STEP_SUMMARY`, and deletes the ephemeral cluster cleanly in an `EXIT` trap. For local runs where you want the `k3d` cluster to stay running and visible in Docker Desktop, set `KEEP_K3D_CLUSTER=true`.
4. **Clean Offline Fallback:** If none of `KUBECONFIG`, active Minikube, or `k3d`/`kubectl`/`helm`/`docker` is available, it skips cleanly (`exit 0`) and records `SKIPPED CLEANLY` in `outputs/ci/summary-deploy-minikube.md`.

> **Why CI's default `k3d` cluster is temporary after a job ends:** By default, `scripts/ci.sh deploy-minikube` deletes its ephemeral `k3d` cluster in an `EXIT` trap when Stage 5c finishes (and GitHub-hosted runner VMs are destroyed after each job). To keep a persistent cluster running on your host, start Minikube locally on your self-hosted runner (Section 5.1 — automatically detected by Path 2), run `KEEP_K3D_CLUSTER=true bash scripts/ci.sh deploy-minikube`, or configure `KUBECONFIG` / `KUBECONFIG_B64` in GitHub Actions Secrets pointing to your running cluster.

```bash
# Default ephemeral k3d deploy (or active Minikube if running)
bash scripts/ci.sh deploy-minikube

# Keep the local k3d cluster running so it stays visible in Docker Desktop
KEEP_K3D_CLUSTER=true bash scripts/ci.sh deploy-minikube
# Inspect & delete later:
export KUBECONFIG=/tmp/k3d-ci-invoice-auditor.yaml
kubectl get pods,svc,hpa -n invoice-auditor-staging
k3d cluster delete ci-invoice-auditor

# Deploy into an existing persistent cluster (Docker Desktop Kubernetes / Minikube / cloud)
KUBECONFIG=~/.kube/config bash scripts/ci.sh deploy-minikube
```

### 5.4 Offline Dry-Run & Security Verification (Zero Cluster Required)

```bash
helm lint ./helm
helm template invoice-auditor ./helm >/dev/null
bash scripts/k8s_deploy.sh --dry-run
trivy config --severity HIGH,CRITICAL --exit-code 1 ./helm
pytest -v tests/unit/test_kubernetes_manifests.py
```

### 5.5 Verifying Auto-Scaling & Container Self-Healing on Minikube

```bash
# 1. Watch HPA scaling status
kubectl get hpa -n invoice-auditor-staging -w

# 2. Simulate a container failure by deleting a running pod -> Kubernetes automatically deploys a healthy replacement
kubectl delete pod -l app=mock-erp -n invoice-auditor-staging
kubectl get pods -l app=mock-erp -n invoice-auditor-staging -w

# 3. Verify Helm atomic rollback on a bad image tag (auto-reverts to previous healthy revision)
helm upgrade invoice-auditor ./helm -n invoice-auditor-staging \
  --set images.mockErp.tag=nonexistent-bad-tag \
  --wait --timeout 2m --atomic --cleanup-on-fail || true
helm history invoice-auditor -n invoice-auditor-staging
```

---

## 6. Docker Compose vs. Helm Coverage & Service Role Matrix

### 6.1 What Is Managed by Helm vs. Left Out

| Category | Services | Managed in `helm/`? | Notes |
|---|---|---|---|
| **Core 6 (Mandatory)** | `postgres`, `qdrant`, `redis`, `mock-erp`, `agent`, `streamlit-ui` | **Yes (6/6)** | Matching pinned images, CoreDNS names, health probes, resource limits, and non-root hardening |
| **Optional Compose Profiles** | `ollama` (`--profile ollama`), `prometheus` & `grafana` (`--profile observability`) | **No (0/3)** | Intentionally omitted (`OLLAMA_AUTO_SETUP=false`; `METRICS_ENABLED=true` so cluster Prometheus can scrape `/metrics`) |
| **Host Log Collector** | `integrations/log_collector.py` (`/var/run/docker.sock`) | **Disabled** | `LOG_COLLECTOR_ENABLED=false` in Kubernetes; container logs stream natively via `kubectl logs` |
| **External Cloud Add-Ons** | AWS Bedrock, Langfuse Cloud, Lakera Guard v2, IMAP / Email Webhooks | **External (HTTPS)** | Consumed over outbound HTTPS using runtime Secrets, not deployed inside the cluster |

### 6.2 How the 6 Managed Services Are Treated (Equal Baseline vs. Role Differentiation)

- **Applied equally across all 6 services:** Non-root security contexts (`runAsNonRoot: true`, read-only root FS, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, `automountServiceAccountToken: false`), `restartPolicy: Always`, `startup`/`readiness`/`liveness` probes, and explicit CPU/memory `requests` & `limits`.
- **Differentiated by architectural role:**

| Aspect | Stateless App Services (`agent`, `mock-erp`, `streamlit-ui`) | Data / Cache Services (`postgres`, `qdrant`, `redis`) |
|---|---|---|
| **Auto-Scaling ([hpa.yaml](../../helm/templates/hpa.yaml))** | Basic HPA enabled (`agent` `1..4`, `mock-erp` `1..4`, `streamlit-ui` `1..3`) | Fixed `replicas: 1`, no HPA (single-node stores require clustering before horizontal scaling) |
| **Rollout Strategy** | `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`, `minReadySeconds: 10`) | `Recreate` (`postgres`, `qdrant`) / default (`redis`) |
| **Network Exposure ([service.yaml](../../helm/templates/service.yaml))** | `streamlit-ui` = `NodePort 30501`; `agent` & `mock-erp` = `ClusterIP` | All internal `ClusterIP` |
| **Env / Secret Injection** | `envFrom` shared `invoice-auditor-config` + `invoice-auditor-secrets` | `postgres` receives only its explicit DB keys via `secretKeyRef`/`configMapKeyRef`; `qdrant` & `redis` receive none |

---

## 7. Current Gaps & Future Work

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Durable Storage for Data Stores** | `postgres` and `qdrant` use ephemeral `emptyDir: {}` volumes (data resets if a pod is replaced). | Migrate `postgres` and `qdrant` to `StatefulSet` + `PersistentVolumeClaim` (or point to managed RDS/Qdrant Cloud in production). |
| **Shared Storage for Multi-Replica `agent`** | Each `agent` pod mounts its own local `emptyDir` for `/data` and `/outputs/reports`, so HPA replicas do not share uploaded files or generated reports. | Mount a `ReadWriteMany` PVC or move invoice/report artifacts to S3-compatible object storage (S3 / MinIO). |
| **Per-Service Least-Privilege Secrets** | `agent`, `mock-erp`, and `streamlit-ui` share one `invoice-auditor-secrets` Secret via `envFrom`. | Split into per-service Secrets (`agent-secrets`, `erp-secrets`, `ui-secrets`) or use External Secrets Operator with explicit `secretKeyRef`. |
| **Ingress, TLS & Network Isolation** | `streamlit-ui` is exposed via `NodePort 30501` with no `Ingress`, TLS, `NetworkPolicy`, or `PodDisruptionBudget`. | Add optional `ingress.yaml` (TLS via `cert-manager`), default-deny `NetworkPolicy` templates, and `PodDisruptionBudget` (`minAvailable: 1`) for app tiers. |
| **Optional Observability & Ollama Add-Ons** | `prometheus`, `grafana`, and `ollama` Compose profiles are excluded from `helm/`. | Add optional `ServiceMonitor` templates (`kube-prometheus-stack`) for `/metrics` scraping and an opt-in `ollama.enabled` Deployment value for air-gapped clusters. |
