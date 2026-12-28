#!/usr/bin/env python3
"""Unified cross-platform Ollama auto-discovery, model setup, and optional CLI.

Single source of truth for local Ollama fallback setup (pure Python stdlib):
  * Runtime (imported by ``main.py`` & ``integrations/llm.py``):
    Runs asynchronously in a background daemon thread during agent startup when
    ``OLLAMA_AUTO_SETUP=true`` and Ollama fallback models are configured. Never
    blocks or fails startup if Ollama is absent or unsupported on the host.
  * CLI (runnable directly on Linux, macOS, or Windows without extra packages):
      python3 -m integrations.ollama_setup            # Auto-detect & configure
      python3 -m integrations.ollama_setup --check    # Dry-run capability & status check
      python3 -m integrations.ollama_setup --docker   # Start compose.yaml --profile ollama + pull models
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from config.config import Settings

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]

MIN_RAM_GB = 3.0
MIN_DISK_GB = 4.0
MIN_PER_MODEL_DISK_GB = 1.5
MIN_DOCKER_OLLAMA_DISK_GB = 8.0
_PROBE_TIMEOUT_SECONDS = 2.5
_PULL_TIMEOUT_SECONDS = 600.0

_NO_SPACE_MARKERS = (
    "no space left on device",
    "not enough space",
    "insufficient space",
    "insufficient disk",
    "disk full",
    "enospc",
)


def _read_env_map(path: Path) -> dict[str, str]:
    """Parse a ``.env`` file into a ``{key: value}`` mapping, skipping comments and blank lines."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _resolve_env_value(key: str, *, env_path: Path | None = None) -> str:
    """Resolve an Ollama setting from `.env`, falling back to process env and `.env.example`."""
    target = env_path or (ROOT / ".env")
    env_map = _read_env_map(target)
    if env_map.get(key):
        return env_map[key]
    if os.environ.get(key):
        return os.environ[key].strip()
    example_map = _read_env_map(ROOT / ".env.example")
    return example_map.get(key, "")


DEFAULT_TRANSLATION_MODEL = _resolve_env_value("LLM_OLLAMA_TRANSLATION_MODEL")
DEFAULT_FALLBACK_MODEL = _resolve_env_value("LLM_OLLAMA_FALLBACK_MODEL")
DEFAULT_EMBEDDING_MODEL = _resolve_env_value("OLLAMA_EMBEDDING_MODEL")

_base_lock = threading.Lock()
_active_ollama_base: str | None = None


@dataclass(frozen=True)
class OllamaSupportReport:
    """Host capability check result summarizing RAM, free disk, and Ollama eligibility."""

    supported: bool
    reason: str
    total_ram_gb: float | None = None
    free_disk_gb: float | None = None


def get_active_ollama_base() -> str | None:
    """Return the last verified reachable Ollama base URL, if discovered."""
    with _base_lock:
        return _active_ollama_base


def set_active_ollama_base(url: str | None) -> None:
    """Update the active verified Ollama base URL (empty/None clears it)."""
    global _active_ollama_base
    clean = (url or "").strip().rstrip("/") or None
    with _base_lock:
        _active_ollama_base = clean


def strip_ollama_prefix(model_id: str) -> str:
    """Convert 'ollama_chat/gemma3:1b-it-q8_0' or 'ollama/qwen3:1.7b' -> 'gemma3:1b-it-q8_0'."""
    raw = model_id.strip()
    for prefix in ("ollama_chat/", "ollama/"):
        if raw.startswith(prefix):
            return raw[len(prefix):]
    return raw


def _detect_total_ram_gb() -> float | None:
    """Best-effort total RAM detection across Linux, macOS, and Windows (stdlib only)."""
    system = platform.system()
    try:
        if system == "Linux" and os.path.isfile("/proc/meminfo"):
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        return round(kb / (1024 * 1024), 2)
        if hasattr(os, "sysconf") and "SC_PAGE_SIZE" in os.sysconf_names and "SC_PHYS_PAGES" in os.sysconf_names:
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if isinstance(pages, int) and isinstance(page_size, int) and pages > 0 and page_size > 0:
                return round((pages * page_size) / (1024 ** 3), 2)
        if system == "Windows":
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return round(stat.ullTotalPhys / (1024 ** 3), 2)
    except Exception:  # noqa: BLE001
        return None
    return None


