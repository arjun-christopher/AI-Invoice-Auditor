"""Dedicated Unit Tests for Ollama Auto-Setup, LLM JSON Extraction & RAGAS Adapter
(integrations/ollama_setup.py, integrations/llm.py, core_agents/rag_agents/ragas_adapter.py).

Tests each feature independently with detailed logging:
  1. ollama_setup.strip_ollama_prefix(): normalizes ollama_chat/, ollama/, and bare tags.
  2. ollama_setup.check_system_support(): RAM & free disk minimum threshold gates.
  3. ollama_setup.candidate_ollama_bases() & active base getter/setter: priority & dedup.
  4. ollama_setup.list_ollama_models() & discover_ollama_endpoint(): /api/tags parsing
     and multi-endpoint failover when first base is unreachable.
  5. ollama_setup.start_ollama_auto_setup(): clean no-op when OLLAMA_AUTO_SETUP=False.
  6. ollama_setup.pull_ollama_model() & ensure_ollama_ready() low-disk / ENOSPC handling:
     surfaces exact Ollama error detail and skips remaining pulls without failing startup.
  7. llm.complete_json(): fenced ```json blocks, prose-wrapped objects, list/scalar/empty
     and malformed JSON rejection via LLMOutputError.
  8. ragas_adapter.GatewayRagasLLM & GatewayRagasEmbeddings: sync/async schema retry,
     exhaustion error after 2 invalid replies, and eval-mode embeddings dispatch.

Grouped log output: tests/unit/test_ollama_setup_and_llm_json.log
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import types
import urllib.error
import urllib.request

import pytest
from pydantic import BaseModel

from config.config import get_settings
from core_agents.rag_agents import ragas_adapter
from integrations import llm, ollama_setup
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_ollama_setup_and_llm_json")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture test and Ollama setup logs into a per-module log file for this suite."""
    with capture_logs_to(
        __file__,
        logger_names=("test_ollama_setup_and_llm_json", "integrations.ollama_setup"),
    ) as path:
        log.info("=== START: Ollama Setup, LLM JSON & RAGAS Adapter Unit Tests ===")
        yield path
        log.info("=== END: Ollama Setup, LLM JSON & RAGAS Adapter Unit Tests ===")


def test_ollama_strip_prefix_and_model_matching():
    """Verify ``strip_ollama_prefix()`` and ``_is_model_installed()`` tag normalization.

    Checks stripping of ``ollama_chat/``, ``ollama/``, and whitespace, plus matching bare
    model names against installed ``:latest`` tags.
    """
    log.info("--- [1/8] strip_ollama_prefix() & _is_model_installed() tag normalization ---")
    assert ollama_setup.strip_ollama_prefix("ollama_chat/gemma3:1b-it-q8_0") == "gemma3:1b-it-q8_0"
    assert ollama_setup.strip_ollama_prefix("ollama/snowflake-arctic-embed2") == "snowflake-arctic-embed2"
    assert ollama_setup.strip_ollama_prefix("  qwen3:1.7b  ") == "qwen3:1.7b"

    installed = ["qwen3:1.7b", "snowflake-arctic-embed2:latest"]
    assert ollama_setup._is_model_installed("qwen3:1.7b", installed) is True
    assert ollama_setup._is_model_installed("snowflake-arctic-embed2", installed) is True
    assert ollama_setup._is_model_installed("gemma3:1b-it-q8_0", installed) is False
    log.info("PASS [1/8]: Ollama prefix stripping and tag matching verified")


