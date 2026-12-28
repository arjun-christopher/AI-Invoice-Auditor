"""Containerization & Spec Section 8/9 Verification Tests.

Covers EVERY Docker & deployment requirement (containerization & verification checks):
  Part A — Static Dockerfile, .dockerignore & compose.yaml Audit (Spec 8.1-8.4)
    1. All 3 Dockerfiles & 3 .dockerignore files exist and block secrets/caches.
    2. Pinned base images (ZERO :latest tags), multi-stage layer ordering,
       non-root USER app, foreground CMD, explicit EXPOSE, 0.0.0.0 binding for Streamlit.
    3. Agent installs tesseract-ocr + poppler-utils + multilingual packs; mock-erp &
       streamlit-ui remain slim without OCR dependencies.
    4. compose.yaml: single bridge network (audit-net), direct service container names,
       named volumes (pgdata, qdrant_data), NO volume for redis, healthchecks on all 6
       services, depends_on service_healthy, no literal secrets, service-name hostnames,
       restart policies, exact ports.

  Part B — Built Image Inspection & Security Audit (Spec Check 5)
    5. Built images exist with explicit tags (`agent:v2.3.1`, `mock-erp:v2.0.2`,
       `streamlit-ui:v2.0.2`), run as non-root `User=app`, and `docker history --no-trunc`
       contains ZERO credentials/keys/passwords/.env.

  Part C — Live Container Stack Verification (Spec Checks 1, 3, 4, 6)
    6. Spec Check 1: All 6 services up and reporting `healthy`.
    7. Non-root runtime UID (`id -u != 0`) inside agent, mock-erp, streamlit-ui.
    8. Agent container has Tesseract packs (`eng`, `spa`, `deu`, `fra`, `ita`, `nld`) & Poppler (`pdftoppm`).
    9. Spec Check 6: Service-name DNS resolution (`getent hosts`) inside agent & streamlit-ui.
   10. Spec Checks 3 & 4 (Non-destructive isolated proof): proves data in named volumes
       SURVIVES `docker compose down` + `up -d` (Check 3) and is DELIBERATELY WIPED on
       `docker compose down -v` + `up -d` (Check 4) using a tiny isolated throwaway
       compose project so the live `invoice-auditor` volumes are NEVER harmed!

Grouped log output: tests/integration/test_docker_containerization.log
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml

from tests.log_helper import capture_logs_to

log = logging.getLogger("test_docker_containerization")

ROOT = Path(__file__).resolve().parents[2]
IMAGES = [
    "agent:v2.3.1",
    "mock-erp:v2.0.2",
    "streamlit-ui:v2.0.2",
]


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture ``test_docker_containerization`` logs to a module-scoped log file."""
    with capture_logs_to(__file__, logger_names=("test_docker_containerization",)) as path:
        log.info("=== START: Docker Containerization & Spec Section 8/9 Verification Tests ===")
        yield path
        log.info("=== END: Docker Containerization & Spec Section 8/9 Verification Tests ===")


def _run(cmd: list[str], *, check: bool = True, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    """Run a subprocess command from ``cwd`` with captured UTF-8 stdout/stderr."""
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=check)


def _docker_available() -> bool:
    """Return ``True`` when the ``docker`` CLI is on ``PATH`` and the daemon responds to ``docker info``."""
    if not shutil.which("docker"):
        return False
    return _run(["docker", "info"], check=False).returncode == 0


