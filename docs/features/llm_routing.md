# LiteLLM Multi-Model Routing Guide — Design, Configuration, and Testing

> **Audience:** Written for anyone—even if you are completely new to this project. It explains in plain English what LiteLLM routing does, why the system uses different AI models for different jobs, how automatic failover and cooldowns keep the pipeline running during outages, how to add new models in the future **without writing any code**, and how the automated test script and its log file verify every behavior.

---

## 1. What Is LiteLLM Routing (in Plain English)?

The **AI Invoice Auditor** uses AI models hosted on **AWS Bedrock** for two kinds of work:

1. **Chat models** — reading invoices, translating foreign text, extracting structured fields, writing SQL queries, summarizing audit reports, and answering user questions.
2. **Embedding models** — turning text into numerical vectors so Qdrant (our vector database) can search invoices by meaning, and so RAGAS can measure answer relevance.

Previously, every single task sent its request to **one default model**. That had three drawbacks:
- **Overpaying / slower speed on simple jobs:** Quick yes/no classifications and short summaries waited on a heavier model.
- **Not playing to each model's strengths:** Multilingual translation, citation-heavy Q&A, and strict JSON/SQL extraction each benefit from different models.
- **Single point of failure:** If that one model hit AWS rate limits (throttling) or went down temporarily, the whole pipeline stalled.

**LiteLLM Router** (`integrations/llm.py`) acts like a smart switchboard sitting between our agents and AWS Bedrock:
- It sends each task to the **best-suited primary model** (balancing accuracy, speed, and cost).
- If a model is **throttled, slow, or unavailable**, it **automatically fails over** to the next healthy backup model without crashing the request.
- If a model fails repeatedly, it places that model in a **shared cooldown** so other tasks skip it immediately instead of wasting time retrying a down endpoint.
- Every model is configured via **environment variables (`.env`)**, so adding new models later requires **no code changes**.

---

## 2. Where Everything Lives in the Project

```text
.
├── .env                                  # Local runtime model IDs & credentials (not committed to Git)
├── .env.example                          # Template showing the default model IDs and comments
├── compose.yaml                          # Passes LLM/embedding routing env vars to the agent container
├── config/
│   └── config.py                         # Validates env vars & defines defaults for routing settings
├── integrations/
│   └── llm.py                            # Central LiteLLM Router gateway (all agents call through here)
├── agents/
│   ├── parsing.py                        # Uses LLM_REASONING_MODEL (structured invoice JSON)
│   ├── data_validation.py                # Uses LLM_REASONING_MODEL (Layer 2 semantic data review)
│   ├── business_validation.py            # Uses LLM_REASONING_MODEL (Layer 2 semantic ERP review)
│   ├── translation.py                    # Uses LLM_TRANSLATION_MODEL (multilingual -> English)
│   ├── reporting.py                      # Uses LLM_FAST_MODEL (short executive audit summary)
│   └── rag_agents/
│       ├── sql_tool.py                   # Uses LLM_REASONING_MODEL (read-only PostgreSQL SQL)
│       ├── rag.py                        # Uses LLM_FAST_MODEL, LLM_RAG_MODEL, LLM_REASONING_MODEL, embed()
│       └── ragas_adapter.py              # Uses LLM_REASONING_MODEL (judge) & input_type="eval" (embed)
├── workflows/
│   └── indexing/
│       └── nodes.py                      # Uses embed(..., input_type="search_document") for Qdrant
├── tests/
│   ├── log_helper.py                     # Shared helper creating one readable .log per test script
│   └── unit/
│       ├── test_llm_routing.py           # 9 unit tests verifying routing, failover, cooldown & extensibility
│       └── test_llm_routing.log          # Detailed grouped log produced when test_llm_routing.py runs
└── docs/
    └── features/
        └── llm_routing.md                # This guide
```

---

## 3. The Configured Models & How Tasks Are Routed

### A. Chat Models (3 Bedrock Models)

| Model ID (Bedrock) | Strengths | Primary Role in This Project |
| --- | --- | --- |
| `bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0` | Strong structured reasoning, strict JSON & SQL accuracy | **Reasoning tier** (`LLM_REASONING_MODEL`) |
| `bedrock/cohere.command-r-plus-v1:0` | Built for enterprise grounded RAG with citations and multilingual European languages (DE/ES/FR/IT) | **Translation & RAG tiers** (`LLM_TRANSLATION_MODEL`, `LLM_RAG_MODEL`) |
| `bedrock/global.amazon.nova-2-lite-v1:0` | Ultra-fast, low-cost, global cross-region inference profile for high availability | **Fast tier** (`LLM_FAST_MODEL`) & global safety-net fallback |

