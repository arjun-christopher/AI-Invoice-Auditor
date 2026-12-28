"""SUBGRAPH 3: RAG INDEXING                                OWNER: P3

  START -> build_documents -> chunk_and_embed -> upsert_vectors -> mark_indexed -> END
  any failure -> index_failed -> END

Runs after a FINAL decision. An indexing failure never changes the audit
outcome (separate `index_status` key): the decision stands, and
POST /admin/reindex can rebuild the vectors from Postgres later.
"""
from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from workflows.common import ok_or_fail
from workflows.indexing import nodes as n
from workflows.state import IndexingState

IFAIL = "index_failed"


def build_indexing_graph():
    """Compile the RAG indexing LangGraph subgraph with per-stage failure routing."""
    g = StateGraph(IndexingState)
    g.add_node("build_documents", n.build_documents)
    g.add_node("chunk_and_embed", n.chunk_and_embed)
    g.add_node("upsert_vectors", n.upsert_vectors)
    g.add_node("mark_indexed", n.mark_indexed)
    g.add_node(IFAIL, n.index_failed)

    def ok(next_node: str):
        return ok_or_fail(next_node, IFAIL, status_key="index_status", fail_value=n.INDEX_FAILED)

    g.add_edge(START, "build_documents")
    g.add_conditional_edges("build_documents", ok("chunk_and_embed"), ["chunk_and_embed", IFAIL])
    g.add_conditional_edges("chunk_and_embed", ok("upsert_vectors"), ["upsert_vectors", IFAIL])
    g.add_conditional_edges("upsert_vectors", ok("mark_indexed"), ["mark_indexed", IFAIL])
    g.add_edge("mark_indexed", END)
    g.add_edge(IFAIL, END)
    return g.compile(name="indexing")
