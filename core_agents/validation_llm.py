"""Shared helpers for sanitizing LLM validation findings into DB-safe Discrepancy rows.

Enforces:
  * `source` stays strictly within ('data', 'erp') (matches audit.discrepancies CHECK)
  * `check_code` normalized to lowercase snake_case with `llm_` prefix, <= 64 chars
  * `field_name` <= 64 chars
  * `action` clamped to pipeline.validation_llm.allowed_actions (never emits `reject`)
  * `line_no` validated as positive int within invoice line bounds
  * deduplicated against existing deterministic & LLM findings, capped at max_findings
"""
from __future__ import annotations

import json
import re
from typing import Any

from core_agents.domain import Action, Discrepancy
from config.rules import ValidationLlmCfg

_NON_CODE_RE = re.compile(r"[^a-z0-9_]+")
_MAX_CODE_LEN = 64
_MAX_FIELD_LEN = 64
_MAX_VALUE_LEN = 500
_MAX_MSG_LEN = 1000


def normalize_check_code(raw: Any, *, default: str) -> str:
    """Normalize an LLM check_code to DB-safe lowercase `llm_<snake_case>` (<= 64 chars)."""
    text = _NON_CODE_RE.sub("_", str(raw or "").strip().lower()).strip("_")
    if not text:
        text = default
    if not text.startswith("llm_"):
        text = f"llm_{text}"
    return text[:_MAX_CODE_LEN]


def summarize_deterministic(findings: list[Discrepancy]) -> str:
    """Compact JSON list of already-detected deterministic findings for LLM prompts."""
    if not findings:
        return "[]"
    compact = [
        {
            "check_code": d.check_code,
            "field_name": d.field_name,
            "line_no": d.line_no,
            "invoice_value": d.invoice_value,
            "erp_value": d.erp_value,
            "action": d.action.value,
            "message": d.message,
        }
        for d in findings
    ]
    return json.dumps(compact, indent=2, ensure_ascii=False)


def _clean_opt_str(value: Any, max_len: int) -> str | None:
    """Normalize an optional value to a stripped string capped at ``max_len``, or ``None``."""
    if value in (None, ""):
        return None
    s = str(value).strip()
    return s[:max_len] if s else None


def _clean_line_no(value: Any, max_line_no: int) -> int | None:
    """Parse a 1-based line number within ``[1, max_line_no]``, returning ``None`` if invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n < 1 or (max_line_no > 0 and n > max_line_no):
        return None
    return n


def sanitize_llm_findings(
    raw_findings: Any,
    *,
    source: str,
    default_check_code: str,
    existing: list[Discrepancy],
    cfg: ValidationLlmCfg,
    max_line_no: int,
    ref_keys: tuple[str, ...] = ("erp_value", "expected_value"),
) -> list[Discrepancy]:
    """Validate, clamp, deduplicate, and cap raw LLM finding dicts into Discrepancy models."""
    if not isinstance(raw_findings, list) or cfg.max_findings <= 0:
        return []

    # SR-04: Guardrails AI AllowedActionsValidator enforces that LLM findings can never
    # emit forbidden actions ('approve', 'reject') or exceed configured finding caps.
    from integrations import guardrails

    raw_findings = guardrails.validate_llm_validation_findings(raw_findings, cfg=cfg, source=source)

    allowed = set(cfg.allowed_actions) or {Action.FLAG}
    fallback_action = cfg.default_action if cfg.default_action in allowed else Action.FLAG
    seen_keys: set[tuple[str, str | None, int | None]] = {
        (d.check_code, d.field_name, d.line_no) for d in existing
    }

    out: list[Discrepancy] = []
    for item in raw_findings:
        if len(out) >= cfg.max_findings:
            break
        if not isinstance(item, dict):
            continue

        msg = _clean_opt_str(item.get("message"), _MAX_MSG_LEN)
        if not msg:
            continue

        check_code = normalize_check_code(item.get("check_code"), default=default_check_code)
        field_name = _clean_opt_str(item.get("field_name"), _MAX_FIELD_LEN)
        line_no = _clean_line_no(item.get("line_no"), max_line_no)

        # Deduplicate against deterministic findings and earlier LLM findings on the same target.
        key = (check_code, field_name, line_no)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        invoice_val = _clean_opt_str(item.get("invoice_value"), _MAX_VALUE_LEN)
        erp_val: str | None = None
        for rk in ref_keys:
            erp_val = _clean_opt_str(item.get(rk), _MAX_VALUE_LEN)
            if erp_val is not None:
                break

        # Clamp the model's suggested action to the configured allowlist.
        raw_action = str(item.get("action") or "").strip().lower()
        try:
            action = Action(raw_action)
        except ValueError:
            action = fallback_action
        if action not in allowed:
            action = fallback_action

        out.append(
            Discrepancy(
                source=source,
                check_code=check_code,
                field_name=field_name,
                line_no=line_no,
                invoice_value=invoice_val,
                erp_value=erp_val,
                action=action,
                message=msg,
            )
        )
    return out
