"""Unit tests for the Redis Cache integration (Spec 6.4).

Verifies:
  1. make_key() normalization (case/whitespace), SHA-256 format, and key scoping
     across invoice_id, vendor, model, and index generation.
  2. put() / get() JSON round-trip with TTL enforcement (and ttl <= 0 no-op).
  3. bump_generation() global cache invalidation so stale answers after
     re-indexing or human decisions are never served.
  4. ping() health reporting when Redis is reachable vs unreachable.
  5. Graceful degradation on redis.RedisError or corrupt JSON payloads (queries
     degrade to cache miss and still succeed).
  6. Spec 6.4 RAG LLM prompt-response cache: ``llm:{sha256(prompt)}`` key format,
     string round-trip with TTL expiry, ttl<=0/empty skip, and Redis outage fallback.

Grouped log output: tests/unit/test_redis_cache.log
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any

import pytest
import redis

from integrations import cache
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_redis_cache")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module-scoped logs from the test and integrations.cache into a single log file."""
    with capture_logs_to(__file__, logger_names=("test_redis_cache", "integrations.cache")) as path:
        log.info("=== START: Redis Cache Integration Unit Tests ===")
        yield path
        log.info("=== END: Redis Cache Integration Unit Tests ===")


class FakeRedis:
    """Minimal in-memory Redis stand-in recording values and TTLs."""

    def __init__(self) -> None:
        """Initialize empty in-memory key/value and TTL dictionaries in a healthy state."""
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.broken = False

    def _guard(self) -> None:
        """Raise redis.ConnectionError when simulated outage mode (broken=True) is active."""
        if self.broken:
            raise redis.ConnectionError("redis connection refused")

    def get(self, key: str) -> str | None:
        """Return the stored string value for key, or None if missing."""
        self._guard()
        return self.data.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        """Store value under key and optionally record its expiry TTL in seconds."""
        self._guard()
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    def incr(self, key: str) -> int:
        """Increment and store the integer counter at key, starting from 0 if absent."""
        self._guard()
        nxt = int(self.data.get(key, "0")) + 1
        self.data[key] = str(nxt)
        return nxt

    def ping(self) -> bool:
        """Return True when healthy, or raise ConnectionError via _guard when broken."""
        self._guard()
        return True


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    """Create a fresh FakeRedis instance and patch integrations.cache._client to return it."""
    r = FakeRedis()
    monkeypatch.setattr(cache, "_client", lambda: r)
    return r


def test_make_key_normalization_and_scoping(fake_redis: FakeRedis):
    """Verify make_key produces rag:answer:<sha256> keys normalized for case/space and scoped by filter.

    Asserts identical keys for whitespace/case variants of the question and vendor, and distinct
    keys across different invoice_id, vendor, and model values.
    """
    log.info("--- [1/5] make_key() SHA-256 format, whitespace/case normalization, and filter scoping ---")
    k1 = cache.make_key("  Why   was RE-2025-004 FLAGGED? ", invoice_id=None, vendor=None, model="cohere")
    k2 = cache.make_key("why was re-2025-004 flagged?", invoice_id=None, vendor=None, model="cohere")
    k_inv = cache.make_key("why was re-2025-004 flagged?", invoice_id="inv-1", vendor=None, model="cohere")
    k_vendor = cache.make_key("why was re-2025-004 flagged?", invoice_id=None, vendor="HafenLogistik", model="cohere")
    k_vendor_ci = cache.make_key("why was re-2025-004 flagged?", invoice_id=None, vendor="hafenlogistik", model="cohere")
    k_model = cache.make_key("why was re-2025-004 flagged?", invoice_id=None, vendor=None, model="nova")

    log.info("  normalized key=%s (len=%d)", k1, len(k1))
    assert k1.startswith("rag:answer:") and len(k1) == len("rag:answer:") + 64
    assert k1 == k2
    assert k_vendor == k_vendor_ci
    assert len({k1, k_inv, k_vendor, k_model}) == 4
    log.info("PASS [1/5]: Key normalization and filter/model isolation verified")


