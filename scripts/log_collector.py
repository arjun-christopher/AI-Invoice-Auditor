#!/usr/bin/env python3
"""Host CLI wrapper for the AI Invoice Auditor real-time log collector.

Real-time logging starts **automatically** whenever the stack is launched via
``docker compose up -d`` (managed inside the ``agent`` service writing to the
bind-mounted ``./logs/<category>/<YYYY-MM-DD_HH-MM-SS>.log`` folders).

This optional host CLI remains available for:
    python3 scripts/log_collector.py --status   # Show latest log files per category
    python3 scripts/log_collector.py --once     # Capture an on-demand snapshot
    python3 scripts/log_collector.py            # Stream in foreground from host
    python3 scripts/log_collector.py --start    # Start detached host collector
    python3 scripts/log_collector.py --stop     # Stop detached host collector
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Re-export core symbols so existing imports/tests stay 100% compatible
from integrations.log_collector import (  # noqa: E402, F401
    CATEGORIES,
    CATEGORY_DESCRIPTIONS,
    DEFAULT_DOCKER_SOCKET,
    DEFAULT_LOGS_DIR,
    DEFAULT_PROJECT,
    PID_FILENAME,
    SERVICE_TO_CATEGORY,
    CategoryLogWriter,
    DockerUnixClient,
    LogCollector,
    LogRecord,
    _http_get,
    _run_cmd,
    collect_docker_inventory,
    collect_docker_stats,
    collect_service_telemetry,
    decode_docker_multiplexed_stream,
    docker_available,
    format_docker_api_stats,
    format_filename_dt,
    format_utc_ts,
    normalize_docker_event,
    normalize_service_line,
    redact_secrets,
    split_docker_timestamp,
    strip_ansi,
    utc_now,
)


def _pid_file(logs_dir: Path) -> Path:
    """Return the path to the host daemon PID file inside ``logs_dir``."""
    return logs_dir / PID_FILENAME


def _pid_alive(pid: int) -> bool:
    """Return True if a process with the given positive PID currently exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid(logs_dir: Path) -> int | None:
    """Read the daemon PID file, removing it and returning None if the process is gone."""
    pf = _pid_file(logs_dir)
    if not pf.is_file():
        return None
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None
    if not _pid_alive(pid):
        try:
            pf.unlink()
        except OSError:
            pass
        return None
    return pid


