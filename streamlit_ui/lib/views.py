"""Reusable Streamlit blocks, page header & visual theme."""
from __future__ import annotations

import base64
import html
import inspect
import json
import re
import threading
from collections.abc import Callable
from typing import Any

import pandas as pd
import streamlit as st

from lib import api, db

APP_TITLE = "AI Invoice Auditor"
RECENT_DROPDOWN_LIMIT = 5
_TEXT_INPUT_PARAMS = frozenset(inspect.signature(st.text_input).parameters)
_SEARCH_TOKEN_SPLIT = re.compile(r"[\s,|·]+")

ZOOM_MIN_PCT = 50
ZOOM_MAX_PCT = 250
ZOOM_STEP_PCT = 25
ZOOM_DEFAULT_PCT = 100

STATUS_LABELS = {
    "new": "New",
    "duplicate": "Duplicate",
    "extracted": "Extracted",
    "awaiting_review": "Awaiting Review",
    "approved": "Approved",
    "rejected": "Rejected",
    "auto_rejected": "Auto Rejected",
    "validation_error": "Validation Error",
    "failed": "Failed",
    "approve": "Approve",
    "manual_review": "Manual Review",
    "reject": "Reject",
    "auto_reject": "Auto Reject",
    "revalidate": "Revalidate",
    "pending": "Pending",
    "indexed": "Indexed",
    "index_failed": "Index Failed",
}

BADGE = {
    "approve": ":green[Approve]",
    "manual_review": ":orange[Manual Review]",
    "reject": ":red[Reject]",
    "new": ":blue[New]",
    "duplicate": ":gray[Duplicate]",
    "extracted": ":blue[Extracted]",
    "awaiting_review": ":orange[Awaiting Review]",
    "approved": ":green[Approved]",
    "rejected": ":red[Rejected]",
    "auto_rejected": ":red[Auto Rejected]",
    "validation_error": ":red[Validation Error]",
    "failed": ":red[Failed]",
}


def format_status(value: str | None) -> str:
    """Return a clean human-readable label for any status, recommendation, or index state."""
    raw = str(value or "").strip()
    if not raw:
        return "-"
    key = raw.lower()
    return STATUS_LABELS.get(key) or raw.replace("_", " ").title()


def status_badge(value: str | None) -> str:
    """Return a color-coded human-readable Markdown badge for any invoice status or recommendation."""
    raw = str(value or "").strip()
    if not raw:
        return "-"
    key = raw.lower()
    return BADGE.get(key) or format_status(raw)

CHAT_AVATARS = {
    "user": ":material/person:",
    "assistant": ":material/auto_awesome:",
}

_ANSWER_SOURCE_LABELS = {
    "sql": "SQL",
    "rag": "RAG",
    "cache": "Cache",
    "assistant": "Assistant",
}

LANGUAGE_NAMES: dict[str, str] = {
    "af": "Afrikaans",
    "ar": "Arabic",
    "bg": "Bulgarian",
    "bn": "Bengali",
    "bs": "Bosnian",
    "ca": "Catalan",
    "cs": "Czech",
    "cy": "Welsh",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "fi": "Finnish",
    "fr": "French",
    "ga": "Irish",
    "gl": "Galician",
    "gu": "Gujarati",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "id": "Indonesian",
    "is": "Icelandic",
    "it": "Italian",
    "ja": "Japanese",
    "kn": "Kannada",
    "ko": "Korean",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "mk": "Macedonian",
    "ml": "Malayalam",
    "mr": "Marathi",
    "ms": "Malay",
    "mt": "Maltese",
    "nb": "Norwegian Bokmal",
    "ne": "Nepali",
    "nl": "Dutch",
    "nn": "Norwegian Nynorsk",
    "no": "Norwegian",
    "pa": "Punjabi",
    "pl": "Polish",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sk": "Slovak",
    "sl": "Slovenian",
    "so": "Somali",
    "sq": "Albanian",
    "sr": "Serbian",
    "sv": "Swedish",
    "sw": "Swahili",
    "ta": "Tamil",
    "te": "Telugu",
    "th": "Thai",
    "tl": "Tagalog",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "vi": "Vietnamese",
    "zh": "Chinese",
    "zh-cn": "Chinese",
    "zh-tw": "Chinese",
}

SEARCH_HELP_ITEMS: tuple[tuple[str, str], ...] = (
    ("Default", "Shows the 5 most recent invoices; clear the box to reset."),
    ("Search by", "Invoice ID, invoice no., vendor name/ID, PO no., file name, status, amount, currency, or date (YYYY-MM-DD)."),
    ("Partial match", "Case-insensitive; any fragment matches (e.g. hafen, 1004, eur)."),
    ("Combine terms", "Enter multiple terms in any order (spaces, commas, | or ·); all must match (e.g. Acme PO-1004)."),
    ("Top 5 cap", "Dropdown shows the 5 newest matches; add another term to narrow to one invoice."),
)


def format_language(code: str | None, *, empty: str = "-") -> str:
    """Format an ISO language code as 'Full Name (code)', e.g. 'German (de)'."""
    raw = str(code or "").strip()
    if not raw:
        return empty
    low = raw.lower()
    if low in LANGUAGE_NAMES:
        return f"{LANGUAGE_NAMES[low]} ({low})"
    base = low.split("-", 1)[0].split("_", 1)[0]
    if base in LANGUAGE_NAMES:
        return f"{LANGUAGE_NAMES[base]} ({low})"
    return raw


def live_input_kwargs(delay: str = "200ms") -> dict[str, Any]:
    """Return Streamlit live-commit kwargs when supported by the installed version."""
    return {"live": delay} if "live" in _TEXT_INPUT_PARAMS else {}


def search_title_with_help_html(title: str) -> str:
    """Render the search container title alongside a themed hover '?' help icon."""
    items_html = "".join(
        f"<li><strong>{html.escape(label)}:</strong> {html.escape(desc)}</li>"
        for label, desc in SEARCH_HELP_ITEMS
    )
    return (
        '<div class="search-title-row">'
        f'<span class="search-title-text">{html.escape(title)}</span>'
        '<span class="search-help-wrap">'
        '<span class="search-help-icon" tabindex="0" role="button" aria-label="How search works">?</span>'
        '<div class="search-help-tooltip" role="tooltip">'
        '<div class="search-help-heading">How Search Works</div>'
        f'<ul class="search-help-list">{items_html}</ul>'
        "</div>"
        "</span>"
        "</div>"
    )


def chat_avatar(role: str | None) -> str:
    """Return a distinct Material Symbols icon for human vs AI chat messages."""
    return CHAT_AVATARS.get((role or "").strip().lower(), CHAT_AVATARS["assistant"])


def format_answer_source(answer_source: str | None) -> str:
    """Format the query execution source in a short, precise, professional label."""
    raw = str(answer_source or "").strip()
    if not raw:
        return "Answered via Assistant"
    key = raw.lower()
    label = _ANSWER_SOURCE_LABELS.get(key)
    if label is None:
        label = raw.upper() if len(raw) <= 3 else raw.replace("_", " ").title()
    return f"Answered via {label}"


def processing_indicator_html(message: str = "Analyzing audit records...") -> str:
    """Render an inline animated processing spinner matching Streamlit's spinner style."""
    return (
        '<div class="assistant-processing" role="status" aria-live="polite">'
        '<span class="assistant-spinner" aria-hidden="true"></span>'
        f"<span>{html.escape(message)}</span>"
        "</div>"
    )


