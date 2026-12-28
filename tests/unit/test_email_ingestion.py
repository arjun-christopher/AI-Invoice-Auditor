"""Comprehensive unit, edge-case, concurrency & 1,000-email burst stress tests for
EmailIngestionService, EmailQualifier, EmailMonitor, and FolderMonitor handoff.

Covers:
  * All 17 edge cases (E1-E17): normal, attachment-only, body-only, body+inline logo,
    large inline invoice PNG, multi-attachment (2 invoices + 1 T&C), duplicates across
    renames & resent bodies, failed-invoice retries, non-invoices/OOO, corrupt/oversized,
    transient error backoff + retry recovery, retry exhaustion, crash idempotency.
  * Both intake modes: `fast` (zero-LLM default) and `llm` (`standard` & `strict` rules.yaml).
  * Multi-account concurrent monitoring (4 email IDs concurrently, failure isolation,
    runtime add/remove).
  * 1,000+ email single-account burst throughput & race-free BLAKE3 deduplication test.
  * Provider-agnostic Webhook -> EmailIngestionService contract test.
  * End-to-end handoff into untouched FolderMonitor + runner.ingest_file.

Grouped log output: tests/unit/test_email_ingestion.log
"""
from __future__ import annotations

import io
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from docx import Document
from PIL import Image
from pydantic import SecretStr

from config.config import get_settings
from config.rules import load_pipeline
from core_agents import email_ingestion, email_monitor, email_pdf, files, metadata, parsing, watcher
from integrations import llm, repositories as repo_mod
from integrations.email_providers import (
    AttachmentDisposition,
    EmailAccountConfig,
    EmailIngestionOutcome,
    EmailProcessingStatus,
    EmailProviderType,
    NormalizedAttachment,
    NormalizedEmail,
    TransientEmailProviderError,
)
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_email_ingestion")


