"""Unit tests for the provider-isolated IMAP & Webhook Email Adapters,
universal email-ID auto-resolution, multi-account configuration, MIME/charset
normalization, parallel burst fetching, IDLE push, and secret redaction.

Grouped log output: tests/unit/test_imap_adapter.log
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime
from email.mime.application import MIMEApplication
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from config.config import Settings
from config.logging_utils import sanitize_log_message
from integrations.email_providers import (
    AttachmentDisposition,
    EmailAccountConfig,
    EmailIngestionOutcome,
    EmailProcessingStatus,
    NormalizedEmail,
    PermanentEmailProviderError,
    TransientEmailProviderError,
    load_configured_accounts,
    resolve_imap_server,
    resolve_spam_folder,
)
from integrations.email_providers.imap_adapter import ImapEmailAdapter, normalize_imap_message
from integrations.email_providers.webhook_adapter import (
    WebhookEmailAdapter,
    sanitize_attachment_filename,
    sniff_mime_and_ext,
    verify_webhook_signature,
)
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_imap_adapter")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture IMAP and webhook adapter logs into ``tests/unit/test_imap_adapter.log``."""
    with capture_logs_to(
        __file__,
        logger_names=("test_imap_adapter", "email.imap", "email.providers"),
    ) as path:
        log.info("=== START: IMAP & Webhook Email Adapter Unit Tests ===")
        yield path
        log.info("=== END: IMAP & Webhook Email Adapter Unit Tests ===")


def _fake_att(
    filename: str | None = "invoice.pdf",
    payload: bytes = b"%PDF-1.4 invoice",
    content_type: str = "application/pdf",
    content_disposition: str = "attachment",
    content_id: str | None = None,
):
    """Build a ``SimpleNamespace`` mimicking an ``imap_tools`` attachment object."""
    return SimpleNamespace(
        filename=filename,
        payload=payload,
        content_type=content_type,
        content_disposition=content_disposition,
        content_id=content_id,
    )


def _fake_msg(
    uid: str = "1",
    from_: str | None = "vendor@example.com",
    to: tuple[str, ...] = ("ap@company.com",),
    subject: str | None = "Invoice INV-100",
    date: datetime | None = datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
    text: str | None = "Invoice body",
    html: str | None = None,
    attachments: list | None = None,
    headers: dict | None = None,
    obj: object | None = None,
):
    """Build a ``SimpleNamespace`` mimicking an ``imap_tools.MailMessage`` with defaults."""
    return SimpleNamespace(
        uid=uid,
        from_=from_,
        to=to,
        subject=subject,
        date=date,
        text=text,
        html=html,
        attachments=attachments or [],
        headers=headers or {"message-id": (f"<msg-{uid}@example.com>",)},
        obj=obj,
    )


class FakeMailBox:
    """In-memory mock of imap_tools.MailBox tracking every call & mark_seen invariant."""

    def __init__(
        self,
        messages: list,
        *,
        uidvalidity: int = 170001,
        idle_responses: list | None = None,
        fail_on_fetch: Exception | None = None,
    ) -> None:
        """Initialize the in-memory mailbox keyed by UID with call trackers and stubs."""
        self.messages = {str(m.uid): m for m in messages}
        self.uidvalidity = uidvalidity
        self.idle_responses = idle_responses
        self.fail_on_fetch = fail_on_fetch
        self.fetch_calls: list[dict] = []
        self.flag_calls: list[tuple] = []
        self.move_calls: list[tuple] = []
        self.folder = SimpleNamespace(status=lambda f: {"UIDVALIDITY": self.uidvalidity})
        self.idle = SimpleNamespace(wait=lambda timeout=5.0: self.idle_responses or [])

    def __enter__(self):
        """Enter the mailbox context and return ``self``."""
        return self

    def __exit__(self, *exc):
        """Exit the mailbox context without suppressing exceptions."""
        return False

    def uids(self, criteria=None):
        """Return stored message UIDs sorted numerically."""
        return sorted(self.messages.keys(), key=lambda x: int(x) if x.isdigit() else 0)

    def fetch(self, criteria=None, limit=None, mark_seen=True, reverse=False, bulk=False):
        """Record fetch options, optionally raise ``fail_on_fetch``, and return matching messages.

        Supports filtering by comma-separated UIDs passed either as a dict or as an
        ``imap_tools`` criteria string, and applies ``limit`` if provided.
        """
        self.fetch_calls.append({"criteria": criteria, "limit": limit, "mark_seen": mark_seen, "bulk": bulk})
        if self.fail_on_fetch is not None:
            raise self.fail_on_fetch
        # If criteria specifies specific UIDs, return only that slice
        crit_str = str(criteria)
        selected = list(self.messages.values())
        if isinstance(criteria, dict) and "uid" in criteria:
            wanted = set(criteria["uid"].split(","))
            selected = [m for m in selected if str(m.uid) in wanted]
        elif "UID " in crit_str.upper():
            # imap_tools.AND(uid="1,2,3") or AND(uid="42") string representation
            import re as _re
            m = _re.search(r"UID\s+([0-9,]+)", crit_str, _re.IGNORECASE)
            if m:
                wanted = set(m.group(1).split(","))
                selected = [msg for msg in selected if str(msg.uid) in wanted]
        if limit is not None:
            selected = selected[:limit]
        return selected

    def flag(self, uids, flags, value):
        """Record a flag update call as ``(list(uids), flags, value)``."""
        self.flag_calls.append((list(uids), flags, value))

    def move(self, uids, dest):
        """Record a folder move call as ``(list(uids), dest)``."""
        self.move_calls.append((list(uids), dest))


