"""Real-Time Observability Facade (Langfuse Cloud OTel + Prometheus Metrics).

Provides a single, fail-open instrumentation layer for the AI Invoice Auditor:
  * **Langfuse SDK v5 (OpenTelemetry-native):** end-to-end distributed traces across
    LangGraph nodes, A2A protocol calls, Google ADK specialists, FastMCP tools,
    RAI guardrails, mock-erp HTTP lookups, and LiteLLM (Bedrock / Ollama) generations,
    with online quality scores (RAGAS Triad, translation confidence, guardrail verdicts,
    and HITL reviewer decisions).
  * **Privacy-first masking:** strips secrets/credentials (AWS keys, DSNs, Bearer
    tokens, Langfuse/Lakera keys) and optionally masks PII (IBAN, SSN, personal
    email/phone while preserving business IDs ``INV-*``, ``PO-*``, ``VEND-*``,
    ``SKU-*``) before any payload leaves the container.
  * **Prometheus ``/metrics``:** lightweight RED + AI Golden Signals metrics exposed
    for Prometheus & Grafana scraping with zero high-cardinality labels.
  * **Strict fail-open guarantee:** if ``LANGFUSE_ENABLED=false``, keys are unset,
    or Langfuse Cloud is unreachable, every helper degrades silently to a zero-overhead
    no-op without ever failing startup, ``/health``, invoice processing, or Q&A.
"""
from __future__ import annotations

import contextvars
import logging
import re
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from config.config import get_settings
from config.logging_utils import sanitize_log_message

log = logging.getLogger("observability")

_RELEASE = "agent:v2.3.1"
_MAX_FIELD_CHARS = 16_384
_MAX_MASK_DEPTH = 8
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
# Routine background polling / protocol discovery spans that create noisy standalone TOOL traces.
_SUPPRESSED_SPAN_NAMES = frozenset({
    "doc.scan_incoming",
    "mcp.doc.scan_incoming",
    "rag.get_index_stats",
    "mcp.rag.get_index_stats",
    "tools/list",
    "prompts/list",
})
_ACTIVE_GUARDRAIL_SPAN: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "active_guardrail_span",
    default=None,
)

_lock = threading.Lock()
_initialized = False
_langfuse_client: Any = None
_langfuse_active = False
_langfuse_error: str | None = None
_flush_lock = threading.Lock()
_flush_in_progress = False
_flush_pending = False
_stats: dict[str, int] = {
    "traces_started": 0,
    "spans_started": 0,
    "generations_started": 0,
    "scores_recorded": 0,
    "export_errors": 0,
}

# ---------------------------------------------------------------------------
# Prometheus Metrics Registry (isolated registry — safe across test reloads)
# ---------------------------------------------------------------------------
try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        CollectorRegistry,
        Counter,
        Histogram,
        generate_latest,
    )

    _PROM_AVAILABLE = True
    _METRICS_REGISTRY = CollectorRegistry(auto_describe=True)

    _HTTP_REQUESTS = Counter(
        "invoice_auditor_http_requests_total",
        "Total HTTP requests handled by service, method, normalized route, and status class.",
        ["service", "method", "route", "status_class"],
        registry=_METRICS_REGISTRY,
    )
    _HTTP_DURATION = Histogram(
        "invoice_auditor_http_request_duration_seconds",
        "HTTP request duration in seconds.",
        ["service", "method", "route"],
        buckets=(0.005, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
        registry=_METRICS_REGISTRY,
    )
    _INVOICES_PROCESSED = Counter(
        "invoice_auditor_invoices_processed_total",
        "Total invoice workflow completions by status, recommendation, and source language.",
        ["status", "recommendation", "source_language"],
        registry=_METRICS_REGISTRY,
    )
    _STAGE_DURATION = Histogram(
        "invoice_auditor_invoice_stage_duration_seconds",
        "Duration of individual LangGraph workflow node stages in seconds.",
        ["stage"],
        buckets=(0.01, 0.05, 0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
        registry=_METRICS_REGISTRY,
    )
    _LLM_CALLS = Counter(
        "invoice_auditor_llm_calls_total",
        "Total LLM and embedding calls by task tier, served model, provider, outcome, and failover.",
        ["task", "model_served", "provider", "outcome", "failover"],
        registry=_METRICS_REGISTRY,
    )
    _LLM_TOKENS = Counter(
        "invoice_auditor_llm_tokens_total",
        "Total LLM tokens consumed by task tier, served model, and direction (input/output).",
        ["task", "model_served", "direction"],
        registry=_METRICS_REGISTRY,
    )
    _LLM_COST_USD = Counter(
        "invoice_auditor_llm_cost_usd_total",
        "Estimated cumulative LLM cost in USD by task tier, served model, and provider.",
        ["task", "model_served", "provider"],
        registry=_METRICS_REGISTRY,
    )
    _LLM_DURATION = Histogram(
        "invoice_auditor_llm_duration_seconds",
        "LLM and embedding call latency in seconds.",
        ["task", "model_served"],
        buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 45.0, 90.0),
        registry=_METRICS_REGISTRY,
    )
    _RAG_QUERIES = Counter(
        "invoice_auditor_rag_queries_total",
        "Total Audit Assistant queries by route, answer source, cache hit, and confidence flag.",
        ["route", "answer_source", "cache_hit", "low_confidence"],
        registry=_METRICS_REGISTRY,
    )
    _RAG_SCORES = Histogram(
        "invoice_auditor_rag_reflection_score",
        "RAGAS reflection quality scores (0.0 to 1.0).",
        ["metric"],
        buckets=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 1.0),
        registry=_METRICS_REGISTRY,
    )
    _PROTOCOL_CALLS = Counter(
        "invoice_auditor_protocol_calls_total",
        "Total FastMCP and A2A protocol calls by protocol, target, and status.",
        ["protocol", "target", "status"],
        registry=_METRICS_REGISTRY,
    )
    _GUARDRAIL_CHECKS = Counter(
        "invoice_auditor_guardrail_checks_total",
        "Total Responsible AI (RAI) guardrail checks by stage, decision, and detector.",
        ["stage", "decision", "detector"],
        registry=_METRICS_REGISTRY,
    )
    _HITL_DECISIONS = Counter(
        "invoice_auditor_hitl_decisions_total",
        "Total Human-in-the-Loop (HITL) reviewer decisions by action.",
        ["action"],
        registry=_METRICS_REGISTRY,
    )
    _LANGFUSE_EXPORTS = Counter(
        "invoice_auditor_langfuse_exports_total",
        "Langfuse telemetry export operations by kind and outcome.",
        ["kind", "outcome"],
        registry=_METRICS_REGISTRY,
    )
