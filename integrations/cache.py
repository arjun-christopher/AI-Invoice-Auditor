"""Redis cache for RAG / query answers, translation results, and LLM responses.

Redis is EPHEMERAL (no volume): losing it only costs extra LLM calls.
So every function here degrades to "cache miss" if Redis is down, and the
query or translation still completes.

Cached layers (each entry stored with an explicit TTL expiry):
  1. Query answer cache: ``rag:answer:{sha256(...)}`` -> ``{answer, citations, route}``
     Invalidated globally via the ``rag:generation`` counter whenever an invoice
     is (re)indexed or decided (``bump_generation()``).
  2. LLM prompt-response & translation cache (Spec 3.3 & 6.4):
     ``llm:{sha256(prompt)}`` -> cached model response string for RAG or JSON
     payload for repeated multilingual invoice translations.
  3. Guardrail verdict cache: ``guardrail:{ver}:{stage}:{sha256}``.
"""
from __future__ import annotations

import hashlib
import json
import logging
from functools import lru_cache
from typing import Any

import redis

from config.config import get_settings

log = logging.getLogger(__name__)

_GEN_KEY = "rag:generation"
_PREFIX = "rag:answer:"
_LLM_PREFIX = "llm:"
_GUARDRAIL_PREFIX = "guardrail:"


@lru_cache
def _client() -> redis.Redis:
    """Return a cached Redis client configured with short socket timeouts."""
    return redis.Redis.from_url(get_settings().REDIS_URL, socket_timeout=2,
                                socket_connect_timeout=2, decode_responses=True)


def get_generation() -> int:
    """Read the global RAG cache generation counter, returning -1 if Redis fails."""
    try:
        return int(_client().get(_GEN_KEY) or 0)
    except redis.RedisError as exc:
        log.warning("redis get_generation failed: %s", exc)
        return -1          # -1 => make_key returns a key nobody stored; effectively no cache


def bump_generation() -> None:
    """Increment the global RAG generation counter to invalidate cached query answers."""
    try:
        new_gen = _client().incr(_GEN_KEY)
        log.info("event=cache_generation_bumped key=%s generation=%s", _GEN_KEY, new_gen)
    except redis.RedisError as exc:
        log.warning("redis bump_generation failed: %s", exc)


def make_key(question: str, *, invoice_id: str | None, vendor: str | None, model: str) -> str:
    """Build a generation-scoped SHA-256 cache key for a normalized RAG query."""
    norm = " ".join(question.lower().split())
    raw = json.dumps({"q": norm, "inv": invoice_id, "vendor": (vendor or "").lower(),
                      "model": model, "gen": get_generation()}, sort_keys=True)
    return _PREFIX + hashlib.sha256(raw.encode()).hexdigest()


def get(key: str) -> dict[str, Any] | None:
    """Fetch and JSON-decode a cached dictionary by key, returning None on miss or error."""
    try:
        raw = _client().get(key)
        hit = raw is not None
        log.info("event=%s namespace=query key=%s", "cache_hit" if hit else "cache_miss", key[-12:])
        return json.loads(raw) if raw else None
    except (redis.RedisError, ValueError) as exc:
        log.warning("redis get failed: %s", exc)
        return None


def put(key: str, value: dict[str, Any], ttl_seconds: int) -> None:
    """JSON-serialize and store a dictionary under key with an explicit TTL in seconds."""
    if ttl_seconds <= 0:
        return
    try:
        payload = json.dumps(value, default=str)
        _client().set(key, payload, ex=ttl_seconds)
        log.info("event=cache_set namespace=query key=%s ttl_s=%d bytes=%d", key[-12:], ttl_seconds, len(payload))
    except redis.RedisError as exc:
        log.warning("redis set failed: %s", exc)


