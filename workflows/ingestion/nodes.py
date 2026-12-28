"""Ingestion nodes: routes all document monitoring, extraction, language,
translation, parsing, persistence, and archiving tools through FastMCP (``mcp-document``)."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from core_agents.domain import FileType, InvoiceStatus
from config.config import get_settings  # noqa: F401 - preserved for test compatibility
from config.rules import load_pipeline
from integrations import guardrails, mcp_client, repositories as repo
from workflows.common import FAIL, error_record, guarded

log = logging.getLogger(__name__)
State = dict[str, Any]


def _ctx(state: State) -> dict[str, Any]:
    """Extract ``invoice_id`` and ``thread_id`` identifiers for MCP tool call context."""
    return {
        "invoice_id": state.get("invoice_id") or "",
        "thread_id": state.get("graph_thread_id") or "",
    }


@guarded("compute_checksum")
def compute_checksum(state: State) -> State:
    """Compute file checksum, type, and size via ``doc.compute_checksum_and_dedup`` and log arrival."""
    f = dict(state["file"])
    res = mcp_client.call_tool(
        "document",
        "doc.compute_checksum_and_dedup",
        {
            "file_path": f["path"],
            "file_name": f.get("name"),
            "record_event": True,
            "check_duplicate": False,
        },
        agent_role="monitor_agent",
        context=_ctx(state),
    )
    f.update(
        name=res["file_name"],
        ext=res["ext"],
        file_type=res["file_type"],
        size_bytes=res["size_bytes"],
        checksum=res["checksum"],
    )
    log.info("checksum %s… for %s", res["checksum"][:12], f["name"])
    return {"file": f, "status": InvoiceStatus.NEW}


def attach_metadata(state: State) -> State:
    """Optional e-mail metadata (.json listing this file in `attachments`)."""
    res = mcp_client.call_tool(
        "document",
        "doc.attach_email_metadata",
        {"file_name": state["file"]["name"]},
        agent_role="monitor_agent",
        context=_ctx(state),
    )
    meta = res.get("email_metadata")
    if meta:
        log.info("metadata found for %s (sender=%s)", state["file"]["name"], meta.get("sender"))
    return {"email_metadata": meta}


@guarded("check_duplicate")
def check_duplicate(state: State) -> State:
    """Check whether the file checksum already exists in Postgres and mark ``DUPLICATE`` if found."""
    f = state["file"]
    res = mcp_client.call_tool(
        "document",
        "doc.compute_checksum_and_dedup",
        {
            "file_path": f["path"],
            "file_name": f.get("name"),
            "checksum": f.get("checksum"),
            "record_event": False,
            "check_duplicate": True,
        },
        agent_role="monitor_agent",
        context=_ctx(state),
    )
    if res.get("is_duplicate"):
        return {"status": InvoiceStatus.DUPLICATE, "duplicate_of": res.get("duplicate_of")}
    return {"duplicate_of": None}


def route_after_duplicate_check(state: State) -> str:
    """Route to failure handler, duplicate archiver, or the extractor matching ``file_type``."""
    if state.get("status") == InvoiceStatus.FAILED:
        return FAIL
    if state.get("status") == InvoiceStatus.DUPLICATE:
        return "record_duplicate"
    return {
        FileType.PDF: "extract_pdf",
        FileType.DOCX: "extract_docx",
        FileType.PNG: "extract_image",
        FileType.TXT: "extract_text",
    }[FileType(state["file"]["file_type"])]


def record_duplicate(state: State) -> State:
    """Move a duplicate file into the ``duplicates`` folder and record a duplicate file event."""
    f = state["file"]
    res = mcp_client.call_tool(
        "document",
        "doc.archive_file",
        {
            "file_path": f["path"],
            "target": "duplicates",
            "tag": "dup",
            "record_duplicate_event": True,
            "duplicate_of": state.get("duplicate_of"),
            "checksum": f.get("checksum"),
            "file_name": f.get("name"),
        },
        agent_role="monitor_agent",
        context=_ctx(state),
    )
    new_path = res["new_path"]
    log.info("%s is a duplicate of %s", f["name"], state.get("duplicate_of"))
    return {"file": {**f, "path": new_path}, "status": InvoiceStatus.DUPLICATE}


def _extract_via_mcp(state: State, file_type: str) -> State:
    """Extract raw text via ``doc.extract_invoice_text`` and run input guardrails for LLM safety.

    Preserves unmodified ``raw_text`` for Postgres audit storage while returning a sanitized
    copy and any guardrail findings for downstream translation and parsing steps.
    """
    res = mcp_client.call_tool(
        "document",
        "doc.extract_invoice_text",
        {"file_path": state["file"]["path"], "file_type": file_type},
        agent_role="extractor_agent",
        context=_ctx(state),
    )
    raw_text = res["text"]
    log.info("extracted %d chars via %s", len(raw_text), res["method"])
    # RAI Guardrails (G1+G2+G3): keep raw_text 100% immutable for Postgres while
    # sanitizing a transient copy for LLM translation/parsing and recording findings.
    gr = guardrails.check_document_input(
        raw_text,
        state.get("email_metadata"),
        invoice_id=state.get("invoice_id"),
        source="document_ingestion",
        framework="langgraph",
    )
    return {
        "raw_text": raw_text,
        "sanitized_text": gr.sanitized_text,
        "guardrail_findings": gr.to_extras_records(),
        "extraction_method": res["method"],
        "ocr_confidence": res.get("ocr_confidence"),
        "page_count": res.get("page_count"),
    }


@guarded("extract_pdf")
def extract_pdf(state: State) -> State:
    """Extract text and page/OCR metadata from a PDF invoice via MCP."""
    return _extract_via_mcp(state, "pdf")


@guarded("extract_docx")
def extract_docx(state: State) -> State:
    """Extract text from a DOCX invoice via MCP."""
    return _extract_via_mcp(state, "docx")


@guarded("extract_image")
def extract_image(state: State) -> State:
    """Extract OCR text and confidence metadata from a PNG image invoice via MCP."""
    return _extract_via_mcp(state, "png")


@guarded("extract_text")
def extract_text(state: State) -> State:
    """Extract text from a plain-text invoice file via MCP."""
    return _extract_via_mcp(state, "txt")


@guarded("detect_language")
def detect_language(state: State) -> State:
    """Detect invoice source language and confidence via MCP using optional email language hints."""
    hint = (state.get("email_metadata") or {}).get("language")
    llm_text = state.get("sanitized_text") or state["raw_text"]
    res = mcp_client.call_tool(
        "document",
        "doc.detect_language",
        {"text": llm_text, "metadata_hint": hint},
        agent_role="language_agent",
        context=_ctx(state),
    )
    lang = res["source_language"]
    conf = float(res["language_confidence"])
    log.info("language %s (%.2f, hint=%s)", lang, conf, hint)
    return {"source_language": lang, "language_confidence": conf}


def route_after_language(state: State) -> str:
    """Skip translation for high-confidence English documents; otherwise route to ``translate``."""
    if state.get("status") == InvoiceStatus.FAILED:
        return FAIL
    english = (
        state.get("source_language") == "en"
        and state.get("language_confidence", 0.0) >= load_pipeline().language.english_min_confidence
    )
    return "parse_structured" if english else "translate"


@guarded("translate")
def translate(state: State) -> State:
    """Translate non-English sanitized invoice text to English via ``doc.translate_to_english``."""
    llm_text = state.get("sanitized_text") or state["raw_text"]
    res = mcp_client.call_tool(
        "document",
        "doc.translate_to_english",
        {"text": llm_text, "source_language": state["source_language"]},
        agent_role="translation_agent",
        context=_ctx(state),
    )
    log.info("translated %s -> en (confidence %.2f)", state["source_language"], res["confidence"])
    return {
        "translated_text": res["translated_text"],
        "translation_confidence": res["confidence"],
        "translation_model": res["model"],
        "english_text": res["translated_text"],
    }


@guarded("parse_structured")
def parse_structured(state: State) -> State:
    """Parse English invoice text into structured header/line items and merge guardrail findings."""
    english_text = state.get("english_text") or state.get("sanitized_text") or state["raw_text"]
    res = mcp_client.call_tool(
        "document",
        "doc.parse_invoice_fields",
        {
            "english_text": english_text,
            "email_metadata": state.get("email_metadata"),
        },
        agent_role="parsing_agent",
        context=_ctx(state),
    )
    extracted = dict(res["extracted"])
    # Merge deduplicated ingestion guardrail findings into extracted.extras for validation
    gr_findings = list(state.get("guardrail_findings") or [])
    if gr_findings:
        extras = dict(extracted.get("extras") or {})
        existing_gr = list(extras.get("guardrails") or [])
        seen_gr = {(x.get("check_code"), x.get("location")) for x in existing_gr if isinstance(x, dict)}
        for rec in gr_findings:
            key = (rec.get("check_code"), rec.get("location"))
            if key not in seen_gr:
                existing_gr.append(rec)
                seen_gr.add(key)
        extras["guardrails"] = existing_gr
        extracted["extras"] = extras
    log.info("parsed invoice %s with %d line items",
             extracted.get("header", {}).get("invoice_no"), len(extracted.get("line_items", [])))
    update: State = {"extracted": extracted, "english_text": english_text}
    if not state.get("translated_text"):
        update.update(translated_text=None, translation_confidence=None, translation_model=None)
    return update


@guarded("persist_ingestion")
def persist_ingestion(state: State) -> State:
    """Persist the extracted invoice header, line items, and text metadata via MCP in one write."""
    res = mcp_client.call_tool(
        "document",
        "doc.persist_ingested_invoice",
        {
            "invoice_id": state["invoice_id"],
            "graph_thread_id": state.get("graph_thread_id"),
            "file": state["file"],
            "email_metadata": state.get("email_metadata"),
            "raw_text": state.get("raw_text"),
            "extraction_method": state.get("extraction_method"),
            "ocr_confidence": state.get("ocr_confidence"),
            "page_count": state.get("page_count"),
            "source_language": state.get("source_language"),
            "language_confidence": state.get("language_confidence"),
            "translated_text": state.get("translated_text"),
            "translation_confidence": state.get("translation_confidence"),
            "translation_model": state.get("translation_model"),
            "english_text": state.get("english_text"),
            "extracted": state["extracted"],
        },
        agent_role="ingestion_agent",
        context=_ctx(state),
    )
    if res.get("status") == "duplicate":
        return {"status": InvoiceStatus.DUPLICATE, "duplicate_of": res.get("duplicate_of")}
    return {"status": InvoiceStatus.EXTRACTED}


def route_after_persist(state: State) -> str:
    """Route to failure handler, duplicate archiver on race-condition duplicate, or ``archive_file``."""
    if state.get("status") == InvoiceStatus.FAILED:
        return FAIL
    if state.get("status") == InvoiceStatus.DUPLICATE:
        return "record_duplicate"
    return "archive_file"


def archive_file(state: State) -> State:
    """The invoice row is committed already: a failed move must not fail the invoice."""
    f = state["file"]
    try:
        res = mcp_client.call_tool(
            "document",
            "doc.archive_file",
            {
                "file_path": f["path"],
                "target": "processed",
                "invoice_id": state["invoice_id"],
                "update_invoice_path": True,
            },
            agent_role="monitor_agent",
            context=_ctx(state),
        )
        return {"file": {**f, "path": res["new_path"]}}
    except Exception as exc:  # noqa: BLE001
        log.exception("archive failed for %s", f["path"])
        return {"errors": [*state.get("errors", []), error_record("archive_file", exc)]}


def handle_failure(state: State) -> State:
    """Move the failed file to failed/ and record the failure (keeping partial text). Never raises."""
    f = dict(state.get("file", {}))
    msg = (state.get("errors") or [{"message": "unknown error"}])[-1]["message"]
    log.error("ingestion failed for %s: %s", f.get("name"), msg)
    new_path = f.get("path")
    try:
        if f.get("path") and Path(f["path"]).exists():
            res = mcp_client.call_tool(
                "document",
                "doc.archive_file",
                {"file_path": f["path"], "target": "failed"},
                agent_role="monitor_agent",
                context=_ctx(state),
            )
            new_path = res["new_path"]
    except Exception:  # noqa: BLE001
        log.exception("could not move %s to failed/", f.get("path"))
    updated_file = {**f, "path": new_path}
    updated_state = {**state, "file": updated_file}
    try:
        if updated_file.get("file_type") and updated_file.get("checksum"):
            repo.insert_failed_invoice(updated_state)
        else:
            repo.record_file_event(
                file_name=updated_file.get("name") or Path(updated_file.get("path", "?")).name,
                file_path=updated_file.get("path", "?"),
                event="failed",
                checksum=updated_file.get("checksum"),
                detail=msg,
            )
    except Exception:  # noqa: BLE001
        log.exception("could not persist the failure for %s", updated_file.get("path"))
    return {"status": InvoiceStatus.FAILED, "file": updated_file}
