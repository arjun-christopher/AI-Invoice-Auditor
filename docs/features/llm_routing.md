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
├── .env.example                          # Template showing AWS Bedrock primaries & optional Ollama fallback
├── compose.yaml                          # Core 6-service stack + optional `--profile ollama` service on audit-net
├── config/
│   └── config.py                         # Validates env vars & defines defaults for routing settings
├── integrations/
│   ├── llm.py                            # Central LiteLLM Router gateway (AWS primary + Ollama local fallback)
│   └── ollama_setup.py                   # Unified Ollama auto-discovery, startup auto-pull & optional host CLI
├── a2a_servers/adk/
│   └── model_adapter.py                  # BedrockRouterLiteLLMClient(LiteLLMClient) + make_adk_model(tier):
│                                         #   routes Google ADK specialists through integrations/llm.py (zero Gemini keys!)
├── core_agents/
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
│       ├── test_llm_routing.py           # 16 unit tests verifying routing, AWS-first & Ollama chat/embed failover, cooldown & auto-setup
│       └── test_llm_routing.log          # Detailed grouped log produced when test_llm_routing.py runs
└── docs/
    └── features/
        └── llm_routing.md                # This guide
```

---

## 3. The Configured Models & How Tasks Are Routed

### A. Chat & Multimodal Models — Primary AWS Bedrock Models (Always Attempted First)

| Model ID (Bedrock) | Strengths | Primary Role in This Project |
| --- | --- | --- |
| `bedrock/global.amazon.nova-2-lite-v1:0` | Fast, low-cost, multimodal global cross-region inference profile with native vision support | **Reasoning, Fast & Multimodal Vision tiers** (`LLM_REASONING_MODEL`, `LLM_FAST_MODEL`, `LLM_VISION_MODEL`) |
| `bedrock/cohere.command-r-plus-v1:0` | Built for grounded RAG with citations and multilingual European languages (DE/ES/FR/IT) | **Translation & RAG tiers** (`LLM_TRANSLATION_MODEL`, `LLM_RAG_MODEL`) |
| `bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0` | Strong structured reasoning & JSON/SQL accuracy | **Cloud failover backup** in `LLM_CHAT_FALLBACKS` |
| `bedrock/cohere.rerank-v3-5:0` | Cross-encoder relevance reranking for RAG context precision | **RAG chunk reranker** (`RERANK_MODEL`; degrades gracefully to hybrid RRF order if unavailable in region) |

### A2. Optional Local Ollama Fallback Models (Used ONLY If All AWS Bedrock Models Fail)

Local Ollama models are **never** invoked while any AWS Bedrock model is healthy. They act strictly as a last-resort local continuity tier when all configured cloud models fail (e.g., AWS outage, throttling exhaustion, or restricted account access):

| Model ID (Ollama) | Strengths & Business Alignment | Local Fallback Role |
| --- | --- | --- |
| `ollama_chat/gemma3:1b-it-q8_0` | High-precision 8-bit multilingual Gemma 3 (140+ languages including ES/DE/FR/IT/NL/EN), 32K context; aligned to preserve invoice numbers, SKUs, POs, currencies, and company names verbatim | **Translation fallback** (`LLM_OLLAMA_TRANSLATION_MODEL`) — and secondary backup if `qwen3:1.7b` fails |
| `ollama_chat/qwen3:1.7b` | Compact Qwen3 1.7B model (32K context) with `think=False` for fast deterministic output; aligned with strict JSON mode (`response_format={"type": "json_object"}`), deterministic temperature (`0.0`), compact financial-auditor system prompts, and bounded output tokens | **General fallback** (`LLM_OLLAMA_FALLBACK_MODEL`) for parsing, semantic validation, report summary, SQL generation, and Q&A — with `gemma3:1b-it-q8_0` as secondary backup |
| `ollama/snowflake-arctic-embed2` | Multilingual 1024-dim, 8K-context embedding model (~1.16 GB) with automatic Arctic query prefixes (`query: `) | **Embedding & RAGAS fallback** (`OLLAMA_EMBEDDING_MODEL`) for Qdrant indexing/retrieval (routed to isolated `invoices_ollama_1024` collection so Bedrock's Cohere `invoices` index never collides) and RAGAS `AnswerRelevancy` (`input_type="eval"`) |

### B. Embedding Models (2 Bedrock Models)

| Model ID (Bedrock) | Vector Size | Batch Limit | Primary Role in This Project |
| --- | --- | --- | --- |
| `bedrock/cohere.embed-english-v3` | `1024` | 96 texts/request | **Qdrant vector store** (`EMBEDDING_MODEL`): indexing (`search_document`) and retrieval (`search_query`) |
| `bedrock/amazon.titan-embed-text-v1` | `1536` | 16 texts/batch | **RAGAS evaluation** (`EMBEDDING_EVAL_MODEL`): ephemeral `AnswerRelevancy` similarity (`input_type="eval"`) |

### Visual Routing Map Across the Pipeline

```mermaid
flowchart LR
    subgraph Chat["Chat Tasks -> LiteLLM Router (with cross-model failover)"]
        R["Structured Parsing / Validation Review / Text-to-SQL / RAGAS Judge"] -->|reasoning| N["Amazon Nova 2 Lite"]
        T["Multilingual Translation"] -->|translation| C["Cohere Command R+"]
        G["Cited RAG Answer"] -->|rag| C
        F["Query Router / Rewriter / Report Summary / SQL Prose"] -->|fast| N
        V["Multimodal Scanned PDF / PNG OCR Rescue"] -->|vision| N

        N -.->|fallback 1| C
        C -.->|fallback 1| N
        N -.->|fallback 2| H["Claude Haiku 4.5"]
        C -.->|fallback 2| H

        subgraph Ollama["Local Ollama Fallback (ONLY if ALL AWS models fail)"]
            QT["gemma3:1b-it-q8_0 (Translation Fallback)"]
            TL["qwen3:1.7b (General Fallback)"]
            QT -.->|last resort| TL
            TL -.->|last resort| QT
        end
        C -.->|all AWS failed: translation| QT
        N -.->|all AWS failed: other tasks| TL
        H -.->|all AWS failed: other tasks| TL
    end

    subgraph Embed["Embedding Tasks -> LiteLLM Router"]
        IDX["Qdrant Indexing (search_document)"] -->|primary 1024-dim| CE["Cohere Embed English v3"]
        QRY["Qdrant Retrieval (search_query)"] -->|primary 1024-dim| CE
        EV["RAGAS AnswerRelevancy (eval)"] -->|1536-dim| TE["Amazon Titan Embed v1"]
        TE -.->|cloud failover| CE
        CE -.->|"all AWS failed (isolated 1024-dim / eval)"| NE["Ollama snowflake-arctic-embed2 (1024-dim)"]
    end
