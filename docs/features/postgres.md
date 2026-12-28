# PostgreSQL 16 Database Architecture Guide

> **Audience:** Written for anyone—including non-technical finance stakeholders, auditors, and database engineers. It explains why PostgreSQL is the single permanent source of truth for the entire AI Invoice Auditor, how one database safely holds three strictly separated rooms (schemas) with three locked keys (roles), how tamper-proof append-only triggers protect financial history, how connection pools and advisory locks prevent double-click bugs, and how both offline and live container tests prove every rule.

---

## 1. What PostgreSQL Stores (in Plain English)

Think of **PostgreSQL 16** (stored on the durable Docker volume `pgdata`) as a **fireproof bank vault with three locked rooms inside one building** (`invoice_auditor`).

Every single number extracted from an invoice, every ERP master record, every AI discrepancy report, every human correction, and every paused LangGraph review checkpoint lives permanently in this vault. Original PDF/DOCX/PNG binaries stay on the filesystem volume (`data/processed/`, `data/failed/`) so the database stays fast and lean—only each file's path, byte size, and 64-character BLAKE3 fingerprint are stored in SQL.

### The Three Isolated Rooms (Schemas) & Three Locked Keys (Roles)

| Schema (Room) | Who Can Write? | Who Can Read? | Tables & Views Inside | Why It Is Isolated |
|---|---|---|---|---|
| **`agent`** | `agent_app` (owner) | `agent_app` only | `checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`, **`a2a_tasks`**, **`a2a_task_events`**, **`a2a_push_configs`**, **`a2a_push_subscriptions`**, **`a2a_push_deliveries`** | LangGraph's durable working memory (`PostgresSaver`) **plus** durable A2A Protocol v1.0+ task snapshots, ordered SSE event logs (`tasks/resubscribe`), idempotency keys (`uq_a2a_tasks_idempotency`), per-task & global hashed push webhook registrations, and push delivery audit logs (`a2a_servers/common/task_store.py`). All survive container restarts (`docker compose down && up -d`) and reset cleanly on `down -v`. |
| **`erp`** | Seeded once on fresh volume (`15_erp_seed.sh`) | **`erp_service`** (`mock-erp`) **ONLY** | `vendors`, `skus`, `purchase_orders`, `po_line_items` | ERP master catalog. **`agent_app` is explicitly banned (`REVOKE ALL ON SCHEMA erp`)**, forcing all ERP lookups through the `mock-erp` HTTP API (Spec 3.4)! |
| **`audit`** | `agent_app` | `agent_app`, **`audit_reader`** (`streamlit-ui` + Text-to-SQL) | `invoice_audit`, `invoice_line_items`, `reports`, `discrepancies`, `human_feedback`, `file_events`, view `v_invoice_summary` | Permanent financial audit ledger. Append-only tables cannot be modified or deleted even by `agent_app`! |

---

## 2. Where Everything Lives in the Project

```text
.
├── deploy/postgres/initdb/               # Runs ONCE alphabetically on a fresh pgdata volume (`down -v`)
│   ├── 00_roles.sh                       # Creates 3 roles (from .env), revokes PUBLIC, creates 3 schemas & role defaults
│   ├── 10_erp_schema.sql                 # Creates erp.{vendors, skus, purchase_orders, po_line_items}
│   ├── 15_erp_seed.sh                    # Loads /erp_data/*.json into erp.* via PostgreSQL jsonb_array_elements
│   ├── 20_audit_schema.sql               # Creates all 6 audit tables, indexes, 4 append-only triggers & v_invoice_summary
│   └── 90_grants.sh                      # Applies least-privilege GRANTs and explicitly REVOKEs erp from agent_app
├── integrations/
│   ├── pool.py                           # 3 psycopg ConnectionPools: agent, checkpointer (autocommit), reader
│   ├── repositories.py                   # Single SQL module for audit.* (atomic transactions, %s parameterized SQL)
│   └── locks.py                          # Per-invoice mutual exclusion via pg_try_advisory_lock
├── workflows/
│   └── checkpointer.py                   # Initializes LangGraph PostgresSaver on the `agent` schema pool
├── a2a_servers/common/
│   └── task_store.py                     # Durable PostgresA2ATaskStore & PushConfigStore (agent.a2a_{tasks,task_events,push_configs}, native psycopg — zero SQLAlchemy)
└── tests/
    ├── unit/
    │   ├── test_postgres_schema.py       # 7 offline static/unit tests for all 5 initdb scripts, Settings, pools, locks & helpers
    │   └── test_postgres_schema.log      # Grouped log
    └── integration/
        ├── test_postgres_live.py         # 7 live tests against running postgres:16 container (cleans up all test rows)
        └── test_postgres_live.log        # Grouped log
```

