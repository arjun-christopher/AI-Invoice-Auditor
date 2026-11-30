"""Ingestion nodes: glue between the graph and agents/."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from config.config import get_settings
from integrations import repositories as repo
from workflows.common import FAIL, error_record, guarded
from agents.domain import SUPPORTED_EXTENSIONS, EmailMetadata, FileType, InvoiceStatus
from agents import extraction, files, language, metadata, parsing, translation
from config.rules import load_pipeline

log = logging.getLogger(__name__)
State = dict[str, Any]


@guarded("compute_checksum")
def compute_checksum(state: State) -> State:
    f = dict(state["file"])
    path = Path(f["path"])
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"unsupported file type {ext!r}")
    size = path.stat().st_size
    max_bytes = get_settings().MAX_FILE_SIZE_MB * 1024 * 1024
    if size == 0:
        raise ValueError("file is empty")
    if size > max_bytes:
        raise ValueError(f"file is {size} bytes, limit is {max_bytes}")
    checksum = files.blake3_file(path)
    f.update(name=f.get("name") or path.name, ext=ext, file_type=SUPPORTED_EXTENSIONS[ext].value,
             size_bytes=size, checksum=checksum)
    repo.record_file_event(file_name=f["name"], file_path=str(path), event="detected", checksum=checksum)
    log.info("checksum %s… for %s", checksum[:12], f["name"])
    return {"file": f, "status": InvoiceStatus.NEW}


def attach_metadata(state: State) -> State:
    """Optional e-mail metadata (.json listing this file in `attachments`)."""
    meta = metadata.find_metadata_for(state["file"]["name"])
    if meta:
        log.info("metadata found for %s (sender=%s)", state["file"]["name"], meta.sender)
    return {"email_metadata": metadata.as_state(meta)}


@guarded("check_duplicate")
def check_duplicate(state: State) -> State:
    existing = repo.find_active_by_checksum(state["file"]["checksum"])
    if existing:
        return {"status": InvoiceStatus.DUPLICATE, "duplicate_of": str(existing["invoice_id"])}
    return {"duplicate_of": None}


def route_after_duplicate_check(state: State) -> str:
    if state.get("status") == InvoiceStatus.FAILED:
        return FAIL
    if state.get("status") == InvoiceStatus.DUPLICATE:
        return "record_duplicate"
    return {FileType.PDF: "extract_pdf", FileType.DOCX: "extract_docx",
            FileType.PNG: "extract_image"}[FileType(state["file"]["file_type"])]


def record_duplicate(state: State) -> State:
    f = state["file"]
    repo.record_file_event(file_name=f["name"], file_path=f["path"], event="duplicate", checksum=f["checksum"],
                           detail=f"same content as invoice {state.get('duplicate_of')}")
    new_path = files.archive_file(f["path"], get_settings().PROCESSED_DIR / "duplicates", tag="dup")
    log.info("%s is a duplicate of %s", f["name"], state.get("duplicate_of"))
    return {"file": {**f, "path": new_path}, "status": InvoiceStatus.DUPLICATE}


def _extraction_update(result) -> State:  # noqa: ANN001
    log.info("extracted %d chars via %s", len(result.text), result.method)
    return {"raw_text": result.text, "extraction_method": result.method,
            "ocr_confidence": result.ocr_confidence, "page_count": result.page_count}


@guarded("extract_pdf")
def extract_pdf(state: State) -> State:
    return _extraction_update(extraction.extract_pdf(Path(state["file"]["path"])))


@guarded("extract_docx")
def extract_docx(state: State) -> State:
    return _extraction_update(extraction.extract_docx(Path(state["file"]["path"])))


@guarded("extract_image")
def extract_image(state: State) -> State:
    return _extraction_update(extraction.extract_image(Path(state["file"]["path"])))


@guarded("detect_language")
def detect_language(state: State) -> State:
    hint = (state.get("email_metadata") or {}).get("language")
    lang, conf = language.detect_language(state["raw_text"], hint=hint)
    log.info("language %s (%.2f, hint=%s)", lang, conf, hint)
    return {"source_language": lang, "language_confidence": float(conf)}


def route_after_language(state: State) -> str:
    if state.get("status") == InvoiceStatus.FAILED:
        return FAIL
    english = (state.get("source_language") == "en"
               and state.get("language_confidence", 0.0) >= load_pipeline().language.english_min_confidence)
    return "parse_structured" if english else "translate"


@guarded("translate")
def translate(state: State) -> State:
    result = translation.translate_to_english(state["raw_text"], state["source_language"])
    log.info("translated %s -> en (confidence %.2f)", state["source_language"], result.confidence)
    return {"translated_text": result.text, "translation_confidence": result.confidence,
            "translation_model": result.model, "english_text": result.text}


@guarded("parse_structured")
def parse_structured(state: State) -> State:
    english_text = state.get("english_text") or state["raw_text"]
    meta = EmailMetadata.model_validate(state["email_metadata"]) if state.get("email_metadata") else None
    parsed = parsing.parse_invoice(english_text, meta)
    log.info("parsed invoice %s with %d line items", parsed.header.invoice_no, len(parsed.line_items))
    update: State = {"extracted": parsed.model_dump(mode="json"), "english_text": english_text}
    if not state.get("translated_text"):
        update.update(translated_text=None, translation_confidence=None, translation_model=None)
    return update


@guarded("persist_ingestion")
def persist_ingestion(state: State) -> State:
    try:
        repo.insert_ingested_invoice(state)
    except repo.DuplicateInvoiceError:
        existing = repo.find_active_by_checksum(state["file"]["checksum"])
        return {"status": InvoiceStatus.DUPLICATE,
                "duplicate_of": str(existing["invoice_id"]) if existing else None}
    return {"status": InvoiceStatus.EXTRACTED}


def route_after_persist(state: State) -> str:
    if state.get("status") == InvoiceStatus.FAILED:
        return FAIL
    if state.get("status") == InvoiceStatus.DUPLICATE:
        return "record_duplicate"
    return "archive_file"


def archive_file(state: State) -> State:
    """The invoice row is committed already: a failed move must not fail the invoice."""
    f = state["file"]
    try:
        new_path = files.archive_file(f["path"], get_settings().PROCESSED_DIR)
        repo.update_file_path(state["invoice_id"], new_path)
        return {"file": {**f, "path": new_path}}
    except Exception as exc:  # noqa: BLE001
        log.exception("archive failed for %s", f["path"])
        return {"errors": [*state.get("errors", []), error_record("archive_file", exc)]}


def handle_failure(state: State) -> State:
    """Record the failure (keeping partial text) and move the file to failed/. Never raises."""
    f = state.get("file", {})
    msg = (state.get("errors") or [{"message": "unknown error"}])[-1]["message"]
    log.error("ingestion failed for %s: %s", f.get("name"), msg)
    try:
        if f.get("file_type") and f.get("checksum"):
            repo.insert_failed_invoice(state)
        else:
            repo.record_file_event(file_name=f.get("name") or Path(f.get("path", "?")).name,
                                   file_path=f.get("path", "?"), event="failed", checksum=f.get("checksum"),
                                   detail=msg)
    except Exception:  # noqa: BLE001
        log.exception("could not persist the failure for %s", f.get("path"))
    new_path = f.get("path")
    try:
        if f.get("path") and Path(f["path"]).exists():
            new_path = files.archive_file(f["path"], get_settings().FAILED_DIR)
    except Exception:  # noqa: BLE001
        log.exception("could not move %s to failed/", f.get("path"))
    return {"status": InvoiceStatus.FAILED, "file": {**f, "path": new_path}}
