"""Redis cache for RAG / query answers and RAG LLM prompt responses.

Redis is EPHEMERAL (no volume): losing it only costs extra LLM calls.
So every function here degrades to "cache miss" if Redis is down, and the
query still gets answered.

Two cached layers (each entry stored with an explicit TTL expiry):
  1. Query answer cache: ``rag:answer:{sha256(...)}`` -> ``{answer, citations, route}``
     Invalidated globally via the ``rag:generation`` counter whenever an invoice
     is (re)indexed or decided (``bump_generation()``).
  2. RAG LLM prompt-response cache (Spec 6.4):
     ``llm:{sha256(prompt)}`` -> cached model response string for RAG.
     Because the rendered RAG prompt embeds the exact retrieved context chunks,
     updated invoice chunks naturally produce a new SHA-256 key, while repeated
     prompts (even after unrelated invoice bumps) reuse the cached response
     until its TTL expires.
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


@lru_cache
def _client() -> redis.Redis:
    return redis.Redis.from_url(get_settings().REDIS_URL, socket_timeout=2,
                                socket_connect_timeout=2, decode_responses=True)


def get_generation() -> int:
    try:
        return int(_client().get(_GEN_KEY) or 0)
    except redis.RedisError as exc:
        log.warning("redis get_generation failed: %s", exc)
        return -1          # -1 => make_key returns a key nobody stored; effectively no cache


def bump_generation() -> None:
    try:
        _client().incr(_GEN_KEY)
    except redis.RedisError as exc:
        log.warning("redis bump_generation failed: %s", exc)


def make_key(question: str, *, invoice_id: str | None, vendor: str | None, model: str) -> str:
    norm = " ".join(question.lower().split())
    raw = json.dumps({"q": norm, "inv": invoice_id, "vendor": (vendor or "").lower(),
                      "model": model, "gen": get_generation()}, sort_keys=True)
    return _PREFIX + hashlib.sha256(raw.encode()).hexdigest()


def get(key: str) -> dict[str, Any] | None:
    try:
        raw = _client().get(key)
        return json.loads(raw) if raw else None
    except (redis.RedisError, ValueError) as exc:
        log.warning("redis get failed: %s", exc)
        return None


def put(key: str, value: dict[str, Any], ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    try:
        _client().set(key, json.dumps(value, default=str), ex=ttl_seconds)
    except redis.RedisError as exc:
        log.warning("redis set failed: %s", exc)


def make_llm_key(prompt: str) -> str:
    """Spec 6.4 key format: ``llm:{sha256(prompt)}``."""
    return _LLM_PREFIX + hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def get_llm_response(prompt: str) -> str | None:
    try:
        return _client().get(make_llm_key(prompt))
    except redis.RedisError as exc:
        log.warning("redis llm get failed: %s", exc)
        return None


def put_llm_response(prompt: str, response: str, ttl_seconds: int) -> None:
    if ttl_seconds <= 0 or not response:
        return
    try:
        _client().set(make_llm_key(prompt), response, ex=ttl_seconds)
    except redis.RedisError as exc:
        log.warning("redis llm set failed: %s", exc)


def ping() -> bool:
    try:
        return bool(_client().ping())
    except redis.RedisError:
        return False
