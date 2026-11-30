"""Corporate-standard UTC stdout logger for the Streamlit UI service.

Writes strictly to stdout (Spec 8.1) and is idempotent across Streamlit script
reruns so handlers are never duplicated.
"""
from __future__ import annotations

import logging
import os
import sys
import time

_PARENT_NAME = "streamlit_ui"


class _UtcFormatter(logging.Formatter):
    converter = time.gmtime


def _ensure_parent() -> logging.Logger:
    parent = logging.getLogger(_PARENT_NAME)
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    parent.setLevel(level)
    if not parent.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            _UtcFormatter(
                fmt="%(asctime)s.%(msecs)03dZ | %(levelname)-7s | streamlit    | %(name)-25s | %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        )
        parent.addHandler(handler)
        parent.propagate = False
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return parent


def get_logger(component: str) -> logging.Logger:
    """Return a child logger under ``streamlit_ui.<component>``."""
    _ensure_parent()
    clean = component.strip().lstrip(".")
    return logging.getLogger(f"{_PARENT_NAME}.{clean}" if clean else _PARENT_NAME)
