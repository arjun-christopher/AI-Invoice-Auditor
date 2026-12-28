# Qdrant Vector Store Guide (Derived RAG Index)

> **Audience:** Written for anyone—including non-technical reviewers, finance stakeholders, and engineers. It explains in plain English how Qdrant enables meaning-based search across invoices and audit reports, what metadata tags are attached to every indexed paragraph so searches can focus on one invoice or vendor, why Qdrant is strictly a **derived store** that can always be rebuilt from PostgreSQL without re-running OCR or translation, and how both in-memory and live container tests verify every behavior.

---

## 1. What This Service Does (in Plain English)

PostgreSQL is unbeatable for exact structured questions (*"How many invoices from Germany totaled more than 1,000 EUR?"*). But what if a finance manager asks an open-ended question like:
- *"Why was the HafenLogistik invoice flagged for manual review?"*
- *"Which supplier billed us for extra freight charges that weren't on the purchase order?"*

Exact SQL filters cannot easily search narrative explanations. That is where **Qdrant** (`qdrant/qdrant:v1.17.1`, port `6333`, backed by named Docker volume `qdrant_data`) comes in.

Think of Qdrant as a **meaning-based library index card catalog**:
- When an invoice finishes human review, the agent breaks its English text and final audit report into small overlapping paragraphs (**chunks**) and asks AWS Bedrock (`cohere.embed-english-v3`) to convert each paragraph into a **1,024-number coordinate** (a vector) representing its meaning.
- When a user asks a question, the question is converted into a 1,024-number coordinate too, and Qdrant finds the chunks whose coordinates point in the closest direction (**Cosine Similarity**).
- **Crucial Architecture Rule — Qdrant Is Derived:** Qdrant is *never* the primary system of record—PostgreSQL is. Even if `qdrant_data` were completely wiped, clicking **"Rebuild Search Index"** in the **Audit Assistant** page sidebar (or calling `POST /admin/reindex`) re-chunks and re-embeds directly from saved PostgreSQL text with **zero re-OCR and zero re-translation**.

---

## 2. Where Everything Lives in the Project

```text
.
├── integrations/
│   └── vector_store.py               # get_client, ensure_collection, replace_invoice_points, search, count_points
├── core_agents/rag_agents/
│   ├── chunking.py                   # Builds dual invoice + report text documents and deterministic uuid5 IndexChunks
│   └── rag.py                        # retrieve() embeds query ("search_query") -> vector_store.search() -> optional rerank
├── workflows/
│   └── indexing/nodes.py             # load_for_indexing -> build_chunks -> embed_chunks -> upsert_vectors -> mark_indexed
├── api/routes/
│   └── routes.py                     # POST /admin/reindex & GET /admin/index-stats
├── compose.yaml                      # qdrant/qdrant:v1.17.1 + named volume qdrant_data + /readyz healthcheck
└── tests/
    ├── unit/
    │   ├── test_qdrant_store.py      # 5 unit tests using real QdrantClient(location=":memory:")
    │   └── test_qdrant_store.log     # Grouped log
    └── integration/
        ├── test_qdrant_live.py       # 3 live tests against running Qdrant :6333 (uses isolated temp collection)
        └── test_qdrant_live.log      # Grouped log
```

---

## 3. Indexing & Hybrid Filtered Retrieval Flow

```mermaid
flowchart LR
    PG[("PostgreSQL 16\naudit.invoice_audit\n+ audit.reports\n+ human_feedback")] -->|"load_for_indexing()"| CHUNK["chunking.py\nContextual headers (+status)\nDual 'invoice' & 'report' docs"]
    CHUNK -->|"embed(search_document)\n+ fastembed Qdrant/bm25"| EMB["Cohere Embed v3 (1,024-dim)\n+ Official Qdrant/bm25 Sparse"]
    EMB -->|"1. Delete old points for invoice_id\n2. Upsert dense + bm25 in batches of 128"| QD[("Qdrant v1.17.1 (:6333)\nCollection: invoices\nDense COSINE + Sparse IDF ('bm25')\n10 Keyword Payload Indexes")]

    Q["User Question\n(+ auto-extracted IDs / filters)"] -->|"embed(search_query)\n+ fastembed Qdrant/bm25"| QEMB["Dense Query Vector\n+ BM25 Sparse Query"]
    QEMB -->|"Prefetch (dense + bm25)\n-> Fusion.RRF (top_k=12)"| QD
    QD -->|"Ranked RetrievedChunks\n+ metadata citations"| RAG["RAG Augmentation, SQL Context\n& RAGAS Reflection"]
```

---

