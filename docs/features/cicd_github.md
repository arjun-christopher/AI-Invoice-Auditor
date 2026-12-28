# CI/CD Pipeline Guide (GitHub Actions)

> **Audience:** Developers, DevSecOps engineers, release managers, and evaluators.
> **Scope:** Complete DevSecOps CI/CD pipeline for **AI Invoice Auditor** on **GitHub Actions**, backed by one shared script ([scripts/ci.sh](../../scripts/ci.sh)), [tests/.coveragerc](../../tests/.coveragerc), and [scripts/run_tests.py](../../scripts/run_tests.py), with Helm atomic deployment to a basic Kubernetes cluster (`k3d` in CI / Minikube locally).
> **Related Guide:** [docs/features/testing_and_quality_assurance.md](testing_and_quality_assurance.md) (Verification Checks 1–6, containerization hygiene, and QA suites).

---

## 1. Pipeline Architecture (Zero Logic Duplication)

The GitHub Actions CI/CD workflow is auto-discovered under `.github/workflows/` and backed by **one shared execution script** ([scripts/ci.sh](../../scripts/ci.sh)) and [scripts/run_tests.py](../../scripts/run_tests.py):

| File | Role |
|---|---|
| **[scripts/ci.sh](../../scripts/ci.sh)** | **Single shared entrypoint** implementing all 12 pipeline subcommands (`env`, `lint`, `unit`, `security`, `load`, `build-images`, `trivy-scan`, `smoke`, `publish`, `dast-zap`, `deploy-minikube`, `deploy`) used identically by GitHub Actions and local developer verification. |
| **[.github/workflows/cicd.yml](../../.github/workflows/cicd.yml)** | **GitHub Actions** workflow auto-discovered under `.github/workflows/`: anti-duplicate `push` + `pull_request` + `schedule` + `workflow_dispatch` triggers, least-privilege `permissions`, `defaults.run.shell: bash`, PR-only `concurrency` cancellation (non-interruptible CD), `runs-on: self-hosted` with **`astral-sh/setup-uv@v7`** (`uv 0.8.0` + portable `python-build-standalone` CPython `3.11.13` compatible across Ubuntu 22.04/24.04/26.04+ and Windows), sudo-free `$HOME/.local/bin` CLI installs and per-job `$RUNNER_TEMP` venv isolation (also compatible with GitHub-hosted `ubuntu-24.04`), Helm lint/template, parallel Stage 2+3 `needs:` DAG, GitHub Step Summaries (`$GITHUB_STEP_SUMMARY`), Code Scanning SARIF uploads, GHCR (`ghcr.io`) publish + manifest verification, OWASP ZAP DAST, basic Kubernetes cluster (`k3d` / Minikube) Helm atomic deploy, and protected `production` Environment gate. |
| **[tests/.coveragerc](../../tests/.coveragerc)** | Branch coverage configuration scoping `pytest-cov` to core application modules (`core_agents`, `api`, `integrations`, `a2a_servers`, `mcp_servers`, `workflows`, `mock_erp`) with a **60%** CI minimum (`--cov-fail-under=60`). |

### Pipeline Dependency Graph

```mermaid
flowchart LR
    lint["1. lint-and-config<br/>(Ruff, Black --diff, Mypy,<br/>Compose, Helm lint/template)"]
    unit["2a. unit-and-ai-eval<br/>(pytest + >=60% cov +<br/>JUnit/Cobertura Artifacts)"]
    sast["2b. sast-and-supply-chain<br/>(Semgrep custom + OWASP,<br/>Trivy IaC/Secret/CVE, SARIF, RAI)"]
    load["2c. load-plan-check<br/>(Locust SLA burst)"]
    build["3a. build-and-verify-images<br/>(BuildKit + Check 5 +<br/>SBOM + Trivy)"]
    trivy["3b. trivy-scan<br/>(SARIF + Python severity<br/>summary + Code Scanning)"]
    smoke["4. live-stack-and-dast<br/>(8-container boot, Checks 1-6,<br/>Prometheus/Grafana + Locust)"]
    pub["5a. publish-images<br/>(GHCR ghcr.io +<br/>manifest inspect + SBOM)"]
    zap["5b. dast-zap<br/>(OWASP ZAP OpenAPI scan,<br/>JSON alert summary, soft-fail)"]
    mk["5c. deploy-minikube<br/>(Basic k3d / Minikube cluster +<br/>Helm --wait --atomic + HPA, soft-fail)"]
    stg["5d. deploy-staging<br/>(Opt-in SSH Compose deploy)"]
    prod["5e. deploy-production<br/>(Protected Environment approval gate)"]

    lint --> unit & sast & load & build
    build --> trivy
    unit & sast & load & build & trivy --> smoke
    smoke --> pub
    pub --> zap & mk & stg
    zap & mk & stg --> prod
```

