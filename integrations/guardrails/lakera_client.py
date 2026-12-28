"""Lakera Guard v2 (/v2/guard) perimeter security client with Redis caching & local fallback.

Design guarantees:
  * Zero new containers or Docker image bloat (uses existing ``httpx``).
  * Strict latency bound: default ``1.5s`` HTTP timeout; ``< 1 ms`` on Redis hit.
  * Graceful fallback: if ``LAKERA_GUARD_API_KEY`` is unset, ``lakera.enabled`` is
    false, or Lakera Guard times out / returns an error, automatically falls back
    to in-process deterministic scanners (``local_scanners.py``) and logs
    ``WARNING event=guardrail_fallback``.
  * Never logs API keys or unredacted secrets.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from config.config import get_settings
from config.rules import GuardrailsCfg, load_pipeline
from integrations import cache
from integrations.guardrails import local_scanners
from integrations.guardrails.models import (
    GuardrailDecision,
    GuardrailFinding,
    GuardrailSeverity,
    GuardrailVerdict,
)
from integrations.guardrails.telemetry import record_guardrail_event

log = logging.getLogger("guardrails.lakera")

# Lakera Guard v2 breakdown confidence tiers (lower rank = higher confidence).
_LAKERA_RESULT_RANK: dict[str, int] = {
    "l1_confident": 1,
    "l2_very_likely": 2,
    "l3_likely": 3,
    "l4_less_likely": 4,
    "l5_unlikely": 5,
}
_LAKERA_RESULT_CONFIDENCE: dict[str, float] = {
    "l1_confident": 0.99,
    "l2_very_likely": 0.90,
    "l3_likely": 0.75,
    "l4_less_likely": 0.45,
    "l5_unlikely": 0.10,
}


def _lakera_api_key() -> str:
    """Return the trimmed Lakera Guard API key from runtime settings, or an empty string."""
    s = get_settings()
    if s.LAKERA_GUARD_API_KEY is None:
        return ""
    return s.LAKERA_GUARD_API_KEY.get_secret_value().strip()


def is_lakera_configured(cfg: GuardrailsCfg | None = None) -> bool:
    """True when Lakera Guard is enabled in pipeline.yaml and an API key is supplied at runtime."""
    gcfg = cfg or load_pipeline().guardrails
    return bool(get_settings().GUARDRAILS_ENABLED and gcfg.enabled and gcfg.lakera.enabled and _lakera_api_key())


def _normalize_lakera_category(detector_type: str) -> str:
    """Map a raw Lakera detector_type string to a canonical guardrail category name."""
    raw = str(detector_type or "").strip().lower()
    if not raw:
        return "prompt_attack"
    if "prompt" in raw or "jailbreak" in raw or "injection" in raw:
        return "prompt_attack"
    if any(k in raw for k in ("moderated", "hate", "harassment", "violence", "sexual", "self_harm", "crime", "profanity", "abuse")):
        return "moderated_content"
    if "pii" in raw:
        return "pii"
    if "unknown_links" in raw or "link" in raw:
        return "unknown_links"
    return raw


def _parse_lakera_response(
    data: dict[str, Any],
    *,
    location: str,
    block_categories: set[str],
    source_text: str,
    min_detection_level: str = "l3_likely",
) -> tuple[bool, list[str], list[GuardrailFinding]]:
    """Parse Lakera Guard v2 JSON response into normalized categories & GuardrailFinding objects."""
    flagged = bool(data.get("flagged", False))
    categories: list[str] = []
    findings: list[GuardrailFinding] = []
    max_rank = _LAKERA_RESULT_RANK.get((min_detection_level or "l3_likely").strip().lower(), 3)

    breakdown = data.get("breakdown")
    has_breakdown = isinstance(breakdown, list) and len(breakdown) > 0
    if has_breakdown:
        for item in breakdown:
            if not isinstance(item, dict) or not item.get("detected"):
                continue
            raw_result = str(item.get("result") or "").strip().lower()
            # Filter out low-confidence hits (e.g., l4_less_likely under policy-lakera-default)
            # that routinely false-positive on benign imperative invoice summary/report queries.
            if raw_result in _LAKERA_RESULT_RANK and _LAKERA_RESULT_RANK[raw_result] > max_rank:
                continue
            raw_type = str(item.get("detector_type") or item.get("category") or "prompt_attack")
            norm_cat = _normalize_lakera_category(raw_type)
            # Only surface categories configured in block_on_categories (e.g., prompt_attack,
            # moderated_content). Default Lakera policies also run pii/* and unknown_links, which
            # routinely appear on benign vendor invoices and are managed by local_scanners.py.
            if block_categories and norm_cat not in block_categories:
                continue
            if norm_cat not in categories:
                categories.append(norm_cat)
            check_code = (
                "prompt_injection_detected"
                if norm_cat == "prompt_attack"
                else ("unsafe_content_detected" if norm_cat == "moderated_content" else f"lakera_{norm_cat}"[:64])
            )
            excerpt = " ".join(source_text.split())[:180] if source_text else None
            confidence = _LAKERA_RESULT_CONFIDENCE.get(raw_result, 0.95)
            findings.append(
                GuardrailFinding(
                    check_code=check_code,
                    category=norm_cat,
                    detector="lakera",
                    severity=GuardrailSeverity.CRITICAL if norm_cat == "prompt_attack" else GuardrailSeverity.HIGH,
                    location=location,
                    message=(
                        f"Potential {norm_cat.replace('_', ' ')} detected in {location} by lakera ({raw_type}). "
                        + (
                            "Suspicious text was neutralized before LLM processing; verify original document before approving."
                            if norm_cat == "prompt_attack"
                            else "Blocked by content moderation policy."
                        )
                    ),
                    excerpt=excerpt,
                    count=1,
                    confidence=confidence,
                    metadata={
                        "lakera_detector_type": raw_type,
                        "detector_id": item.get("detector_id"),
                        "lakera_result": raw_result or None,
                    },
                )
            )
    elif flagged:
        # Support alternate response shapes where `flagged=True` without detailed breakdown entries
        categories = ["prompt_attack"]
        findings.append(
            GuardrailFinding(
                check_code="prompt_injection_detected",
                category="prompt_attack",
                detector="lakera",
                severity=GuardrailSeverity.HIGH,
                location=location,
                message=f"Security threat flagged in {location} by lakera Guard v2.",
                excerpt=" ".join(source_text.split())[:180] if source_text else None,
                count=1,
                confidence=0.9,
            )
        )

    return bool(findings), categories, findings


def _run_local_perimeter(
    text: str,
    *,
    stage: str,
    location: str,
    check_moderation: bool,
    fallback_used: bool,
    t0: float,
) -> GuardrailVerdict:
    """Run local deterministic prompt-injection and optional moderation scanners on text.

    Query stages map any finding to BLOCK; non-query stages map findings to FLAG.
    """
    findings = local_scanners.scan_prompt_injection(text, location=location)
    if check_moderation:
        findings.extend(local_scanners.scan_content_safety(text, location=location))
    cats = sorted({f.category for f in findings})
    flagged = bool(findings)
    decision = (
        GuardrailDecision.BLOCK
        if (flagged and stage.startswith("query"))
        else (GuardrailDecision.FLAG if flagged else GuardrailDecision.ALLOW)
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    return GuardrailVerdict(
        decision=decision,
        detector="local_fallback" if fallback_used else "local",
        stage=stage,
        flagged=flagged,
        blocked=(decision == GuardrailDecision.BLOCK),
        cache_hit=False,
        fallback_used=fallback_used,
        latency_ms=round(latency_ms, 2),
        categories=cats,
        findings=findings,
    )


def screen_text(
    text: str,
    *,
    stage: str,
    location: str = "text",
    check_moderation: bool = True,
    invoice_id: str | None = None,
    framework: str | None = None,
    cfg: GuardrailsCfg | None = None,
) -> GuardrailVerdict:
    """Screen untrusted text via Lakera Guard v2 (cached in Redis) with automatic local fallback.

    Always merges local deterministic prompt-injection/safety hits so known
    domain-specific invoice approval-forcing attacks are caught even if an
    external classifier misses them.
    """
    t0 = time.perf_counter()
    gcfg = cfg or load_pipeline().guardrails
    s = get_settings()

    if not text or not text.strip():
        return GuardrailVerdict(decision=GuardrailDecision.ALLOW, detector="none", stage=stage, latency_ms=0.0)

    # 1. Check ephemeral Redis guardrail verdict cache (AP-07)
    cache_key = cache.make_guardrail_key(gcfg.policy_version, f"{stage}:{location}", text)
    if gcfg.cache_ttl_seconds > 0:
        cached = cache.get_guardrail_verdict(cache_key)
        if isinstance(cached, dict):
            try:
                verdict = GuardrailVerdict.model_validate(cached)
                verdict.cache_hit = True
                verdict.latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return verdict
            except Exception:  # noqa: BLE001 - corrupt cache entry -> recompute
                pass

    # 2. Always run sub-millisecond local deterministic scanner as baseline defense-in-depth
    local_verdict = _run_local_perimeter(
        text,
        stage=stage,
        location=location,
        check_moderation=check_moderation,
        fallback_used=False,
        t0=t0,
    )

    api_key = _lakera_api_key()
    if not gcfg.lakera.enabled or not api_key:
        # Clean local fallback (no API key configured or Lakera disabled)
        verdict = local_verdict.model_copy(
            update={
                "detector": "local",
                "fallback_used": bool(gcfg.lakera.enabled and not api_key),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        )
        if gcfg.cache_ttl_seconds > 0:
            cache.put_guardrail_verdict(cache_key, verdict.model_dump(mode="json"), gcfg.cache_ttl_seconds)
        return verdict

    # 3. Call Lakera Guard v2 HTTP API with strict timeout
    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": text[:16000]}],
        "breakdown": True,
    }
    if (s.LAKERA_GUARD_PROJECT_ID or "").strip():
        payload["project_id"] = s.LAKERA_GUARD_PROJECT_ID.strip()

    try:
        with httpx.Client(timeout=float(gcfg.lakera.timeout_seconds)) as client:
            resp = client.post(
                s.LAKERA_GUARD_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:  # noqa: BLE001 - graceful fallback on network/timeout/HTTP error
        record_guardrail_event(
            event="guardrail_fallback",
            stage=stage,
            decision=local_verdict.decision,
            detector="local_fallback",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            categories=local_verdict.categories,
            findings=local_verdict.findings,
            fallback_used=True,
            invoice_id=invoice_id,
            framework=framework,
            detail=f"lakera_error={type(exc).__name__}",
        )
        return local_verdict.model_copy(
            update={
                "detector": "local_fallback",
                "fallback_used": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        )

    block_cats = {c.strip().lower() for c in gcfg.lakera.block_on_categories}
    lk_flagged, lk_cats, lk_findings = _parse_lakera_response(
        data if isinstance(data, dict) else {},
        location=location,
        block_categories=block_cats,
        source_text=text,
        min_detection_level=gcfg.lakera.min_detection_level,
    )

    # Merge Lakera + local defense-in-depth findings (dedup by check_code + location)
    merged_findings: list[GuardrailFinding] = list(lk_findings)
    seen = {(f.check_code, f.location) for f in merged_findings}
    for lf in local_verdict.findings:
        if (lf.check_code, lf.location) not in seen:
            merged_findings.append(lf)
            seen.add((lf.check_code, lf.location))

    merged_cats = sorted({*lk_cats, *local_verdict.categories})
    any_flagged = bool(lk_flagged or local_verdict.flagged)
    decision = (
        GuardrailDecision.BLOCK
        if (any_flagged and stage.startswith("query"))
        else (GuardrailDecision.FLAG if any_flagged else GuardrailDecision.ALLOW)
    )
    detector_label = "lakera+local" if (lk_findings and local_verdict.findings) else ("lakera" if lk_findings or not local_verdict.findings else "local")
    verdict = GuardrailVerdict(
        decision=decision,
        detector=detector_label,
        stage=stage,
        flagged=any_flagged,
        blocked=(decision == GuardrailDecision.BLOCK),
        cache_hit=False,
        fallback_used=False,
        latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        categories=merged_cats,
        findings=merged_findings,
    )
    if gcfg.cache_ttl_seconds > 0:
        cache.put_guardrail_verdict(cache_key, verdict.model_dump(mode="json"), gcfg.cache_ttl_seconds)
    return verdict
