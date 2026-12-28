"""Audit Dashboard: invoice status summary and document intake."""
from __future__ import annotations

import streamlit as st

from lib import api, db, views
from lib.logging_utils import get_logger

log = get_logger("dashboard")

st.set_page_config(page_title="Audit Dashboard · AI Invoice Auditor", layout="wide")
views.apply_theme()

st.session_state.setdefault("uploader_key", 0)
st.session_state.setdefault("upload_results", [])

# ---- Application & Page Header ----
views.page_header(
    "Audit Dashboard",
    "Upload incoming invoices and monitor real-time counts across every stage of your audit workflow.",
)

# ---- Audit Summary (2x3 Status Grid) ----
counts = db.status_counts()
total_invoices = sum(counts.values())
with st.container(border=True):
    hdr_left, hdr_right = st.columns([4, 1.5], gap="small", vertical_alignment="center")
    with hdr_left:
        st.markdown("##### Audit Summary")
        st.caption("Live invoice counts grouped by workflow stage and outcome.")
    with hdr_right:
        st.markdown(
            f'<div style="text-align:right;"><span class="summary-total-pill">'
            f"Total Invoices · {total_invoices}</span></div>",
            unsafe_allow_html=True,
        )

    views.status_summary_grid(counts)

# ---- Invoice Intake & Upload Section ----
with st.expander("Upload New Invoices", expanded=True):
    up_left, up_right = st.columns([3, 1], gap="medium", vertical_alignment="bottom")
    with up_left:
        st.caption(
            "Accepted formats: .pdf, .docx, .png, .txt invoices and optional companion .json metadata "
            "(up to 50 MB per file)."
        )
        uploads = st.file_uploader(
            "Select invoice documents (.pdf, .docx, .png, .txt) and metadata (.json)",
            type=["pdf", "docx", "png", "txt", "json"],
            accept_multiple_files=True,
            key=f"invoice_uploader_{st.session_state['uploader_key']}",
        )
    with up_right:
        send_clicked = st.button(
            "Submit",
            disabled=not uploads,
            type="primary",
            width="stretch",
        )
        refresh_clicked = st.button("Refresh", width="stretch")

    if refresh_clicked:
        st.session_state["uploader_key"] += 1
        st.session_state["upload_results"] = []
        st.rerun()

    if send_clicked:
        results = []
        # Upload metadata .json files first so incoming invoices link cleanly on first pass
        for f in sorted(uploads, key=lambda u: not u.name.lower().endswith(".json")):
            try:
                res = api.upload(f.name, f.getvalue())
                results.append({"ok": True, "name": f.name, "detail": f"incoming/{res['stored_as']}"})
            except api.AgentError as exc:
                results.append({"ok": False, "name": f.name, "detail": exc.detail})
        ok_count = sum(1 for r in results if r["ok"])
        log.info(
            "event=upload_batch total=%d succeeded=%d failed=%d",
            len(results), ok_count, len(results) - ok_count,
        )
        st.session_state["upload_results"] = results

    if st.session_state["upload_results"]:
        views.upload_results_panel(st.session_state["upload_results"])