```

### Complete Agent-to-Model Mapping

| Pipeline Step | File & Function | Setting Used | Primary Model | AWS Fallback Order | Local Ollama Fallback *(only if all AWS fail)* |
| --- | --- | --- | --- | --- | --- |
| Structured invoice parsing | `core_agents/parsing.py` (`parse_invoice`) | `LLM_REASONING_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| Data validation semantic review | `core_agents/data_validation.py` (`review_invoice_data_with_llm`) | `LLM_REASONING_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| Business validation semantic ERP review | `core_agents/business_validation.py` (`review_business_with_llm`) | `LLM_REASONING_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| Text-to-SQL generation | `core_agents/rag_agents/sql_tool.py` (`generate_sql`) | `LLM_REASONING_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| RAGAS reflection judge | `core_agents/rag_agents/ragas_adapter.py` (`GatewayRagasLLM`) | `LLM_REASONING_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| Multimodal vision OCR fallback | `core_agents/extraction.py` (`vision_ocr_image`) → `integrations/llm.py` (`complete_vision`) | `LLM_VISION_MODEL` | Amazon Nova 2 Lite | Claude Haiku 4.5 *(fail-soft to Tesseract)* | *(fail-soft to Tesseract OCR)* |
| Foreign invoice translation | `core_agents/translation.py` (`translate_to_english`) | `LLM_TRANSLATION_MODEL` | Cohere Command R+ | Amazon Nova 2 Lite → Claude Haiku 4.5 | `gemma3:1b-it-q8_0` → `qwen3:1.7b` |
| Grounded RAG answer | `core_agents/rag_agents/rag.py` (`answer_from_context`) | `LLM_RAG_MODEL` | Cohere Command R+ | Amazon Nova 2 Lite → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| RAG cross-encoder reranking | `core_agents/rag_agents/rag.py` (`build_augmented_context`) | `RERANK_MODEL` | Cohere Rerank 3.5 | *(graceful fallback to hybrid RRF order)* | *(hybrid RRF order)* |
| Audit report summary | `core_agents/reporting.py` (`summarize`) | `LLM_FAST_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| Query intent routing | `core_agents/rag_agents/rag.py` (`classify_question`) | `LLM_FAST_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| SQL result prose answer | `core_agents/rag_agents/rag.py` (`answer_from_rows`) | `LLM_FAST_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| Reflection query rewrite | `core_agents/rag_agents/rag.py` (`rewrite_query`) | `LLM_FAST_MODEL` | Amazon Nova 2 Lite | Command R+ → Claude Haiku 4.5 | `qwen3:1.7b` → `gemma3:1b-it-q8_0` |
| Qdrant chunk indexing | `workflows/indexing/nodes.py` / `mcp_servers/rag_server.py` | `EMBEDDING_MODEL` | Cohere Embed English v3 | *(cloud strict — 1024-dim `invoices`)* | `ollama/snowflake-arctic-embed2` *(isolated 1024-dim `invoices_ollama_1024`)* |
| Qdrant semantic search | `core_agents/rag_agents/rag.py` (`retrieve`) | `EMBEDDING_MODEL` | Cohere Embed English v3 | *(cloud strict — 1024-dim `invoices`)* | `ollama/snowflake-arctic-embed2` *(isolated `invoices_ollama_1024` + BM25 safety net on primary `invoices`)* |
| RAGAS relevancy similarity | `core_agents/rag_agents/ragas_adapter.py` (`GatewayRagasEmbeddings`) | `EMBEDDING_EVAL_MODEL` | Amazon Titan Embed v1 | Cohere Embed English v3 | `ollama/snowflake-arctic-embed2` *(1024-dim ephemeral eval)* |
| Google ADK specialist agents | `a2a_servers/adk/model_adapter.py` (`BedrockRouterLiteLLMClient` + `make_adk_model`) | Logical tier (`reasoning`/`translation`/`rag`/`fast`/`vision`) | Matching Bedrock tier primary | Identical Bedrock cascading order | Identical local Ollama fallback (`zero Gemini keys`) |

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
4. **Vector-Space-Safe Embedding Failover (AWS Primary + Isolated Local Ollama Fallback):**
   Qdrant stores every vector in a fixed-dimension space (`EMBEDDING_DIM=1024` for Cohere Embed v3). Vectors from Cohere (1024-dim), Titan (1536-dim), and Snowflake Arctic Embed 2 (1024-dim) live in different embedding spaces—mixing them in the same Qdrant collection would crash Qdrant or return invalid cosine distances.
   - Therefore, while AWS Bedrock is healthy, `search_document` and `search_query` strictly use `EMBEDDING_MODEL` (verifying `len(vec) == EMBEDDING_DIM`) and store vectors in `QDRANT_COLLECTION` (`invoices`).
   - If AWS Bedrock embeddings fail **and** `OLLAMA_EMBEDDING_MODEL` (`ollama/snowflake-arctic-embed2`, 1024-dim, ~1.16 GB) is configured, `integrations/llm.py` fails over through LiteLLM Router (`embed:ollama`) with Arctic query prefixes (`query: ` on queries/eval; raw chunks for `search_document`), and `integrations/vector_store.py` automatically isolates all Ollama fallback vectors in a dedicated hybrid collection (`invoices_ollama_1024`, cleaning stale points for the same `invoice_id` across collections when reindexing) while preserving BM25 fallback against `invoices` if `invoices_ollama_1024` has no matches.
   - For RAGAS `AnswerRelevancy` (`input_type="eval"`), embeddings are ephemeral and never stored in Qdrant, so `eval` cascades cleanly: **Amazon Titan Embed v1** → **Cohere Embed v3** → **Ollama `snowflake-arctic-embed2`** (only if both AWS models fail).
5. **Safe test bypass:**
   Non-provider placeholder model names like `"fake"` (used by unit tests) bypass `litellm.Router` and call `litellm.completion` / `litellm.embedding` directly, keeping existing unit and integration tests fast and untouched.
6. **Strict AWS-First → Local Ollama Failover & Business Alignment:**
   - Cloud (AWS Bedrock) deployments and local Ollama deployments are registered in the same `litellm.Router`, but cloud fallback chains contain **only cloud models**. Ollama is **only** called if every configured AWS Bedrock model fails (or is in cooldown).
   - Once the AWS cooldown window (`LLM_COOLDOWN_SECONDS`) expires, LiteLLM automatically probes AWS Bedrock again so traffic returns to AWS as soon as Bedrock recovers.
   - When a request falls back to Ollama, `integrations/llm.py` applies local-model business alignment automatically (without altering AWS Bedrock prompts): compact invoice-auditor system instructions (preserving the agent's specialist identity within bounded local context windows), `think=False` on `qwen3:1.7b` (preventing slow reasoning chains from consuming output tokens), strict JSON grammar mode (`response_format={"type": "json_object"}`) for structured `complete_json` tasks, language-aware 1-shot plain-text translation for `gemma3:1b-it-q8_0` (avoiding JSON-mode verbatim copy bias, wrapped cleanly into `{"translated_text", "confidence"}` with an echo-similarity guard), bounded output tokens, and `OLLAMA_TIMEOUT_SECONDS` (default `120s`).
   - On agent startup (`OLLAMA_AUTO_SETUP=true`), `integrations/ollama_setup.py` runs in a non-blocking daemon thread: checks host RAM/disk support (`>= 3.0 GB` RAM and `>= 4.0 GB` free disk, or `>= 8.0 GB` for `--docker`), auto-discovers a reachable Ollama server (`OLLAMA_API_BASE`, `http://ollama:11434`, `http://host.docker.internal:11434`, `http://127.0.0.1:11434`), and automatically pulls `gemma3:1b-it-q8_0`, `qwen3:1.7b`, and `snowflake-arctic-embed2` if missing. If the host has insufficient disk space before or during a pull (including `no space left on device` from Ollama's `/api/pull`), `ollama_setup` logs a clear warning (`event=ollama_unsupported` or `event=ollama_pull_skipped_low_disk`), skips remaining model pulls immediately, and leaves `agent` running normally with AWS Bedrock as primary. The same module can also be run directly as a host CLI (`python3 -m integrations.ollama_setup [--check | --docker]`), or you can enable the optional `ollama` profile in `compose.yaml` (`docker compose --profile ollama up -d`).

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