---

## 2. Pipeline Stages, Jobs & Triggers

| Stage | Job | Shared Command | PR (`main`) | `main` | Tag `v*.*.*` | Nightly (`02:00 UTC`) |
|---|---|---|:---:|:---:|:---:|:---:|
| **1. Quality** | `lint-and-config` | `bash scripts/ci.sh lint` | Blocking | Blocking | Blocking | Yes |
| **2. Test & AppSec** *(parallel)* | `unit-and-ai-eval`<br>`sast-and-supply-chain`<br>`load-plan-check` | `bash scripts/ci.sh unit`<br>`bash scripts/ci.sh security`<br>`bash scripts/ci.sh load` | Blocking | Blocking | Blocking | Yes |
| **3. Build & Image Scan** *(parallel w/ S2)* | `build-and-verify-images`<br>`trivy-scan` | `bash scripts/ci.sh build-images --sbom-dir outputs/ci/sbom`<br>`bash scripts/ci.sh trivy-scan` | Blocking | Blocking | Blocking | Yes |
| **4. Live Stack & Smoke** | `live-stack-and-dast` | `bash scripts/ci.sh smoke` | Manual (`workflow_dispatch`) | Blocking | Blocking | Yes |
| **5a. Publish & Verify** | `publish-images` | `bash scripts/ci.sh publish <prefix> <tags...>` | — | Auto (`sha-*`, `<sha>`, `main`, `latest`) | Auto (`v*.*.*`, `sha-*`, `<sha>`) | — |
| **5b. OWASP ZAP DAST** | `dast-zap` | `bash scripts/ci.sh dast-zap` | — | Soft-fail | Soft-fail | — |
| **5c. Basic K8s Helm Deploy** | `deploy-minikube` | `bash scripts/ci.sh deploy-minikube <prefix> <tag>` | — | Auto *(soft-fail)* | Auto *(soft-fail)* | — |
| **5d. Staging Deploy** | `deploy-staging` | `bash scripts/ci.sh deploy <prefix> <tag>` | — | Auto *(opt-in)* | — | — |
| **5e. Production Deploy** | `deploy-production` | `bash scripts/ci.sh deploy <prefix> <tag>` | — | **Protected Environment Approval** *(after 5a–5d finish)* | **Protected Environment Approval** | — |

### Key Security, Quality & Reliability Highlights

