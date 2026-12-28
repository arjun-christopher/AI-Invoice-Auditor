"""Live integration tests against the running Redis 7 container (Spec 6.4).

Verifies:
  1. Live connectivity via integrations/cache.py ping().
  2. Ephemeral cache configuration (no RDB save, no AOF appendonly, maxmemory-policy=allkeys-lru).
  3. put()/get() round-trip with real TTL inspection in Redis.
  4. Real TTL expiration (key disappears automatically after TTL elapses).
  5. bump_generation() global invalidation (and clean restoration of test keys).
  6. Spec 6.4 RAG LLM prompt cache (`llm:{sha256(prompt)}`) round-trip & real TTL expiry.

Grouped log output: tests/integration/test_redis_live.log
"""
from __future__ import annotations

import logging
import time
import uuid

import pytest
import redis

from config.config import get_settings
from integrations import cache
from tests.integration._live_env import port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_redis_live")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture live Redis test and cache module logs into a grouped log file."""
    with capture_logs_to(__file__, logger_names=("test_redis_live", "integrations.cache")) as path:
        log.info("=== START: Live Redis 7 Integration Tests ===")
        yield path
        log.info("=== END: Live Redis 7 Integration Tests ===")


@pytest.fixture
def live_redis(monkeypatch: pytest.MonkeyPatch):
    """Connect integrations.cache to live Redis on port 6379 and clean up created keys."""
    if not port_open("127.0.0.1", 6379):
        pytest.skip("Redis container is not listening on 127.0.0.1:6379")
    s = get_settings()
    monkeypatch.setattr(s, "REDIS_URL", "redis://127.0.0.1:6379/0")
    cache._client.cache_clear()
    client = cache._client()
    try:
        assert client.ping()
    except redis.RedisError as exc:
        pytest.skip(f"Redis unreachable: {exc}")
    created_keys: list[str] = []
    yield client, created_keys
    if created_keys:
        client.delete(*created_keys)
    cache._client.cache_clear()


def test_redis_ping_and_ephemeral_configuration(live_redis):
    """Verify Redis responds to ping and disables RDB/AOF with allkeys-lru eviction."""
    log.info("--- [1/4] Redis ping() and ephemeral cache config (no RDB, no AOF, allkeys-lru) ---")
    client, _ = live_redis
    assert cache.ping() is True
    cfg_save = client.config_get("save").get("save", "")
    cfg_aof = client.config_get("appendonly").get("appendonly", "")
    cfg_policy = client.config_get("maxmemory-policy").get("maxmemory-policy", "")
    log.info("  CONFIG: save=%r | appendonly=%r | maxmemory-policy=%r", cfg_save, cfg_aof, cfg_policy)
    assert cfg_save == ""
    assert cfg_aof == "no"
    assert cfg_policy == "allkeys-lru"
    log.info("PASS [1/4]: Live Redis is reachable and configured as pure ephemeral LRU cache")


def test_redis_put_get_and_ttl(live_redis):
    """Verify cache.put() and cache.get() round-trip a JSON payload with active TTL."""
    log.info("--- [2/4] Live cache put()/get() round-trip and real Redis TTL ---")
    client, created = live_redis
    tag = uuid.uuid4().hex
    key = cache.make_key(f"live test question {tag}", invoice_id=None, vendor=None, model="cohere")
    created.append(key)

    payload = {"answer": "Invoice RE-2025-004 approved.", "citations": [{"n": 1}], "route": "rag"}
    cache.put(key, payload, ttl_seconds=60)
    ttl = client.ttl(key)
    got = cache.get(key)
    log.info("  key=%s... | ttl=%ds | hit=%s", key[:28], ttl, got == payload)
    assert got == payload
    assert 0 < ttl <= 60
    log.info("PASS [2/4]: Live Redis put/get and TTL verified")


def test_redis_real_ttl_expiration(live_redis):
    """Verify a cached entry with a 1s TTL expires automatically in Redis."""
    log.info("--- [3/4] Live Redis key expires automatically after 1s TTL ---")
    _, created = live_redis
    tag = uuid.uuid4().hex
    key = cache.make_key(f"expiring question {tag}", invoice_id=None, vendor=None, model="cohere")
    created.append(key)

    cache.put(key, {"answer": "short lived"}, ttl_seconds=1)
    assert cache.get(key) == {"answer": "short lived"}
    time.sleep(1.2)
    after = cache.get(key)
    log.info("  after 1.2s wait -> cache.get()=%r", after)
    assert after is None
    log.info("PASS [3/4]: Real Redis TTL expiry verified")