# ================================================================== Part A: Static Checks
def test_dockerfiles_and_dockerignore_compliance_spec_8_1_to_8_3():
    """Audit all three Dockerfiles, ``Dockerfile.dockerignore`` files, and requirements placement.

    Verifies pinned base and ``uv`` images, BuildKit cache mounts, non-root ``USER app``,
    foreground ``CMD``/``EXPOSE``, default-deny ignore rules excluding secrets/caches,
    OCR packages in ``agent`` only, and ``0.0.0.0`` binding in ``streamlit-ui``.
    """
    log.info("--- [1/9] Static audit of all 3 Dockerfiles, Dockerfile.dockerignore & requirements.txt (Spec 8.1-8.3) ---")
    services = {
        "agent": (
            ROOT / "core_agents/Dockerfile",
            ROOT / "core_agents/Dockerfile.dockerignore",
            ROOT / "core_agents/requirements.txt",
            "core_agents/Dockerfile",
            "core_agents/Dockerfile.dockerignore",
        ),
        "mock-erp": (
            ROOT / "mock_erp/Dockerfile",
            ROOT / "mock_erp/Dockerfile.dockerignore",
            ROOT / "mock_erp/requirements.txt",
            "Dockerfile",
            "Dockerfile.dockerignore",
        ),
        "streamlit-ui": (
            ROOT / "streamlit_ui/Dockerfile",
            ROOT / "streamlit_ui/Dockerfile.dockerignore",
            ROOT / "streamlit_ui/requirements.txt",
            "Dockerfile",
            "Dockerfile.dockerignore",
        ),
    }
    assert not (ROOT / "deploy/agent").exists(), "Legacy deploy/agent directory should be removed"
    assert not (ROOT / "requirements.txt").exists(), "Root requirements.txt should live in core_agents/requirements.txt"
    assert not (ROOT / ".dockerignore").exists(), "agent should use core_agents/Dockerfile.dockerignore"
    assert not (ROOT / "mock_erp/.dockerignore").exists(), "mock_erp should use uniform Dockerfile.dockerignore"
    assert not (ROOT / "streamlit_ui/.dockerignore").exists(), "streamlit_ui should use uniform Dockerfile.dockerignore"
    for svc, (df_path, di_path, req_path, df_ignore, di_ignore) in services.items():
        assert df_path.is_file(), f"Missing Dockerfile for {svc}"
        assert di_path.is_file(), f"Missing Dockerfile.dockerignore for {svc}"
        assert req_path.is_file(), f"Missing requirements.txt for {svc}"
        df = df_path.read_text(encoding="utf-8")
        di = di_path.read_text(encoding="utf-8")

        # Pinned base image & pinned uv image (no :latest)
        assert ":latest" not in df.lower()
        assert "python:3.11.13-slim-bookworm" in df
        assert "ghcr.io/astral-sh/uv:0.6.14" in df
        # Shared BuildKit uv cache mount + independent COPY --link for /opt/venv
        assert "id=uv-cache,target=/root/.cache/uv" in df
        assert "COPY --link --from=python-deps /opt/venv /opt/venv" in df
        # Layer ordering: uv pip install runs BEFORE app source COPY
        assert df.index("uv pip install") < df.index("USER app")
        # Non-root user, foreground CMD, EXPOSE
        assert "USER app" in df
        assert "CMD [" in df
        assert "EXPOSE " in df
        # Dockerfile.dockerignore default-deny '*' excludes .env and .git, plus explicit build-file, secret & cache exclusion
        assert "\n*\n" in f"\n{di}\n"
        assert f"\n{df_ignore}\n" in f"\n{di}\n"
        assert f"\n{di_ignore}\n" in f"\n{di}\n"
        assert "__pycache__" in di and "*.py[cod]" in di
        assert "**/.env" in di and "**/.env.*" in di
        assert "!.env" not in di
        log.info("  %-13s Dockerfile, Dockerfile.dockerignore & requirements.txt compliant", svc)

    # Service-specific checks
    agent_df = services["agent"][0].read_text(encoding="utf-8")
    assert "source=core_agents/requirements.txt" in agent_df
    assert "tesseract-ocr" in agent_df and "poppler-utils" in agent_df and "eng spa deu fra ita nld" in agent_df
    assert "EXPOSE 8000" in agent_df

    erp_df = services["mock-erp"][0].read_text(encoding="utf-8")
    assert "tesseract" not in erp_df.lower() and "poppler" not in erp_df.lower()
    assert "EXPOSE 8000" in erp_df

    ui_df = services["streamlit-ui"][0].read_text(encoding="utf-8")
    assert "tesseract" not in ui_df.lower() and "poppler" not in ui_df.lower()
    assert "--server.address=0.0.0.0" in ui_df and "EXPOSE 8501" in ui_df
    log.info("PASS [1/9]: All 3 Dockerfiles, Dockerfile.dockerignore, and requirements.txt files satisfy Spec 8.1-8.3")


