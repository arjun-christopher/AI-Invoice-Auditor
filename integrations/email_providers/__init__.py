"""Provider-isolated email ingestion connectors.

Factory helpers load ANY number of configured email accounts (legacy single-account
IMAP_* env vars, IMAP_ACCOUNTS_JSON array, or IMAP_ACCOUNTS_FILE) and build
provider instances without leaking SDK types into core modules.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from config.config import Settings
from integrations.email_providers.base import (
    EmailProvider,
    EmailProviderError,
    PermanentEmailProviderError,
    TransientEmailProviderError,
)
from integrations.email_providers.schemas import (
    AttachmentDisposition,
    EmailAccountConfig,
    EmailIngestionOutcome,
    EmailPollStats,
    EmailProcessingStatus,
    EmailProviderType,
    KNOWN_IMAP_PROVIDERS,
    KNOWN_SPAM_FOLDERS,
    NormalizedAttachment,
    NormalizedEmail,
    SavedArtifact,
    derive_account_id,
    resolve_imap_server,
    resolve_spam_folder,
)

log = logging.getLogger("email.providers")


def _parse_accounts_blob(raw_text: str, settings: Settings) -> list[EmailAccountConfig]:
    """Parse a JSON array or {'accounts': [...]} payload into validated EmailAccountConfig objects."""
    data = json.loads(raw_text)
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        items = data["accounts"]
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError("IMAP_ACCOUNTS_JSON / IMAP_ACCOUNTS_FILE must be a JSON list or {'accounts': [...]}")

    accounts: list[EmailAccountConfig] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        merged: dict[str, Any] = {
            "folder": settings.IMAP_FOLDER,
            "include_spam": settings.IMAP_INCLUDE_SPAM,
            "spam_folder": settings.IMAP_SPAM_FOLDER,
            "poll_interval_seconds": settings.IMAP_POLL_INTERVAL_SECONDS,
            "idle_enabled": settings.IMAP_IDLE_ENABLED,
            "idle_timeout_seconds": settings.IMAP_IDLE_TIMEOUT_SECONDS,
            "batch_limit": settings.IMAP_BATCH_LIMIT,
            "timeout_seconds": settings.IMAP_TIMEOUT_SECONDS,
            "connections": settings.IMAP_CONNECTIONS_PER_ACCOUNT,
            "fetch_criteria": settings.IMAP_FETCH_CRITERIA,
            "mark_seen_on_invoice": settings.IMAP_MARK_SEEN_ON_INVOICE,
            "mark_seen_on_terminal": settings.IMAP_MARK_SEEN_ON_TERMINAL,
            "processed_folder": settings.IMAP_PROCESSED_FOLDER,
            "discarded_folder": settings.IMAP_DISCARDED_FOLDER,
            "allow_insecure": settings.IMAP_ALLOW_INSECURE,
        }
        merged.update(item)
        # Support "username" alias if "email" omitted
        if not merged.get("email") and merged.get("username"):
            merged["email"] = merged["username"]
        acct = EmailAccountConfig.model_validate(merged)
        if acct.enabled:
            accounts.append(acct)
    return accounts


def load_configured_accounts(settings: Settings) -> list[EmailAccountConfig]:
    """Load all enabled email accounts from settings (multi-account JSON/file + legacy single-account).

    When ``IMAP_INCLUDE_SPAM=true`` (or per-account ``include_spam=true``), also appends an
    isolated companion account config targeting the provider's Spam/Junk folder.
    """
    accounts: list[EmailAccountConfig] = []
    seen_ids: set[str] = set()

    def _register(acct: EmailAccountConfig) -> None:
        if acct.account_id and acct.account_id not in seen_ids:
            seen_ids.add(acct.account_id)
            accounts.append(acct)
        companion = acct.build_spam_companion()
        if companion is not None and companion.account_id and companion.account_id not in seen_ids:
            seen_ids.add(companion.account_id)
            accounts.append(companion)

    if (settings.IMAP_ACCOUNTS_JSON or "").strip():
        for acct in _parse_accounts_blob(settings.IMAP_ACCOUNTS_JSON, settings):
            _register(acct)

    if settings.IMAP_ACCOUNTS_FILE is not None:
        p = Path(settings.IMAP_ACCOUNTS_FILE)
        if p.is_file():
            for acct in _parse_accounts_blob(p.read_text(encoding="utf-8"), settings):
                _register(acct)

    if (settings.IMAP_USERNAME or "").strip() and settings.IMAP_PASSWORD is not None:
        pw = settings.IMAP_PASSWORD.get_secret_value().strip()
        if pw:
            legacy = EmailAccountConfig(
                email=settings.IMAP_USERNAME.strip(),
                username=settings.IMAP_USERNAME.strip(),
                password=settings.IMAP_PASSWORD,
                host=(settings.IMAP_HOST or "").strip() or None,
                port=settings.IMAP_PORT,
                use_ssl=settings.IMAP_USE_SSL,
                starttls=settings.IMAP_STARTTLS,
                allow_insecure=settings.IMAP_ALLOW_INSECURE,
                folder=settings.IMAP_FOLDER,
                include_spam=settings.IMAP_INCLUDE_SPAM,
                spam_folder=settings.IMAP_SPAM_FOLDER,
                poll_interval_seconds=settings.IMAP_POLL_INTERVAL_SECONDS,
                idle_enabled=settings.IMAP_IDLE_ENABLED,
                idle_timeout_seconds=settings.IMAP_IDLE_TIMEOUT_SECONDS,
                batch_limit=settings.IMAP_BATCH_LIMIT,
                timeout_seconds=settings.IMAP_TIMEOUT_SECONDS,
                connections=settings.IMAP_CONNECTIONS_PER_ACCOUNT,
                fetch_criteria=settings.IMAP_FETCH_CRITERIA.upper(),  # type: ignore[arg-type]
                mark_seen_on_invoice=settings.IMAP_MARK_SEEN_ON_INVOICE,
                mark_seen_on_terminal=settings.IMAP_MARK_SEEN_ON_TERMINAL,
                processed_folder=settings.IMAP_PROCESSED_FOLDER,
                discarded_folder=settings.IMAP_DISCARDED_FOLDER,
            )
            _register(legacy)

    return accounts


def build_email_provider(account: EmailAccountConfig) -> EmailProvider:
    """Instantiate the isolated IMAP adapter for a single EmailAccountConfig."""
    from integrations.email_providers.imap_adapter import ImapEmailAdapter
    return ImapEmailAdapter(account)


__all__ = [
    "AttachmentDisposition",
    "EmailAccountConfig",
    "EmailIngestionOutcome",
    "EmailPollStats",
    "EmailProcessingStatus",
    "EmailProvider",
    "EmailProviderError",
    "EmailProviderType",
    "KNOWN_IMAP_PROVIDERS",
    "KNOWN_SPAM_FOLDERS",
    "NormalizedAttachment",
    "NormalizedEmail",
    "PermanentEmailProviderError",
    "SavedArtifact",
    "TransientEmailProviderError",
    "build_email_provider",
    "derive_account_id",
    "load_configured_accounts",
    "resolve_imap_server",
    "resolve_spam_folder",
]