def test_ollama_check_system_support_ram_and_disk_gates(monkeypatch: pytest.MonkeyPatch):
    """Verify ``check_system_support()`` enforces minimum RAM and free disk thresholds.

    Monkeypatches host RAM and disk probes to test passing hardware, insufficient RAM,
    and insufficient free disk space outcomes.
    """
    log.info("--- [2/8] check_system_support() RAM & free disk threshold enforcement ---")
    monkeypatch.setattr(ollama_setup, "_detect_total_ram_gb", lambda: 16.0)
    monkeypatch.setattr(ollama_setup, "_detect_free_disk_gb", lambda _p=".": 25.0)
    ok = ollama_setup.check_system_support()
    assert ok.supported is True and ok.total_ram_gb == 16.0 and ok.free_disk_gb == 25.0

    monkeypatch.setattr(ollama_setup, "_detect_total_ram_gb", lambda: 1.5)
    low_ram = ollama_setup.check_system_support()
    assert low_ram.supported is False and "RAM" in low_ram.reason

    monkeypatch.setattr(ollama_setup, "_detect_total_ram_gb", lambda: 16.0)
    monkeypatch.setattr(ollama_setup, "_detect_free_disk_gb", lambda _p=".": 2.5)
    low_disk = ollama_setup.check_system_support()
    assert low_disk.supported is False and "disk" in low_disk.reason
    log.info("PASS [2/8]: RAM & disk support gates verified (ok=%s, low_ram=%s, low_disk=%s)",
             ok.supported, low_ram.reason, low_disk.reason)


def test_ollama_candidate_bases_and_active_base_state():
    """Verify candidate Ollama URL ordering, deduplication, and active-base state mutations.

    Ensures the preferred base is listed first without trailing slash, Docker fallback hosts
    are included without duplicates, and active base getter/setter restores prior state.
    """
    log.info("--- [3/8] candidate_ollama_bases() priority ordering, deduplication & active base state ---")
    bases = ollama_setup.candidate_ollama_bases("http://127.0.0.1:11434/")
    assert bases[0] == "http://127.0.0.1:11434"
    assert len(bases) == len(set(bases))
    assert "http://ollama:11434" in bases and "http://host.docker.internal:11434" in bases

    prev = ollama_setup.get_active_ollama_base()
    try:
        ollama_setup.set_active_ollama_base("http://ollama:11434/")
        assert ollama_setup.get_active_ollama_base() == "http://ollama:11434"
        ollama_setup.set_active_ollama_base("")
        assert ollama_setup.get_active_ollama_base() is None
    finally:
        ollama_setup.set_active_ollama_base(prev)
    log.info("PASS [3/8]: Candidate base ordering & active URL state verified")


def test_ollama_list_models_and_discover_endpoint_failover(monkeypatch: pytest.MonkeyPatch):
    """Verify ``discover_ollama_endpoint()`` fails over across candidates and parses ``/api/tags``.

    Stubs ``urllib.request.urlopen`` to fail on unreachable hosts and succeed on ``127.0.0.1``,
    asserting both ``name`` and ``model`` fields in the JSON payload are collected.
    """
    log.info("--- [4/8] list_ollama_models() & discover_ollama_endpoint() failover ---")
    probed: list[str] = []

    class _OkResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"models": [{"name": "qwen3:1.7b"}, {"model": "gemma3:1b-it-q8_0"}]}).encode()

    def _fake_urlopen(req, timeout=2.5):
        probed.append(req.full_url)
        if "127.0.0.1" in req.full_url:
            return _OkResp()
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    base, models = ollama_setup.discover_ollama_endpoint("http://unreachable-host:11434")
    assert base == "http://127.0.0.1:11434"
    assert models == ["qwen3:1.7b", "gemma3:1b-it-q8_0"]
    assert len(probed) >= 2
    log.info("PASS [4/8]: Endpoint discovery failed over cleanly after %d probes -> %s", len(probed), base)


def test_ollama_start_auto_setup_disabled_noop(monkeypatch: pytest.MonkeyPatch):
    """Verify ``start_ollama_auto_setup()`` returns ``None`` when ``OLLAMA_AUTO_SETUP`` is False."""
    log.info("--- [5/8] start_ollama_auto_setup() safe no-op when OLLAMA_AUTO_SETUP=False ---")
    s = get_settings()
    monkeypatch.setattr(s, "OLLAMA_AUTO_SETUP", False)
    assert ollama_setup.start_ollama_auto_setup(s) is None
    log.info("PASS [5/8]: Disabled auto-setup returned None without spawning background thread")


