# Invoice Monitor, Checksum, Metadata & Deduplication Guide

> **Audience:** Written for anyone—including non-technical finance reviewers and developers. It explains in plain English how the system watches the incoming folder for new invoices, prevents reading half-uploaded files, links e-mail cover details (`.json`), catches duplicate invoices even if a vendor renames the file, and safely organizes processed, duplicate, and failed files without ever overwriting anything.

---

## 1. What This Feature Does (in Plain English)

Imagine an automated mailroom that runs 24/7 watching a shared inbox folder (`data/incoming/`). Suppliers drop PDFs, Word documents, and scanned receipts there—sometimes directly, sometimes via the dashboard **Upload** button, and sometimes alongside an e-mail metadata `.json` file.

Without smart intake guards, four real-world problems happen constantly:
1. **Half-written files:** A large PDF takes 2 seconds to copy in. If the agent reads it halfway through, extraction crashes.
2. **Temporary / junk files:** Office creates `~$invoice.docx` lock files, browsers create `.crdownload` / `.part` files, and someone accidentally drops a `.txt` note.
3. **Renamed duplicate invoices:** A supplier re-sends the exact same PDF next Tuesday named `invoice_final_v2.pdf`. Checking filenames alone misses it and could double-pay the vendor!
4. **Missing context:** Many invoices omit the PO number on the PDF itself, even though the vendor wrote *"Bestellung PO-1004"* in the e-mail subject line.

This intake subsystem solves all four automatically:
- **Stability check:** Watches each file until its byte size and modification time stop changing for `FILE_STABLE_SECONDS` (default `2.0s`).
- **Extension & temp filtering:** Silently ignores hidden/temp files (`.`, `~$`, `.part`, `.tmp`, `.crdownload`, `.swp`) and moves unsupported file types (like `.txt` or `.exe`) to `data/failed/` with an `unsupported_type` audit record.
- **Metadata-first ordering:** Processes `.json` e-mail envelopes *before* invoice files in the same scan pass so the invoice immediately inherits the sender, subject (PO fallback), and language hint.
- **BLAKE3 content fingerprinting:** Hashes the actual file bytes into a 64-character checksum. If the exact same content was already audited under any filename, it skips extraction, logs a `duplicate` event, and moves the file to `data/processed/duplicates/`.
- **Collision-safe archiving:** When moving files out of `incoming/`, existing files in `processed/` or `failed/` are **never overwritten**—name clashes automatically receive a UTC timestamp suffix.

---

## 2. Where Everything Lives in the Project

```text
.
├── core_agents/
│   ├── watcher.py                    # FolderMonitor: polling thread, stability window, metadata priority, worker pool
│   ├── files.py                      # blake3_file() SIMD/mmap hashing & collision-safe atomic archive_file()
│   └── metadata.py                   # E-mail .json validator, newest-wins case-insensitive matcher & PO regex
├── workflows/
│   └── ingestion/
│       ├── graph.py                  # Subgraph 1 graph wiring
│       └── nodes.py                  # compute_checksum, attach_metadata, check_duplicate, record_duplicate, archive_file, handle_failure
├── data/
│   ├── incoming/                     # Monitored inbox (ONLY folder watched by FolderMonitor, non-recursive)
│   ├── metadata/                     # Valid e-mail .json files archived here for attachment lookup
│   ├── processed/                    # Successfully ingested invoices (+ processed/duplicates/ for duplicate content)
│   └── failed/                       # Unsupported, corrupt, empty, or failed-ingestion files
└── tests/
    └── unit/
        ├── test_monitor.py           # 9 detailed unit tests for monitor, BLAKE3, archiving, metadata & dedup
        ├── test_monitor.log          # Grouped log for test_monitor.py
        ├── test_units.py             # Core pure-logic tests (BLAKE3 reference check, size guard, archive collision)
        └── test_units.log            # Grouped log for test_units.py
```

---

## 3. End-to-End Intake Flow

