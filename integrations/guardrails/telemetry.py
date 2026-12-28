"""Audit logging, metrics counters, and Langfuse span metadata helpers for RAI guardrails.

Every guardrail check emits standardized key=value audit logs on ``guardrails.audit``
(captured in stdout AND routed to ``logs/guardrails/YYYY-MM-DD_HH-MM-SS.log``,
``logs/agent/``, and ``logs/system/`` by ``integrations/log_collector.py``).

Strict security invariant:
  * NEVER logs raw secret values, API keys, passwords, or unmasked PII.
  * Automatically enriches log lines with correlation IDs (``invoice_id``,
    ``request_id``, ``trace_id``, ``framework``) from active A2A/MCP context.
"""
from __future__ import annotations

import logging
import threading
from collections import Counter
from typing import Any

from config.logging_utils import sanitize_log_message
from integrations.guardrails.models import GuardrailDecision, GuardrailFinding

audit_log = logging.getLogger("guardrails.audit")

_metrics_lock = threading.Lock()
_counters: Counter[str] = Counter()
_by_stage: Counter[str] = Counter()
_by_category: Counter[str] = Counter()
_by_detector: Counter[str] = Counter()


def _correlation_fields(
    *,
    invoice_id: str | None = None,
    request_id: str | None = None,
    trace_id: str | None = None,
    framework: str | None = None,
) -> dict[str, str]:
    """Resolve correlation identifiers from explicit args or active A2A/MCP context.

    Falls back to placeholder values (``-`` or ``langgraph``) when no correlation
    context is active.
    """
    corr_inv = (invoice_id or "").strip()
    corr_req = (request_id or "").strip()
    corr_trace = (trace_id or "").strip()
    corr_fw = (framework or "").strip()
    try:
        from a2a_servers.common.telemetry import get_current_correlation

        curr = get_current_correlation()
        if not corr_inv and curr.invoice_id:
            corr_inv = curr.invoice_id
        if not corr_req and curr.request_id:
            corr_req = curr.request_id
        if not corr_trace and curr.trace_id:
            corr_trace = curr.trace_id
        if not corr_fw and curr.caller_framework:
            corr_fw = curr.caller_framework
    except Exception:  # noqa: BLE001 - correlation optional in unit tests
        pass
    return {
        "invoice_id": corr_inv or "-",
        "request_id": corr_req or "-",
        "trace_id": corr_trace or "-",
        "framework": corr_fw or "langgraph",
    }


def _safe_token(value: Any, max_len: int = 120) -> str:
    """Sanitize and truncate a single log field value to a single-line token."""
    clean = sanitize_log_message(str(value or "-")).replace("\n", " ").replace("\r", " ").strip()
    clean = " ".join(clean.split())
    return (clean[:max_len] if clean else "-")


def record_guardrail_event(
    *,
    event: str,
    stage: str,
    decision: GuardrailDecision | str,
    detector: str,
    latency_ms: float = 0.0,
    categories: list[str] | None = None,
    findings: list[GuardrailFinding] | None = None,
    cache_hit: bool = False,
    fallback_used: bool = False,
    invoice_id: str | None = None,
    request_id: str | None = None,
    trace_id: str | None = None,
    framework: str | None = None,
    detail: str | None = None,
    level: int | None = None,
) -> dict[str, Any]:
    """Emit a structured audit log line, update metrics, and return Langfuse span metadata."""
    dec_str = decision.value if isinstance(decision, GuardrailDecision) else str(decision)
    cats = sorted({str(c).strip() for c in (categories or []) if str(c).strip()})
    if findings:
        cats = sorted({*cats, *(f.category for f in findings)})
    findings_cnt = len(findings or [])
    corr = _correlation_fields(
        invoice_id=invoice_id,
        request_id=request_id,
        trace_id=trace_id,
        framework=framework,
    )

    with _metrics_lock:
        _counters["checked"] += 1
        _counters[f"decision:{dec_str}"] += 1
        _counters[f"event:{event}"] += 1
        if cache_hit:
            _counters["cache_hits"] += 1
        if fallback_used:
            _counters["fallbacks"] += 1
        _by_stage[stage] += 1
        _by_detector[detector] += 1
        for cat in cats:
            _by_category[cat] += 1

    eff_level = level
    if eff_level is None:
        if event in ("guardrail_blocked", "guardrail_flagged", "guardrail_redacted", "guardrail_fallback", "guardrail_output_failed"):
            eff_level = logging.WARNING
        elif dec_str in ("block", "flag", "redact"):
            eff_level = logging.WARNING
        else:
            eff_level = logging.INFO

    cat_str = ",".join(cats) if cats else "none"
    parts = [
        f"event={_safe_token(event, 48)}",
        f"stage={_safe_token(stage, 48)}",
        f"decision={_safe_token(dec_str, 16)}",
        f"detector={_safe_token(detector, 32)}",
        f"categories={_safe_token(cat_str, 120)}",
        f"findings={findings_cnt}",
        f"cache_hit={str(bool(cache_hit)).lower()}",
        f"fallback={str(bool(fallback_used)).lower()}",
        f"latency_ms={float(latency_ms):.2f}",
        f"invoice_id={_safe_token(corr['invoice_id'], 64)}",
        f"framework={_safe_token(corr['framework'], 32)}",
        f"request_id={_safe_token(corr['request_id'], 64)}",
        f"trace_id={_safe_token(corr['trace_id'], 64)}",
    ]
    if detail:
        parts.append(f"detail={_safe_token(detail, 240)}")

    audit_log.log(eff_level, " ".join(parts))

    # LangFuse-ready structured metadata payload (zero overhead when LangFuse SDK is absent)
    payload = {
        "guardrail.event": event,
        "guardrail.stage": stage,
        "guardrail.decision": dec_str,
        "guardrail.detector": detector,
        "guardrail.categories": cats,
        "guardrail.findings_count": findings_cnt,
        "guardrail.cache_hit": bool(cache_hit),
        "guardrail.fallback_used": bool(fallback_used),
        "guardrail.latency_ms": round(float(latency_ms), 2),
        "invoice_id": corr["invoice_id"],
        "trace_id": corr["trace_id"],
    }
    try:
        from integrations import observability

        observability.record_guardrail_span(payload)
    except Exception:  # noqa: BLE001 - observability is strictly fail-open
        pass
    return payload


def get_guardrail_metrics() -> dict[str, Any]:
    """Return a non-sensitive snapshot of runtime guardrail telemetry counters."""
    with _metrics_lock:
        return {
            "checked": int(_counters["checked"]),
            "allowed": int(_counters["decision:allow"]),
            "flagged": int(_counters["decision:flag"]),
            "blocked": int(_counters["decision:block"]),
            "redacted": int(_counters["decision:redact"]),
            "cache_hits": int(_counters["cache_hits"]),
            "fallbacks": int(_counters["fallbacks"]),
            "output_failures": int(_counters["event:guardrail_output_failed"]),
            "by_stage": dict(_by_stage),
            "by_category": dict(_by_category),
            "by_detector": dict(_by_detector),
        }


def reset_guardrail_metrics() -> None:
    """Reset runtime guardrail counters (intended for unit tests)."""
    with _metrics_lock:
        _counters.clear()
        _by_stage.clear()
        _by_category.clear()
        _by_detector.clear()
