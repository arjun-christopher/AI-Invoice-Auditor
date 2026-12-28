"""Indexing nodes: routes atomic Vector-Indexer execution through FastMCP (``mcp-rag``).

The subgraph loads its input from Postgres (not from graph state), so the normal
flow and ``POST /admin/reindex`` behave identically. Raw 1024-dim embeddings stay
strictly inside ``rag.index_invoice`` — never serialized over MCP JSON or stored
in LangGraph checkpoints.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from core_agents.rag_agents import chunking
from config.rules import load_pipeline
from integrations import cache, llm, mcp_client, repositories as repo, vector_store
from workflows.common import guarded

log = logging.getLogger(__name__)
State = dict[str, Any]

INDEX_FAILED = "index_failed"
_scratch: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _guard(step: str):
    """Wrap an indexing node with ``guarded`` targeting ``index_status`` and ``INDEX_FAILED``."""
    return guarded(step, status_key="index_status", fail_value=INDEX_FAILED)


def _ctx(state: State) -> dict[str, Any]:
    """Extract ``invoice_id`` and ``thread_id`` metadata for MCP tool call context."""
    return {
        "invoice_id": state.get("invoice_id") or "",
        "thread_id": state.get("graph_thread_id") or "",
    }


@_guard("index_invoice")
def index_invoice(state: State) -> State:
    """Single atomic Vector-Indexer MCP tool call (zero raw embeddings over MCP)."""
    res = mcp_client.call_tool(
        "rag",
        "rag.index_invoice",
        {"invoice_id": state["invoice_id"], "update_status": True},
        agent_role="indexing_agent",
        context=_ctx(state),
    )
    written = int(res.get("indexed_points", 0))
    log.info("indexed %d chunks for %s", written, state["invoice_id"])
    return {"index_status": "indexed", "indexed_points": written}


@_guard("build_documents")
def build_documents(state: State) -> State:
    """Run atomic invoice indexing via ``rag.index_invoice`` MCP tool and return chunk count."""
    res = mcp_client.call_tool(
        "rag",
        "rag.index_invoice",
        {"invoice_id": state["invoice_id"], "update_status": True},
        agent_role="indexing_agent",
        context=_ctx(state),
    )
    written = int(res.get("indexed_points", 0))
    log.info("indexed %d chunks for %s", written, state["invoice_id"])
    return {"index_status": "indexed", "indexed_points": written}


@_guard("chunk_and_embed")
def chunk_and_embed(state: State) -> State:
    """Chunk and embed in-process scratch docs unless already indexed by ``build_documents``."""
    if state.get("index_status") == "indexed":
        return {"index_status": "indexed"}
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
    """Replace Qdrant vector points from scratch state unless indexing already completed via MCP."""
    if state.get("index_status") == "indexed":
        return {"index_status": "indexed"}
    with _lock:
        s = _scratch.pop(state["invoice_id"])
    written = vector_store.replace_invoice_points(state["invoice_id"], s["chunks"], s["vectors"])
    log.info("indexed %d chunks for %s", written, state["invoice_id"])
    return {"index_status": "upserted", "indexed_points": written}


def mark_indexed(state: State) -> State:
    """Invalidate query cache generation and mark ``index_status='indexed'`` in Postgres if needed."""
    if state.get("index_status") == "indexed":
        return {"index_status": "indexed"}
    cache.bump_generation()          # cached answers from before this invoice are now stale
    try:
        repo.set_index_status(state["invoice_id"], "indexed")
    except Exception:  # noqa: BLE001
        log.exception("could not set index_status for %s", state["invoice_id"])
    return {"index_status": "indexed"}


def index_failed(state: State) -> State:
    """Clear scratch data for the invoice and persist ``index_failed`` status without raising."""
    with _lock:
        _scratch.pop(state.get("invoice_id", ""), None)
    try:
        repo.set_index_status(state["invoice_id"], INDEX_FAILED)
    except Exception:  # noqa: BLE001
        log.exception("could not set index_failed for %s", state["invoice_id"])
    return {"index_status": INDEX_FAILED}
