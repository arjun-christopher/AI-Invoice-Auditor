"""Query-side agents (spec 3.6): router, retrieval, augmentation, generation,
reflection. Every step degrades gracefully: a failing router means RAG, a
failing reranker means vector order, a failing RAGAS check means the answer
is returned unscored. A question is never lost because of an optional step.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any, Literal

import litellm
from pydantic import BaseModel

from config.config import get_settings
from core_agents.domain import RetrievedChunk
from core_agents.rag_agents import sql_tool
from config import prompts
from integrations import cache, llm, vector_store
from config.rules import load_pipeline

log = logging.getLogger(__name__)

NOT_FOUND = "I could not find that in the processed invoices."
_SQL_HINT = re.compile(r"^\s*(how many|count|total|sum|list|show all|average|avg|which invoices|number of)\b",
                       re.IGNORECASE)
_WHY_HINT = re.compile(r"\b(why|explain|reason|what does|describe|summar)", re.IGNORECASE)

# --------------------------------------------------------------- entity extraction for smart filtering
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_PO_RE = re.compile(r"\bPO[-_]?\d+\b", re.IGNORECASE)
_VENDOR_ID_RE = re.compile(r"\bVEND[-_]?\d+\b", re.IGNORECASE)
_SKU_RE = re.compile(r"\bSKU[-_]?\d+\b", re.IGNORECASE)
_FILE_RE = re.compile(r"\b[\w.-]+\.(?:pdf|docx|png|txt)\b", re.IGNORECASE)
_INV_NO_RE = re.compile(
    r"\b(?:(?:INV|RE|FAC|SM|BILL|DOC)[-_][A-Z0-9]+(?:[-_][A-Z0-9]+)*)\b",
    re.IGNORECASE,
)
_REPORT_INTENT_RE = re.compile(
    r"\b(why|flag(?:ged)?|discrepanc(?:y|ies)|mismatch(?:es)?|reject(?:ed)?|recommend(?:ation)?|"
    r"review|audit report|reason|issue|problem|error|variance|tolerance|decision)\b",
    re.IGNORECASE,
)
_INVOICE_INTENT_RE = re.compile(
    r"\b(line items?|raw text|original text|address|billing address|payment terms|email|sender|subject)\b",
    re.IGNORECASE,
)
_BROAD_ANALYTICAL_RE = re.compile(
    r"\b(all invoices|across|compare|comparison|overall|overview|summarize all|summary of|"
    r"every invoice|which invoices|what mismatches|what discrepancies|rejected invoices|"
    r"approved invoices|flagged invoices|awaiting review|pending review|most common)\b",
    re.IGNORECASE,
)
_STATUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bauto[-_\s]?rejected\b", re.IGNORECASE), "auto_rejected"),
    (re.compile(r"\brejected\b", re.IGNORECASE), "rejected"),
    (re.compile(r"\bapproved\b", re.IGNORECASE), "approved"),
    (re.compile(r"\bawaiting[-_\s]?review\b|\bpending review\b", re.IGNORECASE), "awaiting_review"),
    (re.compile(r"\bvalidation[-_\s]?error\b", re.IGNORECASE), "validation_error"),
)


def extract_query_entities(question: str) -> dict[str, Any]:
    """Deterministically extract audit identifiers and retrieval hints from a user question."""
    text = question or ""
    invoice_ids = list(dict.fromkeys(m.lower() for m in _UUID_RE.findall(text)))
    po_numbers = list(dict.fromkeys(m.upper() for m in _PO_RE.findall(text)))
    vendor_ids = list(dict.fromkeys(m.upper() for m in _VENDOR_ID_RE.findall(text)))
    sku_codes = list(dict.fromkeys(m.upper() for m in _SKU_RE.findall(text)))
    file_names = list(dict.fromkeys(_FILE_RE.findall(text)))

    excluded = {x.upper() for x in [*po_numbers, *vendor_ids, *sku_codes]}
    file_stems = {fn.rsplit(".", 1)[0].upper() for fn in file_names}
    invoice_nos = list(dict.fromkeys(
        m.upper() for m in _INV_NO_RE.findall(text)
        if m.upper() not in excluded and m.upper() not in file_stems
    ))

    statuses: list[str] = []
    for pat, status_val in _STATUS_PATTERNS:
        if pat.search(text) and status_val not in statuses:
            # avoid matching "rejected" when only "auto_rejected" appeared
            if status_val == "rejected" and "auto_rejected" in statuses and not re.search(
                r"(?<!auto[-_\s])\brejected\b", text, re.IGNORECASE
            ):
                continue
            statuses.append(status_val)

    preferred_source: str | None = None
    if _REPORT_INTENT_RE.search(text):
        preferred_source = "report"
    elif _INVOICE_INTENT_RE.search(text):
        preferred_source = "invoice"

    has_specific = bool(invoice_ids or invoice_nos or po_numbers or vendor_ids or sku_codes or file_names)
    is_broad = bool(not has_specific and (_BROAD_ANALYTICAL_RE.search(text) or statuses))
    focus_discrepancies = bool(re.search(r"\b(flag(?:ged)?|discrepanc(?:y|ies)|mismatch(?:es)?|issue|error)\b",
                                         text, re.IGNORECASE))

    return {
        "invoice_ids": invoice_ids,
        "invoice_nos": invoice_nos,
        "po_numbers": po_numbers,
        "vendor_ids": vendor_ids,
        "sku_codes": sku_codes,
        "file_names": file_names,
        "statuses": statuses,
        "preferred_source": preferred_source,
        "is_broad_analytical": is_broad,
        "focus_discrepancies": focus_discrepancies,
    }

# --------------------------------------------------------------- default conversational responses
_ENTITY_OR_DATA_QUERY = re.compile(
    r"(?:\b(?:inv|po|sku|vend|re|fac)[-_]?\d+|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\b(?:how many|count|total|sum|average|avg|list all|show all|which invoice|why was|why were"
    r"|flagged|rejected|approved|awaiting review|auto.?rejected|discrepanc(?:y|ies)|mismatch"
    r"|overdue|line items?|subtotal|invoice number|invoice id|po number|purchase order)\b)",
    re.IGNORECASE,
)
_LEADING_GREETING = re.compile(
    r"^(?:(?:hi+|hello+|hey+|good (?:morning|afternoon|evening)|greetings)(?:\s+(?:there|assistant|audit assistant|bot))?[\s,!.:;-]+)",
    re.IGNORECASE,
)

_RESP_GREETING = (
    "Hello! I'm the **Audit Assistant** for **AI Invoice Auditor**.\n\n"
    "I can help you query processed invoices, calculate vendor totals and status counts, "
    "and explain validation discrepancies or review decisions. What would you like to check today?"
)
_RESP_IDENTITY = (
    "I'm **Audit Assistant**, the AI Q&A assistant built into the **AI Invoice Auditor** platform.\n\n"
    "I answer questions strictly from your verified audit database (PostgreSQL) and indexed invoice & report "
    "records (Qdrant)—combining read-only SQL for exact counts and totals with RAG for discrepancy explanations."
)
_RESP_CAPABILITIES = (
    "Here is how I can assist you with your audited invoices:\n\n"
    "- **Counts, Totals & Lists (SQL):** Get exact invoice counts by status, vendor totals, currency breakdowns, and discrepancy summaries.\n"
    "- **Discrepancy & Report Explanations (RAG):** Explain why an invoice was flagged, rejected, or recommended for manual review, including ERP Purchase Order mismatches.\n"
    "- **Targeted Lookups:** Filter by a specific **Invoice ID** or **Vendor Name** in the sidebar to focus on individual invoices, line items, and audit decisions.\n"
    "- **Multilingual Coverage:** Search across translated invoices and their generated audit reports.\n\n"
    "Try asking: *\"How many invoices were approved?\"* or *\"Why was invoice RE-2025-004 flagged?\"*"
)
_RESP_EXAMPLES = (
    "Here are a few questions you can ask right away:\n\n"
    "- *\"How many invoices are approved, rejected, or awaiting review?\"*\n"
    "- *\"What is the total invoice amount per vendor?\"*\n"
    "- *\"List all invoices with discrepancies.\"*\n"
    "- *\"Why was invoice RE-2025-004 flagged?\"*\n"
    "- *\"What price or quantity mismatches were found against ERP purchase orders?\"*\n\n"
    "You can also narrow any question using the **Invoice ID** or **Vendor Name** filters in the sidebar."
)
_RESP_HOW_IT_WORKS = (
    "I automatically choose the best method for each question:\n\n"
    "- **Structured Analytics (SQL):** Counting, summing, and listing questions run safe, read-only SQL queries against the PostgreSQL audit tables.\n"
    "- **Explanations & Prose (RAG):** Questions about *why* an invoice was flagged or what a report states retrieve indexed invoice and report chunks from Qdrant and verify groundedness with RAGAS checks.\n"
    "- **Fast Repeat Answers (Cache):** Verified answers are cached in Redis and automatically invalidated whenever new invoices are indexed.\n\n"
    "Every reply shows its execution source (**Answered via SQL**, **RAG**, or **Cache**) and stays grounded in verified audit data."
)
_RESP_SUPPORTED = (
    "The **AI Invoice Auditor** platform supports:\n\n"
    "- **Document formats:** `.pdf` (digital and scanned), `.docx`, `.png` scans, `.txt` plain text, plus optional companion `.json` e-mail metadata (up to 50 MB per file via the **Dashboard**).\n"
    "- **Languages:** Automatic language detection and English translation for international invoices (including English, German, Spanish, French, Italian, Portuguese, Dutch, Polish, and more).\n"
    "- **Validation checks:** Deterministic rule checks (required fields, currencies, arithmetic, dates) and ERP matching (PO, vendor, SKU quantities, unit prices, and tax rates), followed by human review on the **Review** page."
)
_RESP_CHECKIN = (
    "I'm doing great and ready to help with your invoice audits! "
    "Ask me about invoice counts, vendor totals, validation discrepancies, or any specific invoice."
)
_RESP_ABOUT = (
    "I am part of the **AI Invoice Auditor** platform—an automated multilingual invoice extraction, "
    "ERP validation, human-in-the-loop review, and audit Q&A system. Ask me anything about your processed invoices or audit reports!"
)
_RESP_THANKS = (
    "You're welcome! Let me know if there's another invoice, vendor total, or discrepancy you'd like to check."
)
_RESP_BYE = (
    "Goodbye! Come back anytime you need to review invoices, check totals, or investigate audit findings."
)
_RESP_ACK = (
    "Ready whenever you are—just ask a question about your processed invoices, vendors, or discrepancies!"
)

_DEFAULT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"^(?:hi+|hello+|hey+|yo|greetings|good (?:morning|afternoon|evening)|morning|afternoon|evening)"
            r"(?:\s+(?:there|assistant|audit assistant|ai|bot|team|everyone))?$"
        ),
        _RESP_GREETING,
    ),
    (
        re.compile(
            r"^(?:what(?:'s| is)? your name|your name|who are you|what are you"
            r"|introduce yourself|tell me about yourself|are you (?:an? )?(?:ai|bot|assistant|human)"
            r"|which assistant (?:are you|is this))$"
        ),
        _RESP_IDENTITY,
    ),
    (
        re.compile(
            r"^(?:help|help me|capabilities|your capabilities|features"
            r"|what (?:can|do) you do(?: for me)?"
            r"|what are your (?:capabilities|features|functions|skills)"
            r"|what are you capable of"
            r"|how (?:can|could|would|do|will) you (?:help|assist|support)(?: me)?"
            r"|how (?:can|do) i use (?:you|this|audit assistant)"
            r"|what (?:services|help|assistance) (?:do|can) you (?:provide|offer)"
            r"|guide me)$"
        ),
        _RESP_CAPABILITIES,
    ),
    (
        re.compile(
            r"^(?:what (?:can|should) i ask(?: you)?|what questions can i ask"
            r"|(?:show|give(?: me)?|suggest)?\s*(?:some )?(?:example|sample)s?(?: questions| prompts)?|prompt ideas)$"
        ),
        _RESP_EXAMPLES,
    ),
    (
        re.compile(
            r"^(?:how do you work|how does (?:this|the audit assistant|audit assistant) work"
            r"|how do you answer(?: questions)?|where do you get your data|what data do you use"
            r"|are your answers accurate|do you use sql or rag)$"
        ),
        _RESP_HOW_IT_WORKS,
    ),
    (
        re.compile(
            r"^(?:what (?:file )?formats(?: and languages)? (?:do you|are) support(?:ed)?"
            r"|supported (?:file )?formats|what languages (?:do you|are) support(?:ed)?|supported languages"
            r"|which languages (?:do you|are) support(?:ed)?"
            r"|can you (?:read|process) (?:pdfs?|docx|word|png|txt|text files?|scanned invoices?)"
            r"|what (?:validation )?checks do you (?:perform|run|do))$"
        ),
        _RESP_SUPPORTED,
    ),
    (
        re.compile(
            r"^(?:how are you(?: doing)?|how(?:'s| is) it going|how do you do"
            r"|what(?:'s| is) up|sup|are you (?:ok|okay|good)|you good)$"
        ),
        _RESP_CHECKIN,
    ),
    (
        re.compile(
            r"^(?:who (?:created|made|built|developed) you|what is ai invoice auditor)$"
        ),
        _RESP_ABOUT,
    ),
    (
        re.compile(
            r"^(?:(?:ok|okay|great|awesome|cool|nice)\s+)?(?:thanks?(?: a lot| so much| very much)?|thank you(?: very much| so much)?|thx|ty|(?:much )?appreciated|appreciate it)$"
        ),
        _RESP_THANKS,
    ),
    (
        re.compile(
            r"^(?:bye+|good ?bye|see (?:you|ya)(?: later)?|take care|catch you later|signing off|have a (?:nice|good|great) day|good night)$"
        ),
        _RESP_BYE,
    ),
    (
        re.compile(
            r"^(?:ok|okay|k|got it|understood|sounds good|great|awesome|nice|cool|perfect|alright|sure)$"
        ),
        _RESP_ACK,
    ),
)


def match_default_response(question: str) -> str | None:
    """Return an instant built-in reply for greetings/help/capability messages, or None for real audit queries."""
    cleaned = " ".join((question or "").strip().split())
    if not cleaned or len(cleaned) > 140:
        return None
    if _ENTITY_OR_DATA_QUERY.search(cleaned):
        return None
    norm = re.sub(r"[?!.,;:\"'()]+$", "", cleaned.lower()).strip()
    norm = re.sub(r"^[?!.,;:\"'()]+", "", norm).strip()
    if not norm:
        return None
    for pattern, reply in _DEFAULT_RULES:
        if pattern.match(norm):
            return reply
    # Also support combined "hi, what can you do?" / "hello, what is your name?"
    stripped = _LEADING_GREETING.sub("", norm).strip()
    if stripped and stripped != norm:
        for pattern, reply in _DEFAULT_RULES:
            if pattern.match(stripped):
                return reply
    return None


# --------------------------------------------------------------- multi-turn chat contextualization
# External back-references that ALWAYS depend on earlier turns, even when the question
# also mentions an explicit identifier or broad scope.
_EXTERNAL_BACKREF_RE = re.compile(
    r"(?:^\s*and\s+what\b|\b(?:above|previous|earlier|prior|former|latter|"
    r"first one|second one|third one|last one|next one|"
    r"mentioned|listed|elaborate|expand|more details?|tell me more|"
    r"what about|how about|explain further|"
    r"of them|compare them|break (?:it|them) down|"
    r"summarize (?:it|that|them)|those|these|the same|same (?:invoice|vendor|po|one)|"
    r"the other(?:s)?|other ones?)\b)",
    re.IGNORECASE,
)
# Iterative expansion prompts where repeating the same phrase asks to go deeper, not repeat.
_ITERATIVE_EXPANSION_RE = re.compile(
    r"\b(elaborate|expand|more details?|tell me more|explain further)\b",
    re.IGNORECASE,
)
# Singular pronouns/demonstratives that depend on earlier turns whenever no explicit entity is named.
_SINGULAR_FOLLOWUP_RE = re.compile(
    r"\b(it|its|"
    r"(?:this|that|the)\s+(?:invoice|one|vendor|po|purchase order|report|file|document|item|"
    r"discrepanc(?:y|ies)|mismatch(?:es)?|error|issue|result|amount|total)|"
    r"(?:explain|summarize|compare|about|of|for)\s+(?:this|that))\b",
    re.IGNORECASE,
)
# Plural pronouns that depend on earlier turns when no explicit entity or broad plural scope is named.
_PLURAL_FOLLOWUP_RE = re.compile(
    r"\b(they|them|their|theirs|both)\b",
    re.IGNORECASE,
)
# Broad self-contained scopes (complements _BROAD_ANALYTICAL_RE and _SQL_HINT).
_SELF_CONTAINED_SCOPE_RE = re.compile(
    r"\b(all\s+(?:invoices?|vendors?|discrepanc(?:y|ies)|mismatch(?:es)?|reports?|pos?|purchase orders?|"
    r"line items?|amounts?|totals?|errors?|issues?|processed|audited)|"
    r"per\s+vendor|by\s+vendor|by\s+status|each\s+vendor|each\s+invoice|"
    r"processed\s+invoices?|audited\s+invoices?|across\s+all)\b",
    re.IGNORECASE,
)
_FOLLOWUP_CUE_RE = _EXTERNAL_BACKREF_RE
_PLURAL_ALL_CUE_RE = re.compile(
    r"\b(all of them|them|those|these|both|each|every one|all mentioned|all listed|the above)\b",
    re.IGNORECASE,
)


def format_chat_history(
    history: list[dict[str, str]] | None,
    *,
    max_turns: int = 8,
    max_chars_per_turn: int = 1500,
) -> str:
    """Format recent user/assistant chat turns cleanly for contextualization or prompting."""
    if not history:
        return ""
    lines: list[str] = []
    for turn in history[-max_turns:]:
        role = str(turn.get("role") or "").strip().lower()
        content = " ".join(str(turn.get("content") or "").strip().split())
        if role not in ("user", "assistant") or not content:
            continue
        label = "User" if role == "user" else "Assistant"
        if len(content) > max_chars_per_turn:
            content = content[:max_chars_per_turn].rstrip() + "..."
        lines.append(f"{label}: {content}")
    return "\n".join(lines)


def effective_chat_history(question: str, history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Return prior history with an immediate verbatim duplicate (user, assistant) pair stripped.

    When a user immediately re-submits the exact same question (e.g. testing cache or double-submit),
    feeding their just-generated (potentially large) response back into contextualization or prompt
    rendering would change the prompt/rewrite and bust both Redis cache layers. Iterative expansion
    prompts ("tell me more", "elaborate") keep the full history so each repeat can expand further.
    """
    if not history:
        return []
    from integrations import guardrails

    valid = guardrails.sanitize_chat_history(history)
    if len(valid) >= 2 and not _ITERATIVE_EXPANSION_RE.search(question):
        norm_q = " ".join(question.lower().split())
        while (
            len(valid) >= 2
            and valid[-1].get("role") == "assistant"
            and valid[-2].get("role") == "user"
            and " ".join(str(valid[-2].get("content") or "").lower().split()) == norm_q
        ):
            valid = valid[:-2]
    return valid


