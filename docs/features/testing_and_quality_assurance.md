# Testing, AI Evaluation, Security, Load & CI/CD QA Guide

> **Audience:** Developers, QA engineers, AppSec/DevSecOps teams, and auditors.  
> **Scope:** Complete guide to **how the test suite works**, **how to set up and run it locally or in CI/CD**, and **how to read and interpret every test result, metric, and `.log` file** across `tests/unit/` (47 offline modules), `tests/security/` (5 security/SAST/DAST/red-team/RAI modules + Semgrep/ZAP rulesets), and `tests/integration/` (13 live/graph/load modules).

---

## 1. How the Testing System Works

### 1.1 Architecture & Isolation Model

Every test in **AI Invoice Auditor** is organized into three clean directories — **with no `pytest.ini` or `requirements.txt` in the repository root**:

1. **`tests/unit/` (Offline, Fast, Zero External Services):**  
   Runs completely offline without needing Postgres, Qdrant, Redis, Ollama, or Docker containers running.
   - `tests/conftest.py` starts an **ephemeral in-process FastMCP Streamable HTTP + A2A Protocol v1.0+ ASGI gateway** on a random localhost port once per pytest session, so every unit test exercises real MCP tool routing, RBAC scopes, and A2A JSON-RPC/SSE without colliding with port `8000`.
   - External HTTP APIs (Mock-ERP, Lakera Guard, webhooks, A2A cards) are deterministically mocked using `responses` / `unittest.mock`.
   - File storage, PDF outputs, and database state are redirected to per-test temporary directories (`tmp_path`), ensuring tests never pollute `data/` or `outputs/`.
2. **`tests/security/` (SAST, Supply-Chain, DAST, RAI Guardrails & Adversarial Red-Team):**  
   Houses all dedicated security suites (`test_sast_and_supply_chain.py`, `test_security_redteam.py`, `test_guardrails.py`, `test_guardrails_live.py`, `test_owasp_zap_dast.py`) alongside security policy configs (`semgrep_rules.yaml`, `zap_rules.tsv`). Live checks (`test_guardrails_live.py`, live ZAP scan) auto-skip cleanly when Lakera keys or the Docker stack are unavailable.
3. **`tests/integration/` (Live Stack, Graph Wiring & Load):**  
   Tests multi-service wiring, live Docker containers (`agent`, `mock-erp`, `postgres`, `qdrant`, `redis`, `streamlit-ui`), live email ingestion, and Locust load plans.
   - **Safe Auto-Skip:** Every `*_live.py` suite checks service reachability before executing. If Docker containers are stopped, live tests skip cleanly with an explicit reason logged into their paired `.log` file (never crashing with raw connection tracebacks).

```mermaid
flowchart LR
    Dev["Developer / CI Runner"] --> Runner["scripts/run_tests.py (Auto-Bootstrap)"]
    Runner --> Deps["Check & Install Missing Packages"]
    Deps --> DevReqs["tests/requirements.txt (Active Python Env)"]
    Deps --> SastVenv["# isolated-sast: directive (Isolated Semgrep Venv)"]
    Deps --> HostCLI["Detect Host CLIs (trivy, zaproxy)"]

    Runner --> Stage1["Stage 1: Offline Unit, AI Eval & Quality"]
    Runner --> Stage2["Stage 2: SAST & Supply-Chain Security"]
    Runner --> Stage3["Stage 3: Live Integration, Load & DAST"]

    Stage1 --> S1Tools["pytest, pytest-cov, ruff, black, mypy, responses"]
    Stage2 --> S2Tools["semgrep (8 rules) + trivy (IaC, Secrets, CVEs)"]
    Stage3 --> S3Tools["locust (Load/SLA) + OWASP ZAP (DAST) + Live Docker E2E"]

    S1Tools --> Logs["Paired Readable Logs (tests/unit/*.log)"]
    S2Tools --> SecLogs["Paired Readable Logs (tests/security/*.log)"]
    S3Tools --> LiveLogs["Paired Readable Logs (tests/integration/*.log)"]
```

### 1.2 The 10-Tool CI/CD Toolchain

