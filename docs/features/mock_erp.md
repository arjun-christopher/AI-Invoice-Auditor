# Mock-ERP Microservice & Master Data Guide

> **Audience:** Written for anyone—including non-technical finance reviewers, system architects, and developers. It explains in plain English what the standalone **Mock-ERP** service does, what Purchase Order, Vendor, and SKU master data it serves from PostgreSQL, why the AI Agent is strictly required to call it over HTTP (and is forbidden from reading ERP SQL tables directly), how the Agent's resilient HTTP client handles retries and outages, and how offline and live container tests verify every endpoint.

---

## 1. What This Service Does (in Plain English)

In a real production system, the accounts-payable auditor is completely separate from the ERP system (such as SAP, Oracle, or NetSuite). Whenever an invoice arrives, the auditor calls the ERP's API to verify what was actually authorized to buy:
- *"Does Purchase Order `PO-1004` exist, and what items, quantities, prices, and currency did we authorize?"*
- *"Is vendor `VEND-004` an approved supplier in our vendor master, and what is their official name and currency?"*
- *"What GST/tax percentage applies to item `SKU-301`?"*

Our standalone **`mock-erp`** microservice (`mock-erp:v2.0.2`) provides that exact service boundary:
1. **Backed by PostgreSQL `erp` schema:** On first startup of an empty `pgdata` volume, `10_erp_schema.sql` creates the 4 ERP tables and `15_erp_seed.sh` automatically seeds `data/ERP_mockdata/*.json`.
2. **Database-Enforced Service Boundary (Spec 3.4):** Even though `mock-erp` and `agent` share one PostgreSQL server, PostgreSQL **explicitly revokes all access on `erp.*` from `agent_app`** (`REVOKE ALL ON SCHEMA erp`). Only `mock-erp`'s dedicated read-only role (`erp_service`) can read `erp.*`—guaranteeing the agent can never cheat and bypass the HTTP API!
3. **Stateless & Horizontally Scalable:** Holds zero local files or session state; executes fast read-only SQL queries through a dedicated connection pool.
4. **Clean Port Separation:** Listens on container port `8000` (other containers call `http://mock-erp:8000`) and exposes host port **`8001`** (`http://localhost:8001/docs`) so it never collides with the Agent's host port `8000`.

---

## 2. Where Everything Lives in the Project

```text
.
├── mock_erp/
│   ├── main.py                       # FastAPI app: fail-fast DB pool lifespan + all 7 read-only REST endpoints
│   ├── db.py                         # psycopg ConnectionPool (erp_service, search_path=erp), normalized lookups & _dsn()
│   ├── models.py                     # Pydantic response schemas: Vendor, Sku, PoLine, PurchaseOrder (exact Decimal)
│   ├── requirements.txt              # Slim 4-package list: fastapi, uvicorn, pydantic, psycopg[binary,pool]
│   ├── Dockerfile                    # 2-stage BuildKit image using pinned uv pip, shared uv-cache & COPY --link (non-root UID 10002)
│   └── Dockerfile.dockerignore       # Per-Dockerfile BuildKit ignore: default-deny `*`, allows requirements.txt & *.py, excludes Dockerfile*
├── integrations/
│   └── erp_client.py                 # Agent's HTTP client: 3-attempt backoff, per-run cache, 404->None vs 5xx->ErpUnavailableError
├── data/ERP_mockdata/
│   ├── vendors.json                  # 6 global logistics suppliers (UK, USA, Spain, Germany, India)
│   ├── sku_master.json               # 11 logistics/packaging SKUs with GST rates (0%..18%)
│   └── po_records.json               # 6 Purchase Orders (PO-1001 .. PO-1006) with 11 line items
├── deploy/postgres/initdb/
│   ├── 10_erp_schema.sql             # erp.{vendors, skus, purchase_orders, po_line_items}
│   └── 15_erp_seed.sh                # Automatic JSON -> PostgreSQL seed loader on fresh volume
└── tests/
    ├── unit/
    │   ├── test_mock_erp.py          # 6 offline unit tests (seed integrity, TestClient API, normalized POs, DSN encoding)
    │   └── test_mock_erp.log         # Grouped log
    └── integration/
        ├── test_mock_erp_live.py     # 4 live tests hitting :8001 + real ErpClient + Business Validation
        └── test_mock_erp_live.log    # Grouped log
```

---

## 3. Service Architecture & All 7 Endpoints

