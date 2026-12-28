"""Live integration tests against the running Qdrant container (Spec 6.3).

Uses a dedicated temporary test collection deleted automatically on teardown so
the production `invoices` collection is never modified.

Verifies:
  1. ensure_collection() creates COSINE collection & all 4 keyword payload indexes
     (invoice_id, source_type, vendor, language) in live Qdrant.
  2. EMBEDDING_DIM mismatch guard raises RuntimeError against live Qdrant.
  3. Full chunking -> replace_invoice_points -> count_points -> filtered search
     (by invoice_id, by vendor, and distinguishing source_type invoice vs report).
  4. Re-indexing an invoice with fewer chunks removes stale points cleanly.

Grouped log output: tests/integration/test_qdrant_live.log
"""
from __future__ import annotations

import logging
import uuid

import pytest

from core_agents.domain import SourceType
from core_agents.rag_agents import chunking
from config.config import get_settings
from integrations import vector_store
from tests.conftest import CLEAN_INVOICE
from tests.integration._live_env import port_open
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_qdrant_live")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture live Qdrant test and vector_store logs into a grouped module log file."""
    with capture_logs_to(__file__, logger_names=("test_qdrant_live", "integrations.vector_store")) as path:
        log.info("=== START: Live Qdrant Vector Store Integration Tests ===")
        yield path
        log.info("=== END: Live Qdrant Vector Store Integration Tests ===")


@pytest.fixture
def live_qdrant(monkeypatch: pytest.MonkeyPatch):
    """Point vector_store at an isolated temporary Qdrant collection and delete it after."""
    if not port_open("127.0.0.1", 6333):
        pytest.skip("Qdrant container is not listening on 127.0.0.1:6333")
    col = f"test_invoices_live_{uuid.uuid4().hex[:8]}"
    s = get_settings()
    monkeypatch.setattr(s, "QDRANT_URL", "http://127.0.0.1:6333")
    monkeypatch.setattr(s, "QDRANT_COLLECTION", col)
    monkeypatch.setattr(s, "EMBEDDING_DIM", 8)
    vector_store.get_client.cache_clear()
    client = vector_store.get_client()
    try:
        client.get_collections()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Qdrant unreachable: {exc}")
    try:
        yield client, col, s
    finally:
        if client.collection_exists(col):
            client.delete_collection(col)
        vector_store.get_client.cache_clear()


def test_qdrant_collection_payload_indexes_and_dim_guard(live_qdrant, monkeypatch: pytest.MonkeyPatch):
    """Verify collection creation, keyword/sparse indexes, and EMBEDDING_DIM mismatch guard."""
    log.info("--- [1/3] Live Qdrant collection creation, payload indexes, and EMBEDDING_DIM guard ---")
    client, col, s = live_qdrant
    vector_store.ensure_collection()
    info = client.get_collection(col)
    indexed_fields = set((info.payload_schema or {}).keys())
    log.info("  collection=%s | dim=%s | payload_indexes=%s",
             col, info.config.params.vectors.size, sorted(indexed_fields))
    assert info.config.params.vectors.size == 8
    assert {"invoice_id", "source_type", "vendor", "language", "invoice_no", "po_number", "vendor_id", "status"} <= indexed_fields
    assert vector_store.SPARSE_VECTOR_NAME in (info.config.params.sparse_vectors or {})

    # Dimension mismatch guard
    monkeypatch.setattr(s, "EMBEDDING_DIM", 16)
    with pytest.raises(RuntimeError, match="EMBEDDING_DIM"):
        vector_store.ensure_collection()
    log.info("PASS [1/3]: Live Qdrant collection, keyword payload indexes, and dim guard verified")