def make_llm_key(prompt: str) -> str:
    """Spec 6.4 key format: ``llm:{sha256(prompt)}``."""
    return _LLM_PREFIX + hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def get_llm_response(prompt: str) -> str | None:
    """Return the cached raw LLM response string for prompt, or None on miss/error."""
    key = make_llm_key(prompt)
    try:
        val = _client().get(key)
        log.info("event=%s namespace=llm key=%s", "cache_hit" if val else "cache_miss", key[-12:])
        return val
    except redis.RedisError as exc:
        log.warning("redis llm get failed: %s", exc)
        return None


def put_llm_response(prompt: str, response: str, ttl_seconds: int) -> None:
    """Cache a non-empty LLM response string keyed by prompt hash for ttl_seconds."""
    if ttl_seconds <= 0 or not response:
        return
    key = make_llm_key(prompt)
    try:
        _client().set(key, response, ex=ttl_seconds)
        log.info("event=cache_set namespace=llm key=%s ttl_s=%d bytes=%d", key[-12:], ttl_seconds, len(response))
    except redis.RedisError as exc:
        log.warning("redis llm set failed: %s", exc)


def make_translation_key(text: str, *, source_language: str, model: str) -> str:
    """Spec 3.3 & 6.4 translation cache key under ``llm:{sha256(...)}``."""
    payload = f"translation\x00{source_language.strip().lower()}\x00{model.strip()}\x00{text}"
    return make_llm_key(payload)


def get_translation(text: str, *, source_language: str, model: str) -> dict[str, Any] | None:
    """Retrieve a cached translation payload if present and containing non-empty text."""
    key = make_translation_key(text, source_language=source_language, model=model)
    try:
        raw = _client().get(key)
        if not raw:
            log.info("event=cache_miss namespace=translation lang=%s key=%s", source_language, key[-12:])
            return None
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("text"), str) and parsed["text"].strip():
            log.info("event=cache_hit namespace=translation lang=%s key=%s", source_language, key[-12:])
            return parsed
        return None
    except (redis.RedisError, ValueError) as exc:
        log.warning("redis translation get failed: %s", exc)
        return None


def put_translation(
    text: str,
    *,
    source_language: str,
    model: str,
    result: dict[str, Any],
    ttl_seconds: int,
) -> None:
    """Store a translation result dictionary in Redis under its text/language/model key."""
    if ttl_seconds <= 0 or not result:
        return
    key = make_translation_key(text, source_language=source_language, model=model)
    try:
        payload = json.dumps(result, default=str)
        _client().set(key, payload, ex=ttl_seconds)
        log.info(
            "event=cache_set namespace=translation lang=%s key=%s ttl_s=%d bytes=%d",
            source_language, key[-12:], ttl_seconds, len(payload),
        )
    except redis.RedisError as exc:
        log.warning("redis translation set failed: %s", exc)


def make_guardrail_key(policy_version: str, stage: str, text: str) -> str:
    """Ephemeral Redis key for guardrail verdicts: ``guardrail:{ver}:{stage}:{sha256}``."""
    digest = hashlib.sha256(f"{stage}\x00{text}".encode("utf-8", errors="replace")).hexdigest()
    return f"{_GUARDRAIL_PREFIX}{policy_version}:{stage}:{digest}"


def get_guardrail_verdict(key: str) -> dict[str, Any] | None:
    """Load a cached guardrail verdict dictionary by key, returning None on miss or error."""
    try:
        raw = _client().get(key)
        return json.loads(raw) if raw else None
    except (redis.RedisError, ValueError) as exc:
        log.debug("redis guardrail get failed: %s", exc)
        return None


def put_guardrail_verdict(key: str, value: dict[str, Any], ttl_seconds: int) -> None:
    """Persist a serialized guardrail verdict dictionary in Redis for ttl_seconds."""
    if ttl_seconds <= 0:
        return
    try:
        _client().set(key, json.dumps(value, default=str), ex=ttl_seconds)
    except redis.RedisError as exc:
        log.debug("redis guardrail set failed: %s", exc)


def ping() -> bool:
    """Check Redis connectivity via PING and return False on any client error."""
    try:
        return bool(_client().ping())
    except redis.RedisError:
        return False
