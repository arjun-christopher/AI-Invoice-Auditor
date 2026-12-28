"""Document Explorer: complete end-to-end dossier for any invoice."""
from __future__ import annotations

import streamlit as st

from lib import api, db, views
from lib.logging_utils import get_logger

log = get_logger("documents")

st.set_page_config(page_title="Document Explorer · AI Invoice Auditor", layout="wide")
views.apply_theme()

# ---- Application & Page Header ----
views.page_header(
    "Document Explorer",
    "Inspect any processed invoice end to end—including original files, report versions, and audit history—or trigger re-validation.",
)

choices = db.invoice_choices()
if choices.empty:
    with st.container(border=True):
        st.info("No invoices have been processed yet. Upload files from the Audit Dashboard to get started.")
    st.stop()

def _document_label(row: dict) -> str:
    """Format an invoice row for the selector dropdown with reference, vendor, status, and timestamp."""
    parts = [str(row.get("invoice_no") or row.get("file_name") or row.get("invoice_id") or "-")]
    vendor = str(row.get("vendor_name") or "").strip()
    if vendor:
        parts.append(vendor)
    parts.append(views.format_status(row.get("status")))
    ts = views.format_detected_at(row.get("detected_at"))
    if ts:
        parts.append(ts)
    return " · ".join(parts)


# ---- Invoice Selector Toolbar ----
invoice_id = views.invoice_selector(
    choices,
    title="Invoice Dossier",
    select_label="Select an invoice",
    key_prefix="documents_dossier",
    label_fn=_document_label,
)
if invoice_id is None:
    st.stop()

inv = db.invoice(invoice_id)
if inv is None:
    st.stop()

reports = db.reports(invoice_id)

# ---- Status & Financial Summary Strip ----
with st.container(border=True):
    c1, c2, c3, c4 = st.columns(4, gap="small")
    c1.markdown(f"Status  \n### {views.status_badge(inv.get('status'))}")
    c2.markdown(f"System Recommendation  \n### {views.status_badge(inv.get('system_recommendation'))}")
    c3.metric("Total Amount", f"{inv.get('total_amount') or '-'} {inv.get('currency') or ''}".strip())
    c4.metric("Search Index", views.format_status(inv.get("index_status")))
    if inv.get("final_decision_reason"):
        st.caption(f"Decision note: {inv['final_decision_reason']}")
    if inv.get("error_message"):
        st.error(f"{views.format_status(inv.get('status'))} at step {inv.get('error_step')}: {inv['error_message']}")
    if reports:
        views.guardrail_alert_banner(reports[0])

# ---- End-to-End Dossier Tabs ----
tab_reports, tab_doc_data, tab_trail = st.tabs(["Reports", "Document & Parsed Data", "Audit Trail"])

with tab_reports:
    if not reports:
        st.info("No report yet (the invoice failed before validation or is still being processed).")
    for i, report in enumerate(reports):
        with st.expander(
            f"Report v{report['version']} · {views.format_status(report.get('system_recommendation'))} · "
            f"{report['created_at']:%Y-%m-%d %H:%M}",
            expanded=i == 0,
        ):
            views.report_block(invoice_id, report, view="document")

with tab_doc_data:
    col_doc, col_data = st.columns([1, 1], gap="medium", vertical_alignment="top")
    with col_doc:
        views.document_viewer(inv, compact=True)
    with col_data:
        views.extracted_fields(inv, header_cols=2)

with tab_trail:
    views.feedback_history(invoice_id)

# ---- Re-Validation Action Card ----
if inv["status"] in ("approved", "rejected", "auto_rejected", "validation_error"):
    with st.container(border=True):
        st.markdown("##### Re-Validate Invoice")
        st.caption("Re-runs data and ERP checks without repeating OCR or translation, then queues a new review.")
        live_kw = views.live_input_kwargs()
        f_who, f_why, f_submit = st.columns([2, 3, 1], gap="medium", vertical_alignment="bottom")
        with f_who:
            who = st.text_input(
                "Reviewer name *",
                placeholder="Enter your name",
                key=f"revalidate_reviewer_{invoice_id}",
                **live_kw,
            ).strip()
        with f_why:
            why = st.text_input(
                "Reason *",
                placeholder="e.g. ERP purchase order updated",
                key=f"revalidate_reason_{invoice_id}",
                **live_kw,
            ).strip()
        can_revalidate = bool(who and why)
        with f_submit:
            submitted = st.button(
                "Re-validate",
                type="primary",
                disabled=not can_revalidate,
                width="stretch",
                key=f"revalidate_submit_{invoice_id}",
            )
        if not can_revalidate:
            st.caption("Enter both reviewer name and reason to enable re-validation.")

        if submitted:
            try:
                with st.spinner("Re-validating..."):
                    res = api.revalidate(invoice_id, requested_by=who, reason=why)
                log.info(
                    "event=revalidate_submitted invoice_id=%s reviewer=%s awaiting_review=%s status=%s",
                    invoice_id, who, res.get("awaiting_review"), res.get("status"),
                )
                st.success(
                    "Done. "
                    + (
                        "Waiting for review on the Review page."
                        if res.get("awaiting_review")
                        else f"Status: {views.format_status(res.get('status'))}"
                    )
                )
            except api.AgentError as exc:
                log.warning("event=revalidate_failed invoice_id=%s reviewer=%s detail=%s",
                            invoice_id, who, exc.detail)
                st.error(exc.detail)