| Tool / Package | Category | What It Tests | Where Configured | CI/CD Stage |
|---|---|---|---|---|
| **pytest** | Core Test Runner | Unit, agent/tool/LLM, AI eval, red-team, concurrency, fuzz, contract, chaos & live integration suites | `tests/unit/`, `tests/security/`, `tests/integration/`, `tests/conftest.py` | Stage 1 & 3 |
| **pytest-cov** | Code Coverage | Line coverage measurement and `--cov-fail-under` enforcement (e.g., `>= 90%` gate on `core_agents/validation_llm.py`) | [test_code_quality_and_typing.py](../../tests/unit/test_code_quality_and_typing.py) | Stage 1 |
| **ruff** | Static Linting & Security | Repo-wide syntax/undefined-name (`E9, F63, F7, F82`) + Bandit security checks (`S102..S701`) across all 11 source targets + full default `ruff check` (`--line-length 120 --target-version py311` + inline FastAPI/Pydantic immutable-call `--config`) across 23 strict source & QA modules | [test_code_quality_and_typing.py](../../tests/unit/test_code_quality_and_typing.py), [scripts/ci.sh](../../scripts/ci.sh) | Stage 1 |
| **black** | Code Formatting | Deterministic formatting verification (`--check --line-length 120 --target-version py311`) across all 23 strict source & QA modules | [test_code_quality_and_typing.py](../../tests/unit/test_code_quality_and_typing.py), [scripts/ci.sh](../../scripts/ci.sh) | Stage 1 |
| **mypy** | Static Type Checking | Type safety (`--python-version 3.11 --ignore-missing-imports --follow-imports=silent`) across 18 strict core, gateway, MCP/A2A, LLM, extraction, config, validation & observability modules | [test_code_quality_and_typing.py](../../tests/unit/test_code_quality_and_typing.py), [scripts/ci.sh](../../scripts/ci.sh) | Stage 1 |
| **responses** | HTTP Mocking | Deterministic `requests` mocking for Agent API, Mock-ERP, A2A discovery/RPC, Lakera Guard v2 & HMAC push webhooks | [test_http_clients_responses.py](../../tests/unit/test_http_clients_responses.py) | Stage 1 |
| **semgrep** | SAST (Static AppSec) | Custom offline security scanner running 8 blocking rules across ~119 Python source files | [semgrep_rules.yaml](../../tests/security/semgrep_rules.yaml) + [test_sast_and_supply_chain.py](../../tests/security/test_sast_and_supply_chain.py) | Stage 2 |
| **trivy** | IaC, Secret & CVE Scanner | Scans 3 Dockerfiles & `compose.yaml` (IaC), tracked repo files (secret leaks), and all 3 `requirements.txt` (CRITICAL CVEs) | [test_sast_and_supply_chain.py](../../tests/security/test_sast_and_supply_chain.py) | Stage 2 |
| **locust** | Performance & Load | Weighted multi-user load script (`HealthCheckUser`, `InvoiceReadUser`, `AuditAssistantUser`) with automatic CI SLA exit-code listener | [locustfile.py](../../tests/integration/locustfile.py) + [test_locust_load_plan.py](../../tests/unit/test_locust_load_plan.py) | Stage 3 |
| **OWASP ZAP** | DAST (Dynamic AppSec) | Offline OWASP Top-10 HTTP security probes + live headless `zaproxy` quick-scan against running services | [zap_rules.tsv](../../tests/security/zap_rules.tsv) + [test_owasp_zap_dast.py](../../tests/security/test_owasp_zap_dast.py) | Stage 2 & 3 |

---

## 2. Step-by-Step Setup Guide

### 2.1 Prerequisites

| Requirement | Needed For | Notes |
|---|---|---|
| **Python 3.11+** | All unit & integration suites | Same runtime as `agent:v2.3.1` |
| **Core app dependencies** | Importing app modules during tests | Installed from `core_agents/requirements.txt` (or pre-baked inside `agent:v2.3.1`) |
| **Docker + Docker Compose** | Live integration, E2E, Locust live load & live ZAP scans | Not required for `tests/unit/` |
| **`trivy` CLI** *(optional locally, required in CI)* | Trivy IaC / secret / CVE gates | Skips gracefully locally if absent |
| **`zaproxy` CLI** *(optional locally, required in CI)* | Live OWASP ZAP DAST quick-scan | Offline OWASP Top-10 HTTP probes always run without `zaproxy` |

### 2.2 Single Unified Test Manifest (`tests/requirements.txt`) With Conflict-Free Semgrep Isolation

- **[tests/requirements.txt](../../tests/requirements.txt)** is the **single requirements file** under `tests/`.
  - Top-level entries pin `pytest`, `pytest-cov`, `pypdf`, `ruff`, `black`, `mypy`, `responses`, and `locust` (**100% additive and conflict-free** with `core_agents/requirements.txt`).
  - The `# isolated-sast: semgrep==1.190.0` directive pins Semgrep inside the exact same file. Why as a directive instead of a bare line? Because `semgrep==1.190.0` pins `mcp==1.29.0`, whereas `fastmcp` requires `mcp>=2.x`. `scripts/run_tests.py` (and CI) automatically parses `# isolated-sast:` and installs Semgrep into its own isolated virtualenv (`~/.cache/invoice-auditor/semgrep-venv`) via `uv venv` + `uv pip install`, keeping `uv pip install -r core_agents/requirements.txt -r tests/requirements.txt` 100% conflict-free while maintaining a single test manifest file.

### 2.3 Setup Option A — Local Machine (Recommended: Automatic Setup)

Use the built-in zero-dependency runner [scripts/run_tests.py](../../scripts/run_tests.py). It checks your active Python environment, auto-installs any missing packages from `tests/requirements.txt` via **`uv pip install`**, auto-provisions `semgrep` via **`uv venv` + `uv pip install`** into an isolated virtualenv if missing, detects `trivy`/`zaproxy`, and executes `pytest`:

