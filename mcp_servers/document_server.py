"""Domain Server 1: ``mcp-document`` (Monitor, Extraction, Translation, Parsing + MCP Prompts).

Exposes all document ingestion tools plus versioned MCP Prompts:
  Tools:
    * ``doc.scan_incoming``             (Invoice-Watcher Tool)
    * ``doc.compute_checksum_and_dedup``(Invoice-Watcher Tool)
    * ``doc.attach_email_metadata``     (Invoice-Watcher Tool)
    * ``doc.archive_file``              (Invoice-Watcher Tool)
    * ``doc.extract_invoice_text``      (Data Harvester Tool)
    * ``doc.detect_language``           (Lang-Bridge Tool)
    * ``doc.translate_to_english``      (Lang-Bridge Tool)
    * ``doc.parse_invoice_fields``      (Structuring Tool)
    * ``doc.persist_ingested_invoice``  (Persistence Tool)
  Prompts:
    * ``persona://{name}``              (all 11 YAML personas from ``config/personas/*.yaml``)
    * ``template://{name}``             (all 11 Jinja2 templates from ``prompts/*.md``)
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from core_agents import extraction, files, language, metadata, parsing, translation
from core_agents.domain import SUPPORTED_EXTENSIONS, EmailMetadata
from config import prompts as prompts_mod
from config.config import get_settings
from integrations import repositories as repo
from integrations.mcp_client import register_local_handler
from mcp_servers.common.middleware import AuditMCPMiddleware
from mcp_servers.common.schemas import (
    ArchiveFileOutput,
    AttachMetadataOutput,
    ChecksumDedupOutput,
    DetectLanguageOutput,
    ExtractInvoiceTextOutput,
    IncomingFileInfo,
    ListEmailAccountsOutput,
    ListEmailMessagesOutput,
    ParseInvoiceFieldsOutput,
    PersistIngestedInvoiceOutput,
    PollEmailInboxesOutput,
    ScanIncomingOutput,
    ToolValidationError,
    TranslateToEnglishOutput,
    ensure_confined_path,
)

log = logging.getLogger("mcp.document")

_IGNORED_PREFIXES = (".", "~$")
_IGNORED_SUFFIXES = (".part", ".tmp", ".crdownload", ".swp")

mcp = FastMCP(
    name="mcp-document",
    instructions=(
        "Invoice-Watcher, Data Harvester (PDF/DOCX/PNG/TXT OCR), Lang-Bridge "
        "(Language Detection & Translation), Invoice Parsing, Ingestion Persistence, "
        "and Shared Persona/Template Prompts."
    ),
    middleware=[AuditMCPMiddleware("mcp-document")],
)


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------
def _scan_incoming() -> ScanIncomingOutput:
    """List non-hidden, non-temporary files in INCOMING_DIR ordered with metadata .json files first."""
    incoming = get_settings().INCOMING_DIR
    if not incoming.exists():
        return ScanIncomingOutput(stable_files=[])
    # Process sidecar .json metadata files before invoice attachments so metadata is indexed first.
    entries = sorted(incoming.iterdir(), key=lambda p: (p.suffix.lower() != ".json", p.name))
    out: list[IncomingFileInfo] = []
    for entry in entries:
        if not entry.is_file():
            continue
        if entry.name.startswith(_IGNORED_PREFIXES) or entry.name.lower().endswith(_IGNORED_SUFFIXES):
            continue
        try:
            st = entry.stat()
        except FileNotFoundError:
            continue
        out.append(
            IncomingFileInfo(
                path=str(entry),
                name=entry.name,
                ext=entry.suffix.lower(),
                size_bytes=int(st.st_size),
                mtime=float(st.st_mtime),
            )
        )
    return ScanIncomingOutput(stable_files=out)


def _compute_checksum_and_dedup(
    file_path: str,
    file_name: str | None = None,
    checksum: str | None = None,
    record_event: bool = True,
    check_duplicate: bool = True,
) -> ChecksumDedupOutput:
    """Validate an incoming file, compute or reuse its BLAKE3 checksum, log detection, and check duplicates.

    Enforces path confinement, supported extensions, and non-empty/max-size bounds before optionally
    recording a ``detected`` file event and querying active invoices for a matching checksum.
    """
    path = ensure_confined_path(file_path)
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ToolValidationError(f"unsupported file type {ext!r}")
    if not path.is_file():
        raise ToolValidationError(f"file does not exist: {path.name}")
    size = path.stat().st_size
    max_bytes = get_settings().MAX_FILE_SIZE_MB * 1024 * 1024
    if size == 0:
        raise ToolValidationError("file is empty")
    if size > max_bytes:
        raise ToolValidationError(f"file is {size} bytes, limit is {max_bytes}")

    digest = (checksum or "").strip() or files.blake3_file(path)
    name = (file_name or "").strip() or path.name

    if record_event:
        repo.record_file_event(
            file_name=name,
            file_path=str(path),
            event="detected",
            checksum=digest,
        )

    is_dup = False
    dup_of: str | None = None
    if check_duplicate:
        existing = repo.find_active_by_checksum(digest)
        if existing:
            is_dup = True
            dup_of = str(existing["invoice_id"])

    return ChecksumDedupOutput(
        file_name=name,
        ext=ext,
        file_type=SUPPORTED_EXTENSIONS[ext].value,
        checksum=digest,
        size_bytes=int(size),
        is_duplicate=is_dup,
        duplicate_of=dup_of,
    )


def _attach_email_metadata(file_name: str) -> AttachMetadataOutput:
    """Look up matching email sidecar metadata for the given attachment basename."""
    clean_name = Path(file_name or "").name.strip()
    if not clean_name:
        raise ToolValidationError("file_name is required")
    meta = metadata.find_metadata_for(clean_name)
    return AttachMetadataOutput(email_metadata=metadata.as_state(meta))


def _archive_file(
    file_path: str,
    target: Literal["processed", "failed", "duplicates", "metadata"],
    tag: str | None = None,
    invoice_id: str | None = None,
    update_invoice_path: bool = False,
    record_duplicate_event: bool = False,
    duplicate_of: str | None = None,
    checksum: str | None = None,
    file_name: str | None = None,
) -> ArchiveFileOutput:
    """Move a confined file into the requested archive bucket and optionally update database records.

    Supports recording a duplicate file event prior to moving and updating ``invoice_id``'s stored
    file path after archival completes.
    """
    src = ensure_confined_path(file_path)
    s = get_settings()
    dest_map = {
        "processed": s.PROCESSED_DIR,
        "failed": s.FAILED_DIR,
        "duplicates": s.PROCESSED_DIR / "duplicates",
        "metadata": s.METADATA_DIR,
    }
    if target not in dest_map:
        raise ToolValidationError(f"unsupported archive target: {target!r}")

    if record_duplicate_event:
        repo.record_file_event(
            file_name=(file_name or src.name),
            file_path=str(src),
            event="duplicate",
            checksum=checksum,
            detail=f"same content as invoice {duplicate_of}",
        )

    new_path = files.archive_file(src, dest_map[target], tag=tag)
    if update_invoice_path and invoice_id:
        repo.update_file_path(invoice_id, new_path)
    return ArchiveFileOutput(new_path=new_path)


def _extract_invoice_text(
    file_path: str,
    file_type: Literal["pdf", "docx", "png", "txt"],
) -> ExtractInvoiceTextOutput:
    """Extract raw text (and OCR metadata if applicable) from a confined invoice file by file type."""
    path = ensure_confined_path(file_path)
    if file_type == "pdf":
        result = extraction.extract_pdf(path)
    elif file_type == "docx":
        result = extraction.extract_docx(path)
    elif file_type == "png":
        result = extraction.extract_image(path)
    elif file_type == "txt":
        result = extraction.extract_text(path)
    else:
        raise ToolValidationError(f"unsupported file_type: {file_type!r}")
    return ExtractInvoiceTextOutput(
        text=result.text,
        method=result.method,
        ocr_confidence=result.ocr_confidence,
        page_count=result.page_count,
    )


def _detect_language(text: str, metadata_hint: str | None = None) -> DetectLanguageOutput:
    """Detect the ISO language code of invoice text using an optional hint, clamping confidence to [0, 1]."""
    lang, conf = language.detect_language(text, hint=metadata_hint)
    return DetectLanguageOutput(
        source_language=lang,
        language_confidence=max(0.0, min(1.0, float(conf))),
    )


def _translate_to_english(text: str, source_language: str) -> TranslateToEnglishOutput:
    """Sanitize invoice text via document guardrails and translate it from ``source_language`` to English."""
    from integrations import guardrails

    gr = guardrails.check_document_input(text, source="mcp_translate_input", framework="mcp")
    safe_text = gr.sanitized_text or text
    result = translation.translate_to_english(safe_text, source_language)
    return TranslateToEnglishOutput(
        translated_text=result.text,
        confidence=float(result.confidence),
        model=result.model,
    )


def _parse_invoice_fields(
    english_text: str,
    email_metadata: dict[str, Any] | None = None,
) -> ParseInvoiceFieldsOutput:
    """Run input guardrails, parse structured invoice fields from English text, and attach guardrail findings.

    Deduplicates any guardrail findings by ``(check_code, location)`` into ``extracted["extras"]["guardrails"]``.
    """
    from integrations import guardrails

    gr = guardrails.check_document_input(
        english_text, email_metadata, source="mcp_parse_input", framework="mcp"
    )
    safe_text = gr.sanitized_text or english_text
    meta_dict = gr.sanitized_metadata if gr.sanitized_metadata is not None else email_metadata
    meta = EmailMetadata.model_validate(meta_dict) if meta_dict else None
    parsed = parsing.parse_invoice(safe_text, meta)
    out_dict = parsed.model_dump(mode="json")
    # Merge deduplicated guardrail findings into extracted["extras"]["guardrails"].
    if gr.findings:
        extras = dict(out_dict.get("extras") or {})
        existing = list(extras.get("guardrails") or [])
        seen = {(x.get("check_code"), x.get("location")) for x in existing if isinstance(x, dict)}
        for rec in gr.to_extras_records():
            if (rec.get("check_code"), rec.get("location")) not in seen:
                existing.append(rec)
                seen.add((rec.get("check_code"), rec.get("location")))
        extras["guardrails"] = existing
        out_dict["extras"] = extras
    return ParseInvoiceFieldsOutput(extracted=out_dict)


def _persist_ingested_invoice(
    invoice_id: str,
    file: dict[str, Any],
    extracted: dict[str, Any],
    graph_thread_id: str | None = None,
    email_metadata: dict[str, Any] | None = None,
    raw_text: str | None = None,
    extraction_method: str | None = None,
    ocr_confidence: float | None = None,
    page_count: int | None = None,
    source_language: str | None = None,
    language_confidence: float | None = None,
    translated_text: str | None = None,
    translation_confidence: float | None = None,
    translation_model: str | None = None,
    english_text: str | None = None,
) -> PersistIngestedInvoiceOutput:
    """Insert an ingested invoice payload into Postgres, returning ``duplicate`` on checksum race conflicts."""
    payload: dict[str, Any] = {
        "invoice_id": invoice_id,
        "graph_thread_id": graph_thread_id,
        "file": file,
        "email_metadata": email_metadata,
        "raw_text": raw_text,
        "extraction_method": extraction_method,
        "ocr_confidence": ocr_confidence,
        "page_count": page_count,
        "source_language": source_language,
        "language_confidence": language_confidence,
        "translated_text": translated_text,
        "translation_confidence": translation_confidence,
        "translation_model": translation_model,
        "english_text": english_text,
        "extracted": extracted,
    }
    try:
        repo.insert_ingested_invoice(payload)
    except repo.DuplicateInvoiceError:
        existing = repo.find_active_by_checksum(file["checksum"])
        return PersistIngestedInvoiceOutput(
            status="duplicate",
            duplicate_of=str(existing["invoice_id"]) if existing else None,
        )
    return PersistIngestedInvoiceOutput(status="extracted", duplicate_of=None)


def _poll_email_inboxes(
    account_id: str | None = None,
    batch_limit: int | None = None,
) -> PollEmailInboxesOutput:
    """Trigger a single poll cycle on the active EmailMonitor for one or all configured accounts."""
    from core_agents.email_monitor import get_active_email_monitor

    monitor = get_active_email_monitor()
    if monitor is None:
        raise ToolValidationError("email monitor is not active (set IMAP_ENABLED=true or register an account)")
    try:
        stats = monitor.poll_once(account_id=account_id or None, batch_limit=batch_limit)
    except KeyError as exc:
        raise ToolValidationError(str(exc)) from None
    return PollEmailInboxesOutput(**stats.model_dump())


def _list_email_accounts() -> ListEmailAccountsOutput:
    """Return IMAP enablement status and non-secret metadata for all monitored email accounts."""
    from core_agents.email_monitor import get_active_email_monitor

    monitor = get_active_email_monitor()
    if monitor is None:
        return ListEmailAccountsOutput(enabled=bool(get_settings().IMAP_ENABLED), count=0, accounts=[])
    accounts = monitor.list_accounts()
    return ListEmailAccountsOutput(enabled=True, count=len(accounts), accounts=accounts)


def _list_email_messages(
    status: str | None = None,
    account_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ListEmailMessagesOutput:
    """Query paginated email ingestion audit rows from Postgres with clamped limit and offset bounds."""
    rows = repo.list_email_messages(
        status=status or None,
        account_id=account_id or None,
        limit=max(1, min(int(limit), 500)),
        offset=max(0, int(offset)),
    )
    return ListEmailMessagesOutput(count=len(rows), messages=rows)


# ---------------------------------------------------------------------------
# FastMCP Tool Registrations (v1)
# ---------------------------------------------------------------------------
@mcp.tool(
    name="doc.scan_incoming",
    description="Invoice-Watcher Tool: list non-hidden files currently in INCOMING_DIR (metadata .json first).",
)
def doc_scan_incoming() -> ScanIncomingOutput:
    """MCP tool wrapper for ``_scan_incoming``."""
    return _scan_incoming()


@mcp.tool(
    name="doc.compute_checksum_and_dedup",
    description="Invoice-Watcher Tool: validate size/extension, compute BLAKE3 checksum, record file event, and check duplicates.",
)
def doc_compute_checksum_and_dedup(
    file_path: str = Field(min_length=1, max_length=1024),
    file_name: str | None = Field(default=None, max_length=256),
    checksum: str | None = Field(default=None, max_length=128),
    record_event: bool = True,
    check_duplicate: bool = True,
) -> ChecksumDedupOutput:
    """MCP tool wrapper for ``_compute_checksum_and_dedup``."""
    return _compute_checksum_and_dedup(
        file_path=file_path,
        file_name=file_name,
        checksum=checksum,
        record_event=record_event,
        check_duplicate=check_duplicate,
    )


@mcp.tool(
    name="doc.attach_email_metadata",
    description="Invoice-Watcher Tool: find matching e-mail metadata JSON for an invoice attachment filename.",
)
def doc_attach_email_metadata(
    file_name: str = Field(min_length=1, max_length=256),
) -> AttachMetadataOutput:
    """MCP tool wrapper for ``_attach_email_metadata``."""
    return _attach_email_metadata(file_name=file_name)


@mcp.tool(
    name="doc.archive_file",
    description="Invoice-Watcher Tool: atomically archive a file to processed/failed/duplicates/metadata.",
)
def doc_archive_file(
    file_path: str = Field(min_length=1, max_length=1024),
    target: Literal["processed", "failed", "duplicates", "metadata"] = "processed",
    tag: str | None = Field(default=None, max_length=64),
    invoice_id: str | None = Field(default=None, max_length=128),
    update_invoice_path: bool = False,
    record_duplicate_event: bool = False,
    duplicate_of: str | None = Field(default=None, max_length=128),
    checksum: str | None = Field(default=None, max_length=128),
    file_name: str | None = Field(default=None, max_length=256),
) -> ArchiveFileOutput:
    """MCP tool wrapper for ``_archive_file``."""
    return _archive_file(
        file_path=file_path,
        target=target,
        tag=tag,
        invoice_id=invoice_id,
        update_invoice_path=update_invoice_path,
        record_duplicate_event=record_duplicate_event,
        duplicate_of=duplicate_of,
        checksum=checksum,
        file_name=file_name,
    )


@mcp.tool(
    name="doc.extract_invoice_text",
    description="Data Harvester Tool: extract text from PDF, DOCX, PNG, or TXT invoices (with OCR fallback).",
)
def doc_extract_invoice_text(
    file_path: str = Field(min_length=1, max_length=1024),
    file_type: Literal["pdf", "docx", "png", "txt"] = "pdf",
) -> ExtractInvoiceTextOutput:
    """MCP tool wrapper for ``_extract_invoice_text``."""
    return _extract_invoice_text(file_path=file_path, file_type=file_type)


@mcp.tool(
    name="doc.detect_language",
    description="Lang-Bridge Tool: deterministically detect invoice language (ISO 639-1 + confidence).",
)
def doc_detect_language(
    text: str = Field(min_length=1),
    metadata_hint: str | None = Field(default=None, max_length=32),
) -> DetectLanguageOutput:
    """MCP tool wrapper for ``_detect_language``."""
    return _detect_language(text=text, metadata_hint=metadata_hint)


@mcp.tool(
    name="doc.translate_to_english",
    description="Lang-Bridge Tool: translate non-English invoice text to English with confidence score.",
)
def doc_translate_to_english(
    text: str = Field(min_length=1),
    source_language: str = Field(min_length=2, max_length=32),
) -> TranslateToEnglishOutput:
    """MCP tool wrapper for ``_translate_to_english``."""
    return _translate_to_english(text=text, source_language=source_language)


@mcp.tool(
    name="doc.parse_invoice_fields",
    description="Structuring Tool: extract typed header, line items, and extras from English invoice text.",
)
def doc_parse_invoice_fields(
    english_text: str = Field(min_length=1),
    email_metadata: dict[str, Any] | None = None,
) -> ParseInvoiceFieldsOutput:
    """MCP tool wrapper for ``_parse_invoice_fields``."""
    return _parse_invoice_fields(english_text=english_text, email_metadata=email_metadata)


@mcp.tool(
    name="doc.persist_ingested_invoice",
    description="Persistence Tool: atomically persist ingested invoice, line items, and file event in Postgres.",
)
def doc_persist_ingested_invoice(
    invoice_id: str = Field(min_length=1, max_length=128),
    file: dict[str, Any] = Field(...),
    extracted: dict[str, Any] = Field(...),
    graph_thread_id: str | None = Field(default=None, max_length=256),
    email_metadata: dict[str, Any] | None = None,
    raw_text: str | None = None,
    extraction_method: str | None = Field(default=None, max_length=64),
    ocr_confidence: float | None = Field(default=None, ge=0.0, le=100.0),
    page_count: int | None = Field(default=None, ge=0),
    source_language: str | None = Field(default=None, max_length=32),
    language_confidence: float | None = Field(default=None, ge=0.0, le=1.0),
    translated_text: str | None = None,
    translation_confidence: float | None = Field(default=None, ge=0.0, le=1.0),
    translation_model: str | None = Field(default=None, max_length=256),
    english_text: str | None = None,
) -> PersistIngestedInvoiceOutput:
    """MCP tool wrapper for ``_persist_ingested_invoice``."""
    return _persist_ingested_invoice(
        invoice_id=invoice_id,
        file=file,
        extracted=extracted,
        graph_thread_id=graph_thread_id,
        email_metadata=email_metadata,
        raw_text=raw_text,
        extraction_method=extraction_method,
        ocr_confidence=ocr_confidence,
        page_count=page_count,
        source_language=source_language,
        language_confidence=language_confidence,
        translated_text=translated_text,
        translation_confidence=translation_confidence,
        translation_model=translation_model,
        english_text=english_text,
    )


@mcp.tool(
    name="doc.poll_email_inboxes",
    description="Invoice-Watcher Tool: poll one or all concurrently monitored email inboxes and push validated invoices to INCOMING_DIR.",
)
def doc_poll_email_inboxes(
    account_id: str | None = Field(default=None, max_length=128),
    batch_limit: int | None = Field(default=None, ge=1, le=2000),
) -> PollEmailInboxesOutput:
    """MCP tool wrapper for ``_poll_email_inboxes``."""
    return _poll_email_inboxes(account_id=account_id, batch_limit=batch_limit)


@mcp.tool(
    name="doc.list_email_accounts",
    description="Invoice-Watcher Tool: list all monitored email accounts, health status, watermarks, and throughput metrics (no secrets).",
)
def doc_list_email_accounts() -> ListEmailAccountsOutput:
    """MCP tool wrapper for ``_list_email_accounts``."""
    return _list_email_accounts()


@mcp.tool(
    name="doc.list_email_messages",
    description="Invoice-Watcher Tool: query durable email ingestion audit history from audit.email_messages.",
)
def doc_list_email_messages(
    status: str | None = Field(default=None, max_length=32),
    account_id: str | None = Field(default=None, max_length=128),
    limit: int = Field(default=50, ge=1, le=500),
    offset: int = Field(default=0, ge=0),
) -> ListEmailMessagesOutput:
    """MCP tool wrapper for ``_list_email_messages``."""
    return _list_email_messages(status=status, account_id=account_id, limit=limit, offset=offset)


# ---------------------------------------------------------------------------
# Versioned Domain MCP Prompts (Dynamic Context Rendering via prompts_mod)
# ---------------------------------------------------------------------------
@mcp.prompt(name="persona://translator", description="System persona prompt from config/personas/translator.yaml")
async def prompt_persona_translator() -> str:
    """Return the rendered system prompt for the ``translator`` persona."""
    return prompts_mod.persona_local("translator")


@mcp.prompt(name="persona://invoice_parser", description="System persona prompt from config/personas/invoice_parser.yaml")
async def prompt_persona_invoice_parser() -> str:
    """Return the rendered system prompt for the ``invoice_parser`` persona."""
    return prompts_mod.persona_local("invoice_parser")


@mcp.prompt(
    name="template://translation",
    description="Render prompts/translation.md with dynamic source_language and invoice text.",
)
async def prompt_template_translation(source_language: str, text: str) -> str:
    """Render the ``translation`` Jinja2 prompt template with the source language and raw text."""
    return prompts_mod.render_local("translation", source_language=source_language, text=text)


@mcp.prompt(
    name="template://invoice_parsing",
    description="Render prompts/invoice_parsing.md with dynamic output_shape schema and English invoice text.",
)
async def prompt_template_invoice_parsing(output_shape: str, text: str) -> str:
    """Render the ``invoice_parsing`` Jinja2 prompt template with the expected schema and English text."""
    return prompts_mod.render_local("invoice_parsing", output_shape=output_shape, text=text)

# Register local handlers for zero-regression fallback
for _name, _fn in (
    ("doc.scan_incoming", _scan_incoming),
    ("doc.compute_checksum_and_dedup", _compute_checksum_and_dedup),
    ("doc.attach_email_metadata", _attach_email_metadata),
    ("doc.archive_file", _archive_file),
    ("doc.extract_invoice_text", _extract_invoice_text),
    ("doc.detect_language", _detect_language),
    ("doc.translate_to_english", _translate_to_english),
    ("doc.parse_invoice_fields", _parse_invoice_fields),
    ("doc.persist_ingested_invoice", _persist_ingested_invoice),
    ("doc.poll_email_inboxes", _poll_email_inboxes),
    ("doc.list_email_accounts", _list_email_accounts),
    ("doc.list_email_messages", _list_email_messages),
):
    register_local_handler(_name, _fn)
