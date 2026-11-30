"""Test harness: the REAL compiled graph and the REAL validation / reporting /
chunking code, with fakes only for the outside world (Postgres repository,
ERP HTTP, Bedrock, Redis) and an in-memory Qdrant.

Run:  pip install -r agents/requirements.txt pytest && pytest -q
"""
from __future__ import annotations

import os
import sys
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.update(
    POSTGRES_DB="test", AGENT_DB_USER="a", AGENT_DB_PASSWORD="p", READER_DB_USER="r", READER_DB_PASSWORD="p",
    AWS_REGION_NAME="us-east-1", LLM_REASONING_MODEL="fake", LLM_TRANSLATION_MODEL="fake", LLM_RAG_MODEL="fake",
    LLM_FAST_MODEL="fake", EMBEDDING_MODEL="fake", EMBEDDING_DIM="8", QDRANT_URL=":memory:",
    CONFIG_DIR=str(ROOT / "config"), PROMPTS_DIR=str(ROOT / "prompts"),
)

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from config.config import get_settings  # noqa: E402
from agents.domain import ExtractedInvoice, ExtractionResult, StoredCorrection  # noqa: E402

PO = {"po_number": "PO-1004", "vendor_id": "VEND-004", "line_items": [
    {"line_no": 1, "item_code": "SKU-301", "description": "Transportkisten", "qty": "40", "unit_price": "25.00", "currency": "EUR"},
    {"line_no": 2, "item_code": "SKU-302", "description": "Sicherheitswesten", "qty": "60", "unit_price": "10.00", "currency": "EUR"}]}
VENDOR = {"vendor_id": "VEND-004", "vendor_name": "HafenLogistik GmbH", "country": "Germany", "currency": "EUR"}
SKUS = {"SKU-301": {"item_code": "SKU-301", "gst_rate": "10"}, "SKU-302": {"item_code": "SKU-302", "gst_rate": "10"}}

CLEAN_INVOICE = {
    "header": {"invoice_no": "RE-2025-004", "invoice_date": "2025-05-02", "po_number": "PO-1004",
               "vendor_name": "HafenLogistik GmbH", "currency": "EUR", "subtotal": "1600.00",
               "tax_amount": "160.00", "total_amount": "1760.00"},
    "line_items": [
        {"line_no": 1, "item_code": "SKU-301", "description": "Transport crates", "qty": "40", "unit_price": "25.00", "total": "1000.00"},
        {"line_no": 2, "item_code": "SKU-302", "description": "Safety vests", "qty": "60", "unit_price": "10.00", "total": "600.00"}],
    "extras": {},
}


class FakeErp:
    down = False

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _check(self):
        if FakeErp.down:
            from integrations.erp_client import ErpUnavailableError
            raise ErpUnavailableError("mock-erp unavailable")

    def get_po(self, po):
        self._check()
        return PO if po == "PO-1004" else None

    def get_vendor(self, vid):
        self._check()
        return VENDOR if vid == "VEND-004" else None

    def get_sku(self, code):
        self._check()
        return SKUS.get(code)