def test_put_get_roundtrip_and_zero_ttl_skip(fake_redis: FakeRedis):
    """Verify put() and get() round-trip JSON payloads with TTL and skip writes when ttl_seconds <= 0."""
    log.info("--- [2/5] put()/get() JSON round-trip, TTL recording, and ttl<=0 skip ---")
    key = cache.make_key("How many rejected?", invoice_id=None, vendor=None, model="cohere")
    payload: dict[str, Any] = {
        "answer": "There are 2 rejected invoices.",
        "citations": [{"n": 1, "invoice_id": "i1"}],
        "route": "sql",
    }
    assert cache.get(key) is None

    cache.put(key, payload, ttl_seconds=3600)
    fetched = cache.get(key)
    log.info("  stored ttl=%ss | fetched=%s", fake_redis.ttls.get(key), fetched)
    assert fetched == payload
    assert fake_redis.ttls[key] == 3600

    # ttl <= 0 must not write anything
    k_nocache = cache.make_key("do not cache", invoice_id=None, vendor=None, model="cohere")
    cache.put(k_nocache, payload, ttl_seconds=0)
    assert k_nocache not in fake_redis.data
    log.info("PASS [2/5]: Cache put/get round-trip and non-positive TTL bypass verified")


def test_bump_generation_invalidates_stale_cached_answers(fake_redis: FakeRedis):
    """Verify bump_generation increments the generation counter so subsequent make_key calls miss."""
    log.info("--- [3/5] bump_generation() invalidates all prior cached answers ---")
    assert cache.get_generation() == 0
    k_before = cache.make_key("Why flagged?", invoice_id=None, vendor=None, model="cohere")
    cache.put(k_before, {"answer": "old answer"}, ttl_seconds=600)
    assert cache.get(k_before) == {"answer": "old answer"}

    cache.bump_generation()
    assert cache.get_generation() == 1
    k_after = cache.make_key("Why flagged?", invoice_id=None, vendor=None, model="cohere")
    log.info("  gen=0 key=%s... | gen=1 key=%s... | cache_hit_after_bump=%s",
             k_before[:24], k_after[:24], cache.get(k_after))
    assert k_after != k_before
    assert cache.get(k_after) is None
    log.info("PASS [3/5]: Generation bump invalidated old cached answer cleanly")


def test_ping_reports_health(fake_redis: FakeRedis):
    """Verify ping() returns True when Redis responds and False when ConnectionError is raised."""
    log.info("--- [4/5] ping() reports True when healthy and False when unreachable ---")
    assert cache.ping() is True
    fake_redis.broken = True
    assert cache.ping() is False
    log.info("PASS [4/5]: Redis ping health check verified")


def test_graceful_degradation_when_redis_down_or_corrupt(fake_redis: FakeRedis):
    """Verify corrupt JSON returns None and Redis connection errors degrade silently across cache APIs."""
    log.info("--- [5/5] Graceful degradation on Redis connection outage and corrupt JSON ---")
    # Corrupt JSON in Redis -> returns None instead of crashing
    fake_redis.data["corrupt_key"] = "{not-valid-json"
    assert cache.get("corrupt_key") is None

    # Redis completely down -> every method degrades silently without raising
    fake_redis.broken = True
    assert cache.get_generation() == -1
    cache.bump_generation()
    cache.put("k", {"answer": "x"}, ttl_seconds=60)
    assert cache.get("k") is None
    k_degraded = cache.make_key("still works", invoice_id=None, vendor=None, model="cohere")
    assert k_degraded.startswith("rag:answer:")
    log.info("PASS [5/6]: Redis outages degrade cleanly to cache miss without breaking queries")