```mermaid
flowchart LR
    AG["agent container\n(integrations/erp_client.py)\n3x retry + per-run cache"] -->|"GET http://mock-erp:8000\n/po/{po} | /vendor/{vid} | /sku/{code}"| ERP["mock-erp container\nFastAPI + Uvicorn (:8000)\nHost mapped: :8001"]
    ERP -->|"role: erp_service\n(SELECT-only on erp.*)"| PG[("postgres:16 (:5432)\nerp schema")]
```

| Endpoint | Response Model | Lookup Behavior | Status Codes |
|---|---|---|---|
| `GET /health` | `{"status": "ok"|"degraded", "postgres": bool}` | Runs `SELECT 1` via `db.ping()` | `200` / `503` |
| `GET /po/{po_number}` | `PurchaseOrder` (`po_number`, `vendor_id`, ordered `line_items`) | **Case-, space-, and hyphen-insensitive:** `"PO-1004"`, `"po-1004"`, `"PO 1004"`, and `"po1004"` all match `PO-1004`! | `200` / `404` |
| `GET /vendor/{vendor_id}` | `Vendor` (`vendor_id`, `vendor_name`, `country`, `currency`) | Case-insensitive `upper(vendor_id) = upper(%s)` | `200` / `404` |
| `GET /sku/{item_code}` | `Sku` (`item_code`, `category`, `uom`, `gst_rate`) | Case-insensitive `upper(item_code) = upper(%s)` | `200` / `404` |
| `GET /pos` | `list[PurchaseOrder]` | All 6 Purchase Orders ordered by `po_number` | `200` |
| `GET /vendors` | `list[Vendor]` | All 6 Vendors ordered by `vendor_id` | `200` |
| `GET /skus` | `list[Sku]` | All 11 SKUs ordered by `item_code` | `200` |

### Seeded Master Data Snapshot (`data/ERP_mockdata/`)

| PO Number | Vendor ID | Vendor Name | Country | Currency | Line Items (SKU · Qty × Unit Price) |
|---|---|---|---|---|---|
| `PO-1001` | `VEND-001` | Global Logistics Ltd | UK | `USD` | `SKU-001` (50 × 12.00), `SKU-002` (120 × 3.00), `SKU-003` (30 × 15.00) |
| `PO-1002` | `VEND-002` | BlueOcean Transport Co. | USA | `USD` | `SKU-101` (200 × 1.25) |
| `PO-1003` | `VEND-003` | Transporte Ibérico S.A. | Spain | `EUR` | `SKU-201` (100 × 2.50), `SKU-202` (300 × 0.30) |
| `PO-1004` | `VEND-004` | HafenLogistik GmbH | Germany | `EUR` | `SKU-301` (40 × 25.00), `SKU-302` (60 × 10.00) |
| `PO-1005` | `VEND-005` | SwiftMove Couriers | USA | `USD` | `SKU-401` (1 × 120.00), `SKU-402` (25 × 4.50) |
| `PO-1006` | `VEND-006` | OceanFreight Pvt Ltd | India | `INR` | `SKU-501` (5 × 8000.00) |

*(Note: Because `15_erp_seed.sh` runs only on an empty `pgdata` volume, if you edit the JSON files later, recreate the volume with `docker compose down -v && docker compose up -d`.)*

---

## 4. Detailed Script-by-Script Walkthrough

### A. `mock_erp/main.py` — FastAPI Service, Structured Logging & Fail-Fast Lifespan
- Configures UTC structured stdout logging (`YYYY-MM-DDTHH:MM:SS.mmmZ | LEVEL | mock-erp | <component> | <message>`) honoring `LOG_LEVEL` (Spec 8.1 stdout-only).
- Opens the PostgreSQL connection pool inside `lifespan` via `db.open_pool()` (logging `event=pool_ready` and `event=startup_ready`). If PostgreSQL is unreachable after 60 seconds, startup raises and exits non-zero rather than serving broken responses.
- Cleanly closes the pool on shutdown (`SIGTERM`) with `event=shutdown_complete`.
- Runs an HTTP access middleware (`mock_erp.http`, paired with Uvicorn `--no-access-log`) that suppresses routine `200 OK` `/health` Docker probe spam while logging every PO/Vendor/SKU lookup, `404` miss (`WARNING`), `503` degraded health probe (`WARNING`), and `5xx` error (`ERROR`) with `duration_ms`.
- Real-time log collection starts automatically on `docker compose up -d` (`integrations/log_collector.py`), streaming normalized `mock-erp` logs and health telemetry into **`logs/mock-erp/<YYYY-MM-DD_HH-MM-SS>.log`** and **`logs/system/<YYYY-MM-DD_HH-MM-SS>.log`** (see [Logging & Real-Time Observability](logging_and_observability.md)).
- Every endpoint uses synchronous `def` (FastAPI threadpool) and returns strictly validated Pydantic models (`PurchaseOrder`, `Vendor`, `Sku`), returning clean HTTP `404` when a record does not exist.

