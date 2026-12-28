# Redis 7 Ephemeral Answer Cache Guide

> **Audience:** Written for anyone—including non-technical reviewers and architects. It explains in plain English how Redis makes repeated Q&A questions instant and free of AWS Bedrock charges, how a single generation counter prevents outdated answers from ever being shown after an invoice changes, why Redis intentionally has **no disk volume**, and how offline and live tests prove every guarantee.

---

## 1. What This Service Does (in Plain English)

Imagine an accountant who gets asked the exact same question ten times in one afternoon: *"How many invoices were rejected this month?"* or *"Why was the HafenLogistik invoice flagged?"*

Without a cache, every time someone asks, the AI Agent has to call AWS Bedrock (paying token costs and waiting 2–5 seconds). With **Redis 7** (`redis:7`, port `6379`), the agent jots the finished answer on an **in-memory sticky note** so the second person gets the answer in milliseconds with **zero LLM calls**.

Four smart design choices keep those sticky notes fast, accurate, and maintenance-free:
1. **Three Composable Cache Layers (Each With Expiry):**
   - **Query answer cache (`rag:answer:<sha256>`):** Normalizes extra spaces and case (`"  How many   invoices were REJECTED? "` == `"how many invoices were rejected?"`), scoped by `invoice_id`, `vendor`, `model`, and `rag:generation`. Returns the full `{answer, citations, route}` in milliseconds with **0 Qdrant / SQL / LLM calls**.
   - **LLM prompt & translation cache (`llm:{sha256(prompt)}`, Spec 3.3 & 6.4):** Caches exact RAG prompt responses AND repeated multilingual invoice translations (`get_translation()` / `put_translation()`). If an unrelated invoice bumps `rag:generation` or repeated foreign-language content arrives, `llm:{sha256(...)}` hits Redis and skips AWS Bedrock calls; if an invoice changes, updated text produces a new SHA-256 key → fresh generation!
   - **Guardrail verdict cache (`guardrail:{ver}:{stage}:{sha256}`):** Caches Lakera Guard v2 / perimeter safety verdicts with explicit TTL.
2. **Scoped Isolation & Reflection Protection:** Adding an `invoice_id` filter, a `vendor` filter, or changing the active `LLM_RAG_MODEL` hashes into a distinct `rag:answer:*` key. Low-confidence answers that fail RAGAS reflection skip `cache_answer` completely, so **neither** `rag:answer:*` **nor** `llm:{sha256(prompt)}` ever caches an unverified reply.
3. **Instant Generation-Counter Invalidation (`bump_generation`):** Whenever *any* invoice is validated, finalized, or (re)indexed (`workflows/validation/nodes.py → generate_report / finalize` and `workflows/indexing/nodes.py → mark_indexed`), Redis increments one tiny integer counter (`rag:generation`: `0 → 1 → 2`). Because that counter is baked into every `rag:answer:*` key, **every previous cached answer instantly becomes unreachable**—stale answers about newly uploaded, edited, or decided invoices are never served!
4. **Intentionally Disposable (Ephemeral):** Redis runs strictly in RAM with **no named Docker volume**, no disk snapshots (`--save ""`), no append-only log (`--appendonly no`), and a strict `256 MB` Least-Recently-Used (`allkeys-lru`) memory cap. Every key carries an explicit TTL (`rag.cache_ttl_seconds`, default `86400s` / 24h). If Redis ever restarts or crashes, **zero audit data is lost**—queries simply fall back to PostgreSQL/Qdrant + AWS Bedrock!

---

## 2. Where Everything Lives in the Project

```text
.
├── integrations/
│   └── cache.py                      # _client, get/bump_generation, make_key/get/put, make_llm_key/get_llm_response/put_llm_response, ping
├── core_agents/rag_agents/
│   └── rag.py                        # render_rag_prompt() & answer_from_context() using llm:{sha256(prompt)} cache
├── workflows/
│   ├── query/nodes.py                # prepare_query -> check_cache -> [SQL/RAG] -> cache_answer (writes both keys w/ TTL; skips low_confidence)
│   ├── validation/nodes.py           # generate_report() & finalize() call cache.bump_generation() when Postgres state changes
│   └── indexing/nodes.py             # mark_indexed() calls cache.bump_generation() after Qdrant upsert
├── config/
│   └── pipeline.yaml                 # rag.cache_ttl_seconds: 86400 (24 hours TTL for both cache keys)
├── compose.yaml                      # redis:7 service (--save "", --appendonly no, 256mb allkeys-lru, NO volume)
└── tests/
    ├── unit/
    │   ├── test_redis_cache.py       # 7 offline unit tests (rag:answer:*, llm:{sha256(prompt)}, large responses, TTL, gen bump, ping, outage fallback)
    │   └── test_redis_cache.log      # Grouped log
    └── integration/
        ├── test_redis_live.py        # 6 live tests against running redis:7 container (CONFIG GET, real 1s TTL expiry on both keys, bump, >100 KB payload)
        └── test_redis_live.log       # Grouped log
```

