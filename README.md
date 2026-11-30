# AI Invoice Auditor

A containerized, multilingual invoice auditing application built to automate invoice intake, data extraction, translation, ERP validation, discrepancy reporting, human-in-the-loop (HITL) review, and natural-language audit Q&A. The complete six-service stack deploys from a clean checkout with a single command.

---

## Overview

Global finance teams receive supplier invoices in multiple formats (PDF, DOCX, and scanned images) and multiple languages. **AI Invoice Auditor** streamlines this workflow end to end:

- **Automated Intake & Extraction:** Monitors an incoming folder (or dashboard uploads), prevents duplicate processing, and extracts text from digital and scanned documents.
- **Language Detection & Translation:** Identifies the document language and translates non-English invoices into English using AWS Bedrock.
- **Rule & ERP Validation:** Validates completeness, arithmetic, and tax accuracy against configurable business rules and reconciles line items against purchase orders via an isolated ERP service.
- **Audit Reporting:** Produces machine-readable JSON reports and human-readable HTML/PDF audit statements with an explicit recommendation (`Approve`, `Manual Review`, or `Reject`).
- **Human-in-the-Loop Review:** Pauses every invoice for auditor sign-off, supporting approvals, rejections, and append-only field corrections with automatic re-validation.
- **Audit Assistant (Q&A):** Answers plain-English questions over processed invoices and reports using structured database queries and retrieval-augmented generation (RAG).

---

## Architecture

The application runs as six containerized services on a dedicated Docker bridge network (`audit-net`). Services communicate exclusively by service name.

| Service | Host Port | Role |
|---|---|---|
| **streamlit-ui** | `8501` | Auditor web dashboard (Dashboard, Review Queue, Document Explorer, Audit Assistant) |
| **agent** | `8000` | Core workflow engine, REST API, folder monitor, and AI/RAG orchestration |
| **mock-erp** | `8001` | Standalone read-only ERP API serving Purchase Order, Vendor, and SKU master data |
| **postgres** | `5432` | Durable system of record (audit trail, ERP master data, and workflow checkpoints) |
| **qdrant** | `6333` | Vector store for semantic search over processed invoices and reports (rebuildable from PostgreSQL) |
| **redis** | `6379` | Ephemeral cache for Q&A responses |

**Diagrams:** [High-Level System Architecture](docs/diagrams/high_level_architecture.svg) · [LangGraph Workflow Diagram](docs/diagrams/langgraph.svg)

---

## Prerequisites

- **Linux, Windows (Docker Desktop + WSL2), or macOS (Docker Desktop)** with **Docker Compose v2**
- **AWS credentials** with **Amazon Bedrock** model access enabled in your target region

---

## Configuration (`.env`)

Before starting the stack from a clean checkout, create your local `.env` file from the provided template:

```bash
# Linux / macOS (Bash)
cp .env.example .env

# Windows (PowerShell)
Copy-Item .env.example .env
```

Open `.env` and populate the required values:

1. **Database Settings:** Set the database name (`POSTGRES_DB`), superuser credentials (`POSTGRES_SUPERUSER`, `POSTGRES_SUPERUSER_PASSWORD`), and least-privilege service credentials (`AGENT_DB_*`, `ERP_DB_*`, `READER_DB_*`).
2. **AWS Bedrock Access:** Set `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION_NAME` (and `AWS_SESSION_TOKEN` if using temporary credentials).
3. **Model Identifiers:** Configure the Bedrock model IDs enabled in your AWS account (`LLM_REASONING_MODEL`, `LLM_TRANSLATION_MODEL`, `LLM_RAG_MODEL`, `LLM_FAST_MODEL`, `EMBEDDING_MODEL`).
4. **Host Permissions (Optional):** On **Linux hosts**, set `APP_UID` to your local user ID (`id -u`) so the agent container can write cleanly to `./data`, `./outputs/reports`, and `./logs`, and set `DOCKER_GID` to your Docker socket group ID (`stat -c '%g' /var/run/docker.sock`, typically `988` or `999`) for automatic real-time log streaming across all containers. On **Windows / macOS (Docker Desktop)**, leave `APP_UID=10001` and set `DOCKER_GID=0`.

> **Security Note:** Never commit `.env` or any file containing real credentials. `.env` is excluded by both `.gitignore` and all `Dockerfile.dockerignore` files, and startup will stop immediately if required variables are missing.
> **Cross-Platform Note:** `.gitattributes` enforces `LF` line endings for shell/SQL/source files and `binary` for sample invoices, so PostgreSQL `initdb` scripts work cleanly on Windows Git checkouts.

---

## Getting Started

### 1. Start the Stack
From the repository root, build and launch all six services:

```bash
docker compose up --build -d
docker compose ps
```

Wait until all six services report **`healthy`**. ERP master data (`data/ERP_mockdata/`) and database schemas initialize automatically on first startup.

### 2. Access the Application
- **Auditor Dashboard:** http://localhost:8501
- **Agent API Docs:** http://localhost:8000/docs
- **Mock-ERP API Docs:** http://localhost:8001/docs