def needs_contextualization(question: str, history: list[dict[str, str]] | None) -> bool:
    """True when prior conversation exists and the question genuinely depends on earlier turns.

    Self-contained questions (explicit invoice/PO/vendor/SKU/file identifiers, SQL aggregates,
    or broad multi-invoice queries without external back-references) return False so they hit
    the Redis answer and LLM prompt caches deterministically with zero extra LLM calls.
    """
    valid_turns = effective_chat_history(question, history)
    if not valid_turns:
        return False

    # 1. Explicit back-references ("above", "those", "all of them", "what about", "previous", ...)
    if _EXTERNAL_BACKREF_RE.search(question):
        return True

    ent = extract_query_entities(question)
    has_explicit = bool(
        ent["invoice_ids"] or ent["invoice_nos"] or ent["po_numbers"]
        or ent["vendor_ids"] or ent["sku_codes"] or ent["file_names"]
    )
    if has_explicit:
        return False

    # 2. Singular pronouns/demonstratives without an explicit entity ("Why was it rejected?",
    #    "What are the line items on the invoice?") always depend on prior context.
    if _SINGULAR_FOLLOWUP_RE.search(question):
        return True

    # 3. Broad multi-invoice scope ("Summarize all rejected invoices and explain their discrepancies",
    #    "What is the total invoice amount per vendor?") is self-contained even with internal "their".
    if _BROAD_ANALYTICAL_RE.search(question) or _SELF_CONTAINED_SCOPE_RE.search(question):
        return False

    # 4. Plural pronouns without any named entity or broad scope ("What are their totals?",
    #    "List their line items", "Why were they flagged?") depend on prior context.
    if _PLURAL_FOLLOWUP_RE.search(question):
        return True

    # 5. Standalone aggregate/listing queries without pronouns ("How many invoices?", "List vendors").
    if _SQL_HINT.search(question):
        return False

    # 6. Very short fragmentary follow-ups lacking explicit identifiers or broad scope
    #    (e.g. "line items?", "tax breakdown?", "who is the vendor?", "in a table").
    return len(question.split()) <= 6