---

## 3. Cache Lifecycle & Generation Invalidation Flow

```mermaid
sequenceDiagram
    participant UI as Reviewer (3_Audit_Assistant.py)
    participant Q as Query Subgraph
    participant C as integrations/cache.py
    participant R as Redis 7 (:6379)
    participant IDX as Indexing Subgraph

    UI->>Q: "Why was RE-2025-004 flagged?"
    Q->>C: make_key(question, invoice_id, vendor, model)
    C->>R: GET rag:generation (returns 0)
    C->>R: GET rag:answer:<sha256(..., gen=0)>
    R-->>C: MISS (None)
    Note over Q: On RAG path: retrieve -> augment -> render prompt
    Q->>C: get_llm_response(prompt)
    C->>R: GET llm:<sha256(prompt)>
    alt LLM prompt cache hit
        R-->>Q: HIT! (answer_source = "cache", 0 generation & 0 RAGAS LLM calls)
        Q->>C: put(key, payload, ttl=86400)
        C->>R: SET rag:answer:<hash> <json> EX 86400
    else LLM prompt cache miss
        R-->>C: MISS (None) -> calls Bedrock + RAGAS reflection
        alt High-confidence answer (low_confidence == False)
            Q->>C: put(key, payload, ttl=86400) & put_llm_response(prompt, answer, ttl=86400)
            C->>R: SET rag:answer:<hash> <json> EX 86400
            C->>R: SET llm:<sha256(prompt)> <answer> EX 86400
        else Low-confidence RAG answer
            Note over Q: Skips cache_answer so bad answers are NEVER cached in either key!
        end
    end

    UI->>Q: Same question asked again (even with different CAPS/spaces)
    C->>R: GET rag:answer:<sha256(..., gen=0)>
    R-->>Q: HIT! (answer_source = "cache", 0 LLM calls)

    Note over IDX: Auditor corrects/approves an invoice -> Qdrant updated
    IDX->>C: bump_generation()
    C->>R: INCR rag:generation (0 -> 1)

    UI->>Q: Same question asked after update
    C->>R: GET rag:generation (returns 1)
    C->>R: GET rag:answer:<sha256(..., gen=1)>
    R-->>Q: MISS -> computes fresh answer reflecting the update!
```

---

## 4. Detailed Script Walkthrough (`integrations/cache.py`)

Every function in `integrations/cache.py` is deliberately short, deterministic, and wrapped in `try ... except redis.RedisError` so Redis can **never** crash a user query.

### A. Connection Setup (`_client`)
- Cached via `@lru_cache`, connecting to `get_settings().REDIS_URL` (`redis://redis:6379/0` inside Docker).
- Sets aggressive `socket_timeout=2` and `socket_connect_timeout=2` seconds so if Redis is unreachable, the query does not stall waiting 60 seconds—it degrades to a cache miss within 2 seconds.
- Uses `decode_responses=True` so Redis returns clean UTF-8 strings instead of raw bytes.

### B. Smart Key Construction (`make_key`)
```python
norm = " ".join(question.lower().split())
raw = json.dumps({"q": norm, "inv": invoice_id, "vendor": (vendor or "").lower(),
                  "model": model, "gen": get_generation()}, sort_keys=True)
return "rag:answer:" + hashlib.sha256(raw.encode()).hexdigest()
```
**Worked Example:**
- Input A: `"  How many   invoices were REJECTED? "` (no filters, model `claude-sonnet`, `gen=0`)
- Input B: `"how many invoices were rejected?"` (no filters, model `claude-sonnet`, `gen=0`)
- Both collapse to `norm = "how many invoices were rejected?"` and produce the exact same 75-character key: `rag:answer:b50c742661d7a2b4c42089a02baab7cf9d05c1cc9dfc2d51ab1a941e3dfafaab`.
- If `vendor="HafenLogistik GmbH"` is added, or `rag:generation` increments to `1`, the SHA-256 hash changes completely—zero cross-contamination.

