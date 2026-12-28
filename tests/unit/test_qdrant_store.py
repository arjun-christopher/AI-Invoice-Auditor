"""Unit tests for the Qdrant Vector Store integration (Spec 6.3).

Uses Qdrant's real local in-memory engine (QdrantClient(location=":memory:"))
so real cosine similarity search, real payload filtering, real upsert/delete
selectors, and real collection dimension checks execute deterministically.

Verifies:
  1. ensure_collection() creates collection with COSINE distance & EMBEDDING_DIM,
     is idempotent, and raises RuntimeError on dimension mismatch.
  2. replace_invoice_points() stores full required payload fields (invoice_id,
     chunk_text, source_type, vendor, language, chunk_no, invoice_no), rejects
     chunk/vector length mismatch, and handles >128 point batches.
  3. Re-indexing an invoice deletes old points before upserting so fewer chunks
     after a correction leave zero stale vectors.
  4. search() supports unfiltered cosine retrieval, invoice_id filtering,
     vendor filtering, combined filtering, and distinguishes invoice vs report.
  5. count_points() returns exact total and per-invoice point counts.

Grouped log output: tests/unit/test_qdrant_store.log
"""
from __future__ import annotations

import logging
import uuid

import pytest

from core_agents.domain import IndexChunk, SourceType
from config.config import get_settings
from integrations import vector_store
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_qdrant_store")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture Qdrant vector store test logs into a per-module log file."""
    with capture_logs_to(__file__, logger_names=("test_qdrant_store", "integrations.vector_store")) as path:
        log.info("=== START: Qdrant Vector Store Unit Tests ===")
        yield path
        log.info("=== END: Qdrant Vector Store Unit Tests ===")


@pytest.fixture
def qdrant_mem(monkeypatch: pytest.MonkeyPatch):
    """Configure an isolated in-memory Qdrant collection with 8-dim vectors for each test."""
    s = get_settings()
    monkeypatch.setattr(s, "QDRANT_URL", ":memory:")
    monkeypatch.setattr(s, "QDRANT_COLLECTION", "test_invoices")
    monkeypatch.setattr(s, "EMBEDDING_DIM", 8)
    vector_store.get_client.cache_clear()
    vector_store.ensure_collection()
    yield s
    vector_store.get_client.cache_clear()


def _chunk(inv_id: str, chunk_no: int, text: str, *, source: SourceType = SourceType.INVOICE,
           vendor: str = "HafenLogistik GmbH", lang: str = "de", inv_no: str = "RE-2025-004") -> IndexChunk:
    """Build an ``IndexChunk`` with a deterministic UUIDv5 point ID for vector store tests."""
    return IndexChunk(
        point_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"{inv_id}:{source.value}:{chunk_no}"),
        invoice_id=inv_id,
        chunk_text=text,
        source_type=source,
        vendor=vendor,
        language=lang,
        chunk_no=chunk_no,
        invoice_no=inv_no,
    )


def test_ensure_collection_idempotent_and_dimension_guard(qdrant_mem, monkeypatch: pytest.MonkeyPatch):
    """Verify ``ensure_collection()`` creates the collection, is idempotent, and guards vector size.

    Checks initial vector dimensionality, repeats creation without error, then changes
    ``EMBEDDING_DIM`` to 16 and asserts ``RuntimeError`` is raised.
    """
    log.info("--- [1/5] ensure_collection() creation, idempotency, and EMBEDDING_DIM mismatch guard ---")
    client = vector_store.get_client()
    assert client.collection_exists("test_invoices")
    info = client.get_collection("test_invoices")
    log.info("  collection='test_invoices' | dim=%s | distance=%s",
             info.config.params.vectors.size, info.config.params.vectors.distance)
    assert info.config.params.vectors.size == 8

    # Idempotent second call
    vector_store.ensure_collection()

    # Wrong EMBEDDING_DIM -> RuntimeError explaining reindex
    monkeypatch.setattr(qdrant_mem, "EMBEDDING_DIM", 16)
    with pytest.raises(RuntimeError, match="EMBEDDING_DIM"):
        vector_store.ensure_collection()
    log.info("PASS [1/5]: Collection creation, idempotency, and dimension mismatch guard verified")


