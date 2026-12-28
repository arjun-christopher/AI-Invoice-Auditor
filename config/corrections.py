"""Human corrections overlay.

The extracted invoice is NEVER modified. Corrections live in
audit.human_feedback (INSERT only). Validation always runs on
    effective = apply_corrections(extracted, all corrections so far)
"""
from __future__ import annotations

import copy
from typing import Any

from core_agents.domain import FIELD_PATH_RE, ExtractedInvoice, StoredCorrection
from core_agents import coerce
from config.rules import load_rules


class CorrectionError(ValueError):
    """Raised when a human correction has an invalid field path, line number, or value."""

    pass


_DECIMALS = {"subtotal", "tax_amount", "total_amount", "qty", "unit_price", "total"}
_DATES = {"invoice_date", "due_date"}


def _convert(field: str, raw: str | None) -> Any:
    """Coerce a raw string correction into the target domain type for ``field``.

    Empty or ``None`` inputs clear the field to ``None``; unparseable non-empty values
    raise ``CorrectionError``.
    """
    if raw is None or str(raw).strip() == "":
        return None
    if field in _DECIMALS:
        value = coerce.parse_decimal(raw)
    elif field in _DATES:
        value = coerce.parse_date(raw)
    elif field == "currency":
        value = coerce.normalize_currency(raw, load_rules().currency_symbol_map)
    else:
        value = coerce.clean_text(raw)
    if value is None:
        raise CorrectionError(f"{field}: cannot read value {raw!r}")
    return value


def apply_corrections(extracted: ExtractedInvoice, corrections: list[StoredCorrection]) -> ExtractedInvoice:
    """Return a deep-copied invoice with stored corrections overlaid oldest-first (latest wins).

    Validates each ``field_path`` against ``FIELD_PATH_RE``, coerces values via ``_convert``,
    removes corrected entries from ``extras["invalid_fields"]``, and records the applied
    overrides under ``extras["corrected_fields"]``.
    """
    data = copy.deepcopy(extracted.model_dump())
    lines_by_no = {li["line_no"]: li for li in data["line_items"]}
    applied: dict[str, str | None] = {}
    for c in corrections:
        m = FIELD_PATH_RE.match(c.field_path)
        if not m:
            raise CorrectionError(f"bad field path {c.field_path!r}")
        if m.group("h"):
            field = m.group("h")
            data["header"][field] = _convert(field, c.corrected_value)
        else:
            line_no, field = int(m.group("n")), m.group("l")
            if line_no not in lines_by_no:
                raise CorrectionError(f"invoice has no line {line_no}")
            lines_by_no[line_no][field] = _convert(field, c.corrected_value)
        applied[c.field_path] = c.corrected_value
        invalid = data["extras"].get("invalid_fields")
        if isinstance(invalid, dict):
            invalid.pop(c.field_path, None)          # a corrected field is no longer invalid
    if applied:
        data["extras"]["corrected_fields"] = applied
    return ExtractedInvoice.model_validate(data)