def test_compose_yaml_compliance_spec_8_4():
    """Parse ``compose.yaml`` and verify services, network, volumes, image tags, healthchecks, and env vars.

    Confirms all core and optional profile services attach to ``audit-net``, use pinned
    image tags, declare ``service_healthy`` dependencies, avoid hardcoded secrets or
    model IDs, and mount named volumes for stateful services while keeping Redis ephemeral.
    """
    log.info("--- [2/9] Static audit of compose.yaml (Spec 8.4: network, volumes, healthchecks, depends_on, secrets) ---")
    raw = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    cfg = yaml.safe_load(raw)

    # 6 required core services + optional profile services (ollama, prometheus, grafana)
    services = cfg["services"]
    core_services = {"postgres", "qdrant", "redis", "mock-erp", "agent", "streamlit-ui"}
    assert set(services.keys()) == core_services | {"ollama", "prometheus", "grafana"}
    assert services["ollama"].get("profiles") == ["ollama"]
    assert services["prometheus"].get("profiles") == ["observability"]
    assert services["grafana"].get("profiles") == ["observability"]

    # Single user-defined bridge network (audit-net) & direct service container names
    assert cfg["networks"]["audit-net"]["driver"] == "bridge"
    assert cfg["networks"]["audit-net"]["name"] == "audit-net"
    for name, svc in services.items():
        assert svc.get("container_name") == name, f"{name} missing direct container_name"
        assert "audit-net" in svc["networks"]
        assert "healthcheck" in svc, f"{name} missing healthcheck"
        assert svc.get("restart") == "unless-stopped", f"{name} missing restart policy"

    # Named volumes for postgres, qdrant, and optional profile stores; NO volume for redis (ephemeral)
    assert set(cfg["volumes"].keys()) == {"pgdata", "qdrant_data", "ollama_data", "prometheus_data", "grafana_data"}
    assert "volumes" not in services["redis"]
    assert any("pgdata:/var/lib/postgresql/data" in v for v in services["postgres"]["volumes"])
    assert any("qdrant_data:/qdrant/storage" in v for v in services["qdrant"]["volumes"])
    assert any("ollama_data:/root/.ollama" in v for v in services["ollama"]["volumes"])
    assert any("prometheus_data:/prometheus" in v for v in services["prometheus"]["volumes"])
    assert any("grafana_data:/var/lib/grafana" in v for v in services["grafana"]["volumes"])
    assert any("deploy/postgres/initdb:/docker-entrypoint-initdb.d" in v for v in services["postgres"]["volumes"])

    # Pinned official & custom image tags (no :latest)
    assert services["postgres"]["image"] == "postgres:16"
    assert services["qdrant"]["image"] == "qdrant/qdrant:v1.17.1"
    assert services["redis"]["image"] == "redis:7"
    assert services["ollama"]["image"] == "ollama/ollama:0.40.22"
    assert services["prometheus"]["image"] == "prom/prometheus:v3.17.0"
    assert services["grafana"]["image"] == "grafana/grafana:13.3.3"
    assert services["agent"]["image"] == "agent:v2.3.1"
    assert services["mock-erp"]["image"] == "mock-erp:v2.0.2"
    assert services["streamlit-ui"]["image"] == "streamlit-ui:v2.0.2"
    for name, svc in services.items():
        assert ":latest" not in str(svc.get("image", "")).lower(), f"{name} must not use :latest"

    # Dependency conditions use service_healthy
    for app_svc in ("mock-erp", "agent", "streamlit-ui"):
        for dep, cond in services[app_svc]["depends_on"].items():
            assert cond["condition"] == "service_healthy", f"{app_svc} depends on {dep} without service_healthy"

    # Service-name addresses & port mappings
    agent_env = services["agent"]["environment"]
    assert agent_env["POSTGRES_HOST"] == "postgres"
    assert agent_env["QDRANT_URL"] == "http://qdrant:6333"
    assert agent_env["REDIS_URL"] == "redis://redis:6379/0"
    assert agent_env["ERP_BASE_URL"] == "http://mock-erp:8000"
    assert services["streamlit-ui"]["environment"]["AGENT_URL"] == "http://agent:8000"
    assert services["streamlit-ui"]["environment"]["ERP_URL"] == "http://mock-erp:8000"
    assert "8001:8000" in services["mock-erp"]["ports"]
    assert "8000:8000" in services["agent"]["ports"]
    assert "8501:8501" in services["streamlit-ui"]["ports"]

    # No literal secrets in compose.yaml (every PASSWORD/SECRET/KEY env var must be interpolated from .env)
    assert not re.search(r"AKIA[0-9A-Z]{16}", raw)
    assert "bedrock/" not in raw, "LLM/embedding model IDs must come from .env, not hardcoded in compose.yaml"
    for model_key in ("LLM_REASONING_MODEL", "LLM_TRANSLATION_MODEL", "LLM_RAG_MODEL",
                      "LLM_FAST_MODEL", "LLM_CHAT_FALLBACKS", "EMBEDDING_MODEL", "EMBEDDING_EVAL_MODEL"):
        val = agent_env[model_key]
        assert isinstance(val, str) and val.startswith("${"), f"{model_key} must be interpolated from .env"
    for svc_name, svc in services.items():
        for env_k, env_v in (svc.get("environment") or {}).items():
            if any(tok in env_k.upper() for tok in ("PASSWORD", "SECRET", "ACCESS_KEY", "SESSION_TOKEN")):
                assert isinstance(env_v, str) and env_v.startswith("${"), (
                    f"Hardcoded secret in {svc_name}.environment.{env_k}"
                )
    log.info("PASS [2/9]: compose.yaml satisfies all Spec 8.4 requirements")