def _detect_free_disk_gb(path: str = ".") -> float | None:
    """Return available free disk space in GiB at ``path``, or ``None`` if unavailable."""
    try:
        usage = shutil.disk_usage(path)
        return round(usage.free / (1024 ** 3), 2)
    except Exception:  # noqa: BLE001
        return None


def check_system_support(
    *,
    min_ram_gb: float = MIN_RAM_GB,
    min_disk_gb: float = MIN_DISK_GB,
    disk_path: str = ".",
) -> OllamaSupportReport:
    """Return whether the current host/container has enough RAM & disk for local Ollama models."""
    ram_gb = _detect_total_ram_gb()
    disk_gb = _detect_free_disk_gb(disk_path)
    if ram_gb is not None and ram_gb < min_ram_gb:
        return OllamaSupportReport(
            supported=False,
            reason=f"system RAM {ram_gb:.1f} GB < minimum {min_ram_gb:.1f} GB",
            total_ram_gb=ram_gb,
            free_disk_gb=disk_gb,
        )
    if disk_gb is not None and disk_gb < min_disk_gb:
        return OllamaSupportReport(
            supported=False,
            reason=f"free disk {disk_gb:.1f} GB < minimum {min_disk_gb:.1f} GB",
            total_ram_gb=ram_gb,
            free_disk_gb=disk_gb,
        )
    return OllamaSupportReport(
        supported=True,
        reason="system meets local Ollama fallback requirements",
        total_ram_gb=ram_gb,
        free_disk_gb=disk_gb,
    )


def candidate_ollama_bases(configured_base: str = "") -> list[str]:
    """Ordered, deduplicated Ollama endpoints to probe across Docker & native setups."""
    raw = [
        configured_base,
        "http://ollama:11434",
        "http://host.docker.internal:11434",
        "http://127.0.0.1:11434",
    ]
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        clean = (item or "").strip().rstrip("/")
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def list_ollama_models(base_url: str, *, timeout: float = _PROBE_TIMEOUT_SECONDS) -> list[str]:
    """Query ``GET <base_url>/api/tags`` and return installed Ollama model tags."""
    url = f"{base_url.rstrip('/')}/api/tags"
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if getattr(resp, "status", 200) != 200:
            raise RuntimeError(f"unexpected HTTP status from {url}: {resp.status}")
        payload: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
    models = payload.get("models") or []
    return [
        str(m.get("name") or m.get("model") or "").strip()
        for m in models
        if isinstance(m, dict) and (m.get("name") or m.get("model"))
    ]


def discover_ollama_endpoint(
    configured_base: str = "",
    *,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
) -> tuple[str | None, list[str]]:
    """Return ``(base_url, installed_models)`` for the first reachable Ollama server."""
    for base in candidate_ollama_bases(configured_base):
        try:
            installed = list_ollama_models(base, timeout=timeout)
            return base, installed
        except Exception:  # noqa: BLE001
            continue
    return None, []


def _is_model_installed(tag: str, installed: list[str]) -> bool:
    """Return ``True`` if ``tag`` (or ``<tag>:latest`` when untagged) is in ``installed``."""
    wanted = tag.strip().lower()
    if not wanted:
        return True
    wanted_latest = wanted if ":" in wanted else f"{wanted}:latest"
    for name in installed:
        low = name.strip().lower()
        if low == wanted or low == wanted_latest:
            return True
    return False


def _is_no_space_error(detail: str) -> bool:
    """Return ``True`` if an Ollama/OS error string indicates insufficient disk space."""
    low = (detail or "").lower()
    return any(marker in low for marker in _NO_SPACE_MARKERS)


def _extract_ollama_error(raw: str) -> str:
    """Extract an ``error`` field from an Ollama JSON or NDJSON response body, if present."""
    for line in reversed(raw.splitlines()):
        text = line.strip()
        if not text:
            continue
        try:
            data = json.loads(text)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"]).strip()
    return ""


