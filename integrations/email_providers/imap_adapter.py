"""Provider-isolated IMAP adapter powered by ``imap-tools``.

THIS IS THE ONLY MODULE IN THE REPOSITORY THAT IMPORTS ``imap_tools``.
All downstream modules consume strictly ``NormalizedEmail`` and
``NormalizedAttachment``.

Key guarantees:
  * TLS-enforced by default (IMAPS 993 or STARTTLS 143; plaintext requires
    explicit ``allow_insecure=True`` for local dev/GreenMail).
  * ALWAYS fetches with ``mark_seen=False`` so crashes or transient failures
    never lose an unread invoice.
  * High-throughput burst support: lightweight UID discovery + parallel
    multi-connection UID-slice fetching (``connections`` up to 16) +
    incremental ``UID > last_uid`` watermark + IMAP IDLE (RFC 2177) push wait.
  * Safe MIME/RFC-2047 decoding, sentinel-date coercion, path-traversal
    filename sanitization, magic-byte sniffing, and nested ``message/rfc822``
    forwarded-email extraction.
"""
from __future__ import annotations

import email as stdlib_email
import logging
import math
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from email.header import decode_header
from email.message import Message as StdlibMessage
from typing import Any, Callable

from config.config import get_settings
from config.logging_utils import sanitize_log_message
from integrations.email_providers.base import (
    PermanentEmailProviderError,
    TransientEmailProviderError,
)
from integrations.email_providers.schemas import (
    AttachmentDisposition,
    EmailAccountConfig,
    EmailIngestionOutcome,
    EmailProcessingStatus,
    EmailProviderType,
    NormalizedAttachment,
    NormalizedEmail,
)
from integrations.email_providers.webhook_adapter import (
    sanitize_attachment_filename,
    sniff_mime_and_ext,
)

log = logging.getLogger("email.imap")

_SAFE_HEADER_KEYS = frozenset({
    "auto-submitted",
    "x-autoreply",
    "x-auto-response-suppress",
    "precedence",
    "content-type",
    "in-reply-to",
    "references",
})

_TERMINAL_STATUSES = frozenset({
    EmailProcessingStatus.PROCESSED,
    EmailProcessingStatus.DUPLICATE,
    EmailProcessingStatus.DISCARDED,
})


def _import_imap_tools():
    """Lazy import so unit tests or non-IMAP deployments can import schemas cleanly."""
    try:
        import imap_tools
        return imap_tools
    except ImportError as exc:
        raise PermanentEmailProviderError(
            "imap-tools is not installed; add imap-tools to core_agents/requirements.txt"
        ) from exc