def test_universal_email_provider_resolution_and_multi_account_loading(tmp_path: Path):
    """Verify IMAP host/port auto-resolution and multi-source account loading without secret leaks.

    Tests known providers, generic domain fallback, explicit STARTTLS overrides, invalid address
    rejection, and merging of ``IMAP_ACCOUNTS_JSON``, ``IMAP_ACCOUNTS_FILE``, and legacy single
    account settings while confirming passwords never appear in public dicts or ``repr``.
    """
    log.info("--- [1/8] Universal email ID IMAP auto-resolution & multi-account config loading ---")
    assert resolve_imap_server("ap@gmail.com") == ("imap.gmail.com", 993, True, False)
    assert resolve_imap_server("billing@outlook.com") == ("outlook.office365.com", 993, True, False)
    assert resolve_imap_server("finance@yahoo.com") == ("imap.mail.yahoo.com", 993, True, False)
    assert resolve_imap_server("invoices@zoho.in") == ("imap.zoho.in", 993, True, False)
    assert resolve_imap_server("ap@icloud.com") == ("imap.mail.me.com", 993, True, False)
    assert resolve_imap_server("ap@fastmail.com") == ("imap.fastmail.com", 993, True, False)
    assert resolve_imap_server("ap@proton.me") == ("127.0.0.1", 1143, False, True)
    # Arbitrary custom domain falls back cleanly to imap.<domain>:993
    assert resolve_imap_server("ap@logistics-corp.io") == ("imap.logistics-corp.io", 993, True, False)
    # Explicit custom host/port/STARTTLS overrides work for ANY domain
    assert resolve_imap_server(
        "ap@custom.internal", explicit_host="mail.custom.internal", explicit_port=143, use_ssl=False, starttls=True
    ) == ("mail.custom.internal", 143, False, True)
    with pytest.raises(ValueError):
        resolve_imap_server("not-an-email")

    # Multi-account JSON + file + legacy single-account all merge cleanly without exposing passwords
    acct_file = tmp_path / "accounts.json"
    acct_file.write_text(
        json.dumps([{"email": "file-inbox@zoho.com", "password": "secret-file-pw"}]),
        encoding="utf-8",
    )
    settings = Settings(
        POSTGRES_DB="test", AGENT_DB_USER="a", AGENT_DB_PASSWORD="p", READER_DB_USER="r", READER_DB_PASSWORD="p",
        AWS_REGION_NAME="us-east-1", LLM_REASONING_MODEL="m", LLM_TRANSLATION_MODEL="m",
        LLM_RAG_MODEL="m", LLM_FAST_MODEL="m", EMBEDDING_MODEL="m",
        IMAP_ENABLED=True,
        IMAP_USERNAME="legacy@gmail.com",
        IMAP_PASSWORD=SecretStr("secret-legacy-pw"),
        IMAP_ACCOUNTS_JSON=json.dumps([
            {"email": "acct1@outlook.com", "password": "secret-outlook-pw"},
            {"email": "acct2@acme.de", "host": "mail.acme.de", "port": 993, "password": "secret-acme-pw"},
        ]),
        IMAP_ACCOUNTS_FILE=acct_file,
    )
    accounts = load_configured_accounts(settings)
    assert len(accounts) == 4
    emails = {a.email for a in accounts}
    assert emails == {"acct1@outlook.com", "acct2@acme.de", "file-inbox@zoho.com", "legacy@gmail.com"}
    for a in accounts:
        pub = a.to_public_dict()
        assert "password" not in pub
        assert "secret-" not in json.dumps(pub)
        assert "secret-" not in repr(a)
    log.info("PASS [1/8]: Auto-resolved 8+ providers, custom corporate hosts, and 4 concurrent accounts safely")


