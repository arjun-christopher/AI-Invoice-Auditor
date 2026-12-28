"""Thin LiteLLM gateway to AWS Bedrock with config-driven task routing, failover,
and optional local Ollama fallback (used ONLY after all cloud models fail).

Everyone calls the LLM through here, so model selection, latency-aware routing,
cooldowns, automatic cross-model fallbacks, retries, timeouts, and JSON parsing
behave consistently in every agent. Credentials: LiteLLM reads AWS_* from the
environment; nothing is passed or logged here.

Zero-code extensibility:
  * Add new chat models simply by listing their model IDs (comma-separated,
    with or without the ``bedrock/`` prefix, or any ``provider/model`` ID) in
    ``.env`` under ``LLM_REASONING_MODEL``, ``LLM_TRANSLATION_MODEL``,
    ``LLM_RAG_MODEL``, ``LLM_FAST_MODEL``, or ``LLM_CHAT_FALLBACKS``.
  * Optional local Ollama fallback models (``LLM_OLLAMA_TRANSLATION_MODEL``,
    ``LLM_OLLAMA_FALLBACK_MODEL``, ``OLLAMA_EMBEDDING_MODEL``, ``OLLAMA_API_BASE``)
    are registered in the same LiteLLM Router with business-aligned parameters and
    invoked ONLY when all AWS Bedrock models fail.
  * Add new eval embedding models by listing them (comma-separated) in
    ``EMBEDDING_EVAL_MODEL``; switch the Qdrant vector-store embedding model
    via ``EMBEDDING_MODEL`` + ``EMBEDDING_DIM``.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from difflib import SequenceMatcher
from typing import Any, cast

import litellm

from config.config import Settings, get_settings
from integrations.ollama_setup import get_active_ollama_base

log = logging.getLogger(__name__)

# compose passes AWS_SESSION_TOKEN="" when it is not set; an EMPTY token makes
# LiteLLM sign requests with an empty session token (auth error). Remove it.
for _var in ("AWS_SESSION_TOKEN", "AWS_PROFILE_NAME", "AWS_ROLE_NAME"):
    if os.environ.get(_var) == "":
        os.environ.pop(_var)

litellm.drop_params = True  # ignore params a given Bedrock model does not support
litellm.suppress_debug_info = True

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)
_THINK_BLOCK = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_TRANS_LANG_RE = re.compile(r"from\s+([A-Za-z][A-Za-z\s-]{1,30}?)\s+to\s+English", re.IGNORECASE)
_TRANS_BLOCK_RE = re.compile(r"<<<\s*\n(.*?)\n\s*>>>", re.DOTALL)
_last_served = threading.local()
_COHERE_EMBED_BATCH = 96  # Cohere embed limit per request
_TITAN_EMBED_BATCH = 16  # Titan invokes per item; keep batches bounded under timeout
_DEFAULT_EMBED_BATCH = 32  # safe default batch size for future embed providers
_EMBED_BATCH = _COHERE_EMBED_BATCH  # backwards-compatible alias

_TASK_ALIASES = frozenset({"reasoning", "translation", "rag", "fast", "vision", "auto"})

_router_lock = threading.Lock()
_router_state: tuple[
    tuple[Any, ...] | None,
    litellm.Router | None,
    set[str],
    dict[str, str],
    dict[str, str],
    dict[str, Any],
] = (None, None, set(), {}, {}, {})


class LLMOutputError(ValueError):
    """The model answered, but not in the format we asked for."""


def _normalize_model_id(model: str) -> str:
    """Normalize bare Bedrock model IDs (containing '.') to 'bedrock/<id>' while
    leaving provider-prefixed IDs ('bedrock/...', 'openai/...'), task aliases,
    and test doubles ('fake') untouched."""
    raw = model.strip()
    if not raw or "/" in raw or raw in _TASK_ALIASES:
        return raw
    if "." in raw:
        return f"bedrock/{raw}"
    return raw


def _unique(items: list[str]) -> list[str]:
    """Deduplicate non-empty strings while preserving their original order."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _parse_model_list(raw: str) -> list[str]:
    """Parse a single model ID or comma-separated priority list of model IDs."""
    return _unique([_normalize_model_id(part) for part in raw.split(",") if part.strip()])


def _is_routable(model: str) -> bool:
    """True if LiteLLM recognizes a provider for this model ID (e.g. bedrock/...)."""
    if not model or "/" not in model:
        return False
    try:
        litellm.get_llm_provider(model)
        return True
    except Exception:  # noqa: BLE001
        return False


def _is_ollama_model(model: str) -> bool:
    """Return True if ``model`` targets a local Ollama chat or embedding provider."""
    return model.startswith(("ollama_chat/", "ollama/"))


def _normalize_ollama_model_id(model: str) -> str:
    """Normalize local Ollama tags ('gemma3:1b-it-q8_0', 'qwen3:1.7b') to 'ollama_chat/<tag>'."""
    raw = model.strip()
    if not raw:
        return ""
    if "/" in raw:
        return raw
    return f"ollama_chat/{raw}"


def _parse_ollama_list(raw: str) -> list[str]:
    """Parse a comma-separated list of Ollama chat model tags into normalized IDs."""
    return _unique([_normalize_ollama_model_id(part) for part in (raw or "").split(",") if part.strip()])


def _normalize_ollama_embed_model_id(model: str) -> str:
    """Normalize local Ollama embedding tags ('snowflake-arctic-embed2') to 'ollama/<tag>'."""
    raw = model.strip()
    if not raw:
        return ""
    if raw.startswith("ollama_chat/"):
        return f"ollama/{raw[len('ollama_chat/'):]}"
    if "/" in raw:
        return raw
    return f"ollama/{raw}"


def _parse_ollama_embed_list(raw: str) -> list[str]:
    """Parse a comma-separated list of Ollama embedding tags into ``ollama/<tag>`` IDs."""
    return _unique([_normalize_ollama_embed_model_id(part) for part in (raw or "").split(",") if part.strip()])


def _resolve_ollama_base(s: Settings) -> str:
    """Return the active Ollama API base URL stripped of trailing slashes, or ``""``."""
    return (get_active_ollama_base() or s.OLLAMA_API_BASE or "").strip().rstrip("/")


def _chat_deployment_params(model_id: str, region: str, ollama_api_base: str = "") -> dict[str, Any]:
    """Build LiteLLM ``litellm_params`` dict for a chat model deployment."""
    params: dict[str, Any] = {"model": model_id}
    if model_id.startswith("bedrock/"):
        params["aws_region_name"] = region
    elif _is_ollama_model(model_id) and ollama_api_base:
        params["api_base"] = ollama_api_base
    return params