---

## 3. Complete Entity Relationship Diagram (`audit` & `erp` Schemas)

```mermaid
erDiagram
    INVOICE_AUDIT ||--o{ INVOICE_LINE_ITEMS : "1..N line rows"
    INVOICE_AUDIT ||--o{ REPORTS : "versioned v1..vN"
    INVOICE_AUDIT ||--o{ HUMAN_FEEDBACK : "append-only edits"
    INVOICE_AUDIT ||--o{ FILE_EVENTS : "append-only moves"
    REPORTS ||--o{ DISCREPANCIES : "append-only findings"

    INVOICE_AUDIT {
        uuid invoice_id PK
        char64 file_checksum "partial unique WHERE status <> failed"
        varchar file_type "CHECK pdf|docx|png|txt"
        varchar status "CHECK 7 workflow states"
        text raw_text "complete pre-translation text"
        text translated_text
        date invoice_date
        numeric total_amount "NUMERIC(14,2) exact"
        jsonb extras "derived, invalid_fields"
        varchar index_status "pending|indexed|index_failed"
    }
    INVOICE_LINE_ITEMS {
        bigserial id PK
        uuid invoice_id FK
        int line_no "UNIQUE (invoice_id, line_no)"
        varchar item_code
        numeric qty "NUMERIC(12,3)"
        numeric unit_price "NUMERIC(14,4)"
        numeric total "NUMERIC(14,2)"
    }
    REPORTS {
        bigserial id PK
        uuid invoice_id FK
        int version "UNIQUE (invoice_id, version)"
        varchar system_recommendation
        jsonb report_json
        text json_path
        text html_path
    }
    DISCREPANCIES {
        bigserial id PK
        bigint report_id FK
        varchar source "data|erp"
        varchar check_code
        numeric deviation_pct "NUMERIC(12,4)"
        varchar action "reject|manual_review|flag|info"
    }
    HUMAN_FEEDBACK {
        bigserial id PK
        uuid decision_id
        uuid invoice_id FK
        text field_path "NULL on action row"
        text original_value
        text corrected_value
    }
    FILE_EVENTS {
        bigserial id PK
        uuid invoice_id FK
        varchar event "detected|metadata|duplicate|unsupported_type|processed|failed|archived"
        text file_path
    }
```

---

## 4. Five Non-Negotiable Database Guarantees (Enforced by PostgreSQL Itself)

Even if an application bug or an LLM tries to break a rule, **PostgreSQL refuses the query at the database engine level**:

1. **Exact Financial & Temporal Types (Spec 6.2):**
   - Money columns (`subtotal`, `tax_amount`, `total_amount`, `total`) use **`NUMERIC(14,2)`**, unit prices use **`NUMERIC(14,4)`**, quantities use **`NUMERIC(12,3)`**, and percentages use **`NUMERIC(12,4)`** — never floating-point `FLOAT`/`DOUBLE` where `0.1 + 0.2 = 0.30000000000000004`.
   - Dates use native **`DATE`** (`invoice_date`, `due_date`) and **`TIMESTAMPTZ`** (`detected_at`, `decided_at`, `email_received_at`) so range queries (`WHERE invoice_date >= '2025-05-01'`) work natively without text parsing.
