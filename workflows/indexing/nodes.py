"""Indexing nodes. The subgraph loads its input from Postgres (not from graph
state), so the normal flow and POST /admin/reindex do exactly the same thing.
Chunks/vectors stay in a per-run scratch dict instead of the state, so
checkpoints stay small."""
from __future__ import annotations

import logging
import threading
from typing import Any

from integrations import repositories as repo
from workflows.common import guarded
from agents.rag_agents import chunking
from integrations import cache, llm, vector_store
from config.rules import load_pipeline

log = logging.getLogger(__name__)
State = dict[str, Any]

INDEX_FAILED = "index_failed"
_scratch: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _guard(step: str):
    return guarded(step, status_key="index_status", fail_value=INDEX_FAILED)


@_guard("build_documents")
def build_documents(state: State) -> State:
    data = repo.load_for_indexing(state["invoice_id"])
    status = data.get("status") or data.get("final_decision") or "pending"
    docs = chunking.build_documents(
        invoice_id=state["invoice_id"],
        english_text=data["english_text"],
        effective=data["effective"],
        report=data["report"],
        final_decision=data["final_decision"],
        final_reason=data["final_decision_reason"],
        status=status,
        file_name=data.get("file_name"),
        email_sender=data.get("email_sender"),
        email_subject=data.get("email_subject"),
        feedback=data.get("feedback"),
    )
    h = data["effective"].get("header", {})
    with _lock:
        _scratch[state["invoice_id"]] = {
            "docs": docs,
            "vendor": h.get("vendor_name"),
            "vendor_id": h.get("vendor_id"),
            "invoice_no": h.get("invoice_no"),
            "po_number": h.get("po_number"),
            "file_name": data.get("file_name"),
            "status": status,
            "language": data["source_language"],
        }
    return {"index_status": "building"}


@_guard("chunk_and_embed")
def chunk_and_embed(state: State) -> State:
    rag = load_pipeline().rag
    with _lock:
        s = _scratch[state["invoice_id"]]
    chunks = chunking.chunk_documents(
        state["invoice_id"],
        s["docs"],
        vendor=s["vendor"],
        language=s["language"],
        invoice_no=s["invoice_no"],
        po_number=s.get("po_number"),
        vendor_id=s.get("vendor_id"),
        file_name=s.get("file_name"),
        status=s.get("status"),
        chunk_size=rag.chunk_size,
        overlap=rag.chunk_overlap,
    )
    if not chunks:
        raise ValueError("nothing to index")
    vectors = llm.embed([c.chunk_text for c in chunks], input_type="search_document")
    with _lock:
        s.update(chunks=chunks, vectors=vectors)
    return {"index_status": "embedded"}


@_guard("upsert_vectors")
def upsert_vectors(state: State) -> State:
    with _lock:
        s = _scratch.pop(state["invoice_id"])
    written = vector_store.replace_invoice_points(state["invoice_id"], s["chunks"], s["vectors"])
    log.info("indexed %d chunks for %s", written, state["invoice_id"])
    return {"index_status": "upserted", "indexed_points": written}


def mark_indexed(state: State) -> State:
    cache.bump_generation()          # cached answers from before this invoice are now stale
    try:
        repo.set_index_status(state["invoice_id"], "indexed")
    except Exception:  # noqa: BLE001
        log.exception("could not set index_status for %s", state["invoice_id"])
    return {"index_status": "indexed"}


def index_failed(state: State) -> State:
    with _lock:
        _scratch.pop(state.get("invoice_id", ""), None)
    try:
        repo.set_index_status(state["invoice_id"], INDEX_FAILED)
    except Exception:  # noqa: BLE001
        log.exception("could not set index_failed for %s", state.get("invoice_id"))
    return {"index_status": INDEX_FAILED}