def pull_ollama_model(
    base_url: str,
    model_tag: str,
    *,
    timeout: float = _PULL_TIMEOUT_SECONDS,
) -> bool:
    """Pull a missing Ollama model via ``POST <base_url>/api/pull``.

    Raises ``RuntimeError`` with Ollama's error detail (e.g. ``no space left on
    device``) when the server returns an HTTP error or an error payload.
    """
    url = f"{base_url.rstrip('/')}/api/pull"
    body = json.dumps({"name": model_tag, "stream": False}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:  # noqa: BLE001
            pass
        detail = _extract_ollama_error(err_body) or err_body or str(exc)
        raise RuntimeError(f"HTTP {exc.code} pulling {model_tag}: {detail}") from exc

    if status != 200:
        detail = _extract_ollama_error(raw) or f"unexpected HTTP status {status}"
        raise RuntimeError(f"HTTP {status} pulling {model_tag}: {detail}")
    if not raw:
        return True
    err = _extract_ollama_error(raw)
    if err:
        raise RuntimeError(f"Ollama pull error for {model_tag}: {err}")
    return True


def _configured_ollama_tags(settings: Settings) -> list[str]:
    """Collect deduplicated Ollama model tags from translation, fallback, and embedding settings."""
    raw_items: list[str] = []
    for raw_field in (
        settings.LLM_OLLAMA_TRANSLATION_MODEL,
        settings.LLM_OLLAMA_FALLBACK_MODEL,
        getattr(settings, "OLLAMA_EMBEDDING_MODEL", ""),
    ):
        for part in (raw_field or "").split(","):
            tag = strip_ollama_prefix(part)
            if tag and tag not in raw_items:
                raw_items.append(tag)
    return raw_items


def ensure_ollama_ready(settings: Settings, *, pull_missing: bool = True) -> dict[str, Any]:
    """Detect system support, locate a reachable Ollama server, and pull missing fallback models."""
    tags = _configured_ollama_tags(settings)
    if not tags:
        return {"status": "disabled", "reason": "no Ollama fallback models configured", "models": []}

    support = check_system_support()
    if not support.supported:
        log.warning(
            "event=ollama_unsupported reason=%r (local Ollama fallback skipped; AWS Bedrock remains primary)",
            support.reason,
        )
        return {"status": "unsupported", "reason": support.reason, "models": []}

    base, installed = discover_ollama_endpoint(settings.OLLAMA_API_BASE)
    if not base:
        log.info(
            "event=ollama_unavailable configured=%s (AWS Bedrock remains primary; "
            "run `python3 -m integrations.ollama_setup` or `docker compose --profile ollama up -d` "
            "to enable local fallback)",
            settings.OLLAMA_API_BASE or "-",
        )
        return {"status": "unavailable", "reason": "no reachable Ollama endpoint", "models": []}

    set_active_ollama_base(base)
    pulled: list[str] = []
    failed: list[str] = []
    skip_reason: str | None = None
    for idx, tag in enumerate(tags):
        if _is_model_installed(tag, installed):
            continue
        if not pull_missing:
            failed.append(tag)
            continue
        remaining = [t for t in tags[idx:] if not _is_model_installed(t, installed)]
        free_gb = _detect_free_disk_gb()
        if free_gb is not None and free_gb < MIN_PER_MODEL_DISK_GB:
            skip_reason = f"free disk {free_gb:.1f} GB < minimum {MIN_PER_MODEL_DISK_GB:.1f} GB per model"
            failed.extend(t for t in remaining if t not in failed)
            log.warning(
                "event=ollama_pull_skipped_low_disk base=%s model=%s reason=%r skipping_remaining=%s "
                "(local Ollama fallback skipped; AWS Bedrock remains primary)",
                base, tag, skip_reason, remaining,
            )
            break
        log.info("event=ollama_pull_start base=%s model=%s", base, tag)
        try:
            ok = pull_ollama_model(base, tag)
            if ok:
                pulled.append(tag)
                installed.append(tag)
                log.info("event=ollama_pull_complete base=%s model=%s", base, tag)
            else:
                failed.append(tag)
                log.warning("event=ollama_pull_failed base=%s model=%s", base, tag)
        except (urllib.error.URLError, OSError, RuntimeError) as exc:
            if _is_no_space_error(str(exc)):
                skip_reason = str(exc)
                failed.extend(t for t in remaining if t not in failed)
                log.warning(
                    "event=ollama_pull_skipped_low_disk base=%s model=%s error=%s skipping_remaining=%s "
                    "(local Ollama fallback skipped; AWS Bedrock remains primary)",
                    base, tag, exc, remaining,
                )
                break
            failed.append(tag)
            log.warning("event=ollama_pull_failed base=%s model=%s error=%s", base, tag, exc)

    log.info(
        "event=ollama_ready base=%s required=%s pulled=%s missing=%s",
        base, tags, pulled, failed,
    )
    result: dict[str, Any] = {
        "status": "ready" if not failed else "partial",
        "base": base,
        "required": tags,
        "pulled": pulled,
        "missing": failed,
    }
    if skip_reason:
        result["reason"] = skip_reason
    return result


def start_ollama_auto_setup(settings: Settings) -> threading.Thread | None:
    """Run ``ensure_ollama_ready`` asynchronously in a daemon thread on agent startup."""
    if not settings.OLLAMA_AUTO_SETUP or not _configured_ollama_tags(settings):
        return None

    def _worker() -> None:
        try:
            ensure_ollama_ready(settings, pull_missing=True)
        except Exception:  # noqa: BLE001 - local fallback setup must never break agent startup
            log.exception("event=ollama_auto_setup_error")

    thread = threading.Thread(target=_worker, name="ollama-auto-setup", daemon=True)
    thread.start()
    return thread


# ------------------------------------------------------------------ optional host CLI
def _ensure_env_defaults(
    env_path: Path,
    *,
    api_base: str,
    translation_model: str = "",
    fallback_model: str = "",
    embedding_model: str = "",
) -> bool:
    """Append missing Ollama fallback keys to `.env` without modifying existing values."""
    if not env_path.is_file():
        return False
    existing = _read_env_map(env_path)
    desired = [
        ("OLLAMA_API_BASE", api_base),
        ("LLM_OLLAMA_TRANSLATION_MODEL", translation_model),
        ("LLM_OLLAMA_FALLBACK_MODEL", fallback_model),
        ("OLLAMA_EMBEDDING_MODEL", embedding_model),
        ("OLLAMA_AUTO_SETUP", _resolve_env_value("OLLAMA_AUTO_SETUP", env_path=env_path)),
        ("OLLAMA_TIMEOUT_SECONDS", _resolve_env_value("OLLAMA_TIMEOUT_SECONDS", env_path=env_path)),
    ]
    missing = [(k, v) for k, v in desired if k not in existing and v]
    if not missing:
        return False
    block = [
        "",
        "# ---------- Optional Local Ollama Fallback (used ONLY when all AWS Bedrock models fail) ----------",
        *(f"{k}={v}" for k, v in missing),
        "",
    ]
    with env_path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(block))
    return True


