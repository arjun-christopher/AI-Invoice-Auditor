"""Domain Server 2: ``mcp-validation`` (Data Rules, ERP Boundary, Reporting, HITL + Audit Resources).

Exposes all validation & reporting tools plus read-only MCP Resources:
  Tools:
    * ``val.apply_human_corrections``      (Corrections + ERP PO enrichment)
    * ``val.check_invoice_data``           (DataCompletenessChecker Tool)
    * ``val.lookup_erp_records``           (Business Validation Tool — strictly HTTP mock-erp)
    * ``val.validate_against_erp``         (Business Validation Tool — strictly HTTP mock-erp)
    * ``val.decide_and_build_report``      (Insight Reporter Tool)
    * ``val.persist_report_and_invalidate`` (Insight Reporter Tool — non-idempotent versioned write)
    * ``val.record_human_decision``        (HITL Audit Tool — idempotent by decision_id)
  Resources:
    * ``audit://config/rules``
    * ``audit://config/pipeline``
    * ``audit://invoices/{invoice_id}``
    * ``audit://invoices/{invoice_id}/reports/{version}``
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastmcp import FastMCP
from pydantic import Field

from config import corrections as corrections_mod
from config import prompts as prompts_mod
from config.config import get_settings
from config.rules import load_pipeline, load_pipeline_local, load_rules, load_rules_local
from core_agents import business_validation as erp_svc
from core_agents import data_validation as data_svc
from core_agents import reporting
from core_agents.domain import Discrepancy, ExtractedInvoice, InvoiceStatus
from integrations import cache
from integrations import erp_client as erp_client_mod
from integrations import repositories as repo
from integrations.mcp_client import register_local_handler, register_local_resource_resolver
from mcp_servers.common.middleware import AuditMCPMiddleware
from mcp_servers.common.schemas import (
    ApplyCorrectionsOutput,
    CheckInvoiceDataOutput,
    DecideBuildReportOutput,
    LookupErpRecordsOutput,
    PersistReportOutput,
    RecordHumanDecisionOutput,
    ToolValidationError,
    ValidateAgainstErpOutput,
    ensure_confined_path,
)

log = logging.getLogger("mcp.validation")

_ORIGINAL_ERP_CLIENT = erp_client_mod.ErpClient

mcp = FastMCP(
    name="mcp-validation",
    instructions=(
        "Invoice Data Validation, ERP Business Validation (strictly over mock-erp HTTP API), "
        "Audit Report Generation, HITL Audit Recording, and Read-Only Audit Resources."
    ),
    middleware=[AuditMCPMiddleware("mcp-validation")],
)


def _erp_client_cls():
    """Return active ErpClient class (honoring test monkeypatches on either erp_client or validation nodes)."""
    if erp_client_mod.ErpClient is not _ORIGINAL_ERP_CLIENT:
        return erp_client_mod.ErpClient
    try:
        from workflows.validation import nodes as vnodes

        vcls = getattr(vnodes, "ErpClient", None)
        if vcls is not None and vcls is not _ORIGINAL_ERP_CLIENT:
            return vcls
    except Exception as exc:  # noqa: BLE001 - fallback to default ErpClient outside workflow tests
        log.debug("fallback to default ErpClient class: %s", exc)
    return erp_client_mod.ErpClient


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------
def _apply_human_corrections(
    invoice_id: str,
    extracted: dict[str, Any],
    enrich_from_erp: bool = True,
) -> ApplyCorrectionsOutput:
    """Overlay persisted reviewer corrections onto an extracted invoice and optionally enrich from ERP PO."""
    inv = ExtractedInvoice.model_validate(extracted)
    stored = repo.list_corrections(invoice_id)
    effective = corrections_mod.apply_corrections(inv, stored)
    if enrich_from_erp:
        with _erp_client_cls()() as erp:
            effective = erp_svc.enrich_from_po(effective, erp)
    return ApplyCorrectionsOutput(
        effective=effective.model_dump(mode="json"),
        corrections=[c.model_dump(mode="json") for c in stored],
    )


def _check_invoice_data(
    effective: dict[str, Any],
    ocr_confidence: float | None = None,
    english_text: str | None = None,
) -> CheckInvoiceDataOutput:
    """Run deterministic completeness/rules checks and optional LLM data review on an invoice."""
    inv = ExtractedInvoice.model_validate(effective)
    found = data_svc.validate_invoice_data(
        inv,
        load_rules(),
        load_pipeline(),
        ocr_confidence=ocr_confidence,
        english_text=english_text,
    )
    return CheckInvoiceDataOutput(
        discrepancies=[d.model_dump(mode="json") for d in found],
    )


def _lookup_erp_records(
    po_number: str | None = None,
    vendor_id: str | None = None,
    sku_codes: list[str] | None = None,
) -> LookupErpRecordsOutput:
    """Strictly uses the HTTP mock-erp boundary (never direct erp.* SQL)."""
    codes = list(dict.fromkeys(c.strip() for c in (sku_codes or []) if c and c.strip()))
    with _erp_client_cls()() as erp:
        po = erp.get_po(po_number.strip()) if po_number and po_number.strip() else None
        eff_vid = (vendor_id or "").strip() or (po.get("vendor_id") if isinstance(po, dict) else None)
        vendor = erp.get_vendor(eff_vid) if eff_vid else None
        skus = {code: erp.get_sku(code) for code in codes}
    return LookupErpRecordsOutput(po=po, vendor=vendor, skus=skus)


def _validate_against_erp(effective: dict[str, Any]) -> ValidateAgainstErpOutput:
    """Strictly uses the HTTP mock-erp boundary (never direct erp.* SQL)."""
    inv = ExtractedInvoice.model_validate(effective)
    with _erp_client_cls()() as erp:
        enriched = erp_svc.enrich_from_po(inv, erp)
        found, snapshot = erp_svc.validate_against_erp(
            enriched,
            erp,
            load_rules(),
            load_pipeline(),
        )
    return ValidateAgainstErpOutput(
        discrepancies=[d.model_dump(mode="json") for d in found],
        erp_snapshot=snapshot,
        enriched_effective=enriched.model_dump(mode="json"),
    )


def _decide_and_build_report(
    invoice_id: str,
    effective: dict[str, Any],
    discrepancies: list[dict[str, Any]],
    erp_snapshot: dict[str, Any] | None = None,
    extraction_meta: dict[str, Any] | None = None,
    version: int | None = None,
    review_cycle: int = 0,
) -> DecideBuildReportOutput:
    """Compute the audit recommendation, assemble the report payload, and write JSON/HTML files."""
    rules = load_rules()
    found = [Discrepancy.model_validate(d) for d in discrepancies]
    meta = dict(extraction_meta or {})
    recommendation, reasons = reporting.decide_recommendation(
        found,
        translation_confidence=meta.get("translation_confidence"),
        rules=rules,
    )
    eff_version = int(version) if version is not None else int(repo.next_report_version(invoice_id))
    report = reporting.build_report(
        invoice_id=invoice_id,
        version=eff_version,
        review_cycle=review_cycle,
        effective=effective,
        discrepancies=found,
        erp_snapshot=erp_snapshot or {},
        recommendation=recommendation,
        reasons=reasons,
        rules=rules,
        extraction_meta={
            "source_language": meta.get("source_language"),
            "extraction_method": meta.get("extraction_method"),
            "ocr_confidence": meta.get("ocr_confidence"),
            "translation_confidence": meta.get("translation_confidence"),
        },
    )
    # Generate narrative summary and write versioned JSON/HTML report artifacts to disk.
    report["summary"] = reporting.summarize(report)
    json_path, html_path = reporting.write_report_files(
        get_settings().REPORTS_DIR,
        invoice_id,
        eff_version,
        report,
        reporting.render_html(report),
    )
    return DecideBuildReportOutput(
        version=eff_version,
        recommendation=recommendation.value,
        reasons=reasons,
        summary=report["summary"],
        json_path=json_path,
        html_path=html_path,
        report=report,
    )


def _persist_report_and_invalidate(
    invoice_id: str,
    version: int,
    review_cycle: int,
    recommendation: str,
    reasons: list[str],
    summary: str,
    report: dict[str, Any],
    json_path: str,
    html_path: str,
    discrepancies: list[dict[str, Any]],
    derived_vendor_id: str | None = None,
) -> PersistReportOutput:
    """Validate report artifact paths, persist the report and discrepancies in Postgres, and bump cache."""
    reports_root = (get_settings().REPORTS_DIR,)
    ensure_confined_path(json_path, allowed_roots=reports_root)
    ensure_confined_path(html_path, allowed_roots=reports_root)
    found = [Discrepancy.model_validate(d) for d in discrepancies]
    report_id = repo.save_report(
        invoice_id=invoice_id,
        version=version,
        review_cycle=review_cycle,
        recommendation=recommendation,
        reasons=reasons,
        summary=summary,
        report_json=report,
        json_path=json_path,
        html_path=html_path,
        discrepancies=found,
        derived_vendor_id=derived_vendor_id,
    )
    cache.bump_generation()
    return PersistReportOutput(report_id=int(report_id), status="awaiting_review")


def _record_human_decision(
    decision_id: str,
    invoice_id: str,
    action: str,
    reviewer: str,
    report_id: int | None = None,
    review_cycle: int = 0,
    comment: str | None = None,
    corrections: list[dict[str, Any]] | None = None,
    effective: dict[str, Any] | None = None,
    finalize: bool = False,
    final_decision: str | None = None,
    final_decision_reason: str | None = None,
) -> RecordHumanDecisionOutput:
    """Persist an idempotent reviewer decision and optionally finalize the invoice status.

    When ``finalize`` is True, writes the final decision to Postgres and bumps the Redis cache generation.
    """
    if not (decision_id or "").strip():
        raise ToolValidationError("decision_id is required")
    if not (reviewer or "").strip():
        raise ToolValidationError("reviewer is required")
    repo.insert_human_feedback(
        decision_id=decision_id,
        invoice_id=invoice_id,
        report_id=report_id,
        review_cycle=review_cycle,
        action=action,
        reviewer=reviewer,
        comment=comment,
        corrections=corrections or [],
        effective=effective,
    )
    if finalize:
        if not final_decision:
            raise ToolValidationError("final_decision is required when finalize=True")
        repo.set_final_decision(
            invoice_id=invoice_id,
            decision=final_decision,
            reason=final_decision_reason,
        )
        cache.bump_generation()
        return RecordHumanDecisionOutput(
            status=InvoiceStatus(final_decision).value,
            final_decision=final_decision,
            final_decision_reason=final_decision_reason,
        )
    return RecordHumanDecisionOutput(
        status="manual_review_recorded",
        final_decision=None,
        final_decision_reason=None,
    )


# ---------------------------------------------------------------------------
# FastMCP Tool Registrations (v1)
# ---------------------------------------------------------------------------
@mcp.tool(
    name="val.apply_human_corrections",
    description="Overlay stored human corrections onto extracted invoice and optionally enrich vendor_id from ERP PO.",
)
def val_apply_human_corrections(
    invoice_id: str = Field(min_length=1, max_length=128),
    extracted: dict[str, Any] = Field(...),
    enrich_from_erp: bool = True,
) -> ApplyCorrectionsOutput:
    """FastMCP tool wrapper for ``_apply_human_corrections``."""
    return _apply_human_corrections(
        invoice_id=invoice_id,
        extracted=extracted,
        enrich_from_erp=enrich_from_erp,
    )


@mcp.tool(
    name="val.check_invoice_data",
    description="DataCompletenessChecker Tool: deterministic rules.yaml checks + LLM semantic data review.",
)
def val_check_invoice_data(
    effective: dict[str, Any] = Field(...),
    ocr_confidence: float | None = Field(default=None, ge=0.0, le=100.0),
    english_text: str | None = None,
) -> CheckInvoiceDataOutput:
    """FastMCP tool wrapper for ``_check_invoice_data``."""
    return _check_invoice_data(
        effective=effective,
        ocr_confidence=ocr_confidence,
        english_text=english_text,
    )


@mcp.tool(
    name="val.lookup_erp_records",
    description="Business Validation Tool: look up PO, Vendor, and SKU records strictly via mock-erp HTTP API.",
)
def val_lookup_erp_records(
    po_number: str | None = Field(default=None, max_length=128),
    vendor_id: str | None = Field(default=None, max_length=128),
    sku_codes: list[str] = Field(default_factory=list, max_length=200),
) -> LookupErpRecordsOutput:
    """FastMCP tool wrapper for ``_lookup_erp_records``."""
    return _lookup_erp_records(
        po_number=po_number,
        vendor_id=vendor_id,
        sku_codes=sku_codes,
    )


@mcp.tool(
    name="val.validate_against_erp",
    description="Business Validation Tool: reconcile invoice against mock-erp PO/vendor/SKU data + LLM review.",
)
def val_validate_against_erp(
    effective: dict[str, Any] = Field(...),
) -> ValidateAgainstErpOutput:
    """FastMCP tool wrapper for ``_validate_against_erp``."""
    return _validate_against_erp(effective=effective)


@mcp.tool(
    name="val.decide_and_build_report",
    description="Insight Reporter Tool: compute recommendation, LLM summary, and write JSON/HTML report files.",
)
def val_decide_and_build_report(
    invoice_id: str = Field(min_length=1, max_length=128),
    effective: dict[str, Any] = Field(...),
    discrepancies: list[dict[str, Any]] = Field(default_factory=list, max_length=500),
    erp_snapshot: dict[str, Any] | None = None,
    extraction_meta: dict[str, Any] | None = None,
    version: int | None = Field(default=None, ge=1),
    review_cycle: int = Field(default=0, ge=0, le=20),
) -> DecideBuildReportOutput:
    """FastMCP tool wrapper for ``_decide_and_build_report``."""
    return _decide_and_build_report(
        invoice_id=invoice_id,
        effective=effective,
        discrepancies=discrepancies,
        erp_snapshot=erp_snapshot,
        extraction_meta=extraction_meta,
        version=version,
        review_cycle=review_cycle,
    )


@mcp.tool(
    name="val.persist_report_and_invalidate",
    description="Insight Reporter Tool: atomically save report & discrepancies in Postgres and bump Redis cache generation.",
)
def val_persist_report_and_invalidate(
    invoice_id: str = Field(min_length=1, max_length=128),
    version: int = Field(ge=1),
    recommendation: str = Field(min_length=1, max_length=64),
    report: dict[str, Any] = Field(...),
    json_path: str = Field(min_length=1, max_length=1024),
    html_path: str = Field(min_length=1, max_length=1024),
    review_cycle: int = Field(default=0, ge=0, le=20),
    reasons: list[str] = Field(default_factory=list, max_length=200),
    summary: str = Field(default="", max_length=16000),
    discrepancies: list[dict[str, Any]] = Field(default_factory=list, max_length=500),
    derived_vendor_id: str | None = Field(default=None, max_length=128),
) -> PersistReportOutput:
    """FastMCP tool wrapper for ``_persist_report_and_invalidate``."""
    return _persist_report_and_invalidate(
        invoice_id=invoice_id,
        version=version,
        review_cycle=review_cycle,
        recommendation=recommendation,
        reasons=reasons,
        summary=summary,
        report=report,
        json_path=json_path,
        html_path=html_path,
        discrepancies=discrepancies,
        derived_vendor_id=derived_vendor_id,
    )


@mcp.tool(
    name="val.record_human_decision",
    description="HITL Audit Tool: append human feedback/corrections and optionally finalize invoice decision.",
)
def val_record_human_decision(
    decision_id: str = Field(min_length=1, max_length=128),
    invoice_id: str = Field(min_length=1, max_length=128),
    action: str = Field(min_length=1, max_length=64),
    reviewer: str = Field(min_length=1, max_length=128),
    report_id: int | None = None,
    review_cycle: int = Field(default=0, ge=0, le=20),
    comment: str | None = Field(default=None, max_length=4000),
    corrections: list[dict[str, Any]] | None = Field(default=None, max_length=200),
    effective: dict[str, Any] | None = None,
    finalize: bool = False,
    final_decision: str | None = Field(default=None, max_length=64),
    final_decision_reason: str | None = Field(default=None, max_length=4000),
) -> RecordHumanDecisionOutput:
    """FastMCP tool wrapper for ``_record_human_decision``."""
    return _record_human_decision(
        decision_id=decision_id,
        invoice_id=invoice_id,
        action=action,
        reviewer=reviewer,
        report_id=report_id,
        review_cycle=review_cycle,
        comment=comment,
        corrections=corrections,
        effective=effective,
        finalize=finalize,
        final_decision=final_decision,
        final_decision_reason=final_decision_reason,
    )


# ---------------------------------------------------------------------------
# Read-Only MCP Resources (Sec 3.4 — shared across LangGraph & Google ADK)
# ---------------------------------------------------------------------------
def _resolve_validation_resource_local(uri: str) -> str | None:
    """Local fallback resolver for ``audit://*`` resources hosted on ``mcp-validation``."""
    clean = str(uri or "").strip()
    if clean == "audit://config/rules":
        return load_rules_local().model_dump_json(indent=2)
    if clean == "audit://config/pipeline":
        return load_pipeline_local().model_dump_json(indent=2)
    if clean.startswith("audit://invoices/"):
        rest = clean[len("audit://invoices/") :]
        parts = rest.split("/")
        if len(parts) == 1 and parts[0]:
            return resource_invoice_detail(parts[0])
        if len(parts) == 3 and parts[0] and parts[1] == "reports" and parts[2]:
            return resource_invoice_report(parts[0], parts[2])
    return None