class FakeRepo:
    def __init__(self) -> None:
        self.invoices: dict[str, dict] = {}
        self.events: list[dict] = []
        self.reports: list[dict] = []
        self.feedback: list[dict] = []

    def record_file_event(self, **kw):
        self.events.append(kw)

    def find_active_by_checksum(self, checksum):
        for inv in self.invoices.values():
            if inv["checksum"] == checksum and inv["status"] != "failed":
                return {"invoice_id": inv["invoice_id"], "status": inv["status"], "file_path": inv["path"]}
        return None

    def insert_ingested_invoice(self, state):
        self.invoices[state["invoice_id"]] = {
            "invoice_id": state["invoice_id"], "checksum": state["file"]["checksum"], "path": state["file"]["path"],
            "status": "extracted", "thread": state["graph_thread_id"], "extracted": state["extracted"],
            "english_text": state["english_text"], "source_language": state["source_language"],
            "translation_confidence": state.get("translation_confidence"), "metadata": state.get("email_metadata")}

    def insert_failed_invoice(self, state):
        self.invoices[state["invoice_id"]] = {"invoice_id": state["invoice_id"], "status": "failed",
                                              "checksum": state["file"].get("checksum"), "path": state["file"]["path"]}

    def update_file_path(self, invoice_id, new_path):
        self.invoices[invoice_id]["path"] = new_path

    def load_invoice_for_validation(self, invoice_id):
        inv = self.invoices[invoice_id]
        return {"extracted": inv["extracted"], "english_text": inv["english_text"],
                "source_language": inv["source_language"], "translation_confidence": inv["translation_confidence"],
                "ocr_confidence": None, "extraction_method": "pdfplumber", "status": inv["status"]}

    def list_corrections(self, invoice_id):
        return [StoredCorrection(field_path=f["field_path"], corrected_value=f["corrected_value"],
                                 review_cycle=f["review_cycle"], reviewer=f["reviewer"], created_at=datetime.now(UTC))
                for f in self.feedback if f["invoice_id"] == invoice_id and f.get("field_path")]

    def next_report_version(self, invoice_id):
        return 1 + sum(1 for r in self.reports if r["invoice_id"] == invoice_id)

    def save_report(self, **kw):
        self.reports.append(kw)
        self.invoices[kw["invoice_id"]]["status"] = "awaiting_review"
        return len(self.reports)

    def insert_human_feedback(self, **kw):
        self.feedback.append({**kw, "field_path": None, "corrected_value": None})
        for c in kw["corrections"]:
            self.feedback.append({"invoice_id": kw["invoice_id"], "field_path": c["field_path"],
                                  "corrected_value": c["corrected_value"], "review_cycle": kw["review_cycle"],
                                  "reviewer": kw["reviewer"]})

    def set_final_decision(self, *, invoice_id, decision, reason):
        self.invoices[invoice_id].update(status=decision, final_decision=decision, reason=reason)

    def mark_validation_error(self, *, invoice_id, step, message):
        self.invoices[invoice_id].update(status="validation_error", error=message)

    def set_index_status(self, invoice_id, status):
        self.invoices[invoice_id]["index_status"] = status

    def load_for_indexing(self, invoice_id):
        inv = self.invoices[invoice_id]
        last = [r for r in self.reports if r["invoice_id"] == invoice_id][-1]
        return {"english_text": inv["english_text"], "effective": last["report_json"]["invoice"],
                "source_language": inv["source_language"], "final_decision": inv.get("final_decision"),
                "final_decision_reason": inv.get("reason"),
                "report": {"summary": last["summary"], "report_json": last["report_json"]}}

    def get_thread_id(self, invoice_id):
        return self.invoices.get(invoice_id, {}).get("thread")

    def set_thread_id(self, invoice_id, thread_id):
        self.invoices[invoice_id]["thread"] = thread_id

    def get_invoice_status(self, invoice_id):
        return self.invoices.get(invoice_id, {}).get("status")