```mermaid
flowchart TD
    IN["File appears in data/incoming/"] --> IGN{"Starts with '.' or '~$'\nor ends with .part/.tmp/.crdownload/.swp?"}
    IGN -->|Yes| IGNORE["Ignore (do not touch)"]
    IGN -->|No| INFLIGHT{"Already being processed\nin worker pool?"}
    INFLIGHT -->|Yes| IGNORE
    INFLIGHT -->|No| SORT["Sorted pass: .json files FIRST,\nthen invoice files"]
    SORT --> JSON{"Is .json?"}
    JSON -->|Yes| STABLE_J{"Stable for\nFILE_STABLE_SECONDS?"}
    STABLE_J -->|No| WAIT["Wait for next poll (3s)"]
    STABLE_J -->|Yes| VALID_M{"Valid JSON with\nnon-empty 'attachments'?"}
    VALID_M -->|Yes| M_OK["Record 'metadata' event\nMove -> data/metadata/"]
    VALID_M -->|No| UNSUP["Record 'unsupported_type'\nMove -> data/failed/"]

    JSON -->|No| EXT{"Extension in\n{.pdf, .docx, .png}?"}
    EXT -->|No| UNSUP
    EXT -->|Yes| STABLE_I{"Stable for\nFILE_STABLE_SECONDS?"}
    STABLE_I -->|No| WAIT
    STABLE_I -->|Yes| SUBMIT["Submit to ThreadPoolExecutor\n(MAX_CONCURRENT_INVOICES = 2)"]

    SUBMIT --> CHK["compute_checksum\nCheck size > 0 & <= MAX_FILE_SIZE_MB\nCompute 64-char BLAKE3 digest\nRecord 'detected' file_event"]
    CHK --> ATT["attach_metadata\nMatch filename (case-insensitive) in data/metadata/"]
    ATT --> DUP{"Active checksum exists\nin audit.invoice_audit\n(status <> 'failed')?"}
    DUP -->|Yes| REC_DUP["record_duplicate\nRecord 'duplicate' file_event\nMove -> data/processed/duplicates/"]
    DUP -->|No| NEXT["Route to extract_pdf | extract_docx | extract_image"]
```

---

## 4. Detailed Script-by-Script Walkthrough

### A. `core_agents/watcher.py` — `FolderMonitor`
- **Why Polling Instead of `inotify`?** Linux `inotify` filesystem notifications do not reliably cross Docker Desktop bind mounts on Windows and macOS. Polling `/data/incoming` every `POLL_INTERVAL_SECONDS` (default `3.0s`) works identically across Linux, macOS, and Windows.
- **Key State Structures:**
  - `self._seen: dict[str, tuple[int, float, float]]` maps each file path to `(size_bytes, mtime, first_seen_timestamp)`. Only when size and mtime remain identical for `>= FILE_STABLE_SECONDS` does `_is_stable()` return `True`.
  - `self._in_flight: dict[str, Future]` tracks paths currently running in `ThreadPoolExecutor(max_workers=MAX_CONCURRENT_INVOICES)` so slow OCR jobs never submit the same file twice and never starve the FastAPI server.
  - `self._scan_lock` prevents race conditions between the background loop thread and manual `POST /invoices/scan` API calls.
- **Metadata Priority:** Line 91 sorts entries with `key=lambda p: (p.suffix.lower() != ".json", p.name)`. Even if `z_email.json` and `A_invoice.pdf` are dropped at the exact same millisecond, `z_email.json` is moved to `data/metadata/` *before* `A_invoice.pdf` starts ingestion!
- **Crash Resilience:** `_run()` catches any unexpected exception inside the loop (`log.exception("scan failed")`) so the monitor thread never dies silently. If ingestion crashes due to a database outage, `_process()` leaves the file inside `incoming/` so the next scan automatically retries it.

### B. `core_agents/files.py` — Checksum & Collision-Safe Archiving
- **`blake3_file(path) -> str`:**
  - Computes a 64-character hex BLAKE3 digest using zero-copy memory mapping (`h.update_mmap(path)`) and automatic SIMD multithreading (`blake3.AUTO`).
  - Identical file bytes always yield the exact same 64-char digest regardless of filename; changing a single byte completely changes the hash.