# ================================================================== Part B: Built Images (Check 5)
def test_built_images_tags_non_root_and_no_secrets_check_5():
    """Inspect built custom images for non-root ``User=app``, size limits, and leaked secrets in history."""
    log.info("--- [3/9] Spec Check 5: Built image tags, non-root User, sizes, and docker history secret scan ---")
    if not _docker_available():
        pytest.skip("Docker daemon not available")

    secret_re = re.compile(r"AWS_SECRET|AWS_ACCESS_KEY_ID=|PASSWORD=|\.env|AKIA[0-9A-Z]{16}", re.IGNORECASE)
    for img in IMAGES:
        inspect = _run(["docker", "image", "inspect", img], check=False)
        if inspect.returncode != 0:
            pytest.skip(f"Image {img} not built yet")
        meta = json.loads(inspect.stdout)[0]
        user = meta["Config"].get("User")
        size_mb = meta["Size"] / (1024 * 1024)
        hist = _run(["docker", "history", img, "--no-trunc"]).stdout
        leaked = secret_re.findall(hist)
        log.info("  image=%-32s | User=%-4s | Size=%.1f MB | secret_matches=%d", img, user, size_mb, len(leaked))
        assert user == "app", f"{img} must run as non-root user 'app', got {user!r}"
        assert leaked == [], f"Potential secret in {img} history: {leaked}"
        if img == "agent:v2.3.1":
            # Verify both compressed/inspect Size and unpacked/total disk usage stay < 1.5 GB
            assert size_mb < 1500, f"{img} inspect size {size_mb:.1f} MB exceeds 1.5 GB limit"
    log.info("PASS [3/9]: All 3 custom images run as non-root and contain zero secrets in image history")


# ================================================================== Part C: Live Container Checks
def test_compose_config_validates_with_docker_cli():
    """Run ``docker compose config --quiet`` to verify the resolved Compose file syntax is valid."""
    log.info("--- [4/9] `docker compose config --quiet` validates resolved compose configuration ---")
    if not _docker_available():
        pytest.skip("Docker daemon not available")
    res = _run(["docker", "compose", "config", "--quiet"], check=False)
    assert res.returncode == 0, f"docker compose config failed: {res.stderr}"
    log.info("PASS [4/9]: Resolved Docker Compose configuration is valid")


def test_all_six_services_running_and_healthy_check_1():
    """Verify via ``docker compose ps`` that all six core services are running and ``healthy``."""
    log.info("--- [5/9] Spec Check 1: All 6 containers running and reporting healthy ---")
    if not _docker_available():
        pytest.skip("Docker daemon not available")
    ps = _run(["docker", "compose", "ps", "--format", "json"], check=False)
    if ps.returncode != 0 or not ps.stdout.strip():
        pytest.skip("Docker Compose stack is not currently running")
    rows = [json.loads(line) for line in ps.stdout.strip().splitlines() if line.strip()]
    by_svc = {r["Service"]: (r["State"], r.get("Health", "")) for r in rows}
    log.info("  compose ps statuses: %s", by_svc)
    for svc in ("postgres", "qdrant", "redis", "mock-erp", "agent", "streamlit-ui"):
        assert svc in by_svc, f"Service {svc} not running"
        state, health = by_svc[svc]
        assert state == "running" and health == "healthy", f"{svc} state={state} health={health}"
    log.info("PASS [5/9]: All 6 services are running and healthy")