def _host_ollama_reachable_from_docker() -> bool:
    """On macOS/Windows Docker Desktop, host 127.0.0.1 is bridged automatically.
    On Linux, Docker containers need Ollama listening on 0.0.0.0 (or bridge gateway)."""
    if platform.system() in ("Darwin", "Windows"):
        return True
    try:
        hostname_ips = {
            info[4][0]
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
            if not info[4][0].startswith("127.")
        }
        for ip in hostname_ips:
            with socket.create_connection((ip, 11434), timeout=1.0):
                return True
    except OSError:
        pass
    return False


def _docker_available() -> bool:
    """Return ``True`` if the ``docker`` binary exists and ``docker info`` succeeds."""
    if not shutil.which("docker"):
        return False
    res = subprocess.run(["docker", "info"], capture_output=True, text=True, check=False)
    return res.returncode == 0


def _ensure_models_via_http(base_url: str, tags: list[str], installed: list[str], *, dry_run: bool) -> int:
    """Pull any missing model tags from a reachable Ollama HTTP endpoint.

    Prints missing models without pulling when ``dry_run`` is ``True`` and
    returns the count of failed pulls.
    """
    missing = [t for t in tags if not _is_model_installed(t, installed)]
    if not missing:
        print(f"[ok] All Ollama fallback models already installed at {base_url}: {', '.join(tags)}")
        return 0
    if dry_run:
        print(f"[check] Missing Ollama models at {base_url}: {', '.join(missing)}")
        return 0
    failures = 0
    for idx, tag in enumerate(missing):
        free_gb = _detect_free_disk_gb(str(ROOT))
        if free_gb is not None and free_gb < MIN_PER_MODEL_DISK_GB:
            skipped = ", ".join(missing[idx:])
            print(
                f"[skip] Insufficient free disk ({free_gb:.1f} GB < {MIN_PER_MODEL_DISK_GB:.1f} GB) "
                f"before pulling {tag}. Skipping remaining Ollama models ({skipped}); "
                "AWS Bedrock remains primary."
            )
            return 0
        print(f"[pull] Pulling {tag} via {base_url} ...")
        try:
            if pull_ollama_model(base_url, tag):
                print(f"[ok] Pulled {tag}")
            else:
                print(f"[warn] Pull returned unsuccessful status for {tag}")
                failures += 1
        except Exception as exc:  # noqa: BLE001
            if _is_no_space_error(str(exc)):
                skipped = ", ".join(missing[idx:])
                print(
                    f"[skip] Insufficient disk space while pulling {tag} ({exc}). "
                    f"Skipping remaining Ollama models ({skipped}); AWS Bedrock remains primary."
                )
                return 0
            print(f"[warn] Failed to pull {tag}: {exc}")
            failures += 1
    return failures