- **`archive_file(src, dest_dir, *, tag=None) -> str`:**
  - Creates `dest_dir` if needed and sets `target = dest_dir / src.name`.
  - **Collision protection:** If `target.exists()`, builds `f"{src.stem}__{YYYYMMDDTHHMMSSffffff}{f'__{tag}' if tag else ''}{src.suffix}"` (e.g., `inv__20261120T045545123456__dup.pdf`). Vendors reuse filenames like `invoice.pdf` constantly—nothing is ever overwritten!
  - **Atomic move:** Uses `os.replace(src, target)` (atomic on the same Docker bind mount) with automatic fallback to `shutil.move` across filesystems.
  - **Idempotent on retry:** If `src` is already gone (for instance, moved just before a crash), logs a warning and returns `str(target)` instead of crashing.

### C. `core_agents/metadata.py` — E-mail Envelope Linking & PO Fallback
- **Expected Metadata JSON Format:**
  ```json
  {
    "sender": "billing@hafenlogistik.de",
    "subject": "Rechnung RE-2025-004 - Bestellung PO-1004",
    "received_timestamp": "2025-05-02T09:15:00Z",
    "language": "de",
    "attachments": ["INV_DE_004.docx"]
  }
  ```
- **`read_metadata_file(path)`:** Reads UTF-8 (including BOM via `utf-8-sig`), validates against `EmailMetadata` (ignoring extra keys), and requires at least one entry in `attachments`. Any random `.json` without `attachments` returns `None` and is rejected by the monitor to `failed/`.
- **`find_metadata_for(file_name)`:** Sorts `data/metadata/*.json` newest-first by `st_mtime`, strips any folder prefix from attachment names (`Path(a).name.lower()`), and returns the newest match case-insensitively.
- **`po_from_text(*texts)`:** Searches texts in priority order with regex `\bPO[-\s]?\d{3,}\b` (case-insensitive) and normalizes matches (`"po 1004"`, `"PO1004"`, `"PO-1004"`) cleanly to `"PO-1004"`.

### D. `workflows/ingestion/nodes.py` — Guards, Deduplication & Failure Handling
- **`compute_checksum`:** Validates extension ∈ `{.pdf, .docx, .png, .txt}`, checks `0 < size <= MAX_FILE_SIZE_MB * 1024 * 1024` *before* calling `blake3_file()`, and records a `detected` row in `audit.file_events`.
- **`check_duplicate` & `persist_ingestion` race protection:** Checks `find_active_by_checksum(checksum)` (which filters `WHERE status <> 'failed'`, allowing failed files to be retried!). Even if two identical files enter concurrently, PostgreSQL's partial unique index `ux_invoice_checksum_active` catches the race (`DuplicateInvoiceError`) and routes cleanly to `record_duplicate`.
- **`archive_file` & `handle_failure`:** Successful invoices move to `data/processed/` and update `audit.invoice_audit.file_path` + log an `archived` event. Failed invoices move to `data/failed/` first and save any partial text, error info, and the archived `data/failed/` path via `insert_failed_invoice`, keeping `data/incoming/` clear for clean re-upload once the issue is resolved.

---

## 5. Configuration & Failure Handling

### `.env` Variables — Sample Values & How to Fill Each

| Environment Variable | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `POLL_INTERVAL_SECONDS` | `3.0` | `3` | **Folder scan interval (seconds).** How often `FolderMonitor` polls `/data/incoming` via FastMCP `doc.scan_incoming`. Use `3` for responsive demos; raise to `5`–`10` on slow shared network mounts. |
| `FILE_STABLE_SECONDS` | `2.0` | `2.0` | **Copy-stability guard (seconds).** File size and modification time must stay unchanged for this duration before ingestion starts so large files being copied in are never read half-written. |
| `MAX_CONCURRENT_INVOICES` | `2` | `2` *(or `4` on 8+ vCPU hosts)* | **Parallel invoice worker-pool size.** Caps concurrent OCR/LLM ingestion pipelines so CPU-heavy Tesseract jobs never starve FastAPI or Streamlit requests. |
| `MAX_FILE_SIZE_MB` | `50` | `50` | **Max accepted file size (MB).** Rejects oversized PDFs/images/attachments before hashing or loading into RAM. |
| `MONITOR_ENABLED` | `true` | `true` | **Master toggle for `FolderMonitor`.** Keep `true` in single-node Compose; set `false` on additional stateless API replicas during horizontal scale-out. |