### Complete `.env` Variables — Sample Values & How to Fill Each

| Environment Variable | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `AWS_ACCESS_KEY_ID` | *(required)* | `AKIAIOSFODNN7EXAMPLE` | **IAM Access Key ID** for AWS Bedrock (`bedrock:InvokeModel` permission). Copy from your AWS IAM / STS console; never commit `.env`. |
| `AWS_SECRET_ACCESS_KEY` | *(required)* | `wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY` | **IAM Secret Access Key** paired with `AWS_ACCESS_KEY_ID`. Automatically redacted by `config/logging_utils.py`. |
| `AWS_SESSION_TOKEN` | `""` | `""` *(or temporary STS token)* | **Optional STS session token.** Leave empty for permanent IAM user keys; fill when using temporary AWS SSO / IAM Role credentials. |
| `AWS_REGION_NAME` | *(required)* | `us-east-1` | **AWS region** where your Bedrock models are enabled in the AWS Bedrock console (`Model access`). |
| `LLM_REASONING_MODEL` | *(required)* | `bedrock/global.amazon.nova-2-lite-v1:0` | **Primary reasoning model** (structured invoice parsing, Text-to-SQL, RAGAS reflection judge — Nova Lite primary per Spec §7). Accepts a single ID or comma-separated priority list. |
| `LLM_TRANSLATION_MODEL` | *(required)* | `bedrock/cohere.command-r-plus-v1:0` | **Primary multilingual translation model** (translates German, Spanish, French, Italian, Dutch, etc. invoices to English). |
| `LLM_RAG_MODEL` | *(required)* | `bedrock/cohere.command-r-plus-v1:0` | **Primary grounded RAG answer model** (synthesizes cited `[n]` answers for the Audit Assistant). |
| `LLM_FAST_MODEL` | *(required)* | `bedrock/global.amazon.nova-2-lite-v1:0` | **Primary fast/low-cost model** (query routing, query rewriting, report summaries, SQL prose, semantic validation checks). |
| `LLM_VISION_MODEL` | `""` | `bedrock/global.amazon.nova-2-lite-v1:0` | **Multimodal Bedrock vision model** (`integrations/llm.py:complete_vision`) invoked automatically as a fail-soft OCR fallback when Tesseract returns empty text or confidence `< ocr.min_confidence` on scanned PDFs/PNGs. Leave empty to disable vision OCR fallback. |
| `LLM_CHAT_FALLBACKS` | `""` | `bedrock/global.amazon.nova-2-lite-v1:0,bedrock/cohere.command-r-plus-v1:0,bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0` | **Shared cross-model failover pool** (comma-separated). Whenever a task's primary model throttles or errors, LiteLLM automatically cascades through these models. |
| `EMBEDDING_MODEL` | *(required)* | `bedrock/cohere.embed-english-v3` | **Primary dense vector embedding model** for Qdrant indexing & retrieval. Must match `EMBEDDING_DIM`. |
| `EMBEDDING_DIM` | `1024` | `1024` *(Cohere v3)* or `1536` *(Titan v1)* | **Vector dimensionality** verified against Qdrant on startup (`cohere.embed-english-v3` = `1024`; `amazon.titan-embed-text-v1` = `1536`). |
| `EMBEDDING_EVAL_MODEL` | `""` | `bedrock/amazon.titan-embed-text-v1` | **Optional RAGAS AnswerRelevancy embedding model(s)** (comma-separated). Falls back to `EMBEDDING_MODEL` if blank. |
| `RERANK_MODEL` | `""` | `bedrock/cohere.rerank-v3-5:0` | **Bedrock cross-encoder reranker** for RAG chunk augmentation (falls back cleanly to hybrid RRF rank order if unavailable in your region; set blank to skip). |
| `LLM_ROUTING_STRATEGY` | `latency-based-routing` | `latency-based-routing` | **LiteLLM Router dispatch strategy** (`latency-based-routing`, `simple-shuffle`, `least-busy`, `usage-based-routing`). |
| `LLM_ALLOWED_FAILS` | `2` | `2` | **Failures before cooldown.** Number of consecutive errors before a deployment is temporarily benched. |
| `LLM_COOLDOWN_SECONDS` | `60` | `60` | **Cooldown duration (seconds)** before a benched deployment is probed again. |
| `LLM_TIMEOUT_SECONDS` | `60.0` | `60.0` | **Per-request Bedrock timeout (seconds).** |
| `LLM_MAX_RETRIES` | `3` | `3` | **Retry budget** (capped at 1 retry per deployment inside the router so failover stays fast). |
| `OLLAMA_API_BASE` | `""` *(disabled)* | `http://host.docker.internal:11434` | **Optional local Ollama fallback URL** (used **only** if every AWS Bedrock model fails). Use `http://host.docker.internal:11434` for host Ollama, `http://ollama:11434` with `docker compose --profile ollama`, or leave blank to disable. |
| `LLM_OLLAMA_TRANSLATION_MODEL` | `""` | `ollama_chat/gemma3:1b-it-q8_0` | **Local Ollama fallback for multilingual translation.** Always prefix with `ollama_chat/`. |
| `LLM_OLLAMA_FALLBACK_MODEL` | `""` | `ollama_chat/qwen3:1.7b` | **Local Ollama fallback for general chat/parsing/SQL/RAG.** Always prefix with `ollama_chat/`. |
| `OLLAMA_EMBEDDING_MODEL` | `""` | `ollama/snowflake-arctic-embed2` | **Local Ollama embedding fallback** (~1.16 GB, 1024-dim, 8K context) used for isolated Qdrant fallback (`invoices_ollama_1024`) & RAGAS eval when Bedrock embeddings fail. |
| `OLLAMA_AUTO_SETUP` | `true` | `true` | **Auto-provision Ollama models** in the background on startup (`false` to skip automatic `ollama pull`). |
| `OLLAMA_TIMEOUT_SECONDS` | `120.0` | `240` | **CPU-bound local Ollama timeout (seconds).** Use `240` on CPU-only laptops/VMs so large prompts never time out prematurely. |

