"""Shared logging helper for grouped test log files.

Each test module writes a clean, readable, detailed log file sitting right next
to its script (e.g. ``test_personas.py`` -> ``test_personas.log``).

Format:
    YYYY-MM-DD HH:MM:SS | LEVEL   | logger | message
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable


def log_path_for(test_file: str) -> Path:
    """Return the grouped ``.log`` file path next to ``test_file``."""
    return Path(test_file).with_suffix(".log")


@contextmanager
def capture_logs_to(test_file: str, logger_names: Iterable[str]):
    """Attach a fresh file handler to ``logger_names`` for the duration of a test module."""
    log_path = log_path_for(test_file)
    handler = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    handler.setLevel(logging.INFO)

    targets = [logging.getLogger(name) for name in logger_names]
    previous_levels = {t: t.level for t in targets}
    for target in targets:
        target.setLevel(logging.INFO)
        target.addHandler(handler)
    try:
        yield log_path
    finally:
        for target in targets:
            target.removeHandler(handler)
            target.setLevel(previous_levels[target])
        handler.close()


def preview(text: str, limit: int = 140) -> str:
    """Return a clean single-line preview of text for readable logs."""
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else f"{collapsed[:limit - 3]}..."