def _embed_deployment_params(
    model_id: str,
    region: str,
    cohere_input_type: str | None,
    ollama_api_base: str = "",
) -> dict[str, Any]:
    """Build LiteLLM ``litellm_params`` dict for an embedding model deployment."""
    params: dict[str, Any] = {"model": model_id}
    if model_id.startswith("bedrock/"):
        params["aws_region_name"] = region
    elif _is_ollama_model(model_id) and ollama_api_base:
        params["api_base"] = ollama_api_base
    if cohere_input_type and "cohere" in model_id.lower():
        params["input_type"] = cohere_input_type
    return params


def _embed_batch_size(model_id: str) -> int:
    """Return the provider-safe maximum texts per embedding API call."""
    low = model_id.lower()
    if "cohere" in low:
        return _COHERE_EMBED_BATCH
    if "titan" in low:
        return _TITAN_EMBED_BATCH
    return _DEFAULT_EMBED_BATCH


def _router_cache_key(s: Settings) -> tuple[Any, ...]:
    """Return a hashable tuple of routing settings used to invalidate the cached Router."""
    return (
        s.AWS_REGION_NAME,
        s.LLM_REASONING_MODEL,
        s.LLM_TRANSLATION_MODEL,
        s.LLM_RAG_MODEL,
        s.LLM_FAST_MODEL,
        s.LLM_VISION_MODEL,
        s.LLM_CHAT_FALLBACKS,
        s.EMBEDDING_MODEL,
        s.EMBEDDING_EVAL_MODEL,
        s.LLM_TIMEOUT_SECONDS,
        s.LLM_MAX_RETRIES,
        s.LLM_ROUTING_STRATEGY,
        s.LLM_ALLOWED_FAILS,
        s.LLM_COOLDOWN_SECONDS,
        _resolve_ollama_base(s),
        s.LLM_OLLAMA_TRANSLATION_MODEL,
        s.LLM_OLLAMA_FALLBACK_MODEL,
        s.OLLAMA_EMBEDDING_MODEL,
        s.OLLAMA_TIMEOUT_SECONDS,
    )


def _first_routable(models: list[str], routable: set[str]) -> str | None:
    """Return the first model ID in ``models`` present in ``routable``, or ``None``."""
    return next((m for m in models if m in routable), None)


