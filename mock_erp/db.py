"""Postgres access for mock-erp (role erp_service, read-only on schema erp)."""
from __future__ import annotations

import logging
import os
from urllib.parse import quote

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from models import PoLine, PurchaseOrder, Sku, Vendor

log = logging.getLogger("mock_erp.db")
_pool: ConnectionPool | None = None


def _dsn() -> str:
    """Build the URL-encoded PostgreSQL connection DSN from environment variables."""
    e = os.environ
    return (f"postgresql://{quote(e['ERP_DB_USER'], safe='')}:{quote(e['ERP_DB_PASSWORD'], safe='')}"
            f"@{e.get('POSTGRES_HOST', 'postgres')}:{e.get('POSTGRES_PORT', '5432')}/{e['POSTGRES_DB']}")


def open_pool() -> None:
    """Initialize and open the module-level psycopg connection pool on schema ``erp``."""
    global _pool
    _pool = ConnectionPool(_dsn(), min_size=1, max_size=8, open=False, timeout=10,
                           kwargs={"row_factory": dict_row, "options": "-c search_path=erp"})
    _pool.open(wait=True, timeout=60)
    e = os.environ
    log.info(
        "event=pool_ready host=%s port=%s db=%s schema=erp pool_size=1..8",
        e.get("POSTGRES_HOST", "postgres"),
        e.get("POSTGRES_PORT", "5432"),
        e.get("POSTGRES_DB", "?"),
    )


def close_pool() -> None:
    """Close the module-level connection pool if it has been opened."""
    if _pool is not None:
        _pool.close()
        log.info("event=pool_closed schema=erp")


def _conn():
    """Borrow a connection context manager from the active pool, or raise if unopened."""
    if _pool is None:
        raise RuntimeError("pool not open")
    return _pool.connection()


def ping() -> bool:
    """Execute ``SELECT 1`` to verify PostgreSQL reachability; returns False on error."""
    try:
        with _conn() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("event=db_ping_failed error=%s", exc)
        return False


def _po_lines(conn, po_number: str) -> list[PoLine]:
    """Fetch all line items for an exact ``po_number`` ordered by ``line_no``."""
    rows = conn.execute("""SELECT line_no, item_code, description, qty, unit_price, currency
                           FROM erp.po_line_items WHERE po_number = %s ORDER BY line_no""", (po_number,)).fetchall()
    return [PoLine(**r) for r in rows]


def fetch_po(po_number: str) -> PurchaseOrder | None:
    """Look up a purchase order and its line items ignoring case, spaces, and hyphens."""
    with _conn() as conn:
        # case/space-insensitive: "po-1004" and "PO 1004" find PO-1004
        head = conn.execute(
            """SELECT po_number, vendor_id FROM erp.purchase_orders
               WHERE upper(replace(replace(po_number, ' ', ''), '-', '')) =
                     upper(replace(replace(%s, ' ', ''), '-', ''))""", (po_number,)).fetchone()
        if head is None:
            return None
        return PurchaseOrder(**head, line_items=_po_lines(conn, head["po_number"]))


def fetch_vendor(vendor_id: str) -> Vendor | None:
    """Fetch a single vendor master record by case-insensitive ``vendor_id``."""
    with _conn() as conn:
        row = conn.execute("SELECT * FROM erp.vendors WHERE upper(vendor_id) = upper(%s)", (vendor_id,)).fetchone()
    return Vendor(**row) if row else None


def fetch_sku(item_code: str) -> Sku | None:
    """Fetch a single SKU master record by case-insensitive ``item_code``."""
    with _conn() as conn:
        row = conn.execute("SELECT * FROM erp.skus WHERE upper(item_code) = upper(%s)", (item_code,)).fetchone()
    return Sku(**row) if row else None


def list_vendors() -> list[Vendor]:
    """Return all vendor master records sorted by ``vendor_id``."""
    with _conn() as conn:
        return [Vendor(**r) for r in conn.execute("SELECT * FROM erp.vendors ORDER BY vendor_id").fetchall()]


def list_skus() -> list[Sku]:
    """Return all SKU master records sorted by ``item_code``."""
    with _conn() as conn:
        return [Sku(**r) for r in conn.execute("SELECT * FROM erp.skus ORDER BY item_code").fetchall()]


def list_pos() -> list[PurchaseOrder]:
    """Return all purchase orders with their line items, ordered by ``po_number``."""
    with _conn() as conn:
        heads = conn.execute("SELECT po_number, vendor_id FROM erp.purchase_orders ORDER BY po_number").fetchall()
        return [PurchaseOrder(**h, line_items=_po_lines(conn, h["po_number"])) for h in heads]