**Sample `.env` Block (Bedrock Primary + Optional Local Ollama Fallback):**
```dotenv
AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE
AWS_SECRET_ACCESS_KEY=replace-with-aws-secret-access-key
AWS_SESSION_TOKEN=
AWS_REGION_NAME=us-east-1
LLM_REASONING_MODEL=bedrock/global.amazon.nova-2-lite-v1:0
LLM_TRANSLATION_MODEL=bedrock/cohere.command-r-plus-v1:0
LLM_RAG_MODEL=bedrock/cohere.command-r-plus-v1:0
LLM_FAST_MODEL=bedrock/global.amazon.nova-2-lite-v1:0
LLM_VISION_MODEL=bedrock/global.amazon.nova-2-lite-v1:0
LLM_CHAT_FALLBACKS=bedrock/global.amazon.nova-2-lite-v1:0,bedrock/cohere.command-r-plus-v1:0,bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0
EMBEDDING_MODEL=bedrock/cohere.embed-english-v3
EMBEDDING_DIM=1024
EMBEDDING_EVAL_MODEL=bedrock/amazon.titan-embed-text-v1
RERANK_MODEL=bedrock/cohere.rerank-v3-5:0
OLLAMA_API_BASE=http://host.docker.internal:11434
LLM_OLLAMA_TRANSLATION_MODEL=ollama_chat/gemma3:1b-it-q8_0
LLM_OLLAMA_FALLBACK_MODEL=ollama_chat/qwen3:1.7b
OLLAMA_EMBEDDING_MODEL=ollama/snowflake-arctic-embed2
OLLAMA_AUTO_SETUP=true
OLLAMA_TIMEOUT_SECONDS=240
```