**Sample `.env` Block:**
```dotenv
POLL_INTERVAL_SECONDS=3
FILE_STABLE_SECONDS=2.0
MAX_CONCURRENT_INVOICES=2
MAX_FILE_SIZE_MB=50
MONITOR_ENABLED=true
```
*(For email inbox monitoring variables `IMAP_*` and `EMAIL_*`, see [Multi-Account High-Throughput Email Monitoring](email_ingestion.md).)*

| Edge Case / Failure Scenario | Exact System Behavior |
|---|---|
| Vendor drops `.csv`, `.zip`, or non-metadata `.json` | Logged as `unsupported_type` in `audit.file_events` and moved to `data/failed/`. |
| Empty `0`-byte PDF or `> 50 MB` file | Rejected by `compute_checksum` before hashing; moved to `data/failed/`. |
| Same PDF re-uploaded as `copy_final.pdf` | BLAKE3 matches active row → skipped without re-OCR/re-LLM, logged as `duplicate`, moved to `data/processed/duplicates/`. |
| Invoice fails during ingestion (e.g., LLM outage, corrupt file), then same file is re-uploaded later | Because `status = 'failed'` is excluded from `find_active_by_checksum` and `ux_invoice_checksum_active`, re-uploading the exact same file (same filename & BLAKE3 checksum) is **not** flagged as a duplicate—it runs full ingestion and validation again while keeping the prior `failed` row auditable. Once it succeeds, any subsequent re-upload IS caught as a duplicate. |
| Two different invoices both named `invoice.pdf` | Second archived file gets a unique `__YYYYMMDDTHHMMSSffffff` suffix; neither file is overwritten. |

---

## 6. Automated Tests & Grouped Logs

- **Primary Test Script:** [tests/unit/test_monitor.py](../../tests/unit/test_monitor.py) (10 tests) → [tests/unit/test_monitor.log](../../tests/unit/test_monitor.log)
- **Additional Core Tests:** [tests/unit/test_units.py](../../tests/unit/test_units.py) (BLAKE3 reference, empty/oversized pre-hash guard, archive collision) → [tests/unit/test_units.log](../../tests/unit/test_units.log)

### Complete Test Coverage Table (`test_monitor.py`)
| # | Test Function | What It Verifies |
|---|---|---|
| 1 | `test_monitor_waits_for_stable_file_and_rejects_unsupported` | Waits `FILE_STABLE_SECONDS` before submitting `a.pdf`; ignores `.hidden.pdf`, `~$lock.docx`, `.part`, `.tmp`, `.crdownload`; moves `notes.csv` to `failed/` with `unsupported_type` event. |
| 2 | `test_monitor_routes_all_supported_extensions` | Submits `.pdf`, `.DOCX`, `.Png`, and `.TxT` case-insensitively. |
| 3 | `test_monitor_processes_metadata_json_before_invoices_and_rejects_invalid_json` | Processes `z_email.json` *before* `INV_DE_004.docx` in the same scan so the invoice sees `sender="billing@hafenlogistik.de"`; rejects `bad_meta.json` (no `attachments`) to `failed/`. |
| 4 | `test_monitor_skips_in_flight_and_lifecycle_start_stop` | Verifies background thread starts (`is_alive()=True`), scans (`last_scan_at` populated), and shuts down cleanly (`is_alive()=False`). |
| 5 | `test_blake3_checksum_deterministic_and_content_sensitive` | Verifies 64-char hex matches reference `blake3()`, stays identical across renamed copies, and changes on a 1-byte edit. |
| 6 | `test_archive_file_atomic_collision_safe_and_idempotent` | Same-name collision produces `__dup` timestamped filename without overwriting; missing source returns idempotently. |
| 7 | `test_metadata_lookup_newest_case_insensitive_and_po_regex` | Newest matching metadata wins across case & path prefixes; corrupt/list/empty-attachment JSON returns `None`; `po_from_text` normalizes all variants to `PO-<digits>`. |
| 8 | `test_compute_checksum_validates_extension_empty_and_oversized` | Rejects `.exe`, 0-byte, and `>1 MB` files; accepts valid PDF and records `detected` file event. |
| 9 | `test_duplicate_detection_archives_to_duplicates_folder` | Renamed copy with identical BLAKE3 routes to `record_duplicate`, logs `duplicate` event, and archives to `processed/duplicates/`. |
| 10 | `test_failed_ingestion_can_be_reuploaded_and_processed_after_recovery` | Proves an invoice failing during ingestion due to an LLM error moves to `failed/`, re-uploading the exact same file after recovery processes cleanly to `awaiting_review`, and a 3rd upload afterward is blocked as `duplicate`. |