def _build_router(
    s: Settings,
) -> tuple[litellm.Router | None, set[str], dict[str, str], dict[str, str], dict[str, Any]]:
    """Construct a LiteLLM Router with separate cloud and local Ollama fallback chains.

    Registers one deployment per physical chat model, resolves task aliases
    (``reasoning``, ``translation``, ``rag``, ``fast``, ``auto``), wires cloud-only
    chat/embedding fallback lists, and configures optional Ollama fallback deployments.
    """
    reasoning_list = _parse_model_list(s.LLM_REASONING_MODEL)
    translation_list = _parse_model_list(s.LLM_TRANSLATION_MODEL)
    rag_list = _parse_model_list(s.LLM_RAG_MODEL)
    fast_list = _parse_model_list(s.LLM_FAST_MODEL)
    vision_list = _parse_model_list(s.LLM_VISION_MODEL)
    extra_chat = _parse_model_list(s.LLM_CHAT_FALLBACKS)
    embed_primary_list = _parse_model_list(s.EMBEDDING_MODEL)
    embed_primary = embed_primary_list[0] if embed_primary_list else ""
    embed_eval_list = [m for m in _parse_model_list(s.EMBEDDING_EVAL_MODEL) if _is_routable(m)]

    # Keep primary/cloud models (AWS Bedrock, etc.) strictly separate from local Ollama fallbacks
    # so AWS models are ALWAYS attempted first and Ollama is ONLY used if all cloud models fail.
    all_tier_entries = [*reasoning_list, *translation_list, *rag_list, *fast_list, *vision_list, *extra_chat]
    chat_models = _unique([m for m in all_tier_entries if _is_routable(m) and not _is_ollama_model(m)])

    ollama_api_base = _resolve_ollama_base(s)
    ollama_translation_list = _unique(
        [m for m in _parse_ollama_list(s.LLM_OLLAMA_TRANSLATION_MODEL) if _is_routable(m)]
    )
    ollama_default_list = _unique([m for m in _parse_ollama_list(s.LLM_OLLAMA_FALLBACK_MODEL) if _is_routable(m)])
    ollama_extra = _unique([m for m in all_tier_entries if _is_routable(m) and _is_ollama_model(m)])
    ollama_models = _unique([*ollama_translation_list, *ollama_default_list, *ollama_extra]) if ollama_api_base else []

    model_list: list[dict[str, Any]] = []
    routable_targets: set[str] = set()
    task_aliases: dict[str, str] = {}
    router_aliases: dict[str, str] = {}
    chat_fallbacks: list[dict[str, list[str]]] = []
    embed_fallbacks: list[dict[str, list[str]]] = []

    # 1 shared deployment per physical chat model -> cooldowns & EWMA latency
    # measurements are shared across all tasks using that model.
    for m in chat_models:
        model_list.append(
            {
                "model_name": m,
                "litellm_params": _chat_deployment_params(m, s.AWS_REGION_NAME),
            }
        )
        routable_targets.add(m)

    for om in ollama_models:
        model_list.append(
            {
                "model_name": om,
                "litellm_params": _chat_deployment_params(om, s.AWS_REGION_NAME, ollama_api_base),
            }
        )
        routable_targets.add(om)

    def _cloud_chain(primary: str, preferred: list[str]) -> list[str]:
        return [
            m
            for m in _unique([*preferred, *chat_models])
            if m != primary and m in routable_targets and not _is_ollama_model(m)
        ]

    # Resolve task aliases before calling Router so LiteLLM tracks the physical
    # model in its visited fallback set and never retries a failed primary twice.
    cloud_set = set(chat_models)
    reasoning_primary = _first_routable(reasoning_list, cloud_set)
    translation_primary = _first_routable(translation_list, cloud_set)
    rag_primary = _first_routable(rag_list, cloud_set)
    fast_primary = _first_routable(fast_list, cloud_set)
    vision_primary = _first_routable(vision_list, cloud_set)
    auto_primary = fast_primary or (chat_models[0] if chat_models else None)

    for alias, primary in (
        ("reasoning", reasoning_primary),
        ("translation", translation_primary),
        ("rag", rag_primary),
        ("fast", fast_primary),
        ("vision", vision_primary),
        ("auto", auto_primary),
    ):
        if primary:
            task_aliases[alias] = primary

    # Physical-model fallback chains for AWS/cloud models ONLY: each tier's own
    # comma-separated backups come first, then complementary cloud tiers, then extra cloud fallbacks.
    fallback_map: dict[str, list[str]] = {}
    for m in chat_models:
        if m == reasoning_primary:
            preferred = [*reasoning_list[1:], *rag_list, *translation_list, *fast_list, *extra_chat]
        elif m == fast_primary:
            preferred = [*fast_list[1:], *reasoning_list, *rag_list, *translation_list, *extra_chat]
        elif m in (translation_primary, rag_primary):
            preferred = [*translation_list[1:], *rag_list[1:], *reasoning_list, *fast_list, *extra_chat]
        else:
            preferred = chat_models
        fb = _cloud_chain(m, preferred)
        if fb:
            chat_fallbacks.append({m: fb})
            fallback_map[m] = fb

    # Local Ollama fallback tier (used ONLY when all cloud/AWS models fail):
    #   * translation -> gemma3:1b-it-q8_0 (multilingual) -> qwen3:1.7b
    #   * all other   -> qwen3:1.7b                       -> gemma3:1b-it-q8_0
    ollama_set = set(ollama_models)
    ollama_trans_primary = (
        _first_routable(ollama_translation_list, ollama_set)
        or _first_routable(ollama_default_list, ollama_set)
        or (ollama_models[0] if ollama_models else None)
    )
    ollama_default_primary = (
        _first_routable(ollama_default_list, ollama_set)
        or _first_routable(ollama_translation_list, ollama_set)
        or (ollama_models[0] if ollama_models else None)
    )
    ollama_targets: dict[str, str] = {}
    if ollama_trans_primary:
        ollama_targets["translation"] = ollama_trans_primary
    if ollama_default_primary:
        ollama_targets["default"] = ollama_default_primary

    ollama_fallback_map: dict[str, list[str]] = {}
    for om in ollama_models:
        if om == ollama_trans_primary:
            pref = [*ollama_translation_list[1:], *ollama_default_list, *ollama_extra]
        elif om == ollama_default_primary:
            pref = [*ollama_default_list[1:], *ollama_translation_list, *ollama_extra]
        else:
            pref = ollama_models
        ofb = [x for x in _unique([*pref, *ollama_models]) if x != om and x in ollama_set]
        if ofb:
            chat_fallbacks.append({om: ofb})
            ollama_fallback_map[om] = ofb

    # Embedding deployments
    if _is_routable(embed_primary):
        model_list.append(
            {
                "model_name": "embed:search_document",
                "litellm_params": _embed_deployment_params(embed_primary, s.AWS_REGION_NAME, "search_document"),
            }
        )
        model_list.append(
            {
                "model_name": "embed:search_query",
                "litellm_params": _embed_deployment_params(embed_primary, s.AWS_REGION_NAME, "search_query"),
            }
        )
        routable_targets.update({"embed:search_document", "embed:search_query"})

    eval_chain_models: list[str] = []
    if embed_eval_list:
        model_list.append(
            {
                "model_name": "embed:eval",
                "litellm_params": _embed_deployment_params(embed_eval_list[0], s.AWS_REGION_NAME, "search_query"),
            }
        )
        routable_targets.add("embed:eval")
        eval_chain_models.append(embed_eval_list[0])
        eval_fb_groups: list[str] = []
        for idx, extra_eval in enumerate(embed_eval_list[1:], start=1):
            grp = f"embed:eval:{idx}"
            model_list.append(
                {
                    "model_name": grp,
                    "litellm_params": _embed_deployment_params(extra_eval, s.AWS_REGION_NAME, "search_query"),
                }
            )
            routable_targets.add(grp)
            eval_fb_groups.append(grp)
            eval_chain_models.append(extra_eval)
        if "embed:search_query" in routable_targets and embed_primary not in embed_eval_list:
            eval_fb_groups.append("embed:search_query")
            eval_chain_models.append(embed_primary)
        if eval_fb_groups:
            embed_fallbacks.append({"embed:eval": eval_fb_groups})
    elif "embed:search_query" in routable_targets:
        router_aliases["embed:eval"] = "embed:search_query"
        routable_targets.add("embed:eval")
        eval_chain_models.append(embed_primary)

    ollama_embed_models = (
        _unique([m for m in _parse_ollama_embed_list(s.OLLAMA_EMBEDDING_MODEL) if _is_routable(m)])
        if ollama_api_base
        else []
    )
    if ollama_embed_models:
        model_list.append(
            {
                "model_name": "embed:ollama",
                "litellm_params": _embed_deployment_params(
                    ollama_embed_models[0], s.AWS_REGION_NAME, None, ollama_api_base
                ),
            }
        )
        routable_targets.add("embed:ollama")
        ollama_embed_fb_groups: list[str] = []
        for idx, extra_oe in enumerate(ollama_embed_models[1:], start=1):
            grp = f"embed:ollama:{idx}"
            model_list.append(
                {
                    "model_name": grp,
                    "litellm_params": _embed_deployment_params(extra_oe, s.AWS_REGION_NAME, None, ollama_api_base),
                }
            )
            routable_targets.add(grp)
            ollama_embed_fb_groups.append(grp)
        if ollama_embed_fb_groups:
            embed_fallbacks.append({"embed:ollama": ollama_embed_fb_groups})

    if not model_list:
        return None, set(), {}, {}, {}

    all_fallbacks = chat_fallbacks + embed_fallbacks
    router = litellm.Router(
        model_list=model_list,
        model_group_alias=router_aliases,
        fallbacks=all_fallbacks,
        context_window_fallbacks=chat_fallbacks,
        content_policy_fallbacks=chat_fallbacks,
        num_retries=min(max(s.LLM_MAX_RETRIES, 0), 1),
        timeout=s.LLM_TIMEOUT_SECONDS,
        allowed_fails=s.LLM_ALLOWED_FAILS,
        cooldown_time=s.LLM_COOLDOWN_SECONDS,
        routing_strategy=s.LLM_ROUTING_STRATEGY,  # type: ignore[arg-type]
    )
    summary: dict[str, Any] = {
        "strategy": s.LLM_ROUTING_STRATEGY,
        "allowed_fails": s.LLM_ALLOWED_FAILS,
        "cooldown_seconds": s.LLM_COOLDOWN_SECONDS,
        "chat_models": chat_models,
        "vision_model": vision_primary,
        "task_aliases": task_aliases,
        "chat_fallbacks": fallback_map,
        "ollama_api_base": ollama_api_base or None,
        "ollama_models": ollama_models,
        "ollama_targets": ollama_targets,
        "ollama_fallbacks": ollama_fallback_map,
        "ollama_embed_models": ollama_embed_models,
        "embed_vector_store": embed_primary if _is_routable(embed_primary) else None,
        "embed_eval_chain": eval_chain_models,
    }
    log.debug(
        "LiteLLM Router initialized: chat=%s ollama=%s embed=%s eval=%s ollama_embed=%s strategy=%s cooldown=%.0fs",
        chat_models,
        ollama_models,
        embed_primary,
        eval_chain_models,
        ollama_embed_models,
        s.LLM_ROUTING_STRATEGY,
        s.LLM_COOLDOWN_SECONDS,
    )
    return router, routable_targets, task_aliases, ollama_targets, summary