def test_imap_fetch_enforces_mark_seen_false_and_uidvalidity_source_id():
    """Verify ``ImapEmailAdapter.fetch_messages`` enforces ``mark_seen=False`` and UIDVALIDITY IDs.

    Checks that fetched messages encode ``uidvalidity`` in ``source_id``, advance
    ``last_max_uid``, and produce distinct IDs when the mailbox ``UIDVALIDITY`` changes.
    """
    log.info("--- [2/8] ImapEmailAdapter ALWAYS passes mark_seen=False and embeds UIDVALIDITY ---")
    acct = EmailAccountConfig(email="ap@gmail.com", password=SecretStr("pw"), connections=1)
    mb = FakeMailBox([_fake_msg(uid="42")], uidvalidity=998877)
    adapter = ImapEmailAdapter(acct, mailbox_factory=lambda _a: mb)

    msgs = adapter.fetch_messages(batch_limit=20)
    assert len(msgs) == 1
    assert mb.fetch_calls and all(c["mark_seen"] is False for c in mb.fetch_calls)
    assert msgs[0].source_id == f"imap:{acct.account_id}:INBOX:998877:42"
    assert msgs[0].uid == "42"
    assert adapter.last_max_uid == 42

    # UIDVALIDITY change produces distinct source_id (no false UID collision)
    mb2 = FakeMailBox([_fake_msg(uid="42")], uidvalidity=998899)
    adapter2 = ImapEmailAdapter(acct, mailbox_factory=lambda _a: mb2)
    msgs2 = adapter2.fetch_messages(batch_limit=20)
    assert msgs2[0].source_id != msgs[0].source_id
    log.info("PASS [2/8]: mark_seen=False strictly enforced & UIDVALIDITY collision-proof source_id verified")


def test_parallel_multi_connection_burst_fetch_and_idle_wakeup():
    """Verify multi-connection UID-slice burst fetching, UID ordering, IDLE wake-up, and health checks.

    Spawns 4 parallel worker connections over 120 fake messages, asserting all messages return in
    ascending UID order with ``mark_seen=False`` on every connection and IDLE/health return True.
    """
    log.info("--- [3/8] Multi-connection parallel UID-slice burst fetch (120 msgs) & IDLE push wake-up ---")
    acct = EmailAccountConfig(email="burst@gmail.com", password=SecretStr("pw"), connections=4, batch_limit=200)
    all_msgs = [_fake_msg(uid=str(i), subject=f"Invoice INV-{i}") for i in range(1, 121)]
    created_boxes: list[FakeMailBox] = []

    def _factory(_a):
        box = FakeMailBox(all_msgs, uidvalidity=555, idle_responses=[b"1 EXISTS"])
        created_boxes.append(box)
        return box

    adapter = ImapEmailAdapter(acct, mailbox_factory=_factory)
    fetched = adapter.fetch_messages(batch_limit=200)
    assert len(fetched) == 120
    assert [int(m.uid) for m in fetched] == list(range(1, 121))
    # 1 discovery connection + 4 parallel burst slice connections = 5 boxes, ALL with mark_seen=False!
    assert len(created_boxes) >= 5
    for b in created_boxes:
        assert all(c["mark_seen"] is False for c in b.fetch_calls)

    assert adapter.wait_for_updates(timeout_seconds=5.0) is True
    assert adapter.health_check() is True

    # Also verify single-session context-manager IdleManager (real imap_tools.IdleManager path)
    entered = {"enter": 0, "exit": 0, "polls": 0}

    class _CtxIdle:
        def __enter__(self):
            entered["enter"] += 1
            return self

        def __exit__(self, *exc):
            entered["exit"] += 1
            return False

        def poll(self, timeout=5.0):
            entered["polls"] += 1
            return [b"2 EXISTS"] if entered["polls"] >= 2 else []

    ctx_box = FakeMailBox([], uidvalidity=555)
    ctx_box.idle = _CtxIdle()
    ctx_adapter = ImapEmailAdapter(acct, mailbox_factory=lambda _a: ctx_box)
    assert ctx_adapter.wait_for_updates(timeout_seconds=5.0) is True
    assert entered == {"enter": 1, "exit": 1, "polls": 2}
    log.info("PASS [3/8]: Parallel 4-connection burst fetched 120 msgs sorted by UID + continuous IDLE push wake-up")


