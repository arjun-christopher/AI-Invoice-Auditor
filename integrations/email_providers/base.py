"""Provider-agnostic EmailProvider Protocol & exception hierarchy."""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from integrations.email_providers.schemas import EmailIngestionOutcome, NormalizedEmail


class EmailProviderError(RuntimeError):
    """Base error raised by email providers."""


class TransientEmailProviderError(EmailProviderError):
    """Socket timeout, IMAP disconnect, TLS handshake flap, server 4xx/5xx — safe to retry."""


class PermanentEmailProviderError(EmailProviderError):
    """Auth failure (invalid credentials), missing folder, malformed config — do not tight-loop."""


@runtime_checkable
class EmailProvider(Protocol):
    """Structural interface implemented by mailbox adapters (e.g. IMAP) for invoice ingestion."""

    provider_name: str
    account_id: str

    def fetch_messages(
        self,
        *,
        batch_limit: int,
        min_uid: int | None = None,
    ) -> list[NormalizedEmail]:
        """Fetch up to batch_limit candidate messages WITHOUT mutating seen/read state."""
        ...

    def wait_for_updates(self, *, timeout_seconds: float, stop_event: object | None = None) -> bool:
        """Optional push wait (e.g. IMAP IDLE). Returns True if new activity arrived, False on timeout."""
        ...

    def acknowledge(self, email: NormalizedEmail, outcome: EmailIngestionOutcome) -> None:
        """Optionally mark \\Seen or move message ONLY after terminal outcome commits.
        MUST be a strict no-op for TRANSIENT_ERROR / RETRY_EXHAUSTED."""
        ...

    def health_check(self) -> bool:
        """Lightweight connectivity check (NOOP / readonly SELECT) without modifying mailbox state."""
        ...