register_local_resource_resolver(_resolve_validation_resource_local)


@mcp.resource("audit://config/rules", mime_type="application/json")
async def resource_rules_config() -> str:
    """Active config/rules.yaml validation policies and tolerances."""
    return load_rules_local().model_dump_json(indent=2)


@mcp.resource("audit://config/pipeline", mime_type="application/json")
async def resource_pipeline_config() -> str:
    """Active config/pipeline.yaml RAG, review, and validation thresholds."""
    return load_pipeline_local().model_dump_json(indent=2)


@mcp.resource("audit://invoices/{invoice_id}", mime_type="application/json")
def resource_invoice_detail(invoice_id: str) -> str:
    """Structured invoice detail (header, line items, latest report, feedback)."""
    detail = repo.get_invoice_detail(invoice_id)
    if detail is None:
        return json.dumps({"error": "invoice not found", "invoice_id": invoice_id})
    return json.dumps(detail, ensure_ascii=False, default=str)


@mcp.resource("audit://invoices/{invoice_id}/reports/{version}", mime_type="application/json")
def resource_invoice_report(invoice_id: str, version: str) -> str:
    """Structured JSON audit report for an invoice version."""
    try:
        ver_int = int(version)
    except ValueError:
        return json.dumps({"error": "version must be an integer", "version": version})
    row = repo.get_report(invoice_id, ver_int)
    if row is None:
        return json.dumps({"error": "report not found", "invoice_id": invoice_id, "version": ver_int})
    report_json = row.get("report_json")
    return json.dumps(report_json if report_json is not None else row, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Versioned Domain MCP Prompts (Dynamic Context Rendering via prompts_mod)
# ---------------------------------------------------------------------------
@mcp.prompt(
    name="persona://data_validator", description="System persona prompt from config/personas/data_validator.yaml"
)
async def prompt_persona_data_validator() -> str:
    """Return the ``data_validator`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("data_validator")


@mcp.prompt(
    name="persona://business_validator",
    description="System persona prompt from config/personas/business_validator.yaml",
)
async def prompt_persona_business_validator() -> str:
    """Return the ``business_validator`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("business_validator")


@mcp.prompt(
    name="persona://report_summarizer",
    description="System persona prompt from config/personas/report_summarizer.yaml",
)
async def prompt_persona_report_summarizer() -> str:
    """Return the ``report_summarizer`` system persona prompt loaded from local config."""
    return prompts_mod.persona_local("report_summarizer")


@mcp.prompt(
    name="template://data_validation",
    description="Render prompts/data_validation.md with dynamic rules, findings, invoice JSON, and text.",
)
async def prompt_template_data_validation(
    rules_summary: str,
    deterministic_findings: str,
    invoice_json: str,
    english_text: str,
    allowed_actions: str,
    max_findings: str,
) -> str:
    """Render the ``data_validation`` prompt template with rules, findings, invoice JSON, and text."""
    return prompts_mod.render_local(
        "data_validation",
        rules_summary=rules_summary,
        deterministic_findings=deterministic_findings,
        invoice_json=invoice_json,
        english_text=english_text,
        allowed_actions=allowed_actions,
        max_findings=max_findings,
    )


@mcp.prompt(
    name="template://business_validation",
    description="Render prompts/business_validation.md with dynamic tolerances, findings, invoice, and ERP snapshot.",
)
async def prompt_template_business_validation(
    tolerances_summary: str,
    deterministic_findings: str,
    invoice_json: str,
    erp_snapshot_json: str,
    allowed_actions: str,
    max_findings: str,
) -> str:
    """Render the ``business_validation`` prompt template with tolerances, findings, and ERP snapshot."""
    return prompts_mod.render_local(
        "business_validation",
        tolerances_summary=tolerances_summary,
        deterministic_findings=deterministic_findings,
        invoice_json=invoice_json,
        erp_snapshot_json=erp_snapshot_json,
        allowed_actions=allowed_actions,
        max_findings=max_findings,
    )


@mcp.prompt(
    name="template://report_summary",
    description="Render prompts/report_summary.md with dynamic invoice metadata, recommendation, and discrepancies.",
)
async def prompt_template_report_summary(
    invoice_no: str,
    vendor_name: str,
    recommendation: str,
    reasons: str,
    discrepancies: str,
) -> str:
    """Render the ``report_summary`` prompt template with invoice metadata, recommendation, and findings."""
    return prompts_mod.render_local(
        "report_summary",
        invoice_no=invoice_no,
        vendor_name=vendor_name,
        recommendation=recommendation,
        reasons=reasons,
        discrepancies=discrepancies,
    )


# Register local handlers for zero-regression fallback
for _name, _fn in (
    ("val.apply_human_corrections", _apply_human_corrections),
    ("val.check_invoice_data", _check_invoice_data),
    ("val.lookup_erp_records", _lookup_erp_records),
    ("val.validate_against_erp", _validate_against_erp),
    ("val.decide_and_build_report", _decide_and_build_report),
    ("val.persist_report_and_invalidate", _persist_report_and_invalidate),
    ("val.record_human_decision", _record_human_decision),
):
    register_local_handler(_name, _fn)