class QueryJob:
    """Thread-safe handle for an Audit Assistant query running in the background."""

    def __init__(self, question: str) -> None:
        """Initialize synchronization primitives and default status for a background query."""
        self.question = question
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._cancelled = False
        self._status: str = "Analyzing audit records..."
        self._answer: str | None = None
        self._meta: str | None = None
        self._error: str | None = None
        self._trace_id: str | None = None
        self._guardrail_blocked: bool = False

    def cancel(self) -> None:
        """Mark the query job as cancelled so the UI ignores its result upon completion."""
        with self._lock:
            self._cancelled = True

    @property
    def cancelled(self) -> bool:
        """Return True if ``cancel()`` has been called on this job."""
        with self._lock:
            return self._cancelled

    def set_status(self, message: str) -> None:
        """Update the current progress status string if ``message`` is non-empty."""
        clean = str(message or "").strip()
        if clean:
            with self._lock:
                self._status = clean

    @property
    def status_text(self) -> str:
        """Return the latest thread-safe progress message for the running query."""
        with self._lock:
            return self._status

    def finish(
        self,
        *,
        answer: str | None = None,
        meta: str | None = None,
        error: str | None = None,
        trace_id: str | None = None,
        guardrail_blocked: bool = False,
    ) -> None:
        """Store the final answer or error fields and signal the ``done`` event."""
        with self._lock:
            self._answer = answer
            self._meta = meta
            self._error = error
            self._trace_id = trace_id
            self._guardrail_blocked = guardrail_blocked
        self.done.set()

    @property
    def guardrail_blocked(self) -> bool:
        """Return True when the backend declined the query via a Responsible AI guardrail."""
        with self._lock:
            return self._guardrail_blocked

    @property
    def trace_id(self) -> str | None:
        """Return the backend trace ID recorded when the query finished, or None."""
        with self._lock:
            return self._trace_id

    def result(self) -> tuple[str | None, str | None, str | None]:
        """Return a thread-safe (answer, meta, error) snapshot."""
        with self._lock:
            return self._answer, self._meta, self._error


_GUARDRAIL_REFUSAL_PREFIXES = (
    "I cannot process that request because it appears to contain instructions that attempt to override",
    "I cannot assist with that request because it violates enterprise content safety policies.",
    "I'm the **Audit Assistant** for **AI Invoice Auditor**, so I can only answer questions about",
)


def _is_guardrail_refusal_response(res: dict[str, Any], status_text: str) -> bool:
    """Return True when a query response or stream status indicates a guardrail refusal."""
    if bool(res.get("guardrail_blocked")):
        return True
    if "declined by responsible ai guardrail" in (status_text or "").lower():
        return True
    answer = " ".join(str(res.get("answer") or "").split())
    return any(answer.startswith(prefix) for prefix in _GUARDRAIL_REFUSAL_PREFIXES)


def start_query_job(
    question: str,
    invoice_id: str | None = None,
    vendor: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> QueryJob:
    """Run api.ask_stream() (or api.ask() when monkeypatched/fallback) on a daemon thread
    so switching Streamlit pages never aborts it and live A2A SSE progress updates stream in."""
    job = QueryJob(question)
    ask_fn = api.ask
    use_stream = ask_fn is getattr(api, "_DEFAULT_ASK", None) and hasattr(api, "ask_stream")
    stream_fn = getattr(api, "ask_stream", None)
    prior_history = list(history) if history else None

    def _run() -> None:
        try:
            if use_stream and callable(stream_fn):
                res = stream_fn(
                    question,
                    invoice_id,
                    vendor,
                    history=prior_history,
                    on_status=job.set_status,
                )
            elif prior_history:
                try:
                    res = ask_fn(question, invoice_id, vendor, history=prior_history)
                except TypeError:
                    res = ask_fn(question, invoice_id, vendor)
            else:
                res = ask_fn(question, invoice_id, vendor)
            answer = (res.get("answer") or "").strip() or "No answer available."
            meta = format_answer_source(res.get("answer_source"))
            blocked = _is_guardrail_refusal_response(res, job.status_text)
            job.finish(answer=answer, meta=meta, trace_id=res.get("trace_id"), guardrail_blocked=blocked)
        except api.AgentError as exc:
            job.finish(error=exc.detail)
        except Exception as exc:  # noqa: BLE001
            job.finish(error=f"Failed to analyze audit records: {exc}")

    threading.Thread(target=_run, name="audit-assistant-query", daemon=True).start()
    return job


def _clean_text(value: Any) -> str:
    """Convert any scalar value to a stripped string, returning an empty string for None/NaN."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def format_detected_at(value: Any) -> str:
    """Safely format a timestamp as YYYY-MM-DD HH:MM (empty string on None/NaT)."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M")
    return str(value).strip()


def _row_search_text(row: dict[str, Any], label_fn: Callable[[dict[str, Any]], str] | None = None) -> str:
    """Concatenate searchable invoice fields and optional display label into a lowercase string."""
    parts = [
        _clean_text(row.get("invoice_id")),
        _clean_text(row.get("invoice_no")),
        _clean_text(row.get("file_name")),
        _clean_text(row.get("po_number")),
        _clean_text(row.get("vendor_id")),
        _clean_text(row.get("vendor_name")),
        _clean_text(row.get("status")),
        format_status(row.get("status")) if _clean_text(row.get("status")) else "",
        _clean_text(row.get("system_recommendation")),
        format_status(row.get("system_recommendation")) if _clean_text(row.get("system_recommendation")) else "",
        _clean_text(row.get("total_amount")),
        _clean_text(row.get("currency")),
        format_detected_at(row.get("detected_at")),
    ]
    if label_fn is not None:
        try:
            parts.append(_clean_text(label_fn(row)))
        except Exception:
            pass
    return " ".join(p for p in parts if p).lower()


def filter_invoice_records(
    records: pd.DataFrame,
    query: str | None,
    *,
    label_fn: Callable[[dict[str, Any]], str] | None = None,
    limit: int = RECENT_DROPDOWN_LIMIT,
) -> tuple[pd.DataFrame, int]:
    """Filter invoice records dynamically by order-independent tokens and cap to the most recent `limit`.

    - Empty query -> returns the latest `limit` (5) records sorted by `detected_at` DESC.
    - Non-empty query -> every token (invoice ID, invoice no., vendor name, file name, PO, status, etc.,
      in any order) must match; returns the latest `limit` (5) matching records and total match count.
    """
    if records is None or records.empty:
        return (records if records is not None else pd.DataFrame()), 0

    ordered = records.copy()
    if "detected_at" in ordered.columns:
        ordered = ordered.sort_values(by="detected_at", ascending=False, na_position="last", kind="mergesort")

    tokens = [t for t in _SEARCH_TOKEN_SPLIT.split((query or "").strip().lower()) if t]
    if not tokens:
        return ordered.head(limit).reset_index(drop=True), len(ordered)

    mask = [
        all(tok in _row_search_text(row, label_fn) for tok in tokens)
        for row in ordered.to_dict(orient="records")
    ]
    matched = ordered.loc[mask]
    return matched.head(limit).reset_index(drop=True), len(matched)


def invoice_selector(
    records: pd.DataFrame,
    *,
    title: str,
    select_label: str,
    key_prefix: str,
    label_fn: Callable[[dict[str, Any]], str],
    limit: int = RECENT_DROPDOWN_LIMIT,
) -> str | None:
    """Render a live search + recent-5 dropdown toolbar for Review and Document Explorer pages."""
    total_records = len(records)
    search_key = f"{key_prefix}_search"
    select_key = f"{key_prefix}_select"

    with st.container(border=True):
        col_meta, col_search, col_select = st.columns([1.15, 1.45, 2.4], gap="medium", vertical_alignment="bottom")

        with col_search:
            input_kwargs: dict[str, Any] = {
                "placeholder": "Invoice ID, number, vendor, or file...",
                "key": search_key,
            }
            if "icon" in _TEXT_INPUT_PARAMS:
                input_kwargs["icon"] = ":material/search:"
            if "type" in _TEXT_INPUT_PARAMS and "live" in _TEXT_INPUT_PARAMS:
                input_kwargs["type"] = "search"
                input_kwargs["live"] = "200ms"
            search_query = st.text_input("Search invoices", **input_kwargs) or ""

        filtered, total_matches = filter_invoice_records(records, search_query, label_fn=label_fn, limit=limit)
        rows = filtered.to_dict(orient="records")
        labels = {str(row["invoice_id"]): label_fn(row) for row in rows if row.get("invoice_id") is not None}
        option_ids = list(labels.keys())

        with col_meta:
            st.markdown(search_title_with_help_html(title), unsafe_allow_html=True)
            if not search_query.strip():
                if total_records > limit:
                    st.caption(f"Showing latest {limit} of {total_records} invoice(s)")
                else:
                    st.caption(f"{total_records} invoice(s) available")
            elif total_matches == 0:
                st.caption(f"0 matches (out of {total_records})")
            elif total_matches == 1:
                st.caption("1 matching invoice")
            elif total_matches <= limit:
                st.caption(f"{total_matches} matching invoices")
            else:
                st.caption(f"Showing latest {limit} of {total_matches} matches")

        with col_select:
            if not option_ids:
                st.selectbox(
                    select_label,
                    options=[],
                    placeholder="No matching invoices found",
                    disabled=True,
                    key=f"{select_key}_empty",
                )
                selected: str | None = None
            else:
                if st.session_state.get(select_key) not in option_ids:
                    st.session_state[select_key] = option_ids[0]
                selected = st.selectbox(
                    select_label,
                    option_ids,
                    format_func=lambda iid: labels.get(iid, iid),
                    key=select_key,
                )

        if not option_ids:
            st.info(
                f"No invoices match **{search_query.strip()}**. "
                "Try searching by invoice ID, invoice number, vendor name, or file name."
            )
            return None

    return selected