def test_redis_generation_invalidation_live(live_redis):
    """Verify bump_generation() shifts cache keys to invalidate prior answers immediately."""
    log.info("--- [4/4] Live bump_generation() invalidates old cached answers immediately ---")
    client, created = live_redis
    tag = uuid.uuid4().hex
    gen_before = cache.get_generation()
    k1 = cache.make_key(f"gen question {tag}", invoice_id=None, vendor=None, model="cohere")
    created.append(k1)
    cache.put(k1, {"answer": "pre-reindex answer"}, ttl_seconds=60)
    assert cache.get(k1) == {"answer": "pre-reindex answer"}

    cache.bump_generation()
    gen_after = cache.get_generation()
    k2 = cache.make_key(f"gen question {tag}", invoice_id=None, vendor=None, model="cohere")
    log.info("  gen: %d -> %d | k1!=k2: %s | k2_hit: %s", gen_before, gen_after, k1 != k2, cache.get(k2))
    assert gen_after == gen_before + 1
    assert k2 != k1
    assert cache.get(k2) is None
    # Restore generation counter cleanly
    client.set("rag:generation", str(gen_before))
    log.info("PASS [4/5]: Live Redis generation invalidation verified")


def test_redis_llm_prompt_cache_and_real_ttl_expiry(live_redis):
    """Verify llm:{sha256(prompt)} cache key format, storage round-trip, and 1s TTL expiry."""
    log.info("--- [5/5] Spec 6.4 llm:{sha256(prompt)} RAG response cache with real Redis TTL expiry ---")
    client, created = live_redis
    tag = uuid.uuid4().hex
    prompt = f"Context:\n[1] (invoice RE-2025-004, report)\nLive test {tag}\n\nQuestion:\nWhy flagged?"
    key = cache.make_llm_key(prompt)
    created.append(key)

    assert key.startswith("llm:") and len(key) == len("llm:") + 64
    assert cache.get_llm_response(prompt) is None

    cache.put_llm_response(prompt, "Flagged for price mismatch [1].", ttl_seconds=1)
    ttl = client.ttl(key)
    got = cache.get_llm_response(prompt)
    assert got == "Flagged for price mismatch [1]."
    assert 0 < ttl <= 1

    time.sleep(1.2)
    after = cache.get_llm_response(prompt)
    log.info("  key=%s... | initial_ttl=%ds | after_expiry=%r", key[:24], ttl, after)
    assert after is None
    log.info("PASS [5/5]: Live Spec 6.4 llm:{sha256(prompt)} cache and TTL expiration verified")


def test_redis_large_response_roundtrip_live(live_redis):
    """Verify both answer and LLM prompt cache layers store and retrieve >100 KB payloads."""
    log.info("--- [6/6] Live Redis large response (>100 KB unicode answer + citations) round-trip ---")
    client, created = live_redis
    tag = uuid.uuid4().hex
    large_answer = "\n".join(
        f"- **Invoice RE-2025-{i:04d}** (HafenLogistik GmbH, €{1000 + i}.50): "
        f"Price discrepancy +10% on SKU-{i:03d} ({tag})."
        for i in range(900)
    )
    assert len(large_answer.encode("utf-8")) > 100_000

    ans_key = cache.make_key(f"large summary question {tag}", invoice_id=None, vendor=None, model="cohere")
    ctx_block = "Audit block line.\n" * 500
    prompt = f"Context:\n{ctx_block}\nQuestion: large summary {tag}"
    llm_key = cache.make_llm_key(prompt)
    created.extend([ans_key, llm_key])

    payload = {
        "answer": large_answer,
        "citations": [{"n": i, "invoice_id": f"id-{i}", "excerpt": "e" * 200} for i in range(1, 11)],
        "route": "rag",
    }
    cache.put(ans_key, payload, ttl_seconds=60)
    cache.put_llm_response(prompt, large_answer, ttl_seconds=60)

    assert cache.get(ans_key) == payload
    assert cache.get_llm_response(prompt) == large_answer
    assert 0 < client.ttl(ans_key) <= 60
    assert 0 < client.ttl(llm_key) <= 60
    log.info("PASS [6/6]: Live Redis stored and retrieved %d-byte response across both layers",
             len(large_answer.encode("utf-8")))