class Calls:
    def __init__(self) -> None:
        self.names: list[str] = []

    def hit(self, name: str) -> None:
        self.names.append(name)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Returns (graph, repo, calls, knobs). knobs change fake behaviour per test."""
    from integrations import repositories
    from workflows import runner
    from workflows.main_graph import build_main_graph
    from workflows.validation import nodes as vnodes
    from agents import extraction, language, parsing, translation
    from agents.rag_agents import rag, sql_tool
    from integrations import cache, llm, vector_store
    from agents.extraction import ExtractionError
    from agents.translation import TranslationResult

    s = get_settings()
    for name in ("INCOMING_DIR", "PROCESSED_DIR", "FAILED_DIR", "METADATA_DIR", "REPORTS_DIR"):
        d = tmp_path / name.lower()
        d.mkdir()
        monkeypatch.setattr(s, name, d)

    repo = FakeRepo()
    for attr in [a for a in dir(FakeRepo) if not a.startswith("_")]:
        monkeypatch.setattr(repositories, attr, getattr(repo, attr))
    calls = Calls()
    knobs = {"lang": ("en", 0.99), "extract_fail": False, "invoice": CLEAN_INVOICE, "route": "rag",
             "sql": "SELECT 1", "reflect_pass": [True]}
    FakeErp.down = False
    monkeypatch.setattr(vnodes, "ErpClient", FakeErp)

    def fake_extract(path):
        calls.hit("extract")
        if knobs["extract_fail"]:
            raise ExtractionError("corrupt pdf")
        return ExtractionResult(text="INVOICE RE-2025-004 ...", method="pdfplumber")
    for fn in ("extract_pdf", "extract_docx", "extract_image"):
        monkeypatch.setattr(extraction, fn, fake_extract)
    monkeypatch.setattr(language, "detect_language", lambda t, hint=None: knobs["lang"])

    def fake_translate(text, src):
        calls.hit("translate")
        return TranslationResult(text="ENGLISH " + text, confidence=0.97, model="fake")
    monkeypatch.setattr(translation, "translate_to_english", fake_translate)
    monkeypatch.setattr(parsing, "parse_invoice",
                        lambda text, meta=None: ExtractedInvoice.model_validate(knobs["invoice"]))

    def no_llm(*a, **kw):
        raise llm.LLMOutputError("LLM disabled in tests")
    monkeypatch.setattr(llm, "complete", no_llm)                 # report summary falls back to its template
    monkeypatch.setattr(llm, "embed", lambda texts, input_type: [[float(len(t) % 7 + 1)] * 8 for t in texts])
    vector_store.get_client.cache_clear()
    vector_store.ensure_collection()

    def counting_upsert(*a, **kw):
        calls.hit("upsert")
        return real_upsert(*a, **kw)
    real_upsert = vector_store.replace_invoice_points
    monkeypatch.setattr(vector_store, "replace_invoice_points", counting_upsert)

    store: dict[str, dict] = {}
    llm_store: dict[str, str] = {}
    monkeypatch.setattr(cache, "make_key", lambda q, **kw: "k:" + q)
    monkeypatch.setattr(cache, "get", lambda k: store.get(k))
    monkeypatch.setattr(cache, "put", lambda k, v, ttl: store.__setitem__(k, v))
    monkeypatch.setattr(cache, "get_llm_response", lambda p: llm_store.get(cache.make_llm_key(p)))
    monkeypatch.setattr(cache, "put_llm_response",
                        lambda p, r, ttl: llm_store.__setitem__(cache.make_llm_key(p), r) if ttl > 0 and r else None)
    monkeypatch.setattr(cache, "bump_generation", lambda: calls.hit("bump"))

    monkeypatch.setattr(rag, "classify_question", lambda q, invoice_id: (knobs["route"], "test"))
    monkeypatch.setattr(sql_tool, "generate_sql", lambda q, **kw: knobs["sql"])

    def fake_run_readonly(sql, max_rows):
        sql_tool.validate_sql(sql, max_rows=max_rows)           # the real guard
        return [{"n": 1}]
    monkeypatch.setattr(sql_tool, "run_readonly", fake_run_readonly)
    monkeypatch.setattr(rag, "answer_from_rows", lambda q, sql, rows, m: f"rows={len(rows)}")

    def fake_retrieve(q, **kw):
        calls.hit("retrieve")
        from agents.domain import RetrievedChunk, SourceType
        return [RetrievedChunk(point_id="p", score=0.9, text="ctx", invoice_id="i", source_type=SourceType.REPORT)]
    monkeypatch.setattr(rag, "retrieve", fake_retrieve)
    monkeypatch.setattr(rag, "answer_from_context", lambda q, c, **kw: "answer")
    monkeypatch.setattr(rag, "rewrite_query", lambda q, p: q + " rewritten")

    def fake_reflect(q, a, ctx):
        passed = knobs["reflect_pass"].pop(0) if knobs["reflect_pass"] else False
        return rag.ReflectionResult(scores={"faithfulness": 1.0 if passed else 0.1}, passed=passed)
    monkeypatch.setattr(rag, "reflect", fake_reflect)

    monkeypatch.setattr(runner, "invoice_lock", lambda invoice_id: nullcontext())
    graph = build_main_graph(checkpointer=InMemorySaver())
    runner.set_graph(graph)
    return graph, repo, calls, knobs


@pytest.fixture
def make_file(env):
    def _make(name="invoice.pdf", content=b"%PDF-1.4 fake"):
        p = get_settings().INCOMING_DIR / name
        p.write_bytes(content)
        return p
    return _make