_THEME_CSS = """
<style>
/* ---- Canvas & container spacing ---- */
[data-testid="stAppViewContainer"] {
    background-color: #f8fafc !important;
}
[data-testid="stHeader"] {
    background-color: rgba(248, 250, 252, 0.85) !important;
    backdrop-filter: blur(8px);
}
.block-container {
    padding-top: 1.5rem !important;
    padding-bottom: 2.5rem !important;
    max-width: 1440px !important;
}

/* ---- Unified Application + Page Header ---- */
.app-page-header {
    background: linear-gradient(135deg, #ffffff 0%, #f8fbff 100%);
    border: 1px solid #dbeafe;
    border-top: 4px solid #2563eb;
    border-radius: 14px;
    padding: 1.25rem 1.5rem 1.2rem 1.5rem;
    margin-bottom: 1.15rem;
    box-shadow: 0 2px 6px rgba(15, 23, 42, 0.04);
}
.app-page-header-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    flex-wrap: wrap;
}
.app-brand-row {
    display: inline-flex;
    align-items: center;
    gap: 0.6rem;
}
.app-brand-mark {
    width: 10px;
    height: 10px;
    border-radius: 999px;
    background: linear-gradient(135deg, #2563eb, #38bdf8);
    box-shadow: 0 0 0 4px rgba(37, 99, 235, 0.14);
    flex-shrink: 0;
}
.app-brand-title {
    font-size: 1.55rem;
    font-weight: 750;
    color: #0f172a;
    letter-spacing: -0.025em;
    line-height: 1.2;
}
.app-page-divider {
    height: 1px;
    background: linear-gradient(90deg, #e2e8f0 0%, rgba(226, 232, 240, 0.15) 100%);
    margin: 0.7rem 0 0.65rem 0;
}
.app-page-title {
    font-size: 1.15rem;
    font-weight: 650;
    color: #1d4ed8;
    letter-spacing: -0.01em;
    line-height: 1.3;
    margin: 0;
}
.app-page-desc {
    font-size: 0.94rem;
    color: #475569;
    line-height: 1.48;
    margin: 0.25rem 0 0 0;
}

/* ---- Status pills ---- */
.status-pill {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    padding: 0.35rem 0.78rem;
    border-radius: 999px;
    font-size: 0.8rem;
    font-weight: 600;
    letter-spacing: 0.01em;
}
.status-pill-ok {
    background-color: #ecfdf5;
    color: #065f46;
    border: 1px solid #a7f3d0;
}
.status-pill-err {
    background-color: #fef2f2;
    color: #991b1b;
    border: 1px solid #fecaca;
}
.status-dot {
    width: 8px;
    height: 8px;
    border-radius: 999px;
    display: inline-block;
}
.status-dot-ok { background-color: #10b981; }
.status-dot-err { background-color: #ef4444; }

/* ---- Typography & headings ---- */
h1, h2, h3, h4, h5 {
    color: #0f172a !important;
    letter-spacing: -0.015em !important;
}
h5 {
    font-size: 0.96rem !important;
    font-weight: 650 !important;
    margin-bottom: 0.35rem !important;
}

/* ---- Search container title & hover help tooltip ---- */
.search-title-row {
    display: inline-flex;
    align-items: center;
    gap: 0.42rem;
    margin-bottom: 0.35rem;
    position: relative;
}
.search-title-text {
    font-size: 0.96rem;
    font-weight: 650;
    color: #0f172a;
    letter-spacing: -0.015em;
    line-height: 1.35;
}
.search-help-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
}
.search-help-icon {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 17px;
    height: 17px;
    border-radius: 999px;
    border: 1.5px solid #0f172a;
    background-color: #f8fafc;
    color: #0f172a;
    font-size: 0.7rem;
    font-weight: 700;
    line-height: 1;
    cursor: help;
    user-select: none;
    transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease, box-shadow 0.14s ease;
}
.search-help-wrap:hover .search-help-icon,
.search-help-icon:focus-visible {
    background-color: #eff6ff;
    border-color: #1d4ed8;
    color: #1d4ed8;
    box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.12);
    outline: none;
}
.search-help-tooltip {
    position: absolute;
    top: calc(100% + 8px);
    left: 0;
    z-index: 9999;
    width: 340px;
    max-width: min(340px, 82vw);
    padding: 0.7rem 0.85rem;
    border-radius: 11px;
    background-color: #ffffff;
    border: 1px solid #bfdbfe;
    border-top: 3px solid #2563eb;
    box-shadow: 0 10px 26px rgba(15, 23, 42, 0.14), 0 2px 6px rgba(37, 99, 235, 0.08);
    color: #1e293b;
    font-size: 0.79rem;
    line-height: 1.42;
    text-align: left;
    opacity: 0;
    visibility: hidden;
    pointer-events: none;
    transform: translateY(-4px);
    transition: opacity 0.14s ease, transform 0.14s ease, visibility 0.14s ease;
}
.search-help-wrap:hover .search-help-tooltip,
.search-help-icon:focus-visible + .search-help-tooltip {
    opacity: 1;
    visibility: visible;
    transform: translateY(0);
}
.search-help-heading {
    font-size: 0.82rem;
    font-weight: 700;
    color: #0f172a;
    margin: 0 0 0.35rem 0;
    padding-bottom: 0.3rem;
    border-bottom: 1px solid #e2e8f0;
}
.search-help-list {
    margin: 0;
    padding-left: 1rem;
    list-style: disc;
}
.search-help-list li {
    margin-bottom: 0.24rem;
    color: #334155;
}
.search-help-list li:last-child {
    margin-bottom: 0;
}
.search-help-list strong {
    color: #0f172a;
    font-weight: 650;
}
[data-testid="stVerticalBlockBorderWrapper"]:has(.search-help-wrap),
[data-testid="stVerticalBlockBorderWrapper"]:has(.search-help-wrap) > div,
[data-testid="stVerticalBlockBorderWrapper"]:has(.search-help-wrap) [data-testid="stVerticalBlock"],
[data-testid="stVerticalBlockBorderWrapper"]:has(.search-help-wrap) [data-testid="stHorizontalBlock"],
[data-testid="stVerticalBlockBorderWrapper"]:has(.search-help-wrap) [data-testid="stColumn"],
[data-testid="stVerticalBlockBorderWrapper"]:has(.search-help-wrap) [data-testid="stElementContainer"],
[data-testid="stVerticalBlockBorderWrapper"]:has(.search-help-wrap) [data-testid="stMarkdownContainer"],
[data-testid="stLayoutWrapper"]:has(.search-help-wrap) {
    overflow: visible !important;
}
[data-testid="stVerticalBlockBorderWrapper"]:has(.search-help-wrap:hover),
[data-testid="stElementContainer"]:has(.search-help-wrap:hover),
[data-testid="stLayoutWrapper"]:has(.search-help-wrap:hover) {
    position: relative;
    z-index: 50;
}

/* ---- Bordered card containers ---- */
[data-testid="stVerticalBlockBorderWrapper"] {
    border-radius: 14px !important;
    border: 1px solid #e2e8f0 !important;
    background-color: #ffffff !important;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04) !important;
    padding: 0.95rem 1.15rem 1.15rem 1.15rem !important;
}

/* ---- Fixed-height scrollable upload results log ---- */
.upload-results-box {
    height: 170px;
    max-height: 170px;
    overflow-y: auto;
    padding: 0.55rem 0.7rem;
    margin-top: 0.5rem;
    background: #f8fbff;
    border: 1px solid #dbeafe;
    border-radius: 10px;
    box-sizing: border-box;
}
.upload-result-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.42rem 0.65rem;
    margin-bottom: 0.35rem;
    border-radius: 8px;
    font-size: 0.84rem;
    line-height: 1.35;
}
.upload-result-row:last-child {
    margin-bottom: 0;
}
.upload-result-ok {
    background: #ffffff;
    border: 1px solid #dbeafe;
    border-left: 3px solid #3b82f6;
    color: #0f172a;
}
.upload-result-err {
    background: #fef2f2;
    border: 1px solid #fecaca;
    border-left: 3px solid #ef4444;
    color: #991b1b;
}
.upload-result-name {
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.upload-result-detail {
    font-size: 0.8rem;
    color: #475569;
    flex-shrink: 0;
}
.upload-result-err .upload-result-detail {
    color: #991b1b;
}

/* ---- Audit Summary 2x3 horizontal status grid ---- */
.status-summary-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 0.75rem;
    margin: 0.4rem 0 0.5rem 0;
    padding: 0 0 0.35rem 0;
    box-sizing: border-box;
    width: 100%;
}
@media (max-width: 960px) {
    .status-summary-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
    }
}
@media (max-width: 600px) {
    .status-summary-grid {
        grid-template-columns: 1fr;
    }
}
.status-tile {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.85rem;
    padding: 0.85rem 1rem;
    box-sizing: border-box;
    background: #f8fbff;
    border: 1px solid #dbeafe;
    border-left: 3px solid #3b82f6;
    border-radius: 11px;
}
.status-tile-meta {
    min-width: 0;
}
.status-tile-label {
    font-size: 0.92rem;
    font-weight: 650;
    color: #0f172a;
    line-height: 1.3;
}
.status-tile-hint {
    font-size: 0.78rem;
    color: #475569;
    line-height: 1.35;
    margin-top: 0.15rem;
}
.status-tile-count {
    flex-shrink: 0;
    min-width: 2.85rem;
    padding: 0.35rem 0.65rem;
    text-align: center;
    font-size: 1.25rem;
    font-weight: 750;
    font-variant-numeric: tabular-nums;
    color: #1e3a8a;
    background: #eff6ff;
    border: 1px solid #bfdbfe;
    border-radius: 9px;
}
.summary-total-pill {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    padding: 0.25rem 0.7rem;
    border-radius: 999px;
    background: #eff6ff;
    border: 1px solid #dbeafe;
    color: #1e3a8a;
    font-size: 0.8rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
}

/* ---- Metric cards (clean, minimal, compact) ---- */
[data-testid="stMetric"] {
    border: 1px solid #e2e8f0;
    border-radius: 10px;
    padding: 0.5rem 0.75rem;
    background: #f8fafc;
    box-shadow: none;
}
[data-testid="stMetricLabel"],
[data-testid="stMetricLabel"] p {
    font-size: 0.8rem !important;
    font-weight: 500 !important;
    text-transform: none !important;
    letter-spacing: 0 !important;
    color: #475569 !important;
}
[data-testid="stMetricValue"] {
    font-size: 1.35rem !important;
    font-weight: 700 !important;
    line-height: 1.25 !important;
    color: #0f172a !important;
    font-variant-numeric: tabular-nums !important;
}

/* ---- Tabs ---- */
[data-baseweb="tab-list"] {
    gap: 0.45rem !important;
    border-bottom: 1px solid #e2e8f0 !important;
    padding-bottom: 0.3rem !important;
}
[data-baseweb="tab"] {
    border-radius: 8px !important;
    padding: 0.48rem 1rem !important;
    font-weight: 600 !important;
    color: #475569 !important;
}
[data-baseweb="tab"][aria-selected="true"] {
    background-color: #eff6ff !important;
    color: #1d4ed8 !important;
}
[data-testid="stVerticalBlockBorderWrapper"] [data-baseweb="tab-list"] {
    gap: 0.3rem !important;
    padding-bottom: 0.25rem !important;
}
[data-testid="stVerticalBlockBorderWrapper"] [data-baseweb="tab"] {
    padding: 0.34rem 0.75rem !important;
    font-size: 0.86rem !important;
}

/* ---- Expanders ---- */
[data-testid="stExpander"] {
    border-radius: 12px !important;
    border: 1px solid #e2e8f0 !important;
    background-color: #ffffff !important;
    overflow: hidden !important;
}

/* ---- Buttons (light-blue primary with high-contrast text in all states) ---- */
.stButton > button,
.stDownloadButton > button,
.stFormSubmitButton > button {
    border-radius: 9px !important;
    font-weight: 600 !important;
    transition: all 0.15s ease;
}
.stButton > button[kind="primary"],
.stFormSubmitButton > button[kind="primary"],
[data-testid="stBaseButton-primary"] {
    background-color: #dbeafe !important;
    border: 1px solid #93c5fd !important;
    color: #1e3a8a !important;
}
.stButton > button[kind="primary"] p,
.stButton > button[kind="primary"] span,
.stFormSubmitButton > button[kind="primary"] p,
.stFormSubmitButton > button[kind="primary"] span,
[data-testid="stBaseButton-primary"] p,
[data-testid="stBaseButton-primary"] span {
    color: #1e3a8a !important;
}
.stButton > button[kind="primary"]:hover,
.stFormSubmitButton > button[kind="primary"]:hover,
[data-testid="stBaseButton-primary"]:hover {
    background-color: #bfdbfe !important;
    border-color: #60a5fa !important;
    color: #1e3a8a !important;
}
.stButton > button[kind="primary"]:disabled,
.stFormSubmitButton > button[kind="primary"]:disabled,
[data-testid="stBaseButton-primary"]:disabled {
    background-color: #eff6ff !important;
    border: 1px solid #bfdbfe !important;
    color: #3b82f6 !important;
    opacity: 1 !important;
}
.stButton > button[kind="primary"]:disabled p,
.stButton > button[kind="primary"]:disabled span,
.stFormSubmitButton > button[kind="primary"]:disabled p,
.stFormSubmitButton > button[kind="primary"]:disabled span,
[data-testid="stBaseButton-primary"]:disabled p,
[data-testid="stBaseButton-primary"]:disabled span {
    color: #3b82f6 !important;
}

/* ---- Inputs & Textareas (light, high-readability blue focus/hover, zero red) ---- */
[data-baseweb="input"],
[data-baseweb="base-input"],
[data-baseweb="textarea"] {
    background-color: #ffffff !important;
    border-color: #cbd5e1 !important;
    border-radius: 10px !important;
    color: #0f172a !important;
    transition: border-color 0.15s ease, box-shadow 0.15s ease, background-color 0.15s ease !important;
}
[data-baseweb="input"] input,
[data-baseweb="base-input"] input,
[data-baseweb="textarea"] textarea {
    background-color: transparent !important;
    color: #0f172a !important;
    caret-color: #2563eb !important;
}
[data-baseweb="input"] input::placeholder,
[data-baseweb="textarea"] textarea::placeholder {
    color: #64748b !important;
}
[data-baseweb="input"]:hover,
[data-baseweb="base-input"]:hover,
[data-baseweb="textarea"]:hover {
    border-color: #60a5fa !important;
    background-color: #f8fbff !important;
}
[data-baseweb="input"]:focus-within,
[data-baseweb="base-input"]:focus-within,
[data-baseweb="textarea"]:focus-within {
    border-color: #2563eb !important;
    background-color: #ffffff !important;
    box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.14) !important;
}

/* ---- Chat Input Dock (light readable surface + app-theme blue hover/focus) ---- */
[data-testid="stBottom"],
[data-testid="stBottom"] > div,
[data-testid="stBottomBlockContainer"] {
    background: linear-gradient(180deg, rgba(248, 250, 252, 0) 0%, #f8fafc 24%) !important;
}
[data-testid="stChatInput"],
[data-testid="stChatInput"] > div,
[data-testid="stChatInput"] [data-baseweb="textarea"],
[data-testid="stChatInput"] [data-baseweb="base-input"] {
    background-color: #ffffff !important;
    border-color: #bfdbfe !important;
    border-radius: 14px !important;
    box-shadow: 0 2px 8px rgba(37, 99, 235, 0.06) !important;
    transition: border-color 0.15s ease, box-shadow 0.15s ease, background-color 0.15s ease !important;
}
[data-testid="stChatInput"]:hover,
[data-testid="stChatInput"] > div:hover,
[data-testid="stChatInput"] [data-baseweb="textarea"]:hover,
[data-testid="stChatInput"] [data-baseweb="base-input"]:hover {
    background-color: #f8fbff !important;
    border-color: #60a5fa !important;
    box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.12), 0 2px 8px rgba(37, 99, 235, 0.08) !important;
}
[data-testid="stChatInput"]:focus-within,
[data-testid="stChatInput"] > div:focus-within,
[data-testid="stChatInput"] [data-baseweb="textarea"]:focus-within,
[data-testid="stChatInput"] [data-baseweb="base-input"]:focus-within {
    background-color: #ffffff !important;
    border-color: #2563eb !important;
    box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.16), 0 2px 10px rgba(37, 99, 235, 0.08) !important;
}
[data-testid="stChatInputTextArea"] {
    background-color: transparent !important;
    color: #0f172a !important;
    caret-color: #2563eb !important;
    font-size: 0.95rem !important;
}
[data-testid="stChatInputTextArea"]::placeholder {
    color: #64748b !important;
    opacity: 1 !important;
}
[data-testid="stChatInputSubmitButton"] {
    background-color: #eff6ff !important;
    color: #2563eb !important;
    border: 1px solid #bfdbfe !important;
    border-radius: 10px !important;
    transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease !important;
}
[data-testid="stChatInputSubmitButton"]:hover:not(:disabled) {
    background-color: #dbeafe !important;
    border-color: #60a5fa !important;
    color: #1d4ed8 !important;
}
[data-testid="stChatInputSubmitButton"]:disabled {
    background-color: #f8fafc !important;
    border-color: #e2e8f0 !important;
    color: #94a3b8 !important;
}

/* ---- Chat messages & distinct themed avatars ---- */
[data-testid="stChatMessage"] {
    background-color: #ffffff !important;
    border: 1px solid #e2e8f0 !important;
    border-radius: 12px !important;
    padding: 0.85rem 1.05rem !important;
    margin-bottom: 0.65rem !important;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03) !important;
}
[data-testid="stChatMessage"]:has([aria-label="Chat message from assistant"]) {
    background-color: #f8fbff !important;
    border-color: #dbeafe !important;
    border-left: 3px solid #2563eb !important;
}
[data-testid="stChatMessageAvatarCustom"],
[data-testid="stChatMessageAvatarUser"],
[data-testid="stChatMessageAvatarAssistant"] {
    background-color: #eff6ff !important;
    border: 1px solid #bfdbfe !important;
    color: #1d4ed8 !important;
    border-radius: 10px !important;
}
[data-testid="stChatMessage"]:has([aria-label="Chat message from user"]) [data-testid="stChatMessageAvatarCustom"] {
    background-color: #f1f5f9 !important;
    border: 1px solid #cbd5e1 !important;
    color: #1e3a5f !important;
}
[data-testid="stChatMessage"]:has([aria-label="Chat message from assistant"]) [data-testid="stChatMessageAvatarCustom"] {
    background-color: #dbeafe !important;
    border: 1px solid #93c5fd !important;
    color: #1d4ed8 !important;
}
[data-testid="stChatMessage"] [data-testid="stCaptionContainer"] {
    margin-top: 0.35rem !important;
    color: #475569 !important;
    font-size: 0.78rem !important;
    font-weight: 500 !important;
}
.assistant-processing {
    display: inline-flex;
    align-items: center;
    gap: 0.6rem;
    color: #334155;
    font-size: 0.94rem;
    padding: 0.15rem 0;
}
.assistant-spinner {
    width: 16px;
    height: 16px;
    border: 2px solid #bfdbfe;
    border-top-color: #2563eb;
    border-radius: 50%;
    display: inline-block;
    animation: assistant-spin 0.75s linear infinite;
    flex-shrink: 0;
}
@keyframes assistant-spin {
    to { transform: rotate(360deg); }
}

/* ---- Sidebar (light blue user-friendly theme) ---- */
[data-testid="stSidebar"] {
    background: linear-gradient(180deg, #eff6ff 0%, #dbeafe 100%) !important;
    border-right: 1px solid #bfdbfe !important;
}
[data-testid="stSidebar"] [data-testid="stSidebarContent"] {
    color: #0f172a !important;
}
[data-testid="stSidebar"] h1,
[data-testid="stSidebar"] h2,
[data-testid="stSidebar"] h3,
[data-testid="stSidebar"] label,
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] {
    color: #1e3a5f !important;
}
[data-testid="stSidebarNav"] a {
    border-radius: 9px !important;
    color: #1e3a5f !important;
    font-weight: 500 !important;
    transition: background-color 0.15s ease;
}
[data-testid="stSidebarNav"] a span {
    color: inherit !important;
}
[data-testid="stSidebarNav"] a:hover {
    background-color: rgba(59, 130, 246, 0.12) !important;
}
[data-testid="stSidebarNav"] a[aria-current="page"] {
    background-color: rgba(37, 99, 235, 0.16) !important;
    color: #1d4ed8 !important;
    font-weight: 650 !important;
}
[data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"],
[data-testid="stSidebar"] [data-testid="stExpander"] {
    background-color: rgba(255, 255, 255, 0.84) !important;
    border-color: rgba(147, 197, 253, 0.7) !important;
}

/* ---- Dataframes & embedded audit report frames ---- */
[data-testid="stDataFrame"] {
    border-radius: 9px !important;
    overflow: hidden !important;
}
[data-testid="stIFrame"] iframe,
iframe[title="streamlit_iframe"] {
    border: 1px solid #dbeafe !important;
    border-radius: 10px !important;
    background-color: #ffffff !important;
}

/* ---- Document preview with hover fullscreen icon & zoom overlay ---- */
.doc-preview-wrap {
    position: relative;
    width: 100%;
    border-radius: 8px;
    overflow: hidden;
    background: #ffffff;
    border: 1px solid #e2e8f0;
}
.doc-preview-wrap img {
    display: block;
    width: 100%;
    height: auto;
}
.doc-fs-trigger {
    position: absolute;
    top: 8px;
    right: 8px;
    width: 32px;
    height: 32px;
    padding: 0;
    border-radius: 6px;
    border: 1px solid rgba(49, 51, 63, 0.2);
    background: rgba(255, 255, 255, 0.92);
    color: #31333f;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    opacity: 0;
    transition: opacity 0.15s ease;
    z-index: 2;
}
.doc-preview-wrap:hover .doc-fs-trigger,
.doc-fs-trigger:focus {
    opacity: 1;
}
.doc-fs-overlay {
    position: fixed;
    inset: 0;
    z-index: 999999;
    background: rgba(15, 23, 42, 0.88);
    backdrop-filter: blur(4px);
    display: flex;
    flex-direction: column;
}
.doc-fs-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 18px;
    background: #eff6ff;
    border-bottom: 1px solid #bfdbfe;
    color: #0f172a;
    flex-shrink: 0;
    flex-wrap: wrap;
}
.doc-fs-title {
    font-size: 13.5px;
    font-weight: 600;
    color: #1e3a5f;
}
.doc-fs-controls {
    display: inline-flex;
    align-items: center;
    gap: 8px;
}
.doc-fs-btn {
    padding: 6px 12px;
    border-radius: 8px;
    border: 1px solid #93c5fd;
    background: #dbeafe;
    color: #1e3a8a;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    transition: background-color 0.15s ease;
}
.doc-fs-btn:hover:not(:disabled) {
    background: #bfdbfe;
}
.doc-fs-btn:disabled {
    background: #f8fafc;
    border-color: #cbd5e1;
    color: #94a3b8;
    cursor: not-allowed;
}
.doc-fs-close {
    background: #ffffff;
    border-color: #cbd5e1;
    color: #0f172a;
}
.doc-fs-close:hover {
    background: #f1f5f9;
}
.doc-fs-zoom-pill {
    min-width: 58px;
    text-align: center;
    padding: 5px 10px;
    border-radius: 8px;
    background: #ffffff;
    border: 1px solid #bfdbfe;
    color: #1e3a8a;
    font-size: 13px;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
}
.doc-fs-stage {
    flex: 1;
    overflow: auto;
    padding: 20px;
    text-align: center;
}
.doc-fs-img {
    max-width: none !important;
    height: auto;
    display: inline-block;
    background: #ffffff;
    border-radius: 4px;
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.35);
    transition: width 0.12s ease;
}
</style>
"""


