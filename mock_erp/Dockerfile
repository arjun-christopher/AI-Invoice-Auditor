# syntax=docker/dockerfile:1.7
# mock-erp: slim Python, no OCR / document dependencies (spec 8.3).
# Build: COMPOSE_BAKE=true docker compose build mock-erp   (tag mock-erp:v2.0.2)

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

# Single-layer venv creation + parallel uv install + tests/headers cleanup:
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    --mount=type=cache,id=uv-cache,target=/root/.cache/uv \
    uv venv /opt/venv \
 && uv pip install --python /opt/venv/bin/python --no-compile -r /tmp/requirements.txt \
 && python -c 'import os, shutil; \
sp = "/opt/venv/lib/python3.11/site-packages"; \
exts = (".pyc", ".pyo", ".a", ".h", ".hpp", ".pxd", ".pyx", ".c", ".cpp", ".pyi"); \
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
    PATH="/opt/venv/bin:$PATH"

ARG APP_UID=10002
RUN groupadd --gid ${APP_UID} app \
 && useradd --no-log-init --uid ${APP_UID} --gid app --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /app

WORKDIR /app
COPY --link --from=python-deps /opt/venv /opt/venv
COPY --link __init__.py models.py db.py main.py ./

USER app
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
