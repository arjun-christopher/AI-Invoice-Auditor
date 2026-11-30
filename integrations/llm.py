"""Thin LiteLLM gateway to AWS Bedrock with config-driven task routing & failover.

Everyone calls the LLM through here, so model selection, latency-aware routing,
cooldowns, automatic cross-model fallbacks, retries, timeouts, and JSON parsing
behave consistently in every agent. Credentials: LiteLLM reads AWS_* from the
environment; nothing is passed or logged here.

Zero-code extensibility:
  * Add new chat models simply by listing their model IDs (comma-separated,
    with or without the ``bedrock/`` prefix, or any ``provider/model`` ID) in
    ``.env`` under ``LLM_REASONING_MODEL``, ``LLM_TRANSLATION_MODEL``,
    ``LLM_RAG_MODEL``, ``LLM_FAST_MODEL``, or ``LLM_CHAT_FALLBACKS``.
  * Add new eval embedding models by listing them (comma-separated) in
    ``EMBEDDING_EVAL_MODEL``; switch the Qdrant vector-store embedding model
    via ``EMBEDDING_MODEL`` + ``EMBEDDING_DIM``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from typing import Any

import litellm

from config.config import Settings, get_settings

log = logging.getLogger(__name__)

# compose passes AWS_SESSION_TOKEN="" when it is not set; an EMPTY token makes
# LiteLLM sign requests with an empty session token (auth error). Remove it.
for _var in ("AWS_SESSION_TOKEN", "AWS_PROFILE_NAME", "AWS_ROLE_NAME"):
    if os.environ.get(_var) == "":
        os.environ.pop(_var)

litellm.drop_params = True          # ignore params a given Bedrock model does not support
litellm.suppress_debug_info = True

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)
_COHERE_EMBED_BATCH = 96            # Cohere embed limit per request
_TITAN_EMBED_BATCH = 16             # Titan invokes per item; keep batches bounded under timeout
_DEFAULT_EMBED_BATCH = 32           # safe default batch size for future embed providers
_EMBED_BATCH = _COHERE_EMBED_BATCH  # backwards-compatible alias

_TASK_ALIASES = frozenset({"reasoning", "translation", "rag", "fast", "auto"})

_router_lock = threading.Lock()
_router_state: tuple[tuple[Any, ...] | None, litellm.Router | None, set[str], dict[str, str], dict[str, Any]] = (
    None, None, set(), {}, {}
)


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


def _chat_deployment_params(model_id: str, region: str) -> dict[str, Any]:
    params: dict[str, Any] = {"model": model_id}
    if model_id.startswith("bedrock/"):
        params["aws_region_name"] = region
    return params


def _embed_deployment_params(model_id: str, region: str, cohere_input_type: str | None) -> dict[str, Any]:
    params: dict[str, Any] = {"model": model_id}
    if model_id.startswith("bedrock/"):
        params["aws_region_name"] = region
    if cohere_input_type and "cohere" in model_id.lower():
        params["input_type"] = cohere_input_type
    return params


def _embed_batch_size(model_id: str) -> int:
    low = model_id.lower()
    if "cohere" in low:
        return _COHERE_EMBED_BATCH
    if "titan" in low:
        return _TITAN_EMBED_BATCH
    return _DEFAULT_EMBED_BATCH


def _router_cache_key(s: Settings) -> tuple[Any, ...]:
    return (
        s.AWS_REGION_NAME,
        s.LLM_REASONING_MODEL,
        s.LLM_TRANSLATION_MODEL,
        s.LLM_RAG_MODEL,
        s.LLM_FAST_MODEL,
        s.LLM_CHAT_FALLBACKS,
        s.EMBEDDING_MODEL,
        s.EMBEDDING_EVAL_MODEL,
        s.LLM_TIMEOUT_SECONDS,
        s.LLM_MAX_RETRIES,
        s.LLM_ROUTING_STRATEGY,
        s.LLM_ALLOWED_FAILS,
        s.LLM_COOLDOWN_SECONDS,
    )


def _first_routable(models: list[str], routable: set[str]) -> str | None:
    return next((m for m in models if m in routable), None)


def _build_router(s: Settings) -> tuple[litellm.Router | None, set[str], dict[str, str], dict[str, Any]]:
    reasoning_list = _parse_model_list(s.LLM_REASONING_MODEL)
    translation_list = _parse_model_list(s.LLM_TRANSLATION_MODEL)
    rag_list = _parse_model_list(s.LLM_RAG_MODEL)
    fast_list = _parse_model_list(s.LLM_FAST_MODEL)
    extra_chat = _parse_model_list(s.LLM_CHAT_FALLBACKS)
    embed_primary_list = _parse_model_list(s.EMBEDDING_MODEL)
    embed_primary = embed_primary_list[0] if embed_primary_list else ""
    embed_eval_list = [m for m in _parse_model_list(s.EMBEDDING_EVAL_MODEL) if _is_routable(m)]

    chat_models = _unique([
        m for m in [*reasoning_list, *translation_list, *rag_list, *fast_list, *extra_chat]
        if _is_routable(m)
    ])

    model_list: list[dict[str, Any]] = []
    routable_targets: set[str] = set()
    task_aliases: dict[str, str] = {}
    router_aliases: dict[str, str] = {}
    chat_fallbacks: list[dict[str, list[str]]] = []
    embed_fallbacks: list[dict[str, list[str]]] = []

    # 1 shared deployment per physical chat model -> cooldowns & EWMA latency
    # measurements are shared across all tasks using that model.
    for m in chat_models:
        model_list.append({
            "model_name": m,
            "litellm_params": _chat_deployment_params(m, s.AWS_REGION_NAME),
        })
        routable_targets.add(m)

    def _chain(primary: str, preferred: list[str]) -> list[str]:
        return [m for m in _unique([*preferred, *chat_models]) if m != primary and m in routable_targets]

    # Resolve task aliases before calling Router so LiteLLM tracks the physical
    # model in its visited fallback set and never retries a failed primary twice.
    reasoning_primary = _first_routable(reasoning_list, routable_targets)
    translation_primary = _first_routable(translation_list, routable_targets)
    rag_primary = _first_routable(rag_list, routable_targets)
    fast_primary = _first_routable(fast_list, routable_targets)
    auto_primary = fast_primary or (chat_models[0] if chat_models else None)

    for alias, primary in (
        ("reasoning", reasoning_primary),
        ("translation", translation_primary),
        ("rag", rag_primary),
        ("fast", fast_primary),
        ("auto", auto_primary),
    ):
        if primary:
            task_aliases[alias] = primary

    # Physical-model fallback chains: each tier's own comma-separated backups
    # come first, then complementary tiers, then any extra models in LLM_CHAT_FALLBACKS.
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
        fb = _chain(m, preferred)
        if fb:
            chat_fallbacks.append({m: fb})
            fallback_map[m] = fb

    # Embedding deployments
    if _is_routable(embed_primary):
        model_list.append({
            "model_name": "embed:search_document",
            "litellm_params": _embed_deployment_params(embed_primary, s.AWS_REGION_NAME, "search_document"),
        })
        model_list.append({
            "model_name": "embed:search_query",
            "litellm_params": _embed_deployment_params(embed_primary, s.AWS_REGION_NAME, "search_query"),
        })
        routable_targets.update({"embed:search_document", "embed:search_query"})

    eval_chain_models: list[str] = []
    if embed_eval_list:
        model_list.append({
            "model_name": "embed:eval",
            "litellm_params": _embed_deployment_params(embed_eval_list[0], s.AWS_REGION_NAME, "search_query"),
        })
        routable_targets.add("embed:eval")
        eval_chain_models.append(embed_eval_list[0])
        eval_fb_groups: list[str] = []
        for idx, extra_eval in enumerate(embed_eval_list[1:], start=1):
            grp = f"embed:eval:{idx}"
            model_list.append({
                "model_name": grp,
                "litellm_params": _embed_deployment_params(extra_eval, s.AWS_REGION_NAME, "search_query"),
            })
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

    if not model_list:
        return None, set(), {}, {}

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
        "task_aliases": task_aliases,
        "chat_fallbacks": fallback_map,
        "embed_vector_store": embed_primary if _is_routable(embed_primary) else None,
        "embed_eval_chain": eval_chain_models,
    }
    log.debug(
        "LiteLLM Router initialized: chat=%s embed=%s eval=%s strategy=%s cooldown=%.0fs",
        chat_models, embed_primary, eval_chain_models, s.LLM_ROUTING_STRATEGY, s.LLM_COOLDOWN_SECONDS,
    )
    return router, routable_targets, task_aliases, summary


def _get_router(s: Settings) -> tuple[litellm.Router | None, set[str], dict[str, str], dict[str, Any]]:
    global _router_state
    key = _router_cache_key(s)
    with _router_lock:
        cached_key, cached_router, cached_targets, cached_aliases, cached_summary = _router_state
        if cached_key == key:
            return cached_router, cached_targets, cached_aliases, cached_summary
        router, targets, aliases, summary = _build_router(s)
        _router_state = (key, router, targets, aliases, summary)
        return router, targets, aliases, summary


def get_router() -> litellm.Router | None:
    """Return the active LiteLLM Router (None when only non-provider test models are configured)."""
    router, _, _, _ = _get_router(get_settings())
    return router


def routing_summary() -> dict[str, Any]:
    """Return a snapshot of the active config-driven routing table."""
    _, _, _, summary = _get_router(get_settings())
    return dict(summary)


def reset_router() -> None:
    """Clear the cached LiteLLM Router (e.g. after runtime config changes or in tests)."""
    global _router_state
    with _router_lock:
        _router_state = (None, None, set(), {}, {})


def complete(prompt: str, *, model: str, system: str | None = None,
             temperature: float = 0.0, max_tokens: int | None = 2048) -> str:
    s = get_settings()
    candidates = _parse_model_list(model)
    raw_target = candidates[0] if candidates else model.strip()
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    router, routable, task_aliases, _ = _get_router(s)
    target = task_aliases.get(raw_target, raw_target)
    if router is not None and target in routable:
        resp = router.completion(
            model=target,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=s.LLM_TIMEOUT_SECONDS,
        )
    else:
        extra = {"aws_region_name": s.AWS_REGION_NAME} if target.startswith("bedrock/") or "/" not in target else {}
        resp = litellm.completion(
            model=target,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=s.LLM_TIMEOUT_SECONDS,
            num_retries=s.LLM_MAX_RETRIES,
            **extra,
        )
    served = getattr(resp, "model", None)
    if served and served != target and not target.endswith(served):
        log.warning("LLM failover: requested=%s served=%s", target, served)
    content = resp.choices[0].message.content
    if not content:
        raise LLMOutputError(f"empty completion from {served or target}")
    return content


def parse_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating ``` fences and
    leading/trailing prose. Raises LLMOutputError."""
    cleaned = _FENCE.sub("", text.strip()).strip()
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise LLMOutputError(f"no JSON object in model output: {text[:300]!r}") from None
        try:
            obj = json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError as exc:
            raise LLMOutputError(f"invalid JSON in model output: {exc}") from exc
    if not isinstance(obj, dict):
        raise LLMOutputError("model output JSON is not an object")
    return obj


