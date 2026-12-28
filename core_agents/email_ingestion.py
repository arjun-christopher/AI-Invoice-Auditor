"""Provider-agnostic high-throughput Email Invoice Ingestion Service.

ZERO ``imap_tools`` imports live here. Consumes strictly ``NormalizedEmail``
from any adapter (IMAP, Inbound Webhook, API, or tests), qualifies invoice
candidates, deduplicates by BLAKE3 content checksum, and atomically writes
``<stem>.meta.json`` + invoice file into ``settings.email_output_dir``
(defaulting to ``INCOMING_DIR``) so the existing ``FolderMonitor`` + LangGraph
+ FastMCP + Google ADK pipeline runs completely untouched.

High-throughput / low-latency engineering (1,000+ emails/sec bursts):
  * Single-query batch DB pre-lookup per batch (eliminates N+1 SQL round-trips).
  * Bounded O(1) thread-safe LRU caches for terminal source_ids, message_ids,
    and active BLAKE3 checksums.
  * Atomic in-flight checksum reservation preventing race-condition duplicate
    writes when identical invoices arrive in the same millisecond across threads.
  * Bounded ``ThreadPoolExecutor`` + backpressure semaphore (``EMAIL_MAX_WORKERS``
    / ``EMAIL_MAX_IN_FLIGHT``) for parallel multi-core ingestion without OOM.
  * Zero-LLM sub-millisecond ``fast`` hot path by default (optional ``llm`` mode
    also supported via ``config/pipeline.yaml``).
"""
from __future__ import annotations

import json
import logging
import random
import re
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image

from config.config import Settings, get_settings
from config.logging_utils import sanitize_log_message
from config.rules import EmailIngestionCfg, load_pipeline, load_rules
from core_agents import email_pdf, email_qualifier, extraction, files, language, parsing, translation
from core_agents.domain import SUPPORTED_EXTENSIONS, EmailMetadata, ExtractedInvoice
from integrations import llm, repositories as repo
from integrations.email_providers.base import EmailProvider
from integrations.email_providers.schemas import (
    EmailIngestionOutcome,
    EmailPollStats,
    EmailProcessingStatus,
    NormalizedAttachment,
    NormalizedEmail,
    SavedArtifact,
)

log = logging.getLogger("email.ingestion")

_TERMINAL_STATUSES = frozenset({
    EmailProcessingStatus.PROCESSED.value,
    EmailProcessingStatus.DUPLICATE.value,
    EmailProcessingStatus.DISCARDED.value,
})
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]")


class TransientEmailProcessingError(RuntimeError):
    """Retryable failure (LLM throttle/outage, DB error, disk I/O error)."""


class _BoundedLRUSet:
    """Thread-safe bounded O(1) membership cache for burst deduplication."""

    def __init__(self, max_size: int = 50_000) -> None:
        """Create an empty LRU set with capacity clamped to at least 100 entries."""
        self._max_size = max(100, int(max_size))
        self._data: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def contains(self, key: str) -> bool:
        """Check membership in O(1) and refresh key recency if present."""
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return True
            return False

    def add(self, key: str) -> None:
        """Insert or refresh a non-empty key, evicting the oldest entries past max_size."""
        if not key:
            return
        with self._lock:
            self._data[key] = None
            self._data.move_to_end(key)
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        """Remove all cached keys from the LRU set."""
        with self._lock:
            self._data.clear()


def _is_transient_exception(exc: BaseException) -> bool:
    """Return True when an exception indicates a retryable network, throttle, or DB error."""
    if isinstance(exc, (TransientEmailProcessingError, TimeoutError, ConnectionError, OSError)):
        return True
    name = type(exc).__name__.lower()
    if any(
        tok in name
        for tok in (
            "timeout",
            "connection",
            "unavailable",
            "ratelimit",
            "throttl",
            "operationalerror",
            "interfaceerror",
            "pooltimeout",
        )
    ):
        return True
    return False


def _safe_stem(name: str, fallback: str) -> str:
    """Sanitize a filename stem to safe ASCII characters and cap length at 120 chars."""
    stem = _SAFE_STEM_RE.sub("_", Path(name).stem).strip("._-")
    return (stem or fallback)[:120]


def _build_body_text(email: NormalizedEmail, *, max_body_chars: int) -> str:
    """Extract clean plain text from email body_text or body_html, truncated to max_body_chars."""
    if email.body_text and email.body_text.strip():
        txt = email_pdf.strip_invisible_text(email.body_text).strip()
    elif email.body_html and email.body_html.strip():
        txt = email_pdf.html_to_clean_text(email.body_html)
    else:
        txt = ""
    if len(txt) > max_body_chars:
        txt = txt[:max_body_chars]
    return txt