2. **Relational Line Items & Preserved Raw Text:**
   - Every invoice line lives as its own row in `audit.invoice_line_items` with `UNIQUE (invoice_id, line_no)` and `CHECK (line_no >= 1)`.
   - `audit.invoice_audit.raw_text` permanently keeps the complete pre-translation text, while `translated_text` keeps the English translation.
3. **Tamper-Proof Append-Only Audit Trail (`audit.forbid_mutation()`):**
   - Four `BEFORE UPDATE OR DELETE` triggers (`trg_feedback_append_only`, `trg_reports_append_only`, `trg_discrep_append_only`, `trg_events_append_only`) raise an immediate PostgreSQL exception: *`UPDATE on audit.human_feedback is not allowed: the audit trail is append-only`*.
   - Human corrections are **always** inserted as new rows in `audit.human_feedback` (capturing `field_path`, `original_value`, `corrected_value`, `reviewer`, `decision_id`). Extracted columns in `audit.invoice_audit` are never overwritten!
4. **Race-Safe Duplicate Guard (`ux_invoice_checksum_active`):**
   - A **partial unique index** on `audit.invoice_audit (file_checksum) WHERE status <> 'failed'` guarantees two simultaneous uploads of the exact same PDF cannot both insert active records—yet if a file fails ingestion (`status = 'failed'`), fixing and re-uploading it succeeds cleanly!
5. **Least-Privilege Roles & LLM SQL Safety:**

| Role | `agent` Schema | `erp` Schema | `audit` Schema | Special Engine Guardrails |
|---|---|---|---|---|
| **`agent_app`** | Owner (DDL + DML) | **DENIED (`REVOKE ALL`)** | `SELECT`, `INSERT`, `UPDATE` *(append-only triggers block UPDATE/DELETE on 4 history tables)* | Default `search_path = audit` (overridden to `agent` on checkpointer pool). |
| **`erp_service`** | No access | `SELECT` only | No access | Default `search_path = erp`. Cannot even modify ERP records. |
| **`audit_reader`** | No access | No access | `SELECT` only | **`default_transaction_read_only = on`** AND **`statement_timeout = '5s'`** at the PostgreSQL role level — so even a buggy LLM-generated SQL query can never write data or lock up the database! |

---

## 5. Detailed Script-by-Script Walkthrough