After editing `.env`, restart the agent service (`docker compose up -d agent`)—no Docker rebuild or code change is needed.

### Setup Steps: AWS Bedrock (Required)

AWS Bedrock is the only **required** external service. All chat and embedding calls go through it first.

1. **Pick a region** where all the models you need are offered (this project's defaults work in `us-east-1`). Use the same region for every step below.
2. **Enable model access:** AWS Console → **Amazon Bedrock** → **Model access** → **Modify model access**, then request:
   - Anthropic **Claude Haiku 4.5** (Anthropic models need a one-time use-case form)
   - Cohere **Command R+**
   - Amazon **Nova 2 Lite**
   - Cohere **Embed English v3**
   - Amazon **Titan Embeddings G1 – Text** (optional; RAGAS evaluation embeddings)
   - Cohere **Rerank 3.5** (optional; only in regions that offer it, such as `us-west-2`)

   Wait until each shows **Access granted**.
3. **Create an IAM identity** with least privilege. IAM → **Users** → **Create user** (for example `invoice-auditor-bedrock`), and attach an inline policy:
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
       "Resource": [
         "arn:aws:bedrock:*::foundation-model/*",
         "arn:aws:bedrock:*:*:inference-profile/*"
       ]
     }]
   }
   ```
   The `inference-profile` resource is needed for cross-region IDs such as `us.anthropic.*` and `global.amazon.nova-*`.
4. **Create access keys:** open the user → **Security credentials** → **Create access key** → *Application running outside AWS*. Copy both values.
   - Using AWS SSO or an assumed role instead? Copy the temporary `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` **and** `AWS_SESSION_TOKEN`. These expire, so refresh them when calls start failing with `ExpiredToken`.
5. **Fill `.env`:**
   ```dotenv
   AWS_ACCESS_KEY_ID=<access-key-id>
   AWS_SECRET_ACCESS_KEY=<secret-access-key>
   AWS_SESSION_TOKEN=
   AWS_REGION_NAME=us-east-1
   ```
   Keep the model IDs from the sample block above, or replace them with models you enabled in step 2.
6. **Check access before starting the stack** (optional, needs the AWS CLI):
   ```bash
   aws bedrock list-foundation-models --region us-east-1 --query "modelSummaries[].modelId" --output text | tr '\t' '\n' | grep -E "claude-haiku-4-5|command-r-plus|nova-2-lite|embed-english-v3"
   ```
7. **Start or restart** with `docker compose up -d agent`, then confirm `GET /health` returns `200`. Upload a sample invoice; `docker compose logs agent | grep "LLM failover"` should show nothing when all primaries are healthy.

**Common errors**

| Error in `docker compose logs agent` | Cause | Fix |
|---|---|---|
| `AccessDeniedException ... don't have access to the model` | Model access not granted in this region | Repeat step 2 in the same region as `AWS_REGION_NAME` |
| `ValidationException ... on-demand throughput isn't supported` | Bare model ID used where an inference profile is required | Use the `us.` / `global.` prefixed IDs from the sample block |
| `UnrecognizedClientException` / `ExpiredToken` | Wrong keys or expired STS session | Re-copy keys, refresh `AWS_SESSION_TOKEN` |
| `ThrottlingException` | Account quota hit | Failover handles it automatically; request a quota increase under **Service Quotas → Amazon Bedrock** for sustained load |