def _compute_backoff(attempt: int, cfg: EmailIngestionCfg) -> datetime:
    """Calculate the next UTC retry timestamp using capped exponential backoff plus jitter."""
    base = float(cfg.retry_base_backoff_seconds)
    cap = float(cfg.retry_max_backoff_seconds)
    delay = min(base * (2 ** max(0, attempt - 1)), cap)
    jitter = random.uniform(0.0, min(5.0, delay * 0.15))
    return datetime.now(UTC) + timedelta(seconds=delay + jitter)


def _normalize_artifact_to_pdf(
    att: NormalizedAttachment,
    *,
    email: NormalizedEmail,
    extracted: ExtractedInvoice | None = None,
) -> tuple[bytes, str]:
    """Optional conversion of .png / .docx / .txt attachments to .pdf when IMAP_NORMALIZE_TO_PDF=true."""
    ext = Path(att.filename).suffix.lower()
    if ext == ".pdf":
        return att.content, att.filename
    stem = _safe_stem(att.filename, "invoice")
    if ext == ".png":
        import io as _io
        with Image.open(_io.BytesIO(att.content)) as img:
            rgb = img.convert("RGB")
            buf = _io.BytesIO()
            rgb.save(buf, format="PDF")
            return buf.getvalue(), f"{stem}.pdf"
    if ext == ".txt":
        txt = att.content.decode("utf-8-sig", errors="replace")
        pdf_bytes = email_pdf.render_email_body_pdf(
            txt, sender=email.sender, subject=email.subject, received_at=email.received_at, extracted=extracted
        )
        return pdf_bytes, f"{stem}.pdf"
    if ext == ".docx":
        with tempfile.TemporaryDirectory(prefix="email_norm_") as td:
            p = Path(td) / att.filename
            p.write_bytes(att.content)
            res = extraction.extract_docx(p)
        pdf_bytes = email_pdf.render_email_body_pdf(
            res.text, sender=email.sender, subject=email.subject, received_at=email.received_at, extracted=extracted
        )
        return pdf_bytes, f"{stem}.pdf"
    return att.content, att.filename


