"""Filesystem helpers: checksum and archive moves. Implemented (shared infra).

Folder layout on the bind-mounted volume:
    /data/incoming/            <- the monitor watches ONLY this (non-recursive)
    /data/processed/           <- ingested successfully
    /data/processed/duplicates <- same content already audited
    /data/failed/              <- unsupported / unreadable / ingestion failed
"""
from __future__ import annotations

import logging
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

from blake3 import blake3

log = logging.getLogger(__name__)


def blake3_file(path: str | Path) -> str:
    """Return the 64-char BLAKE3 hex digest using zero-copy mmap and multithreaded SIMD."""
    h = blake3(max_threads=blake3.AUTO)
    h.update_mmap(path)
    return h.hexdigest()


def archive_file(src: str | Path, dest_dir: str | Path, *, tag: str | None = None) -> str:
    """Move `src` into `dest_dir` and return the new absolute path.

    * Never overwrites: on a name clash the file gets a UTC timestamp (+tag) suffix.
      Vendors reuse file names, so clashes are normal.
    * os.replace is atomic when src and dest are on the same filesystem
      (they are: one bind mount). Falls back to shutil.move across devices.
    * If `src` no longer exists (already moved by an earlier, interrupted
      run) returns the path where it would have been moved, so callers stay idempotent.
    """
    src = Path(src)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / src.name
    if target.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        suffix = f"__{tag}" if tag else ""
        target = dest_dir / f"{src.stem}__{stamp}{suffix}{src.suffix}"
    if not src.exists():
        log.warning("archive_file: %s is already gone; assuming it was archived", src)
        return str(target)
    try:
        os.replace(src, target)
    except OSError:
        shutil.move(str(src), str(target))
    log.info("archived %s -> %s", src, target)
    return str(target)