def apply_theme() -> None:
    """Inject consistent visual styling across the current page."""
    st.markdown(_THEME_CSS, unsafe_allow_html=True)


def health_pill_html(health: dict[str, Any]) -> str:
    """Render a compact status pill summarizing live backend dependencies."""
    if health.get("status") == "ok":
        deps = ", ".join(k for k, v in health.get("dependencies", {}).items() if v)
        label = f"All services healthy · {deps}" if deps else "All services healthy"
        return (
            '<span class="status-pill status-pill-ok">'
            '<span class="status-dot status-dot-ok"></span>'
            f"{html.escape(label)}</span>"
        )
    status = html.escape(str(health.get("status") or "down"))
    return (
        '<span class="status-pill status-pill-err">'
        '<span class="status-dot status-dot-err"></span>'
        f"Service status: {status}</span>"
    )


def page_header(page_title: str, description: str, *, status_html: str | None = None) -> None:
    """Render the unified application title, page title, and one-sentence description."""
    right = status_html or ""
    header_html = (
        '<div class="app-page-header">'
        '<div class="app-page-header-top">'
        '<div class="app-brand-row">'
        '<span class="app-brand-mark"></span>'
        f'<span class="app-brand-title">{html.escape(APP_TITLE)}</span>'
        "</div>"
        f"{right}"
        "</div>"
        '<div class="app-page-divider"></div>'
        f'<div class="app-page-title">{html.escape(page_title)}</div>'
        f'<p class="app-page-desc">{html.escape(description)}</p>'
        "</div>"
    )
    st.markdown(header_html, unsafe_allow_html=True)


