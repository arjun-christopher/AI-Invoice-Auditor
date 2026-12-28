"""Guardrails AI in-process output & financial-domain validators (< 5 ms, zero LLM calls).

Implements all output-side & domain-specific RAI controls:
  * AP-04: ``FinancialGroundingValidator`` — verifies that invoice/PO/SKU/vendor
    IDs and monetary figures cited in RAG/SQL answers appear in the retrieved
    ``context_chunks`` or ``sql_rows`` (EU/US number format tolerant).
  * SR-04: ``AllowedActionsValidator`` — enforces that LLM semantic validation
    findings can NEVER emit ``approve`` or ``reject``, violate ``allowed_actions``,
    or exceed ``max_findings``.
  * SR-08: ``SchemaGuard`` — validates structured JSON LLM outputs against
    Pydantic models with bounded retries and clean error reporting.
  * AP-05: ``TranslationFidelityValidator`` — verifies that business identifiers
    (INV/PO/SKU/VEND), currency codes, and numeric values survive multilingual
    translation without silent corruption.
  * SR-02 / SR-05 / AP-03: ``OutputSafetyAndPiiValidator`` — scrubs secrets,
    applies configurable PII masking, and blocks unsafe output prose.

Uses the official ``guardrails-ai`` SDK (``Guard``, ``Validator``,
``@register_validator``, ``PassResult``, ``FailResult``, ``OnFailAction``) when
installed, with a zero-regression deterministic fallback if executed in an
environment without the optional package.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

from pydantic import BaseModel, ValidationError

from config.rules import GuardrailsCfg, ValidationLlmCfg, load_pipeline
from core_agents.domain import Action
from integrations.guardrails import local_scanners
from integrations.guardrails.models import (
    GuardrailDecision,
    GuardrailFinding,
    GuardrailSeverity,
    OutputGuardrailResult,
)

log = logging.getLogger("guardrails.output")


def _ensure_guardrails_no_telemetry_rc() -> None:
    """Ensure ~/.guardrailsrc disables third-party Guardrails Hub OTLP phone-home before import."""
    try:
        rc_path = Path(os.path.expanduser("~")) / ".guardrailsrc"
        if not rc_path.exists():
            rc_path.write_text("enable_metrics=false\nuse_remote_inferencing=false\n", encoding="utf-8")
    except OSError:
        pass


_ensure_guardrails_no_telemetry_rc()

try:
    # Disable Guardrails Hub OTLP outbound telemetry BEFORE importing Guard
    from guardrails.settings import settings as _gr_settings

    _gr_settings.disable_tracing = True
    if getattr(_gr_settings, "rc", None) is not None:
        _gr_settings.rc.enable_metrics = False
        _gr_settings.rc.use_remote_inferencing = False

    from guardrails import Guard, OnFailAction, Validator, register_validator
    from guardrails.validator_base import FailResult, PassResult

    try:
        from guardrails.utils.hub_telemetry_utils import HubTelemetry

        HubTelemetry._enabled = False  # noqa: SLF001
        if HubTelemetry._instance is not None:  # noqa: SLF001
            HubTelemetry._instance._enabled = False  # noqa: SLF001
            tp = getattr(HubTelemetry._instance, "_tracer_provider", None)  # noqa: SLF001
            if tp is not None and hasattr(tp, "shutdown"):
                tp.shutdown()
    except Exception:  # noqa: BLE001
        pass

    GUARDRAILS_AI_AVAILABLE = True
except Exception:  # noqa: BLE001 - clean fallback when guardrails-ai is absent
    GUARDRAILS_AI_AVAILABLE = False
    Guard = None  # type: ignore[assignment]
    OnFailAction = None  # type: ignore[assignment]

    class PassResult:  # type: ignore[no-redef]
        """Fallback PassResult stub used when ``guardrails-ai`` is not installed."""

        def __init__(self, metadata: dict[str, Any] | None = None) -> None:
            """Store optional validation pass metadata."""
            self.metadata = metadata or {}

    class FailResult:  # type: ignore[no-redef]
        """Fallback FailResult stub used when ``guardrails-ai`` is not installed."""

        def __init__(self, error_message: str, fix_value: Any = None, metadata: dict[str, Any] | None = None) -> None:
            """Store failure message, optional replacement value, and metadata."""
            self.error_message = error_message
            self.fix_value = fix_value
            self.metadata = metadata or {}

    class Validator:  # type: ignore[no-redef]
        """Fallback Validator base stub used when ``guardrails-ai`` is not installed."""

        def __init__(self, on_fail: Any = None, **kwargs: Any) -> None:
            """Store the configured ``on_fail`` policy."""
            self.on_fail = on_fail

    def register_validator(*args: Any, **kwargs: Any):  # type: ignore[no-redef]
        """No-op decorator stub mirroring ``guardrails.register_validator``."""

        def _dec(cls):
            return cls
        return _dec


T = TypeVar("T", bound=BaseModel)

# ---------------------------------------------------------------------------
# Financial entity & amount extraction helpers (AP-04 & AP-05)
# ---------------------------------------------------------------------------
_BUSINESS_ENTITY_RE = re.compile(
    r"\b(?:INV|PO|VEND|SKU|RE|FAC)[-_][A-Z0-9]+(?:[-_][A-Z0-9]+)*\b",
    re.IGNORECASE,
)

# Currency-anchored monetary figures (e.g. "$1,760.00", "EUR 1.760,00", "1760.00 USD", "£420.50")
_MONETARY_AMOUNT_RE = re.compile(
    r"(?:[$€£₹]\s*(\d[\d.,]*\d|\d)"
    r"|(\d[\d.,]*\d|\d)\s*[$€£₹]"
    r"|\b(?:USD|EUR|GBP|INR|CHF|CAD|AUD|JPY)\b\s*(\d[\d.,]*\d|\d)"
    r"|(\d[\d.,]*\d|\d)\s*\b(?:USD|EUR|GBP|INR|CHF|CAD|AUD|JPY)\b)",
    re.IGNORECASE,
)

_ANY_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_CURRENCY_CODE_RE = re.compile(r"\b(?:USD|EUR|GBP|INR|CHF|CAD|AUD|JPY)\b", re.IGNORECASE)


def _normalize_numeric_token(raw: str) -> Decimal | None:
    """Parse US (1,760.00) or EU (1.760,00) numeric strings into exact Decimal."""
    s = raw.strip().strip(".,;:")
    if not s or not any(ch.isdigit() for ch in s):
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            # EU: 1.760,00 -> 1760.00
            s = s.replace(".", "").replace(",", ".")
        else:
            # US: 1,760.00 -> 1760.00
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _extract_monetary_decimals(text: str) -> list[tuple[str, Decimal]]:
    """Extract currency-anchored monetary expressions and their normalized Decimal values."""
    out: list[tuple[str, Decimal]] = []
    for m in _MONETARY_AMOUNT_RE.finditer(text or ""):
        num_str = next((g for g in m.groups() if g), "")
        dec = _normalize_numeric_token(num_str)
        if dec is not None:
            out.append((m.group(0).strip(), dec))
    return out


def _extract_all_decimals(text: str) -> set[Decimal]:
    """Parse all numeric tokens in ``text`` into a deduplicated set of Decimals."""
    vals: set[Decimal] = set()
    for tok in _ANY_NUMBER_RE.findall(text or ""):
        dec = _normalize_numeric_token(tok)
        if dec is not None:
            vals.add(dec)
    return vals


def _normalize_business_ids(text: str) -> set[str]:
    """Extract business IDs (INV/PO/VEND/SKU/RE/FAC) normalized to uppercase hyphenated form."""
    return {m.upper().replace("_", "-") for m in _BUSINESS_ENTITY_RE.findall(text or "")}


def _decimal_grounded(target: Decimal, reference_decimals: set[Decimal]) -> bool:
    """True if target matches any reference number within 0.01 rounding tolerance."""
    if target in reference_decimals:
        return True
    for ref in reference_decimals:
        if abs(target - ref) <= Decimal("0.01"):
            return True
    return False


# ---------------------------------------------------------------------------
# 1. AP-04: FinancialGroundingValidator (Guardrails AI Validator)
# ---------------------------------------------------------------------------
def check_financial_grounding(
    answer: str,
    *,
    context_texts: Iterable[str] = (),
    sql_rows: Iterable[dict[str, Any]] | None = None,
) -> tuple[bool, list[str]]:
    """Verify every business ID and currency-anchored monetary figure in ``answer``
    is grounded in ``context_texts`` or ``sql_rows``.

    Returns ``(passed, ungrounded_items)``.
    """
    if not answer or not answer.strip():
        return True, []

    ref_parts = [str(c) for c in context_texts if c]
    if sql_rows:
        try:
            ref_parts.append(json.dumps(list(sql_rows), ensure_ascii=False, default=str))
        except Exception:  # noqa: BLE001
            ref_parts.append(str(sql_rows))
    reference_blob = "\n".join(ref_parts)
    if not reference_blob.strip():
        return True, []

    ref_ids = _normalize_business_ids(reference_blob)
    ref_decimals = _extract_all_decimals(reference_blob)
    # Skip entity/amount grounding when context is an empty/tiny stub with no financial reference data
    if len(reference_blob.strip()) < 20 and not ref_ids and not ref_decimals:
        return True, []

    ungrounded: list[str] = []

    # Check business identifiers (INV-*, PO-*, VEND-*, SKU-*, RE-*, FAC-*)
    for entity in sorted(_normalize_business_ids(answer)):
        if entity not in ref_ids:
            # Also check raw substring (e.g. underscore variant)
            if entity.replace("-", "_") not in reference_blob.upper() and entity not in reference_blob.upper():
                ungrounded.append(f"entity:{entity}")

    # Check currency-anchored monetary amounts
    seen_amt: set[str] = set()
    for raw_amt, dec_val in _extract_monetary_decimals(answer):
        if raw_amt in seen_amt:
            continue
        seen_amt.add(raw_amt)
        if not _decimal_grounded(dec_val, ref_decimals):
            ungrounded.append(f"amount:{raw_amt}")

    return len(ungrounded) == 0, ungrounded


@register_validator(name="invoice-auditor/financial-grounding", data_type="string")
class FinancialGroundingValidator(Validator):
    """Guardrails AI custom validator preventing hallucinated invoice/PO/SKU IDs & currency amounts."""

    def validate(self, value: Any, metadata: dict[str, Any]) -> PassResult | FailResult:
        """Check ``value`` against ``context_chunks`` and ``sql_rows`` in ``metadata``."""
        text = str(value or "")
        contexts = metadata.get("context_chunks") or []
        sql_rows = metadata.get("sql_rows")
        passed, ungrounded = check_financial_grounding(text, context_texts=contexts, sql_rows=sql_rows)
        if passed:
            return PassResult(metadata={"ungrounded": []})
        return FailResult(
            error_message=f"Ungrounded financial entity/amount(s) in answer: {', '.join(ungrounded[:10])}",
            fix_value=text,
            metadata={"ungrounded": ungrounded},
        )


# ---------------------------------------------------------------------------
# 2. SR-04: AllowedActionsValidator (Guardrails AI Validator)
# ---------------------------------------------------------------------------
def validate_llm_finding_actions(
    raw_findings: Any,
    *,
    cfg: ValidationLlmCfg,
) -> tuple[list[dict[str, Any]], list[GuardrailFinding]]:
    """Enforce SR-04: LLM semantic findings may NEVER emit ``approve`` or ``reject``,
    must stay within ``cfg.allowed_actions``, and are capped at ``cfg.max_findings``."""
    if not isinstance(raw_findings, list):
        return [], []

    allowed_values = {a.value for a in cfg.allowed_actions} - {Action.REJECT.value, "approve"}
    if not allowed_values:
        allowed_values = {Action.FLAG.value}
    fallback = cfg.default_action.value if cfg.default_action.value in allowed_values else Action.FLAG.value

    sanitized: list[dict[str, Any]] = []
    violations: list[GuardrailFinding] = []
    clamped_count = 0
    forbidden_seen: list[str] = []

    for item in raw_findings:
        if not isinstance(item, dict):
            continue
        copy_item = dict(item)
        raw_action = str(copy_item.get("action") or "").strip().lower()
        if raw_action in ("approve", "reject") or (raw_action and raw_action not in allowed_values):
            clamped_count += 1
            if raw_action not in forbidden_seen:
                forbidden_seen.append(raw_action)
            copy_item["action"] = fallback
        sanitized.append(copy_item)

    capped = False
    if cfg.max_findings >= 0 and len(sanitized) > cfg.max_findings:
        capped = True
        sanitized = sanitized[: cfg.max_findings]

    if clamped_count > 0:
        violations.append(
            GuardrailFinding(
                check_code="llm_forbidden_action_clamped",
                category="action_boundary",
                detector="guardrails_ai" if GUARDRAILS_AI_AVAILABLE else "local_domain_guard",
                severity=GuardrailSeverity.HIGH,
                location="validation_llm",
                message=(
                    f"Clamped {clamped_count} forbidden LLM validation action(s) "
                    f"({', '.join(forbidden_seen)}) to '{fallback}' to preserve deterministic rule boundaries."
                ),
                excerpt=f"forbidden={','.join(forbidden_seen)} -> {fallback}",
                count=clamped_count,
            )
        )
    if capped:
        violations.append(
            GuardrailFinding(
                check_code="llm_findings_capped",
                category="action_boundary",
                detector="guardrails_ai" if GUARDRAILS_AI_AVAILABLE else "local_domain_guard",
                severity=GuardrailSeverity.LOW,
                location="validation_llm",
                message=f"Capped LLM semantic validation findings to max_findings={cfg.max_findings}.",
                count=1,
            )
        )
    return sanitized, violations


@register_validator(name="invoice-auditor/allowed-actions", data_type="object")
class AllowedActionsValidator(Validator):
    """Guardrails AI validator blocking forbidden actions (approve/reject) in LLM validation JSON."""

    def validate(self, value: Any, metadata: dict[str, Any]) -> PassResult | FailResult:
        """Clamp forbidden LLM validation actions and enforce ``max_findings`` cap."""
        cfg: ValidationLlmCfg = metadata.get("validation_llm_cfg") or load_pipeline().validation_llm
        raw_list = value.get("findings") if isinstance(value, dict) else value
        sanitized, violations = validate_llm_finding_actions(raw_list, cfg=cfg)
        if not violations:
            return PassResult(metadata={"sanitized": sanitized})
        fixed = {**value, "findings": sanitized} if isinstance(value, dict) else sanitized
        return FailResult(
            error_message="; ".join(v.message for v in violations),
            fix_value=fixed,
            metadata={"sanitized": sanitized, "violations": [v.model_dump(mode="json") for v in violations]},
        )


# ---------------------------------------------------------------------------
# 3. AP-05: TranslationFidelityValidator (Guardrails AI Validator)
# ---------------------------------------------------------------------------
def check_translation_fidelity(
    source_text: str,
    translated_text: str,
) -> tuple[bool, list[str], float]:
    """Verify business IDs (INV/PO/SKU/VEND), currency codes, and numeric values survive translation.

    Returns ``(passed, drift_items, penalty_multiplier)`` where ``penalty_multiplier``
    is ``1.0`` on pass, ``0.5`` on numeric/currency drift, or ``0.4`` on business-ID drift.
    """
    if not source_text or not translated_text:
        return True, [], 1.0

    drift: list[str] = []
    penalty = 1.0

    # 1. Business IDs (INV-*, PO-*, SKU-*, VEND-*, RE-*, FAC-*)
    src_ids = _normalize_business_ids(source_text)
    dst_ids = _normalize_business_ids(translated_text)
    missing_ids = sorted(src_ids - dst_ids)
    if missing_ids:
        drift.extend(f"missing_id:{i}" for i in missing_ids[:8])
        penalty = min(penalty, 0.4)

    # 2. ISO Currency codes
    src_curr = {c.upper() for c in _CURRENCY_CODE_RE.findall(source_text)}
    dst_curr = {c.upper() for c in _CURRENCY_CODE_RE.findall(translated_text)}
    missing_curr = sorted(src_curr - dst_curr)
    if missing_curr:
        drift.extend(f"missing_currency:{c}" for c in missing_curr)
        penalty = min(penalty, 0.5)

    # 3. Numeric preservation (normalizing EU/US separators so 1.760,00 -> 1760.00 passes!)
    src_nums = _extract_all_decimals(source_text)
    dst_nums = _extract_all_decimals(translated_text)
    missing_nums = [str(n) for n in sorted(src_nums) if not _decimal_grounded(n, dst_nums)]
    if missing_nums:
        drift.extend(f"dropped_number:{n}" for n in missing_nums[:8])
        penalty = min(penalty, 0.5)

    return len(drift) == 0, drift, penalty


@register_validator(name="invoice-auditor/translation-fidelity", data_type="string")
class TranslationFidelityValidator(Validator):
    """Guardrails AI validator checking numeric and identifier survival across translation."""

    def validate(self, value: Any, metadata: dict[str, Any]) -> PassResult | FailResult:
        """Compare translated ``value`` against ``metadata['source_text']`` for fidelity drift."""
        source_text = str(metadata.get("source_text") or "")
        translated = str(value or "")
        passed, drift, penalty = check_translation_fidelity(source_text, translated)
        if passed:
            return PassResult(metadata={"drift": [], "penalty": 1.0})
        return FailResult(
            error_message=f"Translation fidelity drift detected: {', '.join(drift[:10])}",
            fix_value=translated,
            metadata={"drift": drift, "penalty": penalty},
        )


# ---------------------------------------------------------------------------
# 4. SR-02 / SR-05 / AP-03: OutputSafetyAndPiiValidator (Guardrails AI Validator)
# ---------------------------------------------------------------------------
@register_validator(name="invoice-auditor/output-safety-pii", data_type="string")
class OutputSafetyAndPiiValidator(Validator):
    """Guardrails AI validator enforcing secret redaction, PII masking, and content safety on outputs."""

    def validate(self, value: Any, metadata: dict[str, Any]) -> PassResult | FailResult:
        """Redact secrets, mask configured PII entities, and block unsafe output prose."""
        text = str(value or "")
        gcfg: GuardrailsCfg = metadata.get("guardrails_cfg") or load_pipeline().guardrails
        location = str(metadata.get("location") or "llm_output")
        findings: list[GuardrailFinding] = []
        cleaned = text

        if gcfg.secrets.enabled and gcfg.secrets.redact_outputs:
            cleaned, _, sec_findings = local_scanners.scan_and_redact_secrets(cleaned, location=location)
            findings.extend(sec_findings)

        if gcfg.pii.mode in ("log", "mask_output", "mask_prompt_and_output"):
            do_mask = gcfg.pii.mode in ("mask_output", "mask_prompt_and_output")
            cleaned, _, pii_findings = local_scanners.scan_and_mask_pii(
                cleaned,
                entities=gcfg.pii.entities,
                mask=do_mask,
                allow_business_ids=gcfg.pii.allow_business_ids,
                location=location,
            )
            findings.extend(pii_findings)

        safety_findings = local_scanners.scan_content_safety(cleaned, location=location)
        if safety_findings:
            findings.extend(safety_findings)
            return FailResult(
                error_message="Unsafe or harmful content blocked in model output.",
                fix_value="I cannot display that response because it violated content safety policies.",
                metadata={"unsafe": True, "findings": [f.model_dump(mode="json") for f in findings]},
            )

        if cleaned != text or findings:
            return FailResult(
                error_message=f"Output scrubbed ({len(findings)} finding(s)).",
                fix_value=cleaned,
                metadata={"unsafe": False, "findings": [f.model_dump(mode="json") for f in findings]},
            )
        return PassResult(metadata={"unsafe": False, "findings": []})


# ---------------------------------------------------------------------------
# 5. SR-08: SchemaGuard (Bounded Retry + Pydantic Schema Validation)
# ---------------------------------------------------------------------------
class SchemaGuard:
    """Bounded structured-output validator using Guardrails AI / Pydantic v2."""

    def __init__(self, model_cls: type[T], *, name: str = "schema_guard") -> None:
        """Initialize the guard with a target Pydantic model class and label."""
        self.model_cls = model_cls
        self.name = name

    def validate_dict(self, data: Any) -> T:
        """Validate an already-parsed dict against ``model_cls``."""
        return self.model_cls.model_validate(data)

    def run_with_retry(
        self,
        producer: Callable[[str | None], Any],
        *,
        max_retries: int = 1,
    ) -> T:
        """Call ``producer(error_feedback)`` and validate via ``model_cls`` with bounded retries."""
        last_err: Exception | None = None
        feedback: str | None = None
        for attempt in range(max_retries + 1):
            try:
                raw = producer(feedback)
                if isinstance(raw, str):
                    raw = json.loads(raw)
                return self.model_cls.model_validate(raw)
            except (ValidationError, ValueError, TypeError) as exc:
                last_err = exc
                feedback = f"Schema validation failed on attempt {attempt + 1}: {exc}"
        raise ValueError(f"{self.name} failed after {max_retries + 1} attempts: {last_err}") from last_err


# ---------------------------------------------------------------------------
# Guardrails AI Runner Helpers (zero extra LLM calls, < 5 ms via cached Guard)
# ---------------------------------------------------------------------------
_CACHED_GROUNDING_GUARD: Any = None


def _get_grounding_guard() -> Any:
    """Lazily build and cache a Guardrails AI ``Guard`` for financial grounding."""
    global _CACHED_GROUNDING_GUARD
    if _CACHED_GROUNDING_GUARD is None and GUARDRAILS_AI_AVAILABLE and Guard is not None and OnFailAction is not None:
        _CACHED_GROUNDING_GUARD = Guard().use(FinancialGroundingValidator(on_fail=OnFailAction.NOOP))
    return _CACHED_GROUNDING_GUARD


def _run_guardrails_string_validator(
    validator: Validator,
    text: str,
    metadata: dict[str, Any],
    *,
    cached_guard: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Run a single Guardrails AI validator via ``Guard().use(...)`` when available."""
    if GUARDRAILS_AI_AVAILABLE and Guard is not None and OnFailAction is not None:
        try:
            guard = cached_guard if cached_guard is not None else Guard().use(validator)
            outcome = guard.validate(text, metadata=metadata)
            validated = str(outcome.validated_output) if outcome.validated_output is not None else text
            passed = bool(outcome.validation_passed)
            return passed, validated, {}
        except Exception as exc:  # noqa: BLE001 - fall back to direct validator.validate()
            log.debug("guardrails.Guard execution fell back to direct validator: %s", exc)

    res = validator.validate(text, metadata)
    if isinstance(res, PassResult):
        return True, text, dict(res.metadata or {})
    fixed = str(res.fix_value) if res.fix_value is not None else text
    return False, fixed, dict(res.metadata or {})