def _start_docker_ollama(tags: list[str], *, dry_run: bool) -> int:
    """Start the Docker Compose ``ollama`` profile and pull missing model tags inside it.

    Skips startup when free disk space is below ``MIN_DOCKER_OLLAMA_DISK_GB``
    or when ``dry_run`` is ``True``. Returns ``0`` on success/skip or ``1`` on failure.
    """
    disk_gb = check_system_support(min_disk_gb=MIN_DOCKER_OLLAMA_DISK_GB, disk_path=str(ROOT)).free_disk_gb
    if disk_gb is not None and disk_gb < MIN_DOCKER_OLLAMA_DISK_GB:
        print(
            f"[skip] Free disk ({disk_gb:.1f} GB) is below {MIN_DOCKER_OLLAMA_DISK_GB:.1f} GB recommended "
            "for the Ollama Docker image.\n"
            "       Install/use host Ollama instead or free disk space before running --docker."
        )
        return 0
    if dry_run:
        print("[check] Would start Dockerized Ollama via: docker compose --profile ollama up -d ollama")
        return 0
    print("[docker] Starting containerized Ollama service from compose.yaml (--profile ollama) ...")
    cmd = ["docker", "compose", "--profile", "ollama", "up", "-d", "ollama"]
    res = subprocess.run(cmd, cwd=ROOT, check=False)
    if res.returncode != 0:
        print("[warn] Could not start containerized Ollama; AWS Bedrock remains primary.")
        return 1
    # Poll the newly started container until `ollama list` responds (up to ~30s)
    probe = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
    for _ in range(15):
        probe = subprocess.run(
            ["docker", "exec", "ollama", "ollama", "list"],
            capture_output=True, text=True, check=False,
        )
        if probe.returncode == 0:
            break
        time.sleep(2)
    installed_text = (probe.stdout or "").lower()
    for idx, tag in enumerate(tags):
        if tag.lower() in installed_text:
            print(f"[ok] Container model already present: {tag}")
            continue
        free_gb = _detect_free_disk_gb(str(ROOT))
        if free_gb is not None and free_gb < MIN_PER_MODEL_DISK_GB:
            skipped = ", ".join(t for t in tags[idx:] if t.lower() not in installed_text)
            print(
                f"[skip] Insufficient free disk ({free_gb:.1f} GB < {MIN_PER_MODEL_DISK_GB:.1f} GB) "
                f"before pulling {tag} inside ollama container. "
                f"Skipping remaining models ({skipped}); AWS Bedrock remains primary."
            )
            return 0
        print(f"[pull] Pulling {tag} inside ollama container ...")
        pull_res = subprocess.run(["docker", "exec", "ollama", "ollama", "pull", tag], check=False)
        if pull_res.returncode != 0:
            post_free_gb = _detect_free_disk_gb(str(ROOT))
            if post_free_gb is not None and post_free_gb < MIN_PER_MODEL_DISK_GB:
                print(
                    f"[skip] Insufficient disk space ({post_free_gb:.1f} GB free) while pulling {tag} "
                    "inside ollama container. Skipping remaining models; AWS Bedrock remains primary."
                )
                return 0
            print(f"[warn] Failed to pull {tag} inside ollama container; AWS Bedrock remains primary.")
            return 1
    print("[ok] Containerized Ollama fallback ready. Start/update the full stack with:")
    print("     docker compose --profile ollama up -d")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for checking host support, discovering/starting Ollama, and pulling models.

    Supports ``--check`` (dry run) and ``--docker`` (force containerized Ollama
    via ``compose.yaml --profile ollama``), returning a POSIX exit code.
    """
    parser = argparse.ArgumentParser(
        description="Auto-setup local Ollama fallback models configured in .env for AI Invoice Auditor"
    )
    parser.add_argument("--check", action="store_true", help="Check system support and status without modifying anything")
    parser.add_argument("--docker", action="store_true", help="Use containerized Ollama service from compose.yaml (--profile ollama)")
    args = parser.parse_args(argv)

    support = check_system_support(disk_path=str(ROOT))
    print(
        f"[system] OS={platform.system()} | RAM={support.total_ram_gb} GB | "
        f"Free Disk={support.free_disk_gb} GB | Supported={support.supported}"
    )
    if not support.supported:
        print(f"[skip] {support.reason}. Local Ollama fallback skipped; AWS Bedrock remains primary.")
        return 0

    env_path = ROOT / ".env"
    env_map = _read_env_map(env_path)
    trans_model = _resolve_env_value("LLM_OLLAMA_TRANSLATION_MODEL", env_path=env_path)
    fallback_model = _resolve_env_value("LLM_OLLAMA_FALLBACK_MODEL", env_path=env_path)
    embed_model = _resolve_env_value("OLLAMA_EMBEDDING_MODEL", env_path=env_path)
    tags = list(dict.fromkeys([
        strip_ollama_prefix(p)
        for field in (trans_model, fallback_model, embed_model)
        for p in field.split(",")
        if strip_ollama_prefix(p)
    ]))
    if not tags:
        print("[skip] No Ollama fallback models configured in .env; AWS Bedrock remains primary.")
        return 0

    if args.docker:
        if not _docker_available():
            print("[skip] Docker daemon is not available; cannot start compose.yaml --profile ollama.")
            return 0
        rc = _start_docker_ollama(tags, dry_run=args.check)
        if not args.check and env_path.is_file():
            if _ensure_env_defaults(
                env_path,
                api_base="http://ollama:11434",
                translation_model=trans_model,
                fallback_model=fallback_model,
                embedding_model=embed_model,
            ):
                print("[env] Added Ollama fallback defaults to .env")
        return rc

    # Probe host/configured Ollama endpoints before falling back to Dockerized Ollama
    configured_base = _resolve_env_value("OLLAMA_API_BASE", env_path=env_path)
    base, installed = discover_ollama_endpoint(configured_base)
    if base:
        print(f"[ok] Detected running Ollama endpoint at {base}")
        rc = _ensure_models_via_http(base, tags, installed, dry_run=args.check)
        if not args.check and env_path.is_file():
            if _ensure_env_defaults(
                env_path,
                api_base=configured_base or base,
                translation_model=trans_model,
                fallback_model=fallback_model,
                embedding_model=embed_model,
            ):
                print("[env] Added Ollama fallback defaults to .env")
        if platform.system() == "Linux" and base.startswith("http://127.0.0.1") and not _host_ollama_reachable_from_docker():
            print(
                "[note] Host Ollama on Linux is bound to 127.0.0.1:11434 only, which Docker bridge "
                "containers cannot reach directly.\n"
                "       Either run `python3 -m integrations.ollama_setup --docker` (uses `compose.yaml --profile ollama`) "
                "or configure `OLLAMA_HOST=0.0.0.0:11434` on your host Ollama service."
            )
        return rc

    if _docker_available():
        print("[info] No host Ollama detected; falling back to Dockerized Ollama (compose.yaml --profile ollama).")
        return _start_docker_ollama(tags, dry_run=args.check)

    print("[skip] Neither Ollama nor Docker is available on this system; AWS Bedrock remains primary.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