def test_mime_edge_cases_attachment_only_rfc2047_bad_dates_traversal_and_magic_sniffing():
    """Verify MIME normalization handles RFC 2047 senders, sentinel dates, traversal paths, and sniffing.

    Normalizes an attachment-only message with encoded sender headers, a 1900 sentinel date,
    blank/traversal attachment names, and generic octet-stream payloads to verify PDF, PNG, and
    DOCX magic-byte detection alongside direct sanitizer and sniffer helper checks.
    """
    log.info("--- [4/8] MIME normalization: attachment-only, RFC 2047, bad dates, path traversal, magic bytes ---")
    # Attachment-only email (missing subject, body_text, body_html, broken 1900 date)
    raw_msg = _fake_msg(
        uid="7",
        from_="=?ISO-8859-1?Q?M=FCller_GmbH?= <billing@mueller.de>",
        subject=None,
        date=datetime(1900, 1, 1),
        text="   ",
        html="",
        attachments=[
            _fake_att(
                filename="../../etc/passwd/..\\secret\\INVOICE.bin",
                payload=b"%PDF-1.4 real pdf bytes",
                content_type="application/octet-stream",
            ),
            _fake_att(
                filename=None,
                payload=b"\x89PNG\r\n\x1a\nfake-png-bytes",
                content_type="application/octet-stream",
                content_disposition="inline",
                content_id="<logo@mueller.de>",
            ),
            _fake_att(
                filename="doc_no_ext",
                payload=b"PK\x03\x04dummy word/document.xml data",
                content_type="application/octet-stream",
            ),
        ],
        headers={"Message-ID": "<abc@mueller.de>", "Auto-Submitted": "no"},
    )
    norm = normalize_imap_message(raw_msg, account_id="acct1", folder="INBOX", uidvalidity="101")
    assert norm.subject is None
    assert norm.body_text is None and norm.body_html is None
    assert norm.received_at is None  # 1900 sentinel -> None
    assert "Müller" in (norm.sender or "")
    assert len(norm.attachments) == 3
    # Path traversal stripped + magic-byte sniffed to .pdf
    assert norm.attachments[0].filename == "INVOICE.pdf"
    assert norm.attachments[0].mime_type == "application/pdf"
    # Blank filename -> fallback + magic-byte sniffed to .png + inline CID stripped
    assert norm.attachments[1].filename.endswith(".png")
    assert norm.attachments[1].content_disposition == AttachmentDisposition.INLINE
    assert norm.attachments[1].content_id == "logo@mueller.de"
    # DOCX magic bytes sniffed
    assert norm.attachments[2].filename == "doc_no_ext.docx"
    assert "wordprocessingml" in norm.attachments[2].mime_type

    # Direct sanitizer & sniffer checks
    assert sanitize_attachment_filename("C:\\temp\\a\x00b.PDF", fallback_stem="x", mime_type="application/pdf") == "ab.pdf"
    mime, fname = sniff_mime_and_ext(b"%PDF-1.7 body", "application/octet-stream", "unnamed")
    assert mime == "application/pdf" and fname == "unnamed.pdf"
    log.info("PASS [4/8]: All malformed MIME, RFC 2047, sentinel date, traversal & magic-byte cases normalized")


