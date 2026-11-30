# syntax=docker/dockerfile:1.7
# streamlit-ui: slim Python, Streamlit + HTTP client + Postgres driver (spec 8.3).
# Build: COMPOSE_BAKE=true docker compose build streamlit-ui   (tag streamlit-ui:v2.0.2)

ARG PYTHON_IMAGE=python:3.11.13-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.6.14

FROM ${UV_IMAGE} AS uv

# =============================================================================
# Stage 1: Python dependencies (cached independently of APP_UID and app code)
# =============================================================================
FROM ${PYTHON_IMAGE} AS python-deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_CONCURRENT_DOWNLOADS=16 \
    UV_CONCURRENT_INSTALLS=16

# Single-layer venv creation + parallel uv install + dead-artifact pruning
# (unused pyarrow Flight/S3 libs ~49 MB, pydeck ~23 MB, tests, and C/Cython headers/stubs):
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    --mount=type=cache,id=uv-cache,target=/root/.cache/uv \
    uv venv /opt/venv \
 && uv pip install --python /opt/venv/bin/python --no-compile -r /tmp/requirements.txt \
 && uv pip uninstall --python /opt/venv/bin/python pydeck \
 && python -c 'import glob, os, shutil; \
sp = "/opt/venv/lib/python3.11/site-packages"; \
exts = (".pyc", ".pyo", ".a", ".h", ".hpp", ".pxd", ".pyx", ".c", ".cpp", ".pyi"); \
[os.unlink(p) for pat in ("pyarrow/libarrow_flight*", "pyarrow/_flight*", "pyarrow/libarrow_s3*", "pyarrow/_s3fs*") for p in glob.glob(os.path.join(sp, pat)) if os.path.isfile(p)]; \
[shutil.rmtree(os.path.join(r, d), ignore_errors=True) for r, ds, fs in os.walk(sp) for d in list(ds) if d in ("__pycache__", "tests") and not ds.remove(d)]; \
[os.unlink(os.path.join(r, f)) for r, _, fs in os.walk(sp) for f in fs if f.endswith(exts)]'

# =============================================================================
# Stage 2: Runtime (unprivileged user -> venv -> app source)
# =============================================================================
FROM ${PYTHON_IMAGE} AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    STREAMLIT_SERVER_MAX_UPLOAD_SIZE=50 \
    HOME=/tmp \
    PATH="/opt/venv/bin:$PATH"

ARG APP_UID=10003
RUN groupadd --gid ${APP_UID} app \
 && useradd --no-log-init --uid ${APP_UID} --gid app --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /app

WORKDIR /app
COPY --link --from=python-deps /opt/venv /opt/venv
COPY --link .streamlit ./.streamlit
COPY --link lib ./lib
COPY --link pages ./pages
COPY --link Dashboard.py ./

USER app
EXPOSE 8501
# Must bind 0.0.0.0, not localhost, or it is unreachable from the host.
CMD ["streamlit", "run", "Dashboard.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", "--server.maxUploadSize=50"]