def decode_mime_header_safe(raw: Any) -> str | None:
    """Decode RFC 2047 headers safely with UTF-8 / latin-1 fallback (never raises)."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        parts = decode_header(text)
    except Exception:  # noqa: BLE001
        return text
    decoded: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            cs = (charset or "utf-8").strip().lower()
            try:
                decoded.append(chunk.decode(cs, errors="replace"))
            except LookupError:
                decoded.append(chunk.decode("utf-8", errors="replace"))
        else:
            decoded.append(str(chunk))
    result = "".join(decoded).strip()
    return result or None


def normalize_message_id(raw: Any) -> str | None:
    """Decode and trim an RFC 5322 Message-ID header value, returning None when empty."""
    val = decode_mime_header_safe(raw)
    if not val:
        return None
    val = val.strip()
    if val.startswith("<") and val.endswith(">"):
        return val
    return val


def normalize_imap_date(raw_date: Any) -> datetime | None:
    """Coerce imap-tools date to UTC-aware datetime; convert broken 1900-01-01 sentinel to None."""
    if not isinstance(raw_date, datetime):
        return None
    if raw_date.year <= 1900:
        return None
    if raw_date.tzinfo is None:
        return raw_date.replace(tzinfo=UTC)
    return raw_date.astimezone(UTC)


def _decode_bytes_safe(data: bytes, charset: str | None) -> str:
    """Decode raw MIME body bytes using the declared charset with UTF-8 and latin-1 fallbacks."""
    cs = (charset or "utf-8").strip().lower()
    try:
        return data.decode(cs, errors="replace")
    except LookupError:
        try:
            return data.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return data.decode("latin-1", errors="replace")


def _extract_nested_rfc822(
    raw_obj: Any,
    *,
    uid: str,
    start_idx: int,
) -> tuple[list[NormalizedAttachment], list[str], list[str]]:
    """Inspect nested ``message/rfc822`` parts (forwarded emails) safely."""
    extra_atts: list[NormalizedAttachment] = []
    extra_texts: list[str] = []
    extra_htmls: list[str] = []
    if not isinstance(raw_obj, StdlibMessage):
        return extra_atts, extra_texts, extra_htmls

    idx = start_idx
    try:
        for part in raw_obj.walk():
            if part.get_content_type() != "message/rfc822":
                continue
            payload = part.get_payload()
            nested_msgs: list[StdlibMessage] = []
            if isinstance(payload, list):
                nested_msgs = [p for p in payload if isinstance(p, StdlibMessage)]
            elif isinstance(payload, bytes):
                nested_msgs = [stdlib_email.message_from_bytes(payload)]
            elif isinstance(payload, StdlibMessage):
                nested_msgs = [payload]

            # Walk each forwarded message to harvest binary attachments and text/HTML bodies
            for nested in nested_msgs:
                for sub in nested.walk():
                    if sub.is_multipart():
                        continue
                    ctype = (sub.get_content_type() or "application/octet-stream").lower()
                    disp = (sub.get_content_disposition() or "").lower()
                    raw_fn = decode_mime_header_safe(sub.get_filename())
                    raw_bytes = sub.get_payload(decode=True)
                    if not raw_bytes:
                        continue
                    if raw_fn or disp in ("attachment", "inline") and not ctype.startswith("text/"):
                        idx += 1
                        safe_name = sanitize_attachment_filename(
                            raw_fn,
                            fallback_stem=f"email_{uid}_fwd_{idx:02d}",
                            mime_type=ctype,
                        )
                        sniffed_mime, safe_name = sniff_mime_and_ext(raw_bytes, ctype, safe_name)
                        att_disp = (
                            AttachmentDisposition.INLINE
                            if disp == "inline"
                            else AttachmentDisposition.ATTACHMENT
                            if disp == "attachment"
                            else AttachmentDisposition.UNKNOWN
                        )
                        cid = (sub.get("Content-ID") or "").strip("<> ") or None
                        extra_atts.append(
                            NormalizedAttachment(
                                filename=safe_name,
                                original_filename=raw_fn,
                                mime_type=sniffed_mime,
                                content=raw_bytes,
                                size_bytes=len(raw_bytes),
                                content_disposition=att_disp,
                                content_id=cid,
                            )
                        )
                    elif ctype == "text/plain":
                        txt = _decode_bytes_safe(raw_bytes, sub.get_content_charset()).strip()
                        if txt:
                            extra_texts.append(txt)
                    elif ctype == "text/html":
                        html = _decode_bytes_safe(raw_bytes, sub.get_content_charset()).strip()
                        if html:
                            extra_htmls.append(html)
    except Exception as exc:  # noqa: BLE001 - malformed forwarded MIME must never crash poll
        log.warning("event=imap_nested_mime_warning uid=%s error=%s", uid, sanitize_log_message(str(exc)))
    return extra_atts, extra_texts, extra_htmls


def normalize_imap_message(
    msg: Any,
    *,
    account_id: str,
    folder: str,
    uidvalidity: str,
) -> NormalizedEmail:
    """Convert an ``imap_tools.MailMessage`` (or duck-typed mock) into ``NormalizedEmail``."""
    uid = str(getattr(msg, "uid", "") or "").strip() or "0"
    source_id = f"imap:{account_id}:{folder}:{uidvalidity or '0'}:{uid}"

    # Normalize standard envelope fields and safe routing/auto-reply headers
    raw_headers = getattr(msg, "headers", None) or {}
    lower_headers: dict[str, str] = {}
    raw_mid: Any = None
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            kl = str(k).strip().lower()
            val = v[0] if isinstance(v, (list, tuple)) and v else v
            if kl == "message-id":
                raw_mid = val
            if kl in _SAFE_HEADER_KEYS and val is not None:
                decoded_h = decode_mime_header_safe(val)
                if decoded_h:
                    lower_headers[kl] = decoded_h

    message_id = normalize_message_id(raw_mid)
    sender = decode_mime_header_safe(getattr(msg, "from_", None))
    subject = decode_mime_header_safe(getattr(msg, "subject", None))
    received_at = normalize_imap_date(getattr(msg, "date", None))

    raw_to = getattr(msg, "to", None) or ()
    recipients = tuple(
        r for r in (decode_mime_header_safe(x) for x in raw_to) if r
    ) if isinstance(raw_to, (list, tuple)) else ()

    raw_text = getattr(msg, "text", None)
    body_text = str(raw_text).strip() if raw_text and str(raw_text).strip() else None
    raw_html = getattr(msg, "html", None)
    body_html = str(raw_html).strip() if raw_html and str(raw_html).strip() else None

    # Decode and sanitize top-level attachments with magic-byte MIME sniffing
    attachments: list[NormalizedAttachment] = []
    for idx, att in enumerate(getattr(msg, "attachments", None) or (), start=1):
        payload = getattr(att, "payload", b"")
        if payload is None:
            payload = b""
        if not isinstance(payload, (bytes, bytearray)):
            payload = bytes(payload)
        raw_bytes = bytes(payload)

        declared_mime = str(getattr(att, "content_type", None) or "application/octet-stream")
        orig_fn = decode_mime_header_safe(getattr(att, "filename", None))
        safe_name = sanitize_attachment_filename(
            orig_fn,
            fallback_stem=f"email_{uid}_att_{idx:02d}",
            mime_type=declared_mime,
        )
        sniffed_mime, safe_name = sniff_mime_and_ext(raw_bytes, declared_mime, safe_name)
        disp_raw = str(getattr(att, "content_disposition", None) or "").lower()
        if "inline" in disp_raw:
            disp = AttachmentDisposition.INLINE
        elif "attachment" in disp_raw:
            disp = AttachmentDisposition.ATTACHMENT
        else:
            disp = AttachmentDisposition.UNKNOWN
        cid_raw = getattr(att, "content_id", None)
        cid = str(cid_raw).strip("<> ") if cid_raw else None

        attachments.append(
            NormalizedAttachment(
                filename=safe_name,
                original_filename=orig_fn,
                mime_type=sniffed_mime,
                content=raw_bytes,
                size_bytes=len(raw_bytes),
                content_disposition=disp,
                content_id=cid or None,
            )
        )

    # Extract any nested message/rfc822 forwarded attachments/body
    nested_atts, nested_texts, nested_htmls = _extract_nested_rfc822(
        getattr(msg, "obj", None),
        uid=uid,
        start_idx=len(attachments),
    )
    if nested_atts:
        attachments.extend(nested_atts)
    if nested_texts:
        combined = "\n\n".join(nested_texts)
        body_text = f"{body_text}\n\n{combined}".strip() if body_text else combined
    if nested_htmls:
        combined_h = "\n".join(nested_htmls)
        body_html = f"{body_html}\n{combined_h}".strip() if body_html else combined_h

    return NormalizedEmail(
        provider=EmailProviderType.IMAP,
        account_id=account_id,
        source_id=source_id,
        message_id=message_id,
        uid=uid,
        folder=folder,
        sender=sender,
        recipients=recipients,
        subject=subject,
        received_at=received_at,
        body_text=body_text,
        body_html=body_html,
        attachments=tuple(attachments),
        headers=lower_headers,
    )


_APP_PASSWORD_HOST_HINTS = (
    "imap.gmail.com",
    "outlook.office365.com",
    "imap.mail.yahoo.com",
    "imap.mail.me.com",
    "imap.zoho.",
)


def _classify_imap_exception(exc: Exception, *, host: str, port: int) -> Exception:
    """Map raw imap_tools/imaplib/socket exceptions to Transient or Permanent provider errors."""
    name = type(exc).__name__
    msg = sanitize_log_message(str(exc))
    low = msg.lower()
    is_auth_err = "LoginError" in name or any(
        tok in low
        for tok in (
            "authenticationfailed",
            "invalid credentials",
            "login failed",
            "application-specific password",
        )
    )
    if is_auth_err or "FolderSetError" in name or any(
        tok in low
        for tok in (
            "nonexistent",
            "mailbox doesn't exist",
        )
    ):
        hint = ""
        if is_auth_err and any(h in host.lower() for h in _APP_PASSWORD_HOST_HINTS):
            hint = (
                " [Hint: enable 2-Step Verification + IMAP in mailbox settings and use a "
                "16-char App Password, not the regular account password]"
            )
        return PermanentEmailProviderError(f"IMAP permanent error ({host}:{port}): {name}: {msg}{hint}")
    return TransientEmailProviderError(f"IMAP transient error ({host}:{port}): {name}: {msg}")


class ImapEmailAdapter:
    """High-throughput TLS IMAP adapter supporting IDLE push and parallel burst fetches."""

    provider_name = "imap"

    def __init__(self, account: EmailAccountConfig, *, mailbox_factory: Any | None = None) -> None:
        """Store mailbox configuration, optional test factory, and UID watermark trackers."""
        self.account = account
        self.account_id = account.account_id or "default"
        self._mailbox_factory = mailbox_factory
        self._uid_filter: Callable[[str, list[str]], list[str]] | None = None
        self.last_uidvalidity: str = ""
        self.last_max_uid: int = 0
        self.has_older_backlog: bool = False
        self._effective_folder: str = account.folder

    def set_uid_filter(self, uid_filter: Callable[[str, list[str]], list[str]] | None) -> None:
        """Register an optional pre-fetch filter ``(uidvalidity, uids) -> uids`` to skip handled UIDs."""
        self._uid_filter = uid_filter

    def _open_mailbox(self):
        """Create an authenticated mailbox context manager (TLS/STARTTLS enforced)."""
        if self._mailbox_factory is not None:
            return self._mailbox_factory(self.account)

        imap_tools = _import_imap_tools()
        host = str(self.account.host)
        port = int(self.account.port or get_settings().IMAP_PORT)
        timeout = float(self.account.timeout_seconds)

        if self.account.use_ssl:
            ctx = ssl.create_default_context()
            mb = imap_tools.MailBox(host, port=port, timeout=timeout, ssl_context=ctx)
        elif self.account.starttls:
            ctx = ssl.create_default_context()
            mb = imap_tools.MailBoxStartTls(host, port=port, timeout=timeout, ssl_context=ctx)
        elif self.account.allow_insecure:
            mb = imap_tools.MailBoxUnencrypted(host, port=port, timeout=timeout)
        else:
            raise PermanentEmailProviderError(
                f"Plaintext IMAP is disabled for {host}:{port}; enable use_ssl or starttls"
            )

        target_folder = self._effective_folder
        try:
            return mb.login(
                str(self.account.username),
                self.account.password.get_secret_value(),
                initial_folder=target_folder,
            )
        except Exception as exc:
            # Localized providers (e.g. [Google Mail]/Spam or Junk Email) may not match the default
            # spam folder name; fall back to RFC 6154 \Junk special-use folder discovery once.
            low_folder = target_folder.lower()
            is_spam_target = any(tok in low_folder for tok in ("spam", "junk", "bulk"))
            if is_spam_target and ("FolderSetError" in type(exc).__name__ or "nonexistent" in str(exc).lower()):
                try:
                    for finfo in mb.folder.list():
                        flags = {str(fl).lower() for fl in (getattr(finfo, "flags", None) or ())}
                        if "\\junk" in flags:
                            discovered = str(getattr(finfo, "name", "") or "").strip()
                            if discovered and discovered != target_folder:
                                mb.folder.set(discovered)
                                self._effective_folder = discovered
                                log.info(
                                    "event=imap_spam_folder_discovered account=%s requested=%s discovered=%s",
                                    self.account_id,
                                    target_folder,
                                    discovered,
                                )
                                return mb
                except Exception:  # noqa: BLE001 - fall through to original folder error
                    pass
            try:
                mb.logout()
            except Exception:  # noqa: BLE001 - best-effort socket cleanup on failed login
                pass
            raise

    def _get_uidvalidity(self, mailbox: Any) -> str:
        """Query the folder's IMAP UIDVALIDITY value as a string, falling back to ``"0"``."""
        try:
            status = mailbox.folder.status(self._effective_folder)
            if isinstance(status, dict) and status.get("UIDVALIDITY") is not None:
                return str(status["UIDVALIDITY"])
        except Exception as exc:  # noqa: BLE001
            log.debug("event=imap_uidvalidity_unavailable account=%s error=%s", self.account_id, exc)
        return "0"

    def _build_criteria(self, *, min_uid: int | None) -> Any:
        """Build an imap-tools search criteria combining fetch_criteria and an optional UID floor."""
        kwargs: dict[str, Any] = {}
        if self.account.fetch_criteria == "UNSEEN":
            kwargs["seen"] = False
        if min_uid is not None and min_uid > 0:
            kwargs["uid"] = f"{min_uid + 1}:*"
        if not kwargs:
            return "ALL"
        try:
            imap_tools = _import_imap_tools()
            return imap_tools.AND(**kwargs)
        except PermanentEmailProviderError:
            if self._mailbox_factory is not None:
                return kwargs
            raise

    def _fetch_uid_slice(
        self,
        uid_slice: list[str],
        *,
        uidvalidity: str,
    ) -> list[NormalizedEmail]:
        """Fetch and normalize a specific slice of UIDs on a dedicated IMAP connection."""
        try:
            imap_tools = _import_imap_tools()
            criteria: Any = imap_tools.AND(uid=",".join(uid_slice))
        except PermanentEmailProviderError:
            if self._mailbox_factory is not None:
                criteria = {"uid": ",".join(uid_slice)}
            else:
                raise
        out: list[NormalizedEmail] = []
        with self._open_mailbox() as mb:
            for msg in mb.fetch(criteria, mark_seen=False, reverse=False, bulk=True):
                out.append(
                    normalize_imap_message(
                        msg,
                        account_id=self.account_id,
                        folder=self.account.folder,
                        uidvalidity=uidvalidity,
                    )
                )
        return out

    def fetch_messages(
        self,
        *,
        batch_limit: int,
        min_uid: int | None = None,
    ) -> list[NormalizedEmail]:
        """Fetch up to ``batch_limit`` messages with ``mark_seen=False``.

        When a burst exceeds 25 messages and ``account.connections > 1``, splits
        UIDs across parallel IMAP connections to saturate bandwidth and minimize
        latency during 1,000+ email/sec floods.
        """
        host = str(self.account.host)
        port = int(self.account.port or get_settings().IMAP_PORT)
        self.has_older_backlog = False
        try:
            chunks: list[list[str]] | None = None
            uidvalidity = "0"
            with self._open_mailbox() as mb:
                uidvalidity = self._get_uidvalidity(mb)
                eff_min_uid = min_uid
                if self.last_uidvalidity and uidvalidity != self.last_uidvalidity:
                    # Mailbox UIDVALIDITY changed -> reset watermark safely
                    eff_min_uid = None
                self.last_uidvalidity = uidvalidity

                criteria = self._build_criteria(min_uid=eff_min_uid)

                # Fast UID-list discovery when mailbox supports `.uids()` and either parallel fetch
                # or pre-fetch UID filtering (prevents re-downloading already-handled UNSEEN mail) is active.
                uids_fn = getattr(mb, "uids", None)
                if callable(uids_fn) and (self.account.connections > 1 or self._uid_filter is not None):
                    all_uids = [str(u) for u in uids_fn(criteria)]
                    all_uids.sort(key=lambda u: int(u) if u.isdigit() else 0)
                    # Filter strictly > eff_min_uid (IMAP UID range N:* always returns highest UID even if < N)
                    if eff_min_uid is not None and eff_min_uid > 0:
                        all_uids = [u for u in all_uids if u.isdigit() and int(u) > eff_min_uid]
                    highest_discovered = max(
                        (int(u) for u in all_uids if u.isdigit()),
                        default=0,
                    )
                    if self._uid_filter is not None and all_uids:
                        all_uids = self._uid_filter(uidvalidity, all_uids)
                    if not all_uids:
                        if highest_discovered > self.last_max_uid:
                            self.last_max_uid = highest_discovered
                        return []
                    if len(all_uids) > batch_limit:
                        # Prioritize the newest unprocessed messages first so fresh invoices are never
                        # starved behind thousands of old unread emails; keep ascending order in batch.
                        selected = all_uids[-batch_limit:]
                        self.has_older_backlog = True
                    else:
                        selected = all_uids
                        self.has_older_backlog = False
                    if self.account.connections <= 1 or len(selected) <= 25:
                        try:
                            imap_tools = _import_imap_tools()
                            slice_criteria: Any = imap_tools.AND(uid=",".join(selected))
                        except PermanentEmailProviderError:
                            if self._mailbox_factory is not None:
                                slice_criteria = {"uid": ",".join(selected)}
                            else:
                                raise
                        messages = [
                            normalize_imap_message(
                                m,
                                account_id=self.account_id,
                                folder=self.account.folder,
                                uidvalidity=uidvalidity,
                            )
                            for m in mb.fetch(
                                slice_criteria,
                                limit=batch_limit,
                                mark_seen=False,
                                reverse=False,
                                bulk=True,
                            )
                        ]
                        self._track_max_uid(messages)
                        return messages

                    worker_count = min(self.account.connections, max(2, math.ceil(len(selected) / 25)))
                    chunk_size = math.ceil(len(selected) / worker_count)
                    chunks = [selected[i:i + chunk_size] for i in range(0, len(selected), chunk_size)]
                else:
                    raw_msgs = mb.fetch(
                        criteria,
                        limit=batch_limit,
                        mark_seen=False,
                        reverse=False,
                        bulk=True,
                    )
                    messages = [
                        normalize_imap_message(
                            m,
                            account_id=self.account_id,
                            folder=self.account.folder,
                            uidvalidity=uidvalidity,
                        )
                        for m in raw_msgs
                    ]
                    if eff_min_uid is not None and eff_min_uid > 0:
                        messages = [
                            m for m in messages
                            if not (m.uid and m.uid.isdigit()) or int(m.uid) > eff_min_uid
                        ]
                    self._track_max_uid(messages)
                    return messages

            # Execute parallel burst fetches outside the discovery `with` block
            if chunks:
                results: list[NormalizedEmail] = []
                with ThreadPoolExecutor(
                    max_workers=len(chunks),
                    thread_name_prefix=f"imap-burst-{self.account_id[:10]}",
                ) as pool:
                    futs = [pool.submit(self._fetch_uid_slice, c, uidvalidity=uidvalidity) for c in chunks]
                    for fut in as_completed(futs):
                        results.extend(fut.result())
                results.sort(key=lambda e: int(e.uid) if (e.uid and e.uid.isdigit()) else 0)
                self._track_max_uid(results)
                return results
            return []
        except (PermanentEmailProviderError, TransientEmailProviderError):
            raise
        except (socket.timeout, TimeoutError, ConnectionError, OSError, ssl.SSLError) as exc:
            raise TransientEmailProviderError(
                f"IMAP network error ({host}:{port}): {type(exc).__name__}: {sanitize_log_message(str(exc))}"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise _classify_imap_exception(exc, host=host, port=port) from exc

    def _track_max_uid(self, messages: list[NormalizedEmail]) -> None:
        """Advance ``last_max_uid`` to the highest numeric UID seen in ``messages``."""
        for m in messages:
            if m.uid and m.uid.isdigit():
                u = int(m.uid)
                if u > self.last_max_uid:
                    self.last_max_uid = u

    def wait_for_updates(
        self,
        *,
        timeout_seconds: float,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Wait for server-pushed new-mail events via IMAP IDLE (RFC 2177).

        Returns ``True`` immediately when the server signals EXISTS/RECENT mail,
        or ``False`` on timeout / unsupported IDLE / stop request.
        """
        if not self.account.idle_enabled:
            if stop_event is not None:
                stop_event.wait(timeout_seconds)
            return False

        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        try:
            with self._open_mailbox() as mb:
                idle_obj = getattr(mb, "idle", None)
                if idle_obj is None:
                    return False
                # Prefer a single continuous IMAP IDLE session (`with mb.idle as idle: idle.poll(...)`)
                # so no EXISTS push is missed between repeated IDLE/DONE cycles and wall-clock timeout is exact.
                if (
                    hasattr(idle_obj, "__enter__")
                    and hasattr(idle_obj, "__exit__")
                    and callable(getattr(idle_obj, "poll", None))
                ):
                    with idle_obj as idle:
                        while True:
                            if stop_event is not None and stop_event.is_set():
                                return False
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                return False
                            responses = idle.poll(timeout=min(remaining, 5.0))
                            if responses:
                                return True
                if not hasattr(idle_obj, "wait"):
                    return False
                while True:
                    if stop_event is not None and stop_event.is_set():
                        return False
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    responses = idle_obj.wait(timeout=min(remaining, 5.0))
                    if responses:
                        return True
        except Exception as exc:  # noqa: BLE001 - fall back to polling cleanly
            log.debug(
                "event=imap_idle_fallback account=%s error=%s",
                self.account_id,
                sanitize_log_message(str(exc)),
            )
            if stop_event is not None:
                stop_event.wait(min(timeout_seconds, self.account.poll_interval_seconds))
            return False

    def acknowledge(self, email: NormalizedEmail, outcome: EmailIngestionOutcome) -> None:
        """Mark \\Seen or move message ONLY after terminal commit. Strict no-op on transient error.

        By default (``mark_seen_on_invoice=True``, ``mark_seen_on_terminal=False``), ONLY messages
        qualified as invoices (``PROCESSED`` or ``DUPLICATE``) are flagged ``\\Seen`` in the
        monitored folder (both ``INBOX`` and Spam/Junk companions), leaving non-invoice
        ``DISCARDED`` messages unread.
        """
        if outcome.status not in _TERMINAL_STATUSES:
            return
        if not email.uid:
            return

        is_invoice_outcome = outcome.status in (
            EmailProcessingStatus.PROCESSED,
            EmailProcessingStatus.DUPLICATE,
        )
        need_seen = bool(
            self.account.mark_seen_on_terminal
            or (self.account.mark_seen_on_invoice and is_invoice_outcome)
        )
        target_folder = ""
        if is_invoice_outcome:
            target_folder = (self.account.processed_folder or "").strip()
        elif outcome.status == EmailProcessingStatus.DISCARDED:
            target_folder = (self.account.discarded_folder or "").strip()

        if not need_seen and not target_folder:
            return

        try:
            with self._open_mailbox() as mb:
                if need_seen:
                    try:
                        imap_tools = _import_imap_tools()
                        seen_flag: Any = imap_tools.MailMessageFlags.SEEN
                    except PermanentEmailProviderError:
                        if self._mailbox_factory is not None:
                            seen_flag = "\\Seen"
                        else:
                            raise
                    mb.flag([email.uid], seen_flag, True)
                if target_folder and target_folder != self._effective_folder:
                    mb.move([email.uid], target_folder)
        except Exception as exc:  # noqa: BLE001 - post-commit ack must never fail committed invoice
            log.warning(
                "event=imap_ack_warning account=%s source_id=%s uid=%s error=%s",
                self.account_id,
                email.source_id,
                email.uid,
                sanitize_log_message(str(exc)),
            )

    def health_check(self) -> bool:
        """Lightweight readonly connectivity check without mutating mailbox flags."""
        try:
            with self._open_mailbox() as mb:
                mb.folder.status(self._effective_folder)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "event=imap_health_check_failed account=%s host=%s error=%s",
                self.account_id,
                self.account.host,
                sanitize_log_message(str(exc)),
            )
            return False
