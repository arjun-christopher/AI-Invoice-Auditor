"""Folder monitor. Implemented.                            (P1 may tune)

Polls /data/incoming (non-recursive) instead of inotify: inotify
events do not cross Docker Desktop bind mounts on Windows/macOS, polling
works everywhere.

A file is submitted only when:
  * its extension is supported (else: file_event 'unsupported_type' + move to failed/)
  * it is not hidden / a temp file (".", "~$", ".part", ".tmp", ".crdownload")
  * its size and mtime have not changed for FILE_STABLE_SECONDS
    (protects against reading a file that is still being copied in)
  * it is not already in flight in this process

Processing runs in a bounded thread pool (MAX_CONCURRENT_INVOICES): OCR is
CPU heavy and must not starve the API.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from config.config import get_settings
from integrations import repositories as repo
from workflows import runner
from agents.domain import SUPPORTED_EXTENSIONS
from agents import files, metadata

log = logging.getLogger("monitor")

_IGNORED_PREFIXES = (".", "~$")
_IGNORED_SUFFIXES = (".part", ".tmp", ".crdownload", ".swp")


class FolderMonitor:
    def __init__(self) -> None:
        s = get_settings()
        self.incoming = s.INCOMING_DIR
        self.interval = s.POLL_INTERVAL_SECONDS
        self.stable_for = s.FILE_STABLE_SECONDS
        self._pool = ThreadPoolExecutor(max_workers=s.MAX_CONCURRENT_INVOICES, thread_name_prefix="ingest")
        self._in_flight: dict[str, Future] = {}
        self._seen: dict[str, tuple[int, float, float]] = {}   # path -> (size, mtime, first_seen_stable)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()      # loop thread and POST /invoices/scan may overlap
        self.last_scan_at: float | None = None

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        s = get_settings()
        for d in (s.INCOMING_DIR, s.PROCESSED_DIR, s.FAILED_DIR, s.METADATA_DIR, s.REPORTS_DIR):
            d.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._run, name="folder-monitor", daemon=True)
        self._thread.start()
        log.info("monitoring %s every %.1fs", self.incoming, self.interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        self._pool.shutdown(wait=True, cancel_futures=True)

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ---------------------------------------------------------------- loop
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
            except Exception:  # noqa: BLE001 - the loop must survive anything
                log.exception("scan failed")
            self._stop.wait(self.interval)

    def scan_once(self) -> int:
        """One pass. Returns number of files submitted. Also used by POST /invoices/scan."""
        with self._scan_lock:
            return self._scan()

    def _scan(self) -> int:
        self.last_scan_at = time.time()
        submitted = 0
        now = time.time()
        present: set[str] = set()
        # metadata .json files first, so an invoice dropped together with its
        # metadata finds it in the same scan
        entries = sorted(self.incoming.iterdir(), key=lambda p: (p.suffix.lower() != ".json", p.name))
        for entry in entries:
            if not entry.is_file():
                continue
            key = str(entry)
            present.add(key)
            if entry.name.startswith(_IGNORED_PREFIXES) or entry.name.lower().endswith(_IGNORED_SUFFIXES):
                continue
            with self._lock:
                if key in self._in_flight:
                    continue
            if entry.suffix.lower() == ".json":
                if self._is_stable(entry, now):
                    self._take_metadata(entry)
                continue
            if entry.suffix.lower() not in SUPPORTED_EXTENSIONS:
                self._reject_unsupported(entry)
                continue
            if not self._is_stable(entry, now):
                continue
            with self._lock:
                self._in_flight[key] = self._pool.submit(self._process, entry)
            submitted += 1
        for gone in set(self._seen) - present:      # forget files that left the folder
            self._seen.pop(gone, None)
        return submitted

    def _is_stable(self, entry: Path, now: float) -> bool:
        try:
            st = entry.stat()
        except FileNotFoundError:
            return False
        key = str(entry)
        prev = self._seen.get(key)
        if prev is None or prev[0] != st.st_size or prev[1] != st.st_mtime:
            self._seen[key] = (st.st_size, st.st_mtime, now)
            return self.stable_for == 0
        return now - prev[2] >= self.stable_for

    def _process(self, path: Path) -> None:
        key = str(path)
        try:
            result = runner.ingest_file(path)
            log.info("processed %s -> status=%s awaiting_review=%s",
                     path.name, result.get("status"), result.get("awaiting_review"))
        except Exception:  # noqa: BLE001
            # The graph's own failure handler normally catches errors. Reaching here
            # means infrastructure trouble (DB down). Leave the file in incoming/
            # so the next scan retries it.
            log.exception("ingestion crashed for %s; will retry on next scan", path.name)
        finally:
            with self._lock:
                self._in_flight.pop(key, None)
            self._seen.pop(key, None)

    def _take_metadata(self, entry: Path) -> None:
        """Valid e-mail metadata -> metadata/ folder; anything else -> failed/."""
        meta = metadata.read_metadata_file(entry)
        if meta is None:
            self._reject_unsupported(entry, reason="JSON is not e-mail metadata (needs an 'attachments' list)")
            return
        try:
            repo.record_file_event(file_name=entry.name, file_path=str(entry), event="metadata",
                                   detail=f"attachments: {', '.join(meta.attachments)}")
        except Exception:  # noqa: BLE001
            log.exception("could not record metadata file %s", entry.name)
            return
        files.archive_file(entry, get_settings().METADATA_DIR)
        self._seen.pop(str(entry), None)
        log.info("metadata %s stored (attachments: %s)", entry.name, meta.attachments)

    def _reject_unsupported(self, entry: Path, reason: str | None = None) -> None:
        try:
            repo.record_file_event(file_name=entry.name, file_path=str(entry), event="unsupported_type",
                                   detail=reason or f"extension {entry.suffix or '(none)'} is not supported")
        except Exception:  # noqa: BLE001
            log.exception("could not record unsupported file %s", entry.name)
            return                                    # keep it; retry recording next scan
        files.archive_file(entry, get_settings().FAILED_DIR, tag="unsupported")