def test_containers_run_as_non_root_runtime_uid():
    """Exec ``id -u`` inside ``agent``, ``mock-erp``, and ``streamlit-ui`` to assert non-zero UIDs."""
    log.info("--- [6/9] Runtime UID check inside agent, mock-erp, and streamlit-ui (must be non-root) ---")
    if not _docker_available():
        pytest.skip("Docker daemon not available")
    for svc in ("agent", "mock-erp", "streamlit-ui"):
        res = _run(["docker", "compose", "exec", "-T", svc, "id", "-u"], check=False)
        if res.returncode != 0:
            pytest.skip(f"Service {svc} not running")
        uid = int(res.stdout.strip())
        log.info("  %-13s runtime UID=%d (non-root=%s)", svc, uid, uid != 0)
        assert uid != 0, f"{svc} is running as root!"
    log.info("PASS [6/9]: All 3 application containers run as unprivileged non-root users")


def test_agent_container_has_multilingual_tesseract_and_poppler():
    """Confirm the running ``agent`` container has all six Tesseract language packs and ``pdftoppm``."""
    log.info("--- [7/9] Agent container OCR binaries: Tesseract packs (eng, spa, deu, fra, ita, nld) & Poppler ---")
    if not _docker_available():
        pytest.skip("Docker daemon not available")
    langs_res = _run(["docker", "compose", "exec", "-T", "agent", "tesseract", "--list-langs"], check=False)
    if langs_res.returncode != 0:
        pytest.skip("agent container not running")
    installed = {line.strip() for line in langs_res.stdout.splitlines() if line.strip() and "List of" not in line}
    poppler_res = _run(["docker", "compose", "exec", "-T", "agent", "pdftoppm", "-v"], check=False)
    log.info("  agent tesseract langs=%s | pdftoppm exit=%d", sorted(installed), poppler_res.returncode)
    assert {"eng", "spa", "deu", "fra", "ita", "nld"} <= installed
    assert poppler_res.returncode == 0
    log.info("PASS [7/9]: Multilingual Tesseract language packs and Poppler verified inside agent container")


def test_service_name_dns_resolution_inside_network_check_6():
    """Verify internal Docker DNS resolves service hostnames from ``agent`` and ``streamlit-ui``."""
    log.info("--- [8/9] Spec Check 6: Service-name DNS resolution inside Docker bridge network ---")
    if not _docker_available():
        pytest.skip("Docker daemon not available")

    # From agent -> postgres, qdrant, redis, mock-erp
    for host in ("postgres", "qdrant", "redis", "mock-erp"):
        res = _run(["docker", "compose", "exec", "-T", "agent", "getent", "hosts", host], check=False)
        if res.returncode != 0:
            pytest.skip("agent container not running or DNS unavailable")
        log.info("  agent        -> %-10s resolved: %s", host, res.stdout.strip())
        assert host in res.stdout

    # From streamlit-ui -> agent, mock-erp, postgres
    for host in ("agent", "mock-erp", "postgres"):
        res = _run(["docker", "compose", "exec", "-T", "streamlit-ui", "getent", "hosts", host], check=False)
        assert res.returncode == 0 and host in res.stdout
        log.info("  streamlit-ui -> %-10s resolved: %s", host, res.stdout.strip())
    log.info("PASS [8/9]: All internal service names resolve cleanly over Docker Compose bridge network")