def start_daemon(args: argparse.Namespace) -> int:
    """Launch this script as a detached background process and record its PID.

    Returns 0 immediately without spawning a duplicate if a live daemon PID already exists.
    """
    logs_dir = Path(args.logs_dir).resolve()
    logs_dir.mkdir(parents=True, exist_ok=True)
    existing = _read_pid(logs_dir)
    if existing is not None:
        print(f"Host log collector is already running (PID {existing}).")
        return 0

    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--logs-dir", str(logs_dir),
        "--project", args.project,
        "--tail", str(args.tail),
        "--metrics-interval", str(args.metrics_interval),
        "--max-file-mb", str(args.max_file_mb),
        "--max-files", str(args.max_files),
    ]
    if args.since:
        cmd.extend(["--since", args.since])

    # Detach stdio and create an independent session/process group so the collector survives shell exit.
    popen_kw: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        popen_kw["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kw)
    _pid_file(logs_dir).write_text(f"{proc.pid}\n", encoding="utf-8")
    print(f"Real-time host log collector started (PID {proc.pid}) -> {logs_dir}")
    return 0


def stop_daemon(logs_dir: Path) -> int:
    """Send SIGTERM to the detached host collector, wait up to 3s for exit, and clean up its PID file."""
    pid = _read_pid(logs_dir)
    if pid is None:
        print("Host log collector is not running.")
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        print(f"Could not signal PID {pid}: {exc}", file=sys.stderr)
        return 1
    for _ in range(30):
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    try:
        _pid_file(logs_dir).unlink(missing_ok=True)
    except OSError:
        pass
    print(f"Host log collector stopped (PID {pid}).")
    return 0


def print_status(logs_dir: Path) -> int:
    """Print host daemon status along with file counts and latest log sizes per category."""
    pid = _read_pid(logs_dir)
    print(f"Host daemon : {'RUNNING (PID ' + str(pid) + ')' if pid else 'STOPPED (automatic in-stack logging runs inside agent container)'}")
    print(f"Logs root   : {logs_dir}")
    for cat in CATEGORIES:
        folder = logs_dir / cat
        files = sorted(folder.glob("*.log")) if folder.is_dir() else []
        latest = files[-1].name if files else "(none)"
        size_kb = f"{files[-1].stat().st_size / 1024:.1f} KB" if files else "-"
        print(f"  {cat:<10} : {len(files):>3} file(s) | latest={latest} ({size_kb})")
    return 0


def _env_float(key: str, fallback: float) -> float:
    """Read a float setting from ``os.environ`` or repo ``.env``, returning ``fallback`` if invalid."""
    raw = os.environ.get(key)
    if not raw:
        env_path = REPO_ROOT / ".env"
        if env_path.is_file():
            for ln in env_path.read_text(encoding="utf-8").splitlines():
                s = ln.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    if k.strip() == key and v.strip():
                        raw = v.strip()
                        break
    try:
        return float(raw) if raw is not None else fallback
    except ValueError:
        return fallback


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for snapshot, daemon, status, and streaming modes."""
    default_metrics_interval = _env_float("LOG_METRICS_INTERVAL_SECONDS", 60.0)
    p = argparse.ArgumentParser(
        description="Corporate-standard log collector CLI for AI Invoice Auditor (8 categories under logs/).",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Capture an immediate snapshot of all 8 categories and exit.")
    mode.add_argument("--start", action="store_true", help="Start a detached host log collector.")
    mode.add_argument("--stop", action="store_true", help="Stop the detached host log collector.")
    mode.add_argument("--status", action="store_true", help="Show latest log file per category.")

    p.add_argument("--logs-dir", default=str(DEFAULT_LOGS_DIR), help="Root directory for category log folders (default: ./logs).")
    p.add_argument("--project", default=DEFAULT_PROJECT, help=f"Docker Compose project name (default: {DEFAULT_PROJECT}).")
    p.add_argument("--tail", default="200", help="Initial log lines to read per container (default: 200; use 'all' for full buffer).")
    p.add_argument("--since", default=None, help="Optional Docker --since filter (e.g. '1h', '24h').")
    p.add_argument(
        "--metrics-interval",
        type=float,
        default=default_metrics_interval,
        help=f"Seconds between telemetry snapshots (default from LOG_METRICS_INTERVAL_SECONDS={default_metrics_interval:g}; 0=startup only).",
    )
    p.add_argument("--max-file-mb", type=float, default=25.0, help="Rotate log file at this MB size (default: 25).")
    p.add_argument("--max-files", type=int, default=30, help="Max datetime log files retained per category (default: 30; 0=unlimited).")
    return p


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and execute status, daemon control, snapshot, or foreground log streaming."""
    args = build_parser().parse_args(argv)
    logs_dir = Path(args.logs_dir).resolve()

    if args.status:
        return print_status(logs_dir)
    if args.stop:
        return stop_daemon(logs_dir)
    if args.start:
        return start_daemon(args)

    collector = LogCollector(
        logs_dir=logs_dir,
        project=args.project,
        tail=args.tail,
        since=args.since,
        metrics_interval=args.metrics_interval,
        max_file_mb=args.max_file_mb,
        max_files=args.max_files,
    )

    if args.once:
        paths = collector.run_once()
        print(f"Snapshot written across {len(paths)} categories under {logs_dir}:")
        for cat in CATEGORIES:
            p = paths[cat]
            print(f"  {cat:<10} -> {p.relative_to(logs_dir.parent) if logs_dir.parent in p.parents else p}")
        return 0

    def _handle_signal(signum: int, _frame: Any) -> None:
        """Request graceful collector shutdown upon SIGINT or SIGTERM."""
        collector.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    print(f"Streaming real-time logs for project '{args.project}' into {logs_dir} (Ctrl+C to stop)...")
    collector.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