1. **Lint, Format, Types & Helm Validation (`lint-and-config`):** Hardcodes all tool flags directly in `scripts/ci.sh` and `tests/unit/test_code_quality_and_typing.py` (keeping the repo root free of a `pyproject.toml`): repo-wide Ruff fatal/security checks across all 11 source targets (`--line-length 120 --target-version py311` + inline `--config` FastAPI/Pydantic immutable-call rules), **full default `ruff check` + `black --check --diff --line-length 120 --target-version py311`** across all 23 strict source & QA modules, **`mypy --python-version 3.11 --ignore-missing-imports --follow-imports=silent`** across all 18 strict core, gateway, MCP/A2A, LLM, config, and workflow modules, `docker compose config --quiet`, YAML/JSON schema checks, `helm lint ./helm`, `helm template invoice-auditor ./helm`, and `bash -n` on shell scripts.
2. **Unit Tests, OS OCR Deps & Coverage (`unit-and-ai-eval`):** Installs `tesseract-ocr`, `poppler-utils`, and `libmagic1`, runs the full unit/AI-eval/observability suite with `tests/.coveragerc` and `--cov-fail-under=60`, exports JUnit XML + Cobertura XML artifacts, and renders pass/fail/coverage metrics directly in the GitHub Actions Step Summary.
3. **Layered SAST & Supply-Chain Security (`sast-and-supply-chain`):** Runs blocking custom Semgrep rules (`tests/security/semgrep_rules.yaml`), optional advisory Semgrep OWASP/Python/FastAPI/Secrets rulesets (`p/python`, `p/owasp-top-ten`, `p/secrets`, `p/fastapi` when `SEMGREP_APP_TOKEN` secret is set), blocking Trivy IaC (`trivy config` across Dockerfiles, `compose.yaml`, and `helm/`), Trivy secret & CRITICAL CVE scans, Red-Team / RAI Guardrails tests, Helm static tests, archives all SARIF reports as downloadable job artifacts, and (when repository variable `ENABLE_CODE_SCANNING=true` is set) uploads each SARIF report individually to GitHub Security → Code Scanning via `github/codeql-action/upload-sarif@v4` under its own unique category (`semgrep-sast`, `trivy-iac`, `trivy-secrets`, `trivy-vulns`).
4. **Isolated `DOCKER_CONFIG` & Trivy Image SARIF Summary (`build-and-verify-images` -> `trivy-scan`):** Isolates Docker credentials per job (`/tmp/docker-config`), builds all 3 images via BuildKit (`DOCKER_BUILDKIT=1`), enforces Spec Check 5 (`USER app`, `<1500 MB`, 0 secrets in `docker history`), exports CycloneDX SBOMs, hands off image SARIF reports to `trivy-scan` via `actions/download-artifact@v7`, prints exact `CRITICAL`/`HIGH`/`MEDIUM`/`LOW` counts to stdout and `$GITHUB_STEP_SUMMARY`, archives all SARIF files in job artifacts, and (when `ENABLE_CODE_SCANNING=true` is set) uploads each image SARIF individually to GitHub Code Scanning (`trivy-image-agent`, `trivy-image-mock-erp`, `trivy-image-streamlit-ui`).
5. **Verified Registry Promotion (`publish-images`):** Embeds `org.opencontainers.image.source` via `compose.yaml` (auto-linking every package to the repository on GHCR), authenticates to **GitHub Container Registry (`ghcr.io`)** via `secrets.GITHUB_TOKEN` (`permissions: packages: write`) or an optional `secrets.GHCR_TOKEN` PAT override, publishes immutable `sha-<7>`, full `<sha>`, `main`/`latest`, and `v*.*.*` tags under `ghcr.io/<owner>/<repo>/{agent,mock-erp,streamlit-ui}` with 3-attempt push retry (handling first-push GHCR manifest provisioning races), verifies every pushed image manifest with `docker manifest inspect`, and archives CycloneDX SBOM artifacts.
6. **OWASP ZAP OpenAPI Scan (`dast-zap`):** Boots `postgres` + `mock-erp`, polls `http://127.0.0.1:8001/health`, scans `http://127.0.0.1:8001/openapi.json` via `ghcr.io/zaproxy/zaproxy:stable zap-api-scan.py`, parses `report_json.json` in Python to print `High`/`Medium`/`Low`/`Informational` alert counts to stdout and `$GITHUB_STEP_SUMMARY`, and tears down containers cleanly in an `EXIT` trap.
7. **Basic Kubernetes Cluster Helm Atomic Deployment (`deploy-minikube`):** Runs with pinned `kubectl` (`v1.31.4`), `helm` (`v3.17.3`), and `k3d` (`v5.8.3`) installed without `sudo` into `$HOME/.local/bin` (reusing pre-installed host binaries on self-hosted runners). Target selection priority:
   - **Persistent Cluster (`KUBECONFIG` / `KUBECONFIG_B64`):** When a GitHub Actions Secret `KUBECONFIG` or base64-encoded `KUBECONFIG_B64` is configured, deploys directly into your persistent Docker Desktop, Minikube, or cloud Kubernetes cluster (never deleted after the pipeline).
   - **Active Local Minikube:** When `minikube` is already running on the self-hosted runner/host, deploys directly to Minikube.
   - **Ephemeral Basic `k3d` Cluster (Default Fallback):** Otherwise provisions a single-node `k3d` cluster (`rancher/k3s:v1.31.4-k3s1`, built-in `metrics-server`, Traefik disabled), imports the 3 application images (pulled from GHCR when available, or locally built BuildKit images), deploys `./helm` via [scripts/k8s_deploy.sh](../../scripts/k8s_deploy.sh) (`helm upgrade --install invoice-auditor ./helm --wait --timeout 5m --atomic --cleanup-on-fail`), verifies Running pods/Services/HPAs/Helm history, writes `outputs/ci/summary-deploy-minikube.md` + `$GITHUB_STEP_SUMMARY`, and deletes the ephemeral cluster on exit. For local runs where you want the `k3d` cluster to stay running and visible in Docker Desktop, pass `KEEP_K3D_CLUSTER=true`.
   - **Offline Fallback:** Skips cleanly when none of the above runtimes are present.