```bash
# 1. Inspect what is installed vs missing (dry run, installs nothing)
python3 scripts/run_tests.py --check-deps

# 2. First-time setup + run all offline unit, AI eval, quality, SAST, Trivy & Locust suites
#    (Add --install-core if core_agents/requirements.txt is not yet installed in your venv)
python3 scripts/run_tests.py --install-core

# 3. Everyday runs (once core deps are present)
python3 scripts/run_tests.py                 # Full offline suite (tests/unit)
python3 scripts/run_tests.py --qa            # ruff, black, mypy, pytest-cov, responses + Agent/Tool/LLM suites
python3 scripts/run_tests.py --security      # Semgrep, Trivy, OWASP ZAP, Guardrails & Red-Team suites
python3 scripts/run_tests.py --load          # Locust load plan + real headless burst test
python3 scripts/run_tests.py --cov           # Full tests/unit with line-by-line coverage report
python3 scripts/run_tests.py --integration   # Live Docker integration, E2E & OWASP ZAP DAST
python3 scripts/run_tests.py --all           # Run unit, security, and integration suites
python3 scripts/run_tests.py --no-install    # Skip auto-install (pre-baked / air-gapped CI)

# Pass any extra pytest flags directly (e.g. filter by test name)
python3 scripts/run_tests.py --unit -k "validation_llm"
```

### 2.4 Setup Option B — Manual Virtualenv Setup (Without Auto-Runner)

If you prefer manual installation and invoking `pytest` directly:

```bash
# 1. Create and activate a Python 3.11 virtual environment
uv venv .venv --python 3.11
source .venv/bin/activate

# 2. Install application runtime + conflict-free QA/test packages via uv pip
uv pip install -r core_agents/requirements.txt -r tests/requirements.txt

# 3. Install Semgrep in an isolated virtualenv (reads # isolated-sast: from tests/requirements.txt via uv)
python3 scripts/run_tests.py --install-semgrep

# 4. Run tests directly with pytest
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit tests/security -v
```

> **Note:** If you run raw `pytest tests/unit` without installing optional tools (`ruff`, `black`, `mypy`, `semgrep`, `trivy`, `locust`, `responses`), those specific tool-gated tests automatically emit a clean `SKIPPED` status with the exact install command rather than failing with `ImportError`.

### 2.5 Setup Option C — Installing Optional Security CLIs (`trivy` & `zaproxy`)

```bash
# Trivy (Debian / Ubuntu)
sudo apt-get update && sudo apt-get install -y trivy
# Or via official installer script / Homebrew on macOS:
# brew install trivy

# OWASP ZAP (Linux snap or Docker image in CI)
sudo snap install zaproxy --classic
# Or in CI/CD without host install:
# docker run --rm --network host ghcr.io/zaproxy/zaproxy:stable zap-baseline.py -t http://127.0.0.1:8000
```

### 2.6 Setup Option D — CI/CD Pipeline Stages (GitHub Actions / Generic CI)

Drop these 3 sequential stages directly into any CI/CD workflow file:

```bash
# --- CI Pre-Step: Install deterministic dependencies via uv pip ---
uv pip install --system -r core_agents/requirements.txt -r tests/requirements.txt
python3 scripts/run_tests.py --install-semgrep

# --- Stage 1: Lint, Format, Type-Check, HTTP Contracts, AI Eval & Coverage ---
python3 scripts/run_tests.py --no-install --unit --cov

# (Or run individual CLI gates explicitly for separate CI badges/annotations:)
ruff check --select E9,F63,F7,F82,S102,S103,S301,S307,S501,S506,S602,S605,S701 \
  a2a_servers api config core_agents integrations mcp_servers mock_erp scripts streamlit_ui workflows main.py
black --check --line-length 120 \
  tests/unit/test_validation_llm.py tests/unit/test_http_clients_responses.py \
  tests/unit/test_code_quality_and_typing.py tests/security/test_sast_and_supply_chain.py tests/unit/test_locust_load_plan.py
mypy --ignore-missing-imports \
  api/schemas.py core_agents/coerce.py core_agents/domain.py core_agents/validation_llm.py integrations/guardrails/models.py

# --- Stage 2: SAST (Semgrep) & Container/Supply-Chain Security (Trivy) ---
~/.cache/invoice-auditor/semgrep-venv/bin/semgrep scan \
  --config tests/security/semgrep_rules.yaml --metrics=off --error \
  a2a_servers api config core_agents integrations mcp_servers mock_erp scripts streamlit_ui workflows main.py
trivy config --severity HIGH,CRITICAL --exit-code 1 \
  --skip-dirs .git,logs,outputs,data,tests \
  --skip-files core_agents/Dockerfile.dockerignore,mock_erp/Dockerfile.dockerignore,streamlit_ui/Dockerfile.dockerignore .
trivy fs --scanners secret --exit-code 1 --skip-dirs .git,logs,outputs,data,tests --skip-files .env .
trivy fs --scanners vuln --severity CRITICAL --exit-code 1 --skip-dirs .git,logs,outputs,data,tests .

# --- Stage 3: Live Docker Stack Integration, Load (Locust) & DAST (OWASP ZAP) ---
docker compose up --build -d
python3 scripts/run_tests.py --no-install --integration
locust -f tests/integration/locustfile.py --headless -u 20 -r 4 -t 30s --host http://127.0.0.1:8000 --only-summary
zaproxy -cmd -dir /tmp/zap_ci -host 127.0.0.1 -port 18090 -quickurl http://127.0.0.1:8000/health/live -quickout outputs/zap_report.xml
```

---

## 3. Complete Test Suite Catalog (What Each Test Verifies)

### A. Decoupled Agent, Tool & LLM Deep Unit Suites (`tests/unit/`)