### B. `mock_erp/db.py` — Normalized Lookups & Safe Connection Pool
- **`_dsn()`:** Reads `ERP_DB_USER`, `ERP_DB_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`, and `POSTGRES_DB` and safely percent-encodes special password characters via `urllib.parse.quote(..., safe="")`.
- **`open_pool()`:** Opens a `psycopg_pool.ConnectionPool` (`min_size=1, max_size=8`, `row_factory=dict_row`, `options="-c search_path=erp"`).
- **Flexible PO Matching (`fetch_po`):** Real-world invoices print PO numbers inconsistently (`"PO-1004"`, `"po 1004"`, `"PO1004"`). `fetch_po` strips spaces and hyphens on both sides in SQL:
  ```sql
  WHERE upper(replace(replace(po_number, ' ', ''), '-', '')) =
        upper(replace(replace(%s, ' ', ''), '-', ''))
  ```
  and then fetches ordered `erp.po_line_items ORDER BY line_no`.

### C. `mock_erp/models.py` — Exact Decimal Schemas
- Uses Python **`Decimal`** (never `float`) for `Sku.gst_rate`, `PoLine.qty`, and `PoLine.unit_price`, guaranteeing zero floating-point rounding drift between Postgres `NUMERIC`, JSON serialization, and the Agent's business validation math.

### D. `integrations/erp_client.py` — Agent's Resilient HTTP Client
Called by `core_agents/business_validation.py` as a context manager (`with ErpClient() as erp:`):
- **404 vs. 5xx/Timeout Distinction (Critical Safety Rule!):**
  - **HTTP `404` → returns `None`:** Means *"PO/Vendor/SKU does not exist in ERP"* — a **business discrepancy** (`po_not_found`, `vendor_not_found`, `sku_not_found`).
  - **HTTP `5xx` or Network/Timeout Error → retries 3 times (`0.5s`, `1.0s`, `1.5s` backoff), then raises `ErpUnavailableError`:** Means a **technical outage** — the invoice moves to `status = 'validation_error'` and is **NEVER accidentally approved** just because the ERP went down!
- **Per-Validation In-Memory Cache (`self._cache`):** If an invoice references the same SKU or PO multiple times during one validation pass, `ErpClient` serves the repeat lookup from its short-lived per-run dict without making duplicate HTTP calls.
- **URL Path Safety:** Safely percent-encodes `po_number`, `vendor_id`, and `item_code` via `quote(..., safe="")` so an item code containing `/` (like `SKU/1`) becomes `/sku/SKU%2F1` instead of breaking the URL path!

---

## 5. Configuration & Failure Handling

| Environment Variable | Default | Used By | Purpose |
|---|---|---|---|
| `ERP_DB_USER` / `ERP_DB_PASSWORD` | *(required from `.env`)* | `mock-erp` | Read-only `erp_service` PostgreSQL credentials. |
| `ERP_BASE_URL` | `http://mock-erp:8000` | `agent` (`ErpClient`) | Internal Docker service URL for ERP calls. |
| `ERP_TIMEOUT_SECONDS` | `5.0` | `agent` (`ErpClient`) | Per-attempt HTTP timeout before retry. |
| `ERP_URL` | `http://mock-erp:8000` | `streamlit-ui` | Internal Docker URL used by Dashboard Data page. |

| Edge Case / Failure Scenario | Exact System Behavior |
|---|---|
| Invoice prints `"po 1004"` or `"PO1004"` instead of `"PO-1004"` | `mock_erp/db.py → fetch_po()` normalizes spaces/hyphens/case and returns `PO-1004` cleanly. |
| Invoice references unknown `PO-9999` | `mock-erp` returns `404` → `ErpClient` returns `None` → Validation records `po_not_found` (`action: reject`). |
| `mock-erp` temporarily returns `503` or times out | `ErpClient` retries 3 times (`0.5s`, `1.0s`, `1.5s`). If still down, raises `ErpUnavailableError` → invoice saved as `validation_error` (re-validatable later from Dashboard). |
| Postgres is down when `/health` is called | `mock-erp` returns HTTP `503 {"status": "degraded", "postgres": false}` → Docker marks container unhealthy. |

