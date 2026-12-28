"""Helpers for live Docker integration tests (reads .env safely without mutating os.environ)."""
from __future__ import annotations

import socket
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]


def load_dotenv_dict() -> dict[str, str]:
    """Parse key=value pairs from .env without logging or modifying process env."""
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return {}
    out: dict[str, str] = {}
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """Return ``True`` if a TCP connection to ``(host, port)`` succeeds within ``timeout`` seconds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def pg_dsn(user: str, password: str, db: str, host: str = "127.0.0.1", port: int = 5432) -> str:
    """Build a PostgreSQL connection URI with URL-encoded ``user`` and ``password`` credentials."""
    return f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{db}"
