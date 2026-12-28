# Feature Choices, Rationale & Accuracy Enhancements

> Companion to [`docs/features/`](./). Explains **what** each feature/technology does in the AI Invoice Auditor, **why it was chosen over the alternatives**, and **what enhancements would raise accuracy** in *extraction* and *RAG*.
> Rationale for alternatives is derived from the design decisions in the feature docs; alternatives not named there are marked as "typical alternative".

---

## 1. Feature Inventory & Why Each Was Chosen

### 1.1 Ingestion & Extraction

| Feature | What we use | Why chosen | Alternatives (and why not) |
|---|---|---|---|
| Folder monitor + stability check | `FolderMonitor`, `FILE_STABLE_SECONDS=2.0`, temp-file filter | Prevents reading half-copied PDFs, Office lock files (`~$`), `.part`/`.crdownload` | Raw filesystem events (fire on partial writes → crashes) |
| Duplicate detection | **BLAKE3** content hash (see §1.6) | Content-based: a renamed re-send is still caught; prevents double payment | Filename check (misses renames); SHA-256 (stdlib, equally valid here) |
| Email metadata `.json` first | Sender / subject / language hint | Subject often holds the PO number missing in the PDF; hint helps language detection | Ignoring email context (more `po_missing` cases) |
| PDF text | `pdfplumber` per page (≥25 chars ⇒ text layer) | Exact text, no OCR error, fast | OCR everything (slower, introduces errors on clean PDFs) |
| Scanned pages / PNG | **Tesseract** at 300 DPI, `eng+deu+fra+ita+nld+spa` | Free, local, multilingual, gives word-level confidence → `ocr_confidence` | Cloud OCR (Textract/Vision: more accurate but cost, data leaves infra); LLM vision (hallucination risk on numbers) |
| Mixed PDFs | Page-by-page decision | Handles digital cover + scanned receipt in one file | Whole-file decision (loses text or wastes OCR) |
| DOCX | `python-docx` walking body in reading order | Keeps tables and paragraphs in order, handles merged cells | Converting to PDF then OCR (lossy) |
| Raw text stored once | `audit.invoice_audit.raw_text` | Audit evidence + re-index without re-OCR | Re-processing files each time (slow/costly) |

### 1.2 Language, Translation & Structuring

| Feature | What we use | Why chosen | Alternatives |
|---|---|---|---|
| Language detection | `langdetect` (seeded) after stripping numbers/codes/emails; falls back to email hint | Invoices are mostly numbers → raw detection is unreliable; seeding makes it deterministic | LLM detection (cost, nondeterministic); `fastText`/`lingua` (viable upgrade) |
| English skip | Skip translation if `en` ≥ 0.90 | Saves Bedrock cost/latency | Always translate (waste, risk of altering numbers) |
| Translation | Cohere **Command R+** (failover Haiku 4.5 / Nova 2 Lite), per page | Strong multilingual quality; per-page keeps context small | Google/DeepL API (extra vendor, no confidence signal); one big call (more omissions) |
| Dropped-number guard | Compare numbers before/after, confidence ×0.5 on loss | Money must survive translation; catches silent digit loss | Trusting LLM self-reported confidence only |
| Structured parsing | **Claude Haiku 4.5** + `invoice_parser` persona, "copy values only" | Reliable JSON; fast/cheap; no math done by LLM | Regex/template parsers (break on every vendor layout); layout models like LayoutLM/Donut (need training data) |
| Type coercion | `core_agents/coerce.py` with `Decimal`, 11 date formats, ISO currency | Cents never lost; EU/US number formats handled; bad values become `invalid_fields` instead of crashing | `float` (rounding errors); trusting LLM output types |
| Strict models | Pydantic `extra="forbid"` | Schema drift caught immediately | Free-form dicts |
| Regex fallbacks | PO / vendor_id / currency from text & email | Recovers fields the LLM missed, logged in `extras["derived"]` | LLM retry only |

### 1.3 Validation, HITL & Reporting

| Feature | Why chosen | Alternatives |
|---|---|---|
| Hybrid validation: deterministic `rules.yaml` / `pipeline.yaml` checks + fail-soft LiteLLM semantic review (`data_validator.yaml` & `business_validator.yaml`) | Combines exact, auditable `Decimal` math/tolerances (Layer 1) with LLM semantic anomaly detection over invoice text and ERP snapshots (Layer 2); hard `reject` policies stay deterministic and LLM findings are capped & fail-soft | LLM-only auditor (non-deterministic math hallucinations) or rules-only (misses semantic/description/discount anomalies) |
| Business validation via `mock-erp` HTTP API | Enforces service boundary (agent has no DB access to `erp.*`); mirrors real ERP | Direct DB joins (tight coupling) |
| Never auto-approve on ERP outage (`validation_error`) | Safe failure mode | Treating outage as "pass" |
| HITL with LangGraph `interrupt()` + Postgres checkpoints | Human owns the final decision; pause survives restarts | In-memory waiting / polling flags |
| Append-only corrections overlay | Full audit trail; originals never mutated | Updating rows in place |
| Max 3 review cycles → `auto_rejected` | Prevents infinite loops | Unlimited loops |
| JSON + XSS-safe HTML (Jinja2) + zero-dependency PDF 1.4 (`report_pdf.py`) | Machine-readable JSON + print-ready HTML & monochrome PDF exports (`review` & `document` views) with zero external PDF binaries | Headless browser / WeasyPrint PDF engines (heavy OS dependencies) |