### A. Ordered Initialization Scripts (`deploy/postgres/initdb/`)
PostgreSQL's official entrypoint executes scripts in `/docker-entrypoint-initdb.d` **strictly alphabetically, once, when `pgdata` is empty**:
1. **`00_roles.sh`:** Requires all 6 role environment variables (`${AGENT_DB_USER:?}` etc. from `.env`), passes passwords safely as `psql` quoted literals (`:'agent_pw'`) so special characters or quotes cannot cause SQL injection, revokes default `PUBLIC` schema access, creates all 3 roles and 3 schemas, and locks `audit_reader` to read-only + 5-second timeout. *(Deliberately omits `set -u` so sourcing without execute bit on Windows checkouts never leaks into Postgres's entrypoint.)*
2. **`10_erp_schema.sql`:** Creates `erp.vendors`, `erp.skus`, `erp.purchase_orders` (FK → `vendors`), `erp.po_line_items` (FK → `purchase_orders`, `CHECK (qty >= 0)`, `CHECK (unit_price >= 0)`), and `ix_po_vendor`.
3. **`15_erp_seed.sh`:** Verifies `vendors.json`, `sku_master.json`, and `po_records.json` exist in `/erp_data` and bulk-loads them inside PostgreSQL using `jsonb_array_elements(...) WITH ORDINALITY`.
4. **`20_audit_schema.sql`:** Creates all 6 `audit.*` tables with strict `CHECK` constraints, indexes, the 4 `forbid_mutation()` triggers, `trg_invoice_touch` (automatically updates `invoice_audit.updated_at` on every update), and the summary view **`audit.v_invoice_summary`** (joins each invoice with its latest report via `LEFT JOIN LATERAL ... ORDER BY version DESC LIMIT 1` and counts active vs. reject discrepancies).
5. **`90_grants.sh`:** Runs *last* (after all tables and sequences exist) so `GRANT SELECT/INSERT/UPDATE ON ALL TABLES` covers every object, and explicitly executes `REVOKE ALL ON SCHEMA erp FROM :"agent_user"`.

### B. `integrations/pool.py` — Three Purpose-Built Connection Pools
- **`agent` pool (`agent_app`, `search_path=audit`, `autocommit=False`):** Used by `repositories.py` so multi-table writes (`insert_ingested_invoice`, `save_report`, `insert_human_feedback`) commit atomically in one transaction.
- **`checkpointer` pool (`agent_app`, `search_path=agent`, `autocommit=True`, `prepare_threshold=0`):** Configured for LangGraph's `PostgresSaver` **and** shared by `a2a_servers/common/task_store.py` (`PostgresA2ATaskStore` / `PostgresA2APushConfigStore`) to store durable A2A tasks, ordered SSE events, and hashed push webhook configs in `agent.a2a_*` using native `psycopg` (zero SQLAlchemy dependency). See [A2A Protocol v1.0+ Guide](a2a_protocol.md#7-durable-postgresql-task-event--push-store-a2a_serverscommontask_storepy).
- **`reader` pool (`audit_reader`, `search_path=audit`, `max_size=4`):** Used exclusively by the Text-to-SQL agent (`core_agents/rag_agents/sql_tool.py`).
- Calling any getter before `init_pools()` raises `RuntimeError("init_pools() was not called")` (fail-fast guard).

### C. `integrations/repositories.py` — The Single Audit SQL Module
- Every function wraps multi-statement writes in `with _conn() as conn, conn.transaction():` and uses parameterized `%s` placeholders (zero f-string value interpolation).
- **`insert_ingested_invoice(state)`:** Atomically inserts `invoice_audit` + all `invoice_line_items` (`executemany`) + `'processed'` row in `file_events`. Catches `psycopg.errors.UniqueViolation` from `ux_invoice_checksum_active` and translates it cleanly to `DuplicateInvoiceError`.
- **`save_report(...)`:** Atomically inserts `audit.reports` + all `audit.discrepancies` + updates `invoice_audit` to `status='awaiting_review'` (filling empty `vendor_id` via `COALESCE(vendor_id, %s)`), committed **before** LangGraph pauses at `interrupt()` so the Streamlit dashboard sees the report immediately.
- **`insert_human_feedback(...)`:** Inserts one action row (`field_path=NULL`) plus one row per field correction looking up the prior value via `_value_at(effective, path)` — all grouped under one UUID `decision_id`.
- **`load_for_indexing(invoice_id)` & `list_indexable_invoice_ids()`:** Supplies everything needed to rebuild Qdrant vectors purely from PostgreSQL with zero re-OCR or re-translation.

### D. `integrations/locks.py` — Cross-Process Mutual Exclusion
- `with invoice_lock(invoice_id):` acquires a non-blocking PostgreSQL session advisory lock using `pg_try_advisory_lock(hashtextextended('invoice:<id>', 0))`.
- If a reviewer double-clicks **Approve** or two API calls target the same invoice at the exact same moment, the second request immediately raises `InvoiceBusyError` (HTTP `409`) instead of corrupting workflow state—and the `finally:` block always runs `pg_advisory_unlock(...)` cleanly.

### E. Structured Log Collection & Database Telemetry (`logs/postgres/`)
- PostgreSQL 16 writes startup, `initdb`, checkpoint, warning, and error events strictly to container stdout/stderr (Spec 8.1).
- On `docker compose up -d`, `integrations/log_collector.py` automatically parses PostgreSQL's native timestamp/PID/severity lines into the unified log schema (`postgres.server`, `postgres.checkpoint`, `postgres.initdb`) alongside concise read-only telemetry (`db`, `size`, active/total `conns`, `audit_invoices`, `audit_reports`, `audit_feedback`), streaming in real time into **`logs/postgres/<YYYY-MM-DD_HH-MM-SS>.log`** and **`logs/system/<YYYY-MM-DD_HH-MM-SS>.log`** (see [Logging & Real-Time Observability](logging_and_observability.md)).

---

## 6. Configuration & Failure Handling

### `.env` Variables — Sample Values & How to Fill Each

| Environment Variable | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `POSTGRES_DB` | *(required)* | `invoice_auditor` | **Database name** containing all 3 schemas (`agent`, `erp`, `audit`). Set once before first `docker compose up` (changing it later requires `docker compose down -v`). |
| `POSTGRES_SUPERUSER` | *(required)* | `postgres` | **Bootstrap superuser name** used **only** by the `postgres` container during `initdb` to create schemas and least-privilege roles. Never passed to `agent`, `mock-erp`, or `streamlit-ui`. |
| `POSTGRES_SUPERUSER_PASSWORD` | *(required)* | `change-me-superuser` *(use strong 20+ char secret)* | **Bootstrap superuser password.** Pick a unique strong password in `.env`; never reuse it for app roles. |
| `AGENT_DB_USER` | *(required)* | `agent_app` | **App role for `agent`** — read/write on `audit.*`, owns `agent.*` (LangGraph checkpoints + A2A tables), and has **zero access** to `erp.*` (Spec 3.4 boundary). |
| `AGENT_DB_PASSWORD` | *(required)* | `change-me-agent` | **Password for `AGENT_DB_USER` (`SecretStr`).** Special chars (`@`, `:`, `/`, `#`) are automatically URL-encoded by `config.py`. |
| `ERP_DB_USER` | *(required)* | `erp_service` | **Read-only ERP role for `mock-erp`** — `SELECT`-only on `erp.*` tables (`vendors`, `skus`, `purchase_orders`, `po_line_items`). |
| `ERP_DB_PASSWORD` | *(required)* | `change-me-erp` | **Password for `ERP_DB_USER`.** Passed strictly to `mock-erp` in `compose.yaml`. |
| `READER_DB_USER` | *(required)* | `audit_reader` | **Read-only audit role for `streamlit-ui` and Text-to-SQL** — `SELECT`-only on `audit.*` with `default_transaction_read_only=on` and `statement_timeout='5s'`. |
| `READER_DB_PASSWORD` | *(required)* | `change-me-reader` | **Password for `READER_DB_USER` (`SecretStr`).** |
| `POSTGRES_HOST` | `postgres` | `postgres` *(container)* / `127.0.0.1` *(host tests)* | **PostgreSQL hostname.** `compose.yaml` injects `postgres` automatically on `audit-net`; override only when pointing to external RDS or running local host scripts. |
| `POSTGRES_PORT` | `5432` | `5432` | **PostgreSQL TCP port.** Leave `5432` inside Compose. |
| `DB_POOL_MIN` / `DB_POOL_MAX` | `1` / `10` | `1` / `10` | **psycopg3 pool bounds** for `agent` and `checkpointer` pools (`reader` pool is capped at `4`). Raise `DB_POOL_MAX` to `20`–`30` if raising `MAX_CONCURRENT_INVOICES` or `EMAIL_MAX_WORKERS`. |

**Sample `.env` Block:**
```dotenv
POSTGRES_DB=invoice_auditor
POSTGRES_SUPERUSER=postgres
POSTGRES_SUPERUSER_PASSWORD=replace-with-strong-superuser-password
AGENT_DB_USER=agent_app
AGENT_DB_PASSWORD=replace-with-strong-agent-password
ERP_DB_USER=erp_service
ERP_DB_PASSWORD=replace-with-strong-erp-password
READER_DB_USER=audit_reader
READER_DB_PASSWORD=replace-with-strong-reader-password
```

### Setup Steps: First-Time Database Provisioning & Credential Rotation

PostgreSQL 16 runs inside the Compose stack and initializes all 3 schemas (`agent`, `erp`, `audit`), all 3 least-privilege roles, triggers, and ERP seed data automatically via `deploy/postgres/initdb/*.sh` on first boot.

1. **Generate 4 distinct strong passwords** (one each for `POSTGRES_SUPERUSER_PASSWORD`, `AGENT_DB_PASSWORD`, `ERP_DB_PASSWORD`, `READER_DB_PASSWORD`):
   ```bash
   for k in POSTGRES_SUPERUSER AGENT_DB ERP_DB READER_DB; do echo "${k}_PASSWORD=$(openssl rand -base64 24 | tr -d '/+=')"; done
   ```
2. **Paste them into `.env`** before running your first `docker compose up -d`.
3. **Start the stack & verify:**
   ```bash
   docker compose up -d postgres
   docker compose exec postgres pg_isready -U "$POSTGRES_SUPERUSER" -d "$POSTGRES_DB"
   ```
4. **Changing passwords after initial boot:** PostgreSQL's `initdb` scripts execute **only** when `pgdata` is empty.
   - **Dev / clean reset (destroys existing DB data):** `docker compose down -v && docker compose up -d`
   - **Production / zero-data-loss password rotation:** Update passwords inside PostgreSQL with `ALTER ROLE <user> WITH PASSWORD '<new>';`, update `.env` (or your secrets manager), and recreate `agent`, `mock-erp`, and `streamlit-ui` (`docker compose up -d --force-recreate agent mock-erp streamlit-ui`).
5. **External Managed PostgreSQL (e.g., AWS RDS / Cloud SQL):** Set `POSTGRES_HOST=<rds-endpoint>`, `POSTGRES_PORT=5432`, and run `deploy/postgres/initdb/{00_roles.sh,10_erp_schema.sql,15_erp_seed.sh,20_audit_schema.sql,90_grants.sh}` once during provisioning.

| Edge Case / Failure Scenario | Exact Database Behavior |
|---|---|
| Password contains `@`, `:`, `/`, or `#` | `_dsn()` percent-encodes username and password via `urllib.parse.quote(..., safe="")` so connection URIs never break. |
| Code or attacker runs `DELETE FROM audit.human_feedback` | Trigger `trg_feedback_append_only` aborts the statement immediately with a PostgreSQL exception. |
| LLM generates `DROP TABLE audit.reports` or `SELECT pg_sleep(30)` | `audit_reader` rejects writes (`read-only transaction`) and cancels queries exceeding `5s` (`statement_timeout`). |
| `agent_app` tries `SELECT * FROM erp.vendors` | PostgreSQL throws `InsufficientPrivilege`—enforcing the HTTP microservice boundary to `mock-erp`. |
| Duplicate invoice arrives concurrently on 2 threads | `ux_invoice_checksum_active` raises `UniqueViolation` → converted to `DuplicateInvoiceError` → cleanly archived to `processed/duplicates/`. |

---

## 7. Automated Tests & Grouped Logs

- **Offline Unit & Static DDL Suite (7 tests):** [tests/unit/test_postgres_schema.py](../../tests/unit/test_postgres_schema.py) → [tests/unit/test_postgres_schema.log](../../tests/unit/test_postgres_schema.log)
- **Live PostgreSQL 16 Container Suite (7 tests):** [tests/integration/test_postgres_live.py](../../tests/integration/test_postgres_live.py) → [tests/integration/test_postgres_live.log](../../tests/integration/test_postgres_live.log)

### Complete Test Coverage Table

| Suite | # | Test Function | What It Verifies |
|---|---|---|---|
| Unit | 1 | `test_initdb_scripts_order_and_no_hardcoded_secrets` | All 5 initdb scripts exist in exact alphabetical order (`00`→`90`) with zero hardcoded passwords. |
| Unit | 2 | `test_roles_and_grants_enforce_least_privilege_and_erp_boundary` | Verifies `00_roles.sh` & `90_grants.sh` configure all 3 schemas, 3 roles, `read_only=on`, `statement_timeout='5s'`, and `REVOKE ALL ON SCHEMA erp`. |
| Unit | 3 | `test_erp_schema_tables_keys_and_seed_script` | Verifies all 4 `erp.*` tables, `NUMERIC` precision, FKs, and `15_erp_seed.sh` JSON loader. |
| Unit | 4 | `test_audit_schema_enforces_spec_6_2_capabilities` | Confirms all 6 `audit.*` tables, `NUMERIC`/`DATE`/`TIMESTAMPTZ`/`JSONB` types, `raw_text`, partial unique index, 4 append-only triggers, and `v_invoice_summary`. |
| Unit | 5 | `test_settings_dsn_encoding_and_fail_fast_on_missing_secrets` | Confirms `SecretStr` masking, special-char URL encoding in `agent_dsn`/`reader_dsn`, and fail-fast `ValidationError` on missing secrets. |
| Unit | 6 | `test_pool_guards_and_advisory_lock_acquire_busy_release` | Verifies uninitialized pool guards (`RuntimeError`) and `invoice_lock` acquire/unlock/`InvoiceBusyError` paths. |
| Unit | 7 | `test_repository_pure_helpers` | Verifies `_value_at()` header/line extraction and `new_decision_id()` UUID generation. |
| Live | 1 | `test_schemas_tables_column_types_and_erp_seed_data` | Queries `information_schema` on live Postgres 16 verifying schemas `['agent', 'audit', 'erp']`, exact column types, and ERP seed counts (`6` vendors, `11` SKUs, `6` POs, `11` PO lines). |
| Live | 2 | `test_least_privilege_roles_enforce_service_boundaries` | Connects individually as `agent_app`, `erp_service`, and `audit_reader` proving live `InsufficientPrivilege` / read-only enforcement across all boundaries! |
| Live | 3 | `test_repositories_append_only_triggers_partial_unique_and_sql_tool` | Runs full repository CRUD round-trip, tests `UPDATE` AND `DELETE` rejection on all 4 append-only triggers, proves partial unique checksum index (blocks active duplicate, allows `failed` retry), queries `v_invoice_summary` via `sql_tool.run_readonly()`, and cleans up all test rows. |
| Live | 4 | `test_advisory_lock_mutual_exclusion_live` | Holds `invoice_lock` on Connection 1 while Connection 2 hits live `InvoiceBusyError`, then verifies clean re-acquisition after unlock. |
| Live | 5 | `test_langgraph_postgres_checkpointer_interrupt_and_resume_across_instances` | Verifies `agent` schema checkpointer tables and proves durable `interrupt()` → `Command(resume=...)` across two completely separate compiled LangGraph instances! |
| Live | 6 | `test_live_db_constraints_enforce_enums_and_line_uniqueness` | Confirms PostgreSQL `CHECK` constraints reject invalid `file_type` and `status` values. |
| Live | 7 | `test_live_reader_role_query_via_streamlit_db_queries` | Executes all 6 Streamlit dashboard `audit_reader` SQL queries cleanly against the live database. |

### Real Log Excerpt from `tests/integration/test_postgres_live.log`

```text
2026-11-20 04:55:29 | INFO    | test_postgres_live | === START: Live PostgreSQL 16 Integration Tests ===
2026-11-20 04:55:30 | INFO    | test_postgres_live |   schemas=['agent', 'audit', 'erp'] | erp_counts={'vendors': 6, 'skus': 11, 'purchase_orders': 6, 'po_line_items': 11}
2026-11-20 04:55:30 | INFO    | test_postgres_live |   agent_app: audit SELECT ok | erp.vendors DENIED (InsufficientPrivilege)
2026-11-20 04:55:30 | INFO    | test_postgres_live |   erp_service: erp SELECT ok | erp INSERT & audit SELECT DENIED
2026-11-20 04:55:30 | INFO    | test_postgres_live |   audit_reader: read_only=on timeout=5s | audit SELECT ok | write & erp DENIED
2026-11-20 04:55:30 | INFO    | test_postgres_live |   all 4 append-only triggers rejected both UPDATE and DELETE
2026-11-20 04:55:30 | INFO    | test_postgres_live | PASS [4/7]: Live pg_try_advisory_lock mutual exclusion and clean unlock verified
2026-11-20 04:55:32 | INFO    | test_postgres_live |   in-container PostgresSaver checkpointer test exit=0 stdout='CHECKPOINTER_OK'
2026-11-20 04:55:32 | INFO    | test_postgres_live | PASS [7/7]: All 6 Streamlit dashboard SQL queries executed cleanly as audit_reader
```

### Manual Verification & Copy-Paste Commands

| Endpoint | Purpose |
|---|---|
| `postgresql://localhost:5432/${POSTGRES_DB}` | PostgreSQL 16 system of record (`audit`, `erp`, and `agent` schemas + least-privilege roles `agent_app`, `erp_service`, `audit_reader`) |

```bash
# Load .env variables into your current shell for psql commands
set -a; source .env; set +a

# 1. Verify schemas, ERP seed counts & audited invoice summary view
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d "$POSTGRES_DB" -c "\dn"
docker compose exec -T postgres psql -U "$ERP_DB_USER" -d "$POSTGRES_DB" \
  -c "SELECT 'vendors' AS tbl, count(*) FROM erp.vendors UNION ALL SELECT 'skus', count(*) FROM erp.skus UNION ALL SELECT 'purchase_orders', count(*) FROM erp.purchase_orders;"
docker compose exec -T postgres psql -U "$READER_DB_USER" -d "$POSTGRES_DB" \
  -c "SELECT invoice_id, invoice_no, vendor_name, status, recommendation FROM audit.v_invoice_summary LIMIT 10;"

# 2. Verify least-privilege boundaries (both commands below MUST fail with permission/read-only error)
docker compose exec -T postgres psql -U "$AGENT_DB_USER" -d "$POSTGRES_DB" -c "SELECT * FROM erp.vendors LIMIT 1;"
docker compose exec -T postgres psql -U "$READER_DB_USER" -d "$POSTGRES_DB" -c "DELETE FROM audit.invoice_audit;"
```

### How to Run Automated Tests

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_postgres_schema.py tests/integration/test_postgres_live.py -v
```

---

## 8. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Versioned Schema Migrations** | Schemas initialize once via `deploy/postgres/initdb/*.sql` on an empty volume. | Adopt Alembic or Flyway migrations for zero-downtime incremental DDL upgrades on existing databases. |
| **Automated Backups & PITR** | Relies on Docker named volume `pgdata` with no automated off-host snapshot job. | Add scheduled `pg_dump` / WAL archiving (`pgBackRest` or managed RDS automated snapshots) with restore drill verification. |
| **TLS & Connection Pooling** | Connects over plain TCP inside `audit-net` with per-process `psycopg_pool`. | Enforce `sslmode=require` in production and add PgBouncer when scaling `agent` and `streamlit-ui` horizontally. |
| **Checkpoint & Task Retention Pruning** | `agent.checkpoints` and `agent.a2a_*` rows grow unbounded across long-running deployments. | Add a periodic cleanup job to archive or prune completed A2A tasks/checkpoints older than `A2A_TASK_RETENTION_HOURS`. |