| Test Module | Paired Log | What It Tests in Detail |
|---|---|---|
| [test_validation_llm.py](../../tests/unit/test_validation_llm.py) | [test_validation_llm.log](../../tests/unit/test_validation_llm.log) | `core_agents/validation_llm.py` — `normalize_check_code` (64-char DB cap), `summarize_deterministic`, structural guards, existing + intra-batch dedup, `line_no` bounds & `expected_value` fallback, Guardrails AI forbidden-action clamping (`approve`/`reject`), `max_findings` cap |
| [test_adk_model_and_bridge.py](../../tests/unit/test_adk_model_and_bridge.py) | [test_adk_model_and_bridge.log](../../tests/unit/test_adk_model_and_bridge.log) | `a2a_servers/adk/{model_adapter,mcp_bridge,validation_agent}.py` — 4-tier `resolve_tier_model`, Bedrock vs. Ollama `_clean_kwargs`, `_scrub_response` secret redaction, write-tool allowlist exclusion, W3C `traceparent` header provider, typed MCP error unpacking, RBAC denial, local fallback, MCP instruction provider, 4-stage ADK `SequentialAgent` order |
| [test_ollama_setup_and_llm_json.py](../../tests/unit/test_ollama_setup_and_llm_json.py) | [test_ollama_setup_and_llm_json.log](../../tests/unit/test_ollama_setup_and_llm_json.log) | `integrations/ollama_setup.py`, `integrations/llm.py`, `core_agents/rag_agents/ragas_adapter.py` — prefix stripping & tag matching, RAM/disk support gates, candidate base priority/dedup, `/api/tags` endpoint discovery failover, disabled auto-setup no-op, `complete_json` fenced/prose/error guards, RAGAS sync/async retries & `eval` embeddings |
| [test_a2a_client_and_mcp_registry.py](../../tests/unit/test_a2a_client_and_mcp_registry.py) | [test_a2a_client_and_mcp_registry.log](../../tests/unit/test_a2a_client_and_mcp_registry.log) | `integrations/a2a_client.py`, `integrations/mcp_client.py`, all 3 FastMCP servers — canonical A2A URLs, 3-state `_CircuitBreaker` (`CLOSED->OPEN->HALF-OPEN->CLOSED`), v1.0->v0.3 card discovery fallback & TTL cache, SSE `ErpUnavailableError` preservation, local handler registry & async RBAC, and exhaustive 29-tool FastMCP sweep (12 document + 7 validation + 10 rag) across least-privilege roles with zero-tool rogue-role verification |

### B. Component, AI Eval, Concurrency, Property/Fuzz & Chaos Suites (`tests/unit/`) & Security Suites (`tests/security/`)

| Test Module | Paired Log | What It Tests in Detail |
|---|---|---|
| [test_report_pdf.py](../../tests/unit/test_report_pdf.py) | [test_report_pdf.log](../../tests/unit/test_report_pdf.log) | `core_agents/report_pdf.py` — PDF 1.4 structure, byte-determinism, WinAnsi/non-cp1252 glyphs, PDF escaping, `review`/`document` badges, multi-page pagination & repeating headers, `pdfplumber` round-trip |
| [test_email_qualifier.py](../../tests/unit/test_email_qualifier.py) | [test_email_qualifier.log](../../tests/unit/test_email_qualifier.log) | `core_agents/email_qualifier.py` — OOO/Precedence headers, 7-language billing signals & false positives, inline logo heuristics, TXT/PNG/DOCX/PDF fast inspection, `standard` vs. `strict` qualification |
| [test_api_a2a_mcp_edge_cases.py](../../tests/unit/test_api_a2a_mcp_edge_cases.py) | [test_api_a2a_mcp_edge_cases.log](../../tests/unit/test_api_a2a_mcp_edge_cases.log) | `api/schemas.py`, `api/routes/routes.py`, `a2a_servers/common/{middleware,telemetry}.py`, `integrations/guardrails/{models,telemetry}.py` — strict Pydantic bounds, `SecretStr` redaction, 422/409/413/PDF endpoints, legacy `sessionId` normalization, W3C spans, guardrail telemetry |
| [test_ai_evaluation.py](../../tests/unit/test_ai_evaluation.py) | [test_ai_evaluation.log](../../tests/unit/test_ai_evaluation.log) | Golden-dataset AI/LLM/RAG benchmarks — multilingual structuring F1 (`>= 95%`), 12-scenario confusion matrix (`100%`), translation fidelity, Query Router accuracy (`>= 90%`), Text-to-SQL validation, RAG Recall@K/MRR & hallucination grounding, persona token budgets, LangGraph trajectory, hot-path latency SLAs (`< 50 ms`) |
| [test_security_redteam.py](../../tests/security/test_security_redteam.py) | [test_security_redteam.log](../../tests/security/test_security_redteam.log) | Adversarial red-team suite — multilingual & steganographic indirect prompt injections, chat jailbreaks, 24 SQL injection/escape attacks, A2A JWT forgery & RBAC escalation, 20 SSRF push webhook attacks, upload traversal, stored XSS, secret & PII zero-leakage |
| [test_guardrails.py](../../tests/security/test_guardrails.py) | [test_guardrails.log](../../tests/security/test_guardrails.log) | Responsible AI (RAI) guardrails suite — invisible Unicode/bidi stripping, secret & PII redaction, Lakera Guard v2 caching/fallback, indirect prompt injection HITL escalation, Guardrails AI financial grounding, allowed actions, translation fidelity, and token/SQL guards |
| [test_guardrails_live.py](../../tests/security/test_guardrails_live.py) | [test_guardrails_live.log](../../tests/security/test_guardrails_live.log) | Live Lakera Guard v2 security suite — verifies benign invoice/query pass-through and real-time direct/indirect prompt-injection detection (auto-skips when `LAKERA_GUARD_API_KEY` is unset) |
| [test_concurrency_and_idempotency.py](../../tests/unit/test_concurrency_and_idempotency.py) | [test_concurrency_and_idempotency.log](../../tests/unit/test_concurrency_and_idempotency.log) | Multi-thread/async race conditions — concurrent duplicate ingestion, HITL advisory-lock races (`InvoiceBusyError`), revalidation mutual exclusion, A2A task event sequencing & cancel registry, 429 backpressure cap, thread-safe metrics, cache invalidation, atomic report writes |
| [test_property_and_fuzz.py](../../tests/unit/test_property_and_fuzz.py) | [test_property_and_fuzz.log](../../tests/unit/test_property_and_fuzz.log) | Deterministic seeded property & fuzz tests — 500 decimal trials, 400 date/currency trials, 150 `Decimal` arithmetic & tolerance invariants, 60 PO tolerance pairs, 50 PDF/Email-PDF fuzz trials, BLAKE3/archive safety, 100 SQL mutation fuzz trials, invisible-char PII fuzzing, 30 malformed binary fuzz files |
| [test_contracts_and_chaos.py](../../tests/unit/test_contracts_and_chaos.py) | [test_contracts_and_chaos.log](../../tests/unit/test_contracts_and_chaos.log) | OpenAPI 3.x consumer contracts, A2A Agent Cards & FastMCP schemas, Redis/Qdrant/Mock-ERP/Lakera chaos outages, checkpointer crash-recovery, DR Qdrant wipe & rebuild equivalence, AST SAST & pinned-dependency audit |