### C. Generation Counter (`get_generation` & `bump_generation`)
- **`get_generation()`:** Reads `rag:generation` (defaulting to `0` if unset). If Redis is down, logs a warning and returns **`-1`**—ensuring `make_key()` produces a key nobody has stored (effectively bypassing the cache cleanly).
- **`bump_generation()`:** Executes atomic Redis `INCR rag:generation`. Called when a report is saved or finalized (`workflows/validation/nodes.py → generate_report / finalize`) and when indexing completes (`workflows/indexing/nodes.py → mark_indexed`). Old keys simply age out via TTL or LRU eviction without expensive `SCAN`/`KEYS *` sweeps!

### D. RAG LLM Prompt-Response Cache (`make_llm_key`, `get_llm_response`, `put_llm_response`)
Implements Spec Section 6.4 verbatim:
```python
llm:{sha256(prompt)} -> cached model response for RAG
```
- **`make_llm_key(prompt)`:** Computes `"llm:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()` (68-character deterministic key).
- **`get_llm_response(prompt)`:** Fetches the cached UTF-8 RAG response string, degrading to `None` on any `redis.RedisError`.
- **`put_llm_response(prompt, response, ttl_seconds)`:** Stores the response with `ex=ttl_seconds` (`rag.cache_ttl_seconds`, default `86400`s). Skips writing if `ttl_seconds <= 0` or `response` is empty.
- **Wired into RAG generation safely (cache-only on hit):**
  - Direct calls to `rag.answer_from_context(question, context)` return cached data immediately on a `llm:{sha256(prompt)}` hit (0 LLM calls) and populate it on miss.
  - Inside `workflows/query/nodes.py`, `generate()` checks `llm:{sha256(prompt)}` on attempt 1. Standalone questions omit prior `chat_context` from the rendered prompt (`was_contextualized=False`), keeping both `rag:answer:*` and `llm:{sha256(prompt)}` deterministic across multi-turn chats even after large responses. On a hit, it serves the cached response directly (`answer_source="cache"`, `llm_cache_hit=True`), skips **both** Bedrock generation **and** RAGAS reflection LLM calls (since only reflection-verified answers are stored there), and repopulates `rag:answer:*` without resetting the original `llm:*` TTL. On a miss, writing is deferred to `cache_answer()` after RAGAS reflection passes; retries (`attempts > 1`) bypass the prompt cache so reflection can regenerate fresh.

### E. Reading, Writing & Health (`get`, `put`, `ping`)
- **`get(key)`:** Fetches and parses JSON. Catches both `redis.RedisError` *and* `ValueError` (corrupt JSON), returning `None` safely.
- **`put(key, value, ttl_seconds)`:** Skips writing immediately if `ttl_seconds <= 0` (easy way to disable caching via `pipeline.yaml`). Serializes with `json.dumps(value, default=str)` so dates/Decimals serialize cleanly, and sets Redis expiry `ex=ttl_seconds`.
- **`ping()`:** Returns `True` when Redis answers `PONG`, `False` on any connection error (used by `GET /health`).

### F. Why Low-Confidence Answers Are Never Cached (`workflows/query/graph.py`)
The protection lives in the **graph wiring**, not inside `cache_answer()` itself:
- `answer_from_sql` (on success) → `cache_answer` → `END`
- `reflect` **passed** → `cache_answer` → `END`
- `reflect` **failed with no attempts left** → `low_confidence` → `END` *(the `cache_answer` node is never visited!)*

`cache_answer()` stores `{answer, citations, route}` under `rag:answer:<sha256>` and (for RAG answers) the verified response string under `llm:{sha256(prompt)}`, both with `rag.cache_ttl_seconds` expiry. Because a low-confidence answer skips `cache_answer` entirely, a weak or ungrounded answer is never memorized in either key.

---

## 5. Configuration, Docker Flags & Failure Handling

### `.env` & `pipeline.yaml` Settings — Sample Values & How to Fill Each

| Environment Variable / Setting | Default | Sample Value | What It Is For & How to Fill It |
|---|---|---|---|
| `REDIS_URL` | `redis://redis:6379/0` | `redis://redis:6379/0` *(Compose)* / `redis://127.0.0.1:6379/0` *(host)* | **Redis connection URI.** Automatically injected as `redis://redis:6379/0` by `compose.yaml` on `audit-net`. For authenticated external Redis, use `redis://:your-password@redis-host:6379/0` (passwords are auto-redacted in logs). |
| `rag.cache_ttl_seconds` (`config/pipeline.yaml`) | `86400` *(24h)* | `86400` *(or `0` to disable)* | **Expiry TTL (seconds)** for both `rag:answer:*` and `llm:*` cache entries. Set to `0` to bypass Redis caching during testing. |

### Docker Ephemeral Cache Configuration (`compose.yaml`)
```yaml
command: ["redis-server", "--save", "", "--appendonly", "no",
          "--maxmemory", "256mb", "--maxmemory-policy", "allkeys-lru"]
```

