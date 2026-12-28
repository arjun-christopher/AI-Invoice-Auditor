"""Provider-agnostic internal email contracts & multi-account configuration schemas.

All core email ingestion logic (core_agents/email_ingestion.py, email_qualifier.py,
email_pdf.py, email_monitor.py) operates STRICTLY on these immutable Pydantic v2
models. Zero provider SDK objects (e.g. imap_tools) ever cross this boundary.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

# Well-known consumer and hosted mail providers -> (imap_host, port, use_ssl, starttls)
KNOWN_IMAP_PROVIDERS: dict[str, tuple[str, int, bool, bool]] = {
    "gmail.com": ("imap.gmail.com", 993, True, False),
    "googlemail.com": ("imap.gmail.com", 993, True, False),
    "outlook.com": ("outlook.office365.com", 993, True, False),
    "hotmail.com": ("outlook.office365.com", 993, True, False),
    "live.com": ("outlook.office365.com", 993, True, False),
    "msn.com": ("outlook.office365.com", 993, True, False),
    "office365.com": ("outlook.office365.com", 993, True, False),
    "yahoo.com": ("imap.mail.yahoo.com", 993, True, False),
    "ymail.com": ("imap.mail.yahoo.com", 993, True, False),
    "rocketmail.com": ("imap.mail.yahoo.com", 993, True, False),
    "zoho.com": ("imap.zoho.com", 993, True, False),
    "zohomail.com": ("imap.zoho.com", 993, True, False),
    "zoho.in": ("imap.zoho.in", 993, True, False),
    "zoho.eu": ("imap.zoho.eu", 993, True, False),
    "icloud.com": ("imap.mail.me.com", 993, True, False),
    "me.com": ("imap.mail.me.com", 993, True, False),
    "mac.com": ("imap.mail.me.com", 993, True, False),
    "fastmail.com": ("imap.fastmail.com", 993, True, False),
    "fastmail.fm": ("imap.fastmail.com", 993, True, False),
    "aol.com": ("imap.aol.com", 993, True, False),
    "gmx.com": ("imap.gmx.net", 993, True, False),
    "gmx.de": ("imap.gmx.net", 993, True, False),
    "gmx.net": ("imap.gmx.net", 993, True, False),
    "web.de": ("imap.web.de", 993, True, False),
    "mail.com": ("imap.mail.com", 993, True, False),
    "yandex.com": ("imap.yandex.com", 993, True, False),
    "yandex.ru": ("imap.yandex.ru", 993, True, False),
    "proton.me": ("127.0.0.1", 1143, False, True),
    "protonmail.com": ("127.0.0.1", 1143, False, True),
    "rediffmail.com": ("imap.rediffmail.com", 993, True, False),
}

# Well-known IMAP hosts -> default Spam/Junk folder name (overridable via IMAP_SPAM_FOLDER
# or auto-discovered via RFC 6154 \Junk special-use flag on login if localized, e.g. [Google Mail]/Spam).
KNOWN_SPAM_FOLDERS: dict[str, str] = {
    "imap.gmail.com": "[Gmail]/Spam",
    "outlook.office365.com": "Junk",
    "imap.mail.yahoo.com": "Bulk",
    "imap.mail.me.com": "Junk",
    "imap.zoho.com": "Spam",
    "imap.zoho.in": "Spam",
    "imap.zoho.eu": "Spam",
    "imap.fastmail.com": "Spam",
    "imap.aol.com": "Spam",
    "imap.gmx.net": "Spam",
    "imap.web.de": "Spam",
    "imap.mail.com": "Spam",
    "imap.yandex.com": "Spam",
    "imap.yandex.ru": "Spam",
    "imap.rediffmail.com": "Spam",
    "127.0.0.1": "Spam",
}

_SAFE_ACCOUNT_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def resolve_spam_folder(
    host: str | None,
    *,
    explicit_spam_folder: str | None = None,
) -> str:
    """Resolve the IMAP Spam/Junk folder name for ``host`` (or return ``explicit_spam_folder``)."""
    override = (explicit_spam_folder or "").strip()
    if override:
        return override
    h = (host or "").strip().lower()
    if h in KNOWN_SPAM_FOLDERS:
        return KNOWN_SPAM_FOLDERS[h]
    if "gmail" in h or "googlemail" in h:
        return "[Gmail]/Spam"
    if "office365" in h or "outlook" in h:
        return "Junk"
    if "yahoo" in h:
        return "Bulk"
    if "mail.me.com" in h or "icloud" in h:
        return "Junk"
    return "Spam"


def resolve_imap_server(
    email_or_username: str,
    *,
    explicit_host: str | None = None,
    explicit_port: int | None = None,
    use_ssl: bool | None = None,
    starttls: bool | None = None,
) -> tuple[str, int, bool, bool]:
    """Resolve ``(host, port, use_ssl, starttls)`` for ANY email address.

    * If ``explicit_host`` is given, uses it directly (supports any custom or self-hosted IMAP server).
    * Otherwise looks up the domain in ``KNOWN_IMAP_PROVIDERS``.
    * For unknown custom domains (e.g. ``billing@acme.co``) without explicit host,
      defaults to ``imap.<domain>:993`` (TLS) so any standard domain can be plugged in.
    """
    host = (explicit_host or "").strip()
    if host:
        eff_ssl = True if use_ssl is None else bool(use_ssl)
        eff_starttls = False if starttls is None else bool(starttls)
        default_port = 993 if eff_ssl else 143
        eff_port = int(explicit_port) if explicit_port else default_port
        return host, eff_port, eff_ssl, eff_starttls

    addr = (email_or_username or "").strip().lower()
    if "@" not in addr:
        raise ValueError(
            "IMAP host is required when username is not an email address (user@domain)"
        )
    domain = addr.rsplit("@", 1)[1].strip()
    if not domain or "." not in domain:
        raise ValueError(f"invalid email domain in {email_or_username!r}")

    if domain in KNOWN_IMAP_PROVIDERS:
        k_host, k_port, k_ssl, k_starttls = KNOWN_IMAP_PROVIDERS[domain]
        return (
            k_host,
            int(explicit_port) if explicit_port else k_port,
            k_ssl if use_ssl is None else bool(use_ssl),
            k_starttls if starttls is None else bool(starttls),
        )

    # Standard RFC convention fallback for any custom company domain
    eff_ssl = True if use_ssl is None else bool(use_ssl)
    eff_starttls = False if starttls is None else bool(starttls)
    eff_port = int(explicit_port) if explicit_port else (993 if eff_ssl else 143)
    return f"imap.{domain}", eff_port, eff_ssl, eff_starttls


def derive_account_id(email_or_username: str, host: str, folder: str = "INBOX") -> str:
    """Deterministic, collision-proof, log-safe account identifier."""
    raw = f"{email_or_username.strip().lower()}|{host.strip().lower()}|{folder.strip()}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    local = email_or_username.strip().lower().split("@")[0]
    slug = _SAFE_ACCOUNT_ID_RE.sub("-", local).strip("-")[:24] or "acct"
    return f"{slug}-{digest}"


class EmailProviderType(StrEnum):
    """Supported ingestion transport types for normalized emails."""

    IMAP = "imap"
    WEBHOOK = "webhook"


class AttachmentDisposition(StrEnum):
    """Normalized MIME Content-Disposition values for email attachments."""

    ATTACHMENT = "attachment"
    INLINE = "inline"
    UNKNOWN = "unknown"


class EmailProcessingStatus(StrEnum):
    """Terminal or retryable outcome status recorded for an ingested email."""

    PROCESSED = "processed"              # >= 1 validated invoice pushed to target output dir
    DUPLICATE = "duplicate"              # Valid invoice(s), all matched existing active BLAKE3 checksums
    DISCARDED = "discarded"              # Confirmed non-invoice or missing required details
    TRANSIENT_ERROR = "transient_error"  # Retryable failure (network, Bedrock, DB, disk)
    RETRY_EXHAUSTED = "retry_exhausted"  # Transient failures exceeded max retries


class EmailAccountConfig(BaseModel):
    """Configuration for a single monitored mailbox (any provider or custom IMAP server)."""
    model_config = ConfigDict(extra="ignore")

    account_id: str | None = None
    email: str = Field(min_length=1, max_length=320)
    username: str | None = None                           # defaults to `email` when omitted
    password: SecretStr = Field(repr=False)               # NEVER logged or serialized publicly
    host: str | None = None                               # auto-resolved from email domain if omitted
    port: int | None = Field(default=None, ge=1, le=65535)
    use_ssl: bool | None = None
    starttls: bool | None = None
    allow_insecure: bool = False
    folder: str = Field(default="INBOX", min_length=1, max_length=128)
    include_spam: bool = False
    spam_folder: str = Field(default="", max_length=128)
    poll_interval_seconds: float = Field(default=10.0, gt=0)
    idle_enabled: bool = True
    idle_timeout_seconds: float = Field(default=240.0, ge=5.0, le=1500.0)
    batch_limit: int = Field(default=100, ge=1, le=2000)
    timeout_seconds: float = Field(default=30.0, gt=0)
    connections: int = Field(default=4, ge=1, le=16)      # parallel burst-fetch connections
    fetch_criteria: Literal["UNSEEN", "ALL"] = "UNSEEN"
    mark_seen_on_invoice: bool = True
    mark_seen_on_terminal: bool = False
    processed_folder: str = ""
    discarded_folder: str = ""
    enabled: bool = True

    @model_validator(mode="after")
    def _resolve_defaults(self) -> "EmailAccountConfig":
        """Normalize credentials, resolve IMAP host/TLS defaults, and derive a safe account_id."""
        self.email = self.email.strip()
        self.username = (self.username or self.email).strip()
        if not self.password.get_secret_value().strip():
            raise ValueError(f"password is required for email account {self.email!r}")
        host, port, ssl_flag, starttls_flag = resolve_imap_server(
            self.email,
            explicit_host=self.host,
            explicit_port=self.port,
            use_ssl=self.use_ssl,
            starttls=self.starttls,
        )
        if ssl_flag and starttls_flag:
            raise ValueError("use_ssl and starttls cannot both be true")
        self.host = host
        self.port = port
        self.use_ssl = ssl_flag
        self.starttls = starttls_flag
        if not self.account_id:
            self.account_id = derive_account_id(self.username, host, self.folder)
        else:
            self.account_id = _SAFE_ACCOUNT_ID_RE.sub("-", self.account_id.strip())[:64]
        return self

    def build_spam_companion(self) -> "EmailAccountConfig | None":
        """Build a companion account config targeting the Spam/Junk folder when ``include_spam=True``.

        Returns ``None`` when ``include_spam`` is disabled or this config already monitors the
        resolved spam folder.
        """
        if not self.include_spam:
            return None
        target_spam = resolve_spam_folder(self.host, explicit_spam_folder=self.spam_folder)
        if self.folder.strip().lower() == target_spam.strip().lower():
            return None
        derived_self = derive_account_id(str(self.username), str(self.host), self.folder)
        companion_id = None if self.account_id == derived_self else f"{(self.account_id or 'acct')[:59]}-spam"
        return EmailAccountConfig(
            account_id=companion_id,
            email=self.email,
            username=self.username,
            password=self.password,
            host=self.host,
            port=self.port,
            use_ssl=self.use_ssl,
            starttls=self.starttls,
            allow_insecure=self.allow_insecure,
            folder=target_spam,
            include_spam=False,
            spam_folder="",
            poll_interval_seconds=self.poll_interval_seconds,
            # Mail providers (notably Gmail [Gmail]/Spam) do not reliably push IMAP IDLE EXISTS
            # notifications on Spam/Junk folders; poll on poll_interval_seconds (default 10s)
            # instead of waiting up to idle_timeout_seconds (240s) for a timeout.
            idle_enabled=False,
            idle_timeout_seconds=self.idle_timeout_seconds,
            batch_limit=self.batch_limit,
            timeout_seconds=self.timeout_seconds,
            connections=self.connections,
            fetch_criteria=self.fetch_criteria,
            mark_seen_on_invoice=self.mark_seen_on_invoice,
            mark_seen_on_terminal=self.mark_seen_on_terminal,
            processed_folder=self.processed_folder,
            discarded_folder=self.discarded_folder,
            enabled=self.enabled,
        )

    def to_public_dict(self) -> dict[str, Any]:
        """Safe non-secret view for REST API, MCP tools, and logs."""
        return {
            "account_id": self.account_id,
            "email": self.email,
            "host": self.host,
            "port": self.port,
            "use_ssl": self.use_ssl,
            "starttls": self.starttls,
            "folder": self.folder,
            "include_spam": self.include_spam,
            "poll_interval_seconds": self.poll_interval_seconds,
            "idle_enabled": self.idle_enabled,
            "batch_limit": self.batch_limit,
            "connections": self.connections,
            "fetch_criteria": self.fetch_criteria,
            "mark_seen_on_invoice": self.mark_seen_on_invoice,
            "mark_seen_on_terminal": self.mark_seen_on_terminal,
            "enabled": self.enabled,
        }


class NormalizedAttachment(BaseModel):
    """Provider-agnostic binary attachment payload."""
    model_config = ConfigDict(frozen=True)

    filename: str                                     # Sanitized basename (never path-traversal)
    original_filename: str | None = None              # Raw decoded header filename for audit
    mime_type: str                                    # Lowercased MIME (sniffed when octet-stream)
    content: bytes = Field(repr=False)                # Raw attachment bytes (excluded from repr/logs)
    size_bytes: int = Field(ge=0)
    content_disposition: AttachmentDisposition = AttachmentDisposition.UNKNOWN
    content_id: str | None = None                     # Stripped Content-ID (detects inline logos)


class NormalizedEmail(BaseModel):
    """Standard internal email contract produced by IMAP, Webhook, or API adapters."""
    model_config = ConfigDict(frozen=True)

    provider: EmailProviderType = EmailProviderType.IMAP
    account_id: str = "default"                       # Monitored mailbox identifier
    source_id: str                                    # Globally unique provider key
    message_id: str | None = None                     # Normalized RFC 5322 Message-ID or None
    uid: str | None = None                            # IMAP UID string (or None for webhooks)
    folder: str | None = None                         # Mailbox folder or webhook route name
    sender: str | None = None                         # Extracted sender address or None
    recipients: tuple[str, ...] = ()                  # Optional To/Delivered-To addresses
    subject: str | None = None                        # Decoded subject string or None
    received_at: datetime | None = None               # Timezone-aware UTC datetime or None
    body_text: str | None = None                      # Decoded text/plain body or None
    body_html: str | None = None                      # Decoded text/html body or None
    attachments: tuple[NormalizedAttachment, ...] = ()
    headers: dict[str, str] = Field(default_factory=dict)


class SavedArtifact(BaseModel):
    """Metadata for an invoice file saved to disk from an attachment or rendered email body."""

    origin: Literal["attachment", "email_body"]
    source_filename: str
    saved_path: str
    metadata_path: str | None = None
    checksum: str                                     # 64-char BLAKE3 hex
    invoice_no: str | None = None
    vendor_name: str | None = None
    total_amount: str | None = None


class EmailIngestionOutcome(BaseModel):
    """Result returned after qualifying and persisting a single NormalizedEmail."""

    account_id: str = "default"
    source_id: str
    message_id: str | None = None
    uid: str | None = None
    status: EmailProcessingStatus
    saved_artifacts: list[SavedArtifact] = Field(default_factory=list)
    duplicate_checksums: list[str] = Field(default_factory=list)
    discard_reason: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class EmailPollStats(BaseModel):
    """Aggregate counters and elapsed time for one mailbox polling cycle."""

    account_id: str = "all"
    fetched: int = 0
    processed: int = 0
    saved_files: int = 0
    duplicates: int = 0
    discarded: int = 0
    transient_errors: int = 0
    skipped_existing: int = 0
    duration_ms: float = 0.0