### Docker Image Version History (`mock-erp`)

| Version | Summary | Details |
|---|---|---|
| `v1.0.0` | Initial build | Initial slim FastAPI + `psycopg` build on `python:3.11.13-slim-bookworm` with non-root `USER app`. |
| `v1.1.0` | Restructure build layers | Two-stage BuildKit stacking isolating `/opt/venv` beneath `APP_UID` and app modules. |
| `v2.0.0` | Used `uv pip install` | Switched Stage 1 to pinned `uv` (`ghcr.io/astral-sh/uv:0.6.14`), `uv venv`, `--no-compile`, BuildKit cache mount, and artifact pruning (`273 MB` → `227 MB`). |
| `v2.0.1` | Optimize build | Added `COPY --link`, shared `id=uv-cache` mount across services, and parallel `COMPOSE_BAKE=true` builds. |
| `v2.0.2` *(current)* | Faster build & cleanup | Single-layer bind-mounted Stage 1 (`uv` + `requirements.txt`), fast Python pruning of bundled `tests/` & C/Cython headers/stubs, and `useradd --no-log-init` + `WORKDIR /app` before `COPY --link /opt/venv`. |

*(See [Docker Containerization & Image Build Layers](docker_and_image_builds.md) for the full layer stack.)*

---

## 6. Automated Tests & Grouped Logs

- **Offline Unit Suite (6 tests):** [tests/unit/test_mock_erp.py](../../tests/unit/test_mock_erp.py) → [tests/unit/test_mock_erp.log](../../tests/unit/test_mock_erp.log)
- **Live Container Integration Suite (4 tests):** [tests/integration/test_mock_erp_live.py](../../tests/integration/test_mock_erp_live.py) → [tests/integration/test_mock_erp_live.log](../../tests/integration/test_mock_erp_live.log)

### Complete Test Coverage Table

| Suite | # | Test Function | What It Verifies |
|---|---|---|---|
| Unit | 1 | `test_erp_seed_json_referential_integrity` | Loads `vendors.json`, `sku_master.json`, `po_records.json` verifying every PO references a real vendor & real SKUs with positive prices/quantities. |
| Unit | 2 | `test_mock_erp_health_endpoint_ok_and_degraded` | Verifies `GET /health` returns `200 ok` when `db.ping()` succeeds and `503 degraded` when Postgres fails. |
| Unit | 3 | `test_mock_erp_po_lookup_exact_normalized_and_404` | Verifies `PO-1004`, `po-1004`, `PO 1004`, `po1004` all return `200` with 2 ordered lines, and unknown PO returns `404`. |
| Unit | 4 | `test_mock_erp_vendor_and_sku_lookups_and_404` | Verifies case-insensitive `/vendor/VEND-004` and `/sku/SKU-301` (`gst_rate=10`) + `404`s on unknown IDs. |
| Unit | 5 | `test_mock_erp_list_endpoints_for_dashboard` | Verifies `/pos` (`6`), `/vendors` (`6`), and `/skus` (`11`) return exact master counts. |
| Unit | 6 | `test_mock_erp_dsn_url_encoding` | Verifies `mock_erp/db.py → _dsn()` safely percent-encodes special password characters. |
| Live | 1 | `test_live_mock_erp_health_and_seed_collections` | Calls live `http://127.0.0.1:8001` confirming `/health == 200` and live DB counts (`6` POs, `6` vendors, `11` SKUs) match JSON seeds. |
| Live | 2 | `test_live_mock_erp_po_vendor_sku_lookups_and_404s` | Verifies live normalized PO lookups, case-insensitive vendor/SKU queries, and `404` responses against live PostgreSQL `erp` schema. |
| Live | 3 | `test_live_erp_client_against_container` | Uses real `integrations/erp_client.py → ErpClient` against live container (verifying `PO-1003`, `VEND-003`, `SKU-201`, and `404 → None`). |
| Live | 4 | `test_business_validation_against_live_mock_erp` | Runs real `core_agents/business_validation.py` live over HTTP verifying clean match, price mismatch, currency mismatch, and unknown PO! |

### Real Log Excerpt from `tests/integration/test_mock_erp_live.log`

