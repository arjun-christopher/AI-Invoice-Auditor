"""SUBGRAPH 1: INGESTION

  START -> compute_checksum -> attach_metadata -> check_duplicate
        --duplicate--> record_duplicate -> END
        --pdf/docx/png/txt--> extract_pdf | extract_docx | extract_image | extract_text
        -> detect_language --English--> parse_structured
                           --other----> translate -> parse_structured
        -> persist_ingestion (ONE write: invoice + line items)
        -> archive_file (incoming -> processed) -> END
  any failure -> handle_failure (save partial row, move file to failed/) -> END
"""
from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from workflows.common import FAIL, ok_or_fail
from workflows.ingestion import nodes as n
from workflows.state import IngestionState


def build_ingestion_graph():
    """Compile the invoice ingestion LangGraph subgraph with duplicate, format, and error routing."""
    g = StateGraph(IngestionState)
    for name in ("compute_checksum", "attach_metadata", "check_duplicate", "record_duplicate", "extract_pdf",
                 "extract_docx", "extract_image", "extract_text", "detect_language", "translate", "parse_structured",
                 "persist_ingestion", "archive_file"):
        g.add_node(name, getattr(n, name))
    g.add_node(FAIL, n.handle_failure)

    g.add_edge(START, "compute_checksum")
    g.add_conditional_edges("compute_checksum", ok_or_fail("attach_metadata"), ["attach_metadata", FAIL])
    g.add_edge("attach_metadata", "check_duplicate")
    g.add_conditional_edges("check_duplicate", n.route_after_duplicate_check,
                            ["record_duplicate", "extract_pdf", "extract_docx", "extract_image", "extract_text", FAIL])
    for node in ("extract_pdf", "extract_docx", "extract_image", "extract_text"):
        g.add_conditional_edges(node, ok_or_fail("detect_language"), ["detect_language", FAIL])
    g.add_conditional_edges("detect_language", n.route_after_language, ["translate", "parse_structured", FAIL])
    g.add_conditional_edges("translate", ok_or_fail("parse_structured"), ["parse_structured", FAIL])
    g.add_conditional_edges("parse_structured", ok_or_fail("persist_ingestion"), ["persist_ingestion", FAIL])
    g.add_conditional_edges("persist_ingestion", n.route_after_persist, ["archive_file", "record_duplicate", FAIL])
    g.add_edge("archive_file", END)
    g.add_edge("record_duplicate", END)
    g.add_edge(FAIL, END)
    return g.compile(name="ingestion")       # inherits the main graph's checkpointer