## 4. Detailed Script Walkthrough (`integrations/vector_store.py`)

### A. Client Initialization (`get_client`)
- Cached via `@lru_cache`.
- Reads `get_settings().QDRANT_URL`:
  - In Docker: connects to `http://qdrant:6333` with a `10s` timeout.
  - In offline unit tests: if `QDRANT_URL == ":memory:"`, returns `QdrantClient(location=":memory:")`—letting unit tests run the **real** Qdrant client API, hybrid RRF fusion, filters, and cosine math without needing a live container!

### B. Startup Collection Setup, Sparse BM25/IDF Upgrade & Dimension Safety Guard (`ensure_collection`)
Called during fail-fast startup in `main.py → lifespan`:
1. **If the collection already exists:**
   - Checks `config.params.vectors.size` against `settings.EMBEDDING_DIM`. On mismatch, raises a loud `RuntimeError` preventing silent vector-shape crashes at query time.
   - Checks whether the named sparse vector `"bm25"` (`Modifier.IDF`) is configured; if upgrading a legacy collection, automatically calls `update_collection(..., sparse_vectors_config=...)` (degrading cleanly to dense-only search if unsupported).
2. **If the collection does not exist:** Creates it with unnamed `qm.VectorParams(size=EMBEDDING_DIM, distance=COSINE)` AND `sparse_vectors_config={"bm25": qm.SparseVectorParams(modifier=qm.Modifier.IDF)}`.
3. **Payload Indexes:** Creates `KEYWORD` payload indexes on all 10 filterable metadata fields:
   `PAYLOAD_INDEXES = ("invoice_id", "source_type", "vendor", "vendor_lower", "language", "invoice_no", "po_number", "vendor_id", "file_name", "status")`.

### C. Required Spec 6.3 + Enriched Metadata Payload (Stored on Every Vector Point)

| Payload Field | Type | Indexed? | Example Value | Why It Is Stored |
|---|---|---|---|---|
| `invoice_id` | Keyword (`str`) | **Yes** | `"a41c...9f2"` | Enables exact per-invoice / multi-invoice Q&A filtering AND clean deletion before re-indexing. |
| `source_type` | Keyword (`str`) | **Yes** | `"invoice"` or `"report"` | Distinguishes raw translated invoice text from AI validation report summaries. |
| `vendor` / `vendor_lower` | Keyword (`str`) | **Yes** | `"HafenLogistik GmbH"` / `"hafenlogistik gmbh"` | Enables case-insensitive vendor-scoped filtering from the Audit Assistant sidebar or queries. |
| `language` | Keyword (`str`) | **Yes** | `"de"` | Preserves source document language for audit traceability and multilingual reporting. |
| `invoice_no` | Keyword (`str`) | **Yes** | `"RE-2025-004"` | Auto-extracted exact invoice number filtering and citations. |
| `po_number` | Keyword (`str`) | **Yes** | `"PO-1004"` | Auto-extracted Purchase Order filtering and context labeling. |
| `vendor_id` | Keyword (`str`) | **Yes** | `"VEND-004"` | Auto-extracted ERP vendor code filtering. |
| `file_name` | Keyword (`str`) | **Yes** | `"INV_DE_004.pdf"` | Filename-based lookup and traceability. |
| `status` | Keyword (`str`) | **Yes** | `"approved"`, `"rejected"` | Included in every chunk's contextual header and filterable in Qdrant. |
| `chunk_text` | Text (`str`) | Stored | `"[Invoice RE-2025-004 | ... | Status approved | Source report]\n..."` | Contextualized chunk text passed to RAG generation and citations. |
| `chunk_no` | Integer (`int`) | Stored | `0`, `1`, `2` | Order of the chunk within its source document. |