### Setup Steps: Local Ollama Fallback (Optional)

Ollama is used **only** when every Bedrock model fails. Skip this section if you do not need offline continuity.

1. **Choose where Ollama runs:**
   - **Host install:** download from <https://ollama.com/download> (Linux: `curl -fsSL https://ollama.com/install.sh | sh`), then make it listen on all interfaces so the container can reach it: `sudo systemctl edit ollama` → add `Environment="OLLAMA_HOST=0.0.0.0:11434"` → `sudo systemctl restart ollama`.
   - **Bundled container:** `docker compose --profile ollama up -d` (adds an `ollama` service on `audit-net`; this is an opt-in profile and not part of the default 6-container stack).
2. **Set `.env`:**
   ```dotenv
   OLLAMA_API_BASE=http://host.docker.internal:11434   # host install
   # OLLAMA_API_BASE=http://ollama:11434               # bundled profile
   LLM_OLLAMA_TRANSLATION_MODEL=ollama_chat/gemma3:1b-it-q8_0
   LLM_OLLAMA_FALLBACK_MODEL=ollama_chat/qwen3:1.7b
   OLLAMA_EMBEDDING_MODEL=ollama/snowflake-arctic-embed2
   OLLAMA_AUTO_SETUP=true
   OLLAMA_TIMEOUT_SECONDS=240
   ```