8. **Timeout, Concurrency, Self-Hosted Isolation & Disk Resilience:** The GitHub Actions workflow defaults to `runs-on: self-hosted` (and also works on `ubuntu-24.04`), provisions portable Python `3.11.13` via **`astral-sh/setup-uv@v7`** (`uv 0.8.0`, avoiding OS-version failures on Ubuntu 26.04+ where `actions/setup-python` lacks pre-built binaries), isolates Python packages in per-job `$RUNNER_TEMP/ci-venv-<job>` virtualenvs with `uv pip install --no-compile` and `if: always()` post-job cleanup, installs CLIs into `$HOME/.local/bin` (zero passwordless `sudo` required, and `sudo apt-get update -qq || true` ignores unrelated broken third-party APT repos), sets `COMPOSE_PROJECT_NAME=ci-invoice-auditor` and runner-matching `APP_UID` in Stages 4/5B (preventing container-name/port collisions while keeping local developer Docker volumes untouched), configures `UV_HTTP_TIMEOUT=300`, `UV_HTTP_RETRIES=5`, and `PIP_DEFAULT_TIMEOUT=120`, sets explicit `timeout-minutes` on all 12 jobs, cancels superseded PR runs via `concurrency` while keeping `main`/tag CD runs non-interruptible, warms the Trivy DB once (`--skip-db-update` for subsequent scans in the same job), uses `--skip-trivy` in Stages 4/5a so image scanning runs once in Stage 3a, prunes ephemeral BuildKit cache, dangling images, `/tmp/trivy-cache`, and temporary per-SHA GHCR tags after CI builds/scans/pushes, restores runner UID/GID ownership and redirects `pytest` cache to `/tmp/.pytest_cache` with `PYTHONDONTWRITEBYTECODE=1` on container-written smoke reports (preventing root-owned `.pytest_cache` checkout errors on self-hosted runners), and enforces a `300s` (`SMOKE_HEALTH_TIMEOUT`) 8-container startup budget.
9. **End-of-Stage Step Summaries & Job Artifacts on All 12 Jobs:** Every subcommand in `scripts/ci.sh` prints a formatted `STAGE SUMMARY` block at the end of the job log, appends Markdown tables directly to `$GITHUB_STEP_SUMMARY` (rendered natively on the GitHub Actions run page), **and** writes `outputs/ci/summary-<stage>.md`. All 12 jobs upload artifacts with `if: always()` so every run preserves downloadable summaries, JUnit/Cobertura XML, SARIF, SBOM, ZAP HTML, and failure container logs.

### Job Artifacts & GitHub Web UI Reports Matrix

