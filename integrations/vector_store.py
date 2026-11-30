"""Qdrant access with hybrid dense + Official Qdrant BM25 (fastembed `Qdrant/bm25`) RRF search.

Qdrant is a DERIVED store: POST /admin/reindex rebuilds it from Postgres
(no re-extraction).
"""
from __future__ import annotations

import logging
import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastembed import SparseTextEmbedding
from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from config.config import get_settings
from agents.domain import IndexChunk, RetrievedChunk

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
    url = get_settings().QDRANT_URL
    if url == ":memory:":                       # tests only
        return QdrantClient(location=":memory:")
    return QdrantClient(url=url, timeout=10)


def _collection() -> str:
    return get_settings().QDRANT_COLLECTION


def _collection_has_sparse(client: QdrantClient | None = None) -> bool:
    c = client or get_client()
    try:
        info = c.get_collection(_collection())
        sparse = getattr(info.config.params, "sparse_vectors", None) or {}
        return SPARSE_VECTOR_NAME in sparse
    except Exception:  # noqa: BLE001
        return False


def _create_hybrid_collection(client: QdrantClient, dim: int) -> None:
    sparse_cfg = {SPARSE_VECTOR_NAME: qm.SparseVectorParams(modifier=qm.Modifier.IDF)}
    client.create_collection(
        _collection(),
        vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE),
        sparse_vectors_config=sparse_cfg,
    )


def _ensure_payload_indexes(client: QdrantClient) -> None:
    for field in PAYLOAD_INDEXES:
        try:
            client.create_payload_index(
                _collection(),
                field_name=field,
                field_schema=qm.PayloadSchemaType.KEYWORD,
            )
        except Exception as exc:  # noqa: BLE001 - already exists / not supported in local mode
            log.debug("payload index %s: %s", field, exc)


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
    status: str | None = None,
) -> qm.Filter | None:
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
    if status:
        must.append(qm.FieldCondition(key="status", match=qm.MatchValue(value=status)))
    return qm.Filter(must=must) if must else None


def replace_invoice_points(invoice_id: str, chunks: list[IndexChunk], vectors: list[list[float]]) -> int:
    """Delete all points of the invoice, then upsert the new ones (a corrected
    invoice can produce fewer chunks than before)."""
    if len(chunks) != len(vectors):
        raise ValueError("chunks and vectors differ in length")
    client = get_client()
    use_sparse = _collection_has_sparse(client)
    sparse_vecs: list[qm.SparseVector] | None = None
    if use_sparse and chunks:
        try:
            sparse_vecs = embed_bm25_documents([c.chunk_text for c in chunks])
        except Exception as exc:  # noqa: BLE001 - degrade gracefully to dense-only upsert
            log.warning("fastembed BM25 document embedding failed, upserting dense-only: %s", exc)
            sparse_vecs = None
    client.delete(_collection(), points_selector=qm.FilterSelector(filter=_invoice_filter(invoice_id)), wait=True)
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
        client.upsert(_collection(), points=points[i:i + UPSERT_BATCH], wait=True)
    return len(points)


def _to_retrieved(points: list[Any]) -> list[RetrievedChunk]:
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
    vector: list[float],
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
    status: str | None = None,
    score_threshold: float | None = None,
    hybrid: bool = True,
) -> list[RetrievedChunk]:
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
        status=status,
    )
    sparse: qm.SparseVector | None = None
    if hybrid and query_text and _collection_has_sparse(client):
        try:
            sparse = embed_bm25_query(query_text)
        except Exception as exc:  # noqa: BLE001 - fall back to dense search cleanly
            log.warning("fastembed BM25 query embedding failed, falling back to dense search: %s", exc)
            sparse = None
    if sparse and sparse.indices:
        prefetch_limit = max(top_k * 2, 16)
        try:
            result = client.query_points(
                _collection(),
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
            return _to_retrieved(result.points)
        except Exception as exc:  # noqa: BLE001 - fall back to dense search cleanly
            log.warning("hybrid RRF search failed, falling back to dense search: %s", exc)

    result = client.query_points(
        _collection(),
        query=vector,
        limit=top_k,
        query_filter=qfilter,
        score_threshold=score_threshold,
        with_payload=True,
    )
    return _to_retrieved(result.points)


def count_points(invoice_id: str | None = None) -> int:
    return get_client().count(_collection(), count_filter=_invoice_filter(invoice_id) if invoice_id else None,
                              exact=True).count