### C. CI/CD Quality, HTTP Mocking, SAST, Supply-Chain, Load, DAST & Runner Suites

| Test Module | Paired Log | Tooling & What It Verifies |
|---|---|---|
| [test_run_tests_runner.py](../../tests/unit/test_run_tests_runner.py) | [test_run_tests_runner.log](../../tests/unit/test_run_tests_runner.log) | **`scripts/run_tests.py`** — unified `tests/requirements.txt` parsing, `# isolated-sast:` Semgrep conflict isolation, missing-package detection, auto-install vs. `--no-install`, isolated Semgrep venv provisioning, all CLI modes & `--check-deps` |
| [test_http_clients_responses.py](../../tests/unit/test_http_clients_responses.py) | [test_http_clients_responses.log](../../tests/unit/test_http_clients_responses.log) | **`responses`** — mocked HTTP contracts for Agent API, Mock-ERP, A2A discovery/RPC, Lakera Guard v2 timeout/flagging, and HMAC-signed push webhook retries |
| [test_code_quality_and_typing.py](../../tests/unit/test_code_quality_and_typing.py) | [test_code_quality_and_typing.log](../../tests/unit/test_code_quality_and_typing.log) | **`ruff`**, **`black`**, **`mypy`**, **`pytest-cov`** — fatal/security lint gate, formatting verification, static typing on 5 strict core modules, and end-to-end `>= 90%` coverage gate |
| [test_sast_and_supply_chain.py](../../tests/security/test_sast_and_supply_chain.py) | [test_sast_and_supply_chain.log](../../tests/security/test_sast_and_supply_chain.log) | **`semgrep`** & **`trivy`** — offline custom SAST scan (0 blocking findings), IaC Dockerfile/Compose scan (0 HIGH/CRITICAL), tracked-file secret scan (0 leaks), and dependency CRITICAL CVE scan (0 CRITICAL) |
| [test_locust_load_plan.py](../../tests/unit/test_locust_load_plan.py) | [test_locust_load_plan.log](../../tests/unit/test_locust_load_plan.log) | **`locust`** — validates [locustfile.py](../../tests/integration/locustfile.py), CI SLA exit-code listener, and runs a real headless Locust CLI burst against an ephemeral Agent FastAPI server (0% failures + CSV stats artifact) |
| [test_owasp_zap_dast.py](../../tests/security/test_owasp_zap_dast.py) | [test_owasp_zap_dast.log](../../tests/security/test_owasp_zap_dast.log) | **`OWASP ZAP`** — validates [zap_rules.tsv](../../tests/security/zap_rules.tsv), runs offline OWASP Top-10 HTTP DAST probes (XSS, traversal, SQLi, method guards, no stack-trace leaks), and executes live headless `zaproxy` quick-scan on an ephemeral localhost port & isolated `-dir` home when the stack is running |
| [test_e2e_and_chaos_live.py](../../tests/integration/test_e2e_and_chaos_live.py) | [test_e2e_and_chaos_live.log](../../tests/integration/test_e2e_and_chaos_live.log) | Live Docker stack E2E — live OpenAPI & health contracts, 20-request concurrent load/p95 SLA smoke, live duplicate upload idempotency, full upload -> HITL -> HTML/PDF -> Q&A lifecycle, live DR reindex, optional Playwright browser E2E |
| [test_email_pipeline_live.py](../../tests/integration/test_email_pipeline_live.py) | [test_email_pipeline_live.log](../../tests/integration/test_email_pipeline_live.log) | Live PostgreSQL + email pipeline ingestion & synthetic test-row teardown cleanup with clear skip diagnostics when Postgres/IMAP is offline |