| Job | Summary Artifact (`if: always()`) | Additional Uploaded Artifacts | GitHub Actions Web UI Native Integration |
|---|---|---|---|
| `lint-and-config` | `outputs/ci/summary-lint.md` | — | Step Summary Markdown + `lint-summary` artifact |
| `unit-and-ai-eval` | `outputs/ci/summary-unit.md` | `junit-unit.xml`, `coverage.xml`, `tests/unit/*.log` | Step Summary (test counts & coverage %) + `unit-reports` artifact |
| `sast-and-supply-chain` | `outputs/ci/summary-security.md` | `outputs/ci/*.sarif`, `junit-security.xml`, `tests/security/*.log` | **Security → Code Scanning** SARIF upload + Step Summary + `security-reports` |
| `load-plan-check` | `outputs/ci/summary-load.md` | `junit-load.xml`, `tests/unit/test_locust_load_plan.log` | Step Summary + `load-reports` artifact |
| `build-and-verify-images` | `outputs/ci/summary-build-images.md` | `outputs/ci/sbom/*.cdx.json`, `outputs/ci/trivy-image-*.sarif` | Step Summary (Check 5 table) + `build-images-reports` (30d retention) |
| `trivy-scan` | `outputs/ci/summary-trivy-scan.md` | `outputs/ci/trivy-image-*.sarif` | **Security → Code Scanning** SARIF upload + Step Summary severity table |
| `live-stack-and-dast` | `outputs/ci/summary-smoke.md` | `junit-smoke.xml`, `outputs/ci/stack_logs/`, `tests/integration/*.log`, `tests/security/*.log` | Step Summary + `smoke-reports` (with failure container logs) |
| `publish-images` | `outputs/ci/summary-publish.md` | `outputs/ci/sbom/*.cdx.json` | GitHub **Packages (GHCR)** + Step Summary + `publish-reports` (30d) |
| `dast-zap` | `outputs/ci/summary-dast-zap.md` | `outputs/ci/zap/zap_report.html`, `outputs/ci/zap/report_json.json` | Step Summary alert table + downloadable HTML ZAP report |
| `deploy-minikube` | `outputs/ci/summary-deploy-minikube.md` | — | Environment `minikube` + Step Summary + `deploy-minikube-reports` |
| `deploy-staging` | `outputs/ci/summary-deploy.md` | — | Environment `staging` + Step Summary + `deploy-staging-reports` |
| `deploy-production` | `outputs/ci/summary-deploy.md` | — | Protected Environment `production` + Step Summary + `deploy-production-reports` (30d) |

---

## 3. GitHub Actions Setup & Configuration

GitHub Actions automatically discovers [`.github/workflows/cicd.yml`](../../.github/workflows/cicd.yml) with **no repository path configuration required**.

### 3.1 Repository Permissions, Environments & Optional Secrets

1. **Workflow & GHCR Permissions:**
   - Open your GitHub repository → **Settings → Actions → General → Workflow permissions**.
   - Keep default `GITHUB_TOKEN` least-privilege (`Read repository contents and packages permissions`); [`.github/workflows/cicd.yml`](../../.github/workflows/cicd.yml) grants elevated job-level `permissions:` only where needed (`actions: read` + `security-events: write` on SAST/Trivy jobs and `packages: write` on `publish-images`).
2. **Setting Up the `production` GitHub Environment (Manual Approval Gate on `main`):**
   Stage 5E (`deploy-production`) automatically waits until **all prior jobs (`publish-images`, `dast-zap`, `deploy-minikube`, `deploy-staging`) complete** on a push to `main` (no `v*.*.*` tag required), then pauses for manual approval via the **`production`** GitHub Environment:
   1. **Prerequisite:** GitHub Environment protection rules (**Required reviewers**) are available on **public** repositories (GitHub Free) or **private** repositories on **GitHub Pro / Team / Enterprise**. *(To switch a repo to public: **Settings → General → Danger Zone → Change repository visibility**.)*
   2. Open your repository → **Settings → Environments**.
   3. Create `minikube`, `staging`, and **`production`** (click **New environment** → enter **`production`** → **Configure environment**).
   4. Inside **`production`**, under **Deployment protection rules**:
      - Check **Required reviewers** and add yourself / release approvers (up to 6).
      - Under **Deployment branches and tags**, leave **All branches and tags** selected (or add **`main`** under *Selected branches and tags* so pushes to `main` are allowed without creating a tag).
      - Click **Save protection rules**.
   5. *(Optional)* Add `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_PATH`, and `DEPLOY_SSH_KEY` under **Environment secrets** on the `production` environment if deploying over SSH.
   6. **How to approve a run:** Push to `main` → wait for Stages 1–5D to finish → Stage 5E turns yellow (**Waiting**) → open the run under **Actions** → click **Review deployments** → check **`production`** → click **Approve and deploy** (or **Reject**).
3. **Optional Repository / Environment Secrets & Variables (**Settings → Secrets and variables → Actions**):**