### B. Embedding Models (2 Bedrock Models)

| Model ID (Bedrock) | Vector Size | Batch Limit | Primary Role in This Project |
| --- | --- | --- | --- |
| `bedrock/cohere.embed-english-v3` | `1024` | 96 texts/request | **Qdrant vector store** (`EMBEDDING_MODEL`): indexing (`search_document`) and retrieval (`search_query`) |
| `bedrock/amazon.titan-embed-text-v1` | `1536` | 16 texts/batch | **RAGAS evaluation** (`EMBEDDING_EVAL_MODEL`): ephemeral `AnswerRelevancy` similarity (`input_type="eval"`) |

### Visual Routing Map Across the Pipeline

```mermaid
flowchart LR
    subgraph Chat["Chat Tasks -> LiteLLM Router (with cross-model failover)"]
        R["Structured Parsing / Validation Review / Text-to-SQL / RAGAS Judge"] -->|reasoning| H["Claude Haiku 4.5"]
        T["Multilingual Translation"] -->|translation| C["Cohere Command R+"]
        G["Cited RAG Answer"] -->|rag| C
        F["Query Router / Rewriter / Report Summary / SQL Prose"] -->|fast| N["Amazon Nova 2 Lite"]

        H -.->|fallback 1| C
        C -.->|fallback 1| H
        N -.->|fallback 1| H
        H -.->|fallback 2| N
        C -.->|fallback 2| N
        N -.->|fallback 2| C
    end

    subgraph Embed["Embedding Tasks -> LiteLLM Router"]
        IDX["Qdrant Indexing (search_document)"] -->|strict 1024-dim| CE["Cohere Embed English v3"]
        QRY["Qdrant Retrieval (search_query)"] -->|strict 1024-dim| CE
        EV["RAGAS AnswerRelevancy (eval)"] -->|1536-dim| TE["Amazon Titan Embed v1"]
        TE -.->|failover| CE
    end
```

### Complete Agent-to-Model Mapping

| Pipeline Step | File & Function | Setting Used | Primary Model | Fallback Order |
| --- | --- | --- | --- | --- |
| Structured invoice parsing | `agents/parsing.py` (`parse_invoice`) | `LLM_REASONING_MODEL` | Claude Haiku 4.5 | Command R+ → Nova 2 Lite |
| Data validation semantic review | `agents/data_validation.py` (`review_invoice_data_with_llm`) | `LLM_REASONING_MODEL` | Claude Haiku 4.5 | Command R+ → Nova 2 Lite |
| Business validation semantic ERP review | `agents/business_validation.py` (`review_business_with_llm`) | `LLM_REASONING_MODEL` | Claude Haiku 4.5 | Command R+ → Nova 2 Lite |
| Text-to-SQL generation | `agents/rag_agents/sql_tool.py` (`generate_sql`) | `LLM_REASONING_MODEL` | Claude Haiku 4.5 | Command R+ → Nova 2 Lite |
| RAGAS reflection judge | `agents/rag_agents/ragas_adapter.py` (`GatewayRagasLLM`) | `LLM_REASONING_MODEL` | Claude Haiku 4.5 | Command R+ → Nova 2 Lite |
| Foreign invoice translation | `agents/translation.py` (`translate_to_english`) | `LLM_TRANSLATION_MODEL` | Cohere Command R+ | Claude Haiku 4.5 → Nova 2 Lite |
| Grounded RAG answer | `agents/rag_agents/rag.py` (`answer_from_context`) | `LLM_RAG_MODEL` | Cohere Command R+ | Claude Haiku 4.5 → Nova 2 Lite |
| Audit report summary | `agents/reporting.py` (`summarize`) | `LLM_FAST_MODEL` | Amazon Nova 2 Lite | Claude Haiku 4.5 → Command R+ |
| Query intent routing | `agents/rag_agents/rag.py` (`classify_question`) | `LLM_FAST_MODEL` | Amazon Nova 2 Lite | Claude Haiku 4.5 → Command R+ |
| SQL result prose answer | `agents/rag_agents/rag.py` (`answer_from_rows`) | `LLM_FAST_MODEL` | Amazon Nova 2 Lite | Claude Haiku 4.5 → Command R+ |
| Reflection query rewrite | `agents/rag_agents/rag.py` (`rewrite_query`) | `LLM_FAST_MODEL` | Amazon Nova 2 Lite | Claude Haiku 4.5 → Command R+ |
| Qdrant chunk indexing | `workflows/indexing/nodes.py` (`chunk_and_embed`) | `EMBEDDING_MODEL` | Cohere Embed English v3 | *(strict — protects vector space)* |
| Qdrant semantic search | `agents/rag_agents/rag.py` (`retrieve`) | `EMBEDDING_MODEL` | Cohere Embed English v3 | *(strict — protects vector space)* |
| RAGAS relevancy similarity | `agents/rag_agents/ragas_adapter.py` (`GatewayRagasEmbeddings`) | `EMBEDDING_EVAL_MODEL` | Amazon Titan Embed v1 | Cohere Embed English v3 |