### 1.4 Platform & Infrastructure

| Feature | Why chosen | Alternatives |
|---|---|---|
| **LangGraph** (1 main + 4 subgraphs) + **Google ADK** (`SequentialAgent` & `LoopAgent`) over **A2A Protocol v1.0+** | Combines LangGraph's durable `PostgresSaver` checkpointing, atomic DB writes, and HITL `interrupt()` with authentic Google ADK specialist agents (`adk-validation-agent`, `adk-rag-agent`) communicating via standardized A2A JSON-RPC 2.0 + reflection-gated SSE (`a2a-sdk`, Bearer HMAC/JWT auth, RBAC, durable Postgres `agent.a2a_*` task store, zero new Docker images) | Single-framework monolith (no cross-framework interoperability) or separate micro-containers per agent (adds deployment complexity and exceeds 6-container spec) |
| **FastMCP** Streamable HTTP Tool/Prompt/Resource Plane (`/mcp/v1/*`) | Standardizes tool discovery, per-agent least-privilege role allowlists (`X-Agent-Role`), and dynamic persona/template serving across both LangGraph (`integrations/mcp_client.py`) and Google ADK (`McpToolset`) over Streamable HTTP | Tightly coupled direct Python imports (no role-scoped discovery or cross-framework reuse) |
| **LiteLLM Router** → AWS Bedrock (+ local Ollama fallback) | Per-task model choice, failover, cooldown, config via `.env`, and unified routing for both LangGraph and Google ADK (`BedrockRouterLiteLLMClient` — zero Gemini keys required) | Single model (cost, SPOF); direct SDK per vendor or separate Gemini key for ADK |
| Persona YAML (system role) + task prompts (user role) | Editable without code; mitigates prompt injection from invoice text | Prompts inline in code |
| **PostgreSQL 16**, 3 schemas, 3 roles | System of record; least privilege (`audit_reader`, `erp_service`, `agent_app`); append-only triggers | SQLite (no roles/concurrency); NoSQL (weak for exact sums) |
| **Qdrant** (1024-d cosine, payload filters) | Fast filtered vector search; **derived** index rebuildable from Postgres | pgvector (simpler but less filter/scale tuning); FAISS (no persistence/filtering server); Pinecone (SaaS) |
| **Redis 7** (ephemeral, LRU 256 MB, generation counter) | Instant repeat answers, zero LLM cost; one counter invalidates all stale answers | No cache; Redis with persistence (unneeded—disposable) |
| Streamlit UI | Fast to build review/Q&A dashboards | React SPA (more effort) |
| Docker Compose (6 services) | One-command reproducible deploy, no secrets in images | Manual installs |

### 1.5 RAG / Q&A Design