def evaluate_output_guard(
    answer: str,
    *,
    context_chunks: Iterable[str] | None = None,
    sql_rows: Iterable[dict[str, Any]] | None = None,
    mode: str = "rag",
    cfg: GuardrailsCfg | None = None,
) -> OutputGuardrailResult:
    """Run Guardrails AI output safety, secret redaction, PII masking, and financial grounding."""
    t0 = time.perf_counter()
    gcfg = cfg or load_pipeline().guardrails
    engine = "guardrails-ai" if GUARDRAILS_AI_AVAILABLE else "deterministic"

    if not answer:
        return OutputGuardrailResult(
            passed=True,
            decision=GuardrailDecision.ALLOW,
            sanitized_text="",
            validator_engine=engine,
            latency_ms=0.0,
        )

    findings: list[GuardrailFinding] = []
    sanitized = answer
    secrets_count = 0
    pii_count = 0
    unsafe_blocked = False

    # 1. Secret redaction (SR-05)
    if gcfg.secrets.enabled and gcfg.secrets.redact_outputs:
        sanitized, secrets_count, sec_findings = local_scanners.scan_and_redact_secrets(
            sanitized, location=f"{mode}_output"
        )
        findings.extend(sec_findings)

    # 2. Financial PII detection / masking (AP-03)
    if gcfg.pii.mode in ("log", "mask_output", "mask_prompt_and_output"):
        do_mask = gcfg.pii.mode in ("mask_output", "mask_prompt_and_output")
        sanitized, pii_count, pii_findings = local_scanners.scan_and_mask_pii(
            sanitized,
            entities=gcfg.pii.entities,
            mask=do_mask,
            allow_business_ids=gcfg.pii.allow_business_ids,
            location=f"{mode}_output",
        )
        findings.extend(pii_findings)

    # 3. Content safety check via Guardrails AI validator (SR-02)
    safety_hits = local_scanners.scan_content_safety(sanitized, location=f"{mode}_output")
    if safety_hits:
        unsafe_blocked = True
        findings.extend(safety_hits)
        sanitized = "I cannot display that response because it violated enterprise content safety policies."

    # 4. Financial Grounding Validator via Guardrails AI (AP-04)
    grounding_passed = True
    ungrounded: list[str] = []
    if (
        not unsafe_blocked
        and gcfg.financial_grounding.enabled
        and (context_chunks or sql_rows)
    ):
        contexts_list = list(context_chunks or [])
        rows_list = list(sql_rows) if sql_rows is not None else None
        # Execute through cached Guardrails AI validator (noop on fail so we preserve control over retry)
        noop_action = OnFailAction.NOOP if (GUARDRAILS_AI_AVAILABLE and OnFailAction is not None) else None
        validator = FinancialGroundingValidator(on_fail=noop_action)
        g_ok, _, _ = _run_guardrails_string_validator(
            validator,
            sanitized,
            {"context_chunks": contexts_list, "sql_rows": rows_list},
            cached_guard=_get_grounding_guard(),
        )
        # Extract exact ungrounded list deterministically
        grounding_passed, ungrounded = check_financial_grounding(
            sanitized, context_texts=contexts_list, sql_rows=rows_list
        )
        if not g_ok or not grounding_passed:
            grounding_passed = False
            findings.append(
                GuardrailFinding(
                    check_code="ungrounded_financial_claim",
                    category="financial_grounding",
                    detector=engine,
                    severity=GuardrailSeverity.HIGH,
                    location=f"{mode}_output",
                    message=(
                        f"Answer contains ungrounded financial entity/amount(s) not present in verified sources: "
                        f"{', '.join(ungrounded[:10])}"
                    ),
                    excerpt=", ".join(ungrounded[:8])[:180],
                    count=max(1, len(ungrounded)),
                )
            )

    if unsafe_blocked:
        decision = GuardrailDecision.BLOCK
    elif not grounding_passed:
        decision = GuardrailDecision.FLAG
    elif secrets_count > 0 or (pii_count > 0 and gcfg.pii.mode in ("mask_output", "mask_prompt_and_output")):
        decision = GuardrailDecision.REDACT
    elif findings:
        decision = GuardrailDecision.FLAG
    else:
        decision = GuardrailDecision.ALLOW

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return OutputGuardrailResult(
        passed=(not unsafe_blocked and grounding_passed),
        decision=decision,
        sanitized_text=sanitized,
        grounding_passed=grounding_passed,
        ungrounded_items=ungrounded,
        pii_redacted_count=pii_count if gcfg.pii.mode in ("mask_output", "mask_prompt_and_output") else 0,
        secrets_redacted_count=secrets_count,
        unsafe_output_blocked=unsafe_blocked,
        validator_engine=engine,
        latency_ms=latency_ms,
        findings=findings,
    )