def _history_entity_tokens(history: list[dict[str, str]]) -> list[str]:
    """Collect unique audit identifiers mentioned in the most recent turns (newest first)."""
    combined = "\n".join(str(t.get("content") or "") for t in history[-4:])
    ent = extract_query_entities(combined)
    return list(dict.fromkeys([
        *ent["invoice_nos"],
        *ent["file_names"],
        *ent["po_numbers"],
        *ent["vendor_ids"],
        *ent["sku_codes"],
    ]))


def contextualize_question(question: str, history: list[dict[str, str]] | None) -> str:
    """Rewrite a follow-up question into a complete, self-contained standalone question
    using the full recent conversation history.

    Ensures ALL referenced entities (invoice numbers, files, POs, vendors, SKUs, statuses)
    carry forward into routing, SQL generation, hybrid retrieval, and RAG generation so
    answers never drop part of the previous chat context.
    """
    eff_history = effective_chat_history(question, history)
    if not needs_contextualization(question, eff_history):
        return question
    formatted = format_chat_history(eff_history, max_turns=8, max_chars_per_turn=1500)
    if not formatted:
        return question

    prior_ids = _history_entity_tokens(eff_history)
    try:
        data = llm.complete_json(
            prompts.render("query_contextualize", history=formatted, question=question),
            model=get_settings().LLM_FAST_MODEL,
            system=prompts.persona("query_rewriter"),
            max_tokens=300,
        )
        rewritten = " ".join(str(data.get("question") or "").split())
        if rewritten:
            # Guard against partial context loss on plural follow-ups ("all of them", "those", etc.):
            # if the last assistant turn listed multiple invoices/files and the rewriter omitted some,
            # append any missing identifiers explicitly so retrieval fetches ALL of them.
            if _PLURAL_ALL_CUE_RE.search(question):
                last_asst = next(
                    (str(t.get("content") or "") for t in reversed(eff_history) if t.get("role") == "assistant"),
                    "",
                )
                last_ent = extract_query_entities(last_asst)
                expected_refs = list(dict.fromkeys([*last_ent["invoice_nos"], *last_ent["file_names"]]))
                low_rewritten = rewritten.lower()
                missing = [ref for ref in expected_refs if ref.lower() not in low_rewritten]
                if len(expected_refs) > 1 and missing:
                    rewritten = f"{rewritten} (including {', '.join(missing)})"
            return rewritten
    except Exception as exc:  # noqa: BLE001 - deterministic fallback preserves all prior entities
        log.warning("question contextualization failed, using deterministic entity carry-over: %s", exc)

    if prior_ids:
        cur_low = question.lower()
        missing = [tok for tok in prior_ids if tok.lower() not in cur_low]
        if missing:
            return f"{question} (regarding: {', '.join(missing[:10])})"
    return question