### D. Shrink-Safe, Batched Hybrid Re-Indexing (`replace_invoice_points`, `embed_bm25_documents`)
What happens when a reviewer corrects an invoice and re-validates it, and the updated version produces **1 chunk instead of 3**?
- `replace_invoice_points(invoice_id, chunks, vectors)` prevents ghost vectors cleanly:
  1. Guards `if len(chunks) != len(vectors): raise ValueError(...)`.
  2. **Deletes ALL existing points** matching `invoice_id` (`wait=True`).
  3. Encodes all chunk texts in one batch via **Official Qdrant BM25 (`fastembed` `SparseTextEmbedding("Qdrant/bm25")`)** (`embed_bm25_documents()`), loading strictly offline from the pre-warmed `FASTEMBED_CACHE_PATH` inside Docker (Snowball stemming, stopword filtering, and Okapi BM25 term saturation + length normalization; Qdrant's `Modifier.IDF` applies exact collection-wide IDF).
  4. **Upserts in batches of `UPSERT_BATCH = 128`** (`wait=True`) with both the unnamed dense vector and named `"bm25"` sparse vector so very large multi-page invoices never hit HTTP payload limits.

### E. Hybrid Dense + Official Qdrant BM25 RRF Retrieval & Counting (`search`, `count_points`)
- **`search(vector, top_k, query_text=None, ..., score_threshold=None, hybrid=True)`:**
  - Supports filtering by `invoice_id`, `invoice_ids` (`MatchAny`), case-insensitive `vendor`, `invoice_no`, `po_number`, `vendor_id`, `file_names`, `source_type`, `language`, and `status`.
  - When `hybrid=True` and `query_text` is provided (and the collection supports `"bm25"`), encodes the query via `embed_bm25_query()` (`Qdrant/bm25` `query_embed`) and runs Qdrant **Prefetch + Reciprocal Rank Fusion (`Fusion.RRF`)** combining dense cosine search (gated by `score_threshold`) with Official Qdrant BM25 sparse search. Falls back cleanly to dense-only search on legacy collections or errors.
  - When `vector is None` (e.g., AWS Bedrock `embed:search_query` outage), runs **offline `Qdrant/bm25` sparse-only search** (`using="bm25"`) against indexed points (or returns `[]` cleanly if no sparse terms/vectors are available) without corrupting the 1,024-dim dense vector space.
- **`count_points(invoice_id=None)`:** Returns exact point count (`exact=True`) for the entire collection (displayed in the **Audit Assistant → Sidebar → Search Index** expander via `GET /admin/index-stats`) or for one specific invoice.

---

## 5. Configuration & Edge-Case Handling

### `.env` Variables — Sample Values & How to Fill Each

| Environment Variable / Setting | Default | Sample `.env` Value | What It Is For & How to Fill It |
|---|---|---|---|
| `QDRANT_URL` | `http://qdrant:6333` | `http://qdrant:6333` *(Compose)* / `http://127.0.0.1:6333` *(host)* | **Qdrant HTTP endpoint.** Set automatically to `http://qdrant:6333` inside `compose.yaml` (never use `localhost` inside containers; unit tests use `:memory:`). |
| `QDRANT_COLLECTION` | `invoices` | `invoices` | **Active Qdrant collection name.** Keep `invoices` by default; change to a fresh name (e.g. `invoices_titan_1536`) whenever switching to an embedding model with a different dimension, then run `POST /admin/reindex`. |
| `EMBEDDING_MODEL` | *(required)* | `bedrock/cohere.embed-english-v3` | **Primary dense embedding model** used for indexing (`search_document`) and querying (`search_query`). |
| `EMBEDDING_DIM` | `1024` | `1024` *(Cohere)* or `1536` *(Titan v1)* | **Vector size verified at startup** by `ensure_collection()`. Must exactly match the output dimension of `EMBEDDING_MODEL`. |
| `OLLAMA_EMBEDDING_MODEL` | `""` | `ollama/snowflake-arctic-embed2` | **Optional local 1024-dim multilingual fallback embedding model.** Automatically indexes into an isolated `<QDRANT_COLLECTION>_ollama_1024` collection so it never clashes with Bedrock Cohere vectors. |
| `rag.chunk_size` / `rag.chunk_overlap` | `800` / `120` chars | `800` / `120` *(in `config/pipeline.yaml`)* | Contextual chunk window size and overlap. |
| `rag.top_k` / `rag.rerank_top_n` | `12` / `5` | `12` / `5` *(in `config/pipeline.yaml`)* | Hybrid retrieval depth before optional Bedrock reranking. |
| `rag.hybrid_search` / `rag.min_dense_score` | `true` / `0.20` | `true` / `0.20` *(in `config/pipeline.yaml`)* | Enables Dense+BM25 RRF fusion and global cosine similarity floor. |

**Sample `.env` Block:**
```dotenv
QDRANT_COLLECTION=invoices
EMBEDDING_MODEL=bedrock/cohere.embed-english-v3
EMBEDDING_DIM=1024
OLLAMA_EMBEDDING_MODEL=ollama/snowflake-arctic-embed2
```

| Edge Case / Failure Scenario | Exact System Behavior |
|---|---|
| `EMBEDDING_DIM` changed without switching `QDRANT_COLLECTION` | `ensure_collection()` stops startup with a clear `RuntimeError` explaining how to switch collections and run `POST /admin/reindex`. |
| Existing collection created before sparse `"bm25"` vector existed | `ensure_collection()` upgrades it in-place via `update_collection()` (or falls back gracefully to dense-only search if unsupported); `POST /admin/reindex` backfills `Qdrant/bm25` sparse vectors. |
| Corrected invoice shrinks from 3 chunks down to 1 | `replace_invoice_points()` deletes all old points for `invoice_id` first → `count_points(invoice_id)` drops cleanly `3 → 1` with zero stale chunks! |
| Massive invoice produces `> 128` chunks (e.g., 140 chunks) | Automatically splits into `128 + 12` batched `upsert` calls (`UPSERT_BATCH = 128`). |
| `qdrant_data` volume deleted (`down -v`) or corrupted | PostgreSQL still holds 100% of extracted/translated text and reports; clicking **Rebuild Search Index** (`POST /admin/reindex`) restores Qdrant completely. |
| Dense query embedding (`embed:search_query`) fails during Bedrock outage | `core_agents/rag_agents/rag.py → retrieve()` catches the embedding error and passes `vector=None` to `vector_store.search()`, falling back to offline `Qdrant/bm25` sparse search plus read-only PostgreSQL SQL context (`fetch_sql_context`). |
| Qdrant temporarily unreachable during indexing | Invoice final decision is already committed in PostgreSQL; `index_status` is set to `'index_failed'` so it can be re-indexed later without losing the approval! |

### Structured Log Collection & Index Telemetry (`logs/qdrant/`)
- Qdrant emits collection, storage, and `actix_web` HTTP logs to container stdout/stderr (Spec 8.1).
- On `docker compose up -d`, `integrations/log_collector.py` automatically strips ANSI escapes and ASCII banners, suppresses routine `200 OK` `/readyz` probes, condenses vector HTTP requests with latency (`duration_ms`), and records read-only collection health telemetry (`readyz`, `collections`, `status`, `points`, `segments`) in real time into **`logs/qdrant/<YYYY-MM-DD_HH-MM-SS>.log`** and **`logs/system/<YYYY-MM-DD_HH-MM-SS>.log`** (see [Logging & Real-Time Observability](logging_and_observability.md)).

---

## 6. Automated Tests & Grouped Logs

- **Offline Unit Suite (8 tests, real `:memory:` Qdrant engine):** [tests/unit/test_qdrant_store.py](../../tests/unit/test_qdrant_store.py) → [tests/unit/test_qdrant_store.log](../../tests/unit/test_qdrant_store.log)
- **Live Qdrant Container Suite (3 tests against `:6333`):** [tests/integration/test_qdrant_live.py](../../tests/integration/test_qdrant_live.py) → [tests/integration/test_qdrant_live.log](../../tests/integration/test_qdrant_live.log)

### Complete Test Coverage Table

| Suite | # | Test Function | What It Verifies |
|---|---|---|---|
| Unit | 1 | `test_ensure_collection_idempotent_and_dimension_guard` | Creates collection with `Distance.COSINE` + sparse `bm25` IDF, confirms idempotent second call, and proves `EMBEDDING_DIM` mismatch raises `RuntimeError`. |
| Unit | 2 | `test_replace_invoice_points_stores_required_payload_and_shrinks_cleanly` | Confirms all required payload fields are persisted and shrinking an invoice from 3 chunks to 1 leaves exact count `1` (zero ghosts). |
| Unit | 3 | `test_replace_invoice_points_rejects_mismatched_lengths` | Verifies mismatched `len(chunks) != len(vectors)` raises `ValueError`. |
| Unit | 4 | `test_search_filtering_by_invoice_id_vendor_and_similarity_ranking` | Tests unfiltered cosine ranking, `invoice_id` filter isolation, `vendor` filter isolation, and exact `count_points()`. |
| Unit | 5 | `test_replace_invoice_points_handles_large_batches_over_128` | Upserts `140` points (`> UPSERT_BATCH = 128`) and verifies exact stored count `140`. |
| Unit | 6 | `test_hybrid_rrf_search_metadata_filters_and_score_threshold` | Proves hybrid Dense + Official `Qdrant/bm25` RRF ranks exact invoice/discrepancy matches first even with identical dense vectors, verifies case-insensitive `vendor`/`language` plus `source_type`/`po_number`/`status` filters, and verifies `score_threshold` noise gating. |
| Unit | 7 | `test_sparse_only_bm25_search_when_dense_vector_unavailable` | Verifies `search(None, query_text=...)` falls back to offline `Qdrant/bm25` sparse-only search (and returns `[]` cleanly when `query_text` is empty) when dense query embeddings are unavailable. |
| Live | 1 | `test_qdrant_collection_payload_indexes_and_dim_guard` | Creates an isolated temp collection on live Qdrant `:6333`, confirms sparse `bm25` vector + expanded keyword payload indexes (`invoice_id`, `language`, `source_type`, `vendor`, `invoice_no`, `po_number`, `vendor_id`, `status`), and triggers live dim guard. |
| Live | 2 | `test_qdrant_chunk_upsert_filtered_search_and_shrink_replace` | Runs real `chunking.py` → `replace_invoice_points()` → filtered `search()` → shrink replace (`2 → 1` points) on live Qdrant. |
| Live | 3 | `test_qdrant_live_readyz_endpoint` | Confirms `GET http://127.0.0.1:6333/readyz` returns HTTP `200 'all shards are ready'`. |

### Real Log Excerpt from `tests/integration/test_qdrant_live.log`

```text
2026-11-20 04:55:32 | INFO    | test_qdrant_live | === START: Live Qdrant Vector Store Integration Tests ===
2026-11-20 04:55:32 | INFO    | test_qdrant_live | --- [1/3] Live Qdrant collection creation, payload indexes, and EMBEDDING_DIM guard ---
2026-11-20 04:55:32 | INFO    | integrations.vector_store | creating qdrant collection test_invoices_live_54bbd0d5 (dim=8)
2026-11-20 04:55:32 | INFO    | test_qdrant_live |   collection=test_invoices_live_54bbd0d5 | dim=8 | payload_indexes=['invoice_id', 'language', 'source_type', 'vendor']
2026-11-20 04:55:32 | INFO    | test_qdrant_live | PASS [1/3]: Live Qdrant collection, keyword payload indexes, and dim guard verified
2026-11-20 04:55:32 | INFO    | test_qdrant_live | --- [2/3] Live Qdrant chunking -> upsert -> filtered search -> shrink replace ---
2026-11-20 04:55:32 | INFO    | test_qdrant_live |   inv1 points: 2 -> 1 | total=3
2026-11-20 04:55:32 | INFO    | test_qdrant_live | PASS [2/3]: Live Qdrant upsert, payload filtering, and shrink-replace verified
2026-11-20 04:55:32 | INFO    | test_qdrant_live | --- [3/3] Live Qdrant /readyz HTTP readiness check ---
2026-11-20 04:55:32 | INFO    | test_qdrant_live |   GET http://127.0.0.1:6333/readyz -> 200 'all shards are ready'
```

### Manual Verification & Copy-Paste Commands

| URL | Method | Purpose |
|---|---|---|
| `http://localhost:6333/readyz` · `/healthz` | `GET` | Qdrant readiness & liveness HTTP probes (`200 all shards are ready`) |
| `http://localhost:6333/collections` | `GET` | List all Qdrant collections (e.g. `invoices`, `invoices_ollama_1024`) |
| `http://localhost:6333/collections/invoices` | `GET` | Inspect dense vector dimension, sparse BM25 config, point count & 10 keyword payload indexes |
| `http://localhost:6333/dashboard` | `GET` | Built-in Qdrant Web UI for inspecting collections & stored invoice chunk payloads |
| `http://localhost:8000/admin/index-stats` | `GET` | Agent-reported Qdrant collection point count |

```bash
# Health, collection list & hybrid index schema/point counts
curl -s http://localhost:6333/readyz && echo
curl -s http://localhost:6333/collections | python3 -m json.tool
curl -s http://localhost:6333/collections/invoices | python3 -m json.tool
curl -s http://localhost:8000/admin/index-stats | python3 -m json.tool
```

### How to Run Automated Tests

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_qdrant_store.py tests/integration/test_qdrant_live.py -v
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **API Key Auth & TLS** | Qdrant runs without an API key or TLS over the internal container network. | Enable `QDRANT__SERVICE__API_KEY` + HTTPS when deploying Qdrant outside a single private bridge network. |
| **Collection Snapshots & Backup** | Index is rebuildable from PostgreSQL via `POST /admin/reindex`, which requires re-embedding all documents. | Schedule Qdrant collection snapshots to object storage for fast recovery on large (>100k chunk) deployments. |
| **Scalar Quantization & HNSW Tuning** | Uses default float32 dense vectors and default HNSW parameters. | Enable `int8` scalar quantization and tunable `hnsw_ef` search params to cut RAM usage by ~4x at scale. |
| **Multi-Tenant Partitioning** | Single collection (`invoices`) shared across all uploaded documents. | Add a `tenant_id` keyword payload index (`is_tenant=true`) to isolate organizations cleanly inside one collection. |