def test_nested_rfc822_forwarded_email_extraction():
    """Verify ``normalize_imap_message`` extracts body text and PDF attachments from nested ``message/rfc822``."""
    log.info("--- [5/8] Nested message/rfc822 forwarded invoice attachment & body extraction ---")
    inner = MIMEMultipart()
    inner["Subject"] = "Original Invoice INV-999"
    inner.attach(MIMEText("Invoice No: INV-999\nTotal: USD 500.00", "plain", "utf-8"))
    pdf_part = MIMEApplication(b"%PDF-1.4 forwarded invoice", _subtype="pdf")
    pdf_part.add_header("Content-Disposition", "attachment", filename="forwarded_inv.pdf")
    inner.attach(pdf_part)

    outer = MIMEMultipart()
    outer.attach(MIMEText("FYI please process attached", "plain", "utf-8"))
    outer.attach(MIMEMessage(inner))

    norm = normalize_imap_message(
        _fake_msg(uid="99", text="FYI please process attached", attachments=[], obj=outer),
        account_id="acct1",
        folder="INBOX",
        uidvalidity="1",
    )
    assert any(a.filename == "forwarded_inv.pdf" and a.mime_type == "application/pdf" for a in norm.attachments)
    assert "INV-999" in (norm.body_text or "")
    log.info("PASS [5/8]: Nested message/rfc822 forwarded attachment and body extracted cleanly")


def test_acknowledge_noop_on_transient_and_marks_seen_or_moves_only_on_terminal():
    """Verify ``acknowledge`` is a no-op on transient states and flags/moves only terminal outcomes.

    Checks that ``TRANSIENT_ERROR`` and ``RETRY_EXHAUSTED`` make zero IMAP calls, whereas
    ``PROCESSED`` and ``DISCARDED`` mark the message Seen and move it to the configured folder.
    """
    log.info("--- [6/8] acknowledge() strict no-op on transient error; flags/moves ONLY on terminal ---")
    acct = EmailAccountConfig(
        email="ap@gmail.com",
        password=SecretStr("pw"),
        mark_seen_on_terminal=True,
        processed_folder="Processed",
        discarded_folder="Discarded",
    )
    mb = FakeMailBox([])
    adapter = ImapEmailAdapter(acct, mailbox_factory=lambda _a: mb)
    em = NormalizedEmail(account_id=acct.account_id or "a", source_id="imap:a:INBOX:1:5", uid="5")

    # Transient & retry_exhausted MUST be strict no-ops
    for status in (EmailProcessingStatus.TRANSIENT_ERROR, EmailProcessingStatus.RETRY_EXHAUSTED):
        adapter.acknowledge(em, EmailIngestionOutcome(source_id=em.source_id, uid="5", status=status))
    assert mb.flag_calls == [] and mb.move_calls == []

    # Processed -> mark \Seen + move to Processed
    adapter.acknowledge(em, EmailIngestionOutcome(source_id=em.source_id, uid="5", status=EmailProcessingStatus.PROCESSED))
    assert len(mb.flag_calls) == 1 and mb.flag_calls[0][0] == ["5"]
    assert mb.move_calls == [(["5"], "Processed")]

    # Discarded -> mark \Seen + move to Discarded
    adapter.acknowledge(em, EmailIngestionOutcome(source_id=em.source_id, uid="5", status=EmailProcessingStatus.DISCARDED))
    assert mb.move_calls[-1] == (["5"], "Discarded")

    # Default behavior (mark_seen_on_invoice=True, mark_seen_on_terminal=False):
    # marks ONLY qualified invoices (PROCESSED/DUPLICATE) as \Seen in INBOX and Spam,
    # while leaving DISCARDED non-invoices and transient errors unread.
    default_inbox = EmailAccountConfig(email="ap@gmail.com", password=SecretStr("pw"), include_spam=True)
    default_spam = default_inbox.build_spam_companion()
    assert default_inbox.mark_seen_on_invoice is True and default_inbox.mark_seen_on_terminal is False
    assert default_spam is not None and default_spam.mark_seen_on_invoice is True
    for acct_cfg in (default_inbox, default_spam):
        mb_def = FakeMailBox([])
        ad_def = ImapEmailAdapter(acct_cfg, mailbox_factory=lambda _a, _mb=mb_def: _mb)
        em_def = NormalizedEmail(account_id=acct_cfg.account_id or "a", source_id=f"imap:a:{acct_cfg.folder}:1:9", uid="9", folder=acct_cfg.folder)
        ad_def.acknowledge(em_def, EmailIngestionOutcome(source_id=em_def.source_id, uid="9", status=EmailProcessingStatus.DISCARDED))
        ad_def.acknowledge(em_def, EmailIngestionOutcome(source_id=em_def.source_id, uid="9", status=EmailProcessingStatus.TRANSIENT_ERROR))
        assert mb_def.flag_calls == []
        ad_def.acknowledge(em_def, EmailIngestionOutcome(source_id=em_def.source_id, uid="9", status=EmailProcessingStatus.PROCESSED))
        assert len(mb_def.flag_calls) == 1 and mb_def.flag_calls[0][0] == ["9"]
        ad_def.acknowledge(em_def, EmailIngestionOutcome(source_id=em_def.source_id, uid="9", status=EmailProcessingStatus.DUPLICATE))
        assert len(mb_def.flag_calls) == 2 and mb_def.flag_calls[1][0] == ["9"]

    # Explicitly disabling both leaves even PROCESSED emails unread
    no_seen_acct = EmailAccountConfig(email="ap@gmail.com", password=SecretStr("pw"), mark_seen_on_invoice=False, mark_seen_on_terminal=False)
    mb_none = FakeMailBox([])
    ImapEmailAdapter(no_seen_acct, mailbox_factory=lambda _a: mb_none).acknowledge(
        em, EmailIngestionOutcome(source_id=em.source_id, uid="5", status=EmailProcessingStatus.PROCESSED)
    )
    assert mb_none.flag_calls == []
    log.info("PASS [6/8]: acknowledge() verified for transient (no-op), invoice-only default \\Seen (Inbox & Spam), and terminal modes")