def test_ollama_low_disk_and_enospc_skip_behavior(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Verify Ollama pull surfaces ENOSPC errors and skips remaining models cleanly without breaking startup."""
    log.info("--- [6/8] Ollama pull_ollama_model() & ensure_ollama_ready() low-disk / ENOSPC skip behavior ---")

    # 1) HTTP 200 JSON error body from Ollama /api/pull surfaces exact detail
    class _ErrBodyResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"error": "write /root/.ollama/models/blobs/sha256: no space left on device"}).encode()

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=600.0: _ErrBodyResp())
    with pytest.raises(RuntimeError, match="no space left on device"):
        ollama_setup.pull_ollama_model("http://ollama:11434", "qwen3:1.7b")

    # 2) HTTP 500 HTTPError with JSON error body also surfaces exact detail
    def _raise_http_500(req, timeout=600.0):
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(json.dumps({"error": "pull model manifest: no space left on device"}).encode()),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_http_500)
    with pytest.raises(RuntimeError, match="no space left on device"):
        ollama_setup.pull_ollama_model("http://ollama:11434", "gemma3:1b-it-q8_0")

    # 3) ensure_ollama_ready() short-circuits remaining pulls on ENOSPC without raising
    fake_settings = types.SimpleNamespace(
        OLLAMA_API_BASE="http://ollama:11434",
        LLM_OLLAMA_TRANSLATION_MODEL="ollama_chat/gemma3:1b-it-q8_0",
        LLM_OLLAMA_FALLBACK_MODEL="ollama_chat/qwen3:1.7b",
        OLLAMA_EMBEDDING_MODEL="ollama/snowflake-arctic-embed2",
    )
    monkeypatch.setattr(ollama_setup, "_detect_total_ram_gb", lambda: 16.0)
    monkeypatch.setattr(ollama_setup, "_detect_free_disk_gb", lambda _p=".": 10.0)
    monkeypatch.setattr(ollama_setup, "discover_ollama_endpoint", lambda _cfg: ("http://ollama:11434", []))

    attempted: list[str] = []

    def _enospc_pull(base: str, tag: str, **_kw):
        attempted.append(tag)
        raise RuntimeError(f"Ollama pull error for {tag}: no space left on device")

    monkeypatch.setattr(ollama_setup, "pull_ollama_model", _enospc_pull)
    res = ollama_setup.ensure_ollama_ready(fake_settings, pull_missing=True)  # type: ignore[arg-type]
    assert attempted == ["gemma3:1b-it-q8_0"]
    assert res["status"] == "partial"
    assert res["pulled"] == []
    assert res["missing"] == ["gemma3:1b-it-q8_0", "qwen3:1.7b", "snowflake-arctic-embed2"]
    assert "no space left on device" in res.get("reason", "")

    # 4) ensure_ollama_ready() skips remaining models when free disk drops below per-model minimum mid-loop
    disk_samples = iter([10.0, 5.0, 0.8])
    monkeypatch.setattr(ollama_setup, "_detect_free_disk_gb", lambda _p=".": next(disk_samples))
    attempted_mid: list[str] = []
    monkeypatch.setattr(
        ollama_setup,
        "pull_ollama_model",
        lambda base, tag, **_kw: (attempted_mid.append(tag), True)[1],
    )
    res_mid = ollama_setup.ensure_ollama_ready(fake_settings, pull_missing=True)  # type: ignore[arg-type]
    assert attempted_mid == ["gemma3:1b-it-q8_0"]
    assert res_mid["status"] == "partial"
    assert res_mid["pulled"] == ["gemma3:1b-it-q8_0"]
    assert res_mid["missing"] == ["qwen3:1.7b", "snowflake-arctic-embed2"]
    assert "free disk" in res_mid.get("reason", "")

    # 5) CLI _ensure_models_via_http() returns 0 and prints [skip] on ENOSPC
    monkeypatch.setattr(ollama_setup, "_detect_free_disk_gb", lambda _p=".": 10.0)
    monkeypatch.setattr(ollama_setup, "pull_ollama_model", _enospc_pull)
    rc = ollama_setup._ensure_models_via_http(
        "http://ollama:11434",
        ["gemma3:1b-it-q8_0", "qwen3:1.7b"],
        [],
        dry_run=False,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "[skip]" in out and "no space left on device" in out and "AWS Bedrock remains primary" in out
    log.info("PASS [6/8]: Low-disk & ENOSPC pull error propagation and clean skip behavior verified")


def test_llm_complete_json_fences_prose_and_error_guards(monkeypatch: pytest.MonkeyPatch):
    """Verify ``llm.complete_json()`` extracts valid JSON objects and rejects non-object outputs.

    Feeds stubbed completions covering fenced markdown JSON, prose-wrapped JSON, arrays,
    scalars, non-JSON text, and whitespace, asserting ``LLMOutputError`` on invalid shapes.
    """
    log.info("--- [7/8] llm.complete_json() markdown fences, prose extraction & error guards ---")
    replies = iter([
        '```json\n{"route": "sql", "confidence": 0.99}\n```',
        'Here is the extracted JSON:\n{"invoice_no": "RE-2025-004", "currency": "EUR"}\nDone.',
        '[1, 2, 3]',
        '"just a string"',
        'not json at all',
        '   ',
    ])
    monkeypatch.setattr(llm, "complete", lambda *a, **kw: next(replies))

    assert llm.complete_json("p1", model="fake") == {"route": "sql", "confidence": 0.99}
    assert llm.complete_json("p2", model="fake") == {"invoice_no": "RE-2025-004", "currency": "EUR"}
    for label in ("list", "scalar", "malformed", "empty"):
        with pytest.raises(llm.LLMOutputError):
            llm.complete_json(label, model="fake")
    log.info("PASS [7/8]: complete_json parsed fenced/prose JSON and rejected 4 invalid shapes")


def test_ragas_adapter_sync_async_retry_exhaustion_and_embeddings(monkeypatch: pytest.MonkeyPatch):
    """Verify ``GatewayRagasLLM`` retry/exhaustion behavior and ``GatewayRagasEmbeddings`` dispatch.

    Tests synchronous retry recovery after a Pydantic schema mismatch, async failure raising
    ``LLMOutputError`` after exhausting retries, and sync/async embeddings using ``input_type="eval"``.
    """
    log.info("--- [8/8] GatewayRagasLLM sync/async retry + exhaustion & GatewayRagasEmbeddings ---")

    class _ScoreModel(BaseModel):
        score: float

    # Retry once on schema mismatch, succeed on 2nd attempt
    attempts = {"n": 0}

    def _flaky(prompt: str, **kw):
        attempts["n"] += 1
        return {"wrong": 1} if attempts["n"] == 1 else {"score": 0.91}

    monkeypatch.setattr(llm, "complete_json", _flaky)
    judge = ragas_adapter.GatewayRagasLLM("fake-judge")
    out = judge.generate("Evaluate faithfulness", _ScoreModel)
    assert out.score == pytest.approx(0.91) and attempts["n"] == 2

    # Async agenerate exhausts 2 retries and raises LLMOutputError
    monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: {"invalid": True})
    with pytest.raises(llm.LLMOutputError, match="RAGAS judge output invalid"):
        asyncio.run(judge.agenerate("Evaluate relevancy", _ScoreModel))

    # Embeddings dispatch sync & async with input_type="eval"
    seen: list[tuple[int, str]] = []

    def _fake_embed(texts, *, input_type="query"):
        seen.append((len(texts), input_type))
        return [[0.25] * 4 for _ in texts]

    monkeypatch.setattr(llm, "embed", _fake_embed)
    emb = ragas_adapter.GatewayRagasEmbeddings()
    assert emb.embed_text("a") == [0.25] * 4
    assert asyncio.run(emb.aembed_text("b")) == [0.25] * 4
    assert len(emb.embed_texts(["c", "d"])) == 2
    assert len(asyncio.run(emb.aembed_texts(["e", "f", "g"]))) == 3
    assert seen == [(1, "eval"), (1, "eval"), (2, "eval"), (3, "eval")]
    log.info("PASS [8/8]: RAGAS judge retries & eval-mode sync/async embeddings verified")
