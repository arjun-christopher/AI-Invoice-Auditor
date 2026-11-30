"""Invoice Data Validation agent (spec 3.4 & 7.3): hybrid two-layer validation.

Layer 1 (deterministic): completeness, data types, currency, internal Decimal
arithmetic, dates, and OCR confidence driven by rules.yaml & pipeline.yaml.

Layer 2 (LLM semantic review via LiteLLM Router): cross-checks structured fields
against the English invoice text using `config/personas/data_validator.yaml` and
`prompts/data_validation.md` to surface semantic anomalies (unmapped charges,
discounts, duplicate/negative lines, text-vs-field mismatches). Fails soft on
LLM errors so deterministic findings are never lost and the node never crashes.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from decimal import Decimal

from agents.domain import Action, Discrepancy, ExtractedInvoice
from agents.validation_llm import sanitize_llm_findings, summarize_deterministic
from config import prompts
from config.config import get_settings
from config.rules import Pipeline, Rules
from integrations import llm

log = logging.getLogger(__name__)
SOURCE = "data"


def _d(check: str, action: Action, message: str, **kw) -> Discrepancy:
    return Discrepancy(source=SOURCE, check_code=check, action=action, message=message,
                       **{k: (str(v) if k in ("invoice_value", "erp_value") and v is not None else v)
                          for k, v in kw.items()})


def review_invoice_data_with_llm(
    invoice: ExtractedInvoice,
    rules: Rules,
    pipeline: Pipeline,
    *,
    deterministic_findings: list[Discrepancy],
    english_text: str | None = None,
) -> list[Discrepancy]:
    """Run the LLM semantic review layer via LiteLLM Router; fails soft on any LLM error."""
    cfg = pipeline.validation_llm
    if not cfg.enabled or cfg.max_findings <= 0:
        return []

    rules_summary = json.dumps(
        {
            "required_header_fields": rules.required_fields.header,
            "required_line_item_fields": rules.required_fields.line_item,
            "accepted_currencies": rules.accepted_currencies,
            "arithmetic_abs_tolerance": str(pipeline.arithmetic_abs_tolerance),
        },
        indent=2,
    )
    text_snippet = (english_text or "").strip()[:cfg.max_text_chars] or "(not provided)"
    prompt = prompts.render(
        "data_validation",
        rules_summary=rules_summary,
        deterministic_findings=summarize_deterministic(deterministic_findings),
        invoice_json=json.dumps(invoice.model_dump(mode="json"), indent=2, ensure_ascii=False),
        english_text=text_snippet,
        allowed_actions=", ".join(a.value for a in cfg.allowed_actions),
        max_findings=cfg.max_findings,
    )
    try:
        data = llm.complete_json(
            prompt,
            model=get_settings().LLM_REASONING_MODEL,
            system=prompts.persona("data_validator"),
            max_tokens=1024,
        )
    except Exception as exc:  # noqa: BLE001 - deterministic checks remain authoritative
        log.warning("data validation LLM review unavailable, keeping deterministic findings only: %s", exc)
        return []

    max_line_no = max((li.line_no for li in invoice.line_items), default=0)
    extra = sanitize_llm_findings(
        data.get("findings"),
        source=SOURCE,
        default_check_code="llm_data_anomaly",
        existing=deterministic_findings,
        cfg=cfg,
        max_line_no=max_line_no,
        ref_keys=("expected_value", "erp_value"),
    )
    if extra:
        log.info("data validation LLM review added %d semantic finding(s)", len(extra))
    return extra


def validate_invoice_data(invoice: ExtractedInvoice, rules: Rules, pipeline: Pipeline, *,
                          ocr_confidence: float | None, english_text: str | None = None,
                          use_llm: bool | None = None) -> list[Discrepancy]:
    out: list[Discrepancy] = []
    h = invoice.header
    policies = rules.validation_policies
    tol = pipeline.arithmetic_abs_tolerance

    # 1. required header fields
    for field in rules.required_fields.header:
        if getattr(h, field, None) in (None, ""):
            out.append(_d("missing_required_field", policies.missing_field_action,
                          f"Required field '{field}' is missing", field_name=field))

    # 2. line items
    if not invoice.line_items:
        out.append(_d("no_line_items", pipeline.action_for("no_line_items"), "Invoice has no line items"))
    for li in invoice.line_items:
        for field in rules.required_fields.line_item:
            if getattr(li, field, None) in (None, ""):
                out.append(_d("missing_required_field", policies.missing_field_action,
                              f"Line {li.line_no}: required field '{field}' is missing",
                              field_name=field, line_no=li.line_no))

    # 3. values that could not be read as their data type
    for path, raw in (invoice.extras.get("invalid_fields") or {}).items():
        out.append(_d("invalid_data_type", pipeline.action_for("invalid_data_type"),
                      f"'{path}' has an unreadable value", field_name=path, invoice_value=raw))

    # 4. currency
    if h.currency and h.currency not in rules.accepted_currencies:
        out.append(_d("invalid_currency", policies.invalid_currency_action,
                      f"Currency {h.currency} is not accepted ({', '.join(rules.accepted_currencies)})",
                      field_name="currency", invoice_value=h.currency))

    # 5. arithmetic per line: qty x unit_price = total
    for li in invoice.line_items:
        if li.qty is not None and li.unit_price is not None and li.total is not None:
            expected = (li.qty * li.unit_price).quantize(Decimal("0.01"))
            if abs(expected - li.total) > tol:
                out.append(_d("line_total_mismatch", policies.total_mismatch_action,
                              f"Line {li.line_no}: {li.qty} x {li.unit_price} = {expected}, invoice says {li.total}",
                              field_name="total", line_no=li.line_no,
                              invoice_value=li.total, erp_value=expected))

    # 6. sum of lines vs subtotal, subtotal + tax vs total
    line_totals = [li.total for li in invoice.line_items if li.total is not None]
    lines_sum = sum(line_totals, Decimal(0)) if line_totals else None
    if lines_sum is not None and h.subtotal is not None and abs(lines_sum - h.subtotal) > tol:
        out.append(_d("subtotal_mismatch", policies.total_mismatch_action,
                      f"Line totals add up to {lines_sum}, subtotal says {h.subtotal}",
                      field_name="subtotal", invoice_value=h.subtotal, erp_value=lines_sum))
    base = h.subtotal if h.subtotal is not None else lines_sum
    if base is not None and h.tax_amount is not None and h.total_amount is not None:
        expected_total = base + h.tax_amount
        if abs(expected_total - h.total_amount) > tol:
            out.append(_d("total_mismatch", policies.total_mismatch_action,
                          f"Subtotal {base} + tax {h.tax_amount} = {expected_total}, total says {h.total_amount}",
                          field_name="total_amount", invoice_value=h.total_amount, erp_value=expected_total))

    # 7. dates
    if h.invoice_date and h.invoice_date > date.today() + timedelta(days=1):
        out.append(_d("invalid_dates", pipeline.action_for("invalid_dates"),
                      f"Invoice date {h.invoice_date} is in the future", field_name="invoice_date",
                      invoice_value=h.invoice_date))
    if h.invoice_date and h.due_date and h.due_date < h.invoice_date:
        out.append(_d("invalid_dates", pipeline.action_for("invalid_dates"),
                      f"Due date {h.due_date} is before invoice date {h.invoice_date}", field_name="due_date",
                      invoice_value=h.due_date))

    # 8. OCR quality
    if ocr_confidence is not None and ocr_confidence < pipeline.ocr.min_confidence:
        out.append(_d("low_ocr_confidence", pipeline.action_for("low_ocr_confidence"),
                      f"OCR confidence {ocr_confidence:.0f} is below {pipeline.ocr.min_confidence:.0f}; "
                      "check the extracted values against the document",
                      invoice_value=f"{ocr_confidence:.1f}"))

    # 9. LLM semantic review (Layer 2 via LiteLLM Router; fail-soft)
    run_llm = pipeline.validation_llm.enabled if use_llm is None else use_llm
    if run_llm:
        out.extend(
            review_invoice_data_with_llm(
                invoice,
                rules,
                pipeline,
                deterministic_findings=out,
                english_text=english_text,
            )
        )
    return out