def status_summary_grid(counts: dict[str, int]) -> None:
    """Render the 6 invoice lifecycle counts as a compact 2x3 horizontal tile grid."""
    items = [
        ("awaiting_review", "Awaiting Review", "Paused for auditor sign-off"),
        ("approved", "Approved", "Signed off by reviewer"),
        ("rejected", "Rejected", "Declined by reviewer"),
        ("auto_rejected", "Auto Rejected", "Exceeded manual review limit"),
        ("validation_error", "Validation Error", "Recoverable ERP or validation issue"),
        ("failed", "Failed", "Stopped during file ingestion"),
    ]
    tiles = []
    for key, label, hint in items:
        val = int(counts.get(key, 0))
        tiles.append(
            '<div class="status-tile">'
            '<div class="status-tile-meta">'
            f'<div class="status-tile-label">{html.escape(label)}</div>'
            f'<div class="status-tile-hint">{html.escape(hint)}</div>'
            "</div>"
            f'<div class="status-tile-count">{val}</div>'
            "</div>"
        )
    st.markdown('<div class="status-summary-grid">' + "".join(tiles) + "</div>", unsafe_allow_html=True)


def upload_results_panel(results: list[dict[str, Any]]) -> None:
    """Render upload outcomes inside a fixed-height scrollable box."""
    if not results:
        return
    ok_count = sum(1 for r in results if r.get("ok"))
    err_count = len(results) - ok_count
    summary = f"Uploaded {ok_count} of {len(results)} file(s)"
    if err_count:
        summary += f" · {err_count} failed"
    summary += " — processing starts within a few seconds. Click Refresh to update counts and clear the uploader."
    st.caption(summary)

    rows = []
    for item in results:
        cls = "upload-result-row upload-result-ok" if item.get("ok") else "upload-result-row upload-result-err"
        prefix = "Uploaded" if item.get("ok") else "Failed"
        rows.append(
            f'<div class="{cls}">'
            f'<span class="upload-result-name">{html.escape(str(item.get("name", "")))}</span>'
            f'<span class="upload-result-detail">{prefix} · {html.escape(str(item.get("detail", "")))}</span>'
            "</div>"
        )
    st.markdown('<div class="upload-results-box">' + "".join(rows) + "</div>", unsafe_allow_html=True)