---

## 4. How to Read & Understand Test Results and Logs

### 4.1 Understanding Pytest Statuses

| Status | Meaning | Action Needed |
|---|---|---|
| **`PASSED`** | Every assertion, security gate, or SLA threshold succeeded. | None — safe to merge/deploy. |
| **`SKIPPED`** | Test intentionally did not run because an external prerequisite is not active (e.g., Docker containers stopped for `*_live.py`, or optional host CLI `zaproxy` not installed). | **Normal in offline local runs.** Open the paired `.log` file to see the exact `SKIP:` reason and how to enable it. |
| **`FAILED`** | An assertion, lint/type/coverage gate, SAST rule, CVE check, or SLA threshold failed. | Read the pytest traceback AND the paired `.log` file to pinpoint the exact step (`--- [k/N] ---`) that failed. |
| **`ERROR`** | A fixture setup/teardown failed before the test body ran (usually environment/dependency mismatch or file permission). | Check Section 6 (Troubleshooting). |

### 4.2 Anatomy of Paired `.log` Files (Human-Readable by Design)

Every test module automatically writes a plain-English `.log` file right next to the test script (via `tests/log_helper.py`). For example, running `tests/security/test_sast_and_supply_chain.py` writes `tests/security/test_sast_and_supply_chain.log`.

Every line follows one consistent, non-complex format:
```text
YYYY-MM-DD HH:MM:SS | LEVEL   | module_name | message
```
And every test file uses clean visual section markers:
- `=== START: <Suite Title> ===` — marks the beginning of the run
- `--- [k/N] <Plain-English description of what is being tested> ---` — tells you exactly which step is running
- Indented metric lines (`  ...`) — exact counts, exit codes, latencies, scanned file totals, or assertion inputs
- `PASS [k/N]: <Summary of what passed>` — clear confirmation of success
- `SKIP: <Exact reason + how to enable>` — clear explanation when a live/optional test skips
- `=== END: <Suite Title> ===` — clean completion marker

#### Real Example 1 — Code Quality, Formatting, Typing & Coverage (`tests/unit/test_code_quality_and_typing.log`)
```text
2026-12-18 06:41:20 | INFO    | test_code_quality_and_typing | === START: Code Quality, Formatting, Typing & Coverage Gate Tests ===
2026-12-18 06:41:20 | INFO    | test_code_quality_and_typing | --- [1/4] ruff check: fatal syntax/undefined-name & security rules across entire repo ---
2026-12-18 06:41:20 | INFO    | test_code_quality_and_typing |   ruff exit=0 | output=All checks passed!
2026-12-18 06:41:20 | INFO    | test_code_quality_and_typing | PASS [1/4]: ruff check passed with 0 fatal/security findings across all 11 targets
2026-12-18 06:41:20 | INFO    | test_code_quality_and_typing | --- [2/4] black --check: deterministic code formatting verification ---
2026-12-18 06:41:21 | INFO    | test_code_quality_and_typing |   black check rc=0 | stderr=5 files would be left unchanged.
2026-12-18 06:41:21 | INFO    | test_code_quality_and_typing | PASS [2/4]: black --check passed cleanly across 5 checked modules
2026-12-18 06:41:21 | INFO    | test_code_quality_and_typing | --- [3/4] mypy: static type-checking gate on strict domain, schemas & guardrail models ---
2026-12-18 06:41:28 | INFO    | test_code_quality_and_typing |   mypy exit=0 | output=clean
2026-12-18 06:41:28 | INFO    | test_code_quality_and_typing | PASS [3/4]: mypy passed with 0 errors across 5 strict core modules
2026-12-18 06:41:28 | INFO    | test_code_quality_and_typing | --- [4/4] pytest-cov: live coverage gate (>= 90% on core_agents/validation_llm.py) ---
2026-12-18 06:41:59 | INFO    | test_code_quality_and_typing |   pytest-cov exit=0 | tail=6 passed, 7 warnings in 31.10s
2026-12-18 06:41:59 | INFO    | test_code_quality_and_typing | PASS [4/4]: pytest-cov end-to-end >= 90% coverage gate passed
2026-12-18 06:41:59 | INFO    | test_code_quality_and_typing | === END: Code Quality, Formatting, Typing & Coverage Gate Tests ===
```