# --------------------------------------------------------------- router
def classify_question(question: str, *, invoice_id: str | None) -> tuple[Literal["sql", "rag"], str]:
    """Route a question to 'sql' or 'rag' using regex heuristics first, then the router LLM."""
    if _WHY_HINT.search(question):
        return "rag", "asks for an explanation"
    if _SQL_HINT.search(question):
        return "sql", "aggregate / listing question"
    try:
        data = llm.complete_json(
            prompts.render("query_router", question=question),
            model=get_settings().LLM_FAST_MODEL,
            system=prompts.persona("query_router"),
            max_tokens=200,
        )
        route = str(data.get("route", "rag")).lower()
        return ("sql" if route == "sql" else "rag"), str(data.get("reason", ""))[:300]
    except Exception as exc:  # noqa: BLE001
        log.warning("router LLM failed, using rag: %s", exc)
        return "rag", "router fallback"


# --------------------------------------------------------------- retrieval agent
def retrieve(
    query: str,
    *,
    invoice_id: str | None,
    vendor: str | None,
    top_k: int,
    source_type: str | None = None,
    language: str | None = None,
) -> list[RetrievedChunk]:
    """Hybrid Dense + Sparse (BM25/IDF) RRF retrieval with automatic identifier
    extraction, read-only DB entity resolution, and relevance score thresholding.
    """
    cfg = load_pipeline().rag
    entities = extract_query_entities(query)
    vector: list[float] | None = None
    try:
        vector = llm.embed([query], input_type="search_query")[0]
    except Exception as exc:  # noqa: BLE001 - degrade gracefully to local BM25 sparse + SQL context
        log.warning("dense query embedding unavailable (%s); falling back to offline BM25 sparse search", exc)

    # Resolve explicit or auto-extracted identifiers to matching invoice_ids when Postgres is live
    explicit_id = invoice_id or (entities["invoice_ids"][0] if len(entities["invoice_ids"]) == 1 else None)
    resolved_ids: list[str] = []
    if not explicit_id:
        db_matches = sql_tool.resolve_entities(
            vendor=vendor,
            invoice_nos=entities["invoice_nos"],
            po_numbers=entities["po_numbers"],
            vendor_ids=entities["vendor_ids"],
            sku_codes=entities["sku_codes"],
            file_names=entities["file_names"],
            limit=12,
        )
        resolved_ids = [str(r["invoice_id"]) for r in db_matches if r.get("invoice_id")]

    # Direct Qdrant payload filters when DB didn't resolve (supports both single & multi-invoice queries!)
    use_direct_entity_filter = not explicit_id and not resolved_ids
    filter_invoice_no = (
        entities["invoice_nos"][0] if (use_direct_entity_filter and len(entities["invoice_nos"]) == 1 and not entities["file_names"])
        else None
    )
    filter_po = (
        entities["po_numbers"][0] if (use_direct_entity_filter and not entities["invoice_nos"] and not entities["file_names"]
                                      and len(entities["po_numbers"]) == 1)
        else None
    )
    filter_vid = (
        entities["vendor_ids"][0] if (use_direct_entity_filter and not entities["invoice_nos"] and not entities["file_names"]
                                      and not entities["po_numbers"] and len(entities["vendor_ids"]) == 1)
        else None
    )
    multi_invoice_nos = (
        entities["invoice_nos"] if (use_direct_entity_filter and not filter_invoice_no and (len(entities["invoice_nos"]) > 1 or (entities["invoice_nos"] and entities["file_names"])))
        else None
    )
    multi_po_numbers = (
        entities["po_numbers"] if (use_direct_entity_filter and not filter_po and not filter_invoice_no and not multi_invoice_nos and len(entities["po_numbers"]) > 1)
        else None
    )
    multi_file_names = (
        entities["file_names"] if (use_direct_entity_filter and not filter_invoice_no and entities["file_names"])
        else None
    )

    # Explicit caller filters (invoice_id / vendor) skip the dense floor so exact filters never drop
    # valid points; global unfiltered searches apply min_dense_score to discard irrelevant noise.
    has_explicit_filter = bool(explicit_id or vendor or source_type or language)
    has_auto_filter = bool(
        resolved_ids or filter_invoice_no or filter_po or filter_vid
        or multi_invoice_nos or multi_po_numbers or multi_file_names
    )
    dense_threshold = None if (has_explicit_filter or has_auto_filter) else cfg.min_dense_score

    # Scale retrieval pool when multiple specific invoices are targeted so every invoice gets chunks
    target_count = len(resolved_ids) or len(multi_invoice_nos or []) + len(multi_file_names or [])
    effective_top_k = max(top_k, min(target_count * 4, 24)) if target_count > 1 else top_k

    # When DB resolved fuzzy vendor matches to invoice_ids, filter by those invoice_ids instead of
    # strict vendor string match (falls back to vendor payload filter when DB didn't resolve).
    effective_vendor = None if (vendor and resolved_ids) else vendor

    search_kwargs: dict[str, Any] = dict(
        top_k=effective_top_k,
        query_text=query,
        invoice_id=explicit_id,
        invoice_ids=resolved_ids or None,
        vendor=effective_vendor,
        invoice_no=filter_invoice_no,
        invoice_nos=multi_invoice_nos,
        po_number=filter_po,
        po_numbers=multi_po_numbers,
        vendor_id=filter_vid,
        file_names=multi_file_names,
        score_threshold=dense_threshold,
        hybrid=cfg.hybrid_search,
    )
    if source_type:
        search_kwargs["source_type"] = source_type
    if language:
        search_kwargs["language"] = language

    chunks = vector_store.search(vector, **search_kwargs)

    # Smart fallback: if an *auto-extracted* filter produced 0 Qdrant hits (e.g. typo or unindexed
    # field), fall back cleanly to broader hybrid search while preserving any explicit caller filters.
    if not chunks and has_auto_filter and not explicit_id:
        fallback_kwargs: dict[str, Any] = dict(
            top_k=effective_top_k,
            query_text=query,
            vendor=vendor,
            score_threshold=None if (vendor or source_type or language) else cfg.min_dense_score,
            hybrid=cfg.hybrid_search,
        )
        if source_type:
            fallback_kwargs["source_type"] = source_type
        if language:
            fallback_kwargs["language"] = language
        chunks = vector_store.search(vector, **fallback_kwargs)

    return chunks


