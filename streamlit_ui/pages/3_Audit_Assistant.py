"""Audit Assistant: natural-language Q&A over processed invoices."""
from __future__ import annotations

import streamlit as st

from lib import api, views
from lib.logging_utils import get_logger

log = get_logger("assistant")

st.set_page_config(page_title="Audit Assistant · AI Invoice Auditor", layout="wide")
views.apply_theme()

st.session_state.setdefault("history", [])
st.session_state.setdefault("pending_query", None)


def _commit_pending_if_done() -> views.QueryJob | None:
    """Move a finished background query into conversation history; return job if still running."""
    job: views.QueryJob | None = st.session_state.get("pending_query")
    if job is None:
        return None
    if job.cancelled:
        st.session_state["pending_query"] = None
        return None
    if not job.done.is_set():
        return job
    answer, meta, error = job.result()
    if error:
        log.warning("event=query_failed error=%s", str(error)[:160])
        st.session_state.history.append({"role": "assistant", "error": error})
    else:
        log.info("event=query_completed source=%s trace_id=%s", meta or "unknown", job.trace_id or "-")
        blocked = job.guardrail_blocked
        if blocked and st.session_state.history and st.session_state.history[-1].get("role") == "user":
            st.session_state.history[-1]["guardrail_blocked"] = True
        st.session_state.history.append(
            {
                "role": "assistant",
                "content": answer or "No answer available.",
                "meta": meta,
                "trace_id": job.trace_id,
                "guardrail_blocked": blocked,
            }
        )
    st.session_state["pending_query"] = None
    return None


# ---- Sidebar: Search Filters & Index Maintenance ----
with st.sidebar:
    st.markdown("### Search Filters")
    with st.container(border=True):
        invoice_id = st.text_input("Invoice ID (optional)", placeholder="Filter by specific invoice ID")
        vendor = st.text_input("Vendor Name (optional)", placeholder="Exact vendor name")
        if st.button("Clear Conversation", width="stretch"):
            pending = st.session_state.get("pending_query")
            if pending is not None:
                pending.cancel()
            st.session_state["pending_query"] = None
            st.session_state.history = []

    with st.expander("Search Index", expanded=False):
        try:
            stats = api.index_stats()
            st.metric("Indexed Chunks", stats.get("points", 0))
            st.caption(f"Collection: `{stats.get('collection', 'invoices')}` · derived from PostgreSQL.")
        except api.AgentError as exc:
            st.error(exc.detail)
        if st.button("Rebuild Search Index", width="stretch"):
            with st.spinner("Rebuilding search index..."):
                try:
                    res = api.reindex()
                    log.info(
                        "event=reindex_completed requested=%s indexed=%s failed=%d",
                        res.get("requested"), res.get("indexed"), len(res.get("failed") or []),
                    )
                    st.json(res)
                except api.AgentError as exc:
                    log.warning("event=reindex_failed detail=%s", exc.detail)
                    st.error(exc.detail)

# ---- Application & Page Header ----
views.page_header(
    "Audit Assistant",
    "Ask natural-language questions about processed invoices, vendor totals, and discrepancies backed by verified audit data.",
)

# Reconcile any background query that finished while the user switched away or on a previous tick
pending_job = _commit_pending_if_done()

# ---- Conversation History ----
for turn in st.session_state.history:
    role = turn.get("role", "assistant")
    with st.chat_message(role, avatar=views.chat_avatar(role)):
        if turn.get("error"):
            st.error(turn["error"])
        else:
            st.markdown(turn.get("content", ""))
            if turn.get("meta"):
                st.caption(turn["meta"])

# ---- In-Flight Background Query Status (auto-updates until complete) ----
if pending_job is not None:

    @st.fragment(run_every=0.4)
    def _poll_pending_query() -> None:
        still_running = _commit_pending_if_done()
        if still_running is None:
            st.rerun(scope="app")
            return
        with st.chat_message("assistant", avatar=views.chat_avatar("assistant")):
            st.markdown(views.processing_indicator_html(still_running.status_text), unsafe_allow_html=True)

    _poll_pending_query()

# ---- Chat Input & Background Query Dispatch ----
question = st.chat_input(
    "Ask a question about your invoices...",
    disabled=pending_job is not None,
)
if question and pending_job is None:
    prior_history = [
        {"role": str(t["role"]), "content": str(t["content"])[:4000]}
        for t in st.session_state.history
        if t.get("role") in ("user", "assistant")
        and t.get("content")
        and not t.get("error")
        and not t.get("guardrail_blocked")
    ][-10:]
    log.info(
        "event=query_dispatched chars=%d history_turns=%d has_invoice_filter=%s has_vendor_filter=%s",
        len(question), len(prior_history), bool(invoice_id.strip()), bool(vendor.strip()),
    )
    st.session_state.history.append({"role": "user", "content": question})
    job = views.start_query_job(
        question,
        invoice_id=invoice_id.strip() or None,
        vendor=vendor.strip() or None,
        history=prior_history or None,
    )
    st.session_state["pending_query"] = job
    # Brief grace wait so instant/cached replies render immediately without a spinner flash
    job.done.wait(timeout=0.05)
    _commit_pending_if_done()
    st.rerun()
