"""SUBGRAPH 4: QUERY (structured SQL or RAG)               OWNER: P3

  START -> prepare_query -> check_cache --hit--> END
                                        --miss-> route_query
       route_query --sql--> generate_sql -> execute_sql --ok--> answer_from_sql -> cache_answer -> END
                                                       --error/unsafe--> retrieve (fallback to RAG)
                   --rag--> retrieve -> augment -> generate -> reflect
                                 reflect --passed--> cache_answer -> END
                                         --failed, attempts left--> rewrite_query -> retrieve
                                         --failed, no attempts--> low_confidence -> END (NOT cached)
  any unexpected failure -> query_failed -> END (polite error answer)

Spec 5.1: "Nothing is re-extracted at query time." Only Postgres, Qdrant,
Redis and the LLM are touched here.
"""
from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from workflows.common import ok_or_fail
from workflows.query import nodes as n
from workflows.state import QueryState

QFAIL = "query_failed"


def build_query_graph():
    """Compile the query LangGraph subgraph handling cache lookup, SQL generation, and RAG fallback."""
    g = StateGraph(QueryState)
    for name in ("prepare_query", "check_cache", "route_query", "generate_sql", "execute_sql",
                 "answer_from_sql", "retrieve", "augment", "generate", "reflect", "rewrite_query",
                 "cache_answer", "low_confidence"):
        g.add_node(name, getattr(n, name))
    g.add_node(QFAIL, n.query_failed)

    def ok(next_node: str):
        return ok_or_fail(next_node, QFAIL, status_key="query_status", fail_value=n.QUERY_FAILED)

    g.add_edge(START, "prepare_query")
    g.add_conditional_edges("prepare_query", n.route_after_prepare, ["check_cache", END, QFAIL])
    g.add_conditional_edges("check_cache", n.route_after_cache, [END, "route_query"])
    g.add_conditional_edges("route_query", n.route_by_kind, ["generate_sql", "retrieve"])
    g.add_conditional_edges("generate_sql", n.route_after_sql_step, ["execute_sql", "retrieve"])
    g.add_conditional_edges("execute_sql", n.route_after_execute, ["answer_from_sql", "retrieve"])
    g.add_conditional_edges("answer_from_sql", ok("cache_answer"), ["cache_answer", QFAIL])
    g.add_conditional_edges("retrieve", ok("augment"), ["augment", QFAIL])
    g.add_conditional_edges("augment", ok("generate"), ["generate", QFAIL])
    g.add_conditional_edges("generate", ok("reflect"), ["reflect", QFAIL])
    g.add_conditional_edges("reflect", n.route_after_reflect,
                            ["cache_answer", "rewrite_query", "low_confidence"])
    g.add_edge("rewrite_query", "retrieve")
    g.add_edge("cache_answer", END)
    g.add_edge("low_confidence", END)
    g.add_edge(QFAIL, END)
    return g.compile(name="query")