| Flag / Setting | Value | Plain-English Reason |
|---|---|---|
| `--save ""` | Disabled | Never writes periodic RDB dump files to disk—Redis is pure memory cache. |
| `--appendonly no` | Disabled | Never writes an AOF transaction log—zero disk growth over time. |
| `--maxmemory 256mb` | `256 MB` | Prevents cached JSON answers from ever consuming unbounded host RAM. |
| `--maxmemory-policy allkeys-lru` | LRU eviction | When memory hits 256 MB, automatically evicts the least-recently-used answer to make room for new ones. |
| Named Docker Volume | **None** | Deliberately omitted in `compose.yaml` (Spec 8.4): restarting or recreating Redis starts with a clean cache. |
| `rag.cache_ttl_seconds` (`pipeline.yaml`) | `86400` (24h) | Automatic safety expiration even if no new invoices are indexed. Set to `0` to turn caching off. |

### Edge-Case & Outage Matrix

| Scenario | System Behavior |
|---|---|
| Redis container stopped or unreachable | `get_generation()` returns `-1`, `get()` returns `None`, `put()` and `bump_generation()` log a `WARNING` and return cleanly; query runs normally via SQL/RAG + Bedrock! |
| Corrupt non-JSON bytes stored under a cache key | `get()` catches `ValueError`, logs a `WARNING`, and treats it as a cache miss. |
| Reviewer approves or corrects an invoice | Indexing calls `bump_generation()` (`INCR rag:generation`) → all older cached answers immediately miss on the next question. |
| `cache_ttl_seconds: 0` in `pipeline.yaml` | `put()` returns immediately without calling Redis `SET`. |

### Structured Log Collection & Cache Telemetry (`logs/redis/`)
- Redis remains strictly **volume-less** in `compose.yaml` and logs server notices/warnings to stdout (Spec 8.1 & 8.4).
- On `docker compose up -d`, `integrations/log_collector.py` automatically normalizes Redis server notices (`*` → `INFO`, `#` → `WARNING`, signals) and appends concise read-only Redis `INFO` telemetry (`clients`, `mem_used`, `maxmemory`, `policy`, `keys`, `hits`, `misses`, `uptime_s`) in real time into **`logs/redis/<YYYY-MM-DD_HH-MM-SS>.log`** and **`logs/system/<YYYY-MM-DD_HH-MM-SS>.log`** (see [Logging & Real-Time Observability](logging_and_observability.md)).

---

## 6. Automated Tests & Grouped Logs

- **Offline Unit Suite (7 tests):** [tests/unit/test_redis_cache.py](../../tests/unit/test_redis_cache.py) → [tests/unit/test_redis_cache.log](../../tests/unit/test_redis_cache.log)
- **Live Redis 7 Container Suite (6 tests):** [tests/integration/test_redis_live.py](../../tests/integration/test_redis_live.py) → [tests/integration/test_redis_live.log](../../tests/integration/test_redis_live.log)

### Complete Test Coverage Table

| Suite | # | Test Function | What It Verifies |
|---|---|---|---|
| Unit | 1 | `test_make_key_normalization_and_scoping` | Verifies 75-char `rag:answer:<sha256>` format, case/whitespace collapsing, and distinct keys when `invoice_id`, `vendor`, or `model` changes. |
| Unit | 2 | `test_put_get_roundtrip_and_zero_ttl_skip` | Verifies JSON serialization round-trip, recorded TTL (`3600s`), and `ttl <= 0` skip behavior. |
| Unit | 3 | `test_bump_generation_invalidates_stale_cached_answers` | Proves incrementing generation `0 → 1` produces a brand-new key so the prior cached entry misses (`None`). |
| Unit | 4 | `test_ping_reports_health` | Verifies `ping()` returns `True` when Redis responds and `False` on `ConnectionError`. |
| Unit | 5 | `test_graceful_degradation_when_redis_down_or_corrupt` | Simulates corrupt JSON and total `redis.ConnectionError` outage across all functions—zero uncaught exceptions! |
| Unit | 6 | `test_llm_prompt_cache_key_format_roundtrip_ttl_and_degradation` | Verifies Spec 6.4 `llm:{sha256(prompt)}` key format (`68` chars), string round-trip with TTL (`86400s`), prompt-change isolation, `ttl <= 0`/empty skip, and Redis outage fallback. |
| Unit | 7 | `test_large_response_roundtrip_both_layers` | Verifies >100 KB unicode markdown answers + citations round-trip cleanly across both `rag:answer:*` and `llm:{sha256(prompt)}`. |
| Live | 1 | `test_redis_ping_and_ephemeral_configuration` | Connects to live `redis:7` container (`:6379`), verifies `ping()`, and inspects `CONFIG GET` (`save=''`, `appendonly='no'`, `maxmemory-policy='allkeys-lru'`). |
| Live | 2 | `test_redis_put_get_and_ttl` | Stores and fetches real JSON payload in live Redis and checks real server TTL (`<= 60s`). |
| Live | 3 | `test_redis_real_ttl_expiration` | Stores a key with `ttl_seconds=1`, sleeps `1.2s`, and confirms live Redis auto-expired it (`cache.get() == None`). |
| Live | 4 | `test_redis_generation_invalidation_live` | Calls live `bump_generation()`, proves old answer immediately misses, and cleanly restores the generation counter afterward. |
| Live | 5 | `test_redis_llm_prompt_cache_and_real_ttl_expiry` | Stores a real `llm:{sha256(prompt)}` RAG response with `ttl_seconds=1` in live Redis, verifies TTL and hit, then confirms automatic expiry (`None`) after `1.2s`. |
| Live | 6 | `test_redis_large_response_roundtrip_live` | Stores and retrieves a >100 KB unicode response with citations across both cache layers in live Redis with verified TTLs. |

