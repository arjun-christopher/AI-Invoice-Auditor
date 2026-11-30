# PostgreSQL 16 Database Architecture Guide

> **Audience:** Written for anyone—including non-technical finance stakeholders, auditors, and database engineers. It explains why PostgreSQL is the single permanent source of truth for the entire AI Invoice Auditor, how one database safely holds three strictly separated rooms (schemas) with three locked keys (roles), how tamper-proof append-only triggers protect financial history, how connection pools and advisory locks prevent double-click bugs, and how both offline and live container tests prove every rule.

---

## 1. What PostgreSQL Stores (in Plain English)

Think of **PostgreSQL 16** (stored on the durable Docker volume `pgdata`) as a **fireproof bank vault with three locked rooms inside one building** (`invoice_auditor`).

Every single number extracted from an invoice, every ERP master record, every AI discrepancy report, every human correction, and every paused LangGraph review checkpoint lives permanently in this vault. Original PDF/DOCX/PNG binaries stay on the filesystem volume (`data/processed/`, `data/failed/`) so the database stays fast and lean—only each file's path, byte size, and 64-character BLAKE3 fingerprint are stored in SQL.

### The Three Isolated Rooms (Schemas) & Three Locked Keys (Roles)

| Schema (Room) | Who Can Write? | Who Can Read? | Tables & Views Inside | Why It Is Isolated |
|---|---|---|---|---|
| **`agent`** | `agent_app` (owner) | `agent_app` only | `checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations` | LangGraph's durable working memory (`PostgresSaver`). Lets a paused human-in-the-loop review survive container restarts without losing state. |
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
        varchar file_type "CHECK pdf|docx|png"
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
- **`checkpointer` pool (`agent_app`, `search_path=agent`, `autocommit=True`, `prepare_threshold=0`):** Configured specifically for LangGraph's `PostgresSaver`, which runs pipeline queries that require `autocommit=True` and disabled server-side prepared statements across pooled connections.
- **`reader` pool (`audit_reader`, `search_path=audit`, `max_size=4`):** Used exclusively by the Text-to-SQL agent (`agents/rag_agents/sql_tool.py`).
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

### E. Corporate Log Collection & Database Telemetry (`logs/postgres/`)
- PostgreSQL 16 writes startup, `initdb`, checkpoint, warning, and error events strictly to container stdout/stderr (Spec 8.1).
- On `docker compose up -d`, `integrations/log_collector.py` automatically parses PostgreSQL's native timestamp/PID/severity lines into the unified corporate schema (`postgres.server`, `postgres.checkpoint`, `postgres.initdb`) alongside concise read-only telemetry (`db`, `size`, active/total `conns`, `audit_invoices`, `audit_reports`, `audit_feedback`), streaming in real time into **`logs/postgres/<YYYY-MM-DD_HH-MM-SS>.log`** and **`logs/system/<YYYY-MM-DD_HH-MM-SS>.log`** (see [Logging & Real-Time Observability](logging_and_observability.md)).

---

## 6. Configuration & Failure Handling

| Environment Variable | Default | Purpose |
|---|---|---|
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` | `postgres` / `5432` / *(required)* | Target database server and name. |
| `POSTGRES_SUPERUSER` / `POSTGRES_SUPERUSER_PASSWORD` | *(required in `.env`)* | Used ONLY by the `postgres` container during `initdb` (never passed to `agent`, `mock-erp`, or `streamlit-ui`). |
| `AGENT_DB_USER` / `AGENT_DB_PASSWORD` | *(required)* | Role credentials for `agent` + LangGraph checkpointer (`SecretStr` masked in Python). |
| `ERP_DB_USER` / `ERP_DB_PASSWORD` | *(required)* | Role credentials for `mock-erp` only. |
| `READER_DB_USER` / `READER_DB_PASSWORD` | *(required)* | Role credentials for `streamlit-ui` and Text-to-SQL only. |
| `DB_POOL_MIN` / `DB_POOL_MAX` | `1` / `10` | Sizing for `agent` and `checkpointer` connection pools (`reader` capped at `4`). |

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

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_postgres_schema.py tests/integration/test_postgres_live.py -v
```
