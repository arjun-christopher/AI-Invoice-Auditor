"""Response models (shape of the provided ERP JSON files)."""
from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel


class Vendor(BaseModel):
    """Vendor master record returned by mock-erp vendor endpoints."""

    vendor_id: str
    vendor_name: str
    country: str | None
    currency: str


class Sku(BaseModel):
    """SKU master record containing catalog metadata and GST tax rate."""

    item_code: str
    category: str | None
    uom: str | None
    gst_rate: Decimal


class PoLine(BaseModel):
    """Single line item belonging to a purchase order."""

    line_no: int
    item_code: str
    description: str | None
    qty: Decimal
    unit_price: Decimal
    currency: str


class PurchaseOrder(BaseModel):
    """Purchase order header paired with its ordered list of line items."""

    po_number: str
    vendor_id: str
    line_items: list[PoLine]