def _get_router(
    s: Settings,
) -> tuple[litellm.Router | None, set[str], dict[str, str], dict[str, str], dict[str, Any]]:
    """Return the cached LiteLLM Router state, rebuilding thread-safely if config changed."""
    global _router_state
    key = _router_cache_key(s)
    with _router_lock:
        cached_key, cached_router, cached_targets, cached_aliases, cached_ollama, cached_summary = _router_state
        if cached_key == key:
            return cached_router, cached_targets, cached_aliases, cached_ollama, cached_summary
        router, targets, aliases, ollama_targets, summary = _build_router(s)
        _router_state = (key, router, targets, aliases, ollama_targets, summary)
        return router, targets, aliases, ollama_targets, summary


def get_router() -> litellm.Router | None:
    """Return the active LiteLLM Router (None when only non-provider test models are configured)."""
    router, _, _, _, _ = _get_router(get_settings())
    return router


def routing_summary() -> dict[str, Any]:
    """Return a snapshot of the active config-driven routing table."""
    _, _, _, _, summary = _get_router(get_settings())
    return dict(summary)


def reset_router() -> None:
    """Clear the cached LiteLLM Router (e.g. after runtime config changes or in tests)."""
    global _router_state
    with _router_lock:
        _router_state = (None, None, set(), {}, {}, {})
    _last_served.model = None
    _last_served.embed_model = None


def last_served_model() -> str | None:
    """Return the physical model ID that served the most recent completion on this thread."""
    return getattr(_last_served, "model", None)


def _extract_translation_payload(prompt: str) -> tuple[str, str] | None:
    """Extract (source_language, raw_invoice_text) from prompts/translation.md."""
    m_block = _TRANS_BLOCK_RE.search(prompt)
    if not m_block:
        return None
    raw_text = m_block.group(1).strip()
    if not raw_text:
        return None
    m_lang = _TRANS_LANG_RE.search(prompt)
    source_lang = m_lang.group(1).strip() if m_lang else "the source language"
    return source_lang, raw_text


_OLLAMA_TRANS_SYSTEM = (
    "You are an expert financial invoice translator for AI Invoice Auditor. "
    "Translate every non-English word in the invoice into natural English "
    "(field labels, table headers, month names, countries, tax labels, and item descriptions). "
    "Keep company names, invoice/PO/SKU codes, numbers, currencies, and line layout intact. "
    "Output ONLY the translated English invoice text."
)

_OLLAMA_TRANS_EXAMPLE_DE = (
    (
        "Translate from German to English:\n"
        "NordFracht GmbH\n"
        "Berlin, Deutschland\n"
        "Rechnungsnummer: RE-10\n"
        "Rechnungsdatum: 01.03.2025\n"
        "Bestellnummer: PO-500\n"
        "Artikelcode | Beschreibung | Menge | Einzelpreis | Gesamt\n"
        "SKU-10 | Holzkisten | 5 | 20,00 EUR | 100,00 EUR\n"
        "Zwischensumme: 100,00 EUR\n"
        "MwSt (19%): 19,00 EUR\n"
        "Gesamtbetrag: 119,00 EUR"
    ),
    (
        "NordFracht GmbH\n"
        "Berlin, Germany\n"
        "Invoice Number: RE-10\n"
        "Invoice Date: 01.03.2025\n"
        "Purchase Order: PO-500\n"
        "Item Code | Description | Quantity | Unit Price | Total\n"
        "SKU-10 | Wooden crates | 5 | 20,00 EUR | 100,00 EUR\n"
        "Subtotal: 100,00 EUR\n"
        "VAT (19%): 19,00 EUR\n"
        "Total Amount: 119,00 EUR"
    ),
)

_OLLAMA_TRANS_EXAMPLE_ROMANCE = (
    (
        "Translate from French to English:\n"
        "LogiFrance S.A.\n"
        "Paris, France\n"
        "Numéro de facture: FAC-10\n"
        "Date: 5 mai 2025\n"
        "Commande: PO-900\n"
        "Code | Description | Quantité | Prix unitaire | Total\n"
        "SKU-10 | Boîtes en bois | 5 | 20,00 EUR | 100,00 EUR\n"
        "Sous-total: 100,00 EUR\n"
        "TVA (10%): 10,00 EUR\n"
        "Montant total: 110,00 EUR"
    ),
    (
        "LogiFrance S.A.\n"
        "Paris, France\n"
        "Invoice Number: FAC-10\n"
        "Date: 5 May 2025\n"
        "Purchase Order: PO-900\n"
        "Code | Description | Quantity | Unit Price | Total\n"
        "SKU-10 | Wooden boxes | 5 | 20,00 EUR | 100,00 EUR\n"
        "Subtotal: 100,00 EUR\n"
        "VAT (10%): 10,00 EUR\n"
        "Total Amount: 110,00 EUR"
    ),
)


def _prepare_ollama_translation_messages(source_lang: str, invoice_text: str) -> list[dict[str, str]]:
    """Build a compact 1-shot plain-text translation prompt for local Ollama models (gemma3:1b-it-q8_0).

    Avoids JSON-mode copy-bias where small local models echo the foreign invoice text verbatim.
    """
    low = source_lang.lower()
    ex_u, ex_a = _OLLAMA_TRANS_EXAMPLE_DE if low in ("german", "de", "dutch", "nl") else _OLLAMA_TRANS_EXAMPLE_ROMANCE
    return [
        {"role": "system", "content": _OLLAMA_TRANS_SYSTEM},
        {"role": "user", "content": ex_u},
        {"role": "assistant", "content": ex_a},
        {"role": "user", "content": f"Translate from {source_lang} to English:\n{invoice_text}"},
    ]