### 3. Process an Invoice
Submit `.pdf`, `.docx`, or `.png` invoices (with optional companion email metadata `.json`) in either way:
- **Via Dashboard:** Open http://localhost:8501 and upload files using **Upload New Invoices**.
- **Via Watched Folder:** Copy files directly into `data/incoming/`.

---

## Dashboard Pages

- **Audit Dashboard:** Live invoice counts by workflow stage and multi-file invoice upload.
- **Review Queue:** Inspect flagged invoices, view the audit report and original document, submit field corrections for re-validation, or sign off (`Approve` / `Reject`).
- **Document Explorer:** Search any processed invoice to view its reports, original document, parsed data, and audit trail, or trigger on-demand re-validation.
- **Audit Assistant:** Ask natural-language questions about audited invoices, vendor totals, and discrepancies.

---

## Verification & Testing

### Deployment Verification Checklist
Run the following checks to verify a clean deployment, data durability, image hygiene, and container networking:

```bash
# 1. Clean single-command startup (all 6 services healthy)
docker compose down -v && docker compose up --build -d && docker compose ps

# 2. End-to-end processing: upload an invoice via http://localhost:8501 (or copy to data/incoming/)
#    and confirm extraction, ERP validation, and report generation in the dashboard

# 3. Persistence across restart (containers recreated, volumes retained -> data intact)
docker compose down && docker compose up -d

# 4. Deliberate reset (-v deletes named volumes -> audit trail and vector index cleared)
docker compose down -v && docker compose up -d

# 5. Confirm no secrets exist in built image layers
docker history agent:v2.1.0 --no-trunc
docker history mock-erp:v2.0.2 --no-trunc
docker history streamlit-ui:v2.0.2 --no-trunc

# 6. Confirm internal service-name DNS resolution
docker compose exec -T agent getent hosts postgres qdrant redis mock-erp
```

### Automated Tests
```bash
# Offline unit tests (no Docker or AWS credentials required)
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit -v

# Live integration tests (requires running Docker stack)
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/integration -v
```

### Common Diagnostic Commands & Automatic Corporate Logging
Real-time corporate-standard logs start **automatically** as soon as `docker compose up --build -d` launches the stack—no manual script is required. Datetime-named files (`YYYY-MM-DD_HH-MM-SS.log`) update live under `logs/` in 8 category subfolders (`system`, `docker`, `agent`, `mock-erp`, `streamlit`, `redis`, `postgres`, `qdrant`).

```bash
docker compose logs -f <service>                  # Inspect live container stdout logs directly
docker compose config --quiet                     # Validate compose.yaml and .env variables
tail -f logs/system/*.log                         # Watch unified real-time logs across all services

# Optional host CLI utilities (for status summary or manual on-demand snapshots)
python3 scripts/log_collector.py --status         # Show latest datetime log file per category
python3 scripts/log_collector.py --once           # Capture an on-demand snapshot manually
```
See the **[Logging & Real-Time Observability Guide](docs/features/logging_and_observability.md)** for format details, noise filtering, secret redaction, and rotation options.

---

## Project Structure

```text
.
├── agents/                 # Extraction, translation, validation, reporting, RAG agents, Dockerfile & requirements.txt
├── api/                    # FastAPI REST endpoints and schemas
├── config/                 # Business rules (rules.yaml), pipeline settings, and agent personas
├── data/                   # Incoming/processed/failed invoice directories and ERP seed JSON
├── deploy/                 # PostgreSQL initialization scripts (roles, ERP & audit schemas, grants)
├── docs/                   # Documentation index, feature guides, diagrams, and specification
├── integrations/           # PostgreSQL, Qdrant, Redis, ERP HTTP client, and LiteLLM router
├── logs/                   # Datetime-named corporate logs in 8 subfolders (system, docker, agent, mock-erp, streamlit, redis, postgres, qdrant)
├── mock_erp/               # Standalone read-only ERP microservice (Dockerfile & requirements.txt)
├── outputs/                # Generated versioned audit reports (JSON and HTML)
├── prompts/                # LLM prompt templates
├── scripts/                # Host operational tooling (real-time corporate log collector)
├── streamlit_ui/           # Multi-page Streamlit HITL dashboard (Dockerfile & requirements.txt)
├── tests/                  # Unit and live integration test suites
├── workflows/              # LangGraph orchestration and subgraphs
├── .env.example            # Environment variable template for local configuration
├── .gitattributes          # Enforces LF line endings for scripts/source and binary for sample files
├── .gitignore              # Git ignore rules (excludes .env, caches, and runtime artifacts)
├── compose.yaml            # Full 6-service Docker Compose definition
├── LICENSE                 # Proprietary internal training and evaluation license
├── main.py                 # Agent service entry point
└── README.md               # Project overview and setup guide
```

---

## Documentation

For detailed technical documentation on every module, database schema, persona, RAG pipeline, UI page, and Docker build layer, see the **[Documentation Index](docs/INDEX.md)** and the **[Project Specification](docs/reference/project_specification.md)**.

---

## License

This project is proprietary and confidential, developed for internal training and evaluation at **Infosys Limited**. See [LICENSE](LICENSE) for full terms.