def clamp_zoom(value: int) -> int:
    """Clamp document zoom percentage within [ZOOM_MIN_PCT, ZOOM_MAX_PCT]."""
    return max(ZOOM_MIN_PCT, min(ZOOM_MAX_PCT, int(value)))


def _fullscreen_document_preview(img_bytes: bytes, *, invoice_id: str, file_name: str, page: int) -> None:
    """Render document page image with a neutral hover fullscreen icon opening a zoomable overlay."""
    b64 = base64.b64encode(img_bytes).decode("ascii")
    uid = f"doc-{invoice_id.replace('-', '')}-p{page}"
    safe_title = html.escape(f"{file_name} — Page {page}")
    js_title = json.dumps(f"{file_name} — Page {page}").replace("</", "<\\/")
    # Note: Streamlit's st.html runs DOMPurify (html profile only, which strips raw <svg>
    # tags and can mangle HTML-like strings inside <script>). We therefore build the usual
    # expand SVG icon and fullscreen overlay purely via DOM APIs with zero '<' in <script>.
    snippet = (
        f'<div class="doc-preview-wrap" id="wrap-{uid}">'
        f'<img src="data:image/png;base64,{b64}" alt="{safe_title}" />'
        f'<button type="button" class="doc-fs-trigger" id="open-{uid}" title="View fullscreen" aria-label="View fullscreen">&#x2922;</button>'
        "</div>"
        "<script>"
        "(function(){"
        f'const wrap = document.getElementById("wrap-{uid}") || (document.currentScript && document.currentScript.previousElementSibling);'
        'if(!wrap) return;'
        'const btn = wrap.querySelector(".doc-fs-trigger");'
        'const previewImg = wrap.querySelector("img");'
        'if(!btn || !previewImg) return;'
        'const NS = "http://www.w3.org/2000/svg";'
        'const svg = document.createElementNS(NS, "svg");'
        'svg.setAttribute("width", "16");'
        'svg.setAttribute("height", "16");'
        'svg.setAttribute("viewBox", "0 0 24 24");'
        'svg.setAttribute("fill", "none");'
        'svg.setAttribute("stroke", "currentColor");'
        'svg.setAttribute("stroke-width", "2");'
        'svg.setAttribute("stroke-linecap", "round");'
        'svg.setAttribute("stroke-linejoin", "round");'
        '[["polyline",{points:"15 3 21 3 21 9"}],'
        ' ["polyline",{points:"9 21 3 21 3 15"}],'
        ' ["line",{x1:"21",y1:"3",x2:"14",y2:"10"}],'
        ' ["line",{x1:"3",y1:"21",x2:"10",y2:"14"}]]'
        '.forEach(function(item){'
        '  const el = document.createElementNS(NS, item[0]);'
        '  Object.keys(item[1]).forEach(function(k){ el.setAttribute(k, item[1][k]); });'
        '  svg.appendChild(el);'
        '});'
        'btn.textContent = "";'
        'btn.appendChild(svg);'
        f"const MIN = {ZOOM_MIN_PCT}, MAX = {ZOOM_MAX_PCT}, STEP = {ZOOM_STEP_PCT}, DEF = {ZOOM_DEFAULT_PCT};"
        f"const titleText = {js_title};"
        "function mk(tag, cls, txt){"
        "  const el = document.createElement(tag);"
        "  if(cls) el.className = cls;"
        "  if(txt !== undefined) el.textContent = txt;"
        "  return el;"
        "}"
        "function openFs(){"
        '  const prev = document.getElementById("doc-fs-overlay");'
        "  if(prev) prev.remove();"
        "  let zoom = DEF;"
        '  const ov = mk("div", "doc-fs-overlay");'
        '  ov.id = "doc-fs-overlay";'
        '  const bar = mk("div", "doc-fs-bar");'
        '  const title = mk("span", "doc-fs-title", titleText + "  (" + MIN + "% - " + MAX + "%)");'
        '  const ctrls = mk("div", "doc-fs-controls");'
        '  const bOut = mk("button", "doc-fs-btn", "Zoom Out -"); bOut.type = "button";'
        '  const pill = mk("span", "doc-fs-zoom-pill", DEF + "%");'
        '  const bIn = mk("button", "doc-fs-btn", "Zoom In +"); bIn.type = "button";'
        '  const bReset = mk("button", "doc-fs-btn", "Reset"); bReset.type = "button";'
        '  const bClose = mk("button", "doc-fs-btn doc-fs-close", "Close"); bClose.type = "button";'
        "  ctrls.append(bOut, pill, bIn, bReset, bClose);"
        "  bar.append(title, ctrls);"
        '  const stage = mk("div", "doc-fs-stage");'
        '  const img = mk("img", "doc-fs-img");'
        "  img.src = previewImg.src;"
        "  img.alt = titleText;"
        "  stage.appendChild(img);"
        "  ov.append(bar, stage);"
        "  function apply(){"
        "    zoom = Math.max(MIN, Math.min(MAX, zoom));"
        '    img.style.width = zoom + "%";'
        '    pill.textContent = zoom + "%";'
        "    bOut.disabled = (zoom === MIN);"
        "    bIn.disabled = (zoom === MAX);"
        "    bReset.disabled = (zoom === DEF);"
        "  }"
        "  function close(){"
        '    document.removeEventListener("keydown", onKey);'
        "    ov.remove();"
        "  }"
        "  function onKey(e){"
        '    if(e.key === "Escape") close();'
        '    else if(e.key === "+" || e.key === "="){ zoom += STEP; apply(); }'
        '    else if(e.key === "-"){ zoom -= STEP; apply(); }'
        '    else if(e.key === "0"){ zoom = DEF; apply(); }'
        "  }"
        '  bOut.addEventListener("click", function(){ zoom -= STEP; apply(); });'
        '  bIn.addEventListener("click", function(){ zoom += STEP; apply(); });'
        '  bReset.addEventListener("click", function(){ zoom = DEF; apply(); });'
        '  bClose.addEventListener("click", close);'
        '  stage.addEventListener("click", function(e){ if(e.target === stage) close(); });'
        '  stage.addEventListener("wheel", function(e){'
        "    if(e.ctrlKey){ e.preventDefault(); zoom += (e.deltaY > 0 ? -STEP : STEP); apply(); }"
        "  }, {passive: false});"
        '  document.addEventListener("keydown", onKey);'
        "  apply();"
        "  document.body.appendChild(ov);"
        "}"
        'btn.addEventListener("click", openFs);'
        "})();"
        "</script>"
    )
    st.html(snippet, unsafe_allow_javascript=True)


