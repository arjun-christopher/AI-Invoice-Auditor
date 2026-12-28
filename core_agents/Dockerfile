# syntax=docker/dockerfile:1.7
# Agent service: LangGraph workflow + FastAPI + folder monitor.
# Build: COMPOSE_BAKE=true docker compose build agent   (tag agent:v2.3.1)

ARG PYTHON_IMAGE=python:3.11.13-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.6.14

FROM ${UV_IMAGE} AS uv

# =============================================================================
# Stage 1: Python dependencies (independent of OS packages, APP_UID, and code)
# =============================================================================
FROM ${PYTHON_IMAGE} AS python-deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_CONCURRENT_DOWNLOADS=16 \
    UV_CONCURRENT_INSTALLS=16

# Single-layer venv creation + parallel uv install + dead-artifact pruning:
#   * --mount=type=bind for uv & core_agents/requirements.txt avoids extra COPY layers
#   * uv venv omits pip/setuptools/wheel (~24 MB saved; not needed at runtime)
#   * --no-compile skips writing ~98 MB of __pycache__/.pyc (PYTHONDONTWRITEBYTECODE=1)
#   * uninstall scipy, scikit-network, networkx, sqlalchemy, langchain-classic, hf-xet:
#     never imported at runtime by our workflow or RAGAS Faithfulness/ContextRelevance/AnswerRelevancy
#   * remove pyarrow Flight/S3 C++ libs (~49 MB, unlinked by pyarrow.lib), litellm proxy static web UI
#     (litellm/proxy/_experimental/out & swagger — keeping litellm.proxy Python modules required by
#     litellm.completion() & exception mapping), non-Bedrock/STS botocore service JSONs (~26 MB),
#     bundled tests/, and C/Cython headers/stubs
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=bind,source=core_agents/requirements.txt,target=/tmp/requirements.txt \
    --mount=type=cache,id=uv-cache,target=/root/.cache/uv \
    uv venv /opt/venv \
 && uv pip install --python /opt/venv/bin/python --no-compile -r /tmp/requirements.txt \
 && /opt/venv/bin/python -c "from fastembed import SparseTextEmbedding; SparseTextEmbedding(model_name='Qdrant/bm25', cache_dir='/opt/venv/share/fastembed_cache')" \
 && chmod -R a+rX /opt/venv/share/fastembed_cache \
 && uv pip uninstall --python /opt/venv/bin/python scipy scikit-network networkx sqlalchemy langchain-classic hf-xet \
 && python -c 'import glob, os, shutil; \
sp = "/opt/venv/lib/python3.11/site-packages"; \
exts = (".pyc", ".pyo", ".a", ".h", ".hpp", ".pxd", ".pyx", ".c", ".cpp", ".pyi"); \
shutil.rmtree(os.path.join(sp, "litellm", "proxy", "_experimental", "out"), ignore_errors=True); \
shutil.rmtree(os.path.join(sp, "litellm", "proxy", "swagger"), ignore_errors=True); \
[os.unlink(p) for pat in ("pyarrow/libarrow_flight*", "pyarrow/_flight*", "pyarrow/libarrow_s3*", "pyarrow/_s3fs*") for p in glob.glob(os.path.join(sp, pat)) if os.path.isfile(p)]; \
bd = os.path.join(sp, "botocore", "data"); \
[shutil.rmtree(os.path.join(bd, n), ignore_errors=True) for n in os.listdir(bd) if os.path.isdir(os.path.join(bd, n)) and not (n.startswith("bedrock") or n == "sts")]; \
[shutil.rmtree(os.path.join(r, d), ignore_errors=True) for r, ds, fs in os.walk(sp) for d in list(ds) if d in ("__pycache__", "tests") and not ds.remove(d)]; \
[os.unlink(os.path.join(r, f)) for r, _, fs in os.walk(sp) for f in fs if f.endswith(exts)]' \
 && /opt/venv/bin/python -c "import litellm, a2a, google.adk, jwt, imap_tools, guardrails, langfuse, prometheus_client; from litellm.litellm_core_utils.prompt_templates.file_id_utils import update_messages_with_model_file_ids; from litellm.integrations.custom_guardrail import is_guardrail_intervention; update_messages_with_model_file_ids([{'role':'user','content':'hi'}], 'bedrock/test', None); is_guardrail_intervention(RuntimeError('x')); from fastembed import SparseTextEmbedding; SparseTextEmbedding(model_name='Qdrant/bm25', cache_dir='/opt/venv/share/fastembed_cache', local_files_only=True); from google.adk.agents import Agent, BaseAgent, LlmAgent, SequentialAgent, LoopAgent; from google.adk.models.lite_llm import LiteLlm; from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams; from guardrails import Guard, Validator"

