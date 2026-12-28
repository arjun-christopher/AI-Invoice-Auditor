"""Per-invoice mutual exclusion. Implemented.

Two requests must never drive the same invoice's graph at once (double
click on "Approve", dashboard + API, two agent replicas). A Postgres
session advisory lock works across processes and containers.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from integrations.pool import get_agent_pool


class InvoiceBusyError(RuntimeError):
    """Raised when another worker already holds the advisory lock for an invoice."""

    pass


@contextmanager
def invoice_lock(invoice_id: str) -> Iterator[None]:
    """Acquire a non-blocking PostgreSQL session advisory lock for ``invoice_id``.

    Uses ``pg_try_advisory_lock(hashtextextended(...))`` with autocommit enabled on
    a pooled connection so the lock is held across the entire ``with`` block and
    explicitly released on exit. Raises ``InvoiceBusyError`` if already locked.
    """
    with get_agent_pool().connection() as conn:
        conn.autocommit = True
        got = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS ok",
                           (f"invoice:{invoice_id}",)).fetchone()["ok"]
        if not got:
            raise InvoiceBusyError(f"invoice {invoice_id} is being processed by another request")
        try:
            yield
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (f"invoice:{invoice_id}",))
            conn.autocommit = False