3. **Pull the models.** With `OLLAMA_AUTO_SETUP=true`, `agent` pulls missing models in the background on startup (checks for `>= 4.0 GB` free disk and `>= 3.0 GB` RAM pre-flight, and `>= 1.5 GB` free before each model pull; if disk space runs out, it logs a clear warning, skips remaining pulls, and continues smoothly on AWS Bedrock). To pull them yourself:
   ```bash
   ollama pull gemma3:1b-it-q8_0 && ollama pull qwen3:1.7b && ollama pull snowflake-arctic-embed2
   # or, from the repo root:
   python3 -m integrations.ollama_setup
   ```
4. **Verify:** `curl -s http://localhost:11434/api/tags` lists all three models, and `docker compose exec agent python -c "import os,urllib.request;print(urllib.request.urlopen(os.environ['OLLAMA_API_BASE']+'/api/tags').status)"` prints `200`.

To disable the fallback, leave `OLLAMA_API_BASE` empty.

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

### What the 17 Unit Tests Verify

| # | Test Function | What It Checks |
| --- | --- | --- |
| 1 | `test_normalize_model_id` | Bare Bedrock IDs (including future vendors like `deepseek.r1-v1:0`) get prefixed with `bedrock/`; `provider/model` IDs, task aliases (`reasoning`, `fast`), and `"fake"` stay intact. |
| 2 | `test_task_routing_selects_intended_primary_models` | `reasoning`, `translation`, `rag`, `fast`, `auto`, and bare IDs route cleanly to their configured primary models. |
| 3 | `test_chat_cascading_failover_order` | Throttled/down models cascade in exact task priority order across all 3 chat models with zero duplicate retries. |
| 4 | `test_shared_cooldown_skips_unhealthy_deployment_across_tasks` | After repeated failures, Haiku enters cooldown; subsequent `reasoning` calls skip Haiku directly to Command R+, and a `fast` failover also skips the cooled-down Haiku. |
| 5 | `test_embedding_routing_qdrant_strict_and_eval_failover` | `search_document` & `search_query` route to Cohere (1024-dim + `input_type`) and enforce `EMBEDDING_DIM`; `eval` routes to Titan (1536-dim, no `input_type`) and fails over to Cohere (`search_query`, 1024-dim) when Titan is down. |
| 6 | `test_embedding_routing_when_titan_is_primary` | Setting `EMBEDDING_MODEL` to Titan (`EMBEDDING_DIM=1536`) splits 20 documents into bounded batches (`16 + 4`) without sending Cohere's `input_type`. |
| 7 | `test_non_routable_test_model_bypasses_router` | Placeholder models like `"fake-test-model"` bypass the router cleanly without raising provider errors. |
| 8 | `test_all_agents_dispatch_to_expected_bedrock_model_tiers` | Exercises every real agent function (`parse_invoice`, `generate_sql`, `translate_to_english`, `answer_from_context`, `summarize`, `classify_question`, `answer_from_rows`, `rewrite_query`, `GatewayRagasEmbeddings`) and asserts each reaches its intended Bedrock model. |
| 9 | `test_zero_code_extensibility_adding_future_models_via_config_only` | Adds 3 brand-new model IDs (`claude-sonnet-4-5`, `deepseek.r1`, `titan-embed-text-v2`) via settings alone and proves full 5-model chat failover and 3-model eval embedding failover with zero code changes. |
| 10 | `test_parse_json_object_and_llm_output_error_guards` | Verifies `parse_json_object()` tolerates markdown ```` ```json ```` fences and prose wrappers while raising `LLMOutputError` on arrays/malformed/empty completions. |
| 11 | `test_embed_empty_list_and_cohere_batch_splitting` | Verifies `embed([])` returns `[]` with zero API calls and 105 texts split cleanly into Cohere batches of `96 + 9`. |
| 12 | `test_ollama_fallback_strictly_after_all_aws_models_fail_and_task_aligned` | Proves AWS Bedrock models are always tried first, Ollama is never called when any AWS model succeeds, and when all AWS models fail, translation routes to `ollama_chat/gemma3:1b-it-q8_0` while RAG/parsing/fast route to `ollama_chat/qwen3:1.7b` (with `think=False`, cross-Ollama backup, JSON mode, and `api_base`). |
| 13 | `test_ollama_failure_re_raises_original_cloud_error` | Verifies that when both AWS Bedrock and local Ollama fail, the original Bedrock error surfaces clearly for diagnostics. |
| 14 | `test_ollama_auto_setup_support_check_discovery_and_pull` | Verifies `integrations/ollama_setup.py` RAM/disk support checks, endpoint auto-discovery, selective pull of missing models, and graceful skip when Ollama is unavailable. |
| 15 | `test_ollama_embed_fallback_for_qdrant_and_ragas_eval` | Verifies `ollama/snowflake-arctic-embed2` is never called while Bedrock succeeds, activates via LiteLLM Router (`embed:ollama`, Arctic `query: ` prefix for queries/eval, 1024-dim) only after all Bedrock embedding models fail for both Qdrant and RAGAS `GatewayRagasEmbeddings`, and surfaces the original Bedrock error if Ollama is also unreachable. |
| 16 | `test_qdrant_isolated_fallback_collection_and_ollama_setup_embed_pull` | Verifies `vector_store` auto-isolates Ollama fallback vectors in `invoices_ollama_1024` (preventing Cohere↔Arctic vector-space collisions and stale duplicates across Bedrock↔Ollama switches) and `ollama_setup` auto-pulls `snowflake-arctic-embed2`. |
| 17 | `test_multimodal_vision_completion_and_env_example_model_alignment` | Verifies multimodal `complete_vision()` base64 `image_url` routing, `"vision"` alias, input guards, and Spec §7 `.env.example` model defaults (`LLM_REASONING_MODEL`/`LLM_FAST_MODEL`/`LLM_VISION_MODEL` = Nova 2 Lite, `RERANK_MODEL` = Cohere Rerank 3.5). |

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

> **Tip:** Setting `LITELLM_LOCAL_MODEL_COST_MAP=True` (already baked into `core_agents/Dockerfile`) prevents LiteLLM from trying to download remote pricing metadata on import, keeping local test runs fast and offline-friendly. `.gitignore` ignores `*.log` globally so generated test logs stay beside their test scripts without cluttering Git.

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Per-Tenant / Daily Token Budgets** | Token usage and USD cost are tracked in Langfuse/Prometheus, without a hard spend cap. | Add an optional Redis-backed daily token/USD budget guard that degrades cleanly to lower-cost or local Ollama models when exceeded. |
| **Additional Cloud Providers** | Primary routing targets AWS Bedrock with automatic local Ollama fallback. | Document and test optional secondary cloud fallbacks (e.g., Azure OpenAI / Vertex AI) using the existing LiteLLM `LLM_CHAT_FALLBACKS` list. |
| **Prompt Caching Support** | Exact prompt caching is handled via Redis (`llm:{sha256}`). | Enable provider-native prompt caching (AWS Bedrock prompt caching) for static persona/schema prefixes to lower latency and input token cost. |
| **Cross-Collection Embedding Migration** | Bedrock (`invoices`) and Ollama (`invoices_ollama_1024`) write to separate Qdrant collections to avoid mixing embedding spaces. | Add a one-command background sync utility to re-index Ollama-ingested invoices into the primary collection once Bedrock recovers. |
