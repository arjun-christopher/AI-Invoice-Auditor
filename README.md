<div align="center">

<img src="docs/diagrams/logo.png" alt="AI Invoice Auditor Logo" width="128" height="128" />

# AI Invoice Auditor

**Automated, containerized multilingual invoice auditing, ERP reconciliation, human-in-the-loop review, and natural-language Q&A.**

[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](core_agents/requirements.txt)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose%20v2-2496ED?logo=docker&logoColor=white)](compose.yaml)
[![Kubernetes Helm](https://img.shields.io/badge/Kubernetes-Helm%20v2-326CE5?logo=kubernetes&logoColor=white)](helm/Chart.yaml)
[![FastAPI](https://img.shields.io/badge/FastAPI-REST%20%2B%20SSE-009688?logo=fastapi&logoColor=white)](main.py)
[![Streamlit](https://img.shields.io/badge/Streamlit-HITL%20UI-FF4B4B?logo=streamlit&logoColor=white)](streamlit_ui/Dashboard.py)
[![GitHub Actions](https://img.shields.io/badge/CI%2FCD-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)](.github/workflows/cicd.yml)
[![License](https://img.shields.io/badge/License-All%20Rights%20Reserved-0F172A)](LICENSE)

[Features](#features) · [Architecture](#architecture) · [Quick Start](#quick-start) · [Configuration](#configuration) · [Usage](#usage) · [Testing & CI/CD](#testing--cicd) · [Documentation](#documentation)

</div>

---

## Overview

Finance and operations teams receive supplier invoices in multiple file formats (**PDF, DOCX, PNG, TXT**) and multiple languages. **AI Invoice Auditor** runs as a self-contained multi-container stack that automates the entire auditing lifecycle—from intake and OCR extraction through translation, ERP validation, discrepancy reporting, human sign-off, and conversational Q&A—with a single startup command.

---

## Features

- **Multi-Channel Intake & Deduplication:** Ingests invoices from a watched folder (`data/incoming/`), dashboard uploads, or optional multi-account IMAP/webhook mailboxes with BLAKE3 content deduplication.
- **Format & Multilingual Extraction:** Extracts digital text and tables from PDF/DOCX and falls back to per-page Tesseract OCR across 6 languages (`eng`, `spa`, `deu`, `fra`, `ita`, `nld`).
- **Translation & Dual AI Providers:** Detects source language and translates non-English invoices via **AWS Bedrock** (primary) with automatic fallback to local **Ollama** (or full offline mode without AWS).
- **Rule & ERP Validation:** Checks completeness, arithmetic, and tax calculations against configurable YAML rules (`config/rules.yaml`) and reconciles line items against purchase orders via an isolated Mock-ERP service.
- **Multi-Format Audit Reports:** Generates machine-readable JSON and human-readable HTML, PDF, and formula-safe CSV audit statements with an explicit recommendation (`Approve`, `Manual Review`, or `Reject`).
- **Human-in-the-Loop (HITL) Review:** Pauses invoices for auditor sign-off with append-only field corrections and automatic re-validation.
- **Audit Assistant (RAG + SQL Q&A):** Answers natural-language questions over audited invoices using hybrid Qdrant vector search (dense + BM25 RRF), guarded Text-to-SQL, RAGAS reflection, and live SSE streaming.
- **Multi-Agent Architecture & Guardrails:** Combines **LangGraph** and **Google ADK** over **A2A Protocol v1.0+** and **FastMCP Streamable HTTP** (29 tools), backed by built-in Responsible AI guardrails (plus optional Lakera Guard v2) and observability (Langfuse Cloud, Prometheus, Grafana).

---

## Architecture

The stack runs **6 core containers** on a dedicated Docker bridge network (`audit-net`), plus **3 optional Compose profile containers** (`--profile ollama`, `--profile observability`), optional cloud integrations, **GitHub Actions CI/CD** (`.github/workflows/cicd.yml`), and a **Kubernetes Helm chart** (`helm/`) with HPA auto-scaling and self-healing probes.

<p align="center">
  <img src="docs/diagrams/high_level_architecture.svg" alt="AI Invoice Auditor High-Level Architecture" width="100%" />
</p>

> **Additional Diagrams:** [High-Level Architecture](docs/diagrams/high_level_architecture.svg) ([Mermaid](docs/diagrams/high_level_architecture.mmd)) · [A2A + LangGraph + Google ADK + FastMCP](docs/diagrams/a2a_architecture.svg) ([Mermaid](docs/diagrams/a2a_architecture.mmd)) · [LangGraph Workflow](docs/diagrams/langgraph.svg) ([Mermaid](docs/diagrams/langgraph.mmd))

| Service | Image | Mode | Host Port | Role |
|---|---|---|---|---|
| **streamlit-ui** | `streamlit-ui:v2.0.2` | Core | `8501` | Auditor web dashboard (Dashboard, Review Queue, Documents, Audit Assistant) |
| **agent** | `agent:v2.3.1` | Core | `8000` | Workflow engine, REST + SSE API, A2A v1.0+ gateway, FastMCP servers (29 tools), RAI guardrails, folder/email monitors, `/metrics` |
| **mock-erp** | `mock-erp:v2.0.2` | Core | `8001` | Standalone read-only ERP API serving Purchase Order, Vendor, and SKU master data + `/metrics` |
| **postgres** | `postgres:16` | Core | `5432` | Durable system of record (audit trail, ERP master data, LangGraph checkpoints, A2A tasks/events) |
| **qdrant** | `qdrant/qdrant:v1.17.1` | Core | `6333` | Hybrid vector index (dense + BM25 RRF) over processed invoices and reports (rebuildable from Postgres) |
| **redis** | `redis:7` | Core | `6379` | Ephemeral 256 MB LRU cache for translations, Q&A responses, LLM calls, and guardrail decisions |
| **ollama** | `ollama/ollama:0.40.22` | Optional (`--profile ollama`) | *(internal `11434`)* | Local AI fallback / offline provider (`gemma3:1b-it-q8_0`, `qwen3:1.7b`, `snowflake-arctic-embed2`) |
| **prometheus** | `prom/prometheus:v3.17.0` | Optional (`--profile observability`) | `9090` | Scrapes `/metrics` from `agent` and `mock-erp` with 6 SLO alert rules |
| **grafana** | `grafana/grafana:13.3.3` | Optional (`--profile observability`) | `3000` | Pre-provisioned 22-panel real-time overview dashboard |

---

## Prerequisites

- **Docker Engine** & **Docker Compose v2** on Linux, macOS (Docker Desktop), or Windows (Docker Desktop + WSL2)
- **At least one AI model provider:**
  - **AWS Bedrock (Recommended):** AWS credentials with Bedrock model access enabled in your region, **or**
  - **Local Ollama (Offline / No-AWS):** Host Ollama on `:11434` or the built-in `--profile ollama` Compose service

---

## Quick Start

### 1. Clone the Repository

```bash
git clone https://github.com/arjun-christopher/AI-Invoice-Auditor.git
cd AI-Invoice-Auditor
```

### 2. Create and Edit `.env`

```bash
# Linux / macOS
cp .env.example .env

# Windows (PowerShell)
Copy-Item .env.example .env
```

Open `.env` and fill in the required fields:

```dotenv
# 1. Database credentials (required)
POSTGRES_DB=invoice_auditor
POSTGRES_SUPERUSER=postgres_admin
POSTGRES_SUPERUSER_PASSWORD=<strong-password>
AGENT_DB_USER=agent_user
AGENT_DB_PASSWORD=<strong-password>
ERP_DB_USER=erp_user
ERP_DB_PASSWORD=<strong-password>
READER_DB_USER=reader_user
READER_DB_PASSWORD=<strong-password>

# 2. Primary AI — AWS Bedrock (recommended; leave placeholder if using local Ollama only)
AWS_ACCESS_KEY_ID=<your-aws-access-key>
AWS_SECRET_ACCESS_KEY=<your-aws-secret-key>
AWS_REGION_NAME=us-east-1

# 3. Host permissions (Linux native Docker only)
# APP_UID=<run `id -u`>
# DOCKER_GID=<run `stat -c '%g' /var/run/docker.sock`>
# (On Docker Desktop for Windows/macOS/Linux, set DOCKER_GID=0)
```

> **Security Note:** Never commit `.env` or real credentials. `.env` is excluded by `.gitignore` and every `Dockerfile.dockerignore`, and the `agent` service fails fast at startup if required variables are missing.

### 3. Build and Start the Stack

```bash
# Start the 6 core services
docker compose up --build -d

# Wait until all services show "healthy"
docker compose ps
```

**Optional Compose profiles:**

```bash
# Include Prometheus (:9090) & Grafana (:3000)
docker compose --profile observability up -d

# Include containerized local Ollama (for offline / no-AWS execution)
docker compose --profile ollama up -d
```

Database schemas and ERP master data (`data/ERP_mockdata/`) initialize automatically on first boot.

### 4. Open the Application

| Interface | URL | Notes |
|---|---|---|
| **Auditor Dashboard (Streamlit)** | http://localhost:8501 | Main web UI (`/_stcore/health`) |
| **Agent API (Swagger / OpenAPI)** | http://localhost:8000/docs | Health: `/health`, `/health/live`, `/metrics` |
| **Mock-ERP API (Swagger)** | http://localhost:8001/docs | Health: `/health`, `/pos`, `/vendors`, `/skus` |
| **Qdrant Vector Dashboard** | http://localhost:6333/dashboard | Readiness: `/readyz`, `/collections` |
| **Prometheus** *(optional profile)* | http://localhost:9090 | Targets: `/targets`, Alerts: `/alerts` |
| **Grafana** *(optional profile)* | http://localhost:3000 | Pre-provisioned AI Invoice Auditor dashboard |

### 5. Stop, Restart, or Reset

```bash
docker compose down                       # Stop containers (preserves database & vector volumes)
docker compose --profile '*' down -v      # Full reset (stops all profiles and clears volumes)
docker compose logs -f agent              # Follow live logs for a service
tail -f logs/system/*.log                 # Watch unified structured logs across all containers
```

<details>
<summary><strong>Kubernetes Deployment (Helm) Quick Commands</strong></summary>

Deploy the 6 core services to Minikube or a Kubernetes cluster with built-in HPA auto-scaling and `--atomic` self-healing rollback:

```bash
# Validate Helm chart offline (no cluster required)
bash scripts/k8s_deploy.sh --dry-run

# Build images inside Minikube and deploy via Helm
minikube start --driver=docker --cpus=4 --memory=6144
minikube addons enable metrics-server
bash scripts/k8s_deploy.sh --build-local

# Open Streamlit UI (NodePort 30501)
minikube service streamlit-ui -n invoice-auditor-staging --url
```

See [docs/features/kubernetes_deployment.md](docs/features/kubernetes_deployment.md) for full Minikube, `k3d`, and GHCR deployment steps.

</details>

---

## Usage

### Submit an Invoice

Drop `.pdf`, `.docx`, `.png`, or `.txt` invoices (with optional companion email metadata `.json`) using any of three methods:

1. **Dashboard Upload:** Open http://localhost:8501 and use **Upload New Invoices**.
2. **Watched Folder:** Copy files directly into `data/incoming/`.
3. **Email / Webhook (Optional):** Set `IMAP_ENABLED=true` for automatic mailbox polling or send inbound events to `POST /webhooks/email/{provider}`.

### Dashboard Pages

- **Dashboard (`/`):** Live KPI counts by workflow status and multi-file invoice upload.
- **Review Queue (`/Review`):** Side-by-side audit report and original document preview, append-only field corrections with automatic re-validation, and `Approve` / `Reject` sign-off.
- **Document Explorer (`/Documents`):** Search processed invoices, download JSON/HTML/PDF/CSV reports, inspect parsed fields and audit history, or trigger on-demand re-validation.
- **Audit Assistant (`/Audit_Assistant`):** Natural-language Q&A over audited invoices with live streaming stage updates.

### Structured Logging

Real-time structured logs start automatically on `docker compose up -d` and write datetime-named files (`YYYY-MM-DD_HH-MM-SS.log`) under `logs/` across 11 categories (`system`, `docker`, `agent`, `mcp`, `a2a`, `guardrails`, `mock-erp`, `streamlit`, `redis`, `postgres`, `qdrant`). Optional CLI helpers:

```bash
python3 scripts/log_collector.py --status   # Show latest log file per category
python3 scripts/log_collector.py --once     # Capture an on-demand snapshot
```

---

## Configuration

Every core and optional integration has a dedicated step-by-step setup guide:

| Integration / Component | Required? | Setup Guide |
|---|---|---|
| **PostgreSQL 16** (roles, schemas, credential rotation) | Required *(auto in Compose)* | [docs/features/postgres.md](docs/features/postgres.md#setup-steps-first-time-database-provisioning--credential-rotation) |
| **AWS Bedrock** (IAM keys, region, model access) | Recommended *(or use Ollama)* | [docs/features/llm_routing.md](docs/features/llm_routing.md#setup-steps-aws-bedrock-required) |
| **Local Ollama** (host install or `--profile ollama`) | Optional fallback / offline AI | [docs/features/llm_routing.md](docs/features/llm_routing.md#setup-steps-local-ollama-fallback-optional) |
| **Lakera Guard v2** (perimeter prompt-injection guard) | Optional *(local fallback built-in)* | [docs/features/rai_guardrails.md](docs/features/rai_guardrails.md#43-lakera-guard-setup-step-by-step) |
| **Langfuse Cloud + Prometheus + Grafana** (traces, costs, SLOs) | Optional *(fail-open when unset)* | [docs/features/observability_langfuse_prometheus_grafana.md](docs/features/observability_langfuse_prometheus_grafana.md#4-platform-by-platform-setup-guides) |
| **Email Mailboxes & Webhooks** (IMAP / SES / SendGrid) | Optional | [docs/features/email_ingestion.md](docs/features/email_ingestion.md#83-setup-steps-connecting-real-mailboxes--webhooks-optional) |
| **A2A Auth & Push Webhooks** (HMAC, OIDC JWKS, SSRF guard) | Optional | [docs/features/a2a_protocol.md](docs/features/a2a_protocol.md#131-setup-steps-a2a-authentication--outbound-push-webhooks) |
| **GitHub Actions CI/CD** (12 jobs, `runs-on: self-hosted`, GHCR, SARIF, ZAP, K8s) | Optional *(auto-discovered)* | [docs/features/cicd_github.md](docs/features/cicd_github.md#3-github-actions-setup--configuration) |
| **Kubernetes (Helm)** (HPAs, probes & `--atomic` rollback) | Optional | [docs/features/kubernetes_deployment.md](docs/features/kubernetes_deployment.md#5-step-by-step-deployment-guide-minikube--helm) |
| **Host Permissions & Log Collector** (`APP_UID`, `DOCKER_GID`) | Recommended on Linux | [docs/features/logging_and_observability.md](docs/features/logging_and_observability.md#setup-steps-host-permissions-app_uid--docker-socket-docker_gid) |

> **Cross-Platform Note:** `.gitattributes` enforces `LF` line endings for scripts/SQL/source files and `binary` for sample documents so PostgreSQL init scripts run cleanly on Windows checkouts.

---

## Testing & CI/CD

### Automated Test Suites

Run tests locally with `scripts/run_tests.py` (auto-installs missing packages from `tests/requirements.txt` via `uv pip` and isolates Semgrep in its own venv):

```bash
python3 scripts/run_tests.py                # Full offline unit suite
python3 scripts/run_tests.py --qa           # Ruff, Black, Mypy, pytest-cov, responses + agent/tool/LLM suites
python3 scripts/run_tests.py --security     # Semgrep SAST, Trivy IaC/Secrets/CVEs, OWASP ZAP, Guardrails & Red-Team
python3 scripts/run_tests.py --load         # Locust load plan & offline SLA burst
python3 scripts/run_tests.py --cov          # Unit suite with coverage report
python3 scripts/run_tests.py --all          # Unit, security, and live integration suites
```

Paired human-readable test logs are saved next to each test module under `tests/{unit,security,integration}/*.log`.

### Local CI/CD Pipeline Gates

Every stage of [`.github/workflows/cicd.yml`](.github/workflows/cicd.yml) can be executed locally through the shared entrypoint [`scripts/ci.sh`](scripts/ci.sh):

```bash
bash scripts/ci.sh lint             # Stage 1: Ruff, Black --diff, Mypy, Compose, Helm lint/template & bash -n
bash scripts/ci.sh unit             # Stage 2a: Offline unit, AI eval & >=60% coverage (tests/.coveragerc)
bash scripts/ci.sh security         # Stage 2b: Semgrep SAST, Trivy IaC/Secret/CVE, Red-Team & RAI
bash scripts/ci.sh load             # Stage 2c: Locust load plan & SLA verification
bash scripts/ci.sh build-images     # Stage 3a: BuildKit build, image hygiene checks, Trivy & CycloneDX SBOM
bash scripts/ci.sh smoke            # Stage 4: Live 8-container stack boot, DNS/health checks & Locust burst
```

<details>
<summary><strong>Deployment Verification Checklist (Checks 1–6)</strong></summary>

```bash
# 1. Clean single-command startup (all 6 core services healthy)
docker compose --profile '*' down -v && docker compose up --build -d && docker compose ps

# 2. End-to-end processing: upload an invoice at http://localhost:8501 (or copy to data/incoming/)

# 3. Persistence across restart (volumes retained -> audit history & RAG index intact)
docker compose down && docker compose up -d

# 4. Deliberate reset (-v removes named volumes -> clean slate)
docker compose --profile '*' down -v && docker compose up -d

# 5. Confirm zero secrets in built image layers
docker history agent:v2.3.1 --no-trunc
docker history mock-erp:v2.0.2 --no-trunc
docker history streamlit-ui:v2.0.2 --no-trunc

# 6. Confirm internal service-name DNS resolution
docker compose exec -T agent getent hosts postgres qdrant redis mock-erp
```

</details>

---

## Project Structure

```text
.
├── .github/workflows/      # GitHub Actions CI/CD workflow (cicd.yml -> scripts/ci.sh)
├── a2a_servers/            # A2A Protocol v1.0+ gateway, Agent Cards, RBAC, Postgres task store & Google ADK specialists
├── api/                    # FastAPI REST + SSE (/query/stream) endpoints and schemas
├── config/                 # Business rules (rules.yaml), pipeline settings, logging config, and agent personas
├── core_agents/            # Extraction, translation, validation, reporting (JSON/HTML/PDF/CSV), RAG, Dockerfile & requirements
├── data/                   # Incoming/processed/failed invoice directories and ERP seed JSON
├── deploy/                 # PostgreSQL init scripts and Prometheus/Grafana provisioning
├── docs/                   # Documentation index, feature guides, logo, and architecture diagrams
├── helm/                   # Kubernetes Helm v2 chart (ConfigMap, Deployments, Services, basic HPAs)
├── integrations/           # Postgres, Qdrant, Redis, ERP, FastMCP, A2A, Guardrails, Observability, LiteLLM & Ollama clients
├── logs/                   # Datetime-named structured logs across 11 service/protocol categories
├── mcp_servers/            # FastMCP Streamable HTTP servers (mcp-document, mcp-validation, mcp-rag) & RBAC middleware
├── mock_erp/               # Standalone read-only ERP microservice (Dockerfile & requirements)
├── outputs/                # Generated versioned audit reports (JSON & HTML on disk; PDF & CSV on demand)
├── prompts/                # Jinja2 LLM prompt templates
├── scripts/                # Operational scripts (ci.sh, k8s_deploy.sh, run_tests.py, log_collector.py)
├── streamlit_ui/           # Multi-page Streamlit HITL dashboard (Dockerfile & requirements)
├── tests/                  # Unit, security, and integration test suites, requirements.txt & .coveragerc
├── workflows/              # LangGraph orchestration and subgraphs
├── compose.yaml            # 6-service Docker Compose stack + optional ollama & observability profiles
├── main.py                 # Agent service entrypoint
├── .env.example            # Environment variable template
├── .gitattributes          # Enforces LF line endings for scripts/source and binary for sample files
├── .gitignore              # Excludes .env, caches, and runtime artifacts
├── LICENSE                 # Proprietary All Rights Reserved license
└── README.md               # Project overview and setup guide
```

---

## Documentation

For detailed technical guides on every module, protocol, database schema, persona, RAG pipeline, UI page, Docker build layer, Kubernetes deployment, and CI/CD setup, see the **[Documentation Index](docs/INDEX.md)**.

---

## License

Copyright © 2026 **Arjun Christopher**. All rights reserved.

This project is proprietary software under the exclusive ownership and control of the author. No part of this repository may be used, copied, modified, distributed, or deployed without prior express written permission. See [LICENSE](LICENSE) for full terms.
