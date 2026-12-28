"""Business Validation agent (spec 3.4 & 7.3): hybrid invoice vs ERP validation.

Layer 1 (deterministic): compares quantity, unit price, and currency with the
ERP PO (tolerances from rules.yaml), checks vendor and SKU master data over the
mock-erp HTTP boundary, and verifies expected tax from SKU gst_rate.
ErpUnavailableError is NOT caught here: the graph turns it into validation_error.

Layer 2 (LLM semantic reconciliation via LiteLLM Router): reviews the structured
invoice against the HTTP-fetched ERP snapshot using `business_validator.yaml`
and `prompts/business_validation.md` to catch semantic mismatches (description
or unit-of-measure conflicts, vendor entity anomalies, tolerance-boundary
patterns). Fails soft on LLM errors so deterministic ERP checks remain intact.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any

from core_agents.domain import Action, Discrepancy, ExtractedInvoice
from core_agents.validation_llm import sanitize_llm_findings, summarize_deterministic
from config import prompts
from config.config import get_settings
from config.rules import Pipeline, Rules, deviation_pct
from integrations import llm
from integrations.erp_client import ErpClient

log = logging.getLogger(__name__)
SOURCE = "erp"


def _d(check: str, action: Action, message: str, **kw) -> Discrepancy:
    """Construct an ERP-sourced ``Discrepancy`` with ``invoice_value`` and ``erp_value`` stringified."""
    for k in ("invoice_value", "erp_value"):
        if kw.get(k) is not None:
            kw[k] = str(kw[k])
    return Discrepancy(source=SOURCE, check_code=check, action=action, message=message, **kw)


def _code(value: str | None) -> str:
    """Normalize an identifier (vendor ID or SKU code) by uppercasing and stripping whitespace."""
    return "".join((value or "").upper().split())


def _similar(a: str, b: str) -> float:
    """Return case-insensitive SequenceMatcher similarity ratio in ``[0.0, 1.0]``."""
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def enrich_from_po(invoice: ExtractedInvoice, erp: ErpClient) -> ExtractedInvoice:
    """Fill vendor_id from the PO when the invoice does not print it (most
    invoices show a vendor NAME, rules.yaml requires vendor_id). Only fills
    empty values; recorded in extras["derived"]."""
    h = invoice.header
    if h.vendor_id or not h.po_number:
        return invoice
    po = erp.get_po(h.po_number)
    if not po:
        return invoice
    extras = dict(invoice.extras)
    extras["derived"] = {**extras.get("derived", {}), "vendor_id": f"from ERP purchase order {h.po_number}"}
    return invoice.model_copy(update={"header": h.model_copy(update={"vendor_id": po["vendor_id"]}),
                                      "extras": extras})


def review_business_with_llm(
    invoice: ExtractedInvoice,
    snapshot: dict[str, Any],
    rules: Rules,
    pipeline: Pipeline,
    *,
    deterministic_findings: list[Discrepancy],
) -> list[Discrepancy]:
    """Run the LLM semantic ERP reconciliation layer via LiteLLM Router; fails soft on LLM error."""
    cfg = pipeline.validation_llm
    if not cfg.enabled or cfg.max_findings <= 0 or not snapshot.get("po"):
        return []

    tolerances_summary = json.dumps(
        {
            "price_difference_percent": str(rules.tolerances.price_difference_percent),
            "quantity_difference_percent": str(rules.tolerances.quantity_difference_percent),
            "tax_difference_percent": str(rules.tolerances.tax_difference_percent),
        },
        indent=2,
    )
    prompt = prompts.render(
        "business_validation",
        tolerances_summary=tolerances_summary,
        deterministic_findings=summarize_deterministic(deterministic_findings),
        invoice_json=json.dumps(invoice.model_dump(mode="json"), indent=2, ensure_ascii=False),
        erp_snapshot_json=json.dumps(snapshot, indent=2, ensure_ascii=False, default=str),
        allowed_actions=", ".join(a.value for a in cfg.allowed_actions),
        max_findings=cfg.max_findings,
    )
    try:
        data = llm.complete_json(
            prompt,
            model=get_settings().LLM_REASONING_MODEL,
            system=prompts.persona("business_validator"),
            max_tokens=1024,
        )
    except Exception as exc:  # noqa: BLE001 - deterministic ERP checks remain authoritative
        log.warning("business validation LLM review unavailable, keeping deterministic findings only: %s", exc)
        return []

    max_line_no = max((li.line_no for li in invoice.line_items), default=0)
    extra = sanitize_llm_findings(
        data.get("findings"),
        source=SOURCE,
        default_check_code="llm_erp_anomaly",
        existing=deterministic_findings,
        cfg=cfg,
        max_line_no=max_line_no,
        ref_keys=("erp_value", "expected_value"),
    )
    if extra:
        log.info("business validation LLM review added %d semantic finding(s)", len(extra))
    return extra


def validate_against_erp(invoice: ExtractedInvoice, erp: ErpClient, rules: Rules,
                         pipeline: Pipeline, *, use_llm: bool | None = None) -> tuple[list[Discrepancy], dict[str, Any]]:
    """Run deterministic ERP checks and optional Layer 2 LLM semantic reconciliation.

    Fetches PO, vendor, and SKU master records via ``erp``, compares vendor, currency,
    line quantities, unit prices, uninvoiced PO lines, and SKU GST tax against configured
    tolerances, and returns ``(discrepancies, erp_snapshot)``.
    """
    out: list[Discrepancy] = []
    tol = rules.tolerances
    policies = rules.validation_policies
    h = invoice.header
    snapshot: dict[str, Any] = {"po": None, "vendor": None, "skus": {}}

    # ---- purchase order
    if not h.po_number:
        out.append(_d("po_missing", pipeline.action_for("po_missing"),
                      "No PO number on the invoice or in the e-mail; ERP comparison was not possible",
                      field_name="po_number"))
        return out, snapshot
    po = erp.get_po(h.po_number)
    snapshot["po"] = po
    if po is None:
        out.append(_d("po_not_found", pipeline.action_for("po_not_found"),
                      f"Purchase order {h.po_number} does not exist in the ERP",
                      field_name="po_number", invoice_value=h.po_number))
        return out, snapshot

    # ---- vendor
    if h.vendor_id and _code(h.vendor_id) != _code(po["vendor_id"]):
        out.append(_d("vendor_mismatch", pipeline.action_for("vendor_mismatch"),
                      f"Invoice vendor {h.vendor_id} is not the PO vendor {po['vendor_id']}",
                      field_name="vendor_id", invoice_value=h.vendor_id, erp_value=po["vendor_id"]))
    vendor = erp.get_vendor(po["vendor_id"])
    snapshot["vendor"] = vendor
    if vendor is None:
        out.append(_d("vendor_not_found", pipeline.action_for("vendor_not_found"),
                      f"Vendor {po['vendor_id']} of the PO is not in the vendor master",
                      field_name="vendor_id", erp_value=po["vendor_id"]))
    elif h.vendor_name:
        score = _similar(h.vendor_name, vendor["vendor_name"])
        if score < pipeline.vendor_name_min_similarity:
            out.append(_d("vendor_name_mismatch", pipeline.action_for("vendor_name_mismatch"),
                          f"Vendor name '{h.vendor_name}' does not match ERP '{vendor['vendor_name']}' "
                          f"(similarity {score:.2f})",
                          field_name="vendor_name", invoice_value=h.vendor_name, erp_value=vendor["vendor_name"]))

    # ---- currency (PO currency is authoritative; no FX conversion)
    po_currencies = sorted({li["currency"] for li in po["line_items"]})
    if h.currency and po_currencies and h.currency not in po_currencies:
        out.append(_d("currency_mismatch", policies.invalid_currency_action,
                      f"Invoice currency {h.currency} differs from PO currency {', '.join(po_currencies)}",
                      field_name="currency", invoice_value=h.currency, erp_value=", ".join(po_currencies)))

    # ---- line items
    po_lines = list(po["line_items"])
    matched_po_lines: set[int] = set()
    expected_tax = Decimal(0)
    tax_known = True
    for li in invoice.line_items:
        # Match invoice line to an unmatched PO line by normalized SKU code first, then exact description.
        po_line = next((p for p in po_lines if _code(p["item_code"]) == _code(li.item_code)
                        and p["line_no"] not in matched_po_lines), None) if li.item_code else None
        if po_line is None and li.description:
            po_line = next((p for p in po_lines if (p.get("description") or "").lower().strip()
                            == li.description.lower().strip() and p["line_no"] not in matched_po_lines), None)
        if po_line is None:
            out.append(_d("item_not_on_po", pipeline.action_for("item_not_on_po"),
                          f"Line {li.line_no} ({li.item_code or li.description}) is not on PO {h.po_number}",
                          field_name="item_code", line_no=li.line_no, invoice_value=li.item_code))
            tax_known = False
            continue
        matched_po_lines.add(po_line["line_no"])
        code = po_line["item_code"]

        sku = erp.get_sku(code)
        snapshot["skus"][code] = sku
        if sku is None:
            out.append(_d("sku_not_found", pipeline.action_for("sku_not_found"),
                          f"Line {li.line_no}: SKU {code} is not in the SKU master",
                          field_name="item_code", line_no=li.line_no, invoice_value=code))
            tax_known = False

        po_qty, po_price = Decimal(str(po_line["qty"])), Decimal(str(po_line["unit_price"]))
        if li.qty is not None:
            dev = deviation_pct(li.qty, po_qty)
            if abs(dev) > tol.quantity_difference_percent:
                out.append(_d("qty_mismatch", policies.total_mismatch_action,
                              f"Line {li.line_no} ({code}): quantity {li.qty} vs PO {po_qty} ({dev:+.2f}%)",
                              field_name="qty", line_no=li.line_no, invoice_value=li.qty, erp_value=po_qty,
                              deviation_pct=dev, tolerance_pct=tol.quantity_difference_percent))
        if li.unit_price is not None:
            dev = deviation_pct(li.unit_price, po_price)
            if abs(dev) > tol.price_difference_percent:
                out.append(_d("price_mismatch", policies.total_mismatch_action,
                              f"Line {li.line_no} ({code}): unit price {li.unit_price} vs PO {po_price} ({dev:+.2f}%)",
                              field_name="unit_price", line_no=li.line_no, invoice_value=li.unit_price,
                              erp_value=po_price, deviation_pct=dev, tolerance_pct=tol.price_difference_percent))

        line_amount = li.total if li.total is not None else (
            li.qty * li.unit_price if li.qty is not None and li.unit_price is not None else None)
        if sku is not None and line_amount is not None:
            expected_tax += line_amount * Decimal(str(sku["gst_rate"])) / Decimal(100)
        else:
            tax_known = False

    for p in po_lines:
        if p["line_no"] not in matched_po_lines:
            out.append(_d("po_line_not_invoiced", pipeline.action_for("po_line_not_invoiced"),
                          f"PO line {p['line_no']} ({p['item_code']}) is not on this invoice",
                          field_name="item_code", erp_value=p["item_code"]))

    # ---- tax vs SKU gst_rate
    expected_tax = expected_tax.quantize(Decimal("0.01"))
    if tax_known and invoice.line_items:
        if h.tax_amount is not None:
            dev = deviation_pct(h.tax_amount, expected_tax)
            if abs(dev) > tol.tax_difference_percent:
                out.append(_d("tax_mismatch", policies.total_mismatch_action,
                              f"Tax {h.tax_amount} vs expected {expected_tax} from SKU GST rates ({dev:+.2f}%)",
                              field_name="tax_amount", invoice_value=h.tax_amount, erp_value=expected_tax,
                              deviation_pct=dev, tolerance_pct=tol.tax_difference_percent))
        elif expected_tax > 0:
            out.append(_d("tax_missing", pipeline.action_for("tax_missing"),
                          f"No tax amount on the invoice; expected about {expected_tax} from SKU GST rates",
                          field_name="tax_amount", erp_value=expected_tax))
    snapshot["expected_tax"] = str(expected_tax) if tax_known else None

    # ---- LLM semantic ERP reconciliation (Layer 2 via LiteLLM Router; fail-soft)
    run_llm = pipeline.validation_llm.enabled if use_llm is None else use_llm
    if run_llm:
        out.extend(
            review_business_with_llm(
                invoice,
                snapshot,
                rules,
                pipeline,
                deterministic_findings=out,
            )
        )
    return out, snapshot