# =============================================================================
# Stage 2: Runtime (OS packages -> user/dirs -> Python venv -> app source)
# =============================================================================
FROM ${PYTHON_IMAGE} AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    RAGAS_DO_NOT_TRACK=true \
    FASTEMBED_CACHE_PATH=/opt/venv/share/fastembed_cache \
    HOME=/tmp \
    PATH="/opt/venv/bin:$PATH"

# 1) Base OS OCR/PDF binaries + Tesseract language packs in a single fast apt transaction
#    (runs in parallel with Stage 1 python-deps; --force-unsafe-io & --path-exclude skip
#    per-file fsync and doc/man/info writes inside the ephemeral build layer).
#    eng=English, spa=Spanish, deu=German, fra=French, ita=Italian, nld=Dutch. Add more if needed (por, pol).
ARG TESS_LANGS="eng spa deu fra ita nld"
RUN --mount=type=cache,id=apt-cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lib,target=/var/lib/apt,sharing=locked \
    set -eux; \
    rm -f /etc/apt/apt.conf.d/docker-clean; \
    echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache; \
    langs=""; for l in ${TESS_LANGS}; do langs="$langs tesseract-ocr-$l"; done; \
    DEBIAN_FRONTEND=noninteractive apt-get update -qq; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      -o Dpkg::Options::="--force-unsafe-io" \
      -o Dpkg::Options::="--path-exclude=/usr/share/doc/*" \
      -o Dpkg::Options::="--path-exclude=/usr/share/man/*" \
      -o Dpkg::Options::="--path-exclude=/usr/share/info/*" \
      tesseract-ocr poppler-utils ${langs}; \
    tesseract --list-langs

# 2) Unprivileged user + writable data dirs + /app BEFORE COPY --link /opt/venv so
#    useradd & WORKDIR never mount the venv layer; COPY --link stays independently cached.
ARG APP_UID=10001
RUN groupadd --gid ${APP_UID} app \
 && useradd --no-log-init --uid ${APP_UID} --gid app --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /app /data/incoming /data/processed /data/failed /data/metadata /outputs/reports /logs \
 && printf 'enable_metrics=false\nuse_remote_inferencing=false\n' > /tmp/.guardrailsrc \
 && chmod 644 /tmp/.guardrailsrc \
 && chown -R app:app /data /outputs /logs

WORKDIR /app

# 3) Slimmed Python virtual environment built in parallel in Stage 1 (--link is cache-independent of APP_UID).
COPY --link --from=python-deps /opt/venv /opt/venv

# 4) Application source (least volatile -> most volatile; root-owned, read-only for app).
COPY --link config ./config
COPY --link prompts ./prompts
COPY --link integrations ./integrations
COPY --link core_agents ./core_agents
COPY --link mcp_servers ./mcp_servers
COPY --link a2a_servers ./a2a_servers
COPY --link workflows ./workflows
COPY --link api ./api
COPY --link main.py ./

USER app
EXPOSE 8000

# One worker on purpose: the folder monitor is a singleton inside this
# process. Scale the API horizontally only after splitting the monitor
# out (see README "Scalability").
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--log-config", "config/logging.json"]