def complete_json(prompt: str, *, model: str, system: str | None = None,
                  max_tokens: int | None = 4096) -> dict[str, Any]:
    return parse_json_object(complete(prompt, model=model, system=system, max_tokens=max_tokens))


def embed(texts: list[str], *, input_type: str) -> list[list[float]]:
    """Embed texts in batches.

    input_type:
      * "search_document" — Qdrant indexing (strictly uses EMBEDDING_MODEL & EMBEDDING_DIM)
      * "search_query"    — Qdrant retrieval (strictly uses EMBEDDING_MODEL & EMBEDDING_DIM)
      * "eval"            — Ephemeral similarity (e.g. RAGAS AnswerRelevancy); routes through
                            EMBEDDING_EVAL_MODEL (single or comma-separated list) with automatic
                            failover to EMBEDDING_MODEL.
    """
    if not texts:
        return []
    s = get_settings()
    is_eval = input_type == "eval"
    raw_list = _parse_model_list((s.EMBEDDING_EVAL_MODEL or s.EMBEDDING_MODEL) if is_eval else s.EMBEDDING_MODEL)
    primary_model = raw_list[0] if raw_list else ""
    batch_size = _embed_batch_size(primary_model)
    group = f"embed:{input_type}" if input_type in ("search_document", "search_query", "eval") else "embed:search_query"

    router, routable, _, _ = _get_router(s)
    use_router = router is not None and group in routable

    vectors: list[list[float]] = []
    expected_dim: int | None = None if is_eval else s.EMBEDDING_DIM
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        if use_router:
            resp = router.embedding(
                model=group,
                input=batch,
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
        for item in resp.data:
            vec = item["embedding"] if isinstance(item, dict) else item.embedding
            if not vec:
                raise LLMOutputError(f"empty embedding from {primary_model}")
            if expected_dim is None:
                expected_dim = len(vec)
            elif len(vec) != expected_dim:
                raise LLMOutputError(
                    f"embedding dim {len(vec)} != EMBEDDING_DIM {expected_dim}; fix .env"
                )
            vectors.append(vec)
    return vectors