| Feature | Why chosen | Alternatives |
|---|---|---|
| **Hybrid router: SQL vs Hybrid RAG** | Vector search cannot count/sum exactly; SQL cannot read narratives | RAG-only (wrong totals); SQL-only (no explanations) |
| Regex shortcut → LLM router (Nova 2 Lite) → fallback `rag` | Zero-cost for obvious cases; cheap model for ambiguous | LLM always (cost/latency) |
| Text-to-SQL (Haiku 4.5) with **2-layer guard** (regex whitelist + `audit_reader` read-only role, 5 s timeout, `LIMIT 200`) | Defence in depth against destructive/leaky SQL | Trusting the LLM; only app-level checks |
| **Hybrid SQL + RAG context injection** (`sql_tool.fetch_structured_context`) | Enriches entity-targeted and broad analytical-explanatory RAG queries with verified read-only Postgres rows (status, totals, discrepancies, line items, feedback) | Pure vector-only RAG (misses broad cross-invoice totals or exact ERP figures) |
| Two enriched doc types per invoice (`invoice` + `report`) + **contextual headers with `status`** | "Why was X flagged?" is answered by the report (with ERP snapshot, invoice vs ERP values, reviewer feedback); prepending `[Invoice ... | PO ... | Status ...]` to every chunk prevents context loss | Indexing raw invoice text only without per-chunk headers |
| Contextual chunking 800/120 `RecursiveCharacterTextSplitter`, deterministic `uuid5` IDs | Idempotent re-index, no duplicates, self-contained chunks | Fixed-size splitting without headers; random IDs |
| **Hybrid Dense + Official Qdrant BM25 (`fastembed` `Qdrant/bm25`) RRF search** + **auto entity extraction & metadata filtering** | Official Okapi BM25 with Snowball stemming + Qdrant `Modifier.IDF` fused via `Fusion.RRF` alongside 1024-d Cohere Embed v3 semantics; pre-warmed offline in Docker (`~56 KB` cache) | Dense-only cosine search (confuses similar IDs across invoices) |
| Dedup + score-gated optional Cohere Rerank + diversity cap (`top_k=12 → 5`, `min_dense_score=0.20`, `min_rerank_score=0.15`) | Filters irrelevant noise, prevents single-invoice crowding, improves precision | Unfiltered top-k cosine order only |
| Generation by **Command R+** with strict entity separation, invoice-detail attribution (no `[n]` brackets), ≤250-word limit, `NOT_FOUND` short-circuit | Prevents cross-invoice conflation and produces clean executive prose referencing invoice no./PO/vendor/status; zero LLM calls when no evidence exists | General chat prompt without entity-separation rules |
| **RAGAS triad** reflection over exact `context_chunks` (faithfulness ≥0.70, context relevance ≥0.50, answer relevancy ≥0.70) + score-aware query rewrite (max 2 attempts) | Evaluates the exact evidence passed to the generator and feeds failed metrics into query rewriting; low-confidence answers flagged and not cached | Grading raw un-reranked chunks or skipping evaluation |

### 1.6 Choice Review (checked against the code and core design requirements)

| Choice | Verified in | Verdict |
|---|---|---|
| **BLAKE3 file checksum** | `core_agents/files.py::blake3_file` (`update_mmap`, `max_threads=AUTO`), `blake3==1.0.11`; stored in `file_checksum VARCHAR(64)`; partial unique index `ux_invoice_checksum_active` | The core design only requires "a content checksum"; BLAKE3 is the team's choice. Valid and collision-safe, but **not required**: dedup is not a security feature, so SHA-256 (`hashlib`, no extra dependency) would work identically and fits the same 64-char column. BLAKE3's real benefit is speed on large files (mmap + SIMD), which is minor at the 50 MB cap. Keep it, but state honestly: *chosen for speed, not necessity.* |
| **SHA-256 for Redis keys** | `integrations/cache.py::make_key` | Fine for a cache key. Note the project uses two hash algorithms (BLAKE3 files, SHA-256 cache keys); acceptable because the purposes are unrelated, but one could be standardised to drop the extra dependency. |
| Dedup ignores failed rows | `find_active_by_checksum` (`status <> 'failed'`) | Good: failed files can be retried. |
| Hash-before-validation order | size check (`0 < size <= MAX_FILE_SIZE_MB`) before hashing | Good: avoids hashing junk/oversized files. |
| Qdrant cosine distance, size = `EMBEDDING_DIM` | `integrations/vector_store.py` | Matches Cohere Embed v3 (1024-d); cosine is the standard metric for these embeddings. |
| `RecursiveCharacterTextSplitter` 800/120 | `core_agents/rag_agents/chunking.py`, `config/pipeline.yaml` | Reasonable default but untuned; invoice text is short, so 800 chars often yields 1–3 chunks per document. Tune with a golden Q&A set. |
| Rerank optional, falls back to vector order | `rag.py::rerank_and_build_context` | Safe design, but reranking is **off unless `RERANK_MODEL` is set**, so default accuracy relies on raw cosine order. |

**Limitation of the checksum choice:** a content hash only catches *byte-identical* files. The same invoice re-scanned, re-exported, or converted PDF→PNG gets a different hash and is processed twice. Enhancement: add a second, semantic duplicate check on `(vendor_id, invoice_no, total, invoice_date)` after structuring and route matches to `manual_review`.

> Note: `.env.example` is excluded by the organisation's content policy, so the individual Bedrock model IDs were taken from the feature docs and not verified against that file.

---

## 2. Enhancements to Raise Accuracy

### 2.1 Extraction accuracy

**OCR / document reading**
1. **Image preprocessing before Tesseract**: deskew, denoise, binarize (Otsu/adaptive), upscale small text, remove borders. Typically the largest single OCR gain.
2. **Per-page language-specific OCR**: detect script first, then run the single matching pack instead of `eng+deu+fra+ita+nld+spa` (combined packs raise confusion on digits/accents).
3. **Table-aware extraction**: use `pdfplumber.extract_tables()` / layout analysis (or Docling / Unstructured / PaddleOCR PP-Structure) for line-item tables, so columns (qty, unit price, total) are not flattened into text.
4. **Second-opinion OCR**: when `ocr_confidence < 60`, retry with a stronger engine (AWS Textract or a vision LLM) and keep the higher-confidence result; flag disagreements on numbers.
5. **Per-field confidence**: use Tesseract word confidence for amounts/dates and route low-confidence fields to review rather than the whole document.

