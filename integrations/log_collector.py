"""Automatic real-time structured log collector for AI Invoice Auditor.

Runs automatically inside the ``agent`` container on ``docker compose up -d``
(via ``main.py`` lifespan when ``LOG_COLLECTOR_ENABLED=true``) and can also be
invoked directly from the host via ``scripts/log_collector.py``.

Writes normalized, noise-filtered, secret-redacted, datetime-named log files
(``YYYY-MM-DD_HH-MM-SS.log``) in real time under ``logs/`` across all 8
operational categories:

    logs/
    ├── system/     YYYY-MM-DD_HH-MM-SS.log  (unified real-time timeline)
    ├── docker/     YYYY-MM-DD_HH-MM-SS.log  (Docker engine, events, stats)
    ├── agent/      YYYY-MM-DD_HH-MM-SS.log  (FastAPI, LangGraph, RAG, monitor)
    ├── mock-erp/   YYYY-MM-DD_HH-MM-SS.log  (ERP API & Postgres erp pool)
    ├── streamlit/  YYYY-MM-DD_HH-MM-SS.log  (UI server, uploads, HITL actions)
    ├── redis/      YYYY-MM-DD_HH-MM-SS.log  (Redis 7 notices & cache telemetry)
    ├── postgres/   YYYY-MM-DD_HH-MM-SS.log  (PostgreSQL 16 logs & DB telemetry)
    └── qdrant/     YYYY-MM-DD_HH-MM-SS.log  (Qdrant vector ops & index telemetry)

Design guarantees:
  * 100% Python standard library for Docker Engine Unix-socket HTTP API
    (``/var/run/docker.sock``) — zero Docker CLI binary or extra pip packages
    needed inside containers.
  * Containers continue logging strictly to stdout/stderr (Spec 8.1); this
    collector streams those stdout/stderr buffers + Docker Engine events to
    the host-mounted ``./logs`` folder in real time.
  * Fail-safe isolation: every socket, HTTP probe, and file write is guarded
    so logging issues can NEVER crash ``agent`` or any other service.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator

# ---------------------------------------------------------------------------
# Constants & category mappings
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOGS_DIR = REPO_ROOT / "logs"
DEFAULT_PROJECT = "invoice-auditor"
DEFAULT_DOCKER_SOCKET = "/var/run/docker.sock"
PID_FILENAME = ".collector.pid"

CATEGORIES: tuple[str, ...] = (
    "system",
    "docker",
    "agent",
    "mcp",
    "a2a",
    "guardrails",
    "mock-erp",
    "streamlit",
    "redis",
    "postgres",
    "qdrant",
)

SERVICE_TO_CATEGORY: dict[str, str] = {
    "agent": "agent",
    "mock-erp": "mock-erp",
    "streamlit-ui": "streamlit",
    "redis": "redis",
    "postgres": "postgres",
    "qdrant": "qdrant",
}

CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "system": "Unified real-time timeline across all 6 services and Docker lifecycle",
    "docker": "Docker Engine inventory, Compose lifecycle events, and container resource health",
    "agent": "Docker container 'agent' (FastAPI, LangGraph workflow, FolderMonitor, RAG)",
    "mcp": "FastMCP tool plane (mcp-document, mcp-validation, mcp-rag tool calls & discovery)",
    "a2a": "Agent-to-Agent (A2A) protocol gateway (lg-invoice-auditor, adk-validation-agent, adk-rag-agent)",
    "guardrails": "Responsible AI (RAI) guardrails audit trail (Lakera Guard, Guardrails AI, PII/secret/grounding scanners)",
    "mock-erp": "Docker container 'mock-erp' (Read-only ERP HTTP API over Postgres erp schema)",
    "streamlit": "Docker container 'streamlit-ui' (HITL Auditor Dashboard, UI actions & API/DB client)",
    "redis": "Docker container 'redis' (Redis 7 ephemeral cache notices & memory/hit telemetry)",
    "postgres": "Docker container 'postgres' (PostgreSQL 16 engine, checkpoints & DB telemetry)",
    "qdrant": "Docker container 'qdrant' (Qdrant vector store HTTP ops, indexing & shard telemetry)",
}

# ---------------------------------------------------------------------------
# Regexes for ANSI stripping, secret redaction, and native log parsing
# ---------------------------------------------------------------------------
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(postgres(?:ql)?://[^:\s/@]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"(redis://[^:\s/@]*:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"(imaps?://[^:\s/]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AKIA***REDACTED***"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (
        re.compile(
            r"(\b(?:AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|LAKERA_GUARD_API_KEY|LANGFUSE_SECRET_KEY|GRAFANA_ADMIN_PASSWORD|GF_SECURITY_ADMIN_PASSWORD|IMAP_PASSWORD|IMAP_APP_PASSWORD|EMAIL_WEBHOOK_SECRET|A2A_SERVICE_SECRET|PASSWORD|SECRET|API_KEY|ACCESS_TOKEN)\s*[=:]\s*)([^\s,;\"']+)",
            re.IGNORECASE,
        ),
        r"\1***",
    ),
    (re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/-]+=*)", re.IGNORECASE), r"\1***"),
    (re.compile(r"\b(?:sk-lf-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{30,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"), "[REDACTED_TOKEN]"),
)

_DOCKER_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\s?(.*)$")

_CORPORATE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z)\s*\|\s*([A-Z]+)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(.*)$"
)

_PY_LEGACY_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[,.](\d{3,6}))?\s+(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)\s+([^\s:]+):?\s+(.*)$"
)

_UVICORN_RE = re.compile(r"^(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL):\s+(.*)$")

_POSTGRES_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})(?:\.(\d{3}))?\s+UTC\s+\[(\d+)\]\s+(LOG|INFO|NOTICE|WARNING|ERROR|FATAL|PANIC|DETAIL|HINT|STATEMENT|CONTEXT):\s+(.*)$"
)

_REDIS_STD_RE = re.compile(
    r"^(\d+):([A-Za-z])\s+\d{1,2}\s+[A-Za-z]{3}\s+\d{4}\s+\d{2}:\d{2}:\d{2}\.\d{3}\s+([*#.\-])\s+(.*)$"
)
_REDIS_SIG_RE = re.compile(r"^(\d+):signal-handler\s+\(\d+\)\s+(.*)$")

_QDRANT_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z\s+(TRACE|DEBUG|INFO|WARN|WARNING|ERROR)\s+([^:\s]+(?:::[^:\s]+)*):\s+(.*)$"
)
_QDRANT_HTTP_RE = re.compile(
    r'^(\S+)\s+"([A-Z]+)\s+(\S+)\s+HTTP/[^"]+"\s+(\d{3})\s+(\d+)\s+"[^"]*"\s+"[^"]*"\s+([0-9.]+)$'
)
_QDRANT_ASCII_BANNER_RE = re.compile(r"^[\s_|/\\`',\-()]+$")

_STREAMLIT_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\.(\d{3})\s+(.*)$")

_NOISE_HTTP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'"GET /health(?:/live)? HTTP/[^"]+"\s+200\b'),
    re.compile(r'"GET /_stcore/health HTTP/[^"]+"\s+200\b'),
    re.compile(r'"GET /(?:readyz|healthz|livez) HTTP/[^"]+"\s+200\b'),
    re.compile(r"\bpath=/health(?:/live)?\s+status=200\b"),
)

_IGNORED_DOCKER_ACTIONS = frozenset({
    "exec_create",
    "exec_start",
    "exec_die",
    "exec_detach",
})


# ---------------------------------------------------------------------------
# Data model & formatting helpers
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LogRecord:
    """Single normalized structured log entry."""

    timestamp: str
    level: str
    service: str
    component: str
    message: str

    def format_line(self) -> str:
        """Render the record as a pipe-delimited single log line with padded columns."""
        comp = self.component if len(self.component) <= 25 else self.component[:22] + "..."
        return f"{self.timestamp} | {self.level:<7} | {self.service:<12} | {comp:<25} | {self.message}"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def format_utc_ts(dt: datetime | None = None) -> str:
    """Format a UTC datetime as an ISO-8601 millisecond timestamp ending in ``Z``."""
    now = dt or utc_now()
    return f"{now.strftime('%Y-%m-%dT%H:%M:%S')}.{now.microsecond // 1000:03d}Z"


def format_filename_dt(dt: datetime | None = None) -> str:
    """Cross-platform-safe datetime filename stamp: ``YYYY-MM-DD_HH-MM-SS`` (UTC)."""
    now = dt or utc_now()
    return now.strftime("%Y-%m-%d_%H-%M-%S")


def strip_ansi(text: str) -> str:
    """Remove ANSI terminal escape sequences from ``text``."""
    return _ANSI_RE.sub("", text)


def redact_secrets(text: str) -> str:
    """Mask DSN passwords, AWS keys, private keys, bearer tokens, and secret env values."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def _normalize_level(raw: str) -> str:
    """Map service-specific severity labels (e.g. WARN, LOG, FATAL) to standard Python levels."""
    upper = raw.strip().upper()
    mapping = {
        "WARN": "WARNING",
        "LOG": "INFO",
        "NOTICE": "INFO",
        "TRACE": "DEBUG",
        "FATAL": "ERROR",
        "PANIC": "CRITICAL",
        "DETAIL": "INFO",
        "HINT": "INFO",
        "STATEMENT": "INFO",
        "CONTEXT": "INFO",
    }
    return mapping.get(upper, upper if upper in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"} else "INFO")


def _normalize_iso_ms(ts_raw: str) -> str:
    """Normalize a UTC ISO-8601 timestamp string to exact 3-digit millisecond precision."""
    base = ts_raw.rstrip("Z")
    if "." in base:
        head, frac = base.split(".", 1)
        ms = (frac + "000")[:3]
        return f"{head}.{ms}Z"
    return f"{base}.000Z"


def split_docker_timestamp(raw_line: str, *, fallback_ts: str | None = None) -> tuple[str, str]:
    """Strip ANSI codes and split a leading Docker RFC3339 timestamp from the message body."""
    clean = strip_ansi(raw_line).rstrip("\r\n")
    m = _DOCKER_TS_RE.match(clean)
    if m:
        return _normalize_iso_ms(m.group(1)), m.group(2)
    return fallback_ts or format_utc_ts(), clean


def _is_health_noise(text: str) -> bool:
    """Return True if ``text`` matches a routine HTTP 200 health-check log line."""
    return any(p.search(text) for p in _NOISE_HTTP_PATTERNS)


def _simplify_qdrant_component(module: str) -> str:
    """Collapse verbose Qdrant Rust module paths into concise ``qdrant.<subsystem>`` labels."""
    if module.startswith("actix_web"):
        return "qdrant.http"
    if module.startswith("storage::"):
        return "qdrant.storage"
    if module.startswith("collection::"):
        return "qdrant.collection"
    if module == "qdrant" or module.startswith("qdrant::"):
        return "qdrant.server"
    short = module.split("::")[0]
    return f"qdrant.{short}"


def normalize_service_line(
    category: str,
    raw_line: str,
    *,
    fallback_ts: str | None = None,
) -> LogRecord | None:
    """Parse one raw container log line into a uniform ``LogRecord``."""
    ts, body = split_docker_timestamp(raw_line, fallback_ts=fallback_ts)
    stripped = body.strip()
    if not stripped:
        return None
    if _is_health_noise(stripped):
        return None

    m = _CORPORATE_RE.match(stripped)
    if m:
        line_ts, level, _svc, comp, msg = m.groups()
        msg_clean = redact_secrets(msg.strip())
        if not msg_clean or _is_health_noise(msg_clean):
            return None
        return LogRecord(
            timestamp=line_ts,
            level=_normalize_level(level),
            service=category,
            component=comp.strip(),
            message=msg_clean,
        )

    if category == "postgres":
        pm = _POSTGRES_RE.match(stripped)
        if pm:
            d_part, t_part, ms_part, pid, pg_lvl, pg_msg = pm.groups()
            pg_ts = f"{d_part}T{t_part}.{ms_part or '000'}Z"
            msg_text = pg_msg.strip()
            comp = "postgres.checkpoint" if "checkpoint" in msg_text.lower() else (
                "postgres.detail" if pg_lvl in {"DETAIL", "HINT", "STATEMENT", "CONTEXT"} else "postgres.server"
            )
            lvl = "WARNING" if "terminating connection due to administrator command" in msg_text.lower() else _normalize_level(pg_lvl)
            return LogRecord(
                timestamp=pg_ts,
                level=lvl,
                service="postgres",
                component=comp,
                message=redact_secrets(f"[pid={pid}] {msg_text}"),
            )
        comp = "postgres.initdb" if any(k in stripped.lower() for k in ("initdb", "database directory", "grant", "create ", "seed")) else "postgres.entrypoint"
        return LogRecord(timestamp=ts, level="INFO", service="postgres", component=comp, message=redact_secrets(stripped))

    if category == "redis":
        rm = _REDIS_STD_RE.match(stripped)
        if rm:
            pid, _role, sym, r_msg = rm.groups()
            msg_text = r_msg.strip()
            lvl = {"*": "INFO", "#": "WARNING", ".": "DEBUG", "-": "DEBUG"}.get(sym, "INFO")
            if lvl == "WARNING" and "ready to exit, bye bye" in msg_text.lower():
                lvl = "INFO"
            return LogRecord(
                timestamp=ts,
                level=lvl,
                service="redis",
                component="redis.server",
                message=redact_secrets(f"[pid={pid}] {msg_text}"),
            )
        sm = _REDIS_SIG_RE.match(stripped)
        if sm:
            pid, s_msg = sm.groups()
            return LogRecord(
                timestamp=ts,
                level="INFO",
                service="redis",
                component="redis.signal",
                message=redact_secrets(f"[pid={pid}] {s_msg.strip()}"),
            )
        return LogRecord(timestamp=ts, level="INFO", service="redis", component="redis.server", message=redact_secrets(stripped))

    if category == "qdrant":
        qm = _QDRANT_RE.match(stripped)
        if qm:
            q_dt, q_frac, q_lvl, q_mod, q_msg = qm.groups()
            q_ms = ((q_frac or "000") + "000")[:3]
            q_ts = f"{q_dt}.{q_ms}Z"
            comp = _simplify_qdrant_component(q_mod)
            hm = _QDRANT_HTTP_RE.match(q_msg.strip())
            if hm:
                client_ip, method, path, status_s, size_b, sec_s = hm.groups()
                status_i = int(status_s)
                if path in ("/readyz", "/healthz", "/livez") and status_i == 200:
                    return None
                dur_ms = float(sec_s) * 1000.0
                lvl = "ERROR" if status_i >= 500 else ("WARNING" if status_i >= 400 else "INFO")
                msg = f"method={method} path={path} status={status_i} bytes={size_b} duration_ms={dur_ms:.1f} client={client_ip}"
                return LogRecord(timestamp=q_ts, level=lvl, service="qdrant", component=comp, message=redact_secrets(msg))
            return LogRecord(
                timestamp=q_ts,
                level=_normalize_level(q_lvl),
                service="qdrant",
                component=comp,
                message=redact_secrets(q_msg.strip()),
            )
        if any(ch in stripped for ch in ("█", "▄", "▀", "╔", "╗", "╚", "╝", "║", "═")) or _QDRANT_ASCII_BANNER_RE.match(stripped):
            return None
        return LogRecord(timestamp=ts, level="INFO", service="qdrant", component="qdrant.server", message=redact_secrets(stripped))

    lm = _PY_LEGACY_RE.match(stripped)
    if lm:
        d_part, t_part, ms_part, lvl, logger_name, msg = lm.groups()
        ms = ((ms_part or "000") + "000")[:3]
        py_ts = f"{d_part}T{t_part}.{ms}Z"
        return LogRecord(
            timestamp=py_ts,
            level=_normalize_level(lvl),
            service=category,
            component=logger_name.strip(),
            message=redact_secrets(msg.strip()),
        )

    um = _UVICORN_RE.match(stripped)
    if um:
        lvl, msg = um.groups()
        if _is_health_noise(msg):
            return None
        return LogRecord(
            timestamp=ts,
            level=_normalize_level(lvl),
            service=category,
            component=f"{category.replace('-', '_')}.uvicorn",
            message=redact_secrets(msg.strip()),
        )

    if category == "streamlit":
        if stripped.startswith("You can now view your Streamlit app"):
            return None
        stm = _STREAMLIT_TS_RE.match(stripped)
        if stm:
            d_part, t_part, ms_part, msg = stm.groups()
            return LogRecord(
                timestamp=f"{d_part}T{t_part}.{ms_part}Z",
                level="INFO",
                service="streamlit",
                component="streamlit.server",
                message=redact_secrets(msg.strip()),
            )
        if stripped.startswith(("Local URL:", "Network URL:", "External URL:", "Stopping...")):
            return LogRecord(
                timestamp=ts,
                level="INFO",
                service="streamlit",
                component="streamlit.server",
                message=redact_secrets(stripped),
            )

    inferred_lvl = "ERROR" if any(k in stripped for k in ("Traceback (most recent call last)", "Error:", "Exception:")) else "INFO"
    return LogRecord(
        timestamp=ts,
        level=inferred_lvl,
        service=category,
        component=f"{category.replace('-', '_')}.stdout",
        message=redact_secrets(stripped),
    )


def normalize_docker_event(event: dict[str, Any]) -> tuple[LogRecord | None, bool]:
    """Convert one Docker Engine event JSON dict to ``(LogRecord, mirror_to_system)``."""
    action = str(event.get("Action") or event.get("status") or "").strip()
    if not action:
        return None, False
    action_base = action.split(":", 1)[0].strip()
    if action_base in _IGNORED_DOCKER_ACTIONS:
        return None, False

    ev_type = str(event.get("Type") or "container")
    actor = event.get("Actor") or {}
    attrs = actor.get("Attributes") or {}
    name = attrs.get("name") or attrs.get("com.docker.compose.service") or str(actor.get("ID") or "")[:12] or "unknown"
    image = attrs.get("image") or ""
    exit_code = attrs.get("exitCode")

    ts_nano = event.get("timeNano")
    ts_sec = event.get("time")
    if isinstance(ts_nano, (int, float)) and ts_nano > 0:
        dt = datetime.fromtimestamp(ts_nano / 1_000_000_000, tz=UTC)
    elif isinstance(ts_sec, (int, float)) and ts_sec > 0:
        dt = datetime.fromtimestamp(ts_sec, tz=UTC)
    else:
        dt = utc_now()
    ts = format_utc_ts(dt)

    if action_base in {"oom", "kill"} or "unhealthy" in action.lower():
        level = "ERROR"
    elif action_base == "die" and exit_code not in (None, "0", 0):
        level = "ERROR"
    elif action_base in {"stop", "die", "restart", "pause"}:
        level = "WARNING"
    else:
        level = "INFO"

    parts = [f"event={action}", f"type={ev_type}", f"target={name}"]
    if image:
        parts.append(f"image={image}")
    if exit_code is not None:
        parts.append(f"exit_code={exit_code}")

    record = LogRecord(
        timestamp=ts,
        level=level,
        service="docker",
        component="docker.events",
        message=redact_secrets(" ".join(parts)),
    )
    mirror_to_system = ev_type == "container" and (
        action_base in {"start", "stop", "restart", "die", "oom", "kill", "health_status"}
    )
    return record, mirror_to_system


# ---------------------------------------------------------------------------
# Pure-stdlib Docker Engine Unix-socket HTTP client
# ---------------------------------------------------------------------------
class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection speaking directly over a Unix domain socket."""

    def __init__(self, socket_path: str, timeout: float | None = 5.0) -> None:
        """Initialize an HTTP connection bound to a local Unix socket path."""
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        """Open and connect an ``AF_UNIX`` stream socket to the Docker daemon socket."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _read_exact(resp: http.client.HTTPResponse, n: int) -> bytes:
    """Read exactly ``n`` bytes from a chunked/streaming HTTPResponse, or b'' on EOF."""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = resp.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def decode_docker_multiplexed_stream(resp: http.client.HTTPResponse) -> Iterator[str]:
    """Yield UTF-8 lines in real time from a Docker Engine ``/containers/{id}/logs`` response.

    Supports both standard 8-byte multiplexed streams (stdout=1 / stderr=2) and
    plain TTY streams cleanly without buffering lag.
    """
    carry = ""
    while True:
        hdr = _read_exact(resp, 8)
        if not hdr:
            break
        if len(hdr) == 8 and hdr[0] in (0, 1, 2) and hdr[1:4] == b"\x00\x00\x00":
            _, size = struct.unpack(">BxxxI", hdr)
            if size == 0:
                continue
            payload = _read_exact(resp, size)
            if not payload:
                break
            text = carry + payload.decode("utf-8", errors="replace")
            lines = text.splitlines(keepends=True)
            carry = ""
            for ln in lines:
                if ln.endswith(("\n", "\r")):
                    yield ln.rstrip("\r\n")
                else:
                    carry = ln
        else:
            # Plain TTY stream fallback
            rest = resp.readline()
            yield (hdr + rest).decode("utf-8", errors="replace").rstrip("\r\n")
    if carry:
        yield carry.rstrip("\r\n")


def _human_bytes(num: float) -> str:
    """Format a byte count using binary IEC units (B, KiB, MiB, GiB, TiB, PiB)."""
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(num) < 1024.0:
            return f"{num:.1f}{unit}" if unit != "B" else f"{int(num)}B"
        num /= 1024.0
    return f"{num:.1f}PiB"


def format_docker_api_stats(container: str, raw: dict[str, Any]) -> str:
    """Format a Docker Engine ``/containers/{id}/stats?stream=0`` payload concisely."""
    cpu_stats = raw.get("cpu_stats") or {}
    precpu_stats = raw.get("precpu_stats") or {}
    cpu_delta = float((cpu_stats.get("cpu_usage") or {}).get("total_usage", 0)) - float(
        (precpu_stats.get("cpu_usage") or {}).get("total_usage", 0)
    )
    sys_delta = float(cpu_stats.get("system_cpu_usage", 0)) - float(precpu_stats.get("system_cpu_usage", 0))
    online_cpus = int(cpu_stats.get("online_cpus") or len((cpu_stats.get("cpu_usage") or {}).get("percpu_usage") or []) or 1)
    cpu_pct = (cpu_delta / sys_delta) * online_cpus * 100.0 if sys_delta > 0 and cpu_delta >= 0 else 0.0

    mem = raw.get("memory_stats") or {}
    mem_used = float(mem.get("usage", 0)) - float((mem.get("stats") or {}).get("inactive_file", 0))
    mem_used = max(0.0, mem_used)
    mem_limit = float(mem.get("limit", 0))
    mem_pct = (mem_used / mem_limit) * 100.0 if mem_limit > 0 else 0.0

    pids = (raw.get("pids_stats") or {}).get("current", "?")
    nets = raw.get("networks") or {}
    rx = sum(float(v.get("rx_bytes", 0)) for v in nets.values() if isinstance(v, dict))
    tx = sum(float(v.get("tx_bytes", 0)) for v in nets.values() if isinstance(v, dict))
    return (
        f"container={container} cpu={cpu_pct:.2f}% "
        f"mem={_human_bytes(mem_used)} / {_human_bytes(mem_limit)} ({mem_pct:.2f}%) "
        f"pids={pids} net_io={_human_bytes(rx)} / {_human_bytes(tx)}"
    )


class DockerUnixClient:
    """Thread-safe Docker Engine REST client over ``/var/run/docker.sock``."""

    def __init__(self, socket_path: str = DEFAULT_DOCKER_SOCKET) -> None:
        """Initialize the client for ``socket_path`` and track open streaming connections."""
        self.socket_path = socket_path
        self._lock = threading.Lock()
        self._active_conns: set[_UnixHTTPConnection] = set()

    def available(self) -> bool:
        """Return True if the Docker Unix socket exists and responds HTTP 200 to ``/_ping``."""
        if not hasattr(socket, "AF_UNIX") or not os.path.exists(self.socket_path):
            return False
        try:
            conn = _UnixHTTPConnection(self.socket_path, timeout=2.0)
            try:
                conn.request("GET", "/_ping")
                resp = conn.getresponse()
                resp.read()
                return resp.status == 200
            finally:
                conn.close()
        except OSError:
            return False

    def get_json(self, path: str, *, timeout: float = 5.0) -> Any:
        """Send a GET request to the Docker Engine API and parse the JSON response or return None."""
        conn = _UnixHTTPConnection(self.socket_path, timeout=timeout)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status >= 400:
                return None
            return json.loads(body.decode("utf-8", errors="replace")) if body else None
        except (OSError, http.client.HTTPException, ValueError):
            return None
        finally:
            conn.close()

    def open_stream(self, path: str) -> tuple[_UnixHTTPConnection, http.client.HTTPResponse] | None:
        """Open a long-lived streaming GET request and register the connection for clean shutdown."""
        conn = _UnixHTTPConnection(self.socket_path, timeout=None)
        with self._lock:
            self._active_conns.add(conn)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            if resp.status >= 400:
                resp.read()
                self.close_conn(conn)
                return None
            return conn, resp
        except (OSError, http.client.HTTPException):
            self.close_conn(conn)
            return None

    def close_conn(self, conn: _UnixHTTPConnection) -> None:
        """Unregister, shut down, and close a single streaming Unix socket connection."""
        with self._lock:
            self._active_conns.discard(conn)
        try:
            if conn.sock is not None:
                try:
                    conn.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            conn.close()
        except OSError:
            pass

    def close_all(self) -> None:
        """Force-shutdown and close all currently registered streaming connections."""
        with self._lock:
            conns = list(self._active_conns)
            self._active_conns.clear()
        for conn in conns:
            try:
                if conn.sock is not None:
                    try:
                        conn.sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                conn.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Datetime-named rotating file writer
# ---------------------------------------------------------------------------
class CategoryLogWriter:
    """Thread-safe writer for one log category under ``logs/<category>/<datetime>.log``."""

    def __init__(
        self,
        logs_dir: Path,
        category: str,
        *,
        max_bytes: int = 25 * 1024 * 1024,
        max_files: int = 30,
        session_dt: datetime | None = None,
    ) -> None:
        """Create the category folder and open an initial datetime-stamped log file."""
        self.logs_dir = logs_dir
        self.category = category
        self.folder = logs_dir / category
        self.max_bytes = max(0, max_bytes)
        self.max_files = max(0, max_files)
        self._lock = threading.Lock()
        self._fh = None
        self._current_path: Path | None = None
        self._current_day: str = ""
        self._bytes_written: int = 0
        self._lines_written: int = 0
        self._open_new_file(session_dt or utc_now())

    @property
    def current_path(self) -> Path:
        """Return the path of the currently open log file for this category."""
        assert self._current_path is not None
        return self._current_path

    def _next_path(self, now: datetime) -> Path:
        """Compute a unique UTC datetime-stamped ``.log`` file path under ``self.folder``."""
        self.folder.mkdir(parents=True, exist_ok=True)
        stamp = format_filename_dt(now)
        candidate = self.folder / f"{stamp}.log"
        suffix = 1
        while candidate.exists():
            candidate = self.folder / f"{stamp}_{suffix:02d}.log"
            suffix += 1
        return candidate

    def _enforce_retention(self) -> None:
        """Delete oldest ``.log`` files in ``self.folder`` beyond ``self.max_files``."""
        if self.max_files <= 0 or not self.folder.is_dir():
            return
        files = sorted(self.folder.glob("*.log"), key=lambda p: p.name)
        excess = len(files) - self.max_files
        for stale in files[: max(0, excess)]:
            if stale != self._current_path:
                try:
                    stale.unlink()
                except OSError:
                    pass

    def _open_new_file(self, now: datetime) -> None:
        """Rotate to a fresh file, write the column header banner, and prune old files."""
        if self._fh is not None:
            try:
                self._fh.flush()
                self._fh.close()
            except OSError:
                pass
        path = self._next_path(now)
        self._fh = path.open("a", encoding="utf-8", buffering=1)
        self._current_path = path
        self._current_day = now.strftime("%Y-%m-%d")
        self._bytes_written = 0
        self._lines_written = 0
        desc = CATEGORY_DESCRIPTIONS.get(self.category, self.category)
        header = (
            "# ==============================================================================\n"
            "# AI Invoice Auditor — Corporate Standard Runtime Log\n"
            f"# Category  : {self.category}\n"
            f"# Source    : {desc}\n"
            f"# Started   : {format_utc_ts(now)} (UTC)\n"
            "# Format    : TIMESTAMP (UTC)          | LEVEL   | SERVICE      | COMPONENT                 | MESSAGE\n"
            "# ==============================================================================\n"
        )
        self._fh.write(header)
        self._fh.flush()
        self._bytes_written = len(header.encode("utf-8"))
        self._enforce_retention()

    def write(self, record: LogRecord, *, now: datetime | None = None) -> None:
        """Format and append one ``LogRecord``, rotating on UTC day rollover or ``max_bytes``."""
        ts_now = now or utc_now()
        day = ts_now.strftime("%Y-%m-%d")
        line = record.format_line() + "\n"
        encoded_len = len(line.encode("utf-8"))
        with self._lock:
            if self._fh is None:
                return
            if day != self._current_day or (self.max_bytes > 0 and self._bytes_written + encoded_len > self.max_bytes):
                self._open_new_file(ts_now)
            self._fh.write(line)
            self._fh.flush()
            self._bytes_written += encoded_len
            self._lines_written += 1

    def close(self, *, reason: str = "session_complete") -> None:
        """Write a closing footer comment, flush, and close the active file handle."""
        with self._lock:
            if self._fh is None:
                return
            footer = f"# --- log closed at {format_utc_ts()} (reason={reason}, entries={self._lines_written}) ---\n"
            try:
                self._fh.write(footer)
                self._fh.flush()
                self._fh.close()
            except OSError:
                pass
            finally:
                self._fh = None


# ---------------------------------------------------------------------------
# Subprocess & HTTP telemetry helpers (read-only, timeout-guarded, zero-crash)
# ---------------------------------------------------------------------------
def _run_cmd(cmd: list[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess[str] | None:
    """Run a subprocess command with captured output and timeout, returning None on OS/timeout error."""
    try:
        return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _http_get(url: str, *, timeout: float = 3.0) -> tuple[int | None, str]:
    """Perform a timeout-bounded HTTP GET and return ``(status_code_or_None, body_or_error)``."""
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            body = str(exc)
        return exc.code, body
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


def docker_available() -> bool:
    """Return True if the ``docker`` CLI binary is installed and can reach the daemon."""
    if not shutil.which("docker"):
        return False
    res = _run_cmd(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=4.0)
    return res is not None and res.returncode == 0


def collect_docker_inventory_unix(client: DockerUnixClient, project: str) -> tuple[list[LogRecord], dict[str, tuple[str, str]]]:
    """Query Engine version, Compose containers, network, and volumes via the Unix socket API."""
    ts = format_utc_ts()
    records: list[LogRecord] = []
    states: dict[str, tuple[str, str]] = {}

    ver = client.get_json("/version")
    if not isinstance(ver, dict):
        records.append(LogRecord(ts, "WARNING", "docker", "docker.engine",
                                 f"event=docker_unavailable project={project} detail=docker socket unreachable"))
        return records, states

    records.append(LogRecord(
        ts, "INFO", "docker", "docker.engine",
        f"event=inventory_snapshot project={project} engine={ver.get('Version', '?')} "
        f"api={ver.get('ApiVersion', '?')} os={ver.get('Os', '?')}/{ver.get('Arch', '?')}",
    ))

    flt = urllib.parse.quote(json.dumps({"label": [f"com.docker.compose.project={project}"]}))
    containers = client.get_json(f"/containers/json?all=1&filters={flt}") or []
    for row in containers:
        if not isinstance(row, dict):
            continue
        names = row.get("Names") or []
        name = (names[0].lstrip("/") if names else row.get("Id", "?")[:12])
        image = row.get("Image", "?")
        state = row.get("State", "?")
        status = row.get("Status", "?")
        health = "healthy" if "(healthy)" in status else ("unhealthy" if "(unhealthy)" in status else "n/a")
        states[name] = (state, health)
        lvl = "ERROR" if health == "unhealthy" or state in {"exited", "dead"} else "INFO"
        records.append(LogRecord(
            ts, lvl, "docker", "docker.compose",
            f'container={name} image={image} state={state} health={health} status="{status}"',
        ))

    net_flt = urllib.parse.quote(json.dumps({"name": ["audit-net"]}))
    nets = client.get_json(f"/networks?filters={net_flt}") or []
    if nets and isinstance(nets[0], dict):
        n0 = nets[0]
        records.append(LogRecord(ts, "INFO", "docker", "docker.network",
                                 f"network={n0.get('Name', '?')} driver={n0.get('Driver', '?')} scope={n0.get('Scope', '?')}"))

    vol_data = client.get_json(f"/volumes?filters={flt}") or {}
    vols = sorted(v.get("Name", "?") for v in (vol_data.get("Volumes") or []) if isinstance(v, dict))
    records.append(LogRecord(ts, "INFO", "docker", "docker.volumes", f"named_volumes={vols or ['none']}"))
    return records, states


def collect_docker_stats_unix(client: DockerUnixClient, project: str) -> list[LogRecord]:
    """Collect one-shot CPU, memory, PID, and network stats for running project containers via Unix socket."""
    ts = format_utc_ts()
    flt = urllib.parse.quote(json.dumps({"label": [f"com.docker.compose.project={project}"], "status": ["running"]}))
    containers = client.get_json(f"/containers/json?filters={flt}") or []
    records: list[LogRecord] = []
    for row in containers:
        if not isinstance(row, dict):
            continue
        names = row.get("Names") or []
        name = names[0].lstrip("/") if names else row.get("Id", "?")[:12]
        raw = client.get_json(f"/containers/{urllib.parse.quote(name, safe='')}/stats?stream=0", timeout=6.0)
        if isinstance(raw, dict):
            records.append(LogRecord(ts, "INFO", "docker", "docker.stats", format_docker_api_stats(name, raw)))
    return records


def collect_docker_inventory(project: str) -> tuple[list[LogRecord], dict[str, tuple[str, str]]]:
    """Gather Docker Engine metadata, network/volumes, and Compose container inventory via CLI."""
    ts = format_utc_ts()
    records: list[LogRecord] = []
    states: dict[str, tuple[str, str]] = {}

    ver_res = _run_cmd(["docker", "version", "--format", "engine={{.Server.Version}} api={{.Server.APIVersion}} os={{.Server.Os}}/{{.Server.Arch}}"])
    if ver_res and ver_res.returncode == 0 and ver_res.stdout.strip():
        records.append(LogRecord(ts, "INFO", "docker", "docker.engine",
                                 f"event=inventory_snapshot project={project} {ver_res.stdout.strip()}"))
    else:
        records.append(LogRecord(ts, "WARNING", "docker", "docker.engine",
                                 f"event=docker_unavailable project={project} detail=docker daemon unreachable"))
        return records, states

    ps_res = _run_cmd([
        "docker", "ps", "-a",
        "--filter", f"label=com.docker.compose.project={project}",
        "--format", "{{json .}}",
    ])
    if ps_res and ps_res.returncode == 0:
        for line in ps_res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            name = row.get("Names", "?")
            image = row.get("Image", "?")
            state = row.get("State", "?")
            status = row.get("Status", "?")
            health = "healthy" if "(healthy)" in status else ("unhealthy" if "(unhealthy)" in status else "n/a")
            states[name] = (state, health)
            lvl = "ERROR" if health == "unhealthy" or state in {"exited", "dead"} else "INFO"
            records.append(LogRecord(
                ts, lvl, "docker", "docker.compose",
                f'container={name} image={image} state={state} health={health} status="{status}"',
            ))

    net_res = _run_cmd(["docker", "network", "ls", "--filter", "name=audit-net", "--format", "{{.Name}} driver={{.Driver}} scope={{.Scope}}"])
    if net_res and net_res.returncode == 0 and net_res.stdout.strip():
        records.append(LogRecord(ts, "INFO", "docker", "docker.network", f"network={net_res.stdout.strip().splitlines()[0]}"))

    vol_res = _run_cmd(["docker", "volume", "ls", "--filter", f"label=com.docker.compose.project={project}", "--format", "{{.Name}}"])
    if vol_res and vol_res.returncode == 0:
        vols = [v.strip() for v in vol_res.stdout.splitlines() if v.strip()]
        records.append(LogRecord(ts, "INFO", "docker", "docker.volumes", f"named_volumes={vols or ['none']}"))

    return records, states


def collect_docker_stats(project: str) -> list[LogRecord]:
    """Gather concise per-container CPU / memory / PID resource metrics via CLI."""
    ts = format_utc_ts()
    ps_res = _run_cmd(["docker", "ps", "--filter", f"label=com.docker.compose.project={project}", "--format", "{{.Names}}"])
    if not ps_res or ps_res.returncode != 0:
        return []
    names = [n.strip() for n in ps_res.stdout.splitlines() if n.strip()]
    if not names:
        return []
    st_res = _run_cmd(["docker", "stats", "--no-stream", "--format", "{{json .}}", *names], timeout=8.0)
    if not st_res or st_res.returncode != 0:
        return []
    records: list[LogRecord] = []
    for line in st_res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        records.append(LogRecord(
            ts, "INFO", "docker", "docker.stats",
            f"container={row.get('Name', '?')} cpu={row.get('CPUPerc', '?')} "
            f"mem={row.get('MemUsage', '?')} ({row.get('MemPerc', '?')}) "
            f"pids={row.get('PIDs', '?')} net_io={row.get('NetIO', '?')}",
        ))
    return records


def collect_service_telemetry(
    project: str,
    *,
    agent_url: str = "http://127.0.0.1:8000",
    erp_url: str = "http://127.0.0.1:8001",
    streamlit_url: str = "http://127.0.0.1:8501",
    qdrant_url: str = "http://127.0.0.1:6333",
    redis_probe: Callable[[], dict[str, Any] | None] | None = None,
    postgres_probe: Callable[[], dict[str, Any] | None] | None = None,
    agent_probe: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, list[LogRecord]]:
    """Collect concise, read-only operational health snapshots for all 6 services + system."""
    ts = format_utc_ts()
    out: dict[str, list[LogRecord]] = {cat: [] for cat in CATEGORIES}
    summary_health: dict[str, str] = {}

    # 1. Agent
    agent_data: dict[str, Any] | None = None
    agent_ok = False
    if agent_probe is not None:
        try:
            agent_data = agent_probe()
            agent_ok = bool(agent_data and agent_data.get("status") == "ok")
        except Exception:  # noqa: BLE001
            agent_ok = False
    else:
        code, body = _http_get(f"{agent_url}/health")
        if code == 200:
            agent_ok = True
            try:
                agent_data = json.loads(body)
            except ValueError:
                agent_data = None
    if agent_ok:
        deps = (agent_data or {}).get("dependencies") or {}
        dep_str = " ".join(f"{k}={'ok' if v else 'down'}" for k, v in deps.items())
        out["agent"].append(LogRecord(
            ts, "INFO", "agent", "agent.telemetry",
            f"health=ok monitor_alive={(agent_data or {}).get('monitor_alive')} {dep_str}".strip(),
        ))
        summary_health["agent"] = "ok"
    else:
        out["agent"].append(LogRecord(ts, "WARNING", "agent", "agent.telemetry", "health=degraded"))
        summary_health["agent"] = "degraded"

    # 2. Mock-ERP
    code, body = _http_get(f"{erp_url}/health")
    if code == 200:
        out["mock-erp"].append(LogRecord(ts, "INFO", "mock-erp", "mock_erp.telemetry", "health=ok postgres=ok"))
        summary_health["mock-erp"] = "ok"
    else:
        out["mock-erp"].append(LogRecord(
            ts, "WARNING", "mock-erp", "mock_erp.telemetry",
            f"health=degraded http_status={code} detail={redact_secrets(body[:120])}",
        ))
        summary_health["mock-erp"] = "degraded"

    # 3. Streamlit UI
    code, body = _http_get(f"{streamlit_url}/_stcore/health")
    if code == 200:
        out["streamlit"].append(LogRecord(ts, "INFO", "streamlit", "streamlit.telemetry",
                                          f"health=ok endpoint={streamlit_url}/_stcore/health"))
        summary_health["streamlit"] = "ok"
    else:
        out["streamlit"].append(LogRecord(
            ts, "WARNING", "streamlit", "streamlit.telemetry",
            f"health=degraded http_status={code} detail={redact_secrets(body[:120])}",
        ))
        summary_health["streamlit"] = "degraded"

    # 4. Qdrant
    r_code, _ = _http_get(f"{qdrant_url}/readyz")
    c_code, c_body = _http_get(f"{qdrant_url}/collections")
    if r_code == 200:
        col_names: list[str] = []
        if c_code == 200:
            try:
                cols = (json.loads(c_body).get("result") or {}).get("collections") or []
                col_names = [c.get("name", "?") for c in cols if isinstance(c, dict)]
            except ValueError:
                pass
        points_detail = ""
        if col_names:
            ic, ib = _http_get(f"{qdrant_url}/collections/{col_names[0]}")
            if ic == 200:
                try:
                    res = json.loads(ib).get("result") or {}
                    points_detail = f" collection={col_names[0]} status={res.get('status', '?')} points={res.get('points_count', '?')} segments={res.get('segments_count', '?')}"
                except ValueError:
                    pass
        out["qdrant"].append(LogRecord(
            ts, "INFO", "qdrant", "qdrant.telemetry",
            f"health=ok readyz=200 collections={len(col_names)}{points_detail}",
        ))
        summary_health["qdrant"] = "ok"
    else:
        out["qdrant"].append(LogRecord(ts, "WARNING", "qdrant", "qdrant.telemetry",
                                       f"health=degraded readyz_status={r_code}"))
        summary_health["qdrant"] = "degraded"

    # 5. Redis (direct in-process client inside agent, or docker exec on host)
    rd_info: dict[str, Any] | None = None
    if redis_probe is not None:
        try:
            rd_info = redis_probe()
        except Exception:  # noqa: BLE001
            rd_info = None
    else:
        rd_res = _run_cmd(["docker", "exec", "redis", "redis-cli", "INFO"], timeout=4.0)
        if rd_res and rd_res.returncode == 0 and rd_res.stdout:
            rd_info = {}
            for line in rd_res.stdout.splitlines():
                if ":" in line and not line.startswith("#"):
                    k, v = line.split(":", 1)
                    rd_info[k.strip()] = v.strip()

    if rd_info:
        db0 = rd_info.get("db0")
        if isinstance(db0, dict):
            keys_n = str(db0.get("keys", 0))
        else:
            km = re.search(r"keys=(\d+)", str(db0 or ""))
            keys_n = km.group(1) if km else "0"
        out["redis"].append(LogRecord(
            ts, "INFO", "redis", "redis.telemetry",
            f"health=ok clients={rd_info.get('connected_clients', '?')} "
            f"mem_used={rd_info.get('used_memory_human', '?')} "
            f"maxmemory={rd_info.get('maxmemory_human', '?')} "
            f"policy={rd_info.get('maxmemory_policy', '?')} "
            f"keys={keys_n} hits={rd_info.get('keyspace_hits', '0')} "
            f"misses={rd_info.get('keyspace_misses', '0')} "
            f"uptime_s={rd_info.get('uptime_in_seconds', '?')}",
        ))
        summary_health["redis"] = "ok"
    else:
        out["redis"].append(LogRecord(ts, "WARNING", "redis", "redis.telemetry",
                                      "health=unreachable detail=redis telemetry failed"))
        summary_health["redis"] = "unreachable"

    # 6. PostgreSQL (direct in-process pool inside agent, or docker exec on host)
    pg_info: dict[str, Any] | None = None
    if postgres_probe is not None:
        try:
            pg_info = postgres_probe()
        except Exception:  # noqa: BLE001
            pg_info = None
    else:
        pg_sql = (
            "SELECT current_database(), "
            "pg_size_pretty(pg_database_size(current_database())), "
            "(SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()), "
            "(SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state = 'active'), "
            "(SELECT count(*) FROM audit.invoice_audit), "
            "(SELECT count(*) FROM audit.reports), "
            "(SELECT count(*) FROM audit.human_feedback);"
        )
        pg_res = _run_cmd(
            ["docker", "exec", "postgres", "sh", "-c", f'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAF "|" -c "{pg_sql}"'],
            timeout=5.0,
        )
        if pg_res and pg_res.returncode == 0 and pg_res.stdout.strip():
            parts = [p.strip() for p in pg_res.stdout.strip().splitlines()[-1].split("|")]
            if len(parts) == 7:
                pg_info = {
                    "db": parts[0], "size": parts[1], "total_conns": parts[2], "active_conns": parts[3],
                    "invoices": parts[4], "reports": parts[5], "feedback": parts[6],
                }
            else:
                pg_info = {}

    if pg_info is not None:
        if "db" in pg_info:
            out["postgres"].append(LogRecord(
                ts, "INFO", "postgres", "postgres.telemetry",
                f"health=ok db={pg_info['db']} size={pg_info['size']} "
                f"conns={pg_info['active_conns']}/{pg_info['total_conns']} "
                f"audit_invoices={pg_info['invoices']} audit_reports={pg_info['reports']} "
                f"audit_feedback={pg_info['feedback']}",
            ))
        else:
            out["postgres"].append(LogRecord(ts, "INFO", "postgres", "postgres.telemetry", "health=ok"))
        summary_health["postgres"] = "ok"
    else:
        out["postgres"].append(LogRecord(ts, "WARNING", "postgres", "postgres.telemetry",
                                         "health=unreachable detail=postgres telemetry failed"))
        summary_health["postgres"] = "unreachable"

    # 7. Overall system summary
    ok_count = sum(1 for v in summary_health.values() if v == "ok")
    total = len(summary_health)
    status_pairs = " ".join(f"{k}={v}" for k, v in summary_health.items())
    sys_lvl = "INFO" if ok_count == total else "WARNING"
    out["system"].append(LogRecord(
        ts, sys_lvl, "system", "system.health",
        f"event=health_summary project={project} healthy={ok_count}/{total} {status_pairs}",
    ))
    return out


# ---------------------------------------------------------------------------
# Main Collector Orchestrator (works both inside agent container AND on host)
# ---------------------------------------------------------------------------
class LogCollector:
    """Orchestrates snapshot and real-time log collection across all 8 categories."""

    def __init__(
        self,
        *,
        logs_dir: Path = DEFAULT_LOGS_DIR,
        project: str = DEFAULT_PROJECT,
        tail: str = "200",
        since: str | None = None,
        metrics_interval: float = 60.0,
        max_file_mb: float = 25.0,
        max_files: int = 30,
        docker_socket: str = DEFAULT_DOCKER_SOCKET,
        prefer_unix_socket: bool = False,
        agent_url: str = "http://127.0.0.1:8000",
        erp_url: str = "http://127.0.0.1:8001",
        streamlit_url: str = "http://127.0.0.1:8501",
        qdrant_url: str = "http://127.0.0.1:6333",
        redis_probe: Callable[[], dict[str, Any] | None] | None = None,
        postgres_probe: Callable[[], dict[str, Any] | None] | None = None,
        agent_probe: Callable[[], dict[str, Any] | None] | None = None,
    ) -> None:
        """Configure paths, Docker transport options, service endpoints, and optional probes."""
        self.logs_dir = Path(logs_dir)
        self.project = project
        self.tail = tail
        self.since = since
        self.metrics_interval = max(0.0, metrics_interval)
        self.max_bytes = int(max(0.0, max_file_mb) * 1024 * 1024)
        self.max_files = max_files
        self.docker_socket = docker_socket
        self.prefer_unix_socket = prefer_unix_socket
        self.agent_url = agent_url
        self.erp_url = erp_url
        self.streamlit_url = streamlit_url
        self.qdrant_url = qdrant_url
        self.redis_probe = redis_probe
        self.postgres_probe = postgres_probe
        self.agent_probe = agent_probe

        self.stop_event = threading.Event()
        self._procs_lock = threading.Lock()
        self._procs: list[subprocess.Popen[str]] = []
        self._writers: dict[str, CategoryLogWriter] = {}
        self._threads: list[threading.Thread] = []
        self._unix_client = DockerUnixClient(docker_socket)
        self._use_unix: bool = False
        self._closed = False
        self._in_process_root_handler: Any = None
        self._in_process_guardrails_handler: Any = None

    def _init_writers(self) -> None:
        """Initialize one ``CategoryLogWriter`` per category sharing the session timestamp."""
        session_dt = utc_now()
        self._writers = {
            cat: CategoryLogWriter(
                self.logs_dir,
                cat,
                max_bytes=self.max_bytes,
                max_files=self.max_files,
                session_dt=session_dt,
            )
            for cat in CATEGORIES
        }

    def _close_writers(self, reason: str) -> None:
        """Idempotently flush and close all open category log writers."""
        if self._closed:
            return
        self._closed = True
        for writer in self._writers.values():
            writer.close(reason=reason)

    def _register_proc(self, proc: subprocess.Popen[str]) -> None:
        """Track an active CLI subprocess so ``stop()`` can terminate it cleanly."""
        with self._procs_lock:
            self._procs.append(proc)

    def _unregister_proc(self, proc: subprocess.Popen[str]) -> None:
        """Remove a finished CLI subprocess from the tracked process list."""
        with self._procs_lock:
            if proc in self._procs:
                self._procs.remove(proc)

    def stop(self) -> None:
        """Signal all streaming threads and close active Docker streams cleanly."""
        self.stop_event.set()
        if self._in_process_root_handler is not None:
            try:
                import logging as _logging

                _logging.getLogger().removeHandler(self._in_process_root_handler)
            except Exception:
                pass
            self._in_process_root_handler = None
        if self._in_process_guardrails_handler is not None:
            try:
                import logging as _logging

                _logging.getLogger("guardrails").removeHandler(self._in_process_guardrails_handler)
            except Exception:
                pass
            self._in_process_guardrails_handler = None
        self._unix_client.close_all()
        with self._procs_lock:
            procs = list(self._procs)
        for proc in procs:
            try:
                proc.terminate()
            except OSError:
                pass
        for t in list(self._threads):
            if t is not threading.current_thread():
                t.join(timeout=2.0)
        if self._writers and not self._closed:
            self._emit(
                "system",
                LogRecord(format_utc_ts(), "INFO", "system", "collector.lifecycle",
                          "event=collector_stopped status=clean"),
                mirror_to_system=False,
            )
            self._close_writers(reason="shutdown")

    def _attach_in_process_agent_handler(self) -> None:
        """Forward all in-process ``agent`` logger records to ``logs/agent/`` (with sub-plane fan-out).

        Used only in ``telemetry_only`` mode when ``/var/run/docker.sock`` is unavailable so
        application, MCP, A2A, and guardrail logs are still persisted in real time.
        """
        import logging as _logging

        collector = self

        class _InProcessAgentBridge(_logging.Handler):
            """Logging handler bridging root Python log records to ``logs/agent/`` and sub-planes."""

            def emit(self, record: _logging.LogRecord) -> None:
                """Normalize, redact, and forward one in-process log record."""
                if collector._closed or collector.stop_event.is_set():
                    return
                try:
                    raw_msg = record.getMessage()
                    if record.exc_info:
                        formatter = _logging.Formatter()
                        tb = formatter.formatException(record.exc_info)
                        raw_msg = f"{raw_msg} | {tb.splitlines()[-1] if tb else ''}"
                    msg = redact_secrets(raw_msg.strip())
                    if not msg or _is_health_noise(msg):
                        return
                    # Append active correlation context if not already present in the message
                    try:
                        from config.logging_utils import append_correlation_context

                        msg = append_correlation_context(msg)
                    except Exception:
                        pass
                    collector._emit(
                        "agent",
                        LogRecord(
                            timestamp=format_utc_ts(),
                            level=_normalize_level(record.levelname),
                            service="agent",
                            component=record.name or "app",
                            message=msg,
                        ),
                        mirror_to_system=True,
                    )
                except Exception:
                    pass

        handler = _InProcessAgentBridge()
        handler.setLevel(_logging.INFO)
        _logging.getLogger().addHandler(handler)
        self._in_process_root_handler = handler

    def _attach_in_process_guardrails_handler(self) -> None:
        """Forward in-process ``guardrails.*`` records directly to ``logs/guardrails/``."""
        import logging as _logging

        collector = self

        class _GuardrailsAuditBridge(_logging.Handler):
            """Logging handler bridging ``guardrails.*`` records to the guardrails writer."""

            def emit(self, record: _logging.LogRecord) -> None:
                """Redact and forward one in-process guardrail log record."""
                if collector._closed or collector.stop_event.is_set():
                    return
                try:
                    msg = redact_secrets(record.getMessage())
                    collector._emit(
                        "guardrails",
                        LogRecord(
                            timestamp=format_utc_ts(),
                            level=_normalize_level(record.levelname),
                            service="guardrails",
                            component=record.name,
                            message=msg,
                        ),
                        mirror_to_system=True,
                    )
                except Exception:
                    pass

        handler = _GuardrailsAuditBridge()
        handler.setLevel(_logging.INFO)
        _logging.getLogger("guardrails").addHandler(handler)
        self._in_process_guardrails_handler = handler

    def _is_mcp_record(self, record: LogRecord) -> bool:
        """Return True if an agent log record belongs to the FastMCP tool plane."""
        comp = record.component.lower()
        return comp.startswith("mcp.") or "event=mcp_" in record.message

    def _is_a2a_record(self, record: LogRecord) -> bool:
        """Return True if an agent log record belongs to the A2A protocol gateway."""
        comp = record.component.lower()
        return comp.startswith("a2a.") or "event=a2a_" in record.message

    def _is_guardrails_record(self, record: LogRecord) -> bool:
        """Return True if an agent log record belongs to RAI guardrails auditing."""
        comp = record.component.lower()
        return comp.startswith("guardrails") or "event=guardrail_" in record.message

    def _emit(self, category: str, record: LogRecord, *, mirror_to_system: bool = True) -> None:
        """Write ``record`` to its category writer, fan out sub-planes, and optionally mirror to system."""
        writer = self._writers.get(category)
        if writer is not None:
            writer.write(record)
        if category == "agent" and self._is_mcp_record(record):
            mcp_writer = self._writers.get("mcp")
            if mcp_writer is not None:
                mcp_writer.write(
                    LogRecord(
                        timestamp=record.timestamp,
                        level=record.level,
                        service="mcp",
                        component=record.component,
                        message=record.message,
                    )
                )
        if category == "agent" and self._is_a2a_record(record):
            a2a_writer = self._writers.get("a2a")
            if a2a_writer is not None:
                a2a_writer.write(
                    LogRecord(
                        timestamp=record.timestamp,
                        level=record.level,
                        service="a2a",
                        component=record.component,
                        message=record.message,
                    )
                )
        if category == "agent" and self._is_guardrails_record(record):
            gr_writer = self._writers.get("guardrails")
            if gr_writer is not None:
                gr_writer.write(
                    LogRecord(
                        timestamp=record.timestamp,
                        level=record.level,
                        service="guardrails",
                        component=record.component,
                        message=record.message,
                    )
                )
        if mirror_to_system and category != "system":
            sys_writer = self._writers.get("system")
            if sys_writer is not None:
                sys_writer.write(record)

    def _select_transport(self) -> str:
        """Choose Docker Unix socket API (inside container) or CLI subprocess (host)."""
        if self.prefer_unix_socket and self._unix_client.available():
            self._use_unix = True
            return "docker_unix_socket"
        if shutil.which("docker") and docker_available():
            self._use_unix = False
            return "docker_cli"
        if self._unix_client.available():
            self._use_unix = True
            return "docker_unix_socket"
        self._use_unix = False
        return "telemetry_only"

    # ------------------------------------------------------------------ snapshot (--once)
    def run_once(self) -> dict[str, Path]:
        """Collect an immediate log snapshot across all categories and exit."""
        self._init_writers()
        all_system_records: list[LogRecord] = []
        try:
            all_system_records.append(LogRecord(
                format_utc_ts(), "INFO", "system", "collector.lifecycle",
                f"event=snapshot_start project={self.project} tail={self.tail} categories={len(CATEGORIES)}",
            ))

            inv_records, _ = collect_docker_inventory(self.project)
            for rec in inv_records:
                self._writers["docker"].write(rec)
                if rec.component in {"docker.engine", "docker.compose"}:
                    all_system_records.append(rec)

            for rec in collect_docker_stats(self.project):
                self._writers["docker"].write(rec)

            for container, category in SERVICE_TO_CATEGORY.items():
                cmd = ["docker", "logs", "--timestamps", "--tail", str(self.tail)]
                if self.since:
                    cmd.extend(["--since", self.since])
                cmd.append(container)
                res = _run_cmd(cmd, timeout=15.0)
                if res is None or res.returncode != 0:
                    err_txt = (res.stderr.strip() if res and res.stderr else "container unavailable")
                    warn = LogRecord(
                        format_utc_ts(), "WARNING", category, "collector.docker",
                        f"event=logs_unavailable container={container} detail={redact_secrets(err_txt[:160])}",
                    )
                    self._writers[category].write(warn)
                    all_system_records.append(warn)
                    continue
                combined = "\n".join(filter(None, (res.stdout, res.stderr)))
                cat_records: list[LogRecord] = []
                for raw in combined.splitlines():
                    rec = normalize_service_line(category, raw)
                    if rec is not None:
                        cat_records.append(rec)
                cat_records.sort(key=lambda r: r.timestamp)
                for rec in cat_records:
                    self._writers[category].write(rec)
                    if category == "agent" and self._is_mcp_record(rec) and "mcp" in self._writers:
                        self._writers["mcp"].write(
                            LogRecord(rec.timestamp, rec.level, "mcp", rec.component, rec.message)
                        )
                    if category == "agent" and self._is_a2a_record(rec) and "a2a" in self._writers:
                        self._writers["a2a"].write(
                            LogRecord(rec.timestamp, rec.level, "a2a", rec.component, rec.message)
                        )
                    if category == "agent" and self._is_guardrails_record(rec) and "guardrails" in self._writers:
                        self._writers["guardrails"].write(
                            LogRecord(rec.timestamp, rec.level, "guardrails", rec.component, rec.message)
                        )
                    all_system_records.append(rec)

            telemetry = collect_service_telemetry(
                self.project,
                agent_url=self.agent_url,
                erp_url=self.erp_url,
                streamlit_url=self.streamlit_url,
                qdrant_url=self.qdrant_url,
                redis_probe=self.redis_probe,
                postgres_probe=self.postgres_probe,
                agent_probe=self.agent_probe,
            )
            for cat, recs in telemetry.items():
                for rec in recs:
                    if cat == "system":
                        all_system_records.append(rec)
                    else:
                        self._writers[cat].write(rec)
                        all_system_records.append(rec)

            all_system_records.sort(key=lambda r: r.timestamp)
            for rec in all_system_records:
                self._writers["system"].write(rec)

            return {cat: w.current_path for cat, w in self._writers.items()}
        finally:
            self._close_writers(reason="snapshot_complete")

    # ------------------------------------------------------------------ real-time streaming
    def _stream_container_unix(self, container: str, category: str) -> None:
        """Stream one container in real time via Docker Engine Unix-socket API."""
        first_attach = True
        ever_connected = False
        while not self.stop_event.is_set():
            tail_val = str(self.tail) if first_attach else "0"
            qs = f"follow=1&stdout=1&stderr=1&timestamps=1&tail={urllib.parse.quote(tail_val)}"
            path = f"/containers/{urllib.parse.quote(container, safe='')}/logs?{qs}"
            opened = self._unix_client.open_stream(path)
            if opened is None:
                if ever_connected and not self.stop_event.is_set():
                    self._emit(
                        category,
                        LogRecord(format_utc_ts(), "WARNING", category, "collector.stream",
                                  f"event=stream_waiting container={container} retry_in_s=3"),
                    )
                self.stop_event.wait(3.0)
                continue

            conn, resp = opened
            ever_connected = True
            first_attach = False
            got_line = False
            try:
                for raw_line in decode_docker_multiplexed_stream(resp):
                    if self.stop_event.is_set():
                        break
                    got_line = True
                    rec = normalize_service_line(category, raw_line)
                    if rec is not None:
                        self._emit(category, rec, mirror_to_system=True)
            except (OSError, http.client.HTTPException):
                pass
            finally:
                self._unix_client.close_conn(conn)

            if not self.stop_event.is_set():
                if got_line:
                    self._emit(
                        category,
                        LogRecord(format_utc_ts(), "WARNING", category, "collector.stream",
                                  f"event=stream_disconnected container={container} retry_in_s=3"),
                    )
                self.stop_event.wait(3.0)

    def _stream_container_cli(self, container: str, category: str) -> None:
        """Stream one container in real time via ``docker logs --follow``."""
        first_attach = True
        while not self.stop_event.is_set():
            cmd = ["docker", "logs", "--follow", "--timestamps"]
            if first_attach:
                cmd.extend(["--tail", str(self.tail)])
                if self.since:
                    cmd.extend(["--since", self.since])
            else:
                cmd.extend(["--tail", "0"])
            cmd.append(container)

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            except OSError as exc:
                self._emit(
                    category,
                    LogRecord(format_utc_ts(), "WARNING", category, "collector.stream",
                              f"event=stream_spawn_failed container={container} error={exc}"),
                )
                self.stop_event.wait(5.0)
                continue

            self._register_proc(proc)
            first_attach = False
            try:
                assert proc.stdout is not None
                for raw_line in iter(proc.stdout.readline, ""):
                    if self.stop_event.is_set():
                        break
                    rec = normalize_service_line(category, raw_line)
                    if rec is not None:
                        self._emit(category, rec, mirror_to_system=True)
            finally:
                try:
                    proc.wait(timeout=2.0)
                except subprocess.SubprocessError:
                    proc.kill()
                self._unregister_proc(proc)

            if not self.stop_event.is_set():
                self._emit(
                    category,
                    LogRecord(format_utc_ts(), "WARNING", category, "collector.stream",
                              f"event=stream_disconnected container={container} retry_in_s=5"),
                )
                self.stop_event.wait(5.0)

    def _stream_docker_events_unix(self) -> None:
        """Stream Docker Engine lifecycle events in real time over Unix socket."""
        flt = urllib.parse.quote(json.dumps({"label": [f"com.docker.compose.project={self.project}"]}))
        path = f"/events?filters={flt}"
        while not self.stop_event.is_set():
            opened = self._unix_client.open_stream(path)
            if opened is None:
                self.stop_event.wait(5.0)
                continue
            conn, resp = opened
            try:
                while not self.stop_event.is_set():
                    raw = resp.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        ev = json.loads(text)
                    except ValueError:
                        continue
                    rec, mirror = normalize_docker_event(ev)
                    if rec is not None:
                        self._emit("docker", rec, mirror_to_system=mirror)
            except (OSError, http.client.HTTPException):
                pass
            finally:
                self._unix_client.close_conn(conn)
            if not self.stop_event.is_set():
                self.stop_event.wait(5.0)

    def _stream_docker_events_cli(self) -> None:
        """Stream Docker Engine lifecycle events in real time via ``docker events`` CLI."""
        while not self.stop_event.is_set():
            cmd = [
                "docker", "events",
                "--filter", f"label=com.docker.compose.project={self.project}",
                "--format", "{{json .}}",
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            except OSError as exc:
                self._emit(
                    "docker",
                    LogRecord(format_utc_ts(), "WARNING", "docker", "docker.events",
                              f"event=events_stream_failed error={exc}"),
                )
                self.stop_event.wait(5.0)
                continue

            self._register_proc(proc)
            try:
                assert proc.stdout is not None
                for raw_line in iter(proc.stdout.readline, ""):
                    if self.stop_event.is_set():
                        break
                    text = raw_line.strip()
                    if not text:
                        continue
                    try:
                        ev = json.loads(text)
                    except ValueError:
                        continue
                    rec, mirror = normalize_docker_event(ev)
                    if rec is not None:
                        self._emit("docker", rec, mirror_to_system=mirror)
            finally:
                try:
                    proc.wait(timeout=2.0)
                except subprocess.SubprocessError:
                    proc.kill()
                self._unregister_proc(proc)

            if not self.stop_event.is_set():
                self.stop_event.wait(5.0)

    def _emit_telemetry_tick(self, *, include_inventory: bool) -> None:
        """Emit one round of Docker stats/inventory and read-only service health telemetry."""
        if self._use_unix:
            if include_inventory:
                inv_records, _ = collect_docker_inventory_unix(self._unix_client, self.project)
                for rec in inv_records:
                    self._emit("docker", rec, mirror_to_system=(rec.component == "docker.engine"))
            for rec in collect_docker_stats_unix(self._unix_client, self.project):
                self._emit("docker", rec, mirror_to_system=False)
        elif shutil.which("docker"):
            if include_inventory:
                inv_records, _ = collect_docker_inventory(self.project)
                for rec in inv_records:
                    self._emit("docker", rec, mirror_to_system=(rec.component == "docker.engine"))
            for rec in collect_docker_stats(self.project):
                self._emit("docker", rec, mirror_to_system=False)

        telemetry = collect_service_telemetry(
            self.project,
            agent_url=self.agent_url,
            erp_url=self.erp_url,
            streamlit_url=self.streamlit_url,
            qdrant_url=self.qdrant_url,
            redis_probe=self.redis_probe,
            postgres_probe=self.postgres_probe,
            agent_probe=self.agent_probe,
        )
        for cat, recs in telemetry.items():
            for rec in recs:
                self._emit(cat, rec, mirror_to_system=(cat != "system" and rec.level != "INFO"))

    def _telemetry_loop(self) -> None:
        """Periodically emit Docker and service telemetry ticks until ``stop_event`` is set."""
        # Short initial delay in container mode so streamlit-ui finishes starting too
        if self.prefer_unix_socket:
            if self.stop_event.wait(2.0):
                return
        self._emit_telemetry_tick(include_inventory=True)
        if self.metrics_interval <= 0:
            return
        while not self.stop_event.wait(self.metrics_interval):
            self._emit_telemetry_tick(include_inventory=False)

    def start_background(self) -> dict[str, Path]:
        """Start all real-time streaming and telemetry threads non-blockingly."""
        self._init_writers()
        transport = self._select_transport()
        self._emit(
            "system",
            LogRecord(
                format_utc_ts(), "INFO", "system", "collector.lifecycle",
                f"event=collector_started mode=realtime transport={transport} project={self.project} "
                f"logs_dir={self.logs_dir} metrics_interval_s={self.metrics_interval:.0f}",
            ),
            mirror_to_system=False,
        )

        if transport == "telemetry_only":
            self._emit(
                "docker",
                LogRecord(
                    format_utc_ts(), "WARNING", "docker", "docker.engine",
                    f"event=socket_unavailable socket={self.docker_socket} "
                    "detail='set DOCKER_GID in .env to host docker group GID for live container log streaming'",
                ),
                mirror_to_system=True,
            )
            # In restricted / telemetry-only environments without docker.sock access,
            # bridge all in-process agent logs directly into logs/agent/ (which fans out
            # to logs/mcp/, logs/a2a/, logs/guardrails/, and logs/system/) so nothing is lost.
            self._attach_in_process_agent_handler()

        self._threads = [
            threading.Thread(target=self._telemetry_loop, name="log-telemetry-loop", daemon=True),
        ]
        if transport == "docker_unix_socket":
            self._threads.append(
                threading.Thread(target=self._stream_docker_events_unix, name="log-docker-events", daemon=True)
            )
            for container, category in SERVICE_TO_CATEGORY.items():
                self._threads.append(
                    threading.Thread(
                        target=self._stream_container_unix,
                        args=(container, category),
                        name=f"log-stream-{category}",
                        daemon=True,
                    )
                )
        elif transport == "docker_cli":
            self._threads.append(
                threading.Thread(target=self._stream_docker_events_cli, name="log-docker-events", daemon=True)
            )
            for container, category in SERVICE_TO_CATEGORY.items():
                self._threads.append(
                    threading.Thread(
                        target=self._stream_container_cli,
                        args=(container, category),
                        name=f"log-stream-{category}",
                        daemon=True,
                    )
                )

        for t in self._threads:
            t.start()
        return {cat: w.current_path for cat, w in self._writers.items()}

    def run_forever(self) -> None:
        """Stream all 8 categories in the foreground until stopped via SIGINT/SIGTERM."""
        self.start_background()
        try:
            while not self.stop_event.is_set():
                self.stop_event.wait(0.5)
        finally:
            self.stop()


# ---------------------------------------------------------------------------
# In-Agent Automatic Startup Helper (called by main.py lifespan)
# ---------------------------------------------------------------------------
def start_agent_log_collector(app: Any) -> LogCollector | None:
    """Start automatic real-time logging inside the ``agent`` container.

    Never raises: if ``LOG_COLLECTOR_ENABLED`` is false or ``LOGS_DIR`` is not
    writable, logs a warning and returns ``None`` so ``agent`` boots cleanly.
    """
    import logging as _logging

    from api.routes.health import check_dependencies
    from config.config import get_settings
    from integrations import cache, pool

    _log = _logging.getLogger("app.log_collector")
    settings = get_settings()
    if not settings.LOG_COLLECTOR_ENABLED:
        return None

    def _agent_probe() -> dict[str, Any]:
        deps = check_dependencies()
        monitor = getattr(app.state, "monitor", None)
        monitor_alive = monitor.is_alive() if monitor else None
        ok = all(deps.values()) and monitor_alive is not False
        return {"status": "ok" if ok else "degraded", "dependencies": deps, "monitor_alive": monitor_alive}

    def _redis_probe() -> dict[str, Any] | None:
        try:
            return dict(cache._client().info())
        except Exception:  # noqa: BLE001
            return None

    def _postgres_probe() -> dict[str, Any] | None:
        try:
            with pool.get_agent_pool().connection(timeout=3) as conn:
                row = conn.execute(
                    "SELECT current_database() AS db, "
                    "pg_size_pretty(pg_database_size(current_database())) AS size, "
                    "(SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()) AS total_conns, "
                    "(SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state = 'active') AS active_conns, "
                    "(SELECT count(*) FROM audit.invoice_audit) AS invoices, "
                    "(SELECT count(*) FROM audit.reports) AS reports, "
                    "(SELECT count(*) FROM audit.human_feedback) AS feedback"
                ).fetchone()
            return dict(row) if row else None
        except Exception:  # noqa: BLE001
            return None

    try:
        collector = LogCollector(
            logs_dir=settings.LOGS_DIR,
            project=settings.LOG_COLLECTOR_PROJECT,
            tail=settings.LOG_COLLECTOR_TAIL,
            metrics_interval=settings.LOG_METRICS_INTERVAL_SECONDS,
            max_file_mb=settings.LOG_MAX_FILE_MB,
            max_files=settings.LOG_MAX_FILES,
            docker_socket=settings.DOCKER_SOCKET_PATH,
            prefer_unix_socket=True,
            agent_url="http://127.0.0.1:8000",
            erp_url=settings.ERP_BASE_URL,
            streamlit_url=settings.STREAMLIT_URL,
            qdrant_url=settings.QDRANT_URL,
            redis_probe=_redis_probe,
            postgres_probe=_postgres_probe,
            agent_probe=_agent_probe,
        )
        paths = collector.start_background()
        _log.info("event=log_collector_started logs_dir=%s categories=%d sample=%s",
                  settings.LOGS_DIR, len(paths), paths["system"].name)
        return collector
    except Exception as exc:  # noqa: BLE001 - logging helper must NEVER crash agent
        _log.warning("event=log_collector_disabled reason=%s", exc)
        return None