def _wrap_ollama_translation_json(raw_output: str, source_text: str) -> str:
    """Wrap plain-text Ollama translation into the JSON contract expected by core_agents/translation.py."""
    cleaned = _FENCE.sub("", raw_output.strip()).strip()
    # If the model (or a test double) already returned valid translation JSON, preserve it
    try:
        existing = json.loads(cleaned)
        if isinstance(existing, dict) and existing.get("translated_text"):
            return cleaned
    except json.JSONDecodeError:
        pass
    similarity = SequenceMatcher(None, source_text.strip().lower(), cleaned.lower()).ratio()
    if similarity >= 0.92:
        log.warning(
            "local Ollama translation closely echoed source text (similarity=%.2f); lowering confidence", similarity
        )
        confidence = 0.40
    else:
        confidence = 0.90
    return json.dumps({"translated_text": cleaned, "confidence": confidence}, ensure_ascii=False)


def _ollama_max_tokens(model_id: str, requested: int | None) -> int:
    """Bound completion length for small local models so they stay within context & latency limits."""
    low = model_id.lower()
    cap = 512 if "tinyllama" in low else 1200
    if requested is None or requested <= 0:
        return cap
    return min(requested, cap)


def _ollama_thinking_disabled(model_id: str) -> bool:
    """Disable default thinking mode on local reasoning models (e.g. Qwen3) for fast, clean output."""
    low = model_id.lower()
    return "qwen3" in low


def _strip_think_tags(text: str) -> str:
    """Strip any stray <think>...</think> reasoning block emitted by local thinking models."""
    return _THINK_BLOCK.sub("", text).strip()


def _compact_persona_identity(system: str | None) -> str:
    """Extract the first non-empty line (up to 240 chars) from a system prompt for local models."""
    if not system:
        return "You are an AI Invoice Auditor specialist."
    first_line = next((ln.strip() for ln in system.splitlines() if ln.strip()), "")
    if not first_line:
        return "You are an AI Invoice Auditor specialist."
    return first_line[:240]


def _prepare_ollama_messages(
    messages: list[dict[str, str]],
    *,
    is_translation: bool,
    json_mode: bool,
    model_id: str,
) -> list[dict[str, str]]:
    """Align prompts & context size for local Ollama fallback models (qwen3 / gemma3).

    Preserves the agent's specialist identity while keeping instructions compact and
    strictly grounded in invoice-auditing business rules (never inventing figures,
    preserving SKUs/POs/numbers verbatim, fitting bounded local context windows).
    """
    system_orig = next((m["content"] for m in messages if m["role"] == "system"), None)
    identity = _compact_persona_identity(system_orig)
    if is_translation:
        domain_rules = (
            "Translate ALL lines of the invoice faithfully into English. "
            "Preserve every number, date, amount, currency symbol/code, invoice number, "
            "PO number, SKU code, tax ID, IBAN, e-mail, and company name verbatim. "
            "Put the complete multi-line translation in translated_text using \\n for line breaks."
        )
    else:
        domain_rules = (
            "Operate strictly for AI Invoice Auditor financial accuracy. "
            "Use ONLY facts and values explicitly printed in the provided invoice or context; "
            "use null if a field is missing and never invent amounts, invoice numbers, vendor IDs, or SKUs."
        )
    if json_mode:
        domain_rules += " Return ONLY a single valid JSON object matching the exact requested schema."

    compact_system = f"{identity} {domain_rules}"
    out: list[dict[str, str]] = [{"role": "system", "content": compact_system}]
    max_user_chars = 4600 if "tinyllama" in model_id.lower() else 12000
    for m in messages:
        if m["role"] == "system":
            continue
        content = m["content"]
        if len(content) > max_user_chars:
            head = content[: int(max_user_chars * 0.55)]
            tail = content[-int(max_user_chars * 0.40) :]
            content = f"{head}\n...[truncated for local model context]...\n{tail}"
        out.append({"role": m["role"], "content": content})
    return out