except Exception:  # pragma: no cover - optional in stripped environments
    _PROM_AVAILABLE = False
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"
    _METRICS_REGISTRY = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Privacy Masking & Sanitization (Secrets + PII + Size Caps)
# ---------------------------------------------------------------------------
def _capture_mode() -> str:
    """Read ``LANGFUSE_CAPTURE_CONTENT`` from settings, defaulting to ``'masked'`` if unset or invalid."""
    try:
        mode = (get_settings().LANGFUSE_CAPTURE_CONTENT or "masked").strip().lower()
    except Exception:  # noqa: BLE001
        mode = "masked"
    if mode not in ("masked", "metadata_only", "full"):
        return "masked"
    return mode


def _mask_string(value: str, *, mode: str) -> str:
    """Sanitize a string according to ``mode`` (``metadata_only``, ``masked``, or ``full``).

    Redacts secrets/credentials, optionally masks PII while retaining business
    IDs when ``mode == 'masked'``, and truncates values exceeding ``_MAX_FIELD_CHARS``.
    """
    if mode == "metadata_only":
        return f"[REDACTED: metadata_only len={len(value)}]"
    cleaned = sanitize_log_message(value)
    try:
        from integrations.guardrails.local_scanners import scan_and_mask_pii, scan_and_redact_secrets

        cleaned, _, _ = scan_and_redact_secrets(cleaned, location="observability")
        if mode == "masked":
            cleaned, _, _ = scan_and_mask_pii(
                cleaned,
                mask=True,
                allow_business_ids=True,
                location="observability",
            )
    except Exception:  # noqa: BLE001
        pass
    if len(cleaned) > _MAX_FIELD_CHARS:
        cleaned = f"{cleaned[:_MAX_FIELD_CHARS]}...[truncated {len(cleaned) - _MAX_FIELD_CHARS} chars]"
    return cleaned


def mask_observability_payload(
    *,
    data: Any,
    mode: str | None = None,
    _depth: int = 0,
    **_: Any,
) -> Any:
    """Langfuse ``mask`` callback & payload sanitizer.

    Compatible with Langfuse SDK v5 ``mask=`` signature (``mask(data=...)``)
    and safe for recursive dicts, lists, tuples, and strings.
    """
    eff_mode = mode or _capture_mode()
    if data is None or isinstance(data, (bool, int, float)):
        return data
    if isinstance(data, str):
        return _mask_string(data, mode=eff_mode)
    if _depth >= _MAX_MASK_DEPTH:
        return _mask_string(str(data), mode=eff_mode)
    if isinstance(data, dict):
        if eff_mode == "metadata_only":
            return {"_redacted": "metadata_only", "_keys": sorted(str(k) for k in data.keys())[:25]}
        return {
            str(k): mask_observability_payload(data=v, mode=eff_mode, _depth=_depth + 1)
            for k, v in data.items()
        }
    if isinstance(data, (list, tuple)):
        if eff_mode == "metadata_only":
            return f"[REDACTED: metadata_only items={len(data)}]"
        capped = list(data[:100])
        return [mask_observability_payload(data=item, mode=eff_mode, _depth=_depth + 1) for item in capped]
    return _mask_string(str(data), mode=eff_mode)


def _normalize_trace_id(candidate: str | None) -> str:
    """Return a valid 32-char lowercase hex OTel/Langfuse trace_id."""
    raw = (candidate or "").strip().lower().replace("-", "")
    if _HEX32_RE.match(raw):
        return raw
    return uuid.uuid4().hex


def _stringify_attr_metadata(meta: dict[str, Any] | None) -> dict[str, str]:
    """Langfuse v5 propagate_attributes expects string metadata values (<=200 chars)."""
    if not meta:
        return {}
    out: dict[str, str] = {}
    for k, v in meta.items():
        if v is None or v == "":
            continue
        key = str(k)[:64]
        val = sanitize_log_message(str(v))[:200]
        if val:
            out[key] = val
    return out


def _provider_from_model(model: str) -> str:
    """Infer a low-cardinality provider label (``bedrock``, ``ollama``, prefix, or ``unknown``)."""
    low = (model or "").strip().lower()
    if low.startswith("bedrock/") or any(k in low for k in ("amazon.", "anthropic.", "cohere.", "meta.", "mistral.", "us.", "eu.")):
        return "bedrock"
    if low.startswith(("ollama_chat/", "ollama/")):
        return "ollama"
    if "/" in low:
        return low.split("/", 1)[0]
    return "unknown"