def _document_meta_caption(inv: dict[str, Any]) -> str:
    """Build a compact metadata caption (language, translation, extraction, OCR)."""
    meta = []
    if inv.get("source_language"):
        meta.append(
            f"language **{format_language(inv['source_language'])}** · "
            f"confidence **{float(inv.get('language_confidence') or 0):.2f}**"
        )
    if inv.get("translation_confidence") is not None:
        meta.append(f"translation confidence **{float(inv['translation_confidence']):.2f}**")
    if inv.get("extraction_method"):
        meta.append(f"extraction **{inv['extraction_method']}**")
    if inv.get("ocr_confidence") is not None:
        meta.append(f"OCR confidence **{float(inv['ocr_confidence']):.0f}**")
    return " · ".join(meta)


def _render_original_preview(inv: dict[str, Any], invoice_id: str) -> None:
    """Render PDF/PNG page preview with hover fullscreen zoom, or an info note for DOCX/TXT."""
    if inv["file_type"] in ("pdf", "png"):
        pages = max(int(inv.get("page_count") or 1), 1)
        page = st.number_input("Page", 1, pages, 1, key=f"page-{invoice_id}") if pages > 1 else 1
        try:
            img, _ = api.page_image(invoice_id, int(page))
            _fullscreen_document_preview(img, invoice_id=invoice_id, file_name=inv["file_name"], page=int(page))
        except api.AgentError as exc:
            st.warning(f"Preview not available: {exc.detail}")
    elif inv["file_type"] == "txt":
        st.info("Plain text documents have no page preview. Review the extracted text instead.")
    else:
        st.info("Word documents have no page preview. Review the extracted text instead.")


def _render_text_area(text: str | None, *, key: str, height: int = 520) -> None:
    """Render a read-only Streamlit text area with a collapsed label for document text display."""
    st.text_area(
        "text",
        text or "",
        height=height,
        disabled=True,
        label_visibility="collapsed",
        key=key,
    )


def document_viewer(inv: dict[str, Any], *, compact: bool = False) -> None:
    """Original document (page images for PDF/PNG) + extracted and translated text.

    When `compact=True`, renders as a single bordered card with inner tabs
    (`Original Preview` / `Extracted Text` / `English Translation`) so it pairs
    cleanly side by side with Correct Values or Parsed Data without cramping.
    """
    invoice_id = str(inv["invoice_id"])
    meta_caption = _document_meta_caption(inv)

    if compact:
        with st.container(border=True):
            hdr_l, hdr_r = st.columns([3, 1.7], vertical_alignment="center")
            with hdr_l:
                st.markdown("##### Document")
                st.caption(f"`{inv['file_name']}` ({inv['file_type'].upper()})")
            with hdr_r:
                try:
                    st.download_button(
                        "Download Original",
                        api.original_file(invoice_id),
                        file_name=inv["file_name"],
                        key=f"dl-{invoice_id}",
                        width="stretch",
                    )
                except api.AgentError as exc:
                    st.caption(f"Original file not available: {exc.detail}")

            if meta_caption:
                st.caption(meta_caption)

            has_preview = inv["file_type"] in ("pdf", "png")
            tab_labels: list[str] = []
            if has_preview:
                tab_labels.append("Original Preview")
            elif inv["file_type"] == "txt":
                st.info("Plain text documents have no page preview — showing extracted text below.")
            else:
                st.info("Word documents have no page preview — showing extracted text below.")
            tab_labels.append("Extracted Text")
            if inv.get("translated_text"):
                tab_labels.append("English Translation")

            inner_tabs = st.tabs(tab_labels)
            idx = 0
            if has_preview:
                with inner_tabs[idx]:
                    _render_original_preview(inv, invoice_id)
                idx += 1
            with inner_tabs[idx]:
                _render_text_area(inv.get("raw_text"), key=f"text0-{invoice_id}", height=560)
            idx += 1
            if inv.get("translated_text"):
                with inner_tabs[idx]:
                    _render_text_area(inv.get("translated_text"), key=f"text1-{invoice_id}", height=560)
        return

    left, right = st.columns([1, 1], gap="medium")

    with left, st.container(border=True):
        hdr_l, hdr_r = st.columns([3, 2], vertical_alignment="center")
        with hdr_l:
            st.markdown(f"**Original Document**  `{inv['file_name']}` ({inv['file_type'].upper()})")
        with hdr_r:
            try:
                st.download_button(
                    "Download Original",
                    api.original_file(invoice_id),
                    file_name=inv["file_name"],
                    key=f"dl-{invoice_id}",
                    width="stretch",
                )
            except api.AgentError as exc:
                st.caption(f"Original file not available: {exc.detail}")

        _render_original_preview(inv, invoice_id)

    with right, st.container(border=True):
        st.markdown("**Extracted & Translated Text**")
        if meta_caption:
            st.caption(meta_caption)

        tabs = ["Extracted Text"] + (["English Translation"] if inv.get("translated_text") else [])
        contents = [inv.get("raw_text"), inv.get("translated_text")]
        for i, tab in enumerate(st.tabs(tabs)):
            with tab:
                _render_text_area(contents[i], key=f"text{i}-{invoice_id}", height=520)


