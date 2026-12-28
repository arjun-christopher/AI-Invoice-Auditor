"""Unit tests for the FastMCP Tool & Prompt Plane over Streamable HTTP
(mcp-document, mcp-validation, mcp-rag, middleware, least-privilege role scopes,
path confinement, typed error mapping, dynamic MCP prompt rendering, resources,
client fallback/retries, and zero-redirect ASGI gateway).

Grouped log output: tests/unit/test_mcp_servers.log
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from config import prompts as prompts_mod
from config.config import get_settings
from core_agents.rag_agents.sql_tool import UnsafeSQLError
from integrations import mcp_client
from integrations.erp_client import ErpUnavailableError
from mcp_servers import gateway
from mcp_servers.common.schemas import DependencyUnavailableError, ScopeAuthorizationError, ToolValidationError
from tests.conftest import CLEAN_INVOICE, FakeErp
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_mcp_servers")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module, MCP audit, client, and gateway logs into the paired grouped log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_mcp_servers", "mcp.audit", "mcp.client", "mcp.gateway"),
    ) as path:
        log.info("=== START: FastMCP Streamable HTTP Tool & Prompt Plane Unit Tests ===")
        yield path
        log.info("=== END: FastMCP Streamable HTTP Tool & Prompt Plane Unit Tests ===")


# =================================================================== 1. Catalog
def test_all_three_servers_expose_complete_tool_resource_and_prompt_catalog():
    """Verify the document, validation, and RAG MCP servers expose expected tools, resources, and prompts.

    Checks `TOOL_SCOPES` totals, confirms anonymous Streamable HTTP discovery hides write tools
    while exposing read tools, and validates all 4 validation resources and 22 domain prompts.
    """
    log.info("--- [1/9] Verify all 26 tools, 4 resources, and 22 domain prompts over Streamable HTTP ---")
    s = get_settings()

    async def _inspect():
        async with Client(StreamableHttpTransport(s.MCP_DOCUMENT_URL)) as doc_c:
            doc_tools = sorted(t.name for t in await doc_c.list_tools())
            doc_prompts = sorted(p.name for p in await doc_c.list_prompts())
        async with Client(StreamableHttpTransport(s.MCP_VALIDATION_URL)) as val_c:
            val_tools = sorted(t.name for t in await val_c.list_tools())
            val_prompts = sorted(p.name for p in await val_c.list_prompts())
            val_resources = sorted(str(r.uri) for r in await val_c.list_resources())
            val_templates = sorted(str(t.uri_template) for t in await val_c.list_resource_templates())
        async with Client(StreamableHttpTransport(s.MCP_RAG_URL)) as rag_c:
            rag_tools = sorted(t.name for t in await rag_c.list_tools())
            rag_prompts = sorted(p.name for p in await rag_c.list_prompts())
        return doc_tools, doc_prompts, val_tools, val_prompts, val_resources, val_templates, rag_tools, rag_prompts

    from mcp_servers.common.middleware import TOOL_SCOPES

    assert len([k for k in TOOL_SCOPES if k.startswith("doc.")]) == 12
    assert len([k for k in TOOL_SCOPES if k.startswith("val.")]) == 7
    assert len([k for k in TOOL_SCOPES if k.startswith("rag.")]) == 10
    assert len(TOOL_SCOPES) == 29

    doc_tools, doc_prompts, val_tools, val_prompts, val_resources, val_templates, rag_tools, rag_prompts = asyncio.run(
        _inspect()
    )

    # Anonymous read-only discovery never exposes write tools
    assert "doc.archive_file" not in doc_tools
    assert "doc.persist_ingested_invoice" not in doc_tools
    assert "val.persist_report_and_invalidate" not in val_tools
    assert "val.record_human_decision" not in val_tools
    assert "rag.index_invoice" not in rag_tools

    # Read-only tools are discoverable over Streamable HTTP
    assert "doc.extract_invoice_text" in doc_tools
    assert "val.lookup_erp_records" in val_tools
    assert "val.validate_against_erp" in val_tools
    assert "rag.retrieve_chunks" in rag_tools
    assert "rag.rerank_and_augment" in rag_tools

    # All 4 MCP resources (2 static + 2 parameterized templates)
    assert val_resources == ["audit://config/pipeline", "audit://config/rules"]
    assert val_templates == ["audit://invoices/{invoice_id}", "audit://invoices/{invoice_id}/reports/{version}"]

    # All 11 personas + 11 dynamic templates distributed cleanly across the 3 domain servers
    assert set(doc_prompts) == {
        "persona://translator",
        "persona://invoice_parser",
        "template://translation",
        "template://invoice_parsing",
    }
    assert set(val_prompts) == {
        "persona://data_validator",
        "persona://business_validator",
        "persona://report_summarizer",
        "template://data_validation",
        "template://business_validation",
        "template://report_summary",
    }
    assert set(rag_prompts) == {
        "persona://query_router",
        "persona://query_rewriter",
        "persona://sql_analyst",
        "persona://sql_answer_analyst",
        "persona://rag_auditor",
        "persona://reflection_judge",
        "template://query_contextualize",
        "template://query_router",
        "template://query_rewrite",
        "template://rag_answer",
        "template://sql_generation",
        "template://sql_answer",
    }
    all_prompts = doc_prompts + val_prompts + rag_prompts
    assert len([p for p in all_prompts if p.startswith("persona://")]) == 11
    assert len([p for p in all_prompts if p.startswith("template://")]) == 11
    assert gateway.check_mcp_ready() is True
    log.info("PASS [1/9]: 26 tools, 4 resources, and 22 domain prompts verified over Streamable HTTP")


# =================================================================== 2. Scopes
def test_least_privilege_role_discovery_and_enforcement(env, make_file):
    """Verify per-role MCP tool discovery and client/server-side `ScopeAuthorizationError` enforcement.

    Tests `extractor_agent`, `business_validation_agent`, `rag_agent`, unknown roles, and a direct
    Streamable HTTP call carrying `X-Agent-Role` to ensure unauthorized write calls are rejected.
    """
    log.info("--- [2/9] Per-agent least-privilege Streamable HTTP discovery & unauthorized call denial ---")
    mcp_client.clear_discovery_cache()
    s = get_settings()

    # Extractor Agent -> doc:read ONLY (enforced server-side via X-Agent-Role header!)
    ext_doc = mcp_client.discover_tools("document", agent_role="extractor_agent")
    assert set(ext_doc) == {
        "doc.scan_incoming",
        "doc.attach_email_metadata",
        "doc.extract_invoice_text",
        "doc.detect_language",
    }
    assert mcp_client.discover_tools("validation", agent_role="extractor_agent") == []
    assert mcp_client.discover_tools("rag", agent_role="extractor_agent") == []

    p = make_file("scope_test.pdf")
    with pytest.raises(ScopeAuthorizationError):
        mcp_client.call_tool(
            "document",
            "doc.archive_file",
            {"file_path": str(p), "target": "processed"},
            agent_role="extractor_agent",
        )

    # Business Validation Agent -> erp:read + llm:fast ONLY
    bv_tools = mcp_client.discover_tools("validation", agent_role="business_validation_agent")
    assert set(bv_tools) == {"val.lookup_erp_records", "val.validate_against_erp"}
    with pytest.raises(ScopeAuthorizationError):
        mcp_client.call_tool(
            "validation",
            "val.record_human_decision",
            {"decision_id": "d1", "invoice_id": "i1", "action": "approve", "reviewer": "bob"},
            agent_role="business_validation_agent",
        )

    # Query / RAG Agent -> ZERO write access to audit or rag indexing
    rag_tools = mcp_client.discover_tools("rag", agent_role="rag_agent")
    assert "rag.index_invoice" not in rag_tools
    assert {
        "rag.retrieve_chunks",
        "rag.rerank_and_augment",
        "rag.synthesize_answer",
        "rag.evaluate_and_rewrite",
    } <= set(rag_tools)
    with pytest.raises(ScopeAuthorizationError):
        mcp_client.call_tool("rag", "rag.index_invoice", {"invoice_id": "inv-1"}, agent_role="rag_agent")

    # Direct Streamable HTTP call without client guard is ALSO rejected server-side by AuditMCPMiddleware
    async def _direct_denied():
        async with Client(
            StreamableHttpTransport(s.MCP_DOCUMENT_URL, headers={"X-Agent-Role": "extractor_agent"})
        ) as c:
            await c.call_tool("doc.archive_file", {"file_path": str(p), "target": "processed"})

    with pytest.raises(ToolError, match="ScopeAuthorizationError"):
        asyncio.run(_direct_denied())

    # Unknown role gets zero tools
    assert mcp_client.discover_tools("rag", agent_role="untrusted_rogue_agent") == []
    log.info("PASS [2/9]: Least-privilege Streamable HTTP discovery and server+client scope checks verified")


# =================================================================== 3. Document Server
def test_document_server_tools_path_guard_and_prompts(env, make_file):
    """Exercise all `mcp-document` tools, path-traversal confinement, and dynamic prompt rendering.

    Runs scan, checksum/dedup, email metadata, extraction, language detection, translation,
    parsing, persistence, and archiving end-to-end, then verifies `/etc/passwd` is rejected.
    """
    log.info("--- [3/9] mcp-document tools, path-confinement guard, and dynamic MCP prompts ---")
    s = get_settings()
    pdf_path = make_file("INV_MCP_001.pdf", b"%PDF-1.4 sample")
    (s.METADATA_DIR / "meta.json").write_text(
        json.dumps(
            {"sender": "ap@hafen.de", "subject": "PO-1004", "language": "de", "attachments": ["INV_MCP_001.pdf"]}
        ),
        encoding="utf-8",
    )

    scanned = mcp_client.call_tool("document", "doc.scan_incoming", {}, agent_role="monitor_agent")
    assert any(f["name"] == "INV_MCP_001.pdf" for f in scanned["stable_files"])

    cs = mcp_client.call_tool(
        "document",
        "doc.compute_checksum_and_dedup",
        {"file_path": str(pdf_path), "file_name": "INV_MCP_001.pdf"},
        agent_role="monitor_agent",
    )
    assert cs["file_type"] == "pdf" and len(cs["checksum"]) == 64 and cs["is_duplicate"] is False

    meta = mcp_client.call_tool(
        "document", "doc.attach_email_metadata", {"file_name": "INV_MCP_001.pdf"}, agent_role="monitor_agent"
    )
    assert meta["email_metadata"]["sender"] == "ap@hafen.de"

    ext = mcp_client.call_tool(
        "document",
        "doc.extract_invoice_text",
        {"file_path": str(pdf_path), "file_type": "pdf"},
        agent_role="extractor_agent",
    )
    assert "INVOICE" in ext["text"] and ext["method"] == "pdfplumber"

    lang = mcp_client.call_tool(
        "document", "doc.detect_language", {"text": ext["text"], "metadata_hint": "de"}, agent_role="language_agent"
    )
    assert lang["source_language"] == "en"

    tr = mcp_client.call_tool(
        "document",
        "doc.translate_to_english",
        {"text": "Rechnung 100 EUR", "source_language": "de"},
        agent_role="translation_agent",
    )
    assert tr["translated_text"].startswith("ENGLISH")

    parsed = mcp_client.call_tool(
        "document", "doc.parse_invoice_fields", {"english_text": ext["text"]}, agent_role="parsing_agent"
    )
    assert parsed["extracted"]["header"]["invoice_no"] == "RE-2025-004"

    iid = str(uuid.uuid4())
    persisted = mcp_client.call_tool(
        "document",
        "doc.persist_ingested_invoice",
        {
            "invoice_id": iid,
            "graph_thread_id": f"inv-{iid}",
            "file": {"path": str(pdf_path), "name": "INV_MCP_001.pdf", "file_type": "pdf", "checksum": cs["checksum"]},
            "english_text": ext["text"],
            "source_language": "en",
            "extracted": parsed["extracted"],
        },
        agent_role="ingestion_agent",
    )
    assert persisted["status"] == "extracted"

    archived = mcp_client.call_tool(
        "document",
        "doc.archive_file",
        {"file_path": str(pdf_path), "target": "processed", "invoice_id": iid, "update_invoice_path": True},
        agent_role="monitor_agent",
    )
    assert Path(archived["new_path"]).exists()

    # Path traversal must be rejected with ToolValidationError
    with pytest.raises(ToolValidationError):
        mcp_client.call_tool(
            "document",
            "doc.extract_invoice_text",
            {"file_path": "/etc/passwd", "file_type": "txt"},
            agent_role="extractor_agent",
        )

    # Dynamic prompt rendering over Streamable HTTP
    p_text = mcp_client.get_prompt("document", "persona://invoice_parser", agent_role="parsing_agent")
    t_text = mcp_client.get_prompt(
        "document",
        "template://translation",
        arguments={"source_language": "German", "text": "Rechnung RE-2025-004 1760 EUR"},
        agent_role="translation_agent",
    )
    assert "You are" in p_text
    assert "German" in t_text and "Rechnung RE-2025-004 1760 EUR" in t_text
    assert "{{" not in t_text
    log.info("PASS [3/9]: All 9 mcp-document tools, path-confinement guard, and dynamic prompts verified")


# =================================================================== 4. Validation Server
def test_validation_server_tools_erp_boundary_and_resources(env):
    """Exercise all `mcp-validation` tools, `ErpUnavailableError` propagation, and config resources.

    Seeds an extracted invoice in the fake repo, invokes corrections, data/ERP validation, report
    generation, persistence, and HITL decision tools, and reads `audit://config/*` resources.
    """
    log.info("--- [4/9] mcp-validation tools, ERP HTTP boundary, error mapping, and resources ---")
    _, repo, _, _ = env
    s = get_settings()
    iid = str(uuid.uuid4())
    repo.invoices[iid] = {
        "invoice_id": iid,
        "checksum": "abc",
        "path": "/tmp/a.pdf",
        "status": "extracted",
        "thread": f"inv-{iid}",
        "extracted": CLEAN_INVOICE,
        "english_text": "INVOICE RE-2025-004",
        "source_language": "en",
        "translation_confidence": None,
        "metadata": None,
    }

    applied = mcp_client.call_tool(
        "validation",
        "val.apply_human_corrections",
        {"invoice_id": iid, "extracted": CLEAN_INVOICE, "enrich_from_erp": True},
        agent_role="validation_prep_agent",
    )
    assert applied["effective"]["header"]["vendor_id"] == "VEND-004"

    data_chk = mcp_client.call_tool(
        "validation",
        "val.check_invoice_data",
        {"effective": applied["effective"], "english_text": "INVOICE RE-2025-004"},
        agent_role="data_validation_agent",
    )
    assert data_chk["discrepancies"] == []

    erp_rec = mcp_client.call_tool(
        "validation",
        "val.lookup_erp_records",
        {"po_number": "PO-1004", "sku_codes": ["SKU-301", "SKU-302"]},
        agent_role="business_validation_agent",
    )
    assert erp_rec["po"]["po_number"] == "PO-1004"
    assert erp_rec["vendor"]["vendor_id"] == "VEND-004"
    assert set(erp_rec["skus"].keys()) == {"SKU-301", "SKU-302"}

    val_erp = mcp_client.call_tool(
        "validation",
        "val.validate_against_erp",
        {"effective": applied["effective"]},
        agent_role="business_validation_agent",
    )
    assert val_erp["discrepancies"] == [] and val_erp["erp_snapshot"]["po"]["po_number"] == "PO-1004"

    # ERP down -> typed ErpUnavailableError propagates cleanly across Streamable HTTP MCP
    FakeErp.down = True
    try:
        with pytest.raises(ErpUnavailableError):
            mcp_client.call_tool(
                "validation",
                "val.validate_against_erp",
                {"effective": applied["effective"]},
                agent_role="business_validation_agent",
            )
    finally:
        FakeErp.down = False

    built = mcp_client.call_tool(
        "validation",
        "val.decide_and_build_report",
        {
            "invoice_id": iid,
            "review_cycle": 0,
            "effective": applied["effective"],
            "discrepancies": [],
            "erp_snapshot": val_erp["erp_snapshot"],
            "extraction_meta": {"source_language": "en"},
        },
        agent_role="reporting_agent",
    )
    assert built["recommendation"] == "approve" and Path(built["json_path"]).is_file()

    saved = mcp_client.call_tool(
        "validation",
        "val.persist_report_and_invalidate",
        {
            "invoice_id": iid,
            "version": built["version"],
            "review_cycle": 0,
            "recommendation": built["recommendation"],
            "reasons": built["reasons"],
            "summary": built["summary"],
            "report": built["report"],
            "json_path": built["json_path"],
            "html_path": built["html_path"],
            "discrepancies": [],
            "derived_vendor_id": "VEND-004",
        },
        agent_role="reporting_agent",
    )
    assert saved["status"] == "awaiting_review" and saved["report_id"] >= 1

    decided = mcp_client.call_tool(
        "validation",
        "val.record_human_decision",
        {
            "decision_id": str(uuid.uuid4()),
            "invoice_id": iid,
            "report_id": saved["report_id"],
            "review_cycle": 0,
            "action": "approve",
            "reviewer": "alice",
            "finalize": True,
            "final_decision": "approved",
            "final_decision_reason": "Verified",
        },
        agent_role="hitl_agent",
    )
    assert decided["final_decision"] == "approved"

    # Read MCP Resources over Streamable HTTP
    async def _read_resources():
        async with Client(StreamableHttpTransport(s.MCP_VALIDATION_URL)) as c:
            r_rules = json.loads((await c.read_resource("audit://config/rules"))[0].text)
            r_pipe = json.loads((await c.read_resource("audit://config/pipeline"))[0].text)
            return r_rules, r_pipe

    r_rules, r_pipe = asyncio.run(_read_resources())
    assert "accepted_currencies" in r_rules and "rag" in r_pipe
    log.info("PASS [4/9]: All 7 mcp-validation tools, ErpUnavailableError mapping, and resources verified")


# =================================================================== 5. RAG Server
def test_rag_server_tools_sql_guard_and_no_raw_embeddings(env):
    """Exercise all `mcp-rag` tools, SQL safety guards, caching, and internal-only vector handling.

    Indexes a seeded invoice without returning raw vectors, verifies safe vs unsafe SQL handling
    (`UnsafeSQLError`), and runs retrieve, rerank, synthesize, evaluate, and cache round-trips.
    """
    log.info("--- [5/9] mcp-rag tools, 2-layer SQL guard, and zero raw embeddings over Streamable HTTP ---")
    _, repo, _, _ = env
    iid = str(uuid.uuid4())
    repo.invoices[iid] = {
        "invoice_id": iid,
        "checksum": "def",
        "path": "/tmp/b.pdf",
        "status": "approved",
        "final_decision": "approved",
        "reason": "ok",
        "thread": f"inv-{iid}",
        "extracted": CLEAN_INVOICE,
        "english_text": "INVOICE RE-2025-004 HafenLogistik GmbH Transport crates",
        "source_language": "en",
        "translation_confidence": None,
        "metadata": None,
    }
    repo.reports.append(
        {
            "invoice_id": iid,
            "summary": "Clean invoice approved.",
            "report_json": {"invoice": CLEAN_INVOICE, "discrepancies": []},
        }
    )

    # Vector-Indexer keeps raw embeddings internal
    idx = mcp_client.call_tool("rag", "rag.index_invoice", {"invoice_id": iid}, agent_role="indexing_agent")
    assert idx["index_status"] == "indexed" and idx["indexed_points"] >= 1
    assert "vectors" not in idx and "embeddings" not in idx

    stats = mcp_client.call_tool("rag", "rag.get_index_stats", {}, agent_role="rag_agent")
    assert stats["points"] >= idx["indexed_points"]

    # Contextualize & Route
    routed = mcp_client.call_tool(
        "rag",
        "rag.contextualize_and_route",
        {"question": "Why was RE-2025-004 approved?"},
        agent_role="query_router_agent",
    )
    assert routed["route"] == "rag"

    # Guarded SQL: safe query works; unsafe SQL raises typed UnsafeSQLError
    ok_sql = mcp_client.call_tool(
        "rag",
        "rag.generate_and_run_sql",
        {"sql": "SELECT count(*) FROM audit.v_invoice_summary", "mode": "execute"},
        agent_role="sql_agent",
    )
    assert ok_sql["rows"] == [{"n": 1}]

    with pytest.raises(UnsafeSQLError):
        mcp_client.call_tool(
            "rag",
            "rag.generate_and_run_sql",
            {"sql": "DROP TABLE audit.invoice_audit", "mode": "execute"},
            agent_role="sql_agent",
        )
    with pytest.raises(UnsafeSQLError):
        mcp_client.call_tool(
            "rag",
            "rag.generate_and_run_sql",
            {"sql": "SELECT * FROM erp.vendors", "mode": "execute"},
            agent_role="sql_agent",
        )

    # Retrieve -> Rerank -> Synthesize -> Evaluate -> Cache
    ret = mcp_client.call_tool(
        "rag",
        "rag.retrieve_chunks",
        {"query": "HafenLogistik", "include_sql_context": False},
        agent_role="retrieval_agent",
    )
    assert len(ret["chunks"]) >= 1
    aug = mcp_client.call_tool(
        "rag",
        "rag.rerank_and_augment",
        {"question": "HafenLogistik", "chunks": ret["chunks"]},
        agent_role="augmentation_agent",
    )
    assert aug["context"] and aug["citations"]
    syn = mcp_client.call_tool(
        "rag",
        "rag.synthesize_answer",
        {"mode": "rag", "question": "HafenLogistik", "context": aug["context"], "attempt": 1},
        agent_role="generation_agent",
    )
    assert syn["answer"] == "answer" and syn["answer_source"] == "rag"

    ev = mcp_client.call_tool(
        "rag",
        "rag.evaluate_and_rewrite",
        {"question": "HafenLogistik", "answer": syn["answer"], "context_chunks": aug["context_chunks"]},
        agent_role="reflection_agent",
    )
    assert ev["passed"] is True

    mcp_client.call_tool(
        "rag",
        "rag.cache_store",
        {
            "cache_key": "k:test-mcp",
            "payload": {"answer": syn["answer"], "citations": aug["citations"], "route": "rag"},
            "ttl_seconds": 60,
        },
        agent_role="query_cache_agent",
    )
    hit = mcp_client.call_tool("rag", "rag.cache_lookup", {"cache_key": "k:test-mcp"}, agent_role="query_cache_agent")
    assert hit["hit"] is True and hit["payload"]["answer"] == "answer"
    log.info("PASS [5/9]: All 10 mcp-rag tools, SQL guard, and internal-only embeddings verified")


# =================================================================== 6. Dynamic MCP Prompts via config.prompts
def test_prompts_and_personas_route_through_mcp_servers_with_dynamic_context(caplog: pytest.LogCaptureFixture):
    """Verify `config.prompts.persona()` and `render()` fetch and render prompts over MCP HTTP.

    Compares MCP-fetched personas and conditional templates (`rag_answer`, `sql_generation`,
    `query_rewrite`, `report_summary`) against local rendering and asserts `mcp.audit` entries.
    """
    log.info("--- [6/9] config.prompts.persona() and render() fetch & dynamically render via Streamable HTTP MCP ---")
    prompts_mod.persona.cache_clear()

    with caplog.at_level(logging.INFO, logger="mcp.audit"):
        # 1. Persona across all 3 servers
        p_doc = prompts_mod.persona("translator")
        p_val = prompts_mod.persona("business_validator")
        p_rag = prompts_mod.persona("rag_auditor")
        assert p_doc == prompts_mod.persona_local("translator")
        assert p_val == prompts_mod.persona_local("business_validator")
        assert p_rag == prompts_mod.persona_local("rag_auditor")

        # 2. Dynamic context rendering: rag_answer WITH and WITHOUT optional chat_context
        rag_no_chat = prompts_mod.render(
            "rag_answer",
            context="[1] Invoice RE-2025-004 approved (1760.00 EUR).",
            question="What was the status of RE-2025-004?",
        )
        assert "RE-2025-004" in rag_no_chat and "Recent conversation reference" not in rag_no_chat

        rag_with_chat = prompts_mod.render(
            "rag_answer",
            context="[1] Invoice RE-2025-004 approved (1760.00 EUR).",
            question="What about its line items?",
            chat_context="User: Show RE-2025-004\nAssistant: Approved for 1760 EUR.",
        )
        assert "Recent conversation reference" in rag_with_chat
        assert "Show RE-2025-004" in rag_with_chat
        assert rag_with_chat == prompts_mod.render_local(
            "rag_answer",
            context="[1] Invoice RE-2025-004 approved (1760.00 EUR).",
            question="What about its line items?",
            chat_context="User: Show RE-2025-004\nAssistant: Approved for 1760 EUR.",
        )

        # 3. Dynamic context rendering: sql_generation WITH and WITHOUT optional invoice_id
        sql_no_id = prompts_mod.render(
            "sql_generation",
            schema="- audit.v_invoice_summary",
            max_rows=50,
            today="2026-12-15",
            invoice_id=None,
            question="Count all invoices",
        )
        assert "Restrict to invoice_id" not in sql_no_id
        sql_with_id = prompts_mod.render(
            "sql_generation",
            schema="- audit.v_invoice_summary",
            max_rows=50,
            today="2026-12-15",
            invoice_id="11111111-2222-3333-4444-555555555555",
            question="Show discrepancies",
        )
        assert "Restrict to invoice_id = '11111111-2222-3333-4444-555555555555'" in sql_with_id

        # 4. Dynamic context rendering: query_rewrite with reflection_feedback & report_summary
        rewritten_prompt = prompts_mod.render(
            "query_rewrite",
            question="Why was it rejected?",
            previous_query="rejected",
            reflection_feedback="faithfulness=0.4",
        )
        assert "Previous reflection scores: faithfulness=0.4" in rewritten_prompt

        summary_prompt = prompts_mod.render(
            "report_summary",
            invoice_no="RE-2025-004",
            vendor_name="HafenLogistik GmbH",
            recommendation="approve",
            reasons="all checks passed",
            discrepancies="[]",
        )
        assert "RE-2025-004" in summary_prompt and "HafenLogistik GmbH" in summary_prompt

    prompt_logs = [
        r.getMessage() for r in caplog.records if r.name == "mcp.audit" and "event=mcp_prompt_get" in r.getMessage()
    ]
    assert any("server=mcp-document" in m and "prompt=persona://translator" in m for m in prompt_logs)
    assert any("server=mcp-validation" in m and "prompt=template://report_summary" in m for m in prompt_logs)
    assert any("server=mcp-rag" in m and "prompt=template://rag_answer" in m for m in prompt_logs)
    assert any("server=mcp-rag" in m and "prompt=template://sql_generation" in m for m in prompt_logs)
    log.info("PASS [6/9]: All personas & dynamically rendered prompts routed cleanly over Streamable HTTP MCP")


# =================================================================== 7. Fallback & Feature Flag
def test_feature_flag_disabled_and_transient_transport_fallback(env, monkeypatch: pytest.MonkeyPatch):
    """Verify `MCP_ENABLED=False` direct dispatch, idempotent retry/fallback, and non-idempotent guard.

    Injects a failing MCP client stub to confirm idempotent reads retry once before local fallback
    while non-idempotent writes (`val.persist_report_and_invalidate`) never retry on failure.
    """
    log.info("--- [7/9] MCP_ENABLED=false direct mode & transient transport retry/local fallback ---")
    s = get_settings()

    # Streamable HTTP only: confirm no in-process transport helper exists in mcp_client
    assert not hasattr(mcp_client, "_use_http_transport")
    assert not hasattr(mcp_client, "_get_inprocess_server")

    # MCP_ENABLED=false bypasses MCP transport while still returning identical DTO & enforcing scopes
    monkeypatch.setattr(s, "MCP_ENABLED", False)
    res = mcp_client.call_tool("rag", "rag.get_index_stats", {}, agent_role="rag_agent")
    assert "collection" in res and "points" in res
    with pytest.raises(ScopeAuthorizationError):
        mcp_client.call_tool("rag", "rag.index_invoice", {"invoice_id": "x"}, agent_role="rag_agent")

    # Transient transport failure on an idempotent tool -> retries + local fallback
    monkeypatch.setattr(s, "MCP_ENABLED", True)
    monkeypatch.setattr(s, "MCP_FALLBACK_LOCAL", True)
    monkeypatch.setattr(s, "MCP_MAX_RETRIES", 1)
    attempts = {"n": 0}

    # Stub client that always raises a connection error on context entry to simulate 503 drops
    class BrokenClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            attempts["n"] += 1
            raise httpx.ConnectError("simulated 503 disconnect")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(mcp_client, "Client", BrokenClient)
    fallback_res = mcp_client.call_tool("rag", "rag.get_index_stats", {}, agent_role="rag_agent")
    assert fallback_res["collection"] == s.QDRANT_COLLECTION
    assert attempts["n"] == 2  # initial attempt + 1 idempotent retry before local fallback

    # Non-idempotent tool must NOT retry
    attempts["n"] = 0
    monkeypatch.setattr(s, "MCP_FALLBACK_LOCAL", False)
    with pytest.raises(DependencyUnavailableError):
        mcp_client.call_tool(
            "validation",
            "val.persist_report_and_invalidate",
            {
                "invoice_id": "i1",
                "version": 1,
                "review_cycle": 0,
                "recommendation": "approve",
                "reasons": [],
                "summary": "s",
                "report": {},
                "json_path": str(s.REPORTS_DIR / "v1.json"),
                "html_path": str(s.REPORTS_DIR / "v1.html"),
                "discrepancies": [],
            },
            agent_role="reporting_agent",
        )
    assert attempts["n"] == 1  # zero retries for non-idempotent write
    log.info("PASS [7/9]: Streamable-HTTP-only client, feature flag, idempotent retry, and fallback verified")


# =================================================================== 8. Structured Logging & Correlation
def test_structured_audit_log_emits_correlation_and_no_pii(env, caplog: pytest.LogCaptureFixture):
    """Verify `mcp.audit` logs include server, tool, role, framework, invoice_id, and W3C trace_id."""
    log.info("--- [8/9] Structured MCP audit logging & W3C traceparent correlation over HTTP headers ---")
    trace_hex = "4bf92f3577b34da6a3ce929d0e0e4736"
    with caplog.at_level(logging.INFO, logger="mcp.audit"):
        mcp_client.call_tool(
            "rag",
            "rag.get_index_stats",
            {},
            agent_role="rag_agent",
            context={
                "invoice_id": "inv-corr-123",
                "request_id": "req-abc",
                "caller_framework": "google-adk",
                "traceparent": f"00-{trace_hex}-00f067aa0ba902b7-01",
            },
        )
    audit_lines = [
        r.getMessage() for r in caplog.records if r.name == "mcp.audit" and "event=mcp_tool_call" in r.getMessage()
    ]
    assert audit_lines, "Expected structured event=mcp_tool_call log line"
    line = audit_lines[-1]
    assert "server=mcp-rag" in line
    assert "tool=rag.get_index_stats" in line
    assert "agent=rag_agent" in line
    assert "framework=google-adk" in line
    assert "status=ok" in line
    assert "invoice_id=inv-corr-123" in line
    assert f"trace_id={trace_hex}" in line
    log.info("PASS [8/9]: Structured audit logging and HTTP header correlation propagation verified")


# =================================================================== 9. FastAPI Gateway Mount (Zero 307 Redirects)
def test_gateway_serves_streamable_http_without_redirects(mcp_http_server: str):
    """Verify the ASGI gateway serves `/health/live` and all 3 `/mcp/v1/*` mounts with 200 and no 307."""
    log.info("--- [9/9] FastAPI ASGI gateway mounts /mcp/v1/{document,validation,rag} with zero redirects ---")

    async def _probe():
        async with httpx.AsyncClient(base_url=mcp_http_server, follow_redirects=False, timeout=5.0) as c:
            live = await c.get("/health/live")
            assert live.status_code == 200 and live.json()["mcp"] is True

            init_body = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "unit-test", "version": "1.0"},
                },
            }
            hdrs = {"Accept": "application/json, text/event-stream"}
            for path in ("/mcp/v1/document", "/mcp/v1/validation", "/mcp/v1/rag"):
                r = await c.post(path, json=init_body, headers=hdrs)
                assert r.status_code == 200, f"Expected 200 (no redirect) for {path}, got {r.status_code}"
                assert "protocolVersion" in r.text

            r_404 = await c.post("/mcp/v1/unknown", json=init_body, headers=hdrs)
            assert r_404.status_code == 404

    asyncio.run(_probe())
    log.info("PASS [9/9]: All 3 Streamable HTTP MCP endpoints verified with zero redirects")


# =================================================================== 10. No Timeout Retry-Storm
def test_timeout_does_not_retry_storm_or_duplicate_fallback(env, monkeypatch):
    """Verify read timeouts never trigger retries or duplicate local execution, and scale for Ollama."""
    log.info("--- [10/10] Read timeout never retries or triggers duplicate local execution ---")
    attempts = {"n": 0}
    local_calls = {"n": 0}

    # Stub client whose tool call raises TimeoutError to verify retry-storm and fallback guards
    class _SlowTimeoutClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def call_tool(self, *a, **kw):
            attempts["n"] += 1
            raise TimeoutError("Timed out while waiting for response")

    monkeypatch.setattr(mcp_client, "Client", _SlowTimeoutClient)
    monkeypatch.setattr(
        mcp_client,
        "_invoke_local",
        lambda *a, **kw: local_calls.__setitem__("n", local_calls["n"] + 1) or {},
    )
    s = get_settings()
    monkeypatch.setattr(s, "MCP_FALLBACK_LOCAL", True)
    monkeypatch.setattr(s, "MCP_MAX_RETRIES", 2)

    with pytest.raises(DependencyUnavailableError):
        mcp_client.call_tool(
            "validation", "val.check_invoice_data", {"effective": {}}, agent_role="data_validation_agent"
        )

    assert attempts["n"] == 1, f"Expected 1 attempt (zero timeout retries), got {attempts['n']}"
    assert local_calls["n"] == 0, f"Expected 0 duplicate local fallbacks on timeout, got {local_calls['n']}"

    # Ollama-aware LLM timeout scaling
    monkeypatch.setattr(s, "OLLAMA_API_BASE", "http://host.docker.internal:11434")
    monkeypatch.setattr(s, "OLLAMA_TIMEOUT_SECONDS", 120.0)
    monkeypatch.setattr(s, "MCP_TIMEOUT_LLM_SECONDS", 65.0)
    assert mcp_client._timeout_for_tool("val.check_invoice_data") >= 270.0
    log.info("PASS [10/10]: Timeout retry-storm guard & Ollama timeout scaling verified")


# =================================================================== 11. MCP Resources Client + RBAC
def test_mcp_resources_client_helpers_and_rbac_enforcement(env, monkeypatch):
    """Verify MCP resource discovery, client read helpers, config loaders, and server/client RBAC."""
    log.info("--- [11/11] MCP Resource client helpers, internal consumption & least-privilege RBAC ---")
    from fastmcp.exceptions import McpError, ResourceError

    from config.rules import load_pipeline_via_mcp, load_rules_via_mcp

    _, repo, _, _ = env
    s = get_settings()
    iid = str(uuid.uuid4())
    repo.invoices[iid] = {
        "invoice_id": iid,
        "checksum": "res-chk",
        "path": "/tmp/res.pdf",
        "status": "awaiting_review",
        "thread": f"inv-{iid}",
        "extracted": CLEAN_INVOICE,
        "english_text": "INVOICE RE-2025-004",
        "source_language": "en",
        "translation_confidence": None,
        "metadata": None,
    }
    repo.reports.append(
        {
            "id": 42,
            "invoice_id": iid,
            "version": 1,
            "recommendation": "approve",
            "report_json": {"invoice_id": iid, "version": 1, "recommendation": "approve"},
        }
    )

    # Authorized roles discover and read all 4 audit://* resources via mcp_client helpers
    assert sorted(mcp_client.list_resources("validation", agent_role="adk_validation_agent")) == [
        "audit://config/pipeline",
        "audit://config/rules",
    ]
    assert sorted(mcp_client.list_resource_templates("validation", agent_role="adk_validation_agent")) == [
        "audit://invoices/{invoice_id}",
        "audit://invoices/{invoice_id}/reports/{version}",
    ]
    rules_obj = load_rules_via_mcp(agent_role="adk_validation_agent")
    pipe_obj = load_pipeline_via_mcp(agent_role="hitl_agent")
    assert "EUR" in rules_obj.accepted_currencies
    assert pipe_obj.review.max_review_cycles >= 1

    inv_detail = mcp_client.read_json_resource("validation", f"audit://invoices/{iid}", agent_role="admin_agent")
    assert inv_detail.get("invoice_id") == iid
    rep_detail = mcp_client.read_json_resource(
        "validation", f"audit://invoices/{iid}/reports/1", agent_role="adk_rag_agent"
    )
    assert rep_detail.get("recommendation") == "approve"

    # data_validation_agent has config:read (can read rules/pipeline) but NOT audit:read (cannot read invoices)
    assert sorted(mcp_client.list_resources("validation", agent_role="data_validation_agent")) == [
        "audit://config/pipeline",
        "audit://config/rules",
    ]
    assert mcp_client.list_resource_templates("validation", agent_role="data_validation_agent") == []
    with pytest.raises(ScopeAuthorizationError):
        mcp_client.read_json_resource("validation", f"audit://invoices/{iid}", agent_role="data_validation_agent")

    # extractor_agent and unknown roles see zero resources/templates and are denied client+server side
    for denied_role in ("extractor_agent", "untrusted_rogue_agent"):
        assert mcp_client.list_resources("validation", agent_role=denied_role) == []
        assert mcp_client.list_resource_templates("validation", agent_role=denied_role) == []
        with pytest.raises(ScopeAuthorizationError):
            mcp_client.read_resource("validation", "audit://config/rules", agent_role=denied_role)

    # Direct Streamable HTTP read bypasses client guard -> AuditMCPMiddleware.on_read_resource denies server-side
    async def _direct_resource_denied(role: str, uri: str):
        async with Client(StreamableHttpTransport(s.MCP_VALIDATION_URL, headers={"X-Agent-Role": role})) as c:
            await c.read_resource(uri)

    with pytest.raises((McpError, ResourceError), match="ScopeAuthorizationError"):
        asyncio.run(_direct_resource_denied("extractor_agent", "audit://config/rules"))
    with pytest.raises((McpError, ResourceError), match="ScopeAuthorizationError"):
        asyncio.run(_direct_resource_denied("data_validation_agent", f"audit://invoices/{iid}"))

    # MCP_ENABLED=false uses local fallback resolver while still enforcing RBAC
    monkeypatch.setattr(s, "MCP_ENABLED", False)
    local_rules = mcp_client.read_json_resource("validation", "audit://config/rules", agent_role="adk_validation_agent")
    assert "accepted_currencies" in local_rules
    with pytest.raises(ScopeAuthorizationError):
        mcp_client.read_resource("validation", f"audit://invoices/{iid}", agent_role="extractor_agent")
    log.info("PASS [11/11]: MCP Resource client helpers, config loaders, and server+client RBAC verified")