def fetch_sql_context(
    question: str,
    *,
    invoice_id: str | None = None,
    vendor: str | None = None,
) -> dict[str, Any] | None:
    """Fetch authoritative read-only SQL context for entity-specific or broad analytical RAG queries."""
    cfg = load_pipeline().rag
    if not cfg.hybrid_sql_context:
        return None
    entities = extract_query_entities(question)
    effective_id = invoice_id or (entities["invoice_ids"][0] if len(entities["invoice_ids"]) == 1 else None)
    return sql_tool.fetch_structured_context(
        invoice_id=effective_id,
        vendor=vendor,
        entities=entities,
    )


# --------------------------------------------------------------- augmentation agent
def _deduplicate_chunks(chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
    """Drop duplicate chunks whose normalized first 300 characters have already been seen."""
    unique: list[RetrievedChunk] = []
    seen: set[str] = set()
    for c in chunks:                                   # overlapping windows repeat text
        key = " ".join(c.text.split())[:300]
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def _apply_diversity_cap(chunks: list[RetrievedChunk], top_n: int, max_per_invoice: int | None) -> list[RetrievedChunk]:
    """Limit chunks selected per invoice when multiple invoices match, filling leftovers from overflow."""
    if not max_per_invoice or len(chunks) <= top_n:
        return chunks[:top_n]
    distinct_invoices = {c.invoice_id for c in chunks if c.invoice_id}
    if len(distinct_invoices) <= 1:
        return chunks[:top_n]
    selected: list[RetrievedChunk] = []
    overflow: list[RetrievedChunk] = []
    per_inv: dict[str, int] = {}
    for c in chunks:
        cnt = per_inv.get(c.invoice_id, 0)
        if cnt < max_per_invoice:
            selected.append(c)
            per_inv[c.invoice_id] = cnt + 1
            if len(selected) >= top_n:
                return selected
        else:
            overflow.append(c)
    # Fill any remaining slots if diversity cap left fewer than top_n
    return (selected + overflow)[:top_n]


def _format_chunk_label(c: RetrievedChunk) -> str:
    """Format a compact metadata header for a retrieved chunk showing invoice, source, PO, vendor, and status."""
    base = f"invoice {c.invoice_no or c.invoice_id}, {c.source_type.value}"
    extras: list[str] = []
    if c.po_number:
        extras.append(f"PO {c.po_number}")
    if c.vendor:
        extras.append(f"vendor {c.vendor}")
    if c.status:
        extras.append(f"status {c.status}")
    return f"({base})" + (f" [{', '.join(extras)}]" if extras else "")


def build_augmented_context(
    question: str,
    chunks: list[RetrievedChunk],
    top_n: int,
    *,
    sql_context: dict[str, Any] | None = None,
    min_rerank_score: float | None = None,
    max_per_invoice: int | None = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Deduplicate, optionally cross-encoder rerank with score gating, apply
    multi-invoice diversity cap, optionally inject authoritative SQL context,
    and return ``(formatted_context, citations, exact_context_texts)``.
    """
    unique = _deduplicate_chunks(chunks)
    ordered = unique

    raw_model = (get_settings().RERANK_MODEL or "").strip()
    if raw_model and len(unique) > 1:
        model = llm._normalize_model_id(raw_model)
        extra = {"aws_region_name": get_settings().AWS_REGION_NAME} if model.startswith("bedrock/") else {}
        try:
            resp = litellm.rerank(
                model=model,
                query=question,
                documents=[c.text for c in unique],
                top_n=min(top_n, len(unique)),
                **extra,
            )
            reranked: list[RetrievedChunk] = []
            for r in resp.results:
                idx = r["index"] if isinstance(r, dict) else r.index
                rel = r.get("relevance_score") if isinstance(r, dict) else getattr(r, "relevance_score", None)
                if rel is not None and min_rerank_score is not None and float(rel) < min_rerank_score:
                    continue
                item = unique[idx]
                if rel is not None:
                    item = item.model_copy(update={"score": float(rel)})
                reranked.append(item)
            ordered = reranked
        except Exception as exc:  # noqa: BLE001 - keep vector order
            log.warning("rerank failed, using vector order: %s", exc)

    top = _apply_diversity_cap(ordered, top_n, max_per_invoice)

    blocks: list[str] = []
    citations: list[dict[str, Any]] = []
    context_texts: list[str] = []

    idx_n = 1
    if sql_context and str(sql_context.get("text") or "").strip():
        sql_text = str(sql_context["text"]).strip()
        blocks.append(f"[{idx_n}] (verified audit database, sql_context)\n{sql_text}")
        citations.append({
            "n": idx_n,
            "invoice_id": sql_context.get("invoice_id") or "",
            "invoice_no": sql_context.get("invoice_no"),
            "source_type": "sql_context",
            "score": 1.0,
            "excerpt": sql_text[:200],
        })
        context_texts.append(sql_text)
        idx_n += 1

    for c in top:
        label = _format_chunk_label(c)
        blocks.append(f"[{idx_n}] {label}\n{c.text}")
        citations.append({
            "n": idx_n,
            "invoice_id": c.invoice_id,
            "invoice_no": c.invoice_no,
            "source_type": c.source_type.value,
            "score": round(c.score, 4),
            "excerpt": c.text[:200],
        })
        context_texts.append(c.text)
        idx_n += 1

    return "\n\n".join(blocks), citations, context_texts


def rerank_and_build_context(
    question: str,
    chunks: list[RetrievedChunk],
    top_n: int,
    *,
    sql_context: dict[str, Any] | None = None,
    min_rerank_score: float | None = None,
    max_per_invoice: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Build reranked augmented context and return ``(formatted_context, citations)`` without raw texts."""
    context, citations, _ = build_augmented_context(
        question,
        chunks,
        top_n,
        sql_context=sql_context,
        min_rerank_score=min_rerank_score,
        max_per_invoice=max_per_invoice,
    )
    return context, citations


# --------------------------------------------------------------- generation agent
_INLINE_CITATION_RE = re.compile(r"[ \t]*(?:\[\d+(?:\s*,\s*\d+)*\])+")


def strip_inline_citations(text: str) -> str:
    """Remove stray bracketed numeric citation markers (e.g. ``[1]``, ``[1][3]``, ``[1, 2]``)
    from final user-facing answers while preserving newlines, markdown, and non-numeric tags.
    """
    cleaned = _INLINE_CITATION_RE.sub("", text)
    cleaned = re.sub(r"[ \t]+([.,;:!?])", r"\1", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    return cleaned.strip()


def render_rag_prompt(question: str, context: str, *, chat_context: str | None = None) -> str:
    """Render the ``rag_answer`` prompt template with retrieved context and optional prior chat context."""
    if chat_context:
        return prompts.render("rag_answer", context=context, question=question, chat_context=chat_context)
    return prompts.render("rag_answer", context=context, question=question)


def answer_from_context(
    question: str,
    context: str,
    *,
    chat_context: str | None = None,
    use_cache: bool = True,
    write_cache: bool = True,
) -> str:
    """Generate a grounded RAG answer from augmented context with optional Redis prompt caching."""
    if not context.strip():
        return NOT_FOUND
    prompt = render_rag_prompt(question, context, chat_context=chat_context)
    if use_cache:
        cached = cache.get_llm_response(prompt)
        if cached is not None:
            return strip_inline_citations(cached)
    answer = strip_inline_citations(
        llm.complete(
            prompt,
            model=get_settings().LLM_RAG_MODEL,
            system=prompts.persona("rag_auditor"),
            max_tokens=1200,
        )
    )
    if write_cache:
        cache.put_llm_response(prompt, answer, load_pipeline().rag.cache_ttl_seconds)
    return answer


def answer_from_rows(question: str, sql: str, rows: list[dict[str, Any]], max_rows: int) -> str:
    """Summarize up to 50 SQL result rows into a natural-language answer using the fast LLM."""
    import json
    prompt = prompts.render("sql_answer", sql=sql, max_rows=max_rows,
                            rows=json.dumps(rows[:50], ensure_ascii=False, default=str), question=question)
    return llm.complete(
        prompt,
        model=get_settings().LLM_FAST_MODEL,
        system=prompts.persona("sql_answer_analyst"),
        max_tokens=500,
    ).strip()


def rewrite_query(
    question: str,
    previous_query: str,
    *,
    reflection_scores: dict[str, float] | None = None,
) -> str:
    """Reformulate a retrieval query using prior query and low RAGAS reflection scores, falling back safely."""
    feedback = ""
    if reflection_scores:
        low_bits = [f"{k}={v}" for k, v in reflection_scores.items() if v >= 0]
        if low_bits:
            feedback = ", ".join(low_bits)
    try:
        data = llm.complete_json(
            prompts.render(
                "query_rewrite",
                question=question,
                previous_query=previous_query,
                reflection_feedback=feedback,
            ),
            model=get_settings().LLM_FAST_MODEL,
            system=prompts.persona("query_rewriter"),
            max_tokens=200,
        )
        return str(data.get("query") or question)
    except Exception:  # noqa: BLE001
        return question


# --------------------------------------------------------------- reflection agent
class ReflectionResult(BaseModel):
    """RAGAS reflection outcome containing per-metric triad scores and overall pass/fail flag."""

    scores: dict[str, float]
    passed: bool


async def _ragas_scores(question: str, answer: str, contexts: list[str]) -> dict[str, float]:
    """Asynchronously compute faithfulness, context relevance, and answer relevancy scores via RAGAS."""
    from ragas.metrics.collections import AnswerRelevancy, ContextRelevance, Faithfulness

    from core_agents.rag_agents.ragas_adapter import GatewayRagasEmbeddings, GatewayRagasLLM
    judge = GatewayRagasLLM(get_settings().LLM_REASONING_MODEL)
    faith = await Faithfulness(llm=judge).ascore(user_input=question, response=answer, retrieved_contexts=contexts)
    ctx = await ContextRelevance(llm=judge).ascore(user_input=question, retrieved_contexts=contexts)
    rel = await AnswerRelevancy(llm=judge, embeddings=GatewayRagasEmbeddings()).ascore(
        user_input=question, response=answer)
    return {"faithfulness": float(faith.value), "context_relevance": float(ctx.value),
            "answer_relevancy": float(rel.value)}


def reflect(question: str, answer: str, contexts: list[str]) -> ReflectionResult:
    """RAG triad with RAGAS: groundedness (faithfulness), context relevance,
    answer relevance. NaN scores (nothing to judge) count as passed."""
    cfg = load_pipeline().rag.reflection
    if not cfg.enabled or answer == NOT_FOUND or not contexts:
        return ReflectionResult(scores={}, passed=True)
    served = llm.last_served_model() or ""
    if served.startswith(("ollama_chat/", "ollama/")):
        log.info("skipping RAGAS reflection during local Ollama fallback (%s)", served)
        return ReflectionResult(scores={}, passed=True)
    try:
        scores = asyncio.run(_ragas_scores(question, answer, contexts))
    except Exception as exc:  # noqa: BLE001 - never block the answer
        log.warning("RAGAS reflection failed, accepting answer: %s", exc)
        return ReflectionResult(scores={}, passed=True)
    limits = {"faithfulness": cfg.faithfulness_min, "context_relevance": cfg.context_relevance_min,
              "answer_relevancy": cfg.answer_relevancy_min}
    per_metric_ok = all(math.isnan(scores[k]) or scores[k] >= limits[k] for k in limits)
    clean = {k: (round(v, 3) if not math.isnan(v) else -1.0) for k, v in scores.items()}
    valid_vals = [score_val for score_val in clean.values() if score_val >= 0]
    avg_score = round(sum(valid_vals) / len(valid_vals), 3) if valid_vals else None
    # Spec 3.6: overall Triad average must exceed 0.70 (when at least one metric is valid)
    avg_ok = avg_score is None or avg_score > cfg.overall_avg_min
    passed = per_metric_ok and avg_ok
    try:
        from integrations import observability

        for metric_name, score_val in clean.items():
            if score_val >= 0:
                observability.record_score(f"rag_{metric_name}", score_val, data_type="NUMERIC")
                observability.observe_rag_score(metric=metric_name, score=score_val)
        if avg_score is not None:
            observability.record_score("rag_overall_avg", avg_score, data_type="NUMERIC")
        observability.record_score("rag_reflection_passed", passed, data_type="BOOLEAN")
    except Exception:  # noqa: BLE001 - fail-open
        pass
    return ReflectionResult(scores=clean, passed=passed)
