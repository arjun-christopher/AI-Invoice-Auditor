"""English invoice text -> ExtractedInvoice (structured JSON).

The LLM returns values as strings; this module converts them leniently
(agents/coerce.py). A value that cannot be read becomes None and is listed
in extras["invalid_fields"], which data validation reports as
invalid_data_type. One unreadable date never fails the whole invoice.

Fallbacks without the LLM:
  * po_number: regex on the text, then on the e-mail subject (metadata)
  * vendor_id: regex "VEND-001" style codes in the text
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from config.config import get_settings
from agents.domain import EmailMetadata, ExtractedInvoice, InvoiceHeader, LineItem
from agents import coerce
from config import prompts
from integrations import llm
from agents.metadata import po_from_text
from config.rules import load_rules

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 2
VENDOR_ID_RE = re.compile(r"\bVEND-\d+\b", re.IGNORECASE)

OUTPUT_SHAPE = {
    "header": {k: "string or null" for k in InvoiceHeader.model_fields},
    "line_items": [{"line_no": "integer", **{k: "string or null" for k in LineItem.model_fields if k != "line_no"}}],
    "extras": {"<any other useful field>": "string"},
}
_DECIMAL_HEADER = {"subtotal", "tax_amount", "total_amount"}
_DATE_HEADER = {"invoice_date", "due_date"}
_DECIMAL_LINE = {"qty", "unit_price", "total"}


def _call_llm(english_text: str) -> dict[str, Any]:
    prompt = prompts.render("invoice_parsing", output_shape=json.dumps(OUTPUT_SHAPE, indent=2), text=english_text)
    system = prompts.persona("invoice_parser")
    model = get_settings().LLM_REASONING_MODEL
    last_error: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        try:
            data = llm.complete_json(prompt, model=model, system=system, max_tokens=4096)
            if not isinstance(data.get("header"), dict):
                raise llm.LLMOutputError("missing 'header' object")
            if not isinstance(data.get("line_items", []), list):
                raise llm.LLMOutputError("'line_items' must be a list")
            return data
        except llm.LLMOutputError as exc:
            last_error = exc
            prompt += f"\n\nYour previous answer was invalid ({exc}). Return ONLY the JSON object."
    raise llm.LLMOutputError(f"structured parsing failed: {last_error}")


def build_invoice(data: dict[str, Any], *, english_text: str,
                  metadata: EmailMetadata | None) -> ExtractedInvoice:
    """Convert raw LLM JSON into a typed invoice. Pure function (unit tested)."""
    rules = load_rules()
    invalid: dict[str, str] = {}
    raw_header = data.get("header") or {}

    header: dict[str, Any] = {}
    for field in InvoiceHeader.model_fields:
        raw = raw_header.get(field)
        if field in _DECIMAL_HEADER:
            value = coerce.parse_decimal(raw)
        elif field in _DATE_HEADER:
            value = coerce.parse_date(raw)
        elif field == "currency":
            value = coerce.normalize_currency(raw, rules.currency_symbol_map)
        else:
            value = coerce.clean_text(raw)
        if raw not in (None, "") and value is None:
            invalid[f"header.{field}"] = str(raw)
        header[field] = value

    derived: dict[str, str] = {}
    if not header["po_number"]:
        po = po_from_text(english_text, metadata.subject if metadata else None)
        if po:
            header["po_number"] = po
            derived["po_number"] = "found in invoice text / e-mail subject"
    elif header["po_number"]:
        header["po_number"] = po_from_text(header["po_number"]) or header["po_number"]
    if not header["vendor_id"]:
        m = VENDOR_ID_RE.search(english_text)
        if m:
            header["vendor_id"] = m.group(0).upper()
            derived["vendor_id"] = "found in invoice text"
    if not header["currency"]:
        # a currency symbol anywhere in the text, e.g. "€ 1.000,00"
        for symbol, code in rules.currency_symbol_map.items():
            if symbol in english_text:
                header["currency"] = code
                derived["currency"] = f"symbol {symbol} in invoice text"
                break

    lines: list[LineItem] = []
    for i, raw_line in enumerate(data.get("line_items") or [], start=1):
        if not isinstance(raw_line, dict):
            continue
        item: dict[str, Any] = {"line_no": i}
        for field in LineItem.model_fields:
            if field == "line_no":
                continue
            raw = raw_line.get(field)
            value = coerce.parse_decimal(raw) if field in _DECIMAL_LINE else coerce.clean_text(raw)
            if raw not in (None, "") and value is None:
                invalid[f"line_items[{i}].{field}"] = str(raw)
            item[field] = value
        if any(item[f] is not None for f in ("item_code", "description", "qty", "unit_price", "total")):
            lines.append(LineItem(**item))
    lines = [li.model_copy(update={"line_no": n}) for n, li in enumerate(lines, start=1)]   # renumber 1..n

    extras = {k: v for k, v in (data.get("extras") or {}).items() if isinstance(k, str)}
    if invalid:
        extras["invalid_fields"] = invalid
    if derived:
        extras["derived"] = derived
    return ExtractedInvoice(header=InvoiceHeader(**header), line_items=lines, extras=extras)


def parse_invoice(english_text: str, metadata: EmailMetadata | None = None) -> ExtractedInvoice:
    data = _call_llm(english_text)
    invoice = build_invoice(data, english_text=english_text, metadata=metadata)
    h = invoice.header
    if not any([h.invoice_no, h.total_amount, h.vendor_name, h.vendor_id, invoice.line_items]):
        raise ValueError("the document does not look like an invoice (no invoice fields found)")
    return invoice
