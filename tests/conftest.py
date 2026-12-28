"""Test harness: the REAL compiled graph and the REAL validation / reporting /
chunking code, with fakes only for the outside world (Postgres repository,
ERP HTTP, Bedrock, Redis) and an in-memory Qdrant.

Run:  pip install -r core_agents/requirements.txt pytest && pytest -q
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.update(
    POSTGRES_DB="test",
    AGENT_DB_USER="a",
    AGENT_DB_PASSWORD="p",
    READER_DB_USER="r",
    READER_DB_PASSWORD="p",
    AWS_REGION_NAME="us-east-1",
    LLM_REASONING_MODEL="fake",
    LLM_TRANSLATION_MODEL="fake",
    LLM_RAG_MODEL="fake",
    LLM_FAST_MODEL="fake",
    EMBEDDING_MODEL="fake",
    EMBEDDING_DIM="8",
    QDRANT_URL=":memory:",
    CONFIG_DIR=str(ROOT / "config"),
    PROMPTS_DIR=str(ROOT / "prompts"),
)

from langgraph.checkpoint.memory import InMemorySaver

from config.config import get_settings
from core_agents.domain import ExtractedInvoice, ExtractionResult, StoredCorrection

PO = {
    "po_number": "PO-1004",
    "vendor_id": "VEND-004",
    "line_items": [
        {
            "line_no": 1,
            "item_code": "SKU-301",
            "description": "Transportkisten",
            "qty": "40",
            "unit_price": "25.00",
            "currency": "EUR",
        },
        {
            "line_no": 2,
            "item_code": "SKU-302",
            "description": "Sicherheitswesten",
            "qty": "60",
            "unit_price": "10.00",
            "currency": "EUR",
        },
    ],
}
VENDOR = {"vendor_id": "VEND-004", "vendor_name": "HafenLogistik GmbH", "country": "Germany", "currency": "EUR"}
SKUS = {"SKU-301": {"item_code": "SKU-301", "gst_rate": "10"}, "SKU-302": {"item_code": "SKU-302", "gst_rate": "10"}}

CLEAN_INVOICE = {
    "header": {
        "invoice_no": "RE-2025-004",
        "invoice_date": "2025-05-02",
        "po_number": "PO-1004",
        "vendor_name": "HafenLogistik GmbH",
        "currency": "EUR",
        "subtotal": "1600.00",
        "tax_amount": "160.00",
        "total_amount": "1760.00",
    },
    "line_items": [
        {
            "line_no": 1,
            "item_code": "SKU-301",
            "description": "Transport crates",
            "qty": "40",
            "unit_price": "25.00",
            "total": "1000.00",
        },
        {
            "line_no": 2,
            "item_code": "SKU-302",
            "description": "Safety vests",
            "qty": "60",
            "unit_price": "10.00",
            "total": "600.00",
        },
    ],
    "extras": {},
}


class FakeErp:
    """In-memory stub for ``ErpClient`` returning static PO, vendor, and SKU fixtures.

    Set ``FakeErp.down = True`` in a test to simulate ERP connectivity failures by
    raising ``ErpUnavailableError`` on every lookup.
    """

    down = False

    def __init__(self, *a, **kw):
        """Accept arbitrary constructor arguments matching ``ErpClient``."""

    def __enter__(self):
        """Enter the context manager and return this fake client instance."""
        return self

    def __exit__(self, *exc):
        """Exit the context manager without suppressing exceptions."""
        return False

    def _check(self):
        """Raise ``ErpUnavailableError`` when ``FakeErp.down`` is enabled."""
        if FakeErp.down:
            from integrations.erp_client import ErpUnavailableError

            raise ErpUnavailableError("mock-erp unavailable")

    def get_po(self, po):
        """Return the fixture purchase order for ``PO-1004``, or ``None`` otherwise."""
        self._check()
        return PO if po == "PO-1004" else None

    def get_vendor(self, vid):
        """Return the fixture vendor record for ``VEND-004``, or ``None`` otherwise."""
        self._check()
        return VENDOR if vid == "VEND-004" else None

    def get_sku(self, code):
        """Return the fixture SKU metadata dict for ``code``, or ``None`` if unknown."""
        self._check()
        return SKUS.get(code)


class FakeRepo:
    """Thread-safe in-memory substitute for PostgreSQL repository functions in ``integrations.repositories``.

    Stores invoices, file events, validation reports, reviewer feedback, email ingestion
    records, and IMAP folder watermarks in Python dicts and lists protected by an ``RLock``.
    """

    def __init__(self) -> None:
        """Initialize empty in-memory tables and the reentrant lock."""
        self._lock = threading.RLock()
        self.invoices: dict[str, dict] = {}
        self.events: list[dict] = []
        self.reports: list[dict] = []
        self.feedback: list[dict] = []
        self.email_messages: dict[str, dict] = {}
        self.email_watermarks: dict[tuple[str, str], dict] = {}

    def record_file_event(self, **kw):
        """Append a file-lifecycle audit event dictionary to ``self.events``."""
        with self._lock:
            self.events.append(kw)

    def find_active_by_checksum(self, checksum):
        """Return metadata for the first non-failed invoice matching ``checksum``, or ``None``."""
        with self._lock:
            for inv in self.invoices.values():
                if inv["checksum"] == checksum and inv["status"] != "failed":
                    return {"invoice_id": inv["invoice_id"], "status": inv["status"], "file_path": inv["path"]}
            return None

    def find_active_checksums_batch(self, checksums):
        """Map each matching non-failed checksum in ``checksums`` to its invoice summary dict."""
        out = {}
        with self._lock:
            wanted = set(checksums or ())
            for inv in self.invoices.values():
                if inv["checksum"] in wanted and inv["status"] != "failed":
                    out[inv["checksum"]] = {
                        "file_checksum": inv["checksum"],
                        "invoice_id": inv["invoice_id"],
                        "status": inv["status"],
                        "file_path": inv["path"],
                    }
        return out

    def ensure_email_schema(self):
        """No-op stand-in for creating email tracking tables in PostgreSQL."""
        return

    def get_email_record(self, source_id, message_id=None):
        """Look up an email record by ``source_id``, falling back to terminal ``message_id`` matches."""
        with self._lock:
            if source_id in self.email_messages:
                return dict(self.email_messages[source_id])
            if message_id:
                for rec in self.email_messages.values():
                    if rec.get("message_id") == message_id and rec.get("status") in (
                        "processed",
                        "duplicate",
                        "discarded",
                    ):
                        return dict(rec)
            return None

    def get_email_records_batch(self, source_ids, message_ids=None):
        """Return ``(by_source_id, by_message_id)`` dicts for batch email idempotency checks."""
        by_src = {}
        by_mid = {}
        with self._lock:
            for sid in source_ids or ():
                if sid in self.email_messages:
                    by_src[sid] = dict(self.email_messages[sid])
            mids = set(message_ids or ())
            if mids:
                for rec in self.email_messages.values():
                    if rec.get("message_id") in mids and rec.get("status") in ("processed", "duplicate", "discarded"):
                        by_mid[rec["message_id"]] = dict(rec)
        return by_src, by_mid

    def record_email_outcome(self, **kw):
        """Upsert an email ingestion outcome, incrementing attempts and escalating retries.

        When ``status == "transient_error"`` reaches ``max_retries``, transitions status
        to ``"retry_exhausted"`` and clears ``next_retry_at``. Returns a copy of the row.
        """
        with self._lock:
            sid = kw["source_id"]
            prev = self.email_messages.get(sid)
            attempts = (int(prev.get("attempt_count", 0)) + 1) if prev else 1
            status = kw["status"]
            next_retry = kw.get("next_retry_at")
            max_retries = int(kw.get("max_retries", 5))
            if status == "transient_error" and attempts >= max_retries:
                status = "retry_exhausted"
                next_retry = None
            rec = {
                "id": prev["id"] if prev else (len(self.email_messages) + 1),
                "provider": kw.get("provider", "imap"),
                "account_id": kw.get("account_id", "default"),
                "source_id": sid,
                "message_id": kw.get("message_id"),
                "uid": kw.get("uid"),
                "folder": kw.get("folder"),
                "sender": kw.get("sender"),
                "subject": kw.get("subject"),
                "received_at": kw.get("received_at"),
                "status": status,
                "discard_reason": kw.get("discard_reason"),
                "saved_checksums": list(kw.get("saved_checksums") or []),
                "saved_paths": list(kw.get("saved_paths") or []),
                "duplicate_checksums": list(kw.get("duplicate_checksums") or []),
                "attempt_count": attempts,
                "last_error_code": kw.get("error_code"),
                "last_error_message": kw.get("error_message"),
                "next_retry_at": next_retry,
                "acknowledged_at": prev.get("acknowledged_at") if prev else None,
            }
            self.email_messages[sid] = rec
            return dict(rec)

    def mark_email_acknowledged(self, source_id):
        """Set ``acknowledged_at`` to the current UTC timestamp for ``source_id`` if present."""
        with self._lock:
            if source_id in self.email_messages:
                self.email_messages[source_id]["acknowledged_at"] = datetime.now(UTC)

    def list_email_messages(self, *, status=None, account_id=None, limit=50, offset=0):
        """Return paginated email records in reverse insertion order, optionally filtered."""
        with self._lock:
            rows = list(self.email_messages.values())
            if status:
                rows = [r for r in rows if r["status"] == status]
            if account_id:
                rows = [r for r in rows if r["account_id"] == account_id]
            rows.reverse()
            return [dict(r) for r in rows[offset : offset + limit]]

    def reset_email_for_retry(self, source_id):
        """Reset a ``transient_error`` or ``retry_exhausted`` record for immediate retry.

        Returns the updated record copy, or ``None`` if the record is missing or not retryable.
        """
        with self._lock:
            rec = self.email_messages.get(source_id)
            if not rec or rec["status"] not in ("transient_error", "retry_exhausted"):
                return None
            rec["status"] = "transient_error"
            rec["attempt_count"] = 0
            rec["next_retry_at"] = datetime.now(UTC)
            rec["last_error_code"] = None
            rec["last_error_message"] = None
            return dict(rec)

    def get_email_watermark(self, account_id, folder):
        """Return a copy of the stored IMAP watermark for ``(account_id, folder)``, or ``None``."""
        with self._lock:
            wm = self.email_watermarks.get((account_id, folder))
            return dict(wm) if wm else None

    def upsert_email_watermark(self, *, account_id, folder, uidvalidity, last_uid, fetched_delta=0, processed_delta=0):
        """Persist an IMAP folder watermark, preserving monotonic ``last_uid`` within the same ``uidvalidity``.

        Resets ``last_uid`` and counters when ``uidvalidity`` changes or no prior watermark exists.
        """
        with self._lock:
            key = (account_id, folder)
            prev = self.email_watermarks.get(key)
            if prev and prev["uidvalidity"] == uidvalidity:
                new_uid = max(int(prev["last_uid"]), int(last_uid))
                tf = int(prev["total_fetched"]) + int(fetched_delta)
                tp = int(prev["total_processed"]) + int(processed_delta)
            else:
                new_uid = int(last_uid)
                tf = int(fetched_delta)
                tp = int(processed_delta)
            self.email_watermarks[key] = {
                "account_id": account_id,
                "folder": folder,
                "uidvalidity": uidvalidity,
                "last_uid": new_uid,
                "total_fetched": tf,
                "total_processed": tp,
            }

    def insert_ingested_invoice(self, state):
        """Store an extracted invoice record from the ingestion graph state."""
        self.invoices[state["invoice_id"]] = {
            "invoice_id": state["invoice_id"],
            "checksum": state["file"]["checksum"],
            "path": state["file"]["path"],
            "status": "extracted",
            "thread": state["graph_thread_id"],
            "extracted": state["extracted"],
            "english_text": state["english_text"],
            "source_language": state["source_language"],
            "translation_confidence": state.get("translation_confidence"),
            "metadata": state.get("email_metadata"),
        }

    def insert_failed_invoice(self, state):
        """Store a minimal failed-invoice record keyed by ``state['invoice_id']``."""
        self.invoices[state["invoice_id"]] = {
            "invoice_id": state["invoice_id"],
            "status": "failed",
            "checksum": state["file"].get("checksum"),
            "path": state["file"]["path"],
        }

    def update_file_path(self, invoice_id, new_path):
        """Update the stored file path after moving an invoice file between directories."""
        self.invoices[invoice_id]["path"] = new_path

    def load_invoice_for_validation(self, invoice_id):
        """Return the extracted payload and metadata required by the validation workflow."""
        inv = self.invoices[invoice_id]
        return {
            "extracted": inv["extracted"],
            "english_text": inv["english_text"],
            "source_language": inv["source_language"],
            "translation_confidence": inv["translation_confidence"],
            "ocr_confidence": None,
            "extraction_method": "pdfplumber",
            "status": inv["status"],
        }

    def list_corrections(self, invoice_id):
        """Return ``StoredCorrection`` objects for all field-level corrections on ``invoice_id``."""
        return [
            StoredCorrection(
                field_path=f["field_path"],
                corrected_value=f["corrected_value"],
                review_cycle=f["review_cycle"],
                reviewer=f["reviewer"],
                created_at=datetime.now(UTC),
            )
            for f in self.feedback
            if f["invoice_id"] == invoice_id and f.get("field_path")
        ]

    def next_report_version(self, invoice_id):
        """Return the next 1-based report version number for ``invoice_id``."""
        return 1 + sum(1 for r in self.reports if r["invoice_id"] == invoice_id)

    def save_report(self, **kw):
        """Append a validation report, set invoice status to ``awaiting_review``, and return report ID."""
        self.reports.append(kw)
        self.invoices[kw["invoice_id"]]["status"] = "awaiting_review"
        return len(self.reports)

    def insert_human_feedback(self, **kw):
        """Record a reviewer submission row plus one feedback entry per field correction."""
        self.feedback.append({**kw, "field_path": None, "corrected_value": None})
        for c in kw["corrections"]:
            self.feedback.append(
                {
                    "invoice_id": kw["invoice_id"],
                    "field_path": c["field_path"],
                    "corrected_value": c["corrected_value"],
                    "review_cycle": kw["review_cycle"],
                    "reviewer": kw["reviewer"],
                }
            )

    def set_final_decision(self, *, invoice_id, decision, reason):
        """Persist the final HITL decision and reason onto the stored invoice record."""
        self.invoices[invoice_id].update(status=decision, final_decision=decision, reason=reason)

    def mark_validation_error(self, *, invoice_id, step, message):
        """Mark an invoice with ``status='validation_error'`` and store the error message."""
        self.invoices[invoice_id].update(status="validation_error", error=message)

    def set_index_status(self, invoice_id, status):
        """Record the vector-store indexing status for ``invoice_id``."""
        self.invoices[invoice_id]["index_status"] = status

    def load_for_indexing(self, invoice_id):
        """Assemble invoice text, effective fields, decision, and latest report for Qdrant indexing."""
        inv = self.invoices[invoice_id]
        last = [r for r in self.reports if r["invoice_id"] == invoice_id][-1]
        return {
            "english_text": inv["english_text"],
            "effective": last["report_json"]["invoice"],
            "source_language": inv["source_language"],
            "final_decision": inv.get("final_decision"),
            "final_decision_reason": inv.get("reason"),
            "report": {"summary": last["summary"], "report_json": last["report_json"]},
        }

    def get_thread_id(self, invoice_id):
        """Return the LangGraph ``thread_id`` associated with ``invoice_id``, or ``None``."""
        return self.invoices.get(invoice_id, {}).get("thread")

    def set_thread_id(self, invoice_id, thread_id):
        """Associate a LangGraph ``thread_id`` with ``invoice_id``."""
        self.invoices[invoice_id]["thread"] = thread_id

    def get_invoice_status(self, invoice_id):
        """Return the current status string for ``invoice_id``, or ``None`` if not found."""
        return self.invoices.get(invoice_id, {}).get("status")

    def get_invoice_detail(self, invoice_id):
        """Return a structured invoice detail bundle for ``invoice_id``, or ``None`` if absent."""
        with self._lock:
            inv = self.invoices.get(invoice_id)
            if inv is None:
                return None
            reps = [r for r in self.reports if r.get("invoice_id") == invoice_id]
            latest_report = reps[-1] if reps else None
            fb = [f for f in self.feedback if f.get("invoice_id") == invoice_id]
            return {
                "invoice_id": invoice_id,
                "status": inv.get("status"),
                "file_path": inv.get("path"),
                "extracted": inv.get("extracted"),
                "latest_report": latest_report,
                "feedback": fb,
            }

    def get_report(self, invoice_id, version):
        """Return the stored report dict matching ``(invoice_id, version)``, or ``None``."""
        with self._lock:
            for r in reversed(self.reports):
                if r.get("invoice_id") == invoice_id and int(r.get("version", 0)) == int(version):
                    return dict(r)
            return None


class Calls:
    """Lightweight spy recording ordered names of fake subsystem calls made during a test."""

    def __init__(self) -> None:
        """Initialize an empty call log."""
        self.names: list[str] = []

    def hit(self, name: str) -> None:
        """Append ``name`` to ``self.names`` to mark a fake call invocation."""
        self.names.append(name)


@pytest.fixture(scope="session", autouse=True)
def mcp_http_server():
    """Run the real FastMCP Streamable HTTP + A2A Protocol v1.0+ ASGI gateway on an
    ephemeral localhost port inside the test process so every unit/graph test exercises
    true Streamable HTTP (tools + prompts + resources) AND A2A JSON-RPC/SSE without
    colliding with port 8000."""
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from a2a_servers.gateway import a2a_lifespan, check_a2a_ready, mount_a2a_servers
    from mcp_servers.gateway import check_mcp_ready, mcp_lifespan, mount_mcp_servers

    @asynccontextmanager
    async def _combined_lifespan(test_app: FastAPI):
        async with mcp_lifespan(), a2a_lifespan():
            yield

    combined_app = FastAPI(lifespan=_combined_lifespan)

    @combined_app.get("/health/live")
    def _test_gateway_live():
        return {"status": "ok", "mcp": check_mcp_ready(), "a2a": check_a2a_ready()}

    mount_mcp_servers(combined_app)
    mount_a2a_servers(combined_app)

    # Bind an unused ephemeral localhost port before launching uvicorn in a daemon thread
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    config = uvicorn.Config(
        combined_app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="test-mcp-a2a-http-gateway", daemon=True)
    thread.start()

    # Wait until uvicorn finishes ASGI lifespan startup before pointing settings at it
    deadline = time.monotonic() + 15.0
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("ephemeral test FastMCP + A2A HTTP gateway failed to start")
        time.sleep(0.05)

    # Override both os.environ and cached Settings URLs so clients target this test server
    base = f"http://127.0.0.1:{port}"
    url_keys = (
        "MCP_DOCUMENT_URL",
        "MCP_VALIDATION_URL",
        "MCP_RAG_URL",
        "A2A_ORCHESTRATOR_URL",
        "A2A_VALIDATION_URL",
        "A2A_RAG_URL",
    )
    orig_env = {k: os.environ.get(k) for k in url_keys}
    os.environ["MCP_DOCUMENT_URL"] = f"{base}/mcp/v1/document"
    os.environ["MCP_VALIDATION_URL"] = f"{base}/mcp/v1/validation"
    os.environ["MCP_RAG_URL"] = f"{base}/mcp/v1/rag"
    os.environ["A2A_ORCHESTRATOR_URL"] = f"{base}/a2a/v1/orchestrator"
    os.environ["A2A_VALIDATION_URL"] = f"{base}/a2a/v1/validation"
    os.environ["A2A_RAG_URL"] = f"{base}/a2a/v1/rag"
    s = get_settings()
    orig_urls = (
        s.MCP_DOCUMENT_URL,
        s.MCP_VALIDATION_URL,
        s.MCP_RAG_URL,
        s.A2A_ORCHESTRATOR_URL,
        s.A2A_VALIDATION_URL,
        s.A2A_RAG_URL,
    )
    s.MCP_DOCUMENT_URL = f"{base}/mcp/v1/document"
    s.MCP_VALIDATION_URL = f"{base}/mcp/v1/validation"
    s.MCP_RAG_URL = f"{base}/mcp/v1/rag"
    s.A2A_ORCHESTRATOR_URL = f"{base}/a2a/v1/orchestrator"
    s.A2A_VALIDATION_URL = f"{base}/a2a/v1/validation"
    s.A2A_RAG_URL = f"{base}/a2a/v1/rag"
    try:
        yield base
    finally:
        for k, v in orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        (
            s.MCP_DOCUMENT_URL,
            s.MCP_VALIDATION_URL,
            s.MCP_RAG_URL,
            s.A2A_ORCHESTRATOR_URL,
            s.A2A_VALIDATION_URL,
            s.A2A_RAG_URL,
        ) = orig_urls
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Build an isolated compiled LangGraph harness backed by fakes for external I/O.

    Patches filesystem directories, repository calls, ERP client, document extraction,
    translation, LLM completion/embeddings, Redis cache, RAG/SQL tools, and invoice
    locking, while keeping the real graph, validation rules, reporting, and in-memory
    Qdrant store. Returns ``(graph, repo, calls, knobs)`` where ``knobs`` mutates fake
    outputs per test.
    """
    from core_agents import extraction, language, parsing, translation
    from core_agents.rag_agents import rag, sql_tool
    from integrations import a2a_client, cache, erp_client, llm, repositories, vector_store
    from workflows import runner
    from workflows.main_graph import build_main_graph
    from workflows.validation import nodes as vnodes

    a2a_client.reset_client_state()
    from core_agents.extraction import ExtractionError
    from core_agents.translation import TranslationResult

    # Redirect all invoice storage directories into pytest's temporary workspace
    s = get_settings()
    for name in ("INCOMING_DIR", "PROCESSED_DIR", "FAILED_DIR", "METADATA_DIR", "REPORTS_DIR"):
        d = tmp_path / name.lower()
        d.mkdir()
        monkeypatch.setattr(s, name, d)

    # Replace PostgreSQL repository functions and ERP client with in-memory fakes
    repo = FakeRepo()
    for attr in [a for a in dir(FakeRepo) if not a.startswith("_")]:
        monkeypatch.setattr(repositories, attr, getattr(repo, attr))
    calls = Calls()
    knobs = {
        "lang": ("en", 0.99),
        "extract_fail": False,
        "invoice": CLEAN_INVOICE,
        "route": "rag",
        "sql": "SELECT 1",
        "reflect_pass": [True],
    }
    FakeErp.down = False
    monkeypatch.setattr(vnodes, "ErpClient", FakeErp)
    monkeypatch.setattr(erp_client, "ErpClient", FakeErp)

    # Stub document extraction, language detection, translation, and structured parsing
    def fake_extract(path):
        calls.hit("extract")
        if knobs["extract_fail"]:
            raise ExtractionError("corrupt pdf")
        return ExtractionResult(text="INVOICE RE-2025-004 ...", method="pdfplumber")

    for fn in ("extract_pdf", "extract_docx", "extract_image", "extract_text"):
        monkeypatch.setattr(extraction, fn, fake_extract)
    monkeypatch.setattr(language, "detect_language", lambda t, hint=None: knobs["lang"])

    def fake_translate(text, src):
        calls.hit("translate")
        return TranslationResult(text="ENGLISH " + text, confidence=0.97, model="fake")

    monkeypatch.setattr(translation, "translate_to_english", fake_translate)
    monkeypatch.setattr(
        parsing, "parse_invoice", lambda text, meta=None: ExtractedInvoice.model_validate(knobs["invoice"])
    )

    # Disable live LLM completions, supply deterministic 8-d embeddings, and reset in-memory Qdrant
    def no_llm(*a, **kw):
        raise llm.LLMOutputError("LLM disabled in tests")

    monkeypatch.setattr(llm, "complete", no_llm)  # report summary falls back to its template
    monkeypatch.setattr(llm, "embed", lambda texts, input_type: [[float(len(t) % 7 + 1)] * 8 for t in texts])
    vector_store.get_client.cache_clear()
    vector_store.ensure_collection()

    def counting_upsert(*a, **kw):
        calls.hit("upsert")
        return real_upsert(*a, **kw)

    real_upsert = vector_store.replace_invoice_points
    monkeypatch.setattr(vector_store, "replace_invoice_points", counting_upsert)

    # Replace Redis response/LLM caches with per-test dictionaries
    store: dict[str, dict] = {}
    llm_store: dict[str, str] = {}
    monkeypatch.setattr(cache, "make_key", lambda q, **kw: "k:" + q)
    monkeypatch.setattr(cache, "get", lambda k: store.get(k))
    monkeypatch.setattr(cache, "put", lambda k, v, ttl: store.__setitem__(k, v))
    monkeypatch.setattr(cache, "get_llm_response", lambda p: llm_store.get(cache.make_llm_key(p)))
    monkeypatch.setattr(
        cache,
        "put_llm_response",
        lambda p, r, ttl: llm_store.__setitem__(cache.make_llm_key(p), r) if ttl > 0 and r else None,
    )
    monkeypatch.setattr(cache, "bump_generation", lambda: calls.hit("bump"))

    # Stub RAG/SQL routing and answer generation while preserving real SQL validation
    monkeypatch.setattr(rag, "classify_question", lambda q, invoice_id: (knobs["route"], "test"))
    monkeypatch.setattr(sql_tool, "generate_sql", lambda q, **kw: knobs["sql"])

    def fake_run_readonly(sql, max_rows):
        sql_tool.validate_sql(sql, max_rows=max_rows)  # the real guard
        return [{"n": 1}]

    monkeypatch.setattr(sql_tool, "run_readonly", fake_run_readonly)
    monkeypatch.setattr(rag, "answer_from_rows", lambda q, sql, rows, m: f"rows={len(rows)}")

    def fake_retrieve(q, **kw):
        calls.hit("retrieve")
        from core_agents.domain import RetrievedChunk, SourceType

        return [RetrievedChunk(point_id="p", score=0.9, text="ctx", invoice_id="i", source_type=SourceType.REPORT)]

    monkeypatch.setattr(rag, "retrieve", fake_retrieve)
    monkeypatch.setattr(rag, "answer_from_context", lambda q, c, **kw: "answer")
    monkeypatch.setattr(rag, "rewrite_query", lambda q, p: q + " rewritten")

    def fake_reflect(q, a, ctx):
        passed = knobs["reflect_pass"].pop(0) if knobs["reflect_pass"] else False
        return rag.ReflectionResult(scores={"faithfulness": 1.0 if passed else 0.1}, passed=passed)

    monkeypatch.setattr(rag, "reflect", fake_reflect)

    # Compile and register the real graph with an in-memory checkpointer and no-op lock
    monkeypatch.setattr(runner, "invoice_lock", lambda invoice_id: nullcontext())
    graph = build_main_graph(checkpointer=InMemorySaver())
    runner.set_graph(graph)
    return graph, repo, calls, knobs


@pytest.fixture
def make_file(env):
    """Return a helper factory that writes a dummy invoice file into ``INCOMING_DIR``."""

    def _make(name="invoice.pdf", content=b"%PDF-1.4 fake"):
        p = get_settings().INCOMING_DIR / name
        p.write_bytes(content)
        return p

    return _make