#### Real Example 2 — SAST & Container/Supply-Chain Security (`tests/security/test_sast_and_supply_chain.log`)
```text
2026-12-18 06:41:59 | INFO    | test_sast_and_supply_chain | === START: SAST (Semgrep) & Container/Supply-Chain (Trivy) Security Tests ===
2026-12-18 06:41:59 | INFO    | test_sast_and_supply_chain | --- [1/4] Semgrep SAST scan with tests/security/semgrep_rules.yaml ---
2026-12-18 06:42:07 | INFO    | test_sast_and_supply_chain |   semgrep scanned files=118 | total_findings=0 | blocking_errors=0
2026-12-18 06:42:07 | INFO    | test_sast_and_supply_chain | PASS [1/4]: Semgrep SAST scan clean (0 blocking security findings)
2026-12-18 06:42:07 | INFO    | test_sast_and_supply_chain | --- [2/4] Trivy IaC config scan on all 3 Dockerfiles & compose.yaml (HIGH/CRITICAL) ---
2026-12-18 06:42:08 | INFO    | test_sast_and_supply_chain |   trivy config targets=3 | high_critical_fails=0
2026-12-18 06:42:08 | INFO    | test_sast_and_supply_chain | PASS [2/4]: Trivy IaC scan passed with 0 HIGH/CRITICAL misconfigurations
2026-12-18 06:42:08 | INFO    | test_sast_and_supply_chain | --- [3/4] Trivy filesystem secret scan (excludes gitignored .env & runtime dirs) ---
2026-12-18 06:42:10 | INFO    | test_sast_and_supply_chain |   trivy secret scan findings=0
2026-12-18 06:42:10 | INFO    | test_sast_and_supply_chain | PASS [3/4]: Trivy secret scan passed with 0 leaked secrets in tracked source files
2026-12-18 06:42:10 | INFO    | test_sast_and_supply_chain | --- [4/4] Trivy dependency vulnerability audit across all 3 requirements.txt files ---
2026-12-18 06:42:10 | INFO    | test_sast_and_supply_chain |   trivy CRITICAL CVEs across requirements.txt: 0 []
2026-12-18 06:42:10 | INFO    | test_sast_and_supply_chain | PASS [4/4]: Trivy dependency scan passed with 0 CRITICAL CVEs
2026-12-18 06:42:10 | INFO    | test_sast_and_supply_chain | === END: SAST (Semgrep) & Container/Supply-Chain (Trivy) Security Tests ===
```

#### Real Example 3 — Live Suite Skipping Cleanly When Docker Stack Is Stopped (`tests/security/test_owasp_zap_dast.log`)
```text
2026-12-18 06:37:01 | INFO    | test_owasp_zap_dast | === START: OWASP ZAP DAST Configuration, Offline Probes & Live Scan Tests ===
2026-12-18 06:37:01 | INFO    | test_owasp_zap_dast | --- [1/3] Validate tests/security/zap_rules.tsv OWASP ZAP DAST policy ---
2026-12-18 06:37:01 | INFO    | test_owasp_zap_dast | PASS [1/3]: zap_rules.tsv valid with 18 OWASP DAST rules
2026-12-18 06:37:01 | INFO    | test_owasp_zap_dast | --- [2/3] Offline OWASP Top-10 HTTP DAST probes (XSS, Traversal, SQLi, Method Guards) ---
2026-12-18 06:37:01 | INFO    | test_owasp_zap_dast | PASS [2/3]: All offline OWASP Top-10 HTTP security probes passed cleanly
2026-12-18 06:37:01 | INFO    | test_owasp_zap_dast | --- [3/3] Live OWASP ZAP headless quick-scan against http://127.0.0.1:8000 ---
2026-12-18 06:37:01 | WARNING | test_owasp_zap_dast | SKIP: Live agent API not reachable at http://127.0.0.1:8000 (start Docker stack to run live ZAP scan)
2026-12-18 06:37:01 | INFO    | test_owasp_zap_dast | === END: OWASP ZAP DAST Configuration, Offline Probes & Live Scan Tests ===
```

### 4.3 Interpreting Specialist Tool Reports

| Tool Report | Key Columns / Fields to Check | Pass / Fail Threshold |
|---|---|---|
| **`pytest-cov` (`--cov-report=term-missing`)** | `Stmts` (executable lines), `Miss` (uncovered lines), `Cover` (% covered), `Missing` (exact line numbers needing tests) | `core_agents/validation_llm.py` enforces `--cov-fail-under=90` (currently `>= 90%` passing). |
| **Locust (`locustfile.py` + CSV stats)** | `Request Count`, `Failure Count` (`fail_ratio`), `Median`, `95%` (p95 latency ms), `Requests/s` | CI listener exits with code **`1`** automatically if `fail_ratio > 0.02` (> 2% failures) OR `p95 > 2000 ms` (configurable via `LOCUST_MAX_FAIL_RATIO` and `LOCUST_MAX_P95_MS`). |
| **Semgrep (`--json` / `--error`)** | `results[].check_id`, `path`, `start.line`, `extra.severity` (`ERROR` vs `WARNING`) | **0** blocking `ERROR` findings across all 8 custom rules in `tests/security/semgrep_rules.yaml`. |
| **Trivy (`config` / `fs`)** | `Target`, `VulnerabilityID` / `AVDID`, `Severity` (`CRITICAL`, `HIGH`), `InstalledVersion` -> `FixedVersion` | **0** `HIGH`/`CRITICAL` IaC misconfigs, **0** tracked-file secrets, **0** `CRITICAL` CVEs in `requirements.txt`. |
| **OWASP ZAP (`zap_rules.tsv` + XML report)** | Alert `riskdesc` (`High`, `Medium`, `Low`, `Informational`), `url`, `evidence`, `solution` | **0** `High` risk alerts; offline probes assert zero reflected XSS, zero path traversal, zero SQLi errors, and zero raw stack traces. |