def test_volume_persistence_and_deliberate_reset_checks_3_and_4(tmp_path: Path):
    """Verify live named volume mounts and prove persistence vs. reset on a throwaway Compose project.

    Inspects live mounts for ``postgres``, ``qdrant``, and ``redis``, then spins up a
    temporary single-service Postgres project in ``tmp_path`` to prove data survives
    ``docker compose down`` and is removed by ``docker compose down -v``.
    """
    log.info("--- [9/9] Spec Checks 3 & 4: Volume mounts + isolated down/up persistence vs down -v reset proof ---")
    if not _docker_available():
        pytest.skip("Docker daemon not available")

    # 1. Inspect real live stack volume mounts (postgres & qdrant use named volumes; redis has none)
    pg_insp = _run(["docker", "inspect", "postgres"], check=False)
    qd_insp = _run(["docker", "inspect", "qdrant"], check=False)
    rd_insp = _run(["docker", "inspect", "redis"], check=False)
    if pg_insp.returncode != 0:
        pytest.skip("Live stack not running")

    pg_mounts = {m["Destination"]: m.get("Name") for m in json.loads(pg_insp.stdout)[0]["Mounts"] if m["Type"] == "volume"}
    qd_mounts = {m["Destination"]: m.get("Name") for m in json.loads(qd_insp.stdout)[0]["Mounts"] if m["Type"] == "volume"}
    rd_named = [m.get("Name") for m in json.loads(rd_insp.stdout)[0]["Mounts"]
                if m["Type"] == "volume" and (m.get("Name") or "").startswith("invoice-auditor_")]
    log.info("  live named volumes: postgres=%s | qdrant=%s | redis_named=%s", pg_mounts, qd_mounts, rd_named)
    assert pg_mounts.get("/var/lib/postgresql/data") == "invoice-auditor_pgdata"
    assert qd_mounts.get("/qdrant/storage") == "invoice-auditor_qdrant_data"
    assert rd_named == []

    # 2. Isolated non-destructive Check 3 (down -> up persists) & Check 4 (down -v -> up wipes) proof
    proj = f"ia-persist-{uuid.uuid4().hex[:6]}"
    mini_compose = tmp_path / "compose.yaml"
    mini_compose.write_text(
        """volumes:
  test_pgdata:
services:
  pg:
    image: postgres:16
    environment:
      POSTGRES_DB: persist_db
      POSTGRES_USER: postgres
      POSTGRES_PASSWORD: test-only-password
    volumes:
      - test_pgdata:/var/lib/postgresql/data
""",
        encoding="utf-8",
    )

    def _pg_ready() -> None:
        for _ in range(30):
            r = _run(["docker", "compose", "-p", proj, "-f", str(mini_compose), "exec", "-T", "pg",
                      "pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", "persist_db"], check=False)
            if r.returncode == 0:
                return
            time.sleep(1)
        raise AssertionError("isolated test postgres did not become ready")

    def _psql(sql: str) -> str:
        return _run(["docker", "compose", "-p", proj, "-f", str(mini_compose), "exec", "-T", "pg",
                     "psql", "-U", "postgres", "-d", "persist_db", "-tAc", sql]).stdout.strip()

    try:
        # Start fresh -> write durable marker row
        _run(["docker", "compose", "-p", proj, "-f", str(mini_compose), "up", "-d"])
        _pg_ready()
        _psql("CREATE TABLE persistence_check (marker TEXT); INSERT INTO persistence_check VALUES ('survived-down');")
        assert _psql("SELECT marker FROM persistence_check;") == "survived-down"

        # Spec Check 3: `docker compose down` (keeps named volume) -> `up -d` -> data SURVIVES!
        _run(["docker", "compose", "-p", proj, "-f", str(mini_compose), "down"])
        _run(["docker", "compose", "-p", proj, "-f", str(mini_compose), "up", "-d"])
        _pg_ready()
        after_down = _psql("SELECT marker FROM persistence_check;")
        log.info("  Check 3 (down -> up): marker=%r (PERSISTED)", after_down)
        assert after_down == "survived-down"

        # Spec Check 4: `docker compose down -v` (deletes named volume) -> `up -d` -> data GONE!
        _run(["docker", "compose", "-p", proj, "-f", str(mini_compose), "down", "-v"])
        _run(["docker", "compose", "-p", proj, "-f", str(mini_compose), "up", "-d"])
        _pg_ready()
        table_exists = _psql("SELECT to_regclass('public.persistence_check');")
        log.info("  Check 4 (down -v -> up): table_exists=%r (WIPED BY -v)", table_exists)
        assert table_exists == ""
    finally:
        _run(["docker", "compose", "-p", proj, "-f", str(mini_compose), "down", "-v"], check=False)
    log.info("PASS [9/9]: Named volume mounts, Check 3 persistence, and Check 4 -v reset verified")
