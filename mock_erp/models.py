"""Response models (shape of the provided ERP JSON files)."""
from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel


class Vendor(BaseModel):
    vendor_id: str
    vendor_name: str
    country: str | None
    currency: str


class Sku(BaseModel):
    item_code: str
    category: str | None
    uom: str | None
    gst_rate: Decimal


class PoLine(BaseModel):
    line_no: int
    item_code: str
    description: str | None
    qty: Decimal
    unit_price: Decimal
    currency: str


class PurchaseOrder(BaseModel):
    po_number: str
    vendor_id: str
    line_items: list[PoLine]
