"""Multi-account concurrent Email Invoice Monitor (Invoice-Monitor Agent).

Concurrently monitors ANY number of email IDs (Gmail, Outlook, Yahoo, Zoho,
Fastmail, or custom IMAP servers) with:
  * Dedicated per-account worker thread, independent UID watermark, and
    independent error backoff (a failing mailbox never stalls healthy ones).
  * Sub-second latency via IMAP IDLE (RFC 2177) push wake-up + zero-sleep
    burst draining whenever ``fetched >= batch_limit`` (handles 1,000+ emails/sec
    floods on a single mailbox at wire speed).
  * Shared bounded parallel ``EmailIngestionService`` worker pool pushing
    validated invoices + companion ``.meta.json`` atomically to ``INCOMING_DIR``,
    where the existing ``FolderMonitor`` + LangGraph + FastMCP + Google ADK
    pipeline runs completely untouched.
  * Dynamic runtime account registration/removal (``add_account`` / ``remove_account``)
    and inbound webhook ingestion (``ingest_webhook_email``).
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Any, Callable

from config.config import Settings, get_settings
from config.logging_utils import sanitize_log_message
from core_agents.email_ingestion import EmailIngestionService
from integrations import repositories as repo
from integrations.email_providers import (
    EmailAccountConfig,
    EmailIngestionOutcome,
    EmailPollStats,
    EmailProcessingStatus,
    EmailProvider,
    NormalizedEmail,
    PermanentEmailProviderError,
    TransientEmailProviderError,
    build_email_provider,
    load_configured_accounts,
)

log = logging.getLogger("email.monitor")

_TERMINAL_STATUSES = frozenset({
    EmailProcessingStatus.PROCESSED.value,
    EmailProcessingStatus.DUPLICATE.value,
    EmailProcessingStatus.DISCARDED.value,
})

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_MONITOR: EmailMonitor | None = None


def set_active_email_monitor(monitor: EmailMonitor | None) -> None:
    """Store or clear the process-wide active EmailMonitor singleton under a lock."""
    global _ACTIVE_MONITOR
    with _ACTIVE_LOCK:
        _ACTIVE_MONITOR = monitor


def get_active_email_monitor() -> EmailMonitor | None:
    """Return the currently active EmailMonitor instance, or None if not started."""
    with _ACTIVE_LOCK:
        return _ACTIVE_MONITOR


class _AccountWorker:
    """Isolated concurrent monitor loop & metrics for a single email account."""

    def __init__(
        self,
        account: EmailAccountConfig,
        provider: EmailProvider,
        service: EmailIngestionService,
        *,
        on_files_saved: Callable[[], None] | None = None,
    ) -> None:
        """Initialize per-account state, stop event, poll lock, and telemetry counters."""
        self.account = account
        self.account_id = account.account_id or "default"
        self.provider = provider
        self.service = service
        self._on_files_saved = on_files_saved

        self._stop = threading.Event()
        self._poll_lock = threading.Lock()
        self._thread: threading.Thread | None = None

        # Per-account state & telemetry (zero secrets)
        self.last_uid: int | None = None
        self.uidvalidity: str = ""
        self.last_poll_at: float | None = None
        self.last_error: str | None = None
        self.consecutive_errors: int = 0
        self.total_fetched: int = 0
        self.total_processed: int = 0
        self.total_saved_files: int = 0
        self.total_duplicates: int = 0
        self.total_discarded: int = 0
        self.total_transient_errors: int = 0

        set_filter = getattr(self.provider, "set_uid_filter", None)
        if callable(set_filter):
            set_filter(self._filter_unprocessed_uids)

    def _filter_unprocessed_uids(self, uidvalidity: str, uids: list[str]) -> list[str]:
        """Pre-filter candidate IMAP UIDs before MIME body download using LRU + batch Postgres lookup.

        Prevents re-downloading already-handled UNSEEN messages when ``mark_seen_on_terminal=false``,
        avoids starving new invoices behind large unread backlogs, and preserves crash-before-ack
        re-acknowledgment and transient-error retry semantics.
        """
        if not uids:
            return []
        uidv = uidvalidity or "0"
        prefix = f"imap:{self.account_id}:{self.account.folder}:{uidv}:"

        # 1. O(1) in-memory terminal LRU check (zero DB round-trips)
        uncached: list[tuple[str, str]] = []
        for u in uids:
            sid = f"{prefix}{u}"
            if not self.service.is_terminal_cached(sid):
                uncached.append((u, sid))
        if not uncached:
            return []

        # 2. Batched PostgreSQL lookup for uncached source_ids (fail-open if DB is unavailable)
        by_source: dict[str, dict[str, Any]] = {}
        try:
            for start in range(0, len(uncached), 5000):
                chunk_sids = [sid for _, sid in uncached[start:start + 5000]]
                chunk_by_src, _ = repo.get_email_records_batch(chunk_sids, [])
                by_source.update(chunk_by_src)
        except Exception as exc:  # noqa: BLE001 - fail-open so EmailIngestionService handles DB outage
            log.debug("event=email_uid_prefilter_db_skipped account=%s error=%s", self.account_id, exc)
            return [u for u, _ in uncached]

        needs_invoice_ack = bool(
            self.account.mark_seen_on_invoice
            or self.account.mark_seen_on_terminal
            or (self.account.processed_folder or "").strip()
        )
        needs_discard_ack = bool(
            self.account.mark_seen_on_terminal
            or (self.account.discarded_folder or "").strip()
        )
        now = datetime.now(UTC)
        kept: list[str] = []
        for u, sid in uncached:
            rec = by_source.get(sid)
            if rec is None:
                kept.append(u)
                continue
            st = str(rec.get("status") or "")
            if st in _TERMINAL_STATUSES:
                needs_ack = (
                    needs_discard_ack
                    if st == EmailProcessingStatus.DISCARDED.value
                    else needs_invoice_ack
                )
                if needs_ack and not rec.get("acknowledged_at"):
                    kept.append(u)
                else:
                    self.service.cache_terminal_source(sid, rec.get("message_id"))
                continue
            if st == EmailProcessingStatus.RETRY_EXHAUSTED.value:
                continue
            if st == EmailProcessingStatus.TRANSIENT_ERROR.value:
                nra = rec.get("next_retry_at")
                if isinstance(nra, datetime):
                    nra_utc = nra.astimezone(UTC) if nra.tzinfo else nra.replace(tzinfo=UTC)
                    if now < nra_utc:
                        continue
            kept.append(u)
        return kept

    def _load_watermark(self) -> None:
        """Restore the persisted IMAP UID and UIDVALIDITY watermark from Postgres if available."""
        try:
            wm = repo.get_email_watermark(self.account_id, self.account.folder)
            if wm:
                self.uidvalidity = str(wm.get("uidvalidity") or "")
                last_u = int(wm.get("last_uid") or 0)
                if last_u > 0:
                    self.last_uid = last_u
        except Exception as exc:  # noqa: BLE001 - DB might not be initialized in unit tests
            log.debug("event=email_watermark_load_skipped account=%s error=%s", self.account_id, exc)

    def _save_watermark(self, *, fetched: int, processed: int, advance_uid: bool = True) -> None:
        """Advance in-memory UID/UIDVALIDITY tracking and persist cumulative batch counts to Postgres."""
        max_u = getattr(self.provider, "last_max_uid", 0) or 0
        uidv = getattr(self.provider, "last_uidvalidity", "") or self.uidvalidity
        if advance_uid and max_u > 0:
            if uidv and self.uidvalidity and uidv != self.uidvalidity:
                self.last_uid = max_u
            else:
                self.last_uid = max(self.last_uid or 0, max_u)
            self.uidvalidity = uidv
        try:
            repo.upsert_email_watermark(
                account_id=self.account_id,
                folder=self.account.folder,
                uidvalidity=self.uidvalidity,
                last_uid=self.last_uid or 0,
                fetched_delta=fetched,
                processed_delta=processed,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("event=email_watermark_save_skipped account=%s error=%s", self.account_id, exc)

    def start(self) -> None:
        """Load the stored watermark and spawn the daemon monitoring thread if not already running."""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._load_watermark()
        self._thread = threading.Thread(
            target=self._run,
            name=f"email-mon-{self.account_id[:16]}",
            daemon=True,
        )
        self._thread.start()
        log.info(
            "event=email_account_started account=%s host=%s port=%s folder=%s idle=%s batch_limit=%d connections=%d",
            self.account_id,
            self.account.host,
            self.account.port,
            self.account.folder,
            self.account.idle_enabled,
            self.account.batch_limit,
            self.account.connections,
        )

    def stop(self) -> None:
        """Signal the account worker loop to exit and wait up to 10 seconds for the thread to join."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10.0)
        log.info("event=email_account_stopped account=%s", self.account_id)

    def is_alive(self) -> bool:
        """Return True if this account's background monitoring thread is currently running."""
        return bool(self._thread and self._thread.is_alive())

    def poll_once(self, *, batch_limit: int | None = None) -> EmailPollStats:
        """Fetch and ingest one batch for this account (thread-safe against concurrent API polls)."""
        limit = int(batch_limit or self.account.batch_limit)
        with self._poll_lock:
            t0 = time.perf_counter()
            self.last_poll_at = time.time()
            log.info(
                "event=imap_poll_start account=%s folder=%s batch_limit=%d mark_seen=false",
                self.account_id,
                self.account.folder,
                limit,
            )
            try:
                use_min_uid = self.last_uid if self.account.fetch_criteria == "ALL" else None
                messages = self.provider.fetch_messages(batch_limit=limit, min_uid=use_min_uid)
                _, stats = self.service.process_batch(
                    messages,
                    provider=self.provider,
                    account_id=self.account_id,
                )
                self.consecutive_errors = 0
                self.last_error = None
                self.total_fetched += stats.fetched
                self.total_processed += stats.processed
                self.total_saved_files += stats.saved_files
                self.total_duplicates += stats.duplicates
                self.total_discarded += stats.discarded
                self.total_transient_errors += stats.transient_errors
                has_older_backlog = bool(getattr(self.provider, "has_older_backlog", False))
                advance_uid = stats.transient_errors == 0 and not has_older_backlog
                provider_max_uid = int(getattr(self.provider, "last_max_uid", 0) or 0)
                if stats.fetched > 0 or (advance_uid and provider_max_uid > (self.last_uid or 0)):
                    self._save_watermark(
                        fetched=stats.fetched,
                        processed=stats.processed,
                        advance_uid=advance_uid,
                    )
                if stats.saved_files > 0 and self._on_files_saved is not None:
                    try:
                        self._on_files_saved()
                    except Exception:  # noqa: BLE001
                        pass
                stats.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                log.info(
                    "event=imap_poll_complete account=%s folder=%s fetched=%d processed=%d saved_files=%d "
                    "duplicates=%d discarded=%d transient_errors=%d skipped_existing=%d duration_ms=%.1f",
                    self.account_id,
                    self.account.folder,
                    stats.fetched,
                    stats.processed,
                    stats.saved_files,
                    stats.duplicates,
                    stats.discarded,
                    stats.transient_errors,
                    stats.skipped_existing,
                    stats.duration_ms,
                )
                return stats
            except (TransientEmailProviderError, PermanentEmailProviderError) as exc:
                self.consecutive_errors += 1
                self.last_error = sanitize_log_message(str(exc))[:500]
                log.error(
                    "event=imap_connection_error account=%s host=%s port=%s folder=%s error_type=%s error=%s",
                    self.account_id,
                    self.account.host,
                    self.account.port,
                    self.account.folder,
                    type(exc).__name__,
                    self.last_error,
                )
                return EmailPollStats(
                    account_id=self.account_id,
                    transient_errors=1,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
            except Exception as exc:  # noqa: BLE001
                self.consecutive_errors += 1
                self.last_error = sanitize_log_message(f"{type(exc).__name__}: {exc}")[:500]
                log.exception("event=imap_poll_unexpected_error account=%s", self.account_id)
                return EmailPollStats(
                    account_id=self.account_id,
                    transient_errors=1,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )

    def _run(self) -> None:
        """Poll continuously with error backoff, zero-sleep burst draining, and IMAP IDLE waiting."""
        # Brief grace window so FastAPI/Uvicorn finishes startup bind before first poll
        if self._stop.wait(0.5):
            return
        while not self._stop.is_set():
            stats = self.poll_once()
            if self._stop.is_set():
                return
            if self.consecutive_errors > 0:
                # Exponential backoff isolated strictly to this failing account
                backoff = min(self.account.poll_interval_seconds * (2 ** min(self.consecutive_errors - 1, 5)), 300.0)
                self._stop.wait(backoff)
                continue
            # ZERO-SLEEP BURST DRAIN: drain immediately only when a full batch made actual progress
            # (prevents tight busy-loops if all fetched messages were already-seen or transient errors).
            made_progress = (stats.processed + stats.duplicates + stats.discarded) > 0
            if stats.fetched >= self.account.batch_limit and made_progress:
                continue
            # Caught up -> wait via IMAP IDLE (instant sub-second wake-up) or poll interval
            if self.account.idle_enabled:
                self.provider.wait_for_updates(
                    timeout_seconds=self.account.idle_timeout_seconds,
                    stop_event=self._stop,
                )
            else:
                self._stop.wait(self.account.poll_interval_seconds)

    def status_dict(self) -> dict[str, Any]:
        """Return public account configuration, liveness, watermark, and metric counters without secrets."""
        out = self.account.to_public_dict()
        out.update(
            alive=self.is_alive(),
            last_uid=self.last_uid,
            uidvalidity=self.uidvalidity or None,
            last_poll_at=(
                datetime.fromtimestamp(self.last_poll_at, tz=UTC).isoformat()
                if self.last_poll_at is not None
                else None
            ),
            last_error=self.last_error,
            consecutive_errors=self.consecutive_errors,
            metrics={
                "fetched": self.total_fetched,
                "processed": self.total_processed,
                "saved_files": self.total_saved_files,
                "duplicates": self.total_duplicates,
                "discarded": self.total_discarded,
                "transient_errors": self.total_transient_errors,
            },
        )
        return out


class EmailMonitor:
    """Coordinator managing concurrent monitoring of 0..N email accounts + webhook intake."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        service: EmailIngestionService | None = None,
        provider_factory: Callable[[EmailAccountConfig], EmailProvider] | None = None,
        on_files_saved: Callable[[], None] | None = None,
    ) -> None:
        """Initialize the coordinator with settings, ingestion service, and provider factory."""
        self._settings = settings or get_settings()
        self.service = service or EmailIngestionService(settings=self._settings)
        self._provider_factory = provider_factory or build_email_provider
        self._on_files_saved = on_files_saved

        self._lock = threading.RLock()
        self._workers: dict[str, _AccountWorker] = {}
        self._started = False

    def load_from_settings(self) -> int:
        """Register all accounts configured in env / IMAP_ACCOUNTS_JSON / IMAP_ACCOUNTS_FILE."""
        accounts = load_configured_accounts(self._settings)
        added = 0
        for acct in accounts:
            self.add_account(acct, start_worker=self._started)
            added += 1
        return added

    def add_account(
        self,
        account: EmailAccountConfig,
        *,
        provider: EmailProvider | None = None,
        start_worker: bool | None = None,
    ) -> dict[str, Any]:
        """Bring ANY email ID into active monitoring (safe to call at startup or runtime)."""
        aid = account.account_id or "default"
        prov = provider or self._provider_factory(account)
        with self._lock:
            old = self._workers.pop(aid, None)
            if old is not None:
                old.stop()
            worker = _AccountWorker(
                account,
                prov,
                self.service,
                on_files_saved=self._on_files_saved,
            )
            self._workers[aid] = worker
            should_start = self._started if start_worker is None else bool(start_worker)
            if should_start and account.enabled:
                worker.start()
            return worker.status_dict()

    def remove_account(self, account_id: str) -> bool:
        """Unregister and stop an account worker by ID, returning False if not found."""
        with self._lock:
            worker = self._workers.pop(account_id, None)
        if worker is None:
            return False
        worker.stop()
        return True

    def start(self) -> None:
        """Ensure output_dir exists, start all enabled account workers, and register as active monitor."""
        self._settings.email_output_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._started = True
            if not self._workers:
                self.load_from_settings()
            for worker in self._workers.values():
                if worker.account.enabled:
                    worker.start()
        set_active_email_monitor(self)
        log.info(
            "event=email_monitor_started accounts=%d output_dir=%s max_workers=%d",
            len(self._workers),
            self._settings.email_output_dir,
            self._settings.EMAIL_MAX_WORKERS,
        )

    def stop(self) -> None:
        """Stop all account workers, shut down the ingestion thread pool, and clear active monitor."""
        with self._lock:
            self._started = False
            workers = list(self._workers.values())
        for worker in workers:
            worker.stop()
        self.service.close()
        if get_active_email_monitor() is self:
            set_active_email_monitor(None)
        log.info("event=email_monitor_stopped accounts=%d", len(workers))

    def is_alive(self) -> bool:
        """Return True if started and either ready with zero accounts or at least one worker is alive."""
        with self._lock:
            if not self._started:
                return False
            if not self._workers:
                return True  # started and ready for runtime account registration / webhooks
            return any(w.is_alive() for w in self._workers.values())

    def account_count(self) -> int:
        """Return the number of currently registered email accounts."""
        with self._lock:
            return len(self._workers)

    def list_accounts(self) -> list[dict[str, Any]]:
        """Return public status dictionaries for all registered email account workers."""
        with self._lock:
            return [w.status_dict() for w in self._workers.values()]

    def poll_once(
        self,
        *,
        account_id: str | None = None,
        batch_limit: int | None = None,
    ) -> EmailPollStats:
        """Poll one specific account OR all registered accounts concurrently."""
        t0 = time.perf_counter()
        with self._lock:
            if account_id:
                worker = self._workers.get(account_id)
                if worker is None:
                    raise KeyError(f"email account {account_id!r} not found")
                return worker.poll_once(batch_limit=batch_limit)
            workers = list(self._workers.values())

        agg = EmailPollStats(account_id="all")
        if not workers:
            return agg
        if len(workers) == 1:
            return workers[0].poll_once(batch_limit=batch_limit)

        # Poll all accounts concurrently in parallel!
        with ThreadPoolExecutor(max_workers=min(len(workers), 16), thread_name_prefix="email-poll-all") as pool:
            futs = [pool.submit(w.poll_once, batch_limit=batch_limit) for w in workers]
            for fut in as_completed(futs):
                st = fut.result()
                agg.fetched += st.fetched
                agg.processed += st.processed
                agg.saved_files += st.saved_files
                agg.duplicates += st.duplicates
                agg.discarded += st.discarded
                agg.transient_errors += st.transient_errors
                agg.skipped_existing += st.skipped_existing

        agg.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return agg

    def ingest_webhook_email(self, email: NormalizedEmail) -> EmailIngestionOutcome:
        """Process a webhook-delivered ``NormalizedEmail`` through the exact same core service."""
        outcome, _ = self.service.process_email(email, provider=None)
        if outcome.saved_artifacts and self._on_files_saved is not None:
            try:
                self._on_files_saved()
            except Exception:  # noqa: BLE001
                pass
        return outcome