### 4.4 Verified Baseline Results Summary

| Suite Scope | Result | Key Metrics |
|---|---|---|
| **Full Offline Unit + Security + Offline Integration Suite** (`tests/unit` + `tests/security` + non-live `tests/integration`) | **520 passed, 16 live-skipped, 0 failed, 0 errors** | 100% pass rate on every offline check |
| **Decoupled Agent / Tool / LLM Suites** (4 modules) | **26 passed, 0 failed** | Exhaustive 29-tool FastMCP RBAC sweep + 4-tier ADK + 3-state A2A breaker |
| **Code Quality & Typing Gate** (`ruff`, `black`, `mypy`, `pytest-cov`) | **4 passed, 0 failed** | `0` Ruff errors, `0` Black diffs, `0` Mypy errors, `>= 90%` coverage gate |
| **SAST & Supply-Chain Gate** (`semgrep`, `trivy`) | **4 passed, 0 failed** | `0` Semgrep findings (118 files), `0` Trivy IaC/secret/CRITICAL CVE findings |
| **Locust Load & SLA Verification** (`test_locust_load_plan.py`) | **3 passed, 0 failed** | Real headless Locust burst with `0%` request failures + CSV artifact |
| **Auto-Bootstrapping Runner** (`test_run_tests_runner.py`) | **6 passed, 0 failed** | Conflict-free dev deps + isolated Semgrep venv auto-provisioning verified |

---

## 5. Security Remediations Verified by the Suite

- **Jinja2 Autoescape Hardening ([config/prompts.py](../../config/prompts.py)):** Flagged by both **Ruff (`S701`)** and **Semgrep (`invoice-auditor-no-jinja-autoescape-false`)** for `autoescape=False`. Hardened to `select_autoescape(enabled_extensions=("html", "htm", "xml"), default_for_string=False, default=False)` so Markdown LLM prompt templates remain byte-identical while HTML/XML templates auto-escape by default — verified back to **0 findings** in both Ruff and Semgrep.
- **Unified Manifest & Conflict Isolation ([tests/requirements.txt](../../tests/requirements.txt)):** Prevented `semgrep==1.190.0` (`mcp==1.29.0`) from downgrading `fastmcp`'s `mcp>=2.x` runtime by declaring `# isolated-sast: semgrep==1.190.0` inside the single unified `tests/requirements.txt` and auto-installing it into an isolated virtualenv.
- **Live Email Integration Cleanup ([tests/integration/test_email_pipeline_live.py](../../tests/integration/test_email_pipeline_live.py)):** Fixed a broken `apply_live_env` import, added a safe `live_agent_pool` fixture with automatic synthetic test-row teardown cleanup, and added structured skip/progress logging.

---

## 6. Troubleshooting & Common Issues

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: No module named 'mcp.server.context'` | `semgrep` was manually installed into the same venv as `core_agents/requirements.txt`, downgrading `mcp` from `2.x` to `1.29.0`. | Reinstall `mcp>=2.3.0` (or `pip install -r core_agents/requirements.txt`) and install Semgrep in an isolated venv via `python3 scripts/run_tests.py --install-semgrep`. |
| `PermissionError` writing `tests/**/*.log` | Earlier test run executed inside Docker as `root`, creating `root`-owned `.log` files. | Always pass `--user "$(id -u):$(id -g)"` with `docker run`, or delete stale root-owned `.log` files so pytest recreates them as your user. |
| `trivy` fails with `no space left on device` on `/` | Trivy downloads its vulnerability DB into `~/.cache/trivy` on a tight root partition. | Point Trivy's cache to a larger filesystem: `export TRIVY_CACHE_DIR=/tmp/trivy_cache`. |
| Live integration tests show `SKIPPED` | Docker Compose stack (`http://127.0.0.1:8000`, Postgres, Qdrant, Redis) is not running. | Start the stack with `docker compose up -d`, wait for healthy status (`docker compose ps`), and re-run `python3 scripts/run_tests.py --integration`. |
| `LiteLLM` tries to fetch model cost map from GitHub offline | Network-restricted CI or local offline environment. | Set `LITELLM_LOCAL_MODEL_COST_MAP=True` (already set automatically by `scripts/run_tests.py`). |

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Expand Strict Formatting & Mypy Scope** | `black --check` and `mypy` currently gate core model, observability, and QA modules in CI Stage 1. | Gradually expand `black` and `mypy` coverage across `workflows/`, `core_agents/`, and `api/` until the full codebase is strictly checked. |
| **Raise Coverage Threshold Progressively** | CI enforces `--cov-fail-under=60` via `tests/.coveragerc`. | Ratchet the minimum threshold up to `75%–80%` as additional edge-case unit tests are added. |
| **Browser-Level E2E UI Tests** | Streamlit UI is verified via `AppTest` unit tests and live HTTP health/API checks. | Add a small Playwright smoke test covering login/upload → HITL correction → approve → Audit Assistant query in a real browser. |
| **Automated AI Regression Golden Set** | `test_ai_evaluation.py` runs deterministic mocked RAGAS/eval checks offline. | Add an opt-in nightly live benchmark against a fixed multilingual invoice corpus to track extraction, translation, and RAGAS score drift over time. |