def complete(
    prompt: str,
    *,
    model: str,
    system: str | None = None,
    temperature: float = 0.0,
    max_tokens: int | None = 2048,
    task: str | None = None,
    json_mode: bool = False,
) -> str:
    """Execute a chat completion through the LiteLLM Router with guardrails and failover.

    Sanitizes input prompts, resolves task aliases to cloud deployments, falls back to
    local Ollama only after all cloud deployments fail, scrubs the output, records
    observability telemetry, and returns the final text response. Raises
    ``LLMOutputError`` on empty model output.
    """
    from config import prompts as prompt_mod
    from integrations import guardrails, observability

    _last_served.model = None
    s = get_settings()
    stage = task or "llm_gateway"
    san = guardrails.sanitize_prompt_for_llm(
        prompt,
        system,
        stage=stage,
        max_tokens=max_tokens,
        is_query=(task in ("rag", "sql", "query")),
    )
    prompt = san.prompt
    system = san.system
    max_tokens = san.max_tokens

    candidates = _parse_model_list(model)
    raw_target = candidates[0] if candidates else model.strip()
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    router, routable, task_aliases, ollama_targets, _ = _get_router(s)
    target = task_aliases.get(raw_target, raw_target)
    is_translation = task == "translation" or raw_target == "translation"
    trans_payload = _extract_translation_payload(prompt) if is_translation else None
    used_plain_ollama_translation = False
    lineage = prompt_mod.last_prompt_lineage()
    gen_meta: dict[str, Any] = {
        "task": stage,
        "requested_model": target,
        "json_mode": json_mode,
        **lineage,
    }

    def _build_ollama_call(ollama_model: str) -> tuple[dict[str, Any], bool]:
        if is_translation and trans_payload is not None:
            src_lang, src_text = trans_payload
            kw_trans: dict[str, Any] = {
                "model": ollama_model,
                "messages": _prepare_ollama_translation_messages(src_lang, src_text),
                "temperature": temperature,
                "max_tokens": _ollama_max_tokens(ollama_model, max_tokens),
                "timeout": s.OLLAMA_TIMEOUT_SECONDS,
            }
            if _ollama_thinking_disabled(ollama_model):
                kw_trans["think"] = False
            return kw_trans, True
        kw: dict[str, Any] = {
            "model": ollama_model,
            "messages": _prepare_ollama_messages(
                messages,
                is_translation=is_translation,
                json_mode=json_mode,
                model_id=ollama_model,
            ),
            "temperature": temperature,
            "max_tokens": _ollama_max_tokens(ollama_model, max_tokens),
            "timeout": s.OLLAMA_TIMEOUT_SECONDS,
        }
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        if _ollama_thinking_disabled(ollama_model):
            kw["think"] = False
        return kw, False

    t0 = time.perf_counter()
    failover_used = False
    with observability.start_generation(
        f"llm.{stage}",
        model=target,
        as_type="generation",
        input_data=messages,
        metadata=gen_meta,
        model_parameters={"temperature": temperature, "max_tokens": max_tokens},
    ) as gen:
        try:
            if router is not None and target in routable:
                try:
                    if _is_ollama_model(target):
                        call_kwargs, used_plain_ollama_translation = _build_ollama_call(target)
                    else:
                        call_kwargs = {
                            "model": target,
                            "messages": messages,
                            "temperature": temperature,
                            "max_tokens": max_tokens,
                            "timeout": s.LLM_TIMEOUT_SECONDS,
                        }
                    resp = router.completion(**call_kwargs)
                except Exception as cloud_exc:
                    ollama_key = "translation" if is_translation else "default"
                    ollama_target = ollama_targets.get(ollama_key)
                    if _is_ollama_model(target) or not ollama_target or ollama_target not in routable:
                        raise
                    failover_used = True
                    log.warning(
                        "LLM cloud-to-local failover: requested=%s (all cloud models failed) -> ollama=%s",
                        target,
                        ollama_target,
                    )
                    ollama_kwargs, used_plain_ollama_translation = _build_ollama_call(ollama_target)
                    try:
                        resp = router.completion(**ollama_kwargs)
                    except Exception as ollama_exc:
                        log.warning("LLM local Ollama fallback (%s) also failed: %s", ollama_target, ollama_exc)
                        raise cloud_exc from ollama_exc
            else:
                extra: dict[str, Any] = {}
                if target.startswith("bedrock/") or "/" not in target:
                    extra["aws_region_name"] = s.AWS_REGION_NAME
                elif _is_ollama_model(target):
                    api_base = _resolve_ollama_base(s)
                    if api_base:
                        extra["api_base"] = api_base
                    if json_mode and not (is_translation and trans_payload is not None):
                        extra["response_format"] = {"type": "json_object"}
                    if _ollama_thinking_disabled(target):
                        extra["think"] = False
                resp = litellm.completion(
                    model=target,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=s.LLM_TIMEOUT_SECONDS,
                    num_retries=s.LLM_MAX_RETRIES,
                    **extra,
                )
        except Exception:
            observability.observe_llm(
                task=stage,
                model_served=target,
                outcome="error",
                failover=failover_used,
                duration_seconds=time.perf_counter() - t0,
            )
            raise

        served = getattr(resp, "model", None)
        served_model = served or target
        _last_served.model = served_model
        if served and served != target and not target.endswith(served):
            failover_used = True
            log.warning("LLM failover: requested=%s served=%s", target, served)
        content = cast(Any, resp).choices[0].message.content
        if content and _is_ollama_model(_last_served.model or ""):
            content = _strip_think_tags(content)
        usage, cost_usd = observability.extract_usage_and_cost(resp, served_model)
        elapsed_s = time.perf_counter() - t0
        if not content:
            observability.observe_llm(
                task=stage,
                model_served=served_model,
                outcome="empty_output",
                failover=failover_used,
                duration_seconds=elapsed_s,
                usage=usage,
                cost_usd=cost_usd,
            )
            raise LLMOutputError(f"empty completion from {served_model}")
        content = guardrails.sanitize_llm_response(content, stage=stage)
        final_out = (
            _wrap_ollama_translation_json(content, trans_payload[1])
            if (used_plain_ollama_translation and json_mode and trans_payload is not None)
            else content
        )
        gen.finish_generation(
            served_model=served_model,
            output=final_out,
            usage=usage,
            cost_usd=cost_usd,
            failover=failover_used,
            metadata=gen_meta,
        )
        observability.observe_llm(
            task=stage,
            model_served=served_model,
            outcome="ok",
            failover=failover_used,
            duration_seconds=elapsed_s,
            usage=usage,
            cost_usd=cost_usd,
        )
        log.info(
            "event=llm_complete task=%s requested=%s served=%s failover=%s input_tokens=%d output_tokens=%d total_tokens=%d cost_usd=%.6f output_chars=%d duration_ms=%.1f",
            stage,
            target,
            served_model,
            failover_used,
            int((usage or {}).get("input") or 0),
            int((usage or {}).get("output") or 0),
            int((usage or {}).get("total") or 0),
            float(cost_usd or 0.0),
            len(final_out),
            elapsed_s * 1000.0,
        )
        if failover_used:
            observability.record_score(
                "llm_failover_used",
                True,
                data_type="BOOLEAN",
                comment=f"requested={target} served={served_model}",
            )
        return final_out