def test_imap_error_classification_and_log_secret_redaction():
    """Verify IMAP timeouts vs auth failures map to transient/permanent errors and logs redact secrets."""
    log.info("--- [7/8] Transient vs permanent IMAP errors and secret redaction in logs ---")
    acct = EmailAccountConfig(email="ap@gmail.com", password=SecretStr("super-secret-app-pw"), connections=1)

    mb_timeout = FakeMailBox([], fail_on_fetch=TimeoutError("socket read timed out"))
    with pytest.raises(TransientEmailProviderError):
        ImapEmailAdapter(acct, mailbox_factory=lambda _a: mb_timeout).fetch_messages(batch_limit=10)

    mb_auth = FakeMailBox([], fail_on_fetch=RuntimeError("AUTHENTICATIONFAILED Invalid credentials"))
    with pytest.raises(PermanentEmailProviderError) as auth_exc:
        ImapEmailAdapter(acct, mailbox_factory=lambda _a: mb_auth).fetch_messages(batch_limit=10)
    assert "App Password" in str(auth_exc.value)

    # Secret redaction checks
    raw_log = (
        "connecting imaps://ap@gmail.com:TopSecret123@imap.gmail.com "
        "IMAP_PASSWORD=MyAppPassword99 EMAIL_WEBHOOK_SECRET=whsec_abcdef"
    )
    cleaned = sanitize_log_message(raw_log)
    assert "TopSecret123" not in cleaned
    assert "MyAppPassword99" not in cleaned
    assert "whsec_abcdef" not in cleaned
    assert "imaps://ap@gmail.com:***@imap.gmail.com" in cleaned
    log.info("PASS [7/8]: Error classification and credential redaction verified")


def test_webhook_adapter_hmac_verification_and_normalization():
    """Verify webhook HMAC-SHA256 signature validation and JSON payload normalization with filename sniffing."""
    log.info("--- [8/8] Company-domain WebhookEmailAdapter HMAC verification & normalization ---")
    secret = "whsec_test_secret_123"
    payload = {
        "event_id": "evt-9001",
        "message_id": "<wh-9001@vendor.com>",
        "from": "billing@vendor.com",
        "to": "invoices@company.com",
        "subject": "Invoice INV-2026-88 PO-1004",
        "text": "Please find attached invoice.",
        "attachments": [
            {
                "filename": "../evil/inv_88.bin",
                "content_type": "application/octet-stream",
                "content_base64": base64.b64encode(b"%PDF-1.4 webhook invoice").decode("ascii"),
                "disposition": "attachment",
            }
        ],
    }
    raw = json.dumps(payload).encode("utf-8")
    good_sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()

    assert verify_webhook_signature(raw_body=raw, signature_header=good_sig, secret=secret) is True
    assert verify_webhook_signature(raw_body=raw, signature_header="sha256=deadbeef", secret=secret) is False
    assert verify_webhook_signature(raw_body=raw, signature_header=None, secret=secret) is False

    norm = WebhookEmailAdapter.parse_json_payload("sendgrid", payload)
    assert norm.provider == "webhook"
    assert norm.source_id == "webhook:sendgrid:evt-9001"
    assert norm.attachments[0].filename == "inv_88.pdf"
    assert norm.attachments[0].mime_type == "application/pdf"
    log.info("PASS [8/8]: Webhook HMAC verification and NormalizedEmail conversion verified")


