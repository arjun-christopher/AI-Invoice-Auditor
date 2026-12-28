"""Human-in-the-loop review queue.

Pick an invoice waiting for a decision -> inspect the document, extracted data,
and validation report -> Approve / Reject, or correct values and send it back
for re-validation ("Manual review"). Corrections are stored as NEW rows in
human_feedback; the extracted values are never overwritten.
"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from lib import api, db, views
from lib.logging_utils import get_logger

log = get_logger("review")

st.set_page_config(page_title="Review Queue · AI Invoice Auditor", layout="wide")
views.apply_theme()

# ---- Application & Page Header ----
views.page_header(
    "Review Queue",
    "Inspect flagged invoices, correct extracted fields, and record auditable approval or rejection decisions.",
)

# ---- Active Review Queue Selector ----
queue = db.awaiting_review()
if queue.empty:
    with st.container(border=True):
        st.info("All caught up — nothing is waiting for review.")
    st.stop()

def _review_label(row: dict) -> str:
    """Build a concise selector label combining invoice reference, vendor, and total amount."""
    inv_ref = row.get("invoice_no") or row.get("file_name") or "(no number)"
    vendor = row.get("vendor_name") or "?"
    amt = f"{row.get('total_amount') or '-'} {row.get('currency') or ''}".strip()
    return f"{inv_ref} · {vendor} · {amt}"


invoice_id = views.invoice_selector(
    queue,
    title="Pending Queue",
    select_label="Select an invoice to review",
    key_prefix="review_queue",
    label_fn=_review_label,
)
if invoice_id is None:
    st.stop()

review = api.pending_review(invoice_id)
inv = db.invoice(invoice_id)
if review is None or inv is None:
    st.warning("This invoice is no longer waiting for a decision. Refresh the page.")
    st.stop()

reports = db.reports(invoice_id)

# ---- Summary Strip & Cycle Limit Alert ----
with st.container(border=True):
    c1, c2, c3, c4 = st.columns(4, gap="small")
    c1.markdown(f"System Recommendation  \n### {views.status_badge(review.get('system_recommendation'))}")
    c2.metric("Discrepancies", review["discrepancy_count"])
    c3.metric("Review Cycle", f"{review['review_cycle']} / {review['max_review_cycles']}")
    c4.metric("Source Language", views.format_language(inv.get("source_language")))
    if review["review_cycle"] >= review["max_review_cycles"]:
        st.error("Review limit reached: another 'Manual review' will AUTO-REJECT this invoice.")
    if reports:
        views.guardrail_alert_banner(reports[0])

# ---- Inspection & Correction Workspace ----
tab_report, tab_doc_fix, tab_history = st.tabs(["Report", "Document & Correct Values", "Audit History"])

with tab_report:
    if reports:
        views.report_block(invoice_id, reports[0])
    else:
        with st.container(border=True):
            st.info("No validation report is available for this invoice yet.")

corrections: list[dict] = []
with tab_doc_fix:
    col_doc, col_fix = st.columns([1, 1], gap="medium", vertical_alignment="top")

    with col_doc:
        views.document_viewer(inv, compact=True)

    with col_fix:
        effective = (reports[0].get("report_json") or {}).get("invoice", {}) if reports else {}
        header = effective.get("header", {})

        with st.container(border=True):
            st.markdown("##### Correct Values")
            st.caption(
                "Update only the fields that need correction. Values reflect the latest validation run "
                "(original extraction plus prior corrections) and are submitted with 'Manual review'."
            )
            st.markdown("**Header Fields**")
            cols = st.columns(2, gap="small")
            for i, field in enumerate(
                [
                    "invoice_no",
                    "invoice_date",
                    "due_date",
                    "po_number",
                    "vendor_id",
                    "vendor_name",
                    "currency",
                    "subtotal",
                    "tax_amount",
                    "total_amount",
                ]
            ):
                current = "" if header.get(field) is None else str(header.get(field))
                new = cols[i % 2].text_input(field, current, key=f"h-{invoice_id}-{field}")
                if new.strip() != current:
                    corrections.append({"field_path": f"header.{field}", "corrected_value": new.strip() or None})

        lines = pd.DataFrame(effective.get("line_items", []))
        if not lines.empty:
            with st.container(border=True):
                st.markdown("**Line Items** (edit cells directly)")
                editable = ["item_code", "description", "qty", "unit_price", "total"]
                lines = lines[["line_no", *editable]].astype({c: "string" for c in editable})
                edited = st.data_editor(
                    lines,
                    disabled=["line_no"],
                    hide_index=True,
                    width="stretch",
                    key=f"lines-{invoice_id}",
                )
                # Diff each edited cell against the pre-edit snapshot to emit targeted corrections
                for (_, before), (_, after) in zip(lines.iterrows(), edited.iterrows(), strict=True):
                    for col in editable:
                        old = "" if pd.isna(before[col]) else str(before[col])
                        new = "" if pd.isna(after[col]) else str(after[col]).strip()
                        if new != old:
                            corrections.append(
                                {
                                    "field_path": f"line_items[{int(before['line_no'])}].{col}",
                                    "corrected_value": new or None,
                                }
                            )
        if corrections:
            st.info(
                f"{len(corrections)} correction(s) staged for 'Manual review': "
                + ", ".join(c["field_path"] for c in corrections)
            )

        with st.expander("Original Parsed Data (read-only)", expanded=False):
            views.extracted_fields(inv, header_cols=2)

with tab_history:
    views.feedback_history(invoice_id)

# ---- Decision Sign-Off Desk ----
with st.container(border=True):
    st.markdown("##### Decision & Audit Sign-Off")
    st.caption(
        "All approvals, rejections, and field corrections are permanently recorded under your reviewer name."
    )
    d_left, d_right = st.columns([3, 2], gap="large", vertical_alignment="top")
    with d_left:
        reviewer = st.text_input(
            "Reviewer name *",
            placeholder="Enter your name to sign off",
            key="reviewer",
        ).strip()
        comment = st.text_area(
            "Decision comment (optional)",
            placeholder="Add audit notes or reasoning for this decision...",
            height=96,
        )
    with d_right:
        st.markdown("**Sign-Off Actions**")
        b1, b2 = st.columns(2)
        action = None
        if b1.button("Approve", type="primary", disabled=not reviewer, width="stretch"):
            action = "approve"
        if b2.button("Reject", disabled=not reviewer, width="stretch"):
            action = "reject"
        if st.button(
            "Manual review (save corrections & re-validate)",
            disabled=not reviewer,
            width="stretch",
        ):
            action = "manual_review"
        if not reviewer:
            st.caption("Enter your reviewer name to enable sign-off actions.")

    if action == "approve" and corrections:
        st.warning("Corrections are ignored on Approve. Use 'Manual review' to apply them.")

if action:
    try:
        with st.spinner("Submitting... (manual review re-runs ERP validation and writes a new report)"):
            result = api.submit_decision(
                invoice_id,
                action=action,
                reviewer=reviewer,
                comment=comment,
                corrections=corrections if action == "manual_review" else [],
            )
        log.info(
            "event=decision_submitted invoice_id=%s action=%s reviewer=%s corrections=%d awaiting_review=%s final=%s",
            invoice_id, action, reviewer, len(corrections) if action == "manual_review" else 0,
            result.get("awaiting_review"), result.get("final_decision"),
        )
        if result.get("awaiting_review"):
            st.success("Re-validated. A new report is waiting for review.")
        else:
            st.success(f"Final decision: {result.get('final_decision')} (index: {result.get('index_status')})")
        st.rerun()
    except api.AgentError as exc:
        log.warning("event=decision_failed invoice_id=%s action=%s reviewer=%s detail=%s",
                    invoice_id, action, reviewer, exc.detail)
        st.error(f"The agent rejected the request: {exc.detail}")