| Secret / Variable | Type & Scope | Purpose |
|---|---|---|
| `ENABLE_CODE_SCANNING` | Repository Variable (`true`) | Enables optional SARIF uploads to GitHub Security → Code Scanning via `upload-sarif@v4` (leave unset on repos without GitHub Code Scanning; SARIF files are always archived as job artifacts). |
| `GHCR_TOKEN` | Repository Secret *(optional)* | Optional Classic PAT (`write:packages`, `read:packages`) override for GHCR if `GITHUB_TOKEN` is blocked by pre-existing unlinked packages or org package policies (otherwise `GITHUB_TOKEN` is used automatically). |
| `SEMGREP_APP_TOKEN` | Repository Secret | Enables optional advisory Semgrep OWASP/Python/FastAPI/Secrets rulesets in Stage 2B. |
| `KUBECONFIG` or `KUBECONFIG_B64` | `minikube` Environment / Repo Secret | Deploys Stage 5C directly into a persistent Docker Desktop, Minikube, or cloud Kubernetes cluster instead of an ephemeral `k3d` cluster. |
| `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_PATH`, `DEPLOY_SSH_KEY` | `staging` / `production` Environment Secrets | Enables opt-in SSH Docker Compose deployment with `/health` gate & automatic rollback (cleanly skips when unset). |

### 3.2 Runner Setup (Self-Hosted Linux, Self-Hosted Windows, or GitHub-Hosted)

[`.github/workflows/cicd.yml`](../../.github/workflows/cicd.yml) is configured with **`runs-on: self-hosted`** on every job so pushes to `main`, PRs, tags, and schedules automatically run on your registered self-hosted runner.

> **Important — Automatic Execution Without Leaving a Terminal Open:**
> Running `./run.sh` (Linux) or `./run.cmd` (Windows) starts the runner **interactively** in your current terminal; closing that terminal or rebooting stops the runner. To ensure every `git push origin main` executes automatically in the background with **no manual terminal session**, install the runner as an OS background service (`sudo ./svc.sh install && sudo ./svc.sh start` on Linux, or `--runasservice` on Windows).

#### Option A — Self-Hosted Linux Runner (Ubuntu / Debian) with Automatic `systemd` Service

1. **Install One-Time Host Prerequisites** *(Docker Engine + Compose v2 + OCR libraries for Stage 2A)*:
   ```bash
   sudo apt-get update
   sudo apt-get install -y tesseract-ocr poppler-utils libmagic1 curl tar
   # Ensure your runner user can run Docker without sudo (log out/in after adding to group):
   sudo usermod -aG docker "$USER"
   ```
2. **Generate a Registration Token:** In your GitHub repository, open **Settings → Actions → Runners → New self-hosted runner → Linux (x64)** and copy the temporary registration token.
3. **Download, Verify SHA-256 & Extract the Runner:**
   ```bash
   mkdir -p ~/actions-runner && cd ~/actions-runner

   # Download latest runner package (example: v2.338.2 — use the exact version/hash shown in GitHub UI)
   curl -o actions-runner-linux-x64-2.338.2.tar.gz -L \
     https://github.com/actions/runner/releases/download/v2.338.2/actions-runner-linux-x64-2.338.2.tar.gz

   # Verify SHA-256 checksum
   echo "baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40  actions-runner-linux-x64-2.338.2.tar.gz" \
     | shasum -a 256 -c

   # Extract the installer
   tar xzf ./actions-runner-linux-x64-2.338.2.tar.gz
   ```
4. **Configure & Register the Runner** *(press Enter to accept default group `Default`, runner name, default labels `self-hosted, Linux, X64`, and `_work` folder)*:
   ```bash
   ./config.sh --url https://github.com/<owner>/<repo> --token <YOUR_RUNNER_TOKEN>
   ```
5. **Install & Start as a Persistent `systemd` Background Service (Required for Auto-Run Without a Terminal):**
   *(If `./run.sh` is currently running in a terminal, stop it first with `Ctrl+C`.)*
   ```bash
   cd ~/actions-runner
   sudo ./svc.sh install
   sudo ./svc.sh start
   sudo ./svc.sh status
   ```
   Verify under **Settings → Actions → Runners** that the runner displays a green **Idle** status. It now starts automatically on boot and executes every push to `main` automatically in the background.
   - **Running Multiple Parallel Runners on One Linux Host (Concurrent Stage 2+3 / Stage 5 Jobs):**
     Because each runner executes one job at a time, registering 2–3 runners in separate directories (`~/actions-runner`, `~/actions-runner-2`, `~/actions-runner-3`) allows parallel Stage 2+3 and Stage 5 jobs to run simultaneously. All job-local paths (`$RUNNER_TEMP/ci-venv-<job>`, `$RUNNER_TEMP/docker-config-<job>`, `/tmp/trivy-cache-<run_id>-<job>`) are isolated per job so concurrent runners never collide:
     ```bash
     for idx in 2 3; do
       mkdir -p ~/actions-runner-${idx}
       tar xzf ./actions-runner-linux-x64-2.338.2.tar.gz -C ~/actions-runner-${idx}
       (cd ~/actions-runner-${idx} && ./config.sh --unattended \
         --url https://github.com/<owner>/<repo> --token <YOUR_RUNNER_TOKEN> \
         --name "ubuntu-${idx}" --labels self-hosted,Linux,X64 && \
         sudo ./svc.sh install "$USER" && sudo ./svc.sh start)
     done
     ```
   - **Useful Service Commands:**
     ```bash
     sudo ./svc.sh status            # Check live service status
     sudo ./svc.sh stop              # Stop background runner service
     sudo ./svc.sh start             # Start background runner service
     sudo ./svc.sh uninstall         # Uninstall service (stop first)
     journalctl -u "actions.runner.*" -f   # Stream live runner service logs
     ```

