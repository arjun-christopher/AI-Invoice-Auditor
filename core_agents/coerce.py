"""Lenient value parsing for extracted invoice fields.

The LLM returns strings exactly as printed on the invoice ("1.234,56",
"02.05.2025", "€"). These helpers turn them into Decimal / date / ISO
currency, or return None when a value cannot be read (the caller then
records it as an invalid field instead of failing the whole invoice).
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

_NUM_CLEAN = re.compile(r"[^\d,.\-]")
_DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d.%m.%y",
                 "%d %B %Y", "%d %b %Y", "%d-%b-%Y", "%d-%B-%Y", "%B %d, %Y", "%b %d, %Y", "%d %B, %Y")


def parse_decimal(value: object) -> Decimal | None:
    """'1.234,56' -> 1234.56, '1,234.56' -> 1234.56, '€ 12,00' -> 12.00, 50 -> 50."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    text = str(value).strip()
    negative = text.startswith("(") and text.endswith(")")
    text = _NUM_CLEAN.sub("", text)
    if not text or not re.search(r"\d", text):
        return None
    if "," in text and "." in text:
        # the right-most separator is the decimal separator
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        head, _, tail = text.rpartition(",")
        if text.count(",") > 1 or len(tail) == 3:
            # "1,234,567" or "1,250": commas are thousands separators
            text = text.replace(",", "")
        else:
            # "12,50": comma is the decimal separator (European style)
            text = head + "." + tail
    elif text.count(".") > 1:
        text = text.replace(".", "")
    try:
        result = Decimal(text)
    except InvalidOperation:
        return None
    return -result if negative else result


def parse_date(value: object) -> date | None:
    """Parse ISO-8601 timestamps or common localized date strings into a ``date``, or return ``None``."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    text = text.split("T")[0] if re.match(r"\d{4}-\d{2}-\d{2}T", text) else text
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def normalize_currency(value: object, symbol_map: dict[str, str]) -> str | None:
    """'€' -> EUR, 'eur' -> EUR, 'US$' -> USD (via '$'). Unknown text -> as-is uppercased
    (so the invalid currency check can report it)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text in symbol_map:
        return symbol_map[text]
    upper = text.upper()
    if re.fullmatch(r"[A-Z]{3}", upper):
        return upper
    for symbol, code in symbol_map.items():
        if symbol in text:
            return code
    return upper[:3] if len(upper) >= 3 else upper


def clean_text(value: object) -> str | None:
    """Collapse internal whitespace to single spaces and return ``None`` for empty or ``None`` input."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None