### Real Log Excerpt from `tests/integration/test_redis_live.log`

```text
2026-11-20 04:55:32 | INFO    | test_redis_live | === START: Live Redis 7 Integration Tests ===
2026-11-20 04:55:32 | INFO    | test_redis_live | --- [1/4] Redis ping() and ephemeral cache config (no RDB, no AOF, allkeys-lru) ---
2026-11-20 04:55:32 | INFO    | test_redis_live |   CONFIG: save='' | appendonly='no' | maxmemory-policy='allkeys-lru'
2026-11-20 04:55:32 | INFO    | test_redis_live | --- [2/4] Live cache put()/get() round-trip and real Redis TTL ---
2026-11-20 04:55:32 | INFO    | test_redis_live |   key=rag:answer:59b5c943b5ba683fc... | ttl=60s | hit=True
2026-11-20 04:55:32 | INFO    | test_redis_live | --- [3/4] Live Redis key expires automatically after 1s TTL ---
2026-11-20 04:55:34 | INFO    | test_redis_live |   after 1.2s wait -> cache.get()=None
2026-11-20 04:55:34 | INFO    | test_redis_live | --- [4/4] Live bump_generation() invalidates old cached answers immediately ---
2026-11-20 04:55:34 | INFO    | test_redis_live |   gen: 0 -> 1 | k1!=k2: True | k2_hit: None
```

### Manual Verification & Copy-Paste Commands

| Endpoint / Command | Purpose |
|---|---|
| `redis://localhost:6379/0` | Ephemeral 256 MB LRU Redis cache storing `rag:answer:*`, `llm:*`, `guardrail:*`, and `rag:generation` |

```bash
# 1. Verify liveness & ephemeral cache configuration (no RDB/AOF, 256MB allkeys-lru)
docker compose exec -T redis redis-cli PING
docker compose exec -T redis redis-cli CONFIG GET save appendonly maxmemory maxmemory-policy

# 2. Inspect active cache keys, current RAG generation counter & memory usage
docker compose exec -T redis redis-cli GET rag:generation
docker compose exec -T redis redis-cli --scan --pattern '*' | head -n 30
docker compose exec -T redis redis-cli INFO memory | grep -E 'used_memory_human|maxmemory_human'
```

### How to Run Automated Tests

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_redis_cache.py tests/integration/test_redis_live.py -v
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **ACL Password & TLS** | Runs without authentication (`requirepass`) or TLS inside the private Docker/K8s network. | Enable Redis ACL user/password (`rediss://`) for multi-tenant or managed Redis (ElastiCache / Memorystore) environments. |
| **Cache Hit/Miss Telemetry** | Cache hits/misses are logged but not individually broken down by key namespace in Prometheus. | Export Prometheus counters (`cache_hits_total`, `cache_misses_total` labeled by `rag`/`llm`/`translation`/`guardrail`) to tune TTLs. |
| **Scoped Invalidation** | `bump_generation()` invalidates the entire RAG answer cache globally on any new invoice or correction. | Add vendor- or invoice-scoped generation keys so updating one invoice does not evict unrelated cached Q&A answers. |
| **High-Availability Failover** | Single-node `redis:7` container (fails open cleanly when unavailable). | Support Redis Sentinel or managed cluster URLs for uninterrupted caching during node maintenance. |