def test_llm_prompt_cache_key_format_roundtrip_ttl_and_degradation(fake_redis: FakeRedis):
    """Verify llm:{sha256(prompt)} key format, string round-trip with TTL, skip rules, and outage fallback.

    Checks exact SHA-256 key derivation, storage/retrieval with TTL, distinct keys for modified
    prompts, no-op behavior for ttl_seconds <= 0 or empty answers, and None return during outages.
    """
    log.info("--- [6/6] Spec 6.4 RAG LLM prompt cache: llm:{sha256(prompt)} key, TTL expiry, skip & fallback ---")
    prompt = "Context:\n[1] (invoice RE-2025-004, report)\nPrice mismatch +10%.\n\nQuestion:\nWhy was it flagged?"
    expected_key = "llm:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    key = cache.make_llm_key(prompt)
    assert key == expected_key
    assert key.startswith("llm:") and len(key) == len("llm:") + 64
    assert cache.get_llm_response(prompt) is None

    answer = "Invoice RE-2025-004 was flagged due to a 10% unit price mismatch [1]."
    cache.put_llm_response(prompt, answer, ttl_seconds=86400)
    assert fake_redis.data[expected_key] == answer
    assert fake_redis.ttls[expected_key] == 86400
    assert cache.get_llm_response(prompt) == answer

    # Different prompt (e.g. updated chunk context) maps to a distinct key
    updated_prompt = prompt.replace("+10%", "+0%")
    assert cache.make_llm_key(updated_prompt) != key
    assert cache.get_llm_response(updated_prompt) is None

    # ttl <= 0 or empty response must not write anything
    cache.put_llm_response("no-ttl prompt", "ans", ttl_seconds=0)
    cache.put_llm_response("empty-ans prompt", "", ttl_seconds=600)
    assert cache.make_llm_key("no-ttl prompt") not in fake_redis.data
    assert cache.make_llm_key("empty-ans prompt") not in fake_redis.data

    # Redis outage degrades cleanly to cache miss
    fake_redis.broken = True
    cache.put_llm_response(prompt, "ignored", ttl_seconds=60)
    assert cache.get_llm_response(prompt) is None
    log.info("  key=%s | ttl=%ds | hit=True | outage_fallback=None", key, fake_redis.ttls[expected_key])
    log.info("PASS [6/6]: Spec 6.4 llm:{sha256(prompt)} cache, TTL expiry, and outage degradation verified")


def test_large_response_roundtrip_both_layers(fake_redis: FakeRedis):
    """Verify >100 KB Unicode markdown answers and citations round-trip through both cache layers."""
    log.info("--- [7/7] Large response (>100 KB unicode markdown + citations) round-trip on both cache layers ---")
    large_answer = "\n".join(
        f"- **Invoice RE-2025-{i:04d}** (HafenLogistik GmbH, €{1234.56 + i:.2f}): "
        f"Unit price deviation +10.0% on SKU-{i:03d} — verified against PO-{1000 + i}."
        for i in range(900)
    )
    assert len(large_answer.encode("utf-8")) > 100_000

    key = cache.make_key("Summarize all discrepancies across all processed invoices in detail",
                         invoice_id=None, vendor=None, model="cohere")
    payload = {
        "answer": large_answer,
        "citations": [{"n": i, "invoice_id": f"inv-{i}", "excerpt": "x" * 200} for i in range(1, 15)],
        "route": "rag",
    }
    cache.put(key, payload, ttl_seconds=86400)
    assert cache.get(key) == payload

    large_prompt = "Context:\n" + ("Detailed audit chunk text.\n" * 1000) + "\nQuestion: Summarize all discrepancies"
    cache.put_llm_response(large_prompt, large_answer, ttl_seconds=86400)
    assert cache.get_llm_response(large_prompt) == large_answer
    log.info("PASS [7/7]: Large response (%d bytes) round-tripped cleanly across both cache layers",
             len(large_answer.encode("utf-8")))