def _make_digital_pdf(lines: list[str]) -> bytes:
    """Render `lines` into deterministic PDF 1.4 bytes via `email_pdf.render_email_body_pdf`."""
    return email_pdf.render_email_body_pdf("\n".join(lines))


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module, email ingestion, email monitor, and folder monitor logs."""
    with capture_logs_to(
        __file__,
        logger_names=("test_email_ingestion", "email.ingestion", "email.monitor", "monitor"),
    ) as path:
        log.info("=== START: Email Ingestion, Multi-Account Monitor & Burst Stress Tests ===")
        yield path
        log.info("=== END: Email Ingestion, Multi-Account Monitor & Burst Stress Tests ===")


def _make_docx_bytes(lines: list[str]) -> bytes:
    """Build an in-memory `.docx` document containing one paragraph per string in `lines`."""
    doc = Document()
    for ln in lines:
        doc.add_paragraph(ln)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_png_bytes(width: int = 400, height: int = 300, noise: bool = False) -> bytes:
    """Create PNG bytes of size `width` x `height`, filled with white or random RGB noise."""
    if noise:
        import os as _os
        img = Image.frombytes("RGB", (width, height), _os.urandom(width * height * 3))
    else:
        img = Image.new("RGB", (width, height), "white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class StubProvider:
    """In-memory EmailProvider for deterministic multi-account and retry tests."""

    provider_name = "imap"

    def __init__(
        self,
        account_id: str,
        batches: list[list[NormalizedEmail]] | None = None,
        *,
        fail_fetch: Exception | None = None,
    ) -> None:
        """Initialize queued email batches, optional fetch error, and acknowledgment tracking."""
        self.account_id = account_id
        self._batches = list(batches or [])
        self.fail_fetch = fail_fetch
        self.acked: list[tuple[str, EmailProcessingStatus]] = []
        self.fetch_count = 0
        self.last_uidvalidity = "100"
        self.last_max_uid = 0

    def fetch_messages(self, *, batch_limit: int, min_uid: int | None = None) -> list[NormalizedEmail]:
        """Pop and return up to `batch_limit` queued emails, or raise `fail_fetch` if configured."""
        self.fetch_count += 1
        if self.fail_fetch is not None:
            raise self.fail_fetch
        if not self._batches:
            return []
        batch = self._batches.pop(0)[:batch_limit]
        for m in batch:
            if m.uid and m.uid.isdigit():
                self.last_max_uid = max(self.last_max_uid, int(m.uid))
        return batch

    def wait_for_updates(self, *, timeout_seconds: float, stop_event=None) -> bool:
        """Briefly wait on `stop_event` (capped at 50 ms) and return `False` for polling."""
        if stop_event is not None:
            stop_event.wait(min(timeout_seconds, 0.05))
        return False

    def acknowledge(self, email: NormalizedEmail, outcome: EmailIngestionOutcome) -> None:
        """Record terminal email statuses (`PROCESSED`, `DUPLICATE`, `DISCARDED`) as acknowledged."""
        if outcome.status in (EmailProcessingStatus.PROCESSED, EmailProcessingStatus.DUPLICATE, EmailProcessingStatus.DISCARDED):
            self.acked.append((email.source_id, outcome.status))

    def health_check(self) -> bool:
        """Return `True` when no simulated fetch failure is configured."""
        return self.fail_fetch is None


def test_normal_and_attachment_only_all_supported_formats(env):
    """Verify normal and attachment-only emails save `.pdf`, `.docx`, `.png`, and `.txt` with sidecars.

    Processes one standard email with a PDF and one headerless attachment-only email containing
    DOCX, PNG, and TXT files, asserting all 4 artifacts, `.meta.json` sidecars, and provider acks.
    """
    log.info("--- [1/10] E1 & E2: Normal + attachment-only emails across .pdf, .docx, .png, .txt ---")
    _, repo, _, _ = env
    s = get_settings()
    svc = email_ingestion.EmailIngestionService()

    pdf_bytes = _make_digital_pdf(["INVOICE INV-001", "PO-1004", "Vendor: Acme Corp", "Total Amount: USD 1250.00"])
    docx_bytes = _make_docx_bytes(["Rechnung RE-2025-004", "Bestellung PO-1004", "Gesamtbetrag: EUR 1760.00"])
    png_bytes = _make_png_bytes(200, 120)
    txt_bytes = b"Invoice No: INV-TXT-9\nVendor: TextLogistics\nPO-1004\nTotal Due: $450.00\n"

    emails = [
        NormalizedEmail(
            account_id="acct-main",
            source_id="imap:acct-main:INBOX:1:1",
            message_id="<m1@vendor.com>",
            uid="1",
            folder="INBOX",
            sender="billing@acme.com",
            subject="Invoice INV-001 PO-1004",
            received_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
            body_text="Attached is our invoice.",
            attachments=(
                NormalizedAttachment(filename="inv001.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),
            ),
        ),
        # E2: Attachment-only (missing subject, body_text, body_html, received_at)
        NormalizedEmail(
            account_id="acct-main",
            source_id="imap:acct-main:INBOX:1:2",
            message_id=None,
            uid="2",
            folder="INBOX",
            sender=None,
            subject=None,
            received_at=None,
            body_text=None,
            body_html=None,
            attachments=(
                NormalizedAttachment(filename="inv_de.docx", mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document", content=docx_bytes, size_bytes=len(docx_bytes)),
                NormalizedAttachment(filename="scan.png", mime_type="image/png", content=png_bytes, size_bytes=len(png_bytes)),
                NormalizedAttachment(filename="plain.txt", mime_type="text/plain", content=txt_bytes, size_bytes=len(txt_bytes)),
            ),
        ),
    ]
    prov = StubProvider("acct-main")
    outcomes, stats = svc.process_batch(emails, provider=prov, account_id="acct-main")
    svc.close()

    assert stats.processed == 2 and stats.saved_files == 4
    saved_names = sorted(p.name for p in s.INCOMING_DIR.iterdir())
    assert "inv001.pdf" in saved_names and "inv001.meta.json" in saved_names
    assert "inv_de.docx" in saved_names and "scan.png" in saved_names and "plain.txt" in saved_names
    meta2 = json.loads((s.INCOMING_DIR / "inv_de.meta.json").read_text(encoding="utf-8"))
    assert meta2["subject"] is None and meta2["attachments"] == ["inv_de.docx"]
    assert len(prov.acked) == 2
    log.info("PASS [1/10]: All 4 formats (.pdf/.docx/.png/.txt) + attachment-only email saved with .meta.json")


def test_body_only_inline_logo_large_inline_and_multi_attachment_filtering(env):
    """Verify body-to-PDF rendering, inline logo filtering, large inline scans, and multi-PDF gating.

    Tests three messages:
      1. HTML body invoice with a small inline logo and `.ics` file -> renders body PDF only.
      2. Large (>15 KB) standalone inline PNG screenshot -> preserved as an attachment artifact.
      3. Multi-attachment email with 2 invoice PDFs and 1 Terms PDF -> saves only the 2 invoices.
    """
    log.info("--- [2/10] E3, E4, E5, E6: Body-only PDF, inline logo skip, large inline PNG, 2 inv + 1 T&C ---")
    s = get_settings()
    svc = email_ingestion.EmailIngestionService()

    # E3 + E4: HTML body-only invoice + tiny 2KB inline signature logo + unsupported .ics invite
    tiny_logo = _make_png_bytes(40, 20, noise=False)
    assert len(tiny_logo) < 15360
    em_body = NormalizedEmail(
        account_id="a1",
        source_id="imap:a1:INBOX:1:10",
        uid="10",
        sender="ap@vendor.de",
        subject="Invoice RE-2026-77 - PO-1004",
        body_html="<html><body><h3>Invoice RE-2026-77</h3><table><tr><td>SKU-301</td><td>EUR 1,760.00</td></tr></table><p>Total Amount Due: EUR 1,760.00</p></body></html>",
        attachments=(
            NormalizedAttachment(
                filename="sig_logo.png",
                mime_type="image/png",
                content=tiny_logo,
                size_bytes=len(tiny_logo),
                content_disposition=AttachmentDisposition.INLINE,
                content_id="logo123",
            ),
            NormalizedAttachment(
                filename="invite.ics",
                mime_type="text/calendar",
                content=b"BEGIN:VCALENDAR\nEND:VCALENDAR",
                size_bytes=30,
            ),
        ),
    )
    out_body, _ = svc.process_email(em_body)
    assert out_body.status == EmailProcessingStatus.PROCESSED
    assert len(out_body.saved_artifacts) == 1
    assert out_body.saved_artifacts[0].origin == "email_body"
    assert Path(out_body.saved_artifacts[0].saved_path).read_bytes().startswith(b"%PDF-1.4")

    # E5: Large inline pasted scanned invoice screenshot (> 15 KB) MUST NOT be discarded
    big_inline = _make_png_bytes(320, 240, noise=True)
    assert len(big_inline) > 15360
    em_inline_inv = NormalizedEmail(
        account_id="a1",
        source_id="imap:a1:INBOX:1:11",
        uid="11",
        sender="scan@vendor.com",
        subject="Scanned invoice pasted inline",
        attachments=(
            NormalizedAttachment(
                filename="pasted_invoice.png",
                mime_type="image/png",
                content=big_inline,
                size_bytes=len(big_inline),
                content_disposition=AttachmentDisposition.INLINE,
                content_id="inline_scan_1",
            ),
        ),
    )
    out_inline, _ = svc.process_email(em_inline_inv)
    assert out_inline.status == EmailProcessingStatus.PROCESSED
    assert out_inline.saved_artifacts[0].origin == "attachment"

    # E6: Multi-attachment: 2 valid invoices + 1 non-invoice Terms & Conditions PDF
    inv_a = _make_digital_pdf(["TAX INVOICE INV-A1", "PO-1004", "Vendor: Alpha Ltd", "Total Due: USD 400.00"])
    inv_b = _make_digital_pdf(["TAX INVOICE INV-B2", "PO-1005", "Vendor: Beta Ltd", "Total Due: EUR 900.00"])
    tc_pdf = _make_digital_pdf(["GENERAL TERMS AND CONDITIONS OF SERVICE", "Section 1: Welcome to our privacy policy and company handbook."])
    em_multi = NormalizedEmail(
        account_id="a1",
        source_id="imap:a1:INBOX:1:12",
        uid="12",
        sender="docs@vendor.com",
        subject="Monthly statements",
        attachments=(
            NormalizedAttachment(filename="inv_a.pdf", mime_type="application/pdf", content=inv_a, size_bytes=len(inv_a)),
            NormalizedAttachment(filename="terms.pdf", mime_type="application/pdf", content=tc_pdf, size_bytes=len(tc_pdf)),
            NormalizedAttachment(filename="inv_b.pdf", mime_type="application/pdf", content=inv_b, size_bytes=len(inv_b)),
        ),
    )
    out_multi, _ = svc.process_email(em_multi)
    svc.close()
    assert out_multi.status == EmailProcessingStatus.PROCESSED
    assert len(out_multi.saved_artifacts) == 2
    saved_names = {Path(a.saved_path).name for a in out_multi.saved_artifacts}
    assert "inv_a.pdf" in saved_names and "inv_b.pdf" in saved_names and "terms.pdf" not in saved_names
    log.info("PASS [2/10]: Body-only PDF, inline logo filtering, large inline PNG, and 2-of-3 multi-attachment verified")


def test_dedup_across_renames_resent_body_and_failed_invoice_retry(env):
    """Verify BLAKE3 dedup catches renamed and resent-body duplicates while allowing failed retries.

    Seeds an active invoice checksum to reject a renamed duplicate, sends identical body-only
    emails twice to verify deterministic PDF dedup, and seeds a `failed` invoice checksum to
    confirm resubmission is accepted.
    """
    log.info("--- [3/10] E10, E11, E12: Dedup across renames & resent body; failed-invoice retry allowed ---")
    _, repo, _, _ = env
    s = get_settings()
    svc = email_ingestion.EmailIngestionService()

    # E10: Active invoice already in Postgres -> renamed duplicate skipped!
    pdf_bytes = _make_digital_pdf(["INVOICE INV-DUP-1", "PO-1004", "Total: USD 500.00"])
    csum = files.blake3_bytes(pdf_bytes)
    repo.invoices["inv-existing"] = {"invoice_id": "inv-existing", "checksum": csum, "path": "/data/processed/orig.pdf", "status": "approved"}

    em_dup = NormalizedEmail(
        account_id="a1",
        source_id="imap:a1:INBOX:1:20",
        uid="20",
        sender="v@example.com",
        subject="Resent renamed invoice",
        attachments=(
            NormalizedAttachment(filename="copy_final_v2.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),
        ),
    )
    out_dup, _ = svc.process_email(em_dup)
    assert out_dup.status == EmailProcessingStatus.DUPLICATE
    assert out_dup.duplicate_checksums == [csum]
    assert list(s.INCOMING_DIR.iterdir()) == []
    assert any(e["event"] == "duplicate" and e["checksum"] == csum for e in repo.events)

    # E11: Body-only invoice sent twice -> deterministic PDF -> identical BLAKE3 -> second caught as duplicate!
    body_txt = "Invoice No: INV-BODY-55\nPO-1004\nVendor: HafenLogistik\nTotal Amount Due: EUR 880.00"
    dt = datetime(2026, 5, 10, 8, 0, tzinfo=UTC)
    em_b1 = NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:21", uid="21", sender="a@b.com", subject="Inv 55", received_at=dt, body_text=body_txt)
    em_b2 = NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:22", uid="22", sender="a@b.com", subject="Inv 55", received_at=dt, body_text=body_txt)
    out_b1, _ = svc.process_email(em_b1)
    assert out_b1.status == EmailProcessingStatus.PROCESSED
    out_b2, _ = svc.process_email(em_b2)
    assert out_b2.status == EmailProcessingStatus.DUPLICATE

    # E12: Previously 'failed' invoice resent -> MUST be accepted cleanly!
    fail_pdf = _make_digital_pdf(["INVOICE INV-FAIL-RETRY", "PO-1004", "Total: USD 300.00"])
    fail_csum = files.blake3_bytes(fail_pdf)
    repo.invoices["inv-failed"] = {"invoice_id": "inv-failed", "checksum": fail_csum, "path": "/data/failed/fail.pdf", "status": "failed"}

    em_retry = NormalizedEmail(
        account_id="a1",
        source_id="imap:a1:INBOX:1:23",
        uid="23",
        sender="v@example.com",
        subject="Retry after outage",
        attachments=(
            NormalizedAttachment(filename="retry.pdf", mime_type="application/pdf", content=fail_pdf, size_bytes=len(fail_pdf)),
        ),
    )
    out_retry, _ = svc.process_email(em_retry)
    svc.close()
    assert out_retry.status == EmailProcessingStatus.PROCESSED
    assert (s.INCOMING_DIR / "retry.pdf").exists()
    log.info("PASS [3/10]: Renamed duplicate, resent body duplicate, and failed-invoice retry verified")


def test_discard_non_invoices_ooo_corrupt_empty_and_oversized(env, monkeypatch: pytest.MonkeyPatch):
    """Verify newsletters, auto-replies, empty messages, and corrupt/oversized files are discarded.

    Sets `MAX_FILE_SIZE_MB=1` and processes seven negative cases, asserting every message receives
    `EmailProcessingStatus.DISCARDED` with a non-empty reason and zero files written to incoming.
    """
    log.info("--- [4/10] E13 & E14: Discard non-invoices, OOO, corrupt, empty & oversized attachments ---")
    s = get_settings()
    monkeypatch.setattr(s, "MAX_FILE_SIZE_MB", 1)
    svc = email_ingestion.EmailIngestionService()

    cases = [
        ("newsletter", NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:30", uid="30", subject="Weekly Company Lunch", body_text="Join us tomorrow at 12:30 for pizza!")),
        ("ooo", NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:31", uid="31", subject="Out of Office: Invoice INV-1 Total $500", body_text="I am away until Monday. Invoice INV-1 Total $500", headers={"auto-submitted": "auto-replied"})),
        ("empty", NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:32", uid="32")),
        ("corrupt_pdf", NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:33", uid="33", attachments=(NormalizedAttachment(filename="bad.pdf", mime_type="application/pdf", content=b"NOT_A_PDF", size_bytes=9),))),
        ("corrupt_png", NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:34", uid="34", attachments=(NormalizedAttachment(filename="bad.png", mime_type="image/png", content=b"\x89PNG\r\n\x1a\ncorrupt", size_bytes=15),))),
        ("empty_att", NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:35", uid="35", attachments=(NormalizedAttachment(filename="zero.pdf", mime_type="application/pdf", content=b"", size_bytes=0),))),
        ("oversized", NormalizedEmail(account_id="a1", source_id="imap:a1:INBOX:1:36", uid="36", attachments=(NormalizedAttachment(filename="huge.pdf", mime_type="application/pdf", content=b"%PDF-1.4" + b"0" * (1024 * 1024 + 10), size_bytes=1024 * 1024 + 18),))),
    ]
    for label, em in cases:
        out, _ = svc.process_email(em)
        log.info("  case=%-12s -> status=%s reason=%s", label, out.status, out.discard_reason)
        assert out.status == EmailProcessingStatus.DISCARDED, f"expected discarded for {label}"
        assert out.discard_reason

    svc.close()
    assert list(s.INCOMING_DIR.iterdir()) == []
    log.info("PASS [4/10]: All 7 junk/OOO/corrupt/empty/oversized emails cleanly discarded with zero files written")


def test_transient_error_backoff_retry_exhaustion_and_crash_idempotency(env, monkeypatch: pytest.MonkeyPatch):
    """Verify transient-error backoff, retry exhaustion, ops reset recovery, and crash idempotency.

    Injects a DB `ConnectionError` to confirm `TRANSIENT_ERROR` skips acking, enforces backoff,
    transitions to `RETRY_EXHAUSTED` at `IMAP_MAX_RETRIES`, recovers after `reset_email_for_retry`,
    and idempotently re-acknowledges an already-committed message after clearing memory caches.
    """
    log.info("--- [5/10] E15 & E17: Transient error backoff, no \\Seen, recovery, retry_exhausted & crash idempotency ---")
    _, repo, _, _ = env
    s = get_settings()
    monkeypatch.setattr(s, "IMAP_MAX_RETRIES", 2)
    svc = email_ingestion.EmailIngestionService()
    prov = StubProvider("a1")

    pdf_bytes = _make_digital_pdf(["INVOICE INV-TR-1", "PO-1004", "Total: USD 999.00"])
    em = NormalizedEmail(
        account_id="a1",
        source_id="imap:a1:INBOX:1:40",
        message_id="<tr-40@v.com>",
        uid="40",
        subject="Invoice INV-TR-1",
        attachments=(NormalizedAttachment(filename="tr.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),),
    )

    # Simulate transient DB outage during find_active_by_checksum
    orig_find = repo_mod.find_active_by_checksum
    monkeypatch.setattr(repo_mod, "find_active_by_checksum", lambda _c: (_ for _ in ()).throw(ConnectionError("Postgres down")))
    out1, _ = svc.process_email(em, provider=prov)
    assert out1.status == EmailProcessingStatus.TRANSIENT_ERROR
    assert prov.acked == []  # NEVER marked \Seen on transient error!
    assert list(s.INCOMING_DIR.iterdir()) == []

    # Immediate re-poll while inside backoff window -> skipped cleanly!
    out_wait, skipped = svc.process_email(em, provider=prov)
    assert skipped is True and out_wait.error_message == "waiting_for_backoff"

    # Expire backoff & keep failing -> hits max_retries=2 -> RETRY_EXHAUSTED
    repo.email_messages[em.source_id]["next_retry_at"] = datetime.now(UTC) - timedelta(seconds=5)
    out2, _ = svc.process_email(em, provider=prov)
    assert out2.status == EmailProcessingStatus.RETRY_EXHAUSTED
    assert prov.acked == []

    # Ops manual retry reset + DB recovers -> succeeds cleanly!
    assert repo.reset_email_for_retry(em.source_id) is not None
    monkeypatch.setattr(repo_mod, "find_active_by_checksum", orig_find)
    out3, skipped3 = svc.process_email(em, provider=prov)
    assert skipped3 is False and out3.status == EmailProcessingStatus.PROCESSED
    assert (s.INCOMING_DIR / "tr.pdf").exists()
    assert len(prov.acked) == 1

    # E17: Crash mid-processing after DB commit BEFORE IMAP \Seen (clear memory cache + null acknowledged_at)
    svc.clear_caches()
    repo.email_messages[em.source_id]["acknowledged_at"] = None
    out4, skipped4 = svc.process_email(em, provider=prov)
    svc.close()
    assert skipped4 is True and out4.status == EmailProcessingStatus.PROCESSED
    assert len(prov.acked) == 2  # re-ran acknowledge idempotently with ZERO duplicate files!
    log.info("PASS [5/10]: Transient error backoff, retry exhaustion, ops recovery & crash idempotency verified")


def test_llm_intake_mode_standard_vs_strict_qualification_gate(env, monkeypatch: pytest.MonkeyPatch):
    """Verify `intake_mode='llm'` enforces strict vs standard gates and treats LLM 429 as transient.

    Stubs `parsing.parse_invoice` with a partial invoice missing `vendor_id` to check strict mode
    discards it while standard mode accepts it for HITL review, then raises a rate-limit error to
    verify `TRANSIENT_ERROR` status instead of discarding.
    """
    log.info("--- [6/10] Optional intake_mode='llm': standard vs strict rules.yaml qualification gate ---")
    s = get_settings()
    pipe = load_pipeline()
    monkeypatch.setattr(pipe.email_ingestion, "intake_mode", "llm")

    # Invoice missing vendor_id (valid in standard HITL mode, rejected in strict mode!)
    partial_invoice = {
        "header": {
            "invoice_no": "INV-PART-1",
            "invoice_date": "2026-05-01",
            "po_number": "PO-1004",
            "vendor_name": "HafenLogistik GmbH",
            "vendor_id": None,
            "currency": "EUR",
            "total_amount": "500.00",
        },
        "line_items": [{"line_no": 1, "item_code": "SKU-301", "description": "Crates", "qty": "10", "unit_price": "50.00", "total": "500.00"}],
        "extras": {},
    }
    from core_agents.domain import ExtractedInvoice
    monkeypatch.setattr(parsing, "parse_invoice", lambda *_a, **_kw: ExtractedInvoice.model_validate(partial_invoice))

    pdf_bytes = _make_digital_pdf(["INVOICE INV-PART-1", "Total: EUR 500.00"])
    svc = email_ingestion.EmailIngestionService()

    # Strict mode rejects missing vendor_id
    monkeypatch.setattr(pipe.email_ingestion, "qualification_mode", "strict")
    em_strict = NormalizedEmail(
        account_id="a1", source_id="imap:a1:INBOX:1:60", uid="60",
        attachments=(NormalizedAttachment(filename="part_strict.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),),
    )
    out_strict, _ = svc.process_email(em_strict)
    assert out_strict.status == EmailProcessingStatus.DISCARDED
    assert "missing_required_details:vendor_id" in (out_strict.discard_reason or "")

    # Standard mode accepts partial invoice so HITL catches missing vendor_id
    monkeypatch.setattr(pipe.email_ingestion, "qualification_mode", "standard")
    em_std = NormalizedEmail(
        account_id="a1", source_id="imap:a1:INBOX:1:61", uid="61",
        attachments=(NormalizedAttachment(filename="part_std.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),),
    )
    out_std, _ = svc.process_email(em_std)
    assert out_std.status == EmailProcessingStatus.PROCESSED
    assert (s.INCOMING_DIR / "part_std.pdf").exists()

    # Bedrock/LLM outage (RateLimitError / ServiceUnavailable) in llm mode -> transient_error (NEVER discarded!)
    class _FakeRateLimitError(RuntimeError):
        """Simulated LLM rate-limit exception for transient-error classification tests."""
        pass

    monkeypatch.setattr(parsing, "parse_invoice", lambda *_a, **_kw: (_ for _ in ()).throw(_FakeRateLimitError("Bedrock 429")))
    em_429 = NormalizedEmail(
        account_id="a1", source_id="imap:a1:INBOX:1:62", uid="62",
        attachments=(NormalizedAttachment(filename="throttled.pdf", mime_type="application/pdf", content=pdf_bytes + b" ", size_bytes=len(pdf_bytes) + 1),),
    )
    out_429, _ = svc.process_email(em_429)
    svc.close()
    assert out_429.status == EmailProcessingStatus.TRANSIENT_ERROR
    log.info("PASS [6/10]: LLM intake mode strict/standard gates & Bedrock 429 transient handling verified")


def test_multi_account_concurrent_monitoring_and_failure_isolation(env):
    """Verify `EmailMonitor` polls multiple accounts concurrently while isolating failing accounts.

    Registers three healthy stub accounts and one failing account, runs `poll_once`, checks all
    three healthy invoices and sidecars are saved, inspects per-account error/metric counters, and
    verifies dynamic account removal.
    """
    log.info("--- [7/10] Multi-account concurrent monitoring across 4 email IDs + failure isolation ---")
    s = get_settings()
    mon = email_monitor.EmailMonitor()

    accounts = [
        EmailAccountConfig(account_id="gmail-ap", email="ap@gmail.com", password=SecretStr("p1"), idle_enabled=False, poll_interval_seconds=0.05),
        EmailAccountConfig(account_id="outlook-eu", email="eu@outlook.com", password=SecretStr("p2"), idle_enabled=False, poll_interval_seconds=0.05),
        EmailAccountConfig(account_id="custom-corp", email="invoices@acme.io", host="mail.acme.io", password=SecretStr("p3"), idle_enabled=False, poll_interval_seconds=0.05),
        EmailAccountConfig(account_id="broken-acct", email="down@yahoo.com", password=SecretStr("p4"), idle_enabled=False, poll_interval_seconds=0.05),
    ]
    for idx, acct in enumerate(accounts, start=1):
        if acct.account_id == "broken-acct":
            prov = StubProvider(acct.account_id, fail_fetch=TransientEmailProviderError("connection refused"))
        else:
            pdf_b = _make_digital_pdf([f"INVOICE INV-MULTI-{idx}", f"PO-100{idx}", f"Total: USD {100 * idx}.00"])
            em = NormalizedEmail(
                account_id=acct.account_id or "a",
                source_id=f"imap:{acct.account_id}:INBOX:1:{idx}",
                uid=str(idx),
                sender=f"vendor{idx}@example.com",
                subject=f"Invoice INV-MULTI-{idx}",
                attachments=(NormalizedAttachment(filename=f"multi_{idx}.pdf", mime_type="application/pdf", content=pdf_b, size_bytes=len(pdf_b)),),
            )
            prov = StubProvider(acct.account_id or "a", batches=[[em]])
        mon.add_account(acct, provider=prov, start_worker=False)

    assert mon.account_count() == 4
    stats = mon.poll_once()
    assert stats.fetched == 3 and stats.processed == 3 and stats.saved_files == 3 and stats.transient_errors == 1

    # Verify all 3 healthy accounts saved their invoices concurrently while broken account isolated
    for i in (1, 2, 3):
        assert (s.INCOMING_DIR / f"multi_{i}.pdf").exists()
        assert (s.INCOMING_DIR / f"multi_{i}.meta.json").exists()

    listed = {a["account_id"]: a for a in mon.list_accounts()}
    assert listed["broken-acct"]["consecutive_errors"] == 1
    assert listed["gmail-ap"]["metrics"]["processed"] == 1
    assert mon.remove_account("broken-acct") is True
    assert mon.account_count() == 3
    mon.stop()
    log.info("PASS [7/10]: 4 concurrent email accounts monitored with complete failure isolation & dynamic removal")


def test_high_throughput_1000_emails_single_account_burst_stress(env):
    """Stress-test 1,000 concurrent emails on one account for race-free dedup and throughput.

    Submits 600 unique TXT invoices, 200 identical duplicate TXT invoices, 100 body-only invoices,
    and 100 non-invoice spam emails across 24 workers, asserting exact counts (701 saved, 199
    duplicates, 100 discarded, 0 errors) and completion under 15 seconds.
    """
    log.info("--- [8/10] HIGH-THROUGHPUT BURST STRESS TEST: 1,000 emails to SAME email ID ---")
    s = get_settings()
    svc = email_ingestion.EmailIngestionService(max_workers=24)

    # Compose 1,000 emails arriving in a single burst on the same email ID:
    #   - 600 unique plain-text/TXT invoice attachments (fast path)
    #   - 200 duplicate invoice attachments (exact same content racing across 24 worker threads!)
    #   - 100 unique body-only invoice emails (rendered to deterministic PDFs)
    #   - 100 non-invoice spam/newsletters (must be cleanly discarded!)
    shared_dup_txt = b"Invoice No: INV-SHARED-DUP\nPO-1004\nVendor: DupCorp\nTotal Due: USD 777.00\n"
    burst: list[NormalizedEmail] = []
    uid = 0

    for i in range(600):
        uid += 1
        payload = f"Invoice No: INV-BURST-{i:04d}\nPO-1004\nVendor: BurstVendor-{i}\nTotal Amount Due: USD {100 + i}.00\n".encode()
        burst.append(
            NormalizedEmail(
                account_id="high-vol@company.com",
                source_id=f"imap:highvol:INBOX:1:{uid}",
                message_id=f"<burst-{uid}@vendor.com>",
                uid=str(uid),
                sender=f"v{i}@vendor.com",
                subject=f"Invoice INV-BURST-{i:04d}",
                attachments=(NormalizedAttachment(filename=f"burst_{i:04d}.txt", mime_type="text/plain", content=payload, size_bytes=len(payload)),),
            )
        )

    for i in range(200):
        uid += 1
        burst.append(
            NormalizedEmail(
                account_id="high-vol@company.com",
                source_id=f"imap:highvol:INBOX:1:{uid}",
                message_id=f"<dup-{uid}@vendor.com>",
                uid=str(uid),
                sender="dup@vendor.com",
                subject=f"Resent Invoice copy {i}",
                attachments=(NormalizedAttachment(filename=f"renamed_dup_{i:03d}.txt", mime_type="text/plain", content=shared_dup_txt, size_bytes=len(shared_dup_txt)),),
            )
        )

    for i in range(100):
        uid += 1
        burst.append(
            NormalizedEmail(
                account_id="high-vol@company.com",
                source_id=f"imap:highvol:INBOX:1:{uid}",
                message_id=f"<body-{uid}@vendor.com>",
                uid=str(uid),
                sender=f"body{i}@vendor.com",
                subject=f"Body Invoice B-{i:03d}",
                body_text=f"Invoice No: B-{i:03d}\nPO-1004\nVendor: BodyCorp {i}\nTotal Amount Due: EUR {200 + i}.00",
            )
        )

    for i in range(100):
        uid += 1
        burst.append(
            NormalizedEmail(
                account_id="high-vol@company.com",
                source_id=f"imap:highvol:INBOX:1:{uid}",
                message_id=f"<spam-{uid}@promo.com>",
                uid=str(uid),
                sender="news@promo.com",
                subject=f"Newsletter issue {i}",
                body_text="Check out our latest blog post and holiday office hours!",
            )
        )

    t0 = time.perf_counter()
    _, stats = svc.process_batch(burst, account_id="high-vol@company.com")
    elapsed_s = time.perf_counter() - t0
    svc.close()

    throughput = len(burst) / max(elapsed_s, 0.001)
    log.info(
        "  BURST RESULT: fetched=%d processed=%d saved_files=%d duplicates=%d discarded=%d errors=%d elapsed=%.3fs (%.0f emails/sec)",
        stats.fetched, stats.processed, stats.saved_files, stats.duplicates, stats.discarded,
        stats.transient_errors, elapsed_s, throughput,
    )
    # Exact race-free counts: 600 unique TXT + 1 winner of 200 dup TXT + 100 unique body PDFs = 701 saved!
    assert stats.fetched == 1000
    assert stats.processed == 701
    assert stats.saved_files == 701
    assert stats.duplicates == 199
    assert stats.discarded == 100
    assert stats.transient_errors == 0

    all_files = list(s.INCOMING_DIR.iterdir())
    meta_files = [p for p in all_files if p.name.endswith(".meta.json")]
    inv_files = [p for p in all_files if not p.name.endswith(".meta.json")]
    assert len(inv_files) == 701 and len(meta_files) == 701
    assert elapsed_s < 15.0  # completes rapidly with low latency
    log.info("PASS [8/10]: 1,000-email single-account burst processed with ZERO duplicate races at %.0f emails/sec", throughput)


def test_webhook_provider_agnostic_ingestion(env):
    """Verify `EmailMonitor.ingest_webhook_email` ingests a webhook `NormalizedEmail` without IMAP."""
    log.info("--- [9/10] Provider-agnostic contract: Webhook NormalizedEmail through EmailIngestionService ---")
    s = get_settings()
    mon = email_monitor.EmailMonitor()
    pdf_bytes = _make_digital_pdf(["INVOICE INV-WH-1", "PO-1004", "Total: USD 420.00"])
    wh_email = NormalizedEmail(
        provider=EmailProviderType.WEBHOOK,
        account_id="webhook-sendgrid",
        source_id="webhook:sendgrid:evt-42",
        message_id="<wh42@vendor.com>",
        sender="ap@vendor.com",
        subject="Webhook Invoice PO-1004",
        attachments=(NormalizedAttachment(filename="wh_inv.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),),
    )
    out = mon.ingest_webhook_email(wh_email)
    mon.stop()
    assert out.status == EmailProcessingStatus.PROCESSED
    assert (s.INCOMING_DIR / "wh_inv.pdf").exists()
    assert (s.INCOMING_DIR / "wh_inv.meta.json").exists()
    log.info("PASS [9/10]: Webhook NormalizedEmail ingested cleanly with zero IMAP coupling")


def test_end_to_end_handoff_to_untouched_folder_monitor_and_workflow(env, monkeypatch: pytest.MonkeyPatch):
    """Verify end-to-end handoff from `EmailIngestionService` into `FolderMonitor` and workflow runner.

    Ingests an email PDF into `INCOMING_DIR` with its `.meta.json` sidecar, triggers
    `FolderMonitor.scan_once`, and asserts metadata relocation, `awaiting_review` repository state,
    preserved sender metadata, and file movement into `PROCESSED_DIR`.
    """
    log.info("--- [10/10] End-to-end handoff: EmailIngestionService -> INCOMING_DIR -> untouched FolderMonitor -> workflow ---")
    _, repo, _, _ = env
    s = get_settings()
    monkeypatch.setattr(s, "FILE_STABLE_SECONDS", 0.0)

    svc = email_ingestion.EmailIngestionService()
    pdf_bytes = _make_digital_pdf(["Rechnung RE-2025-004", "Bestellung PO-1004", "HafenLogistik GmbH", "Gesamtbetrag: EUR 1760.00"])
    em = NormalizedEmail(
        account_id="acct-e2e",
        source_id="imap:acct-e2e:INBOX:1:500",
        message_id="<e2e-500@hafenlogistik.de>",
        uid="500",
        folder="INBOX",
        sender="billing@hafenlogistik.de",
        subject="Rechnung RE-2025-004 - Bestellung PO-1004",
        received_at=datetime(2025, 5, 2, 9, 15, tzinfo=UTC),
        attachments=(NormalizedAttachment(filename="INV_DE_E2E.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),),
    )
    out, _ = svc.process_email(em)
    svc.close()
    assert out.status == EmailProcessingStatus.PROCESSED

    # Now run the UNTOUCHED FolderMonitor!
    fm = watcher.FolderMonitor()
    submitted = fm.scan_once()
    fm._pool.shutdown(wait=True)

    assert submitted == 1
    assert (s.METADATA_DIR / "INV_DE_E2E.meta.json").exists()
    assert metadata.find_metadata_for("INV_DE_E2E.pdf") is not None
    assert len(repo.invoices) == 1
    inv = next(iter(repo.invoices.values()))
    assert inv["status"] == "awaiting_review"
    assert inv["metadata"]["sender"] == "billing@hafenlogistik.de"
    assert Path(inv["path"]).parent == s.PROCESSED_DIR
    log.info("PASS [10/10]: Email -> INCOMING_DIR -> untouched FolderMonitor -> LangGraph+ADK pipeline verified")


def test_unseen_large_backlog_prioritizes_newest_invoice_and_skips_handled_without_marking_seen(env):
    """Verify UNSEEN + mark_seen_on_terminal=False never starves new invoices or loops infinitely.

    Simulates a Gmail-like mailbox with more UNSEEN messages than ``batch_limit`` where
    ``mark_seen_on_terminal=False`` leaves all emails unread on the server. Confirms:
      1. Poll 1 prioritizes the newest ``batch_limit`` UIDs and immediately saves the fresh invoice.
      2. Poll 2 drains the remaining older unread backlog without re-fetching Poll 1 UIDs.
      3. Poll 3 performs zero MIME fetches once all UNSEEN UIDs are handled.
      4. A newly arrived invoice (UID N+1) is fetched on its own with zero re-downloads.
    """
    from integrations.email_providers.imap_adapter import ImapEmailAdapter
    from tests.unit.test_imap_adapter import FakeMailBox, _fake_att, _fake_msg

    s = get_settings()
    acct = EmailAccountConfig(
        account_id="gmail-backlog",
        email="ap@gmail.com",
        password=SecretStr("abcdefghijklmnop"),
        batch_limit=5,
        connections=2,
        fetch_criteria="UNSEEN",
        mark_seen_on_terminal=False,
        idle_enabled=False,
    )

    # 11 old unread non-invoice emails (UIDs 1..11) + 1 fresh invoice at UID 12 (> batch_limit=5)
    inv_pdf = _make_digital_pdf(["INVOICE INV-FRESH-12", "PO-1004", "Vendor: FreshCo", "Total: USD 420.00"])
    server_messages = [
        _fake_msg(uid=str(i), subject=f"Old newsletter {i}", text=f"News update {i}", attachments=[])
        for i in range(1, 12)
    ]
    server_messages.append(
        _fake_msg(
            uid="12",
            subject="Invoice INV-FRESH-12",
            text="Please see attached invoice.",
            attachments=[_fake_att(filename="fresh_12.pdf", payload=inv_pdf)],
        )
    )

    mb = FakeMailBox(server_messages, uidvalidity=777)
    adapter = ImapEmailAdapter(acct, mailbox_factory=lambda _a: mb)
    mon = email_monitor.EmailMonitor()
    mon.add_account(acct, provider=adapter, start_worker=False)
    try:
        # Poll 1: fetches newest 5 (UIDs 8..12) -> immediately processes fresh invoice UID 12!
        st1 = mon.poll_once(account_id="gmail-backlog")
        assert st1.fetched == 5
        assert st1.processed == 1 and st1.saved_files == 1 and st1.discarded == 4
        assert (s.INCOMING_DIR / "fresh_12.pdf").exists()
        # Default mark_seen_on_invoice=True flagged ONLY invoice UID 12 as \Seen (not the 4 discarded newsletters!)
        assert [c[0] for c in mb.flag_calls] == [["12"]]

        # Poll 2 & 3: drain older backlog (UIDs 3..7, then UIDs 1..2) without re-fetching 8..12
        st2 = mon.poll_once(account_id="gmail-backlog")
        assert st2.fetched == 5 and st2.discarded == 5 and st2.skipped_existing == 0
        st3 = mon.poll_once(account_id="gmail-backlog")
        assert st3.fetched == 2 and st3.discarded == 2 and st3.skipped_existing == 0

        # Poll 4: all 12 remain UNSEEN on server, yet ZERO MIME fetches happen!
        fetch_calls_before = len(mb.fetch_calls)
        st4 = mon.poll_once(account_id="gmail-backlog")
        assert st4.fetched == 0
        assert len(mb.fetch_calls) == fetch_calls_before

        # New invoice arrives at UID 13 -> fetches ONLY UID 13!
        inv_pdf_13 = _make_digital_pdf(["INVOICE INV-FRESH-13", "PO-1005", "Vendor: FreshCo", "Total: USD 910.00"])
        mb.messages["13"] = _fake_msg(
            uid="13",
            subject="Invoice INV-FRESH-13",
            text="Attached invoice 13",
            attachments=[_fake_att(filename="fresh_13.pdf", payload=inv_pdf_13)],
        )
        st5 = mon.poll_once(account_id="gmail-backlog")
        assert st5.fetched == 1 and st5.processed == 1 and st5.saved_files == 1
        assert (s.INCOMING_DIR / "fresh_13.pdf").exists()
    finally:
        mon.stop()


def test_spam_companion_ingests_body_invoice_and_deduplicates_if_moved_to_inbox(env):
    """Verify a spam-folder companion ingests an invoice and deduplicates if later moved to INBOX."""
    s = get_settings()
    inbox_acct = EmailAccountConfig(
        account_id="gmail-ap",
        email="ap@gmail.com",
        password=SecretStr("abcdefghijklmnop"),
        folder="INBOX",
        include_spam=True,
        idle_enabled=False,
    )
    spam_acct = inbox_acct.build_spam_companion()
    assert spam_acct is not None
    assert spam_acct.folder == "[Gmail]/Spam"
    assert spam_acct.account_id == "gmail-ap-spam"

    dt = datetime(2025, 6, 1, 9, 0, tzinfo=UTC)
    body = (
        "invoice\n"
        "OceanFreight Pvt Ltd 3 Coastal Road, Mumbai, India Date: 1 June 2025 PO: PO-1006\n"
        "SKU-501 | Container Transport | 5 | 8000 | 40000\n"
        "Subtotal: 40000\nTax (10%): 4000\nTotal: 44000"
    )
    spam_msg = NormalizedEmail(
        account_id=spam_acct.account_id or "gmail-ap-spam",
        source_id=f"imap:{spam_acct.account_id}:[Gmail]/Spam:1:1",
        message_id="<oceanfreight-1006@mail.gmail.com>",
        uid="1",
        folder="[Gmail]/Spam",
        sender="vendor@gmail.com",
        subject="invoice data",
        received_at=dt,
        body_text=body,
    )
    moved_inbox_msg = NormalizedEmail(
        account_id="gmail-ap",
        source_id="imap:gmail-ap:INBOX:1:11",
        message_id="<oceanfreight-1006@mail.gmail.com>",
        uid="11",
        folder="INBOX",
        sender="vendor@gmail.com",
        subject="invoice data",
        received_at=dt,
        body_text=body,
    )

    mon = email_monitor.EmailMonitor()
    mon.add_account(inbox_acct, provider=StubProvider("gmail-ap", batches=[[], [moved_inbox_msg]]), start_worker=False)
    mon.add_account(spam_acct, provider=StubProvider("gmail-ap-spam", batches=[[spam_msg], []]), start_worker=False)
    try:
        # Poll 1: spam companion ingests the body-only invoice PDF
        st1 = mon.poll_once()
        assert st1.fetched == 1 and st1.processed == 1 and st1.saved_files == 1
        assert (s.INCOMING_DIR / "invoice_data.pdf").exists()

        # Poll 2: user clicks 'Not spam' moving exact same email to INBOX -> skipped cleanly, 0 duplicate files!
        st2 = mon.poll_once()
        assert st2.fetched == 1 and st2.saved_files == 0 and st2.skipped_existing == 1
    finally:
        mon.stop()