def test_replace_invoice_points_stores_required_payload_and_shrinks_cleanly(qdrant_mem):
    """Verify ``replace_invoice_points()`` persists required metadata and deletes stale chunks.

    Indexes 3 chunks, verifies payload fields via ``search()``, then replaces the same invoice
    with 1 chunk and confirms total point count shrinks to 1.
    """
    log.info("--- [2/5] replace_invoice_points() stores full Spec 6.3 payload and removes stale chunks on shrink ---")
    inv_id = "11111111-1111-1111-1111-111111111111"
    chunks_v1 = [
        _chunk(inv_id, 0, "Invoice text chunk 0", source=SourceType.INVOICE),
        _chunk(inv_id, 1, "Invoice text chunk 1", source=SourceType.INVOICE),
        _chunk(inv_id, 0, "Report summary chunk 0", source=SourceType.REPORT),
    ]
    vecs_v1 = [
        [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.8, 0.2, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    ]
    written1 = vector_store.replace_invoice_points(inv_id, chunks_v1, vecs_v1)
    assert written1 == 3 and vector_store.count_points(inv_id) == 3

    # Verify all required payload fields came back intact on search
    hits = vector_store.search([0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=1, invoice_id=inv_id)
    assert len(hits) == 1
    assert hits[0].source_type == SourceType.REPORT
    assert hits[0].vendor == "HafenLogistik GmbH"
    assert hits[0].language == "de"
    assert hits[0].invoice_no == "RE-2025-004"
    assert hits[0].text == "Report summary chunk 0"

    # Replace with only 1 chunk -> previous 3 points deleted, count shrinks to 1
    chunks_v2 = [_chunk(inv_id, 0, "Corrected concise report", source=SourceType.REPORT)]
    written2 = vector_store.replace_invoice_points(inv_id, chunks_v2, [[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]])
    log.info("  v1_points=%d -> v2_points=%d | count_after_replace=%d",
             written1, written2, vector_store.count_points(inv_id))
    assert written2 == 1 and vector_store.count_points(inv_id) == 1
    log.info("PASS [2/5]: Payload fields intact and stale chunks cleanly deleted on re-index")


def test_replace_invoice_points_rejects_mismatched_lengths(qdrant_mem):
    """Verify ``replace_invoice_points()`` raises ``ValueError`` when chunks and vectors differ in count."""
    log.info("--- [3/5] replace_invoice_points() rejects mismatched chunks vs vectors lengths ---")
    inv_id = "22222222-2222-2222-2222-222222222222"
    with pytest.raises(ValueError, match="differ in length"):
        vector_store.replace_invoice_points(inv_id, [_chunk(inv_id, 0, "a")], [])
    log.info("PASS [3/5]: Length mismatch raises ValueError")


def test_search_filtering_by_invoice_id_vendor_and_similarity_ranking(qdrant_mem):
    """Verify cosine similarity ranking, ``invoice_id``/``vendor`` filters, and point counts.

    Indexes two distinct invoices with orthogonal vectors and tests unfiltered ranking,
    payload-filtered retrieval, and global vs per-invoice ``count_points()``.
    """
    log.info("--- [4/5] Semantic cosine ranking + invoice_id and vendor payload filters ---")
    inv_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    inv_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    vector_store.replace_invoice_points(
        inv_a,
        [_chunk(inv_a, 0, "HafenLogistik price mismatch report", source=SourceType.REPORT,
                vendor="HafenLogistik GmbH", lang="de", inv_no="RE-1")],
        [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]],
    )
    vector_store.replace_invoice_points(
        inv_b,
        [_chunk(inv_b, 0, "SwiftMove fuel surcharge invoice", source=SourceType.INVOICE,
                vendor="SwiftMove Couriers", lang="en", inv_no="SM-1")],
        [[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]],
    )

    # Unfiltered query aligned with inv_a ranks inv_a first
    all_hits = vector_store.search([0.95, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=5)
    assert len(all_hits) == 2 and all_hits[0].invoice_id == inv_a and all_hits[0].score > all_hits[1].score

    # Filtered to inv_b returns only inv_b
    only_b = vector_store.search([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=5, invoice_id=inv_b)
    assert [h.invoice_id for h in only_b] == [inv_b]

    # Filtered by vendor
    only_hafen = vector_store.search([0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=5, vendor="HafenLogistik GmbH")
    assert [h.vendor for h in only_hafen] == ["HafenLogistik GmbH"]

    # Exact total vs per-invoice counts
    assert vector_store.count_points() == 2
    assert vector_store.count_points(inv_a) == 1
    assert vector_store.count_points(inv_b) == 1
    log.info("PASS [4/5]: Cosine ranking, invoice_id/vendor filters, and exact counts verified")


def test_replace_invoice_points_handles_large_batches_over_128(qdrant_mem):
    """Verify ``replace_invoice_points()`` splits 140 chunks cleanly across ``UPSERT_BATCH`` writes."""
    log.info("--- [5/5] Multi-batch upsert (>128 chunks) splits cleanly into UPSERT_BATCH chunks ---")
    inv_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    n_chunks = 140
    chunks = [_chunk(inv_id, i, f"chunk number {i}") for i in range(n_chunks)]
    vecs = [[0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8] for _ in range(n_chunks)]

    written = vector_store.replace_invoice_points(inv_id, chunks, vecs)
    count = vector_store.count_points(inv_id)
    log.info("  written=%d | counted=%d (UPSERT_BATCH=%d)", written, count, vector_store.UPSERT_BATCH)
    assert written == n_chunks and count == n_chunks
    log.info("PASS [5/5]: Batched upsert > 128 points succeeded cleanly")


def test_hybrid_rrf_search_metadata_filters_and_score_threshold(qdrant_mem):
    """Verify hybrid dense+BM25 RRF ranking, enriched metadata filters, and dense score thresholding.

    Stores two chunks with identical dense vectors so BM25 lexical matching drives RRF rank,
    then exercises case-insensitive vendor/language, PO, status, source_type, and threshold filters.
    """
    log.info("--- [6/6] Hybrid Dense+Sparse RRF search, case-insensitive vendor/status/PO filters, and score threshold ---")
    inv_a = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    inv_b = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"

    chunk_a = IndexChunk(
        point_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"{inv_a}:report:0"),
        invoice_id=inv_a,
        chunk_text="[Invoice INV-1005 | PO PO-1005 | Vendor SwiftMove Couriers (VEND-005) | Status rejected | Source report]\nLine 2 Express Boxes item_not_on_po",
        source_type=SourceType.REPORT,
        vendor="SwiftMove Couriers",
        language="en",
        chunk_no=0,
        invoice_no="INV-1005",
        po_number="PO-1005",
        vendor_id="VEND-005",
        file_name="INV_EN_005_scan.png",
        status="rejected",
    )
    chunk_b = IndexChunk(
        point_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"{inv_b}:report:0"),
        invoice_id=inv_b,
        chunk_text="[Invoice RE-2025-004 | PO PO-1004 | Vendor HafenLogistik GmbH (VEND-004) | Status approved | Source report]\nApproved cleanly with no discrepancies",
        source_type=SourceType.REPORT,
        vendor="HafenLogistik GmbH",
        language="de",
        chunk_no=0,
        invoice_no="RE-2025-004",
        po_number="PO-1004",
        vendor_id="VEND-004",
        file_name="INV_DE_004.pdf",
        status="approved",
    )
    # Give both chunks identical dense vectors so ONLY sparse lexical matching distinguishes them
    same_vec = [0.5, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    vector_store.replace_invoice_points(inv_a, [chunk_a], [same_vec])
    vector_store.replace_invoice_points(inv_b, [chunk_b], [same_vec])

    # Hybrid RRF ranks INV-1005 first via Official Qdrant/bm25 match despite identical dense vectors
    assert vector_store.BM25_MODEL == "Qdrant/bm25" and vector_store.SPARSE_VECTOR_NAME == "bm25"
    rrf_hits = vector_store.search(same_vec, top_k=5, query_text="Why was INV-1005 Express Boxes item_not_on_po flagged?", hybrid=True)
    assert len(rrf_hits) == 2 and rrf_hits[0].invoice_id == inv_a
    assert rrf_hits[0].status == "rejected" and rrf_hits[0].po_number == "PO-1005" and rrf_hits[0].vendor_id == "VEND-005"

    # Case-insensitive vendor filter + po_number / status / source_type / language filters (Spec 6.3 + enriched)
    ci_vendor = vector_store.search(same_vec, top_k=5, vendor="swiftmove couriers")
    assert [h.invoice_id for h in ci_vendor] == [inv_a]
    by_po = vector_store.search(same_vec, top_k=5, po_number="PO-1004")
    assert [h.invoice_id for h in by_po] == [inv_b]
    by_status = vector_store.search(same_vec, top_k=5, status="rejected")
    assert [h.invoice_id for h in by_status] == [inv_a]
    by_lang = vector_store.search(same_vec, top_k=5, language="de")
    assert [h.invoice_id for h in by_lang] == [inv_b]
    by_lang_ci = vector_store.search(same_vec, top_k=5, language="EN")
    assert [h.invoice_id for h in by_lang_ci] == [inv_a]
    by_src = vector_store.search(same_vec, top_k=5, source_type="report")
    assert {h.invoice_id for h in by_src} == {inv_a, inv_b}
    assert vector_store.search(same_vec, top_k=5, source_type="invoice") == []

    # Dense score threshold drops orthogonal noise vectors
    ortho_hits = vector_store.search([0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=5, score_threshold=0.5, hybrid=False)
    assert ortho_hits == []
    log.info("PASS [6/6]: Hybrid RRF, case-insensitive/metadata filters, and dense score threshold verified")


def test_legacy_dense_collection_auto_upgrades_on_full_reindex(monkeypatch: pytest.MonkeyPatch):
    """Verify non-empty dense-only collections survive startup and upgrade cleanly on full reindex.

    Creates a dense-only collection with 1 point, checks ``ensure_collection()`` preserves data,
    and confirms ``recreate_collection_if_missing_sparse()`` upgrades to sparse BM25 idempotently.
    """
    log.info("--- [7/7] Legacy dense-only collection upgrades to hybrid BM25 via recreate_collection_if_missing_sparse() ---")
    from qdrant_client.http import models as qm

    s = get_settings()
    monkeypatch.setattr(s, "QDRANT_URL", ":memory:")
    monkeypatch.setattr(s, "QDRANT_COLLECTION", "legacy_invoices")
    monkeypatch.setattr(s, "EMBEDDING_DIM", 8)
    vector_store.get_client.cache_clear()
    try:
        client = vector_store.get_client()
        # Create a legacy dense-only collection (no sparse_vectors_config) with 1 point
        client.create_collection(
            "legacy_invoices",
            vectors_config=qm.VectorParams(size=8, distance=qm.Distance.COSINE),
        )
        client.upsert(
            "legacy_invoices",
            points=[qm.PointStruct(id="11111111-1111-1111-1111-111111111111", vector=[1.0] + [0.0] * 7, payload={"chunk_text": "legacy"})],
        )
        assert not vector_store._collection_has_sparse(client)

        # Startup ensure_collection() preserves non-empty legacy collection (no data loss)
        vector_store.ensure_collection()
        assert not vector_store._collection_has_sparse(client)
        assert vector_store.count_points() == 1

        # Full reindex calls recreate_collection_if_missing_sparse() -> upgrades to hybrid BM25
        upgraded = vector_store.recreate_collection_if_missing_sparse()
        assert upgraded is True
        assert vector_store._collection_has_sparse(client)
        # Idempotent once upgraded
        assert vector_store.recreate_collection_if_missing_sparse() is False
        log.info("PASS [7/7]: Legacy dense-only collection safely preserved on startup and upgraded on full reindex")
    finally:
        vector_store.get_client.cache_clear()


def test_sparse_only_bm25_search_when_dense_vector_unavailable(qdrant_mem):
    """Verify BM25 sparse-only fallback search when ``query_vector`` is ``None``.

    Confirms lexical BM25 retrieval returns the matching invoice without dense embeddings and
    that an empty query string with ``None`` vector returns an empty list cleanly.
    """
    log.info("--- [8/8] Offline BM25 sparse-only search when dense embedding vector is None ---")
    inv_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    inv_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    vector_store.replace_invoice_points(
        inv_a,
        [_chunk(inv_a, 0, "HafenLogistik GmbH price mismatch on SKU-302 safety vests", source=SourceType.REPORT,
                vendor="HafenLogistik GmbH", lang="de", inv_no="RE-2025-004")],
        [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]],
    )
    vector_store.replace_invoice_points(
        inv_b,
        [_chunk(inv_b, 0, "SwiftMove Couriers fuel surcharge invoice", source=SourceType.INVOICE,
                vendor="SwiftMove Couriers", lang="en", inv_no="INV-1005")],
        [[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]],
    )

    hits = vector_store.search(None, query_text="SKU-302 safety vests mismatch", top_k=5)
    assert len(hits) >= 1
    assert hits[0].invoice_id == inv_a
    # Empty query text with vector=None returns [] cleanly without raising
    assert vector_store.search(None, query_text="", top_k=5) == []
    log.info("PASS [8/8]: Offline BM25 sparse-only search returned %d hit(s) without dense embeddings", len(hits))