class EmailIngestionService:
    """High-throughput provider-agnostic email ingestion & deduplication engine."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        output_dir: Path | None = None,
        max_workers: int | None = None,
    ) -> None:
        """Initialize the worker pool, in-flight semaphore, deduplication caches, and checksum locks."""
        self._settings_override = settings
        self._output_dir_override = output_dir
        s = settings or get_settings()
        workers = max_workers or int(s.EMAIL_MAX_WORKERS)
        self._pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="email-ingest")
        self._in_flight_sem = threading.BoundedSemaphore(max(1, int(s.EMAIL_MAX_IN_FLIGHT)))

        cache_sz = int(s.EMAIL_DEDUP_CACHE_SIZE)
        self._terminal_sources = _BoundedLRUSet(cache_sz)
        self._terminal_message_ids = _BoundedLRUSet(cache_sz)

        # Atomic reservation lock preventing parallel threads from saving duplicate content
        # simultaneously, plus tracking files still pending in output_dir before FolderMonitor moves them.
        self._checksum_lock = threading.Lock()
        self._inflight_checksums: set[str] = set()
        self._pending_saved_paths: OrderedDict[str, Path] = OrderedDict()
        self._max_pending_paths = cache_sz

    @property
    def _settings(self) -> Settings:
        """Return the injected settings override or the live global Settings instance."""
        return self._settings_override or get_settings()

    @property
    def output_dir(self) -> Path:
        """Return the target directory where validated invoices and .meta.json files are written."""
        return self._output_dir_override or self._settings.email_output_dir

    def close(self) -> None:
        """Shut down the ingestion thread pool gracefully after waiting for active tasks."""
        self._pool.shutdown(wait=True, cancel_futures=False)

    def clear_caches(self) -> None:
        """Reset all in-memory terminal ID caches, in-flight checksums, and pending path entries."""
        self._terminal_sources.clear()
        self._terminal_message_ids.clear()
        with self._checksum_lock:
            self._inflight_checksums.clear()
            self._pending_saved_paths.clear()

    def is_terminal_cached(self, source_id: str) -> bool:
        """Return True if ``source_id`` is already in the in-memory terminal LRU cache."""
        return self._terminal_sources.contains(source_id)

    def cache_terminal_source(self, source_id: str, message_id: str | None = None) -> None:
        """Record a terminal ``source_id`` (and optional ``message_id``) in the in-memory LRU cache."""
        self._terminal_sources.add(source_id)
        if message_id:
            self._terminal_message_ids.add(message_id)

    # ------------------------------------------------------------------ checksum reservation
    def _reserve_checksum(self, checksum: str) -> bool:
        """Atomically claim ``checksum`` if not already in-flight or still waiting in output_dir."""
        with self._checksum_lock:
            if checksum in self._inflight_checksums:
                return False
            pending_path = self._pending_saved_paths.get(checksum)
            if pending_path is not None:
                if pending_path.exists():
                    self._pending_saved_paths.move_to_end(checksum)
                    return False
                # File was already moved out of incoming/ by FolderMonitor -> defer to Postgres audit truth
                self._pending_saved_paths.pop(checksum, None)
            self._inflight_checksums.add(checksum)
            return True

    def _finalize_checksum(self, checksum: str, *, saved_path: Path | None = None) -> None:
        """Release an in-flight checksum reservation and optionally track its pending saved path."""
        with self._checksum_lock:
            self._inflight_checksums.discard(checksum)
            if saved_path is not None:
                self._pending_saved_paths[checksum] = saved_path
                self._pending_saved_paths.move_to_end(checksum)
                while len(self._pending_saved_paths) > self._max_pending_paths:
                    self._pending_saved_paths.popitem(last=False)

    # ------------------------------------------------------------------ candidate extraction
    def _extract_and_qualify_llm_attachment(
        self,
        att: NormalizedAttachment,
        email: NormalizedEmail,
        cfg: EmailIngestionCfg,
    ) -> tuple[bool, str, ExtractedInvoice | None, str | None]:
        """Full extraction + language + translation + parse + rules gate (intake_mode='llm')."""
        ext = Path(att.filename).suffix.lower()
        meta = EmailMetadata(
            sender=email.sender,
            subject=email.subject,
            received_timestamp=email.received_at,
            attachments=[att.filename],
            account_id=email.account_id,
            source_id=email.source_id,
            message_id=email.message_id,
            folder=email.folder,
        )
        try:
            with tempfile.TemporaryDirectory(prefix="email_att_") as td:
                staged = Path(td) / att.filename
                staged.write_bytes(att.content)
                if ext == ".pdf":
                    ext_res = extraction.extract_pdf(staged)
                elif ext == ".docx":
                    ext_res = extraction.extract_docx(staged)
                elif ext == ".png":
                    ext_res = extraction.extract_image(staged)
                elif ext == ".txt":
                    ext_res = extraction.extract_text(staged)
                else:
                    return False, f"unsupported_extension:{ext}", None, None
        except extraction.ExtractionError as exc:
            return False, f"corrupt_attachment:{exc}", None, None

        from integrations import guardrails

        gr = guardrails.check_document_input(
            ext_res.text,
            meta.model_dump(mode="json"),
            invoice_id=email.source_id,
            source="email_llm_attachment",
            framework="email_monitor",
        )
        safe_text = gr.sanitized_text or ext_res.text

        pipe = load_pipeline()
        lang_code, lang_conf = language.detect_language(safe_text)
        english_text = safe_text
        if not (lang_code == "en" and lang_conf >= pipe.language.english_min_confidence):
            tr = translation.translate_to_english(safe_text, lang_code)
            english_text = tr.text

        try:
            extracted = parsing.parse_invoice(english_text, meta)
        except ValueError as exc:
            return False, f"non_invoice:{exc}", None, lang_code

        decision = email_qualifier.qualify_invoice_candidate(extracted, rules=load_rules(), cfg=cfg)
        return decision.qualified, decision.reason, extracted if decision.qualified else None, lang_code

    def _extract_and_qualify_llm_body(
        self,
        body_text: str,
        email: NormalizedEmail,
        cfg: EmailIngestionCfg,
    ) -> tuple[bool, str, ExtractedInvoice | None, str | None]:
        """Run pre-filter, guardrails, translation, LLM parsing, and qualification on an email body."""
        ok_pre, why_pre = email_qualifier.looks_like_invoice_text(body_text, subject=email.subject)
        if not ok_pre:
            return False, f"non_invoice:{why_pre}", None, None

        from integrations import guardrails

        gr = guardrails.check_email_input(
            subject=email.subject,
            body_text=body_text,
            sender=email.sender,
            source_id=email.source_id,
        )
        safe_body = gr.sanitized_text or body_text

        pipe = load_pipeline()
        lang_code, lang_conf = language.detect_language(safe_body)
        english_text = safe_body
        if not (lang_code == "en" and lang_conf >= pipe.language.english_min_confidence):
            tr = translation.translate_to_english(safe_body, lang_code)
            english_text = tr.text

        meta = EmailMetadata(
            sender=email.sender,
            subject=email.subject,
            received_timestamp=email.received_at,
            language=lang_code,
            account_id=email.account_id,
            source_id=email.source_id,
            message_id=email.message_id,
            folder=email.folder,
        )
        try:
            extracted = parsing.parse_invoice(english_text, meta)
        except ValueError as exc:
            return False, f"non_invoice:{exc}", None, lang_code

        decision = email_qualifier.qualify_invoice_candidate(extracted, rules=load_rules(), cfg=cfg)
        return decision.qualified, decision.reason, extracted if decision.qualified else None, lang_code

    # ------------------------------------------------------------------ single-email pipeline
    def process_email(
        self,
        email: NormalizedEmail,
        *,
        provider: EmailProvider | None = None,
        prefetched_record: dict[str, Any] | None = None,
        skip_db_lookup: bool = False,
    ) -> tuple[EmailIngestionOutcome, bool]:
        """Process one ``NormalizedEmail``. Returns ``(outcome, was_skipped_existing)``."""
        from integrations import observability

        with observability.start_trace(
            "email.ingest",
            session_id=email.account_id,
            user_id=str(getattr(email, "provider", None) or "email"),
            tags=["email", str(getattr(email, "provider", None) or "imap")],
            metadata={"account_id": email.account_id, "source_id": email.source_id, "attachments": len(email.attachments)},
            input_data={"source_id": email.source_id, "subject": email.subject, "attachments": len(email.attachments)},
        ) as trace:
            outcome, skipped = self._process_email_inner(
                email,
                provider=provider,
                prefetched_record=prefetched_record,
                skip_db_lookup=skip_db_lookup,
            )
            trace.update(
                output={
                    "status": outcome.status.value,
                    "skipped_existing": skipped,
                    "saved_files": len(outcome.saved_artifacts),
                    "duplicate_checksums": len(outcome.duplicate_checksums),
                    "discard_reason": outcome.discard_reason,
                }
            )
            return outcome, skipped

    def _process_email_inner(
        self,
        email: NormalizedEmail,
        *,
        provider: EmailProvider | None = None,
        prefetched_record: dict[str, Any] | None = None,
        skip_db_lookup: bool = False,
    ) -> tuple[EmailIngestionOutcome, bool]:
        """Execute idempotency checks, qualification, BLAKE3 deduplication, atomic write, and commit.

        Evaluates attachments first and falls back to rendering the email body to PDF only when
        no attachment qualifies. Returns ``(outcome, was_skipped_existing)``.
        """
        s = self._settings
        cfg = load_pipeline().email_ingestion
        max_bytes = int(s.MAX_FILE_SIZE_MB) * 1024 * 1024
        out_dir = self.output_dir

        # 1. Fast O(1) in-memory idempotency check
        if self._terminal_sources.contains(email.source_id) or (
            email.message_id and self._terminal_message_ids.contains(email.message_id)
        ):
            outcome = EmailIngestionOutcome(
                account_id=email.account_id,
                source_id=email.source_id,
                message_id=email.message_id,
                uid=email.uid,
                status=EmailProcessingStatus.PROCESSED,
            )
            if provider is not None:
                provider.acknowledge(email, outcome)
            return outcome, True

        # 2. Durable PostgreSQL idempotency & retry-backoff check
        existing = prefetched_record
        if existing is None and not skip_db_lookup:
            try:
                existing = repo.get_email_record(email.source_id, email.message_id)
            except Exception as exc:  # noqa: BLE001
                return self._handle_transient_failure(email, exc, cfg=cfg, max_retries=int(s.IMAP_MAX_RETRIES)), False

        if existing is not None:
            st = str(existing.get("status") or "")
            if st in _TERMINAL_STATUSES:
                self._terminal_sources.add(email.source_id)
                if email.message_id:
                    self._terminal_message_ids.add(email.message_id)
                outcome = EmailIngestionOutcome(
                    account_id=email.account_id,
                    source_id=email.source_id,
                    message_id=email.message_id,
                    uid=email.uid,
                    status=EmailProcessingStatus(st),
                    discard_reason=existing.get("discard_reason"),
                )
                if provider is not None and not existing.get("acknowledged_at"):
                    provider.acknowledge(email, outcome)
                    try:
                        repo.mark_email_acknowledged(email.source_id)
                    except Exception:  # noqa: BLE001
                        pass
                return outcome, True
            if st == EmailProcessingStatus.RETRY_EXHAUSTED.value:
                return EmailIngestionOutcome(
                    account_id=email.account_id,
                    source_id=email.source_id,
                    message_id=email.message_id,
                    uid=email.uid,
                    status=EmailProcessingStatus.RETRY_EXHAUSTED,
                    error_code=existing.get("last_error_code"),
                    error_message=existing.get("last_error_message"),
                ), True
            if st == EmailProcessingStatus.TRANSIENT_ERROR.value:
                nra = existing.get("next_retry_at")
                if isinstance(nra, datetime):
                    now = datetime.now(UTC)
                    nra_utc = nra.astimezone(UTC) if nra.tzinfo else nra.replace(tzinfo=UTC)
                    if now < nra_utc:
                        return EmailIngestionOutcome(
                            account_id=email.account_id,
                            source_id=email.source_id,
                            message_id=email.message_id,
                            uid=email.uid,
                            status=EmailProcessingStatus.TRANSIENT_ERROR,
                            error_code=existing.get("last_error_code"),
                            error_message="waiting_for_backoff",
                        ), True

        # 3. Evaluate candidates (Attachments first, then body fallback)
        try:
            # RAI Guardrails: screen inbound email metadata/body for hidden payloads & prompt injection
            # (logs structured audit event; suspicious invoices still flow into HITL manual_review).
            from integrations import guardrails

            _raw_body_preview = (email.body_text or "")[: cfg.max_body_chars]
            if email.subject or _raw_body_preview:
                guardrails.check_email_input(
                    subject=email.subject,
                    body_text=_raw_body_preview,
                    sender=email.sender,
                    source_id=email.source_id,
                )

            saved_artifacts: list[SavedArtifact] = []
            duplicate_checksums: list[str] = []
            reject_reasons: list[str] = []

            supported_atts: list[NormalizedAttachment] = []
            for att in email.attachments:
                ext = Path(att.filename).suffix.lower()
                if ext in SUPPORTED_EXTENSIONS:
                    supported_atts.append(att)
                else:
                    reject_reasons.append(f"unsupported_extension:{ext or 'none'}")

            has_non_png_supported = any(
                Path(a.filename).suffix.lower() in (".pdf", ".docx", ".txt") for a in supported_atts
            )

            qualified_candidates: list[tuple[str, str, bytes, ExtractedInvoice | None, str | None]] = []
            # Each tuple: (origin, filename, artifact_bytes, extracted_or_none, detected_lang_or_none)

            for att in supported_atts:
                if email_qualifier.is_likely_inline_logo(
                    att,
                    min_inline_image_bytes=cfg.min_inline_image_bytes,
                    has_other_supported_attachments=has_non_png_supported,
                ):
                    reject_reasons.append("inline_logo_skipped")
                    continue

                if att.size_bytes <= 0 or not att.content:
                    reject_reasons.append("empty_attachment")
                    continue
                if att.size_bytes > max_bytes:
                    reject_reasons.append("oversized_attachment")
                    continue

                if cfg.intake_mode == "llm":
                    ok, why, extracted_inv, det_lang = self._extract_and_qualify_llm_attachment(att, email, cfg)
                    if not ok:
                        reject_reasons.append(why)
                        continue
                else:
                    dec = email_qualifier.fast_inspect_attachment(
                        att,
                        max_file_bytes=max_bytes,
                        subject=email.subject,
                    )
                    if not dec.qualified:
                        reject_reasons.append(dec.reason)
                        continue
                    extracted_inv = None
                    det_lang = None

                if s.IMAP_NORMALIZE_TO_PDF:
                    art_bytes, art_name = _normalize_artifact_to_pdf(att, email=email, extracted=extracted_inv)
                else:
                    art_bytes, art_name = att.content, att.filename
                qualified_candidates.append(("attachment", art_name, art_bytes, extracted_inv, det_lang))

            # Rule B: Body fallback ONLY if no attachment qualified as an invoice
            if not qualified_candidates:
                if cfg.ignore_auto_submitted and email_qualifier.is_auto_submitted(email):
                    reject_reasons.append("auto_submitted")
                else:
                    body_text = _build_body_text(email, max_body_chars=cfg.max_body_chars)
                    if not body_text:
                        if not reject_reasons:
                            reject_reasons.append("empty_or_no_invoice_content")
                    else:
                        if cfg.intake_mode == "llm":
                            ok_b, why_b, ext_b, lang_b = self._extract_and_qualify_llm_body(body_text, email, cfg)
                        else:
                            ok_b, why_b = email_qualifier.looks_like_invoice_text(body_text, subject=email.subject)
                            ext_b, lang_b = None, None
                        if ok_b:
                            pdf_bytes = email_pdf.render_email_body_pdf(
                                body_text,
                                sender=email.sender,
                                subject=email.subject,
                                received_at=email.received_at,
                                extracted=ext_b,
                            )
                            stem = _safe_stem(
                                (ext_b.header.invoice_no if (ext_b and ext_b.header.invoice_no) else None)
                                or email.subject
                                or f"email_{email.uid or 'body'}",
                                "email_invoice",
                            )
                            pdf_name = f"{stem}.pdf"
                            log.info(
                                "event=email_pdf_generated account=%s source_id=%s origin=email_body filename=%s bytes=%d",
                                email.account_id,
                                email.source_id,
                                pdf_name,
                                len(pdf_bytes),
                            )
                            qualified_candidates.append(("email_body", pdf_name, pdf_bytes, ext_b, lang_b))
                        else:
                            reject_reasons.append(why_b if why_b.startswith(("non_invoice", "missing_required")) else f"non_invoice:{why_b}")

            # 4. If no candidate qualified -> DISCARD cleanly without touching output_dir
            if not qualified_candidates:
                reason = reject_reasons[-1] if reject_reasons else "empty_or_no_invoice_content"
                outcome = EmailIngestionOutcome(
                    account_id=email.account_id,
                    source_id=email.source_id,
                    message_id=email.message_id,
                    uid=email.uid,
                    status=EmailProcessingStatus.DISCARDED,
                    discard_reason=reason,
                )
                self._commit_terminal(email, outcome, provider=provider, max_retries=int(s.IMAP_MAX_RETRIES))
                log.info(
                    "event=email_discarded account=%s source_id=%s message_id=%s reason=%s attachment_count=%d",
                    email.account_id,
                    email.source_id,
                    email.message_id or "-",
                    reason,
                    len(email.attachments),
                )
                return outcome, False

            # 5. Compute BLAKE3 checksums, deduplicate against active audit & in-flight set, and save atomically
            for origin, filename, art_bytes, extracted_inv, det_lang in qualified_candidates:
                checksum = files.blake3_bytes(art_bytes)
                if not self._reserve_checksum(checksum):
                    duplicate_checksums.append(checksum)
                    repo.record_file_event(
                        file_name=filename,
                        file_path=f"email://{email.source_id}/{filename}",
                        event="duplicate",
                        checksum=checksum,
                        detail="duplicate detected in active email intake cache/batch",
                    )
                    log.info(
                        "event=email_duplicate account=%s source_id=%s origin=%s checksum_prefix=%s duplicate_of=cache",
                        email.account_id,
                        email.source_id,
                        origin,
                        checksum[:12],
                    )
                    continue

                saved_file_for_lock: Path | None = None
                try:
                    existing_inv = repo.find_active_by_checksum(checksum)
                    if existing_inv is not None:
                        duplicate_checksums.append(checksum)
                        dup_of = str(existing_inv.get("invoice_id") or "unknown")
                        repo.record_file_event(
                            file_name=filename,
                            file_path=f"email://{email.source_id}/{filename}",
                            event="duplicate",
                            checksum=checksum,
                            detail=f"same content as invoice {dup_of}",
                        )
                        log.info(
                            "event=email_duplicate account=%s source_id=%s message_id=%s origin=%s checksum_prefix=%s duplicate_of=%s",
                            email.account_id,
                            email.source_id,
                            email.message_id or "-",
                            origin,
                            checksum[:12],
                            dup_of,
                        )
                        continue

                    # Unique validated invoice -> write invoice file & companion .meta.json atomically!
                    # Write invoice to unique target name, and write .meta.json FIRST referencing that exact name
                    # so FolderMonitor always reads metadata before ingesting the invoice file.
                    clean_name = Path(filename).name
                    stem = _safe_stem(clean_name, "invoice")
                    suffix = Path(clean_name).suffix.lower() or ".pdf"
                    target_invoice_name = f"{stem}{suffix}"
                    if (out_dir / target_invoice_name).exists():
                        target_invoice_name = f"{stem}_{checksum[:8]}{suffix}"

                    meta_obj = EmailMetadata(
                        sender=email.sender,
                        subject=email.subject,
                        received_timestamp=email.received_at,
                        language=det_lang,
                        attachments=[target_invoice_name],
                        account_id=email.account_id,
                        source_id=email.source_id,
                        message_id=email.message_id,
                        folder=email.folder,
                    )
                    meta_bytes = json.dumps(meta_obj.model_dump(mode="json"), ensure_ascii=False, indent=2).encode("utf-8")
                    meta_path = files.atomic_write_bytes(
                        out_dir,
                        f"{Path(target_invoice_name).stem}.meta.json",
                        meta_bytes,
                    )
                    saved_path = files.atomic_write_bytes(out_dir, target_invoice_name, art_bytes)

                    # If collision occurred on saved_path rename, update meta attachments list atomically
                    if saved_path.name != target_invoice_name:
                        meta_obj.attachments = [saved_path.name]
                        meta_bytes = json.dumps(meta_obj.model_dump(mode="json"), ensure_ascii=False, indent=2).encode("utf-8")
                        meta_path.write_bytes(meta_bytes)

                    saved_file_for_lock = saved_path
                    inv_no = extracted_inv.header.invoice_no if extracted_inv else None
                    vendor_name = extracted_inv.header.vendor_name if extracted_inv else None
                    tot_amt = (
                        str(extracted_inv.header.total_amount)
                        if (extracted_inv and extracted_inv.header.total_amount is not None)
                        else None
                    )
                    saved_artifacts.append(
                        SavedArtifact(
                            origin=origin,  # type: ignore[arg-type]
                            source_filename=filename,
                            saved_path=str(saved_path),
                            metadata_path=str(meta_path),
                            checksum=checksum,
                            invoice_no=inv_no,
                            vendor_name=vendor_name,
                            total_amount=tot_amt,
                        )
                    )
                    log.info(
                        "event=email_invoice_saved account=%s source_id=%s message_id=%s origin=%s "
                        "saved_path=%s metadata_path=%s checksum_prefix=%s invoice_no=%s total_amount=%s",
                        email.account_id,
                        email.source_id,
                        email.message_id or "-",
                        origin,
                        saved_path.name,
                        meta_path.name,
                        checksum[:12],
                        inv_no or "-",
                        tot_amt or "-",
                    )
                finally:
                    self._finalize_checksum(checksum, saved_path=saved_file_for_lock)

            # 6. Commit terminal outcome & post-commit acknowledge
            if saved_artifacts:
                outcome = EmailIngestionOutcome(
                    account_id=email.account_id,
                    source_id=email.source_id,
                    message_id=email.message_id,
                    uid=email.uid,
                    status=EmailProcessingStatus.PROCESSED,
                    saved_artifacts=saved_artifacts,
                    duplicate_checksums=duplicate_checksums,
                )
            else:
                outcome = EmailIngestionOutcome(
                    account_id=email.account_id,
                    source_id=email.source_id,
                    message_id=email.message_id,
                    uid=email.uid,
                    status=EmailProcessingStatus.DUPLICATE,
                    duplicate_checksums=duplicate_checksums,
                )

            self._commit_terminal(email, outcome, provider=provider, max_retries=int(s.IMAP_MAX_RETRIES))
            return outcome, False

        except Exception as exc:  # noqa: BLE001
            if _is_transient_exception(exc):
                return self._handle_transient_failure(email, exc, cfg=cfg, max_retries=int(s.IMAP_MAX_RETRIES)), False
            # Unexpected non-transient error -> still classify safely as transient so no invoice is silently dropped
            return self._handle_transient_failure(email, exc, cfg=cfg, max_retries=int(s.IMAP_MAX_RETRIES)), False

    def _commit_terminal(
        self,
        email: NormalizedEmail,
        outcome: EmailIngestionOutcome,
        *,
        provider: EmailProvider | None,
        max_retries: int,
    ) -> None:
        """Persist a terminal email outcome, update LRU caches, and acknowledge via the provider."""
        repo.record_email_outcome(
            provider=email.provider.value,
            account_id=email.account_id,
            source_id=email.source_id,
            message_id=email.message_id,
            uid=email.uid,
            folder=email.folder,
            sender=email.sender,
            subject=email.subject,
            received_at=email.received_at,
            status=outcome.status.value,
            discard_reason=outcome.discard_reason,
            saved_checksums=[a.checksum for a in outcome.saved_artifacts],
            saved_paths=[a.saved_path for a in outcome.saved_artifacts],
            duplicate_checksums=list(outcome.duplicate_checksums),
            max_retries=max_retries,
        )
        self._terminal_sources.add(email.source_id)
        if email.message_id:
            self._terminal_message_ids.add(email.message_id)
        if provider is not None:
            provider.acknowledge(email, outcome)
            try:
                repo.mark_email_acknowledged(email.source_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("event=email_ack_db_warning source_id=%s error=%s", email.source_id, exc)

    def _handle_transient_failure(
        self,
        email: NormalizedEmail,
        exc: BaseException,
        *,
        cfg: EmailIngestionCfg,
        max_retries: int,
    ) -> EmailIngestionOutcome:
        """Record a retryable error with exponential backoff and mark RETRY_EXHAUSTED past max_retries."""
        err_code = type(exc).__name__
        err_msg = sanitize_log_message(str(exc))[:500]
        next_retry = _compute_backoff(1, cfg)
        status = EmailProcessingStatus.TRANSIENT_ERROR
        attempt = 1
        try:
            existing = repo.get_email_record(email.source_id, None)
            prev_attempts = int(existing.get("attempt_count", 0)) if existing else 0
            attempt = prev_attempts + 1
            next_retry = _compute_backoff(attempt, cfg)
            rec = repo.record_email_outcome(
                provider=email.provider.value,
                account_id=email.account_id,
                source_id=email.source_id,
                message_id=email.message_id,
                uid=email.uid,
                folder=email.folder,
                sender=email.sender,
                subject=email.subject,
                received_at=email.received_at,
                status=EmailProcessingStatus.TRANSIENT_ERROR.value,
                error_code=err_code,
                error_message=err_msg,
                next_retry_at=next_retry,
                max_retries=max_retries,
            )
            status = EmailProcessingStatus(str(rec.get("status") or EmailProcessingStatus.TRANSIENT_ERROR.value))
            attempt = int(rec.get("attempt_count") or attempt)
        except Exception as db_exc:  # noqa: BLE001 - DB itself may be down; stay retryable without acking
            log.warning(
                "event=email_transient_db_unavailable source_id=%s error=%s",
                email.source_id,
                sanitize_log_message(str(db_exc)),
            )

        if status == EmailProcessingStatus.RETRY_EXHAUSTED:
            log.error(
                "event=email_retry_exhausted account=%s source_id=%s uid=%s attempts=%d error_type=%s error=%s",
                email.account_id,
                email.source_id,
                email.uid or "-",
                attempt,
                err_code,
                err_msg,
            )
        else:
            log.warning(
                "event=email_transient_error account=%s source_id=%s uid=%s attempt=%d max_retries=%d "
                "next_retry_at=%s error_type=%s error=%s",
                email.account_id,
                email.source_id,
                email.uid or "-",
                attempt,
                max_retries,
                next_retry.isoformat(),
                err_code,
                err_msg,
            )

        return EmailIngestionOutcome(
            account_id=email.account_id,
            source_id=email.source_id,
            message_id=email.message_id,
            uid=email.uid,
            status=status,
            error_code=err_code,
            error_message=err_msg,
        )

    # ------------------------------------------------------------------ high-throughput batch processing
    def process_batch(
        self,
        emails: list[NormalizedEmail],
        *,
        provider: EmailProvider | None = None,
        account_id: str = "default",
    ) -> tuple[list[EmailIngestionOutcome], EmailPollStats]:
        """Process a burst of emails concurrently with batch DB pre-lookup & bounded backpressure."""
        t0 = time.perf_counter()
        stats = EmailPollStats(account_id=account_id, fetched=len(emails))
        if not emails:
            return [], stats

        # Single batch DB pre-lookup for all messages not already cached in memory
        uncached = [
            e for e in emails
            if not self._terminal_sources.contains(e.source_id)
            and not (e.message_id and self._terminal_message_ids.contains(e.message_id))
        ]
        by_source: dict[str, dict[str, Any]] = {}
        by_msg: dict[str, dict[str, Any]] = {}
        db_prefetched = False
        if uncached:
            try:
                by_source, by_msg = repo.get_email_records_batch(
                    [e.source_id for e in uncached],
                    [e.message_id for e in uncached if e.message_id],
                )
                db_prefetched = True
            except Exception as exc:  # noqa: BLE001 - fall back to per-item handling / transient error
                log.warning("event=email_batch_lookup_fallback error=%s", sanitize_log_message(str(exc)))

        def _worker(em: NormalizedEmail) -> tuple[EmailIngestionOutcome, bool]:
            try:
                pref = by_source.get(em.source_id) or (by_msg.get(em.message_id) if em.message_id else None)
                return self.process_email(
                    em,
                    provider=provider,
                    prefetched_record=pref,
                    skip_db_lookup=db_prefetched,
                )
            finally:
                self._in_flight_sem.release()

        outcomes: list[EmailIngestionOutcome] = []
        futures = []
        for em in emails:
            self._in_flight_sem.acquire()
            try:
                futures.append(self._pool.submit(_worker, em))
            except Exception:
                self._in_flight_sem.release()
                raise

        for fut in as_completed(futures):
            outcome, skipped = fut.result()
            outcomes.append(outcome)
            if skipped:
                stats.skipped_existing += 1
            elif outcome.status == EmailProcessingStatus.PROCESSED:
                stats.processed += 1
                stats.saved_files += len(outcome.saved_artifacts)
            elif outcome.status == EmailProcessingStatus.DUPLICATE:
                stats.duplicates += 1
            elif outcome.status == EmailProcessingStatus.DISCARDED:
                stats.discarded += 1
            else:
                stats.transient_errors += 1

        stats.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return outcomes, stats