#### Option B — Self-Hosted Windows Runner (Windows 10/11 / Windows Server) with Automatic Windows Service

> **Recommended on Windows for Full Linux Container & CLI Parity:** Because Stages 1–5 use Bash scripts (`scripts/ci.sh`), Linux container builds, Tesseract/Poppler OCR, `helm`, `trivy`, and `k3d`, running **Option A inside WSL2 Ubuntu** (with Docker Desktop WSL2 integration enabled and `systemd=true` in `/etc/wsl.conf`) provides 100% native Linux parity. If you prefer a **native Windows Service runner**, follow the steps below with **Docker Desktop (WSL2 backend)** and **Git for Windows (Git Bash)** installed.

1. **Prerequisites on Windows:**
   - Install **Docker Desktop for Windows** (WSL2 backend enabled and set to start at login).
   - Install **Git for Windows** (provides `bash.exe` on `PATH` for `defaults.run.shell: bash`).
   - Install **Tesseract OCR** and **Poppler** on `PATH` if running Stage 2A OCR tests natively on Windows.
2. **Generate a Registration Token:** Open **Settings → Actions → Runners → New self-hosted runner → Windows (x64)** in your GitHub repository.
3. **Download, Verify SHA-256 & Extract (PowerShell as Administrator):**
   ```powershell
   # Create a folder under the drive root
   mkdir C:\actions-runner; cd C:\actions-runner

   # Download the latest Windows x64 runner package (use exact version/hash shown in GitHub UI)
   Invoke-WebRequest -Uri https://github.com/actions/runner/releases/download/v2.338.2/actions-runner-win-x64-2.338.2.zip `
     -OutFile actions-runner-win-x64-2.338.2.zip

   # Optional: verify SHA-256 hash shown in GitHub UI
   Get-FileHash .\actions-runner-win-x64-2.338.2.zip -Algorithm SHA256

   # Extract the installer
   Add-Type -AssemblyName System.IO.Compression.FileSystem
   [System.IO.Compression.ZipFile]::ExtractToDirectory("$PWD\actions-runner-win-x64-2.338.2.zip", "$PWD")
   ```
4. **Configure & Install as a Persistent Windows Service (Required for Auto-Run Without a Terminal):**
   Pass `--runasservice` (or answer **`Y`** when prompted `Would you like to run the runner as service?`):
   ```powershell
   # Run in an elevated (Administrator) PowerShell prompt
   .\config.cmd --url https://github.com/<owner>/<repo> --token <YOUR_RUNNER_TOKEN> --runasservice
   ```
   - Accept the default runner group (`Default`), runner name, labels (`self-hosted, Windows, X64`), and `_work` folder.
   - When prompted for the Windows Service account, use your local user account (recommended so the service can access Docker Desktop) or press Enter for `NT AUTHORITY\NETWORK SERVICE`.
5. **Verify & Manage the Windows Service:**
   ```powershell
   Get-Service "actions.runner.*"          # Confirm Status = Running
   Restart-Service "actions.runner.*"      # Restart runner service if needed
   Stop-Service "actions.runner.*"         # Stop runner service
   ```
   Confirm the runner displays a green **Idle** status under **Settings → Actions → Runners**. It starts automatically on Windows boot and executes pushes to `main` without keeping PowerShell open.

#### Option C — GitHub-Hosted Cloud Runners (Zero Runner Maintenance)
If you prefer GitHub-hosted runners instead of your own machine, replace `runs-on: self-hosted` with `runs-on: ubuntu-24.04` in [`.github/workflows/cicd.yml`](../../.github/workflows/cicd.yml). All 12 jobs run out of the box with native Docker Engine, Docker Compose v2, and BuildKit pre-installed.

> **Recommended Self-Hosted Runner Specs:** At least **4 vCPU, 8 GB RAM, and 40 GB free disk** (Stage 4 boots all 8 containers including PostgreSQL, Qdrant, Redis, Prometheus, Grafana, Mock-ERP, Agent, and Streamlit UI; stop any local `docker compose` stack using ports `8000`/`8001`/`8501`/`5432`/`6333`/`6379`/`9090`/`3000` on the same host before Stage 4 runs). Never commit runner registration tokens (such as local setup logs) to Git.

---

## 4. Running CI Gates Locally

```bash
bash scripts/ci.sh env                         # Validate compose.yaml, YAML/JSON & Helm lint/template (preserves local .env)
bash scripts/ci.sh lint                        # Stage 1: ruff, black --diff, mypy, Helm & bash -n
bash scripts/ci.sh unit                        # Stage 2a: unit + AI eval + >=60% coverage (tests/.coveragerc) + JUnit/XML
bash scripts/ci.sh security                    # Stage 2b: Semgrep SAST + Trivy IaC/Secret/CVE + Red-Team + RAI + Helm
bash scripts/ci.sh load                        # Stage 2c: Locust load plan & offline SLA burst
bash scripts/ci.sh build-images                # Stage 3a: BuildKit build + Check 5 + Trivy + CycloneDX SBOM
bash scripts/ci.sh trivy-scan                  # Stage 3b: Trivy CRITICAL/HIGH SARIF scan & Python severity summary
bash scripts/ci.sh smoke                       # Stage 4: Clean 8-container boot, Checks 1/3/4/6 & Locust burst
bash scripts/ci.sh dast-zap                    # Stage 5b: OWASP ZAP OpenAPI scan & alert summary
bash scripts/ci.sh deploy-minikube                     # Stage 5c: Ephemeral k3d (or active Minikube) + Helm atomic deploy
KEEP_K3D_CLUSTER=true bash scripts/ci.sh deploy-minikube # Stage 5c: Keep k3d cluster running & visible in Docker Desktop
KUBECONFIG=~/.kube/config bash scripts/ci.sh deploy-minikube # Stage 5c: Deploy into an existing persistent cluster
```

---

## 5. Automated Validation Tests

- **CI/CD Pipeline Suite (8 tests):** [tests/unit/test_cicd_pipelines.py](../../tests/unit/test_cicd_pipelines.py)
- **Helm & Kubernetes Suite (8 tests):** [tests/unit/test_kubernetes_manifests.py](../../tests/unit/test_kubernetes_manifests.py)
- **Test Runner Suite (6 tests):** [tests/unit/test_run_tests_runner.py](../../tests/unit/test_run_tests_runner.py)

---

## 6. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Image Signing & Provenance** | `publish-images` verifies GHCR manifests (`docker manifest inspect`) and exports CycloneDX SBOMs. | Sign pushed images with Cosign (GitHub OIDC keyless with `id-token: write`) and attach CycloneDX SBOM attestations before Kubernetes deployment. |
| **BuildKit GHA / Registry Layer Cache** | `build-and-verify-images` and `live-stack-and-dast` build images per job without a shared remote layer cache. | Enable `--cache-from` / `--cache-to type=gha` (or GHCR cache `ghcr.io/<owner>/<repo>/cache`) to cut Stage 3–5 build times. |
| **DAST Coverage Expansion** | `dast-zap` scans `mock-erp /openapi.json` in soft-fail mode. | Add a second ZAP OpenAPI scan target against `agent /openapi.json` and promote High-severity alerts to blocking after baseline tuning. |
| **GitHub Releases on SemVer Tags** | `v*.*.*` tags publish tagged GHCR images and SBOM artifacts without creating a formal GitHub Release record. | Add a `softprops/action-gh-release` (or `gh release create`) step on `v*.*.*` tags to publish release notes and attach CycloneDX SBOM assets automatically. |
