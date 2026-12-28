"""Unit tests for the Invoice Monitor, File Checksum, Metadata, Archiving,
and Deduplication sub-services (Spec 3.1).

Sub-services verified:
  1. core_agents/watcher.py   (FolderMonitor polling, stability window, ignored temp files,
                          metadata .json priority, unsupported rejection, lifecycle)
  2. core_agents/files.py     (BLAKE3 content checksum, atomic collision-safe archive_file)
  3. core_agents/metadata.py  (read_metadata_file, find_metadata_for, po_from_text, as_state)
  4. workflows/ingestion (compute_checksum guards, duplicate content detection across renames)

Grouped log output: tests/unit/test_monitor.log
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import pytest
from blake3 import blake3

from core_agents import files, metadata, watcher
from core_agents.domain import EmailMetadata
from config.config import get_settings
from tests.log_helper import capture_logs_to
from workflows.ingestion import nodes as ingestion_nodes

log = logging.getLogger("test_monitor")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture monitor, file, metadata, and ingestion node logs into the paired grouped log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_monitor", "monitor", "core_agents.files", "core_agents.metadata", "workflows.ingestion.nodes"),
    ) as path:
        log.info("=== START: Monitor, Checksum, Metadata & Deduplication Unit Tests ===")
        yield path
        log.info("=== END: Monitor, Checksum, Metadata & Deduplication Unit Tests ===")


def test_monitor_waits_for_stable_file_and_rejects_unsupported(env, monkeypatch: pytest.MonkeyPatch):
    """Verify `FolderMonitor` defers unstable files, ignores temp/hidden names, and rejects bad types.

    Drops valid, unsupported, hidden, and partial-download files into `INCOMING_DIR`, asserts the
    first scan only rejects `.csv`, then waits past `FILE_STABLE_SECONDS` and confirms `.pdf` ingests.
    """
    log.info("--- [1/9] FolderMonitor stability window, ignored temp files, and unsupported rejection ---")
    _, repo, _, _ = env
    s = get_settings()
    monkeypatch.setattr(s, "FILE_STABLE_SECONDS", 0.2)
    processed: list[str] = []
    monkeypatch.setattr(watcher.runner, "ingest_file", lambda p: processed.append(p.name) or {"status": "awaiting_review"})

    m = watcher.FolderMonitor()
    (s.INCOMING_DIR / "a.pdf").write_bytes(b"%PDF-1.4 content")
    (s.INCOMING_DIR / "notes.csv").write_bytes(b"plain notes")
    (s.INCOMING_DIR / ".hidden.pdf").write_bytes(b"hidden")
    (s.INCOMING_DIR / "~$lock.docx").write_bytes(b"office lock")
    (s.INCOMING_DIR / "big.pdf.part").write_bytes(b"partial upload")
    (s.INCOMING_DIR / "copy.png.tmp").write_bytes(b"temp upload")
    (s.INCOMING_DIR / "dl.pdf.crdownload").write_bytes(b"chrome download")

    first_pass = m.scan_once()
    log.info("  first scan submitted=%d | failed_dir=%s", first_pass, [p.name for p in s.FAILED_DIR.iterdir()])
    assert first_pass == 0
    assert (s.FAILED_DIR / "notes.csv").exists()
    assert any(e["event"] == "unsupported_type" and e["file_name"] == "notes.csv" for e in repo.events)
    assert (s.INCOMING_DIR / ".hidden.pdf").exists()
    assert (s.INCOMING_DIR / "~$lock.docx").exists()
    assert (s.INCOMING_DIR / "big.pdf.part").exists()

    time.sleep(0.25)
    second_pass = m.scan_once()
    m._pool.shutdown(wait=True)
    log.info("  second scan (after stability window) submitted=%d | processed=%s", second_pass, processed)
    assert second_pass == 1
    assert processed == ["a.pdf"]
    log.info("PASS [1/9]: Stability wait, temp/hidden ignore rules, and unsupported rejection verified")


def test_monitor_routes_all_supported_extensions(env, monkeypatch: pytest.MonkeyPatch):
    """Verify `FolderMonitor` dispatches `.pdf`, `.docx`, `.png`, and `.txt` case-insensitively."""
    log.info("--- [2/9] FolderMonitor accepts .pdf, .docx, .png, and .txt (case-insensitive) ---")
    s = get_settings()
    monkeypatch.setattr(s, "FILE_STABLE_SECONDS", 0.0)
    processed: list[str] = []
    monkeypatch.setattr(watcher.runner, "ingest_file", lambda p: processed.append(p.name) or {"status": "extracted"})

    m = watcher.FolderMonitor()
    for name in ("inv1.pdf", "inv2.DOCX", "inv3.Png", "inv4.TxT"):
        (s.INCOMING_DIR / name).write_bytes(b"data-" + name.encode())

    submitted = m.scan_once()
    m._pool.shutdown(wait=True)
    log.info("  submitted=%d | processed=%s", submitted, sorted(processed))
    assert submitted == 4
    assert sorted(processed) == ["inv1.pdf", "inv2.DOCX", "inv3.Png", "inv4.TxT"]
    log.info("PASS [2/9]: All supported invoice extensions routed cleanly")


def test_monitor_processes_metadata_json_before_invoices_and_rejects_invalid_json(env, monkeypatch: pytest.MonkeyPatch):
    """Verify valid email metadata `.json` moves to `METADATA_DIR` before invoice ingest and invalid fails."""
    log.info("--- [3/9] FolderMonitor metadata .json priority and invalid JSON rejection ---")
    _, repo, _, _ = env
    s = get_settings()
    monkeypatch.setattr(s, "FILE_STABLE_SECONDS", 0.0)

    seen_metadata_during_ingest: list[EmailMetadata | None] = []

    def fake_ingest(path: Path):
        seen_metadata_during_ingest.append(metadata.find_metadata_for(path.name))
        return {"status": "awaiting_review"}

    monkeypatch.setattr(watcher.runner, "ingest_file", fake_ingest)

    valid_meta = {
        "sender": "billing@hafenlogistik.de",
        "subject": "Rechnung RE-2025-004 - Bestellung PO-1004",
        "language": "de",
        "attachments": ["INV_DE_004.docx"],
    }
    (s.INCOMING_DIR / "z_email.json").write_text(json.dumps(valid_meta), encoding="utf-8")
    (s.INCOMING_DIR / "bad_meta.json").write_text(json.dumps({"not_email": True}), encoding="utf-8")
    (s.INCOMING_DIR / "INV_DE_004.docx").write_bytes(b"docx-content")

    m = watcher.FolderMonitor()
    submitted = m.scan_once()
    m._pool.shutdown(wait=True)

    log.info("  submitted=%d | metadata_dir=%s | failed_dir=%s",
             submitted, [p.name for p in s.METADATA_DIR.iterdir()], [p.name for p in s.FAILED_DIR.iterdir()])
    assert submitted == 1
    assert (s.METADATA_DIR / "z_email.json").exists()
    assert (s.FAILED_DIR / "bad_meta.json").exists()
    assert any(e["event"] == "metadata" and e["file_name"] == "z_email.json" for e in repo.events)
    assert any(e["event"] == "unsupported_type" and e["file_name"] == "bad_meta.json" for e in repo.events)
    assert len(seen_metadata_during_ingest) == 1 and seen_metadata_during_ingest[0] is not None
    assert seen_metadata_during_ingest[0].sender == "billing@hafenlogistik.de"
    log.info("PASS [3/9]: Valid metadata moved before invoice ingest; invalid JSON moved to failed/")


def test_monitor_skips_in_flight_and_lifecycle_start_stop(env, monkeypatch: pytest.MonkeyPatch):
    """Verify `FolderMonitor.start()` runs background scans, updates `last_scan_at`, and stops cleanly."""
    log.info("--- [4/9] FolderMonitor start/stop lifecycle and thread liveness ---")
    s = get_settings()
    monkeypatch.setattr(s, "POLL_INTERVAL_SECONDS", 0.05)
    m = watcher.FolderMonitor()
    assert m.is_alive() is False
    m.start()
    time.sleep(0.08)
    alive_while_running = m.is_alive()
    last_scan = m.last_scan_at
    m.stop()
    alive_after_stop = m.is_alive()
    log.info("  alive_while_running=%s | last_scan_at=%s | alive_after_stop=%s",
             alive_while_running, last_scan is not None, alive_after_stop)
    assert alive_while_running is True
    assert last_scan is not None
    assert alive_after_stop is False
    log.info("PASS [4/9]: FolderMonitor background polling thread starts, scans, and stops cleanly")


def test_blake3_checksum_deterministic_and_content_sensitive(tmp_path: Path):
    """Verify `blake3_file` returns a 64-hex digest invariant across renames and sensitive to 1-byte edits."""
    log.info("--- [5/9] BLAKE3 file checksum determinism and rename invariance ---")
    p1 = tmp_path / "vendor_a.pdf"
    p2 = tmp_path / "renamed_copy.pdf"
    p3 = tmp_path / "modified.pdf"
    payload = b"Invoice RE-2025-004 HafenLogistik GmbH EUR 1760.00" * 100
    p1.write_bytes(payload)
    p2.write_bytes(payload)
    p3.write_bytes(payload + b" ")

    h1 = files.blake3_file(p1)
    h2 = files.blake3_file(p2)
    h3 = files.blake3_file(p3)
    log.info("  h1=%s... | h2=%s... | h3=%s...", h1[:16], h2[:16], h3[:16])
    assert len(h1) == 64
    assert h1 == blake3(payload).hexdigest()
    assert h1 == h2
    assert h1 != h3
    log.info("PASS [5/9]: BLAKE3 digest is 64 hex chars, identical across renames, changes on 1-byte diff")


def test_archive_file_atomic_collision_safe_and_idempotent(tmp_path: Path):
    """Verify `archive_file` disambiguates name collisions with tags and handles already-moved sources."""
    log.info("--- [6/9] archive_file collision safety, tag suffixing, and idempotency ---")
    src = tmp_path / "in"
    dest = tmp_path / "out"
    src.mkdir()

    f1 = src / "inv.pdf"
    f1.write_bytes(b"first")
    p1 = Path(files.archive_file(f1, dest))

    f2 = src / "inv.pdf"
    f2.write_bytes(b"second")
    p2 = Path(files.archive_file(f2, dest, tag="dup"))

    # Idempotent call when source is already gone
    ghost = Path(files.archive_file(src / "already_moved.pdf", dest))

    log.info("  archived_1=%s | archived_2=%s | idempotent_missing=%s", p1.name, p2.name, ghost.name)
    assert p1.exists() and p1.read_bytes() == b"first"
    assert p2.exists() and p2.read_bytes() == b"second"
    assert p1 != p2 and "__dup" in p2.name
    assert ghost.parent == dest
    log.info("PASS [6/9]: archive_file preserves collisions with UTC timestamp/tag and handles missing source")


def test_metadata_lookup_newest_case_insensitive_and_po_regex(env):
    """Verify metadata newest-file precedence, invalid-file filtering, `po_from_text`, and `as_state`."""
    log.info("--- [7/9] core_agents/metadata.py parsing, case-insensitive lookup, newest-wins, and PO regex ---")
    s = get_settings()
    older = s.METADATA_DIR / "old.json"
    newer = s.METADATA_DIR / "new.json"
    older.write_text(json.dumps({"sender": "old@x.com", "subject": "PO 1001", "attachments": ["INV_01.PDF"]}),
                     encoding="utf-8")
    newer.write_text(json.dumps({"sender": "new@x.com", "subject": "Bestellung po-1004", "language": "de",
                                 "attachments": ["dir/inv_01.pdf"]}), encoding="utf-8")
    now = time.time()
    os.utime(older, (now - 10, now - 10))
    os.utime(newer, (now, now))

    found = metadata.find_metadata_for("INV_01.pdf")
    assert found is not None and found.sender == "new@x.com"
    assert metadata.find_metadata_for("unmatched.pdf") is None

    # Invalid metadata files return None
    corrupt = s.METADATA_DIR / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    list_json = s.METADATA_DIR / "list.json"
    list_json.write_text("[1, 2, 3]", encoding="utf-8")
    no_attach = s.METADATA_DIR / "no_attach.json"
    no_attach.write_text(json.dumps({"sender": "a@b.com", "attachments": []}), encoding="utf-8")
    assert metadata.read_metadata_file(corrupt) is None
    assert metadata.read_metadata_file(list_json) is None
    assert metadata.read_metadata_file(no_attach) is None

    # PO regex normalization
    po_cases = [
        ("Ref: PO-1004 confirmed", "PO-1004"),
        ("Order po 2045 attached", "PO-2045"),
        ("Ref PO9999", "PO-9999"),
        ("No order number here", None),
    ]
    for txt, expected in po_cases:
        actual = metadata.po_from_text(txt)
        log.info("  po_from_text(%r) -> %r", txt, actual)
        assert actual == expected

    state_dict = metadata.as_state(found)
    assert isinstance(state_dict, dict) and state_dict["language"] == "de"
    assert metadata.as_state(None) is None
    log.info("PASS [7/9]: Metadata reader, newest case-insensitive matcher, and PO regex verified")


def test_compute_checksum_validates_extension_empty_and_oversized(env, make_file, monkeypatch: pytest.MonkeyPatch):
    """Verify `compute_checksum` fails unsupported, empty, and oversized files and logs valid detections."""
    log.info("--- [8/9] Ingestion compute_checksum rejects unsupported, empty, and oversized files ---")
    _, repo, _, _ = env

    bad_ext = make_file("virus.exe", b"mz")
    r_ext = ingestion_nodes.compute_checksum({"file": {"path": str(bad_ext), "name": bad_ext.name}, "errors": []})
    assert r_ext["status"] == "failed" and "unsupported file type" in r_ext["errors"][-1]["message"]

    empty = make_file("empty.pdf", b"")
    r_empty = ingestion_nodes.compute_checksum({"file": {"path": str(empty), "name": empty.name}, "errors": []})
    assert r_empty["status"] == "failed" and "empty" in r_empty["errors"][-1]["message"]

    monkeypatch.setattr(get_settings(), "MAX_FILE_SIZE_MB", 1)
    oversized = make_file("huge.pdf", b"a" * (1024 * 1024 + 1))
    r_big = ingestion_nodes.compute_checksum({"file": {"path": str(oversized), "name": oversized.name}, "errors": []})
    assert r_big["status"] == "failed" and "limit" in r_big["errors"][-1]["message"]

    good = make_file("valid.pdf", b"%PDF-1.4 valid")
    r_ok = ingestion_nodes.compute_checksum({"file": {"path": str(good), "name": good.name}, "errors": []})
    assert r_ok["status"] == "new" and len(r_ok["file"]["checksum"]) == 64
    assert any(e["event"] == "detected" and e["file_name"] == "valid.pdf" for e in repo.events)
    log.info("PASS [8/9]: compute_checksum guards & detected file_event verified")


def test_duplicate_detection_archives_to_duplicates_folder(env, make_file):
    """Verify renamed duplicate content routes to `record_duplicate` and archives under `duplicates/`."""
    log.info("--- [9/9] Duplicate content detection across renamed files ---")
    _, repo, _, _ = env
    f1 = make_file("orig.pdf", b"identical-invoice-bytes")
    s1 = ingestion_nodes.compute_checksum({"file": {"path": str(f1), "name": f1.name}, "errors": []})
    # Pretend first invoice is active in audit trail
    repo.invoices["inv-111"] = {"invoice_id": "inv-111", "checksum": s1["file"]["checksum"],
                                "path": str(f1), "status": "approved"}

    f2 = make_file("renamed_duplicate.pdf", b"identical-invoice-bytes")
    s2 = ingestion_nodes.compute_checksum({"file": {"path": str(f2), "name": f2.name}, "errors": []})
    dup_state = ingestion_nodes.check_duplicate(s2)
    assert dup_state["status"] == "duplicate" and dup_state["duplicate_of"] == "inv-111"

    route = ingestion_nodes.route_after_duplicate_check({**s2, **dup_state})
    assert route == "record_duplicate"

    recorded = ingestion_nodes.record_duplicate({**s2, **dup_state})
    dup_path = Path(recorded["file"]["path"])
    log.info("  duplicate_of=%s | archived_to=%s", dup_state["duplicate_of"], dup_path)
    assert dup_path.exists() and dup_path.parent.name == "duplicates"
    assert any(e["event"] == "duplicate" and e["file_name"] == "renamed_duplicate.pdf" for e in repo.events)
    log.info("PASS [9/9]: Duplicate content skipped, logged in file_events, and archived to processed/duplicates/")


def test_failed_ingestion_can_be_reuploaded_and_processed_after_recovery(env, make_file, monkeypatch: pytest.MonkeyPatch):
    """Verify a failed invoice can be re-uploaded after recovery while a 3rd upload triggers dedup.

    Simulates a parsing failure on attempt 1 (archiving to `FAILED_DIR`), restores `parse_invoice`
    so attempt 2 succeeds into `PROCESSED_DIR`, and asserts attempt 3 is blocked as `duplicate`.
    """
    log.info("--- [10/10] Re-uploading identical invoice after LLM ingestion failure processes cleanly ---")
    from core_agents import parsing
    from workflows import runner

    _, repo, _, _ = env
    raw_bytes = b"%PDF-1.4 identical-invoice-reupload-test"

    # 1) First upload fails during ingestion because the LLM backend is unavailable
    f_fail = make_file("INV_RETRY_001.pdf", raw_bytes)
    orig_parse = parsing.parse_invoice
    monkeypatch.setattr(
        parsing,
        "parse_invoice",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("Bedrock/LLM temporarily unavailable")),
    )
    res_fail = runner.ingest_file(f_fail)
    assert res_fail["status"] == "failed"
    assert res_fail["awaiting_review"] is False
    failed_id = res_fail["invoice_id"]
    assert repo.invoices[failed_id]["status"] == "failed"
    # Archived to failed/ and DB file_path points to the archived failed/ location
    failed_archived = Path(repo.invoices[failed_id]["path"])
    assert failed_archived.exists() and failed_archived.parent == get_settings().FAILED_DIR
    assert not f_fail.exists()
    log.info("  attempt 1 (LLM down): status=failed | archived_to=%s", failed_archived)

    # 2) Backend recovers -> user re-uploads the EXACT same file (same name & BLAKE3 checksum)
    monkeypatch.setattr(parsing, "parse_invoice", orig_parse)
    f_retry = make_file("INV_RETRY_001.pdf", raw_bytes)
    res_ok = runner.ingest_file(f_retry)
    assert res_ok["awaiting_review"] is True
    ok_id = res_ok["invoice_id"]
    assert ok_id != failed_id
    assert repo.invoices[ok_id]["status"] == "awaiting_review"
    assert Path(repo.invoices[ok_id]["path"]).parent == get_settings().PROCESSED_DIR
    log.info("  attempt 2 (LLM recovered, re-upload): awaiting_review=True db_status=%s | invoice_id=%s",
             repo.invoices[ok_id]["status"], ok_id)

    # 3) Re-uploading a 3rd time AFTER a successful ingestion IS caught as a duplicate
    f_dup = make_file("INV_RETRY_001.pdf", raw_bytes)
    res_dup = runner.ingest_file(f_dup)
    assert res_dup["status"] == "duplicate"
    assert res_dup["awaiting_review"] is False
    log.info("  attempt 3 (post-success re-upload): status=duplicate (blocked as expected)")
    log.info("PASS [10/10]: Failed ingestion retry succeeds on re-upload, then active duplicate guard engages")