def normalize_http_route(path: str) -> str:
    """Collapse UUIDs and numeric/code path segments to keep Prometheus label cardinality bounded."""
    if not path:
        return "/"
    p = re.sub(r"/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "/{id}", path)
    p = re.sub(r"/(?:po|vendor|sku)/[^/]+", lambda m: f"/{m.group(0).split('/')[1]}/{{code}}", p)
    p = re.sub(r"/pages/\d+", "/pages/{n}", p)
    p = re.sub(r"/reports/\d+", "/reports/{v}", p)
    p = re.sub(r"/accounts/[^/]+", "/accounts/{id}", p)
    p = re.sub(r"/messages/.+", "/messages/{source_id}", p)
    return p[:80]


# ---------------------------------------------------------------------------
# Lifecycle: Init / Shutdown / Health
# ---------------------------------------------------------------------------
def _langfuse_mask(*, data: Any, **kwargs: Any) -> Any:
    """Adapter matching Langfuse SDK v5 ``MaskFunction`` protocol strictly."""
    del kwargs
    return mask_observability_payload(data=data)


def _should_export_span(span: Any) -> bool:
    """Apply Langfuse's default OTel span filter while dropping background polling/stats noise."""
    name = str(getattr(span, "name", "") or "").strip()
    if (
        name in _SUPPRESSED_SPAN_NAMES
        or name.endswith("doc.scan_incoming")
        or name.endswith("rag.get_index_stats")
    ):
        return False
    attrs = getattr(span, "attributes", None)
    if attrs is not None and (isinstance(attrs, dict) or hasattr(attrs, "get")):
        tool_name = str(attrs.get("gen_ai.tool.name") or attrs.get("mcp.tool") or "").strip()
        if tool_name in _SUPPRESSED_SPAN_NAMES:
            return False
    if hasattr(span, "attributes") and hasattr(span, "instrumentation_scope"):
        try:
            from langfuse._client.span_processor import is_default_export_span

            return bool(is_default_export_span(span))
        except Exception:  # noqa: BLE001
            return True
    return True


def init_observability(*, force: bool = False) -> bool:
    """Initialize Langfuse Cloud OTel client (fail-open; never raises)."""
    global _initialized, _langfuse_client, _langfuse_active, _langfuse_error
    with _lock:
        if _initialized and not force:
            return _langfuse_active
        _initialized = True
        _langfuse_client = None
        _langfuse_active = False
        _langfuse_error = None

        try:
            s = get_settings()
        except Exception as exc:  # noqa: BLE001
            _langfuse_error = f"settings_error: {type(exc).__name__}"
            return False

        if not s.LANGFUSE_ENABLED:
            log.info("event=observability_disabled reason=LANGFUSE_ENABLED_false metrics_enabled=%s", s.METRICS_ENABLED)
            return False

        pk = (s.LANGFUSE_PUBLIC_KEY or "").strip()
        sk = s.LANGFUSE_SECRET_KEY.get_secret_value().strip() if s.LANGFUSE_SECRET_KEY else ""
        if not pk or not sk:
            log.info(
                "event=observability_noop reason=langfuse_keys_unset base_url=%s metrics_enabled=%s",
                s.LANGFUSE_BASE_URL,
                s.METRICS_ENABLED,
            )
            return False

        try:
            from langfuse import Langfuse

            base_url = (s.LANGFUSE_BASE_URL or "https://cloud.langfuse.com").strip().rstrip("/")
            _langfuse_client = Langfuse(
                public_key=pk,
                secret_key=sk,
                base_url=base_url,
                environment=s.LANGFUSE_ENVIRONMENT or "development",
                release=_RELEASE,
                sample_rate=float(s.LANGFUSE_SAMPLE_RATE),
                timeout=int(s.LANGFUSE_TIMEOUT_SECONDS),
                mask=_langfuse_mask,
                should_export_span=_should_export_span,
                tracing_enabled=True,
            )
            _langfuse_active = True
            log.info(
                "event=observability_ready provider=langfuse base_url=%s environment=%s capture_content=%s sample_rate=%.2f metrics_enabled=%s",
                base_url,
                s.LANGFUSE_ENVIRONMENT,
                _capture_mode(),
                float(s.LANGFUSE_SAMPLE_RATE),
                s.METRICS_ENABLED,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _langfuse_client = None
            _langfuse_active = False
            _langfuse_error = f"{type(exc).__name__}: {exc}"
            log.warning("event=observability_degraded reason=%s", _langfuse_error)
            return False


def _do_flush(client: Any) -> None:
    """Invoke ``client.flush()`` fail-open so export glitches never impact request handling."""
    try:
        client.flush()
    except Exception:  # noqa: BLE001
        _record_export_error("flush")
        log.debug("langfuse flush failed", exc_info=True)


def flush_observability(*, block: bool = False) -> None:
    """Flush pending Langfuse spans immediately (non-blocking daemon flush by default).

    Coalesces concurrent flush requests onto a single background worker thread for the real
    OTel SDK so completed traces appear promptly in Langfuse Cloud without adding HTTP latency.
    """
    global _flush_in_progress, _flush_pending
    client = _get_client()
    if client is None or not hasattr(client, "flush"):
        return
    if block or not hasattr(client, "_get_current_otel_span"):
        _do_flush(client)
        return

    with _flush_lock:
        if _flush_in_progress:
            _flush_pending = True
            return
        _flush_in_progress = True

    def _worker() -> None:
        global _flush_in_progress, _flush_pending
        try:
            while True:
                c = _get_client()
                if c is not None and hasattr(c, "flush"):
                    _do_flush(c)
                with _flush_lock:
                    if _flush_pending:
                        _flush_pending = False
                        continue
                    _flush_in_progress = False
                    return
        except Exception:  # noqa: BLE001
            with _flush_lock:
                _flush_in_progress = False
                _flush_pending = False

    threading.Thread(target=_worker, name="langfuse-flush", daemon=True).start()


def shutdown_observability() -> None:
    """Flush pending Langfuse spans and shut down cleanly on application exit."""
    global _langfuse_client, _langfuse_active, _initialized
    with _lock:
        client = _langfuse_client
        _langfuse_client = None
        _langfuse_active = False
        _initialized = False
    if client is not None:
        try:
            client.flush()
        except Exception:  # noqa: BLE001
            log.debug("langfuse flush failed on shutdown", exc_info=True)
        try:
            client.shutdown()
        except Exception:  # noqa: BLE001
            log.debug("langfuse shutdown failed", exc_info=True)


def reset_observability_for_tests(*, client: Any = None, active: bool = False) -> None:
    """Inject a mock Langfuse client or reset state cleanly in unit tests."""
    global _initialized, _langfuse_client, _langfuse_active, _langfuse_error
    with _lock:
        _initialized = bool(active or client is not None)
        _langfuse_client = client
        _langfuse_active = bool(active and client is not None)
        _langfuse_error = None
        for k in _stats:
            _stats[k] = 0


def _get_client() -> Any:
    """Lazily initialize observability on first use and return the active Langfuse client or ``None``."""
    if not _initialized:
        init_observability()
    return _langfuse_client if _langfuse_active else None


def is_langfuse_active() -> bool:
    """Return ``True`` when the Langfuse client is initialized and actively exporting."""
    return _get_client() is not None


def observability_health() -> dict[str, Any]:
    """Return a non-sensitive operational summary for ``/health`` and ``/admin/observability-status``."""
    try:
        s = get_settings()
        enabled_flag = bool(s.LANGFUSE_ENABLED)
        pk_set = bool((s.LANGFUSE_PUBLIC_KEY or "").strip())
        sk_set = bool(s.LANGFUSE_SECRET_KEY and s.LANGFUSE_SECRET_KEY.get_secret_value().strip())
        base_url = (s.LANGFUSE_BASE_URL or "https://cloud.langfuse.com").strip().rstrip("/")
        env_name = s.LANGFUSE_ENVIRONMENT
        sample_rate = float(s.LANGFUSE_SAMPLE_RATE)
        metrics_enabled = bool(s.METRICS_ENABLED)
    except Exception:  # noqa: BLE001
        enabled_flag = False
        pk_set = False
        sk_set = False
        base_url = "https://cloud.langfuse.com"
        env_name = "development"
        sample_rate = 1.0
        metrics_enabled = True

    active = is_langfuse_active()
    mode = "langfuse_cloud" if active else ("disabled" if not enabled_flag else "noop_unconfigured")
    if _langfuse_error:
        mode = "degraded_noop"

    with _lock:
        snap = dict(_stats)

    return {
        "enabled": active,
        "ready": True,  # fail-open: observability never degrades core service readiness
        "mode": mode,
        "langfuse_enabled_flag": enabled_flag,
        "langfuse_configured": bool(pk_set and sk_set),
        "langfuse_base_url": base_url,
        "environment": env_name,
        "release": _RELEASE,
        "capture_content": _capture_mode(),
        "sample_rate": sample_rate,
        "metrics_enabled": metrics_enabled and _PROM_AVAILABLE,
        "metrics_endpoint": "/metrics" if (metrics_enabled and _PROM_AVAILABLE) else None,
        "active_traces_exported": snap["traces_started"],
        "spans_recorded": snap["spans_started"],
        "generations_recorded": snap["generations_started"],
        "scores_recorded": snap["scores_recorded"],
        "export_errors": snap["export_errors"],
        "last_error": _langfuse_error,
    }


def _has_active_span_for(client: Any) -> bool:
    """Return True when an active OTel span exists for ``client`` (or for non-OTel test doubles).

    Langfuse SDK v5 logs a warning inside ``_get_current_otel_span()`` whenever
    ``get_current_trace_id()`` or ``score_current_trace()`` is called outside an active
    OpenTelemetry span (such as right before opening a root ``start_trace()``). Checking
    ``opentelemetry.trace.get_current_span()`` first avoids spurious warnings while keeping
    full trace correlation once a span is open.
    """
    if not hasattr(client, "_get_current_otel_span"):
        return True
    try:
        from opentelemetry import trace as otel_trace_api

        span = otel_trace_api.get_current_span()
        return span is not None and span is not otel_trace_api.INVALID_SPAN
    except Exception:  # noqa: BLE001
        return True


def parse_traceparent(traceparent: str | None) -> tuple[str | None, str | None]:
    """Extract validated ``(trace_id, parent_span_id)`` from a W3C ``traceparent`` header."""
    if not traceparent:
        return None, None
    parts = traceparent.strip().lower().split("-")
    if len(parts) < 3:
        return None, None
    tid = parts[1].replace("-", "")
    sid = parts[2].replace("-", "")
    valid_tid = tid if (_HEX32_RE.match(tid) and tid != "0" * 32) else None
    valid_sid = sid if (_HEX16_RE.match(sid) and sid != "0" * 16) else None
    return valid_tid, valid_sid


def current_traceparent(fallback: str | None = None) -> str:
    """Return a W3C ``traceparent`` bound to the active OTel span's real ``(trace_id, span_id)``.

    Falls back to ``fallback``, then active ``A2ACorrelation.traceparent``, then a fresh header.
    """
    try:
        from opentelemetry import trace as otel_trace_api

        span = otel_trace_api.get_current_span()
        if span is not None and span is not otel_trace_api.INVALID_SPAN:
            sctx = span.get_span_context()
            if sctx is not None and getattr(sctx, "is_valid", False):
                tid = f"{sctx.trace_id:032x}"
                sid = f"{sctx.span_id:016x}"
                if tid != "0" * 32 and sid != "0" * 16:
                    return f"00-{tid}-{sid}-01"
    except Exception:  # noqa: BLE001
        pass
    if fallback and parse_traceparent(fallback)[0]:
        return fallback.strip()
    try:
        from a2a_servers.common.telemetry import get_current_correlation

        return get_current_correlation().traceparent
    except Exception:  # noqa: BLE001
        return f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-01"


def _has_active_exported_span(client: Any) -> bool:
    """Return True only when an active OTel span exists AND will actually be exported to Langfuse.

    Prevents server entry spans (``a2a.server.*``, ``mcp.*``) from parenting under unexported
    framework spans (e.g., FastAPI ``POST /a2a/v1/*`` or FastMCP ``tools/call``), which would
    otherwise break parentObservationId links across HTTP hops.
    """
    if not hasattr(client, "_get_current_otel_span"):
        return True
    try:
        from opentelemetry import trace as otel_trace_api

        span = otel_trace_api.get_current_span()
        if span is None or span is otel_trace_api.INVALID_SPAN:
            return False
        if not span.is_recording():
            return False
        return _should_export_span(span)
    except Exception:  # noqa: BLE001
        return True


def _resolve_remote_trace_context(
    client: Any,
    *,
    traceparent: str | None = None,
    trace_id: str | None = None,
    parent_span_id: str | None = None,
) -> dict[str, str] | None:
    """Build Langfuse ``trace_context`` when starting a span across an HTTP/async boundary."""
    if _has_active_exported_span(client):
        return None
    tp = traceparent
    if not tp and not trace_id:
        try:
            from a2a_servers.common.telemetry import get_current_correlation

            tp = get_current_correlation().traceparent
        except Exception:  # noqa: BLE001
            tp = None
    tp_tid, tp_sid = parse_traceparent(tp)
    eff_tid = (trace_id or "").strip().lower().replace("-", "")
    if not _HEX32_RE.match(eff_tid) or eff_tid == "0" * 32:
        eff_tid = tp_tid or ""
    if not eff_tid:
        return None
    eff_sid = (parent_span_id or "").strip().lower().replace("-", "")
    if not _HEX16_RE.match(eff_sid) or eff_sid == "0" * 16:
        eff_sid = tp_sid or ""
    tc: dict[str, str] = {"trace_id": eff_tid}
    if eff_sid:
        tc["parent_span_id"] = eff_sid
    return tc


def get_current_trace_id() -> str:
    """Return the active trace_id from Langfuse OTel context or A2A/HTTP correlation context."""
    client = _get_client()
    if client is not None and _has_active_span_for(client):
        try:
            tid = client.get_current_trace_id()
            if tid:
                return str(tid)
        except Exception:  # noqa: BLE001
            pass
    try:
        from a2a_servers.common.telemetry import get_current_correlation

        return _normalize_trace_id(get_current_correlation().trace_id)
    except Exception:  # noqa: BLE001
        return uuid.uuid4().hex


def get_trace_url(trace_id: str | None = None) -> str | None:
    """Return a clickable Langfuse Cloud trace URL when Langfuse is active."""
    client = _get_client()
    if client is None:
        return None
    tid = trace_id or get_current_trace_id()
    if not tid:
        return None
    try:
        url = client.get_trace_url(trace_id=tid)
        if url:
            return str(url)
    except Exception:  # noqa: BLE001
        pass
    try:
        base = (get_settings().LANGFUSE_BASE_URL or "https://cloud.langfuse.com").strip().rstrip("/")
        return f"{base}/trace/{tid}"
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Observation Handle & Context Managers (Traces, Spans, Generations)
# ---------------------------------------------------------------------------
class ObservationHandle:
    """Safe wrapper over a Langfuse v5 span/generation (works identically in no-op mode)."""

    def __init__(self, obs: Any, *, trace_id: str) -> None:
        """Bind a Langfuse observation object (or ``None`` in no-op mode) and its ``trace_id``."""
        self._obs = obs
        self.trace_id = trace_id

    def update(
        self,
        *,
        input_data: Any = None,
        output: Any = None,
        metadata: dict[str, Any] | None = None,
        level: str | None = None,
        status_message: str | None = None,
        model: str | None = None,
        usage_details: dict[str, int] | None = None,
        cost_details: dict[str, float] | None = None,
        **extra: Any,
    ) -> None:
        """Mask provided payloads and forward non-empty fields to the underlying observation."""
        if self._obs is None:
            return
        kw: dict[str, Any] = {}
        if input_data is not None:
            kw["input"] = mask_observability_payload(data=input_data)
        if output is not None:
            kw["output"] = mask_observability_payload(data=output)
        if metadata is not None:
            kw["metadata"] = mask_observability_payload(data=metadata)
        if level is not None:
            kw["level"] = level
        if status_message is not None:
            kw["status_message"] = sanitize_log_message(str(status_message))[:500]
        if model is not None:
            kw["model"] = model
        if usage_details is not None:
            kw["usage_details"] = usage_details
        if cost_details is not None:
            kw["cost_details"] = cost_details
        kw.update(extra)
        if not kw:
            return
        try:
            self._obs.update(**kw)
        except Exception:  # noqa: BLE001
            _record_export_error("update")

    def set_error(self, exc: BaseException) -> None:
        """Mark the observation with ``level='ERROR'`` and the formatted exception summary."""
        self.update(level="ERROR", status_message=f"{type(exc).__name__}: {exc}")

    def finish_generation(
        self,
        *,
        served_model: str,
        output: Any = None,
        usage: dict[str, int] | None = None,
        cost_usd: float | None = None,
        failover: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record final model, inferred provider, failover flag, usage, output, and optional USD cost."""
        meta = dict(metadata or {})
        meta["model_served"] = served_model
        meta["provider"] = _provider_from_model(served_model)
        meta["failover"] = bool(failover)
        cost_details = {"total": round(float(cost_usd), 8)} if (cost_usd is not None and cost_usd > 0) else None
        self.update(
            model=served_model,
            output=output,
            usage_details=usage or None,
            cost_details=cost_details,
            metadata=meta,
        )


def _record_export_error(kind: str) -> None:
    """Increment the in-process and Prometheus Langfuse export error counters for ``kind``."""
    with _lock:
        _stats["export_errors"] += 1
    if _PROM_AVAILABLE:
        try:
            _LANGFUSE_EXPORTS.labels(kind=kind, outcome="error").inc()
        except Exception:  # noqa: BLE001
            pass


def _is_graph_bubble_up(exc: BaseException) -> bool:
    """LangGraph GraphInterrupt / GraphBubbleUp is a normal HITL pause, not an error."""
    cls_names = {c.__name__ for c in type(exc).__mro__}
    return "GraphBubbleUp" in cls_names or "GraphInterrupt" in cls_names


@contextmanager
def start_trace(
    name: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    input_data: Any = None,
    as_type: str = "agent",
    trace_id: str | None = None,
) -> Iterator[ObservationHandle]:
    """Open a root Langfuse trace bound to the active W3C ``trace_id`` & session attributes."""
    eff_trace_id = _normalize_trace_id(trace_id or get_current_trace_id())
    client = _get_client()
    if client is None:
        yield ObservationHandle(None, trace_id=eff_trace_id)
        return

    with _lock:
        _stats["traces_started"] += 1
    if _PROM_AVAILABLE:
        try:
            _LANGFUSE_EXPORTS.labels(kind="trace", outcome="ok").inc()
        except Exception:  # noqa: BLE001
            pass

    masked_in = mask_observability_payload(data=input_data) if input_data is not None else None
    masked_meta = mask_observability_payload(data=metadata) if metadata else None

    # Open root observation and attach propagated trace/session/user/tag attributes
    obs_cm = None
    attr_cm = None
    obs = None
    otel_ctx_token = None
    try:
        from langfuse import propagate_attributes

        # When starting a fresh root trace (no caller-supplied trace_id) on the real OTel SDK,
        # detach any unexported FastAPI HTTP span and omit trace_context so Langfuse creates a
        # genuine root observation (parentObservationId=None, isRootObservation=True).
        is_real_otel_client = hasattr(client, "_get_current_otel_span")
        use_clean_root = trace_id is None and is_real_otel_client
        if use_clean_root:
            try:
                from opentelemetry import context as otel_context

                otel_ctx_token = otel_context.attach(otel_context.Context())
            except Exception:  # noqa: BLE001
                otel_ctx_token = None

        obs_kw: dict[str, Any] = {
            "name": name,
            "as_type": as_type,
            "input": masked_in,
            "metadata": masked_meta,
        }
        if not use_clean_root:
            obs_kw["trace_context"] = {"trace_id": eff_trace_id}
        obs_cm = client.start_as_current_observation(**obs_kw)
        obs = obs_cm.__enter__()
        if use_clean_root:
            real_tid = getattr(obs, "trace_id", None)
            if not real_tid and _has_active_span_for(client):
                real_tid = client.get_current_trace_id()
            if real_tid:
                eff_trace_id = _normalize_trace_id(str(real_tid))
        attr_kw: dict[str, Any] = {"trace_name": name}
        if session_id:
            attr_kw["session_id"] = str(session_id)[:200]
        if user_id:
            attr_kw["user_id"] = str(user_id)[:200]
        if tags:
            attr_kw["tags"] = [str(t)[:64] for t in tags if t]
        str_meta = _stringify_attr_metadata(metadata)
        if str_meta:
            attr_kw["metadata"] = str_meta
        try:
            attr_kw["environment"] = get_settings().LANGFUSE_ENVIRONMENT
        except Exception:  # noqa: BLE001
            pass
        attr_cm = propagate_attributes(**attr_kw)
        attr_cm.__enter__()
    except Exception:  # noqa: BLE001
        _record_export_error("trace")
        obs = None
        if attr_cm is not None:
            try:
                attr_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            attr_cm = None
        if obs_cm is not None:
            try:
                obs_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            obs_cm = None
        if otel_ctx_token is not None:
            try:
                from opentelemetry import context as otel_context

                otel_context.detach(otel_ctx_token)
            except Exception:  # noqa: BLE001
                pass
            otel_ctx_token = None

    handle = ObservationHandle(obs, trace_id=eff_trace_id)
    try:
        yield handle
    except BaseException as exc:
        if not _is_graph_bubble_up(exc):
            handle.set_error(exc)
        raise
    finally:
        if attr_cm is not None:
            try:
                attr_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        if obs_cm is not None:
            try:
                obs_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        if otel_ctx_token is not None:
            try:
                from opentelemetry import context as otel_context

                otel_context.detach(otel_ctx_token)
            except Exception:  # noqa: BLE001
                pass
        if obs_cm is not None:
            flush_observability()


def _attach_remote_child_baggage(trace_id: str) -> Any:
    """Attach Langfuse's ``langfuse_trace_id`` OTel baggage so remote child spans aren't marked as roots."""
    try:
        from opentelemetry import baggage as otel_baggage
        from opentelemetry import context as otel_context

        ctx = otel_baggage.set_baggage("langfuse_trace_id", trace_id.lower())
        return otel_context.attach(ctx)
    except Exception:  # noqa: BLE001
        return None


def _detach_otel_context(token: Any) -> None:
    """Safely detach an OpenTelemetry context token if present."""
    if token is None:
        return
    try:
        from opentelemetry import context as otel_context

        otel_context.detach(token)
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def start_span(
    name: str,
    *,
    as_type: str = "span",
    input_data: Any = None,
    metadata: dict[str, Any] | None = None,
    traceparent: str | None = None,
    trace_id: str | None = None,
    parent_span_id: str | None = None,
) -> Iterator[ObservationHandle]:
    """Open a child Langfuse span (``span``, ``agent``, ``tool``, ``chain``, ``retriever``, ``evaluator``, ``guardrail``)."""
    tid = get_current_trace_id()
    client = _get_client()
    if client is None:
        yield ObservationHandle(None, trace_id=tid)
        return

    with _lock:
        _stats["spans_started"] += 1

    obs_cm = None
    obs = None
    baggage_token = None
    try:
        remote_tc = _resolve_remote_trace_context(
            client,
            traceparent=traceparent,
            trace_id=trace_id,
            parent_span_id=parent_span_id,
        )
        if remote_tc and remote_tc.get("trace_id"):
            tid = remote_tc["trace_id"]
        obs_kw: dict[str, Any] = {
            "name": name,
            "as_type": as_type,
            "input": mask_observability_payload(data=input_data) if input_data is not None else None,
            "metadata": mask_observability_payload(data=metadata) if metadata else None,
        }
        if remote_tc is not None:
            obs_kw["trace_context"] = remote_tc
            baggage_token = _attach_remote_child_baggage(tid)
        obs_cm = client.start_as_current_observation(**obs_kw)
        obs = obs_cm.__enter__()
    except Exception:  # noqa: BLE001
        _record_export_error("span")
        obs = None
        obs_cm = None
        _detach_otel_context(baggage_token)
        baggage_token = None

    handle = ObservationHandle(obs, trace_id=tid)
    try:
        yield handle
    except BaseException as exc:
        if not _is_graph_bubble_up(exc):
            handle.set_error(exc)
        raise
    finally:
        if obs_cm is not None:
            try:
                obs_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        _detach_otel_context(baggage_token)


@contextmanager
def start_generation(
    name: str,
    *,
    model: str,
    as_type: str = "generation",
    input_data: Any = None,
    metadata: dict[str, Any] | None = None,
    model_parameters: dict[str, Any] | None = None,
    traceparent: str | None = None,
) -> Iterator[ObservationHandle]:
    """Open a Langfuse ``generation`` or ``embedding`` observation capturing model, tokens, and cost."""
    tid = get_current_trace_id()
    client = _get_client()
    if client is None:
        yield ObservationHandle(None, trace_id=tid)
        return

    with _lock:
        _stats["generations_started"] += 1

    obs_cm = None
    obs = None
    try:
        clean_params = {
            str(k): v
            for k, v in (model_parameters or {}).items()
            if v is not None and isinstance(v, (str, int, float, bool))
        }
        remote_tc = _resolve_remote_trace_context(client, traceparent=traceparent)
        if remote_tc and remote_tc.get("trace_id"):
            tid = remote_tc["trace_id"]
        obs_kw: dict[str, Any] = {
            "name": name,
            "as_type": as_type,
            "model": model,
            "input": mask_observability_payload(data=input_data) if input_data is not None else None,
            "metadata": mask_observability_payload(data=metadata) if metadata else None,
            "model_parameters": clean_params or None,
        }
        if remote_tc is not None:
            obs_kw["trace_context"] = remote_tc
        obs_cm = client.start_as_current_observation(**obs_kw)
        obs = obs_cm.__enter__()
    except Exception:  # noqa: BLE001
        _record_export_error("generation")
        obs = None
        obs_cm = None

    handle = ObservationHandle(obs, trace_id=tid)
    try:
        yield handle
    except BaseException as exc:
        handle.set_error(exc)
        raise
    finally:
        if obs_cm is not None:
            try:
                obs_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Online Evaluation & Feedback Scores
# ---------------------------------------------------------------------------
def record_score(
    name: str,
    value: float | int | bool | str,
    *,
    data_type: str | None = None,
    comment: str | None = None,
    metadata: dict[str, Any] | None = None,
    trace_id: str | None = None,
    session_id: str | None = None,
) -> None:
    """Attach a numeric, boolean, or categorical evaluation score to the active or target Langfuse trace."""
    client = _get_client()
    if client is None:
        return

    # Infer Langfuse score data_type and coerce booleans/numbers to numeric values
    eff_type = data_type
    eff_val: float | str
    if isinstance(value, bool):
        eff_type = eff_type or "BOOLEAN"
        eff_val = 1.0 if value else 0.0
    elif isinstance(value, (int, float)):
        eff_type = eff_type or "NUMERIC"
        eff_val = float(value)
    else:
        eff_type = eff_type or "CATEGORICAL"
        eff_val = str(value)

    safe_comment = sanitize_log_message(comment)[:500] if comment else None
    safe_meta = mask_observability_payload(data=metadata) if metadata else None

    try:
        if trace_id or session_id:
            client.create_score(
                name=name,
                value=eff_val,
                data_type=eff_type,
                trace_id=_normalize_trace_id(trace_id) if trace_id else None,
                session_id=session_id if not trace_id else None,
                comment=safe_comment,
                metadata=safe_meta,
            )
        elif _has_active_span_for(client):
            client.score_current_trace(
                name=name,
                value=eff_val,
                data_type=eff_type,
                comment=safe_comment,
                metadata=safe_meta,
            )
        else:
            return
        with _lock:
            _stats["scores_recorded"] += 1
        if _PROM_AVAILABLE:
            _LANGFUSE_EXPORTS.labels(kind="score", outcome="ok").inc()
    except Exception:  # noqa: BLE001
        _record_export_error("score")


@contextmanager
def start_guardrail_span(
    stage: str,
    *,
    input_data: Any = None,
    metadata: dict[str, Any] | None = None,
) -> Iterator[ObservationHandle]:
    """Wrap an active guardrail check in a real-duration ``guardrail`` Langfuse observation."""
    with start_span(
        f"guardrail.{stage}",
        as_type="guardrail",
        input_data=input_data,
        metadata=metadata,
    ) as span:
        tok = _ACTIVE_GUARDRAIL_SPAN.set(span)
        try:
            yield span
        finally:
            _ACTIVE_GUARDRAIL_SPAN.reset(tok)


def record_guardrail_span(meta: dict[str, Any]) -> None:
    """Emit or enrich a child ``guardrail`` Langfuse observation and Prometheus counter."""
    stage = str(meta.get("guardrail.stage") or "unknown")
    decision = str(meta.get("guardrail.decision") or "allow")
    detector = str(meta.get("guardrail.detector") or "unknown")
    observe_guardrail(stage=stage, decision=decision, detector=detector)

    client = _get_client()
    if client is None:
        return

    output_payload = {
        "decision": decision,
        "event": meta.get("guardrail.event"),
        "detector": detector,
        "categories": meta.get("guardrail.categories", []),
        "findings_count": meta.get("guardrail.findings_count", 0),
        "latency_ms": meta.get("guardrail.latency_ms", 0.0),
    }

    def _finalize(span: ObservationHandle) -> None:
        update_kw: dict[str, Any] = {"output": output_payload, "metadata": meta}
        if decision in ("block", "flag", "redact"):
            update_kw["level"] = "WARNING"
            update_kw["status_message"] = (
                f"decision={decision} detector={detector} categories={meta.get('guardrail.categories')}"
            )
        span.update(**update_kw)
        if decision in ("block", "flag", "redact"):
            record_score(
                "guardrail_verdict",
                decision,
                data_type="CATEGORICAL",
                comment=f"stage={stage} detector={detector}",
                metadata={"categories": meta.get("guardrail.categories", [])},
            )

    try:
        active_span = _ACTIVE_GUARDRAIL_SPAN.get()
        if active_span is not None:
            _finalize(active_span)
            return
        with start_span(
            f"guardrail.{stage}",
            as_type="guardrail",
            input_data={"stage": stage, "detector": detector},
            metadata=meta,
        ) as span:
            _finalize(span)
    except Exception:  # noqa: BLE001
        _record_export_error("guardrail")


# ---------------------------------------------------------------------------
# LiteLLM Usage & Cost Extraction Helper
# ---------------------------------------------------------------------------
def extract_usage_and_cost(resp: Any, model_served: str) -> tuple[dict[str, int], float]:
    """Extract normalized token counts and best-effort USD cost from a LiteLLM response."""
    usage_dict: dict[str, int] = {}
    usage = getattr(resp, "usage", None)
    if usage is None and isinstance(resp, dict):
        usage = resp.get("usage")
    if usage is not None:
        def _get_int(attr: str) -> int | None:
            val = usage.get(attr) if isinstance(usage, dict) else getattr(usage, attr, None)
            try:
                return int(val) if val is not None else None
            except (TypeError, ValueError):
                return None

        inp = _get_int("prompt_tokens")
        if inp is None:
            inp = _get_int("input_tokens")
        out = _get_int("completion_tokens")
        if out is None:
            out = _get_int("output_tokens")
        tot = _get_int("total_tokens")
        if inp is not None:
            usage_dict["input"] = inp
        if out is not None:
            usage_dict["output"] = out
        if tot is not None:
            usage_dict["total"] = tot
        elif inp is not None or out is not None:
            usage_dict["total"] = (inp or 0) + (out or 0)

    # Estimate USD cost via LiteLLM pricing table (local Ollama calls have zero API cost)
    cost_usd = 0.0
    if _provider_from_model(model_served) != "ollama":
        try:
            import litellm

            cost_val = litellm.completion_cost(completion_response=resp, model=model_served)
            if cost_val and float(cost_val) > 0:
                cost_usd = float(cost_val)
        except Exception:  # noqa: BLE001
            cost_usd = 0.0
    return usage_dict, cost_usd


# ---------------------------------------------------------------------------
# Prometheus Metric Recording Helpers
# ---------------------------------------------------------------------------
def _metrics_enabled() -> bool:
    """Return ``True`` when ``prometheus_client`` is installed and ``METRICS_ENABLED`` is set."""
    if not _PROM_AVAILABLE:
        return False
    try:
        return bool(get_settings().METRICS_ENABLED)
    except Exception:  # noqa: BLE001
        return True


def observe_http(*, service: str, method: str, path: str, status_code: int, duration_seconds: float) -> None:
    """Record an HTTP request count and duration using a normalized route and status class."""
    if not _metrics_enabled():
        return
    try:
        route = normalize_http_route(path)
        status_class = f"{int(status_code) // 100}xx"
        _HTTP_REQUESTS.labels(service=service, method=method.upper(), route=route, status_class=status_class).inc()
        _HTTP_DURATION.labels(service=service, method=method.upper(), route=route).observe(max(0.0, duration_seconds))
    except Exception:  # noqa: BLE001
        pass


def observe_invoice(*, status: str, recommendation: str = "none", source_language: str = "unknown") -> None:
    """Increment the invoice completion counter labeled by status, recommendation, and language."""
    if not _metrics_enabled():
        return
    try:
        _INVOICES_PROCESSED.labels(
            status=(status or "unknown")[:32],
            recommendation=(recommendation or "none")[:32],
            source_language=(source_language or "unknown")[:16],
        ).inc()
    except Exception:  # noqa: BLE001
        pass


def observe_stage(*, stage: str, duration_seconds: float) -> None:
    """Observe the execution duration in seconds of a named workflow stage."""
    if not _metrics_enabled():
        return
    try:
        _STAGE_DURATION.labels(stage=(stage or "unknown")[:48]).observe(max(0.0, duration_seconds))
    except Exception:  # noqa: BLE001
        pass


def observe_llm(
    *,
    task: str,
    model_served: str,
    outcome: str,
    failover: bool,
    duration_seconds: float,
    usage: dict[str, int] | None = None,
    cost_usd: float = 0.0,
) -> None:
    """Record Prometheus call count, latency, input/output token counts, and USD cost for an LLM call."""
    if not _metrics_enabled():
        return
    try:
        t = (task or "default")[:32]
        m = (model_served or "unknown")[:80]
        prov = _provider_from_model(m)
        _LLM_CALLS.labels(
            task=t,
            model_served=m,
            provider=prov,
            outcome=outcome,
            failover="true" if failover else "false",
        ).inc()
        _LLM_DURATION.labels(task=t, model_served=m).observe(max(0.0, duration_seconds))
        if usage:
            if usage.get("input", 0) > 0:
                _LLM_TOKENS.labels(task=t, model_served=m, direction="input").inc(usage["input"])
            if usage.get("output", 0) > 0:
                _LLM_TOKENS.labels(task=t, model_served=m, direction="output").inc(usage["output"])
        if cost_usd > 0:
            _LLM_COST_USD.labels(task=t, model_served=m, provider=prov).inc(cost_usd)
    except Exception:  # noqa: BLE001
        pass


def observe_rag_query(*, route: str, answer_source: str, cache_hit: bool, low_confidence: bool) -> None:
    """Increment the RAG query counter labeled by route, answer source, cache hit, and confidence."""
    if not _metrics_enabled():
        return
    try:
        _RAG_QUERIES.labels(
            route=(route or "unknown")[:32],
            answer_source=(answer_source or "unknown")[:32],
            cache_hit="true" if cache_hit else "false",
            low_confidence="true" if low_confidence else "false",
        ).inc()
    except Exception:  # noqa: BLE001
        pass


def observe_rag_score(*, metric: str, score: float) -> None:
    """Record a non-negative reflection metric score clamped to ``[0.0, 1.0]``."""
    if not _metrics_enabled() or score < 0:
        return
    try:
        _RAG_SCORES.labels(metric=metric[:32]).observe(max(0.0, min(1.0, float(score))))
    except Exception:  # noqa: BLE001
        pass


def observe_protocol_call(*, protocol: str, target: str, status: str) -> None:
    """Increment the FastMCP/A2A protocol call counter labeled by protocol, target, and status."""
    if not _metrics_enabled():
        return
    try:
        _PROTOCOL_CALLS.labels(
            protocol=protocol[:16],
            target=(target or "unknown")[:64],
            status=(status or "ok")[:24],
        ).inc()
    except Exception:  # noqa: BLE001
        pass


def observe_guardrail(*, stage: str, decision: str, detector: str) -> None:
    """Increment the guardrail check counter labeled by stage, decision, and detector."""
    if not _metrics_enabled():
        return
    try:
        _GUARDRAIL_CHECKS.labels(
            stage=(stage or "unknown")[:48],
            decision=(decision or "allow")[:24],
            detector=(detector or "unknown")[:32],
        ).inc()
    except Exception:  # noqa: BLE001
        pass


def observe_hitl_decision(*, action: str) -> None:
    """Increment the human-in-the-loop decision counter for ``action``."""
    if not _metrics_enabled():
        return
    try:
        _HITL_DECISIONS.labels(action=(action or "unknown")[:32]).inc()
    except Exception:  # noqa: BLE001
        pass


def render_metrics() -> tuple[bytes, str]:
    """Render Prometheus text exposition payload and Content-Type header."""
    if not _PROM_AVAILABLE or _METRICS_REGISTRY is None:
        return b"# prometheus_client unavailable\n", CONTENT_TYPE_LATEST
    return generate_latest(_METRICS_REGISTRY), CONTENT_TYPE_LATEST