### Real Log Excerpt from `tests/unit/test_monitor.log`

```text
2026-11-20 04:55:44 | INFO    | test_monitor | === START: Monitor, Checksum, Metadata & Deduplication Unit Tests ===
2026-11-20 04:55:44 | INFO    | test_monitor | --- [1/9] FolderMonitor stability window, ignored temp files, and unsupported rejection ---
2026-11-20 04:55:44 | INFO    | core_agents.files | archived .../incoming_dir/notes.txt -> .../failed_dir/notes.txt
2026-11-20 04:55:44 | INFO    | test_monitor |   first scan submitted=0 | failed_dir=['notes.txt']
2026-11-20 04:55:45 | INFO    | test_monitor |   second scan (after stability window) submitted=1 | processed=['a.pdf']
2026-11-20 04:55:45 | INFO    | test_monitor | PASS [1/9]: Stability wait, temp/hidden ignore rules, and unsupported rejection verified
2026-11-20 04:55:45 | INFO    | test_monitor | --- [3/9] FolderMonitor metadata .json priority and invalid JSON rejection ---
2026-11-20 04:55:45 | INFO    | monitor | metadata z_email.json stored (attachments: ['INV_DE_004.docx'])
2026-11-20 04:55:45 | INFO    | test_monitor | PASS [3/9]: Valid metadata moved before invoice ingest; invalid JSON moved to failed/
2026-11-20 04:55:45 | INFO    | test_monitor | --- [5/9] BLAKE3 file checksum determinism and rename invariance ---
2026-11-20 04:55:45 | INFO    | test_monitor |   h1=4027591d4bd44b74... | h2=4027591d4bd44b74... | h3=582857b4a8c504f1...
2026-11-20 04:55:45 | INFO    | test_monitor | --- [9/9] Duplicate content detection across renamed files ---
2026-11-20 04:55:45 | INFO    | workflows.ingestion.nodes | renamed_duplicate.pdf is a duplicate of inv-111
2026-11-20 04:55:45 | INFO    | test_monitor | PASS [9/9]: Duplicate content skipped, logged in file_events, and archived to processed/duplicates/
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_monitor.py tests/unit/test_units.py -v
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Cloud Bucket Intake (S3 / GCS / Azure Blob)** | Watches local `data/incoming/` via `FolderMonitor` polling (`POLL_INTERVAL_SECONDS`). | Add an optional S3/MinIO bucket watcher (or S3 event webhook) so files dropped into object storage trigger the same BLAKE3 ingestion pipeline. |
| **Archive & Quarantine Retention** | Moves processed, duplicate, and failed files into `data/processed/` and `data/failed/` indefinitely. | Add a configurable retention policy to compress or archive processed files older than N days. |
| **Per-Source Intake Quotas** | Handles folder, UI upload, and email intake through one shared concurrency cap (`MAX_CONCURRENT_INVOICES`). | Add priority queuing so interactive UI uploads are processed ahead of large overnight email/folder backlogs. |
| **Antivirus / Malware Pre-Scan** | Enforces extension, size, magic-byte, and path-traversal checks before ingestion. | Add an optional ClamAV sidecar scan hook for untrusted external uploads and email attachments. |