**Structuring**
6. **Constrained / schema-enforced output** (tool-use JSON schema on Bedrock) instead of free JSON + retry.
7. **Few-shot examples per vendor/country** in `invoice_parser.yaml`, and a vendor-specific template cache for recurring suppliers.
8. **Self-consistency cross-checks**: ask for extraction twice (or with two models) and compare; disagreements → `manual_review`. Add arithmetic-driven repair (e.g., if `qty × price ≠ total`, try swapping likely misread digits).
9. **Grounding check**: verify every extracted value (amount, PO, date) actually appears in the source text; reject hallucinated values.
10. **Use `corrections` as a learning set**: log human corrections (`audit.human_feedback`) as an evaluation dataset and few-shot source; track field-level accuracy per vendor.
11. **Language/translation**: replace `langdetect` with `lingua`/fastText; extract from the original text *and* translation and reconcile numbers; compare per-page numbers with a stricter check (currency symbols, dates).
12. **Golden test set + metrics**: build 50–100 labelled invoices and track field-level precision/recall, exact-match on totals, and OCR CER/WER in CI.

### 2.2 RAG accuracy

**Implemented enhancements**
- **Hybrid search (Qdrant Dense + Official `Qdrant/bm25` via `fastembed` + RRF)** (`integrations/vector_store.py`): fuses exact Okapi BM25 + Qdrant `Modifier.IDF` matches (`RE-2025-004`, `PO-1004`, `SKU-302`) with 1024-d semantic vectors.
- **Contextual chunking with status & enriched reports** (`core_agents/rag_agents/chunking.py`): prepends `[Invoice ... | PO ... | Vendor ... | File ... | Status ... | Source ...]` to every chunk and indexes structured discrepancy values, ERP PO snapshots, and reviewer feedback.
- **Auto entity extraction & smart metadata filters** (`core_agents/rag_agents/rag.py`, `sql_tool.py`): extracts invoice/PO/vendor/SKU/file/status cues and scopes Qdrant automatically.
- **Relevance score gating, diversity cap & exact RAGAS grading** (`workflows/query/nodes.py`, `config/pipeline.yaml`): drops low-similarity/low-rerank chunks, evaluates RAGAS strictly against the augmented `context_chunks`, and passes failed scores to `rewrite_query`.
- **Entity-separation grounding & hybrid SQL+RAG context injection** (`prompts/rag_answer.md`, `sql_tool.py`): prevents cross-invoice conflation and injects verified Postgres records for entity-specific and broad analytical-explanatory queries.

**Remaining future enhancements**
1. **Default Bedrock reranker in production `.env`**: enable `RERANK_MODEL=bedrock/cohere.rerank-v3-5:0` across all deployments.
2. **Query transformations**: multi-query expansion / HyDE for vague prose questions.
3. **Embedding fit**: evaluate multilingual embeddings (`cohere.embed-multilingual-v3`) when mixed-language entity names appear.
4. **Few-shot Text-to-SQL** with example question→SQL pairs and empty-result self-check.
5. **Golden Q&A dataset & feedback loop**: build a labelled Q&A benchmark, add thumbs up/down in Streamlit, and tune thresholds empirically; add observability (Langfuse/Phoenix).

### 2.3 Suggested priority

| Priority | Enhancement | Effort | Expected impact |
|---|---|---|---|
| 1 | Image preprocessing + table-aware extraction | Low–Med | High (extraction) |
| 2 | Golden dataset + automated accuracy metrics | Med | High (enables everything else) |
| 3 | Hybrid (dense + BM25) search + metadata filters | Med | High (RAG retrieval) |
| 4 | Contextual / structure-aware chunking | Low | Med–High |
| 5 | Schema-constrained LLM output + grounding check | Low | Med–High |
| 6 | Reranker on by default, larger candidate pool | Low | Medium |
| 7 | Few-shot Text-to-SQL + result validation | Low | Medium |
| 8 | Second-opinion OCR for low-confidence scans | Med | Medium |

---

## 3. Summary

The design deliberately **separates what must be exact from what benefits from semantic reasoning**: deterministic parsing, `Decimal` money, rule-based arithmetic/tolerance checks, and read-only SQL remain authoritative for everything financial; LLMs read, translate, perform additive fail-soft semantic review in both Data and Business Validation, explain, and summarize—wrapped by guards (dropped-number check, action clamping & `max_findings` cap, SQL guard, RAGAS reflection, human approval). The most valuable next steps are better inputs (OCR preprocessing, table extraction), better retrieval (hybrid search, contextual chunks, reranking), and a measured golden dataset to prove each improvement.