def test_spam_folder_resolution_and_opt_in_companion_expansion():
    """Verify IMAP_INCLUDE_SPAM is off by default and spawns provider-resolved spam companions when enabled."""
    log.info("--- [9/9] Opt-in IMAP_INCLUDE_SPAM / IMAP_SPAM_FOLDER resolution & companion expansion ---")
    assert resolve_spam_folder("imap.gmail.com") == "[Gmail]/Spam"
    assert resolve_spam_folder("outlook.office365.com") == "Junk"
    assert resolve_spam_folder("imap.mail.yahoo.com") == "Bulk"
    assert resolve_spam_folder("imap.mail.me.com") == "Junk"
    assert resolve_spam_folder("imap.zoho.in") == "Spam"
    assert resolve_spam_folder("mail.custom-corp.de") == "Spam"
    assert resolve_spam_folder("imap.gmail.com", explicit_spam_folder="[Google Mail]/Spam") == "[Google Mail]/Spam"

    base_kwargs = dict(
        POSTGRES_DB="test", AGENT_DB_USER="a", AGENT_DB_PASSWORD="p", READER_DB_USER="r", READER_DB_PASSWORD="p",
        AWS_REGION_NAME="us-east-1", LLM_REASONING_MODEL="m", LLM_TRANSLATION_MODEL="m",
        LLM_RAG_MODEL="m", LLM_FAST_MODEL="m", EMBEDDING_MODEL="m",
        IMAP_ENABLED=True,
        IMAP_ACCOUNTS_JSON=json.dumps([
            {"email": "ap@gmail.com", "password": "pw1"},
            {"email": "eu@outlook.com", "password": "pw2", "include_spam": False},
            {"email": "already@gmail.com", "password": "pw3", "folder": "[Gmail]/Spam"},
        ]),
    )

    # Default IMAP_INCLUDE_SPAM=False -> zero spam companions
    s_off = Settings(**base_kwargs, IMAP_INCLUDE_SPAM=False)
    accts_off = load_configured_accounts(s_off)
    assert len(accts_off) == 3

    # Opt-in IMAP_INCLUDE_SPAM=True -> adds [Gmail]/Spam only for ap@gmail.com
    # (eu@outlook.com opted out per-account; already@gmail.com already watches [Gmail]/Spam)
    s_on = Settings(**base_kwargs, IMAP_INCLUDE_SPAM=True)
    accts_on = load_configured_accounts(s_on)
    assert len(accts_on) == 4
    pairs = {(a.email, a.folder) for a in accts_on}
    assert ("ap@gmail.com", "INBOX") in pairs
    assert ("ap@gmail.com", "[Gmail]/Spam") in pairs
    assert ("eu@outlook.com", "Junk") not in pairs

    # Explicit IMAP_SPAM_FOLDER override applies cleanly to legacy single-account too
    s_override = Settings(
        POSTGRES_DB="test", AGENT_DB_USER="a", AGENT_DB_PASSWORD="p", READER_DB_USER="r", READER_DB_PASSWORD="p",
        AWS_REGION_NAME="us-east-1", LLM_REASONING_MODEL="m", LLM_TRANSLATION_MODEL="m",
        LLM_RAG_MODEL="m", LLM_FAST_MODEL="m", EMBEDDING_MODEL="m",
        IMAP_ENABLED=True,
        IMAP_USERNAME="single@gmail.com",
        IMAP_PASSWORD=SecretStr("pw-single"),
        IMAP_INCLUDE_SPAM=True,
        IMAP_SPAM_FOLDER="[Google Mail]/Spam",
    )
    accts_ov = load_configured_accounts(s_override)
    assert [(a.email, a.folder) for a in accts_ov] == [
        ("single@gmail.com", "INBOX"),
        ("single@gmail.com", "[Google Mail]/Spam"),
    ]
    assert accts_ov[0].account_id != accts_ov[1].account_id
    # Spam companions disable IDLE (Gmail/Outlook don't push IDLE EXISTS reliably on Spam/Junk)
    # so they poll every poll_interval_seconds (default 10s) instead of waiting for idle_timeout_seconds.
    assert accts_ov[0].idle_enabled is True
    assert accts_ov[1].idle_enabled is False
    log.info("PASS [9/9]: Opt-in spam folder resolution and companion expansion verified")