def extracted_fields(inv: dict[str, Any], *, header_cols: int = 4) -> None:
    """Structured header fields, provenance notes, and line items table."""
    num_cols = max(1, int(header_cols))
    with st.container(border=True):
        st.markdown("##### Parsed Data" if num_cols <= 2 else "**Parsed Header (as read from the document)**")
        if num_cols <= 2:
            st.caption("Structured header fields and line items as originally extracted from the document.")
        cols = st.columns(num_cols, gap="small")
        fields = [
            "invoice_no",
            "invoice_date",
            "due_date",
            "po_number",
            "vendor_id",
            "vendor_name",
            "currency",
            "subtotal",
            "tax_amount",
            "total_amount",
        ]
        for i, f in enumerate(fields):
            cols[i % num_cols].text_input(
                f,
                "" if inv.get(f) is None else str(inv[f]),
                disabled=True,
                key=f"x-{inv['invoice_id']}-{f}",
            )

        extras = inv.get("extras") or {}
        if extras.get("derived"):
            st.caption("Filled in by the system: " + ", ".join(f"{k} ({v})" for k, v in extras["derived"].items()))
        if extras.get("invalid_fields"):
            st.caption("Unreadable values: " + ", ".join(f"{k}='{v}'" for k, v in extras["invalid_fields"].items()))
        if inv.get("email_sender") or inv.get("email_subject"):
            st.caption(
                f"E-mail from **{inv.get('email_sender')}** · subject “{inv.get('email_subject')}” · "
                f"received {inv.get('email_received_at')}"
            )

    with st.container(border=True):
        st.markdown("**Line Items**")
        st.dataframe(db.line_items(str(inv["invoice_id"])), width="stretch", hide_index=True)


def report_block(invoice_id: str, report: dict[str, Any], *, view: str = "review") -> None:
    """Audit report summary, reasons, discrepancy table, and embedded detailed report."""
    with st.container(border=True):
        st.markdown(
            f"**Report v{report['version']}** (review cycle {report['review_cycle']}) · "
            f"system recommendation {status_badge(report.get('system_recommendation'))}"
        )
        st.write(report["summary"])
        for reason in report.get("recommendation_reasons") or []:
            st.markdown(f"- {reason}")

    with st.container(border=True):
        st.markdown("**Discrepancies**")
        disc = db.discrepancies(report["id"])
        if disc.empty:
            st.success("No discrepancies found.")
        else:
            st.dataframe(disc, width="stretch", hide_index=True)

    with st.container(border=True):
        hdr_l, hdr_html, hdr_pdf, hdr_csv = st.columns([2.9, 0.9, 0.9, 0.9], gap="small", vertical_alignment="center")
        with hdr_l:
            st.markdown("##### Detailed Audit Report")
            st.caption(
                "Formatted audit report showing invoice header details, line items, discrepancies, and matched ERP purchase order."
            )

        inv_no = ((report.get("report_json") or {}).get("invoice", {}).get("header", {}) or {}).get("invoice_no")
        base_name = f"audit_report_{inv_no or invoice_id}_v{report['version']}".replace(" ", "_")

        html_doc: str | None = None
        try:
            # report HTML is generated by us with autoescaping (invoice text is escaped)
            html_doc = (
                api.report_html(invoice_id, report["version"], view=view)
                if view != "review"
                else api.report_html(invoice_id, report["version"])
            )
        except api.AgentError as exc:
            st.warning(f"Could not load the detailed audit report: {exc.detail}")

        with hdr_html:
            if html_doc is not None:
                st.download_button(
                    "Download HTML",
                    html_doc.encode("utf-8"),
                    file_name=f"{base_name}.html",
                    mime="text/html",
                    key=f"dl-html-{invoice_id}-{report['version']}-{view}",
                    width="stretch",
                )
        with hdr_pdf:
            try:
                pdf_bytes = (
                    api.report_pdf(invoice_id, report["version"], view=view)
                    if view != "review"
                    else api.report_pdf(invoice_id, report["version"])
                )
                st.download_button(
                    "Download PDF",
                    pdf_bytes,
                    file_name=f"{base_name}.pdf",
                    mime="application/pdf",
                    key=f"dl-pdf-{invoice_id}-{report['version']}-{view}",
                    width="stretch",
                )
            except api.AgentError:
                pass
        with hdr_csv:
            try:
                csv_bytes = (
                    api.report_csv(invoice_id, report["version"], view=view)
                    if view != "review"
                    else api.report_csv(invoice_id, report["version"])
                )
                st.download_button(
                    "Download CSV",
                    csv_bytes,
                    file_name=f"{base_name}.csv",
                    mime="text/csv",
                    key=f"dl-csv-{invoice_id}-{report['version']}-{view}",
                    width="stretch",
                )
            except api.AgentError:
                pass

        if html_doc is not None:
            st.iframe(html_doc, height=720)


def feedback_history(invoice_id: str) -> None:
    """Full-width Human Feedback & Decisions card (append-only reviewer log)."""
    fb = db.feedback(invoice_id)
    with st.container(border=True):
        hdr_l, hdr_r = st.columns([4, 1], vertical_alignment="center")
        with hdr_l:
            st.markdown("##### Human Feedback & Decisions")
            st.caption(
                "Permanent append-only audit log of reviewer sign-offs, field corrections, and re-validation requests."
            )
        with hdr_r:
            count = len(fb)
            label = "1 entry" if count == 1 else f"{count} entries"
            st.markdown(
                f'<div style="text-align:right;font-size:0.82rem;font-weight:600;color:#475569;">{label}</div>',
                unsafe_allow_html=True,
            )

        if fb.empty:
            st.info("No reviewer decisions or field corrections have been recorded for this invoice yet.")
            return

        display = fb.copy()
        if "created_at" in display.columns:
            display["created_at"] = display["created_at"].map(format_detected_at)
        if "action" in display.columns:
            display["action"] = display["action"].map(format_status)
        display = display.rename(
            columns={
                "created_at": "Timestamp",
                "reviewer": "Reviewer",
                "action": "Action",
                "review_cycle": "Cycle",
                "field_path": "Field",
                "original_value": "Original Value",
                "corrected_value": "Corrected Value",
                "comment": "Comment",
            }
        )
        st.dataframe(display, width="stretch", hide_index=True)


_GUARDRAIL_CHECK_CODES = frozenset({
    "prompt_injection_detected",
    "invisible_text_detected",
    "translation_fidelity_drift",
})


def extract_guardrail_discrepancies(report: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return RAI security guardrail discrepancies from a report row."""
    if not isinstance(report, dict):
        return []
    rjson = report.get("report_json")
    if not isinstance(rjson, dict):
        return []
    discs = rjson.get("discrepancies") or []
    return [
        d for d in discs
        if isinstance(d, dict) and str(d.get("check_code") or "") in _GUARDRAIL_CHECK_CODES
    ]


def guardrail_alert_banner(report: dict[str, Any] | None) -> bool:
    """Render a prominent Security Guardrail Banner when an invoice has RAI detections.

    Returns True if a banner was rendered.
    """
    hits = extract_guardrail_discrepancies(report)
    if not hits:
        return False
    lines = ["**Security Guardrail Alert — Manual Verification Required**"]
    for d in hits:
        code = str(d.get("check_code") or "guardrail_alert").replace("_", " ").title()
        loc = str(d.get("field_name") or "document")
        msg = str(d.get("message") or "").strip()
        excerpt = str(d.get("invoice_value") or "").strip()
        bullet = f"- **{code}** (`{loc}`): {msg}"
        if excerpt:
            safe_preview = excerpt[:180].replace("`", "'")
            bullet += f" — Preview: `{safe_preview}`"
        lines.append(bullet)
    st.warning("\n".join(lines), icon=":material/security:")
    return True