```text
2026-11-20 04:55:28 | INFO    | test_mock_erp_live | === START: Live Mock-ERP Container Integration Tests ===
2026-11-20 04:55:29 | INFO    | test_mock_erp_live | --- [1/4] Live mock-erp /health, /pos, /vendors, /skus match ERP_mockdata JSON ---
2026-11-20 04:55:29 | INFO    | test_mock_erp_live |   live counts: pos=6 vendors=6 skus=11
2026-11-20 04:55:29 | INFO    | test_mock_erp_live | PASS [1/4]: Live mock-erp health and all seeded ERP master collections verified
2026-11-20 04:55:29 | INFO    | test_mock_erp_live | --- [3/4] Real integrations/erp_client.py ErpClient calling live mock-erp ---
2026-11-20 04:55:29 | INFO    | test_mock_erp_live |   PO-1003 vendor=VEND-003 | vendor_name=Transporte Ibérico S.A. | SKU-201 gst=10.00 | missing=None
2026-11-20 04:55:29 | INFO    | test_mock_erp_live | PASS [4/4]: Clean match, price mismatch, currency mismatch, and unknown PO verified against live mock-erp
```

### Manual Verification & Copy-Paste `curl` Commands

| URL | Method | Purpose |
|---|---|---|
| `http://localhost:8001/health` | `GET` | Service readiness probe verifying PostgreSQL `erp` schema connectivity (`200 ok` / `503 degraded`) |
| `http://localhost:8001/metrics` | `GET` | Prometheus metrics endpoint scraped by Prometheus |
| `http://localhost:8001/docs` · `http://localhost:8001/openapi.json` | `GET` | Interactive FastAPI Swagger UI & OpenAPI spec (also scanned by OWASP ZAP in CI) |
| `http://localhost:8001/pos` | `GET` | List all seeded Purchase Orders (`6` POs + line items) |
| `http://localhost:8001/po/{po_number}` | `GET` | Fetch one Purchase Order (normalized lookup: `PO-1004`, `po-1004`, `po1004` all resolve) |
| `http://localhost:8001/vendors` | `GET` | List all seeded Vendors (`6` vendors) |
| `http://localhost:8001/vendor/{vendor_id}` | `GET` | Fetch one Vendor (case-insensitive, e.g. `VEND-004`) |
| `http://localhost:8001/skus` | `GET` | List all seeded SKU master items (`11` SKUs) |
| `http://localhost:8001/sku/{item_code}` | `GET` | Fetch one SKU master item including GST/tax rate (e.g. `SKU-301`) |

```bash
# Health, Prometheus metrics & OpenAPI schema
curl -s http://localhost:8001/health | python3 -m json.tool
curl -s http://localhost:8001/metrics | head -n 20
curl -s http://localhost:8001/openapi.json | python3 -c "import sys,json; d=json.load(sys.stdin); print(sorted(d['paths']))"

# Master collections
curl -s http://localhost:8001/pos | python3 -m json.tool
curl -s http://localhost:8001/vendors | python3 -m json.tool
curl -s http://localhost:8001/skus | python3 -m json.tool

# Exact & normalized single-record lookups + 404 verification
curl -s http://localhost:8001/po/PO-1004 | python3 -m json.tool
curl -s http://localhost:8001/po/po1004 | python3 -m json.tool
curl -s http://localhost:8001/vendor/VEND-004 | python3 -m json.tool
curl -s http://localhost:8001/sku/SKU-301 | python3 -m json.tool
curl -i -s http://localhost:8001/po/PO-UNKNOWN | head -n 8
```

### How to Run Automated Tests

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_mock_erp.py tests/integration/test_mock_erp_live.py -v
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Live ERP Connector Adapter** | Serves seeded master data from PostgreSQL `erp` schema (`GET` read-only endpoints). | Add a pluggable ERP provider interface (e.g., SAP OData / NetSuite / Oracle Fusion adapter) behind the same HTTP contract. |
| **Pagination & Filtering** | `/pos`, `/vendors`, and `/skus` return full collections in a single payload. | Add optional `limit`, `offset`, `vendor_id`, and `updated_since` query parameters for larger master-data catalogs. |
| **Service-to-Service Auth** | Relies on isolated internal Docker/K8s network boundaries with no API auth header. | Support optional shared Bearer token / mTLS verification between `agent` and `mock-erp`. |
| **Write-Back & Goods Receipt (3-Way Match)** | Supports 2-way Invoice ↔ PO matching only (read-only ERP boundary). | Add optional Goods Receipt Note (GRN) lookup endpoints and an approved-invoice posting webhook for full 3-way matching. |