def test_qdrant_chunk_upsert_filtered_search_and_shrink_replace(live_qdrant):
    """Verify chunk upsert, payload-filtered search, and stale point cleanup on re-index.

    Tests filtering by invoice_id, vendor, language, and source_type, then replaces
    an invoice with fewer chunks to confirm old points are removed.
    """
    log.info("--- [2/3] Live Qdrant chunking -> upsert -> filtered search -> shrink replace ---")
    vector_store.ensure_collection()
    inv1 = str(uuid.uuid4())
    inv2 = str(uuid.uuid4())

    docs1 = chunking.build_documents(
        invoice_id=inv1, english_text="HafenLogistik GmbH invoice RE-2025-004 crates and vests.",
        effective=CLEAN_INVOICE,
        report={"summary": "Flagged for +10% unit price variance on SKU-302.", "report_json": {}},
        final_decision="approved",
    )
    docs2 = chunking.build_documents(
        invoice_id=inv2, english_text="SwiftMove Couriers invoice fuel surcharge.",
        effective={**CLEAN_INVOICE, "header": {**CLEAN_INVOICE["header"], "vendor_name": "SwiftMove Couriers", "invoice_no": "SM-500"}},
        report={"summary": "Clean match against PO-1005.", "report_json": {}},
        final_decision="approved",
    )
    c1 = chunking.chunk_documents(inv1, docs1, vendor="HafenLogistik GmbH", language="de", invoice_no="RE-2025-004", chunk_size=800, overlap=100)
    c2 = chunking.chunk_documents(inv2, docs2, vendor="SwiftMove Couriers", language="en", invoice_no="SM-500", chunk_size=800, overlap=100)

    v1 = [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0] if c.source_type == SourceType.INVOICE
          else [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0] for c in c1]
    v2 = [[0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]] * len(c2)

    n1 = vector_store.replace_invoice_points(inv1, c1, v1)
    n2 = vector_store.replace_invoice_points(inv2, c2, v2)
    assert vector_store.count_points() == n1 + n2
    assert vector_store.count_points(inv1) == n1

    # Search scoped to inv1 aligned with report vector -> returns REPORT chunk first
    hits_inv1 = vector_store.search([0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=5, invoice_id=inv1)
    assert len(hits_inv1) == n1
    assert hits_inv1[0].source_type == SourceType.REPORT and "SKU-302" in hits_inv1[0].text

    # Search scoped by vendor
    hits_vendor = vector_store.search([0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=5, vendor="SwiftMove Couriers")
    assert len(hits_vendor) == n2 and all(h.invoice_id == inv2 for h in hits_vendor)

    # Search scoped by language & source_type (Spec 6.3)
    hits_de = vector_store.search([0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=5, language="de")
    assert len(hits_de) == n1 and all(h.language == "de" and h.invoice_id == inv1 for h in hits_de)
    hits_report_only = vector_store.search([0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], top_k=5, invoice_id=inv1, source_type="report")
    assert len(hits_report_only) >= 1 and all(h.source_type == SourceType.REPORT for h in hits_report_only)

    # Re-index inv1 with only 1 chunk -> old points deleted cleanly
    shrunk = vector_store.replace_invoice_points(inv1, [c1[0]], [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]])
    log.info("  inv1 points: %d -> %d | total=%d", n1, shrunk, vector_store.count_points())
    assert shrunk == 1 and vector_store.count_points(inv1) == 1 and vector_store.count_points() == 1 + n2
    log.info("PASS [2/3]: Live Qdrant upsert, payload filtering, and shrink-replace verified")


def test_qdrant_live_readyz_endpoint():
    """Verify the live Qdrant container returns HTTP 200 on GET /readyz."""
    log.info("--- [3/3] Live Qdrant /readyz HTTP readiness check ---")
    if not port_open("127.0.0.1", 6333):
        pytest.skip("Qdrant container not running")
    import httpx
    r = httpx.get("http://127.0.0.1:6333/readyz", timeout=3.0)
    log.info("  GET http://127.0.0.1:6333/readyz -> %d %r", r.status_code, r.text.strip())
    assert r.status_code == 200
    log.info("PASS [3/3]: Live Qdrant /readyz verified")
