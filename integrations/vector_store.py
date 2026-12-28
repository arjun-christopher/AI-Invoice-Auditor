"""Qdrant access with hybrid dense + Official Qdrant BM25 (fastembed `Qdrant/bm25`) RRF search.

Qdrant is a DERIVED store: POST /admin/reindex rebuilds it from Postgres
(no re-extraction).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastembed import SparseTextEmbedding
from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from config.config import get_settings
from core_agents.domain import IndexChunk, RetrievedChunk
from integrations import llm as _llm_gateway

log = logging.getLogger(__name__)

BM25_MODEL = "Qdrant/bm25"
SPARSE_VECTOR_NAME = "bm25"
PAYLOAD_INDEXES = (
    "invoice_id",
    "source_type",
    "vendor",
    "vendor_lower",
    "language",
    "invoice_no",
    "po_number",
    "vendor_id",
    "file_name",
    "status",
)
UPSERT_BATCH = 128

_bm25_lock = threading.Lock()


@lru_cache(maxsize=1)
def get_bm25_model() -> SparseTextEmbedding:
    """Load and cache the official Qdrant BM25 sparse model (`Qdrant/bm25`) via fastembed.

    Uses ``FASTEMBED_CACHE_PATH`` (pre-warmed inside the Docker image) with
    ``local_files_only=True`` first so non-root containers start offline with zero
    network fetches or write permissions required; falls back to downloading into
    the cache directory when running in a fresh local environment.
    """
    cache_dir = (os.environ.get("FASTEMBED_CACHE_PATH") or "").strip() or None
    if cache_dir and Path(cache_dir).is_dir() and any(Path(cache_dir).iterdir()):
        try:
            return SparseTextEmbedding(
                model_name=BM25_MODEL,
                cache_dir=cache_dir,
                local_files_only=True,
            )
        except Exception as exc:  # noqa: BLE001 - fall back to online fetch if cache incomplete
            log.debug("fastembed offline cache load failed, fetching %s: %s", BM25_MODEL, exc)
    return SparseTextEmbedding(model_name=BM25_MODEL, cache_dir=cache_dir)


def _to_qdrant_sparse(emb: Any) -> qm.SparseVector:
    """Convert a fastembed sparse embedding into a Qdrant ``SparseVector`` of int/float lists."""
    indices = emb.indices.tolist() if hasattr(emb.indices, "tolist") else list(emb.indices)
    values = emb.values.tolist() if hasattr(emb.values, "tolist") else list(emb.values)
    return qm.SparseVector(
        indices=[int(i) for i in indices],
        values=[float(v) for v in values],
    )


def embed_bm25_documents(texts: list[str]) -> list[qm.SparseVector]:
    """Encode document chunks with Official Qdrant BM25 (`Qdrant/bm25`)."""
    if not texts:
        return []
    with _bm25_lock:
        model = get_bm25_model()
        raw = list(model.embed([t or "" for t in texts]))
    return [_to_qdrant_sparse(v) for v in raw]


def embed_bm25_query(text: str) -> qm.SparseVector:
    """Encode a search query with Official Qdrant BM25 (`Qdrant/bm25`)."""
    if not text or not text.strip():
        return qm.SparseVector(indices=[], values=[])
    with _bm25_lock:
        model = get_bm25_model()
        raw = next(model.query_embed([text]))
    return _to_qdrant_sparse(raw)


@lru_cache
def get_client() -> QdrantClient:
    """Return a cached ``QdrantClient`` for ``QDRANT_URL`` (or ``:memory:`` in tests)."""
    url = get_settings().QDRANT_URL
    if url == ":memory:":                       # tests only
        return QdrantClient(location=":memory:")
    return QdrantClient(url=url, timeout=10)


def _collection() -> str:
    """Return the configured primary Qdrant collection name."""
    return get_settings().QDRANT_COLLECTION


def _is_ollama_embed_model(model: str | None) -> bool:
    """Return ``True`` if ``model`` uses an ``ollama/`` or ``ollama_chat/`` prefix."""
    return bool(model and model.strip().lower().startswith(("ollama/", "ollama_chat/")))


def _collection_for_dim(dim: int | None, *, embed_model: str | None = None) -> str:
    """Resolve canonical Qdrant collection for primary cloud embeddings, or an isolated
    fallback collection (e.g. ``invoices_ollama_1024``) when vectors come from a local
    Ollama embedding fallback (or a different dimension) so vector spaces never collide.
    """
    primary = _collection()
    if dim is None:
        return primary
    if _is_ollama_embed_model(embed_model) or dim != get_settings().EMBEDDING_DIM:
        return f"{primary}_ollama_{dim}"
    return primary


def _managed_collections(client: QdrantClient) -> list[str]:
    """Return existing Qdrant collections owned by this app (primary + any _ollama_<dim> fallback)."""
    primary = _collection()
    prefix = f"{primary}_ollama_"
    try:
        cols = [c.name for c in client.get_collections().collections]
    except Exception:  # noqa: BLE001
        return [primary]
    return [name for name in cols if name == primary or name.startswith(prefix)]


def _collection_has_sparse(client: QdrantClient | None = None, collection_name: str | None = None) -> bool:
    """Return ``True`` if ``collection_name`` is configured with the ``bm25`` sparse vector."""
    c = client or get_client()
    name = collection_name or _collection()
    try:
        info = c.get_collection(name)
        sparse = getattr(info.config.params, "sparse_vectors", None) or {}
        return SPARSE_VECTOR_NAME in sparse
    except Exception:  # noqa: BLE001
        return False


def _create_hybrid_collection(client: QdrantClient, dim: int, collection_name: str | None = None) -> None:
    """Create a Qdrant collection with COSINE dense vectors of size ``dim`` and IDF BM25 sparse vectors."""
    name = collection_name or _collection()
    sparse_cfg = {SPARSE_VECTOR_NAME: qm.SparseVectorParams(modifier=qm.Modifier.IDF)}
    client.create_collection(
        name,
        vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE),
        sparse_vectors_config=sparse_cfg,
    )


def _ensure_payload_indexes(client: QdrantClient, collection_name: str | None = None) -> None:
    """Create keyword payload indexes for every field in ``PAYLOAD_INDEXES``, ignoring duplicates."""
    name = collection_name or _collection()
    for field in PAYLOAD_INDEXES:
        try:
            client.create_payload_index(
                name,
                field_name=field,
                field_schema=qm.PayloadSchemaType.KEYWORD,
            )
        except Exception as exc:  # noqa: BLE001 - already exists / not supported in local mode
            log.debug("payload index %s (%s): %s", field, name, exc)


def _ensure_fallback_collection(client: QdrantClient, name: str, dim: int) -> None:
    """Lazily create an isolated hybrid dense+BM25 collection for Ollama fallback vectors."""
    if not client.collection_exists(name):
        log.info(
            "creating isolated fallback qdrant collection %s (dim=%s, hybrid sparse=%s)",
            name, dim, SPARSE_VECTOR_NAME,
        )
        _create_hybrid_collection(client, dim, collection_name=name)
        _ensure_payload_indexes(client, collection_name=name)


def ensure_collection() -> None:
    """Idempotent. Refuses to start if the existing collection has another
    vector size (changing EMBEDDING_MODEL needs a new collection + reindex).
    Configures both unnamed COSINE dense vectors and named IDF sparse vectors
    for hybrid RRF search.
    """
    s = get_settings()
    client = get_client()
    if client.collection_exists(_collection()):
        info = client.get_collection(_collection())
        vectors = info.config.params.vectors
        size = vectors.size if isinstance(vectors, qm.VectorParams) else None
        if size is not None and size != s.EMBEDDING_DIM:
            raise RuntimeError(f"Qdrant collection {_collection()!r} has dim {size}, EMBEDDING_DIM is "
                               f"{s.EMBEDDING_DIM}. Set a new QDRANT_COLLECTION and POST /admin/reindex.")
        existing_sparse = getattr(info.config.params, "sparse_vectors", None) or {}
        if SPARSE_VECTOR_NAME not in existing_sparse:
            points_count = int(getattr(info, "points_count", 0) or 0)
            if points_count == 0:
                log.info(
                    "recreating empty legacy qdrant collection %s with hybrid sparse=%s",
                    _collection(), SPARSE_VECTOR_NAME,
                )
                client.delete_collection(_collection())
                _create_hybrid_collection(client, s.EMBEDDING_DIM)
            else:
                log.warning(
                    "legacy qdrant collection %s lacks sparse vector %r (dense-only fallback); "
                    "run POST /admin/reindex to upgrade collection and enable hybrid BM25",
                    _collection(), SPARSE_VECTOR_NAME,
                )
    else:
        log.info("creating qdrant collection %s (dim=%s, hybrid sparse=%s)",
                 _collection(), s.EMBEDDING_DIM, SPARSE_VECTOR_NAME)
        _create_hybrid_collection(client, s.EMBEDDING_DIM)
    _ensure_payload_indexes(client)


def recreate_collection_if_missing_sparse() -> bool:
    """Upgrade a legacy dense-only collection in-place before a full reindex.

    Qdrant does not allow adding a brand-new sparse vector name via
    ``update_collection`` on an existing collection, so a full reindex
    (``POST /admin/reindex`` without an ``invoice_id``) deletes and recreates
    the collection with ``bm25`` IDF sparse vectors before repopulating all
    points from Postgres.
    """
    s = get_settings()
    client = get_client()
    if not client.collection_exists(_collection()):
        ensure_collection()
        return True
    info = client.get_collection(_collection())
    existing_sparse = getattr(info.config.params, "sparse_vectors", None) or {}
    if SPARSE_VECTOR_NAME in existing_sparse:
        return False
    log.info(
        "upgrading legacy qdrant collection %s to hybrid dense + %s (recreating before full reindex)",
        _collection(), SPARSE_VECTOR_NAME,
    )
    client.delete_collection(_collection())
    _create_hybrid_collection(client, s.EMBEDDING_DIM)
    _ensure_payload_indexes(client)
    return True


def _invoice_filter(invoice_id: str) -> qm.Filter:
    """Build a Qdrant filter matching points with ``invoice_id`` equal to the given value."""
    return qm.Filter(must=[qm.FieldCondition(key="invoice_id", match=qm.MatchValue(value=invoice_id))])


def _build_query_filter(
    *,
    invoice_id: str | None = None,
    invoice_ids: list[str] | None = None,
    vendor: str | None = None,
    invoice_no: str | None = None,
    invoice_nos: list[str] | None = None,
    po_number: str | None = None,
    po_numbers: list[str] | None = None,
    vendor_id: str | None = None,
    vendor_ids: list[str] | None = None,
    file_names: list[str] | None = None,
    source_type: str | None = None,
    language: str | None = None,
    status: str | None = None,
) -> qm.Filter | None:
    """Build a composite Qdrant metadata filter from optional entity and attribute constraints.

    Combines single-field conditions with ``must``, case-insensitive vendor and
    language matches with ``should``, and multi-entity lists into an OR clause.
    Returns ``None`` when no constraints are provided.
    """
    must: list[Any] = []
    if invoice_id:
        must.append(qm.FieldCondition(key="invoice_id", match=qm.MatchValue(value=invoice_id)))
    elif invoice_ids:
        uniq = list(dict.fromkeys(i for i in invoice_ids if i))
        if len(uniq) == 1:
            must.append(qm.FieldCondition(key="invoice_id", match=qm.MatchValue(value=uniq[0])))
        elif uniq:
            must.append(qm.FieldCondition(key="invoice_id", match=qm.MatchAny(any=uniq)))
    if vendor:
        v_clean = vendor.strip()
        if v_clean:
            must.append(qm.Filter(should=[
                qm.FieldCondition(key="vendor_lower", match=qm.MatchValue(value=v_clean.lower())),
                qm.FieldCondition(key="vendor", match=qm.MatchValue(value=v_clean)),
            ]))
    if invoice_no:
        must.append(qm.FieldCondition(key="invoice_no", match=qm.MatchValue(value=invoice_no)))
    if po_number:
        must.append(qm.FieldCondition(key="po_number", match=qm.MatchValue(value=po_number)))
    if vendor_id:
        must.append(qm.FieldCondition(key="vendor_id", match=qm.MatchValue(value=vendor_id)))
    # Multi-entity OR filter (e.g. follow-up referencing multiple invoices / POs / filenames)
    multi_should: list[Any] = []
    if invoice_nos:
        uniq_inv = list(dict.fromkeys(x for x in invoice_nos if x))
        if uniq_inv:
            multi_should.append(qm.FieldCondition(key="invoice_no", match=qm.MatchAny(any=uniq_inv)))
    if po_numbers:
        uniq_po = list(dict.fromkeys(x for x in po_numbers if x))
        if uniq_po:
            multi_should.append(qm.FieldCondition(key="po_number", match=qm.MatchAny(any=uniq_po)))
    if vendor_ids:
        uniq_vid = list(dict.fromkeys(x for x in vendor_ids if x))
        if uniq_vid:
            multi_should.append(qm.FieldCondition(key="vendor_id", match=qm.MatchAny(any=uniq_vid)))
    if file_names:
        uniq_fn = list(dict.fromkeys(x for x in file_names if x))
        if uniq_fn:
            multi_should.append(qm.FieldCondition(key="file_name", match=qm.MatchAny(any=uniq_fn)))
    if len(multi_should) == 1:
        must.append(multi_should[0])
    elif multi_should:
        must.append(qm.Filter(should=multi_should))
    if source_type:
        must.append(qm.FieldCondition(key="source_type", match=qm.MatchValue(value=source_type)))
    if language:
        lang_clean = language.strip()
        if lang_clean:
            lang_low = lang_clean.lower()
            if lang_low != lang_clean:
                must.append(qm.Filter(should=[
                    qm.FieldCondition(key="language", match=qm.MatchValue(value=lang_low)),
                    qm.FieldCondition(key="language", match=qm.MatchValue(value=lang_clean)),
                ]))
            else:
                must.append(qm.FieldCondition(key="language", match=qm.MatchValue(value=lang_low)))
    if status:
        must.append(qm.FieldCondition(key="status", match=qm.MatchValue(value=status)))
    return qm.Filter(must=must) if must else None


def replace_invoice_points(
    invoice_id: str,
    chunks: list[IndexChunk],
    vectors: list[list[float]],
    *,
    embed_model: str | None = None,
) -> int:
    """Delete all points of the invoice, then upsert the new ones (a corrected
    invoice can produce fewer chunks than before)."""
    if len(chunks) != len(vectors):
        raise ValueError("chunks and vectors differ in length")
    t0 = time.perf_counter()
    client = get_client()
    vec_dim = len(vectors[0]) if vectors else None
    resolved_model = embed_model if embed_model is not None else _llm_gateway.last_embed_model()
    target_coll = _collection_for_dim(vec_dim, embed_model=resolved_model)
    if target_coll != _collection() and vec_dim is not None:
        _ensure_fallback_collection(client, target_coll, vec_dim)

    use_sparse = _collection_has_sparse(client, target_coll)
    sparse_vecs: list[qm.SparseVector] | None = None
    if use_sparse and chunks:
        try:
            sparse_vecs = embed_bm25_documents([c.chunk_text for c in chunks])
        except Exception as exc:  # noqa: BLE001 - degrade gracefully to dense-only upsert
            log.warning("fastembed BM25 document embedding failed, upserting dense-only: %s", exc)
            sparse_vecs = None

    # Remove prior points for this invoice across all managed collections so switching
    # between Bedrock and Ollama fallback never leaves stale duplicates.
    inv_sel = qm.FilterSelector(filter=_invoice_filter(invoice_id))
    for existing_coll in _managed_collections(client):
        client.delete(existing_coll, points_selector=inv_sel, wait=True)

    points: list[qm.PointStruct] = []
    for idx, (c, v) in enumerate(zip(chunks, vectors, strict=True)):
        vec_payload: Any = (
            {"": v, SPARSE_VECTOR_NAME: sparse_vecs[idx]} if sparse_vecs is not None else v
        )
        points.append(qm.PointStruct(
            id=str(c.point_id),
            vector=vec_payload,
            payload={
                "invoice_id": c.invoice_id,
                "chunk_text": c.chunk_text,
                "source_type": c.source_type.value,
                "vendor": c.vendor,
                "vendor_lower": c.vendor.lower() if c.vendor else None,
                "language": c.language,
                "chunk_no": c.chunk_no,
                "invoice_no": c.invoice_no,
                "po_number": c.po_number,
                "vendor_id": c.vendor_id,
                "file_name": c.file_name,
                "status": c.status,
            },
        ))
    for i in range(0, len(points), UPSERT_BATCH):
        client.upsert(target_coll, points=points[i:i + UPSERT_BATCH], wait=True)
    log.info(
        "event=qdrant_upsert invoice_id=%s collection=%s points=%d dim=%s sparse=%s duration_ms=%.1f",
        invoice_id, target_coll, len(points), vec_dim, sparse_vecs is not None, (time.perf_counter() - t0) * 1000.0,
    )
    return len(points)


def _to_retrieved(points: list[Any]) -> list[RetrievedChunk]:
    """Convert raw Qdrant scored points into ``RetrievedChunk`` domain models."""
    return [
        RetrievedChunk(
            point_id=str(p.id),
            score=float(p.score),
            text=p.payload.get("chunk_text", ""),
            invoice_id=p.payload.get("invoice_id", ""),
            source_type=p.payload.get("source_type", "invoice"),
            vendor=p.payload.get("vendor"),
            language=p.payload.get("language"),
            invoice_no=p.payload.get("invoice_no"),
            po_number=p.payload.get("po_number"),
            vendor_id=p.payload.get("vendor_id"),
            file_name=p.payload.get("file_name"),
            status=p.payload.get("status"),
        )
        for p in points
    ]


def search(
    vector: list[float] | None,
    *,
    top_k: int,
    query_text: str | None = None,
    invoice_id: str | None = None,
    invoice_ids: list[str] | None = None,
    vendor: str | None = None,
    invoice_no: str | None = None,
    invoice_nos: list[str] | None = None,
    po_number: str | None = None,
    po_numbers: list[str] | None = None,
    vendor_id: str | None = None,
    vendor_ids: list[str] | None = None,
    file_names: list[str] | None = None,
    source_type: str | None = None,
    language: str | None = None,
    status: str | None = None,
    score_threshold: float | None = None,
    hybrid: bool = True,
    embed_model: str | None = None,
) -> list[RetrievedChunk]:
    """Search Qdrant chunks using hybrid dense + BM25 RRF, dense-only, or sparse-only retrieval.

    Routes queries to the collection matching ``vector`` dimensions and
    ``embed_model``. Falls back from hybrid RRF to dense search on failure, and
    to BM25 sparse search on the primary collection when an isolated Ollama
    fallback collection does not exist or yields zero hits.
    """
    t0 = time.perf_counter()
    client = get_client()
    qfilter = _build_query_filter(
        invoice_id=invoice_id,
        invoice_ids=invoice_ids,
        vendor=vendor,
        invoice_no=invoice_no,
        invoice_nos=invoice_nos,
        po_number=po_number,
        po_numbers=po_numbers,
        vendor_id=vendor_id,
        vendor_ids=vendor_ids,
        file_names=file_names,
        source_type=source_type,
        language=language,
        status=status,
    )
    vec_dim = len(vector) if vector is not None else None
    resolved_model = embed_model if embed_model is not None else _llm_gateway.last_embed_model()
    target_coll = _collection_for_dim(vec_dim, embed_model=resolved_model)
    primary_coll = _collection()

    # If dense query came from an Ollama fallback dimension whose isolated collection does not
    # yet exist, degrade cleanly to BM25 sparse search on the primary collection so previously
    # Bedrock-indexed invoices remain searchable.
    if target_coll != primary_coll and not client.collection_exists(target_coll):
        vector = None
        target_coll = primary_coll

    sparse: qm.SparseVector | None = None
    if (hybrid or vector is None) and query_text and _collection_has_sparse(client, target_coll):
        try:
            sparse = embed_bm25_query(query_text)
        except Exception as exc:  # noqa: BLE001 - fall back to dense search cleanly
            log.warning("fastembed BM25 query embedding failed: %s", exc)
            sparse = None

    # Dense embedding unavailable (e.g., Bedrock embedding outage) -> offline BM25 sparse search
    if vector is None:
        if sparse and sparse.indices:
            result = client.query_points(
                target_coll,
                query=sparse,
                using=SPARSE_VECTOR_NAME,
                limit=top_k,
                query_filter=qfilter,
                with_payload=True,
            )
            hits = _to_retrieved(result.points)
            top_score = max((h.score for h in hits), default=0.0)
            log.info(
                "event=qdrant_search mode=sparse collection=%s top_k=%d hits=%d top_score=%.4f filtered=%s duration_ms=%.1f",
                target_coll, top_k, len(hits), top_score, qfilter is not None, (time.perf_counter() - t0) * 1000.0,
            )
            return hits
        log.info(
            "event=qdrant_search mode=none collection=%s top_k=%d hits=0 filtered=%s duration_ms=%.1f",
            target_coll, top_k, qfilter is not None, (time.perf_counter() - t0) * 1000.0,
        )
        return []

    # Hybrid dense + BM25 prefetch fused with Reciprocal Rank Fusion (RRF)
    hits: list[RetrievedChunk] = []
    search_mode = "dense"
    if sparse and sparse.indices:
        prefetch_limit = max(top_k * 2, 16)
        try:
            result = client.query_points(
                target_coll,
                prefetch=[
                    qm.Prefetch(
                        query=vector,
                        filter=qfilter,
                        limit=prefetch_limit,
                        score_threshold=score_threshold,
                    ),
                    qm.Prefetch(
                        query=sparse,
                        using=SPARSE_VECTOR_NAME,
                        filter=qfilter,
                        limit=prefetch_limit,
                    ),
                ],
                query=qm.FusionQuery(fusion=qm.Fusion.RRF),
                limit=top_k,
                with_payload=True,
            )
            hits = _to_retrieved(result.points)
            if hits:
                search_mode = "hybrid_rrf"
        except Exception as exc:  # noqa: BLE001 - fall back to dense search cleanly
            log.warning("hybrid RRF search failed, falling back to dense search: %s", exc)

    # Dense-only fallback when sparse is unavailable or hybrid RRF returned nothing
    if not hits:
        result = client.query_points(
            target_coll,
            query=vector,
            limit=top_k,
            query_filter=qfilter,
            score_threshold=score_threshold,
            with_payload=True,
        )
        hits = _to_retrieved(result.points)
        search_mode = "dense"

    # Safety net: if querying an isolated fallback collection returned 0 hits while older points
    # exist in the primary collection, run BM25 sparse lookup on primary so nothing is invisible.
    if not hits and target_coll != primary_coll and sparse and sparse.indices and client.collection_exists(primary_coll):
        if _collection_has_sparse(client, primary_coll):
            res_primary = client.query_points(
                primary_coll,
                query=sparse,
                using=SPARSE_VECTOR_NAME,
                limit=top_k,
                query_filter=qfilter,
                with_payload=True,
            )
            hits = _to_retrieved(res_primary.points)
            search_mode = "primary_sparse_fallback"
    top_score = max((h.score for h in hits), default=0.0)
    log.info(
        "event=qdrant_search mode=%s collection=%s top_k=%d hits=%d top_score=%.4f filtered=%s duration_ms=%.1f",
        search_mode, target_coll, top_k, len(hits), top_score, qfilter is not None, (time.perf_counter() - t0) * 1000.0,
    )
    return hits


def count_points(invoice_id: str | None = None) -> int:
    """Return the exact point count across all managed Qdrant collections, optionally per invoice."""
    client = get_client()
    flt = _invoice_filter(invoice_id) if invoice_id else None
    cols = _managed_collections(client)
    if not cols:
        return client.count(_collection(), count_filter=flt, exact=True).count
    return sum(client.count(c, count_filter=flt, exact=True).count for c in cols)