def parse_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating ``` fences,
    <think> blocks, and leading/trailing prose. Raises LLMOutputError."""
    cleaned = _FENCE.sub("", _strip_think_tags(text.strip())).strip()
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise LLMOutputError(f"no JSON object in model output: {text[:300]!r}") from None
        try:
            obj = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMOutputError(f"invalid JSON in model output: {exc}") from exc
    if not isinstance(obj, dict):
        raise LLMOutputError("model output JSON is not an object")
    return obj


def complete_json(
    prompt: str, *, model: str, system: str | None = None, max_tokens: int | None = 4096, task: str | None = None
) -> dict[str, Any]:
    """Run ``complete(..., json_mode=True)`` and parse the response as a JSON object."""
    return parse_json_object(
        complete(prompt, model=model, system=system, max_tokens=max_tokens, task=task, json_mode=True)
    )


def complete_vision(
    prompt: str,
    images: list[tuple[bytes, str]],
    *,
    model: str | None = None,
    system: str | None = None,
    temperature: float = 0.0,
    max_tokens: int | None = 4096,
    task: str = "vision_ocr",
) -> str:
    """Execute a multimodal vision completion (text + PNG/JPEG images) via LiteLLM / AWS Bedrock.

    Encodes each ``(image_bytes, mime_type)`` pair using LiteLLM's multimodal ``image_url`` data-URI
    contract (translated natively to AWS Bedrock Converse ``image`` blocks for Amazon Nova Lite /
    Claude vision models), applies RAI input/output guardrails, and records LangFuse + Prometheus
    telemetry without shipping raw base64 blobs to observability traces.
    """
    from integrations import guardrails, observability

    if not images:
        raise ValueError("complete_vision requires at least one (image_bytes, mime_type) pair")

    _last_served.model = None
    s = get_settings()
    requested_raw = (model or s.LLM_VISION_MODEL or "").strip()
    if not requested_raw:
        raise ValueError("LLM_VISION_MODEL is not configured")

    san = guardrails.sanitize_prompt_for_llm(
        prompt,
        system,
        stage=task,
        max_tokens=max_tokens,
        is_query=False,
    )
    prompt = san.prompt
    system = san.system
    max_tokens = san.max_tokens

    candidates = _parse_model_list(requested_raw)
    raw_target = candidates[0] if candidates else requested_raw
    router, routable, task_aliases, _, _ = _get_router(s)
    target = task_aliases.get(raw_target, raw_target)

    content_blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    total_bytes = 0
    mime_types: list[str] = []
    for raw_bytes, mime_type in images:
        if not raw_bytes:
            continue
        mime = (mime_type or "image/png").strip()
        total_bytes += len(raw_bytes)
        mime_types.append(mime)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        content_blocks.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            }
        )
    if len(content_blocks) == 1:
        raise ValueError("complete_vision received empty image payloads")

    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": content_blocks})

    trace_input = {
        "prompt_preview": prompt[:300],
        "image_count": len(mime_types),
        "total_image_bytes": total_bytes,
        "mime_types": mime_types,
    }
    gen_meta: dict[str, Any] = {
        "task": task,
        "requested_model": target,
        "multimodal": True,
        "image_count": len(mime_types),
        "total_image_bytes": total_bytes,
    }

    t0 = time.perf_counter()
    failover_used = False
    with observability.start_generation(
        f"llm.{task}",
        model=target,
        as_type="generation",
        input_data=trace_input,
        metadata=gen_meta,
        model_parameters={"temperature": temperature, "max_tokens": max_tokens},
    ) as gen:
        try:
            if router is not None and target in routable and not _is_ollama_model(target):
                resp = router.completion(
                    model=target,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=s.LLM_TIMEOUT_SECONDS,
                )
            else:
                extra: dict[str, Any] = {}
                if target.startswith("bedrock/") or "/" not in target:
                    extra["aws_region_name"] = s.AWS_REGION_NAME
                elif _is_ollama_model(target):
                    api_base = _resolve_ollama_base(s)
                    if api_base:
                        extra["api_base"] = api_base
                resp = litellm.completion(
                    model=target,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=s.LLM_TIMEOUT_SECONDS,
                    num_retries=s.LLM_MAX_RETRIES,
                    **extra,
                )
        except Exception:
            observability.observe_llm(
                task=task,
                model_served=target,
                outcome="error",
                failover=failover_used,
                duration_seconds=time.perf_counter() - t0,
            )
            raise

        served = getattr(resp, "model", None)
        served_model = served or target
        _last_served.model = served_model
        if served and served != target and not target.endswith(served):
            failover_used = True
            log.warning("LLM vision failover: requested=%s served=%s", target, served)
        content = cast(Any, resp).choices[0].message.content
        usage, cost_usd = observability.extract_usage_and_cost(resp, served_model)
        elapsed_s = time.perf_counter() - t0
        if not content:
            observability.observe_llm(
                task=task,
                model_served=served_model,
                outcome="empty_output",
                failover=failover_used,
                duration_seconds=elapsed_s,
                usage=usage,
                cost_usd=cost_usd,
            )
            raise LLMOutputError(f"empty vision completion from {served_model}")
        content = guardrails.sanitize_llm_response(content, stage=task)
        gen.finish_generation(
            served_model=served_model,
            output=content,
            usage=usage,
            cost_usd=cost_usd,
            failover=failover_used,
            metadata=gen_meta,
        )
        observability.observe_llm(
            task=task,
            model_served=served_model,
            outcome="ok",
            failover=failover_used,
            duration_seconds=elapsed_s,
            usage=usage,
            cost_usd=cost_usd,
        )
        log.info(
            "event=llm_vision_complete task=%s requested=%s served=%s failover=%s images=%d bytes=%d "
            "input_tokens=%d output_tokens=%d output_chars=%d duration_ms=%.1f",
            task,
            target,
            served_model,
            failover_used,
            len(mime_types),
            total_bytes,
            int((usage or {}).get("input") or 0),
            int((usage or {}).get("output") or 0),
            len(content),
            elapsed_s * 1000.0,
        )
        return content


def last_embed_model() -> str | None:
    """Return the actual model ID that served the most recent embed() on this thread."""
    return getattr(_last_served, "embed_model", None)


def _prepare_ollama_embed_inputs(texts: list[str], *, input_type: str, model_id: str) -> list[str]:
    """Apply model-specific task prefixes for local Ollama embedding models.

    * Snowflake Arctic Embed 2 (`snowflake-arctic-embed2`): prefix queries/eval with
      ``query: ``; leave document chunks unprefixed.
    * Nomic Embed (`nomic-embed-text`): prefix with ``search_document: `` / ``search_query: ``.
    """
    low_model = model_id.lower()
    if "snowflake-arctic-embed" in low_model:
        if input_type == "search_document":
            return texts
        out: list[str] = []
        for t in texts:
            if t.lstrip().lower().startswith("query:"):
                out.append(t)
            else:
                out.append(f"query: {t}")
        return out
    if "nomic-embed" in low_model:
        prefix = "search_document: " if input_type == "search_document" else "search_query: "
        out = []
        for t in texts:
            low = t.lstrip().lower()
            if low.startswith(("search_document:", "search_query:", "clustering:", "classification:")):
                out.append(t)
            else:
                out.append(f"{prefix}{t}")
        return out
    return texts


def _extract_embed_vectors(
    resp: Any,
    *,
    model_label: str,
    expected_dim: int | None,
) -> tuple[list[list[float]], int | None]:
    """Extract embedding vectors from a LiteLLM response and validate consistent dimensions."""
    vecs: list[list[float]] = []
    dim = expected_dim
    for item in resp.data:
        vec = item["embedding"] if isinstance(item, dict) else item.embedding
        if not vec:
            raise LLMOutputError(f"empty embedding from {model_label}")
        if dim is None:
            dim = len(vec)
        elif len(vec) != dim:
            raise LLMOutputError(f"embedding dim {len(vec)} != EMBEDDING_DIM {dim}; fix .env")
        vecs.append(vec)
    return vecs, dim


def embed(texts: list[str], *, input_type: str) -> list[list[float]]:
    """Embed texts in batches via LiteLLM Router with optional local Ollama fallback.

    input_type:
      * "search_document" — Qdrant indexing (primary: EMBEDDING_MODEL / EMBEDDING_DIM;
                            local fallback ONLY if cloud fails: OLLAMA_EMBEDDING_MODEL)
      * "search_query"    — Qdrant retrieval (primary: EMBEDDING_MODEL / EMBEDDING_DIM;
                            local fallback ONLY if cloud fails: OLLAMA_EMBEDDING_MODEL)
      * "eval"            — Ephemeral similarity (e.g. RAGAS AnswerRelevancy); routes through
                            EMBEDDING_EVAL_MODEL -> EMBEDDING_MODEL, falling back to
                            OLLAMA_EMBEDDING_MODEL ONLY if all cloud models fail.
    """
    if not texts:
        return []
    s = get_settings()
    is_eval = input_type == "eval"
    raw_list = _parse_model_list((s.EMBEDDING_EVAL_MODEL or s.EMBEDDING_MODEL) if is_eval else s.EMBEDDING_MODEL)
    primary_model = raw_list[0] if raw_list else ""
    batch_size = _embed_batch_size(primary_model)
    group = f"embed:{input_type}" if input_type in ("search_document", "search_query", "eval") else "embed:search_query"

    router, routable, _, _, summary = _get_router(s)
    use_router = router is not None and group in routable

    vectors: list[list[float]] = []
    expected_dim: int | None = None if is_eval else s.EMBEDDING_DIM
    from integrations import observability

    t0 = time.perf_counter()
    with observability.start_generation(
        f"embed.{input_type}",
        model=primary_model or group,
        as_type="embedding",
        metadata={"input_type": input_type, "batch_count": len(texts)},
    ) as emb_obs:
        try:
            served_model = primary_model
            for i in range(0, len(texts), batch_size):
                batch = texts[i : i + batch_size]
                if use_router and router is not None:
                    resp = router.embedding(
                        model=group,
                        input=cast(Any, batch),
                        timeout=s.LLM_TIMEOUT_SECONDS,
                    )
                else:
                    cohere_type = "search_query" if is_eval else input_type
                    extra = _embed_deployment_params(primary_model, s.AWS_REGION_NAME, cohere_type)
                    extra.pop("model", None)
                    if "/" not in primary_model:
                        extra["aws_region_name"] = s.AWS_REGION_NAME
                    resp = litellm.embedding(
                        model=primary_model,
                        input=batch,
                        timeout=s.LLM_TIMEOUT_SECONDS,
                        **extra,
                    )
                served_model = getattr(resp, "model", None) or served_model
                batch_vecs, expected_dim = _extract_embed_vectors(
                    resp, model_label=primary_model, expected_dim=expected_dim
                )
                vectors.extend(batch_vecs)
            _last_served.embed_model = served_model
            emb_obs.finish_generation(
                served_model=served_model,
                output={"vectors": len(vectors), "dim": expected_dim},
                failover=False,
            )
            elapsed_s = time.perf_counter() - t0
            observability.observe_llm(
                task=f"embed_{input_type}",
                model_served=served_model,
                outcome="ok",
                failover=False,
                duration_seconds=elapsed_s,
            )
            log.info(
                "event=llm_embed input_type=%s texts=%d model=%s dim=%s failover=False duration_ms=%.1f",
                input_type,
                len(vectors),
                served_model,
                expected_dim,
                elapsed_s * 1000.0,
            )
            return vectors
        except LLMOutputError:
            observability.observe_llm(
                task=f"embed_{input_type}",
                model_served=primary_model,
                outcome="error",
                failover=False,
                duration_seconds=time.perf_counter() - t0,
            )
            raise
        except Exception as cloud_exc:
            if router is None or "embed:ollama" not in routable:
                observability.observe_llm(
                    task=f"embed_{input_type}",
                    model_served=primary_model,
                    outcome="error",
                    failover=False,
                    duration_seconds=time.perf_counter() - t0,
                )
                raise
            ollama_models = summary.get("ollama_embed_models") or []
            ollama_primary = ollama_models[0] if ollama_models else ""
            log.warning(
                "Embedding failover: cloud embedding failed for input_type=%s (%s); " "falling back to local Ollama %s",
                input_type,
                type(cloud_exc).__name__,
                ollama_primary,
            )
            try:
                ollama_inputs = _prepare_ollama_embed_inputs(texts, input_type=input_type, model_id=ollama_primary)
                ollama_vecs: list[list[float]] = []
                ollama_dim: int | None = None
                served_ollama = ollama_primary
                for i in range(0, len(ollama_inputs), _DEFAULT_EMBED_BATCH):
                    batch = ollama_inputs[i : i + _DEFAULT_EMBED_BATCH]
                    resp = router.embedding(
                        model="embed:ollama",
                        input=cast(Any, batch),
                        timeout=s.OLLAMA_TIMEOUT_SECONDS,
                    )
                    served_ollama = getattr(resp, "model", None) or served_ollama
                    batch_vecs, ollama_dim = _extract_embed_vectors(
                        resp, model_label=ollama_primary, expected_dim=ollama_dim
                    )
                    ollama_vecs.extend(batch_vecs)
                _last_served.embed_model = served_ollama
                emb_obs.finish_generation(
                    served_model=served_ollama,
                    output={"vectors": len(ollama_vecs), "dim": ollama_dim},
                    failover=True,
                )
                elapsed_s = time.perf_counter() - t0
                observability.observe_llm(
                    task=f"embed_{input_type}",
                    model_served=served_ollama,
                    outcome="ok",
                    failover=True,
                    duration_seconds=elapsed_s,
                )
                log.info(
                    "event=llm_embed input_type=%s texts=%d model=%s dim=%s failover=True duration_ms=%.1f",
                    input_type,
                    len(ollama_vecs),
                    served_ollama,
                    ollama_dim,
                    elapsed_s * 1000.0,
                )
                return ollama_vecs
            except Exception as ollama_exc:
                observability.observe_llm(
                    task=f"embed_{input_type}",
                    model_served=ollama_primary or primary_model,
                    outcome="error",
                    failover=True,
                    duration_seconds=time.perf_counter() - t0,
                )
                log.warning(
                    "Local Ollama embedding fallback %s also failed (%s: %s); surfacing original cloud error",
                    ollama_primary,
                    type(ollama_exc).__name__,
                    str(ollama_exc)[:200],
                )
                raise cloud_exc from ollama_exc
