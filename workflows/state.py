"""LangGraph state schemas.

How the pieces fit:
  * Each subgraph has its own TypedDict (IngestionState, ValidationState,
    IndexingState, QueryState). A subgraph only reads/writes its own keys.
  * MainState is the union. When a compiled subgraph is added as a node of
    the main graph, LangGraph passes the shared keys in and copies the
    subgraph's final values back out, matched by key NAME. So a key must have
    the SAME name and type everywhere it appears.
  * NO reducers on shared keys. A subgraph returns its whole final state to
    the parent, so an `operator.add` reducer on a shared list would append
    the list to itself (duplicates). Nodes extend lists explicitly instead:
    ``{"errors": [*state.get("errors", []), new]}``.
  * Values are JSON-compatible only (see core_agents/domain.py docstring).

total=False: every key is optional; nodes must use state.get(...) for keys
an earlier node may not have set.
"""
from __future__ import annotations

from typing import Any, Literal, TypedDict

Mode = Literal["ingest", "revalidate", "query"]
QueryRoute = Literal["sql", "rag", "assistant"]


class ErrorRecord(TypedDict):
    """Structured failure entry captured by a guarded node (step, exception type, message, UTC timestamp)."""

    step: str
    error_type: str
    message: str
    at: str                     # ISO-8601 UTC


class FileInfo(TypedDict, total=False):
    """Disk and content metadata describing an ingested invoice file."""

    path: str                   # absolute path inside the container (current location)
    name: str                   # original file name
    ext: str                    # ".pdf" | ".docx" | ".png" | ".txt"
    file_type: str              # FileType value
    size_bytes: int
    checksum: str               # blake3 hex


# ------------------------------------------------------------------ common
class CommonState(TypedDict, total=False):
    """Base keys shared across invoice-processing subgraphs (identifiers, status, and error history)."""

    invoice_id: str             # UUID string, created by the runner before the graph starts
    graph_thread_id: str        # LangGraph thread driving this invoice
    status: str                 # InvoiceStatus value
    failed_step: str | None
    errors: list[ErrorRecord]


# ------------------------------------------------------------------ subgraph 1: ingestion
class IngestionState(CommonState, total=False):
    """State for the ingestion subgraph: file intake, OCR, guardrails, translation, and extraction."""

    file: FileInfo
    email_metadata: dict[str, Any] | None   # EmailMetadata (json mode) or None
    duplicate_of: str | None            # invoice_id of the earlier, already-audited invoice
    raw_text: str
    sanitized_text: str                 # transient guardrail-sanitized copy for LLM; raw_text stays immutable
    guardrail_findings: list[dict[str, Any]]  # RAI detections persisted into extracted.extras["guardrails"]
    extraction_method: str
    ocr_confidence: float | None
    page_count: int | None
    source_language: str                # ISO 639-1
    language_confidence: float
    translated_text: str | None         # None when no translation was needed
    translation_confidence: float | None
    translation_model: str | None
    english_text: str                   # raw_text or translated_text: what downstream reads
    extracted: dict[str, Any]           # ExtractedInvoice (json mode). Never modified after ingestion.


# ------------------------------------------------------------------ subgraph 2: validation + HITL
class ValidationState(CommonState, total=False):
    """State schema for validation and HITL review, tracking corrections, discrepancies, reports, and decisions."""

    # inputs (from ingestion, or loaded from Postgres in revalidate mode)
    extracted: dict[str, Any]
    english_text: str
    source_language: str
    translation_confidence: float | None
    ocr_confidence: float | None
    extraction_method: str

    corrections: list[dict[str, Any]]   # StoredCorrection list, oldest first, from human_feedback
    effective: dict[str, Any]           # extracted + corrections applied (ExtractedInvoice json)

    data_discrepancies: list[dict[str, Any]]   # Discrepancy list from rules.yaml checks
    erp_discrepancies: list[dict[str, Any]]    # Discrepancy list from ERP comparison
    erp_snapshot: dict[str, Any]               # PO / vendor / SKU records used, kept for the report

    system_recommendation: str          # Recommendation value
    recommendation_reasons: list[str]
    report: dict[str, Any]              # ReportMeta (json mode) of the latest report

    review_cycle: int                   # manual-review loops done in THIS run (0..max)
    human_decision: dict[str, Any] | None   # HumanDecision (json mode) from the last resume
    final_decision: str | None          # FinalDecision value
    final_decision_reason: str | None
    a2a_validation_bundle: dict[str, Any] | None   # verified ADK A2A validation+report bundle (cleared after commit)


# ------------------------------------------------------------------ subgraph 3: RAG indexing
class IndexingState(CommonState, total=False):
    """State schema for the RAG indexing subgraph recording vector indexing status and indexed point count."""

    # the indexing subgraph reads everything it needs from Postgres
    # (repositories.load_for_indexing), so main flow and reindex behave the same
    index_status: str                   # "indexed" | "index_failed"
    indexed_points: int


# ------------------------------------------------------------------ subgraph 4: query (RAG / SQL)
class QueryState(TypedDict, total=False):
    """State for the RAG/SQL query subgraph: routing, caching, retrieval, synthesis, and reflection."""

    question: str
    original_question: str
    was_contextualized: bool
    chat_history: list[dict[str, str]]
    filter_invoice_id: str | None
    filter_vendor: str | None
    cache_key: str
    cache_hit: bool
    llm_cache_hit: bool
    route: QueryRoute
    route_reason: str
    sql: str | None
    sql_rows: list[dict[str, Any]]
    sql_error: str | None
    search_query: str                   # may be rewritten by the reflection loop
    retrieved: list[dict[str, Any]]     # RetrievedChunk list
    sql_context: dict[str, Any] | None  # optional verified Postgres context injected into RAG
    context: str
    context_chunks: list[str]           # exact reranked (+ SQL) texts passed to generate & RAGAS reflect
    rag_prompt: str | None
    citations: list[dict[str, Any]]
    answer: str
    answer_source: Literal["cache", "sql", "rag", "assistant"]
    reflection_scores: dict[str, float]
    reflection_passed: bool
    generation_attempts: int
    low_confidence: bool
    grounding_passed: bool
    guardrail_blocked: bool
    query_status: str                   # "ok" | "failed"
    query_errors: list[ErrorRecord]


# ------------------------------------------------------------------ main graph
class MainState(IngestionState, ValidationState, IndexingState, QueryState, total=False):
    """Top-level union state combining all subgraph schemas plus execution ``mode`` and revalidation metadata."""

    mode: Mode
    revalidate_reason: str | None
    revalidate_requested_by: str | None
