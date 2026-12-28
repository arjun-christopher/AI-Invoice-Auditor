"""English invoice text -> ExtractedInvoice (structured JSON).

The LLM returns values as strings; this module converts them leniently
(core_agents/coerce.py). A value that cannot be read becomes None and is listed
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

from pydantic import BaseModel, Field

from config.config import get_settings
from core_agents.domain import EmailMetadata, ExtractedInvoice, InvoiceHeader, LineItem
from core_agents import coerce
from config import prompts
from integrations import guardrails, llm
from core_agents.metadata import po_from_text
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

# Literal JSON schema placeholders that small local fallback models (e.g. qwen3:1.7b)
# sometimes echo verbatim from OUTPUT_SHAPE instead of returning real values or null.
_SCHEMA_PLACEHOLDERS = frozenset({
    "string",
    "string or null",
    "str",
    "str or null",
    "integer",
    "integer or null",
    "int",
    "int or null",
    "number",
    "number or null",
    "float",
    "float or null",
    "decimal",
    "decimal or null",
    "date",
    "date or null",
    "null",
    "none",
    "<any other useful field>",
})
_ANGLE_PLACEHOLDER_RE = re.compile(r"^<[^<>]{1,60}>$")

# Signals used ONLY when local Ollama fallback serves parse_invoice() to reject
# non-invoice documents (diagrams, screenshots, prose) and prevent small-model
# hallucinations or placeholder echoes from entering awaiting_review.
_BILLING_SIGNALS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("invoice_id_label", re.compile(
        r"\b(?:invoice\s*(?:no\.?|num(?:ber)?|#|id|:)"
        r"|inv(?:oice)?\s+[A-Z]{1,6}[-/]?\d+"
        r"|local\s+inv(?:oice)?\s*(?:no\.?|#|:)"
        r"|rechnungsnummer|factura\s*(?:n[oº°.]?)?"
        r"|tax\s+invoice|proforma\s+invoice|receipt\s*(?:no\.?|#))\b",
        re.IGNORECASE,
    )),
    ("debit_credit_note", re.compile(r"\b(?:debit|credit)\s+note\b", re.IGNORECASE)),
    ("po_label", re.compile(
        r"\b(?:po\s*(?:no\.?|number|#|:)|p\.o\.|purchase\s+order|bestellnummer|referencia\s+de\s+pedido|po-\d+)\b",
        re.IGNORECASE,
    )),
    ("party_label", re.compile(
        r"\b(?:bill\s+to|billed\s+to|invoice\s+to|payable\s+to|remit\s+to|sold\s+to|ship\s+to)\b",
        re.IGNORECASE,
    )),
    ("subtotal_label", re.compile(r"\b(?:sub\s*-?\s*total|zwischensumme|total\s+excluding\s+tax)\b", re.IGNORECASE)),
    ("tax_label", re.compile(r"\b(?:vat\b|gst\b|mwst\b|iva\b|tax\s*(?:\(|:|amount|total)|total\s+vat)\b", re.IGNORECASE)),
    ("total_label", re.compile(
        r"\b(?:total\s+amount(?:\s+due)?|amount\s+due|grand\s+total|total\s+including\s+tax|gesamtbetrag|balance\s+due)\b",
        re.IGNORECASE,
    )),
    ("line_header_label", re.compile(
        r"\b(?:unit\s+price|qty\b|quantity|item\s+code|charge\s+description|sku-\d+)\b",
        re.IGNORECASE,
    )),
)
_MONETARY_SIGNAL_RE = re.compile(
    r"(?:[$€£₹]\s*\d[\d,.]*"
    r"|\d[\d,.]*\s*[$€£₹]"
    r"|\b(?:USD|EUR|GBP|INR|VND|JPY|CAD|AUD|CHF|SGD|CNY|MXN)\b\s*\d[\d,.]*"
    r"|\d[\d,.]*\s*\b(?:USD|EUR|GBP|INR|VND|JPY|CAD|AUD|CHF|SGD|CNY|MXN)\b"
    r"|\b(?:sub\s*-?\s*total|total(?:\s+(?:amount(?:\s+due)?|due|including\s+tax|excluding\s+tax|vat))?|"
    r"tax|vat|gst|mwst|iva|amount(?:\s+due)?|unit\s+price|price)\b[^a-z\n]{0,20}\d[\d,.]*)",
    re.IGNORECASE,
)
_ISO_CURRENCIES = ("EUR", "USD", "GBP", "INR", "VND", "JPY", "CAD", "AUD", "CHF", "SGD", "CNY", "MXN")
_PIPE_LINE_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9\-_/.]{1,30})\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*$"
)
_SPACE_LINE_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9\s\-&/()]{2,50}?)\s+(\d+(?:[.,]\d+)?)\s+(\d[\d,.]*)\s+(\d[\d,.]*)\s*$"
)
_AMOUNT_VAL_RE = r"([($€£₹]?\s*\d[\d,.]*\s*[$€£₹]?)"


def _strip_schema_placeholder(value: Any) -> Any:
    """Return None when a model echoes an OUTPUT_SHAPE type placeholder verbatim."""
    if not isinstance(value, str):
        return value
    norm = " ".join(value.strip().lower().split())
    if not norm or norm in _SCHEMA_PLACEHOLDERS or _ANGLE_PLACEHOLDER_RE.fullmatch(norm):
        return None
    return value


def _served_by_ollama() -> bool:
    """Return True if the last LLM call was served by a local Ollama fallback model."""
    served = llm.last_served_model() or ""
    return served.startswith(("ollama_chat/", "ollama/"))


def _looks_like_invoice_text(text: str) -> bool:
    """Check whether English document text carries genuine invoice/billing evidence."""
    if not text or not text.strip():
        return False
    if not _MONETARY_SIGNAL_RE.search(text):
        return False
    matched = {name for name, pat in _BILLING_SIGNALS if pat.search(text)}
    return len(matched) >= 2 or "invoice_id_label" in matched or "debit_credit_note" in matched


def _is_grounded_in_text(value: Any, text: str) -> bool:
    """Verify a string field returned by a small local model actually appears in the text."""
    if not isinstance(value, str):
        return value is not None
    norm_val = " ".join(value.strip().lower().split())
    if not norm_val:
        return False
    norm_text = " ".join(text.lower().split())
    if norm_val in norm_text:
        return True
    tokens = [t for t in re.findall(r"[a-z0-9]{2,}", norm_val) if t not in {"the", "and", "for", "inc", "ltd", "gmbh"}]
    if not tokens:
        return False
    hits = sum(1 for t in tokens if t in norm_text)
    return hits >= max(1, (len(tokens) + 1) // 2)


def _extract_ollama_fallback_data(english_text: str) -> dict[str, Any]:
    """Deterministic fallback extractor used ONLY when local Ollama leaves fields empty/placeholder."""
    lines = [ln.strip() for ln in english_text.splitlines() if ln.strip()]
    header: dict[str, Any] = {}

    # Vendor name: first non-label, non-address, non-separator line
    _non_vendor = re.compile(
        r"^(?:[-_=]{3,}|invoice\b|debit\b|credit\b|date\b|po\b|purchase\b|bill\s+to|payable\s+to|"
        r"item\s+code|sku|description|subtotal|tax|vat|total|\d+\s+)",
        re.IGNORECASE,
    )
    for ln in lines[:4]:
        if len(ln) >= 3 and not _non_vendor.search(ln) and ":" not in ln:
            header["vendor_name"] = ln
            break

    # Invoice number
    m_inv = re.search(
        r"(?:local\s+inv(?:oice)?\s*(?:no\.?|#)?|invoice\s*(?:no\.?|num(?:ber)?|#|id)?|"
        r"rechnungsnummer|factura\s*(?:n[oº°.]?)?)\s*[:#]\s*([A-Za-z0-9][A-Za-z0-9\-_/]{1,40})",
        english_text,
        re.IGNORECASE,
    )
    if not m_inv:
        m_inv = re.search(r"\binvoice\s+([A-Z]{1,6}[-/][A-Za-z0-9\-/]{2,30})\b", english_text)
    if m_inv:
        header["invoice_no"] = m_inv.group(1).strip()

    # Dates
    m_date = re.search(
        r"(?:invoice\s+date|rechnungsdatum|fecha|\bdate)\s*[:]\s*([A-Za-z0-9.,\-/\s]{6,25}?)(?=\s{2,}|payment|ref|\n|$)",
        english_text,
        re.IGNORECASE,
    )
    if m_date:
        header["invoice_date"] = m_date.group(1).strip()
    m_due = re.search(
        r"(?:due\s+date|payment\s+due)\s*[:]\s*([A-Za-z0-9.,\-/\s]{6,25}?)(?=\s{2,}|\n|$)",
        english_text,
        re.IGNORECASE,
    )
    if m_due:
        header["due_date"] = m_due.group(1).strip()

    # Currency (ISO code first, else build_invoice handles symbols)
    for code in _ISO_CURRENCIES:
        if re.search(rf"\b{code}\b", english_text):
            header["currency"] = code
            break

    # Subtotal, Tax, Total
    m_sub = re.search(
        rf"(?:sub\s*-?\s*total|total\s+excluding\s+tax|zwischensumme)\s*[:]?\s*{_AMOUNT_VAL_RE}",
        english_text,
        re.IGNORECASE,
    )
    if m_sub:
        header["subtotal"] = m_sub.group(1).strip()

    m_tax = re.search(
        rf"(?:total\s+vat|(?:vat|tax|mwst|iva|gst)(?:\s*\([^)]*\))?)\s*[:]?\s*{_AMOUNT_VAL_RE}",
        english_text,
        re.IGNORECASE,
    )
    if m_tax:
        header["tax_amount"] = m_tax.group(1).strip()

    m_tot = re.search(
        rf"(?:total\s+including\s+tax|total\s+amount(?:\s+due)?|grand\s+total|gesamtbetrag|^\s*total)\s*[:]?\s*{_AMOUNT_VAL_RE}",
        english_text,
        re.IGNORECASE | re.MULTILINE,
    )
    if m_tot:
        header["total_amount"] = m_tot.group(1).strip()

    # Line items: pipe-delimited table, space-delimited table, or single-item key-value block
    items: list[dict[str, Any]] = []
    for ln in lines:
        m_pipe = _PIPE_LINE_RE.match(ln)
        if m_pipe:
            code, desc, qty, price, total = (g.strip() for g in m_pipe.groups())
            if not re.search(r"\d", qty) and not re.search(r"\d", price) and not re.search(r"\d", total):
                continue
            items.append({
                "line_no": len(items) + 1,
                "item_code": code,
                "description": desc,
                "qty": qty,
                "unit_price": price,
                "total": total,
            })

    if not items:
        _skip_row = re.compile(r"^(?:subtotal|sub-total|tax|vat|gst|total|grand|amount|item\s+qty)", re.IGNORECASE)
        for ln in lines:
            if _skip_row.match(ln):
                continue
            m_sp = _SPACE_LINE_RE.match(ln)
            if m_sp:
                desc, qty, price, total = (g.strip() for g in m_sp.groups())
                items.append({
                    "line_no": len(items) + 1,
                    "item_code": None,
                    "description": desc,
                    "qty": qty,
                    "unit_price": price,
                    "total": total,
                })

    if not items:
        m_desc = re.search(r"description\s*:\s*(.+)", english_text, re.IGNORECASE)
        m_qty = re.search(r"quantity\s*:\s*([0-9.,]+)", english_text, re.IGNORECASE)
        m_up = re.search(rf"unit\s+price\s*:\s*{_AMOUNT_VAL_RE}", english_text, re.IGNORECASE)
        if m_desc and (m_qty or m_up):
            items.append({
                "line_no": 1,
                "item_code": None,
                "description": m_desc.group(1).strip(),
                "qty": m_qty.group(1).strip() if m_qty else None,
                "unit_price": m_up.group(1).strip() if m_up else None,
                "total": header.get("subtotal"),
            })

    return {"header": header, "line_items": items, "extras": {}}


def _sanitize_ollama_data(data: dict[str, Any], english_text: str) -> dict[str, Any]:
    """Drop ungrounded small-model hallucinations and backfill missing fields from text."""
    clean_header: dict[str, Any] = {}
    for k, v in (data.get("header") or {}).items():
        v = _strip_schema_placeholder(v)
        if v is not None and _is_grounded_in_text(v, english_text):
            clean_header[k] = v

    clean_lines: list[dict[str, Any]] = []
    for raw_line in data.get("line_items") or []:
        if not isinstance(raw_line, dict):
            continue
        item: dict[str, Any] = {}
        for k, v in raw_line.items():
            if k == "line_no":
                continue
            v = _strip_schema_placeholder(v)
            if v is not None and _is_grounded_in_text(v, english_text):
                item[k] = v
        if item:
            item["line_no"] = len(clean_lines) + 1
            clean_lines.append(item)

    fallback = _extract_ollama_fallback_data(english_text)
    for k, v in fallback["header"].items():
        if not clean_header.get(k) and v is not None:
            clean_header[k] = v
    if not clean_lines and fallback["line_items"]:
        clean_lines = fallback["line_items"]

    return {
        "header": clean_header,
        "line_items": clean_lines,
        "extras": data.get("extras") or {},
    }


class _RawParsedInvoiceSchema(BaseModel):
    """Loose intermediate Pydantic schema validating raw LLM JSON before field coercion."""

    header: dict[str, Any]
    line_items: list[Any] = Field(default_factory=list)
    extras: dict[str, Any] = Field(default_factory=dict)


_PARSING_SCHEMA_GUARD = guardrails.SchemaGuard(_RawParsedInvoiceSchema, name="invoice_parsing_schema")


def _call_llm(english_text: str) -> dict[str, Any]:
    """Prompt the reasoning LLM for structured invoice JSON and validate the raw schema with retries."""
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
            validated = _PARSING_SCHEMA_GUARD.validate_dict(
                {
                    "header": data.get("header"),
                    "line_items": data.get("line_items") or [],
                    "extras": data.get("extras") if isinstance(data.get("extras"), dict) else {},
                }
            )
            return validated.model_dump()
        except (llm.LLMOutputError, ValueError) as exc:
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
        raw = _strip_schema_placeholder(raw_header.get(field))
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
            raw = _strip_schema_placeholder(raw_line.get(field))
            value = coerce.parse_decimal(raw) if field in _DECIMAL_LINE else coerce.clean_text(raw)
            if raw not in (None, "") and value is None:
                invalid[f"line_items[{i}].{field}"] = str(raw)
            item[field] = value
        if any(item[f] is not None for f in ("item_code", "description", "qty", "unit_price", "total")):
            lines.append(LineItem(**item))
    lines = [li.model_copy(update={"line_no": n}) for n, li in enumerate(lines, start=1)]   # renumber 1..n

    extras = {
        k: v
        for k, v in (data.get("extras") or {}).items()
        if isinstance(k, str)
        and _strip_schema_placeholder(k) is not None
        and _strip_schema_placeholder(v) is not None
    }
    if invalid:
        extras["invalid_fields"] = invalid
    if derived:
        extras["derived"] = derived
    return ExtractedInvoice(header=InvoiceHeader(**header), line_items=lines, extras=extras)


def parse_invoice(english_text: str, metadata: EmailMetadata | None = None) -> ExtractedInvoice:
    """Parse English invoice text into a typed ExtractedInvoice with Ollama fallback sanitization.

    Calls the reasoning LLM, applies billing-signal checks and regex backfill when served by
    local Ollama, coerces fields via ``build_invoice``, and raises ValueError if no core invoice
    fields or line items are present.
    """
    data = _call_llm(english_text)
    if _served_by_ollama():
        if not _looks_like_invoice_text(english_text):
            raise ValueError("the document does not look like an invoice (no invoice fields found)")
        data = _sanitize_ollama_data(data, english_text)
    invoice = build_invoice(data, english_text=english_text, metadata=metadata)
    h = invoice.header
    if not any([h.invoice_no, h.total_amount, h.vendor_name, h.vendor_id, invoice.line_items]):
        raise ValueError("the document does not look like an invoice (no invoice fields found)")
    return invoice