---

## 4. How Failover, Speed & Cooldowns Work Under the Hood

All routing lives in one place: `integrations/llm.py`.

1. **Single shared deployment per physical model:**
   Each physical Bedrock model is registered **once** in `litellm.Router`. Because every task shares the same deployment entries, **latency measurements and cooldown states are shared globally** across the entire application.
2. **Task-ordered cascading failover:**
   If a call hits a rate limit (`RateLimitError`), outage (`ServiceUnavailableError`), timeout, context-window error, or content-policy error:
   - The router retries up to `min(LLM_MAX_RETRIES, 1)` time on the primary model for transient glitches.
   - It then immediately tries Fallback 1, and if that also fails, Fallback 2 (with zero duplicate retries on an already-failed model).
   - Whenever failover happens, a `WARNING` line (`LLM failover: requested=... served=...`) is written to the logs.
3. **Automatic cooldowns:**
   After `LLM_ALLOWED_FAILS` failures (default `2`), the unhealthy model enters cooldown for `LLM_COOLDOWN_SECONDS` (default `60` seconds). Subsequent requests across *all* tasks skip that model immediately and go straight to a healthy backup. Once the cooldown expires, LiteLLM automatically tests the model again.
4. **Why Qdrant embeddings do NOT fail over across different models:**
   Qdrant stores every vector in a fixed-dimension space (`EMBEDDING_DIM=1024` for Cohere Embed v3). Vectors from Cohere (1024-dim) and Titan (1536-dim) are mathematically incompatible—mixing them would either crash Qdrant or return nonsense search results.
   - Therefore, `search_document` and `search_query` strictly use `EMBEDDING_MODEL` and verify `len(vec) == EMBEDDING_DIM`.
   - In contrast, RAGAS `AnswerRelevancy` (`input_type="eval"`) only compares vectors in memory within a single evaluation and never touches Qdrant, so it safely uses **Amazon Titan Embed v1** (offloading eval traffic from Cohere's rate limits) and automatically fails over to **Cohere Embed v3** if Titan is unavailable.
5. **Safe test bypass:**
   Non-provider placeholder model names like `"fake"` (used by unit tests) bypass `litellm.Router` and call `litellm.completion` / `litellm.embedding` directly, keeping existing unit and integration tests fast and untouched.

---

## 5. Adding More Models Later (Zero Code Changes Required)

You **never** need to edit Python code to add, reorder, or swap models. Everything is driven by `.env` (and passed through `compose.yaml` with safe defaults):

### Example 1: Add a new stronger reasoning model as primary (keeping Haiku as immediate backup)
Simply put a **comma-separated priority list** in `.env`:
```dotenv
LLM_REASONING_MODEL=us.anthropic.claude-sonnet-4-5-20250929-v1:0,us.anthropic.claude-haiku-4-5-20251001-v1:0
```
- You do **not** even have to type `bedrock/`—any bare Bedrock model ID containing a dot (`.`) is automatically normalized to `bedrock/<id>`.
- Non-Bedrock LiteLLM providers (e.g., `openai/gpt-4o-mini`) also work as-is whenever they include `provider/`.

### Example 2: Add a new model to the shared fallback pool
Just append its ID to `LLM_CHAT_FALLBACKS`:
```dotenv
LLM_CHAT_FALLBACKS=bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0,bedrock/cohere.command-r-plus-v1:0,bedrock/global.amazon.nova-2-lite-v1:0,deepseek.r1-v1:0
```
It is automatically registered in `litellm.Router` and added to every chat tier's failover chain.

### Example 3: Add another evaluation embedding model
Append its ID (comma-separated) to `EMBEDDING_EVAL_MODEL`:
```dotenv
EMBEDDING_EVAL_MODEL=amazon.titan-embed-text-v2:0,amazon.titan-embed-text-v1
```
Eval calls will try `titan-embed-text-v2:0` → `titan-embed-text-v1` → `EMBEDDING_MODEL` (`cohere.embed-english-v3`) in order.

### Example 4: Switch the Qdrant vector-store embedding model
Update `EMBEDDING_MODEL`, `EMBEDDING_DIM`, and point to a fresh Qdrant collection (then reindex):
```dotenv
EMBEDDING_MODEL=bedrock/amazon.titan-embed-text-v1
EMBEDDING_DIM=1536
QDRANT_COLLECTION=invoices_titan_v1
```
Titan automatically uses bounded batches of 16 and omits Cohere's `input_type` parameter.

### Optional Router Tuning Variables
| Env Var | Default | What It Controls |
| --- | --- | --- |
| `LLM_ROUTING_STRATEGY` | `latency-based-routing` | LiteLLM routing strategy (`latency-based-routing`, `simple-shuffle`, `least-busy`, `usage-based-routing`, etc.) |
| `LLM_ALLOWED_FAILS` | `2` | Failures before a deployment enters cooldown |
| `LLM_COOLDOWN_SECONDS` | `60` | Seconds a failed deployment is skipped before being retried |
| `LLM_TIMEOUT_SECONDS` | `60.0` | Per-request timeout in seconds |
| `LLM_MAX_RETRIES` | `3` | Retry budget (capped at 1 per deployment inside the router so failover stays fast) |

After editing `.env`, restart the agent service (`docker compose up -d agent`)—no Docker rebuild or code change is needed.

---

## 6. Automated Test Script & Grouped Log File

All routing tests run **offline without calling live AWS Bedrock**, mocking only `litellm.completion` and `litellm.embedding` so the real `litellm.Router`, real settings, real fallback chains, real cooldown tracker, and real agent functions all execute end to end.

### Test Script & Log Location
- **Test script:** `tests/unit/test_llm_routing.py`
- **Grouped log file:** `tests/unit/test_llm_routing.log`
- **Logging helper:** `tests/log_helper.py` (`capture_logs_to`)

Just like `test_personas.py` and `test_agent_personas.py`, running `test_llm_routing.py` automatically creates a fresh `tests/unit/test_llm_routing.log` right next to the script using the project's standard log format:

```text
YYYY-MM-DD HH:MM:SS | LEVEL   | logger | message
```

It captures both the test runner logger (`test_llm_routing`) and the live gateway logger (`integrations.llm`), so actual `WARNING | integrations.llm | LLM failover: ...` events appear inline right alongside each test step.

### What the 11 Unit Tests Verify

| # | Test Function | What It Checks |
| --- | --- | --- |
| 1 | `test_normalize_model_id` | Bare Bedrock IDs (including future vendors like `deepseek.r1-v1:0`) get prefixed with `bedrock/`; `provider/model` IDs, task aliases (`reasoning`, `fast`), and `"fake"` stay intact. |
| 2 | `test_task_routing_selects_intended_primary_models` | `reasoning` → Haiku 4.5, `translation` & `rag` → Command R+, `fast` & `auto` → Nova 2 Lite, and bare IDs route cleanly. |
| 3 | `test_chat_cascading_failover_order` | Throttled/down models cascade in exact task priority order across all 3 chat models with zero duplicate retries. |
| 4 | `test_shared_cooldown_skips_unhealthy_deployment_across_tasks` | After repeated failures, Haiku enters cooldown; subsequent `reasoning` calls skip Haiku directly to Command R+, and a `fast` failover also skips the cooled-down Haiku. |
| 5 | `test_embedding_routing_qdrant_strict_and_eval_failover` | `search_document` & `search_query` route to Cohere (1024-dim + `input_type`) and enforce `EMBEDDING_DIM`; `eval` routes to Titan (1536-dim, no `input_type`) and fails over to Cohere (`search_query`, 1024-dim) when Titan is down. |
| 6 | `test_embedding_routing_when_titan_is_primary` | Setting `EMBEDDING_MODEL` to Titan (`EMBEDDING_DIM=1536`) splits 20 documents into bounded batches (`16 + 4`) without sending Cohere's `input_type`. |
| 7 | `test_non_routable_test_model_bypasses_router` | Placeholder models like `"fake-test-model"` bypass the router cleanly without raising provider errors. |
| 8 | `test_all_agents_dispatch_to_expected_bedrock_model_tiers` | Exercises every real agent function (`parse_invoice`, `generate_sql`, `translate_to_english`, `answer_from_context`, `summarize`, `classify_question`, `answer_from_rows`, `rewrite_query`, `GatewayRagasEmbeddings`) and asserts each reaches its intended Bedrock model. |
| 9 | `test_zero_code_extensibility_adding_future_models_via_config_only` | Adds 3 brand-new model IDs (`claude-sonnet-4-5`, `deepseek.r1`, `titan-embed-text-v2`) via settings alone and proves full 5-model chat failover and 3-model eval embedding failover with zero code changes. |
| 10 | `test_parse_json_object_and_llm_output_error_guards` | Verifies `parse_json_object()` tolerates markdown ```` ```json ```` fences and prose wrappers while raising `LLMOutputError` on arrays/malformed/empty completions. |
| 11 | `test_embed_empty_list_and_cohere_batch_splitting` | Verifies `embed([])` returns `[]` with zero API calls and 105 texts split cleanly into Cohere batches of `96 + 9`. |

### Sample Excerpt From `tests/unit/test_llm_routing.log`

```text
2026-11-19 17:24:20 | INFO    | test_llm_routing | === START: LiteLLM Routing & Failover Unit Tests ===
2026-11-19 17:24:21 | INFO    | test_llm_routing | --- [3/9] Cascading failover across all 3 chat models ---
2026-11-19 17:24:21 | WARNING | integrations.llm | LLM failover: requested=bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0 served=bedrock/cohere.command-r-plus-v1:0
2026-11-19 17:24:21 | INFO    | test_llm_routing |   case 1 (Haiku throttled): attempted=['bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0', 'bedrock/cohere.command-r-plus-v1:0'] -> served=from:bedrock/cohere.command-r-plus-v1:0
2026-11-19 17:24:21 | INFO    | test_llm_routing |   case 2 (Haiku + Command R+ down): attempted=['bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0', 'bedrock/cohere.command-r-plus-v1:0', 'bedrock/global.amazon.nova-2-lite-v1:0'] -> served=from:bedrock/global.amazon.nova-2-lite-v1:0
2026-11-19 17:24:21 | INFO    | test_llm_routing | PASS [3/9]: All 4 cascading failover chains verified with zero duplicate retries
2026-11-19 17:24:21 | INFO    | test_llm_routing | --- [8/9] Agent-to-model tier dispatch across pipeline ---
2026-11-19 17:24:21 | INFO    | test_llm_routing |   parsing.parse_invoice              -> bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0
2026-11-19 17:24:21 | INFO    | test_llm_routing |   translation.translate_to_english   -> bedrock/cohere.command-r-plus-v1:0
2026-11-19 17:24:21 | INFO    | test_llm_routing |   reporting.summarize                -> bedrock/global.amazon.nova-2-lite-v1:0
2026-11-19 17:24:21 | INFO    | test_llm_routing |   GatewayRagasEmbeddings             -> bedrock/amazon.titan-embed-text-v1
2026-11-19 17:24:21 | INFO    | test_llm_routing | PASS [8/9]: All 9 agent entrypoints routed to their intended model tier
2026-11-19 17:24:21 | INFO    | test_llm_routing | --- [9/9] Zero-code extensibility: adding future chat & embed model IDs via config only ---
2026-11-19 17:24:21 | INFO    | test_llm_routing |   chat failover chain verified (5 models): ['bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0', 'bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0', 'bedrock/cohere.command-r-plus-v1:0', 'bedrock/global.amazon.nova-2-lite-v1:0', 'bedrock/deepseek.r1-v1:0']
2026-11-19 17:24:21 | INFO    | test_llm_routing |   eval embed failover chain verified (3 models): ['bedrock/amazon.titan-embed-text-v2:0', 'bedrock/amazon.titan-embed-text-v1', 'bedrock/cohere.embed-english-v3']
2026-11-19 17:24:21 | INFO    | test_llm_routing | PASS [9/9]: Future chat & embed models added via model IDs alone with zero code changes
2026-11-19 17:24:21 | INFO    | test_llm_routing | === END: LiteLLM Routing & Failover Unit Tests ===
```

### How to Run the Tests

From the project root:

```bash
# Run only the LiteLLM routing tests (regenerates tests/unit/test_llm_routing.log)
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_llm_routing.py -v

# Run the full project test suite (84 tests total: 9 routing + 75 existing)
LITELLM_LOCAL_MODEL_COST_MAP=True pytest -v
```

> **Tip:** Setting `LITELLM_LOCAL_MODEL_COST_MAP=True` (already baked into `agents/Dockerfile`) prevents LiteLLM from trying to download remote pricing metadata on import, keeping local test runs fast and offline-friendly. `.gitignore` ignores `*.log` globally so generated test logs stay beside their test scripts without cluttering Git.
