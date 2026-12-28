"""Unit tests for Language Detection and Translation sub-services (Spec 3.3).

Sub-services verified:
  1. core_agents/language.py           (deterministic langdetect, code/email/number stripping,
                                   metadata hint fallback, short-text guard, route_after_language)
  2. core_agents/translation.py        (page-by-page Bedrock/LiteLLM translation, LANGUAGE_NAMES,
                                   dropped-numbers confidence penalty, multi-page min confidence,
                                   confidence clamping [0,1], retry loop, empty input error)

Grouped log output: tests/unit/test_language_and_translation.log
"""
from __future__ import annotations

import logging
from typing import Any

import pytest

from core_agents import language, translation
from core_agents.extraction import PAGE_SEPARATOR
from integrations import llm
from tests.log_helper import capture_logs_to, preview
from workflows.ingestion import nodes as ingestion_nodes

log = logging.getLogger("test_language_and_translation")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture language and translation logs into ``tests/unit/test_language_and_translation.log``."""
    with capture_logs_to(
        __file__,
        logger_names=("test_language_and_translation", "core_agents.language", "core_agents.translation"),
    ) as path:
        log.info("=== START: Language Detection & Translation Unit Tests ===")
        yield path
        log.info("=== END: Language Detection & Translation Unit Tests ===")


@pytest.mark.parametrize(
    "expected_lang,sample_text",
    [
        ("en", "Invoice for industrial packaging supplies shipped to London warehouse. Payment due within thirty days."),
        ("de", "Rechnung fuer Transportkisten und Sicherheitswesten. Zahlbar innerhalb von dreissig Tagen ohne Abzug."),
        ("es", "Factura comercial por cajas de carton y etiquetas adhesivas enviadas al almacen principal de Madrid."),
        ("fr", "Facture commerciale pour la livraison de fournitures industrielles et emballages a notre entrepot."),
    ],
)
def test_detect_language_multilingual_invoices(expected_lang: str, sample_text: str):
    """Verify ``detect_language`` identifies en/de/es/fr text with >= 0.90 confidence despite invoice noise."""
    log.info("--- [1/8] Detecting language=%s ---", expected_lang)
    # Inject invoice noise (codes, emails, numbers) to prove stripping works
    noisy = f"billing@vendor.com PO-1004 SKU-301 RE-2025-004 1760.00 999999 {sample_text}"
    lang, conf = language.detect_language(noisy)
    log.info("  detected=(%s, %.4f) | expected=%s | text=%s", lang, conf, expected_lang, preview(sample_text, 80))
    assert lang == expected_lang
    assert conf >= 0.90
    log.info("PASS [1/8-%s]: Correctly detected %s with confidence %.4f", expected_lang, lang, conf)


def test_detect_language_short_text_and_metadata_hint():
    """Verify short code/numeric strings fall back to the normalized metadata hint or ``('en', 0.0)``."""
    log.info("--- [2/8] Language detection fallback for short/numeric text with and without hint ---")
    short_numeric = "INV-001 PO-1004 SKU-301 1234.56 EUR"
    lang_hint, conf_hint = language.detect_language(short_numeric, hint="de-DE")
    lang_no_hint, conf_no_hint = language.detect_language(short_numeric, hint=None)
    log.info("  with hint='de-DE' -> (%s, %.2f) | without hint -> (%s, %.2f)",
             lang_hint, conf_hint, lang_no_hint, conf_no_hint)
    assert (lang_hint, conf_hint) == ("de", 0.5)
    assert (lang_no_hint, conf_no_hint) == ("en", 0.0)
    log.info("PASS [2/8]: Short text uses metadata hint (0.5) or conservative ('en', 0.0) so translation runs")


def test_detect_language_uses_hint_on_low_confidence_and_exception(monkeypatch: pytest.MonkeyPatch):
    """Verify low-probability detections (< 0.6) and ``LangDetectException`` fall back to metadata hints."""
    log.info("--- [3/8] Low-confidence detection and LangDetectException fall back to metadata hint ---")
    from types import SimpleNamespace
    from langdetect import LangDetectException

    monkeypatch.setattr(language, "detect_langs", lambda _txt: [SimpleNamespace(lang="fr", prob=0.45)])
    lang_low, conf_low = language.detect_language("Ambiguous logistics invoice description text here", hint="es")
    assert (lang_low, conf_low) == ("es", 0.6)

    def raise_err(_txt):
        raise LangDetectException(0, "no features")

    monkeypatch.setattr(language, "detect_langs", raise_err)
    assert language.detect_language("Some text long enough for detector check", hint="de") == ("de", 0.5)
    assert language.detect_language("Some text long enough for detector check", hint=None) == ("en", 0.0)
    log.info("PASS [3/8]: Low-confidence (<0.6) and detector exception fallbacks verified")


def test_route_after_language_skips_only_confident_english():
    """Verify ``route_after_language`` skips translation only for >= 0.90 English and routes failures."""
    log.info("--- [4/8] route_after_language enforces english_min_confidence (0.90) ---")
    cases = [
        ({"source_language": "en", "language_confidence": 0.95}, "parse_structured"),
        ({"source_language": "en", "language_confidence": 0.90}, "parse_structured"),
        ({"source_language": "en", "language_confidence": 0.89}, "translate"),
        ({"source_language": "de", "language_confidence": 0.99}, "translate"),
        ({"status": "failed", "source_language": "en", "language_confidence": 0.99}, "handle_failure"),
    ]
    for state, expected in cases:
        actual = ingestion_nodes.route_after_language(state)
        log.info("  state=%s -> route=%s", state, actual)
        assert actual == expected
    log.info("PASS [4/8]: English bypass threshold and failure routing verified")


def test_translate_page_by_page_and_min_confidence(monkeypatch: pytest.MonkeyPatch):
    """Verify multi-page translation splits on ``PAGE_SEPARATOR``, rejoins pages, and keeps min confidence."""
    log.info("--- [5/8] Multi-page translation splits on PAGE_SEPARATOR and takes weakest page confidence ---")
    seen_prompts: list[str] = []
    responses = [
        {"translated_text": "Page 1: Invoice RE-2025-004 PO-1004 Total 1000.00 EUR", "confidence": 0.99},
        {"translated_text": "Page 2: SKU-302 Safety vests Qty 60 Price 10.00 Total 600.00", "confidence": 0.93},
    ]

    def fake_complete_json(prompt: str, *, model: str, system: str | None = None, **kw: Any):
        seen_prompts.append(prompt)
        return responses.pop(0)

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    src = (
        f"Seite 1: Rechnung RE-2025-004 PO-1004 Gesamt 1000,00 EUR{PAGE_SEPARATOR}"
        "Seite 2: SKU-302 Sicherheitswesten Menge 60 Preis 10,00 Summe 600,00"
    )
    res = translation.translate_to_english(src, "de")
    log.info("  pages_called=%d | confidence=%.4f | model=%s", len(seen_prompts), res.confidence, res.model)
    assert len(seen_prompts) == 2
    assert "German" in seen_prompts[0]
    assert PAGE_SEPARATOR in res.text
    assert res.confidence == 0.93
    log.info("PASS [5/8]: Multi-page translation joined pages and kept weakest confidence (0.93)")


def test_translate_dropped_numbers_halves_confidence(monkeypatch: pytest.MonkeyPatch):
    """Verify missing source numeric tokens apply a 0.5x penalty to the LLM-reported translation confidence."""
    log.info("--- [6/8] Dropped source numbers trigger 0.5x confidence penalty ---")
    monkeypatch.setattr(
        llm,
        "complete_json",
        lambda prompt, **kw: {"translated_text": "Invoice RE-2025-004 Total 1000.00 EUR", "confidence": 0.96},
    )
    # Source contains 1760,00 which is missing from the translation!
    res = translation.translate_to_english("Rechnung RE-2025-004 Zwischensumme 1000,00 Gesamt 1760,00 EUR", "de")
    log.info("  reported_conf=0.96 -> penalized_conf=%.4f (dropped 1760.00)", res.confidence)
    assert res.confidence == 0.48
    log.info("PASS [6/8]: Missing numeric tokens halved confidence from 0.96 -> 0.48")


def test_translate_clamps_confidence_and_retries_invalid_output(monkeypatch: pytest.MonkeyPatch):
    """Verify blank LLM translations trigger a retry and out-of-range confidence values clamp to 1.0."""
    log.info("--- [7/8] Confidence clamping [0,1] and retry on invalid/empty output ---")
    calls = {"n": 0}

    def fake_complete_json(prompt: str, **kw: Any):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"translated_text": "   ", "confidence": 0.9}  # invalid empty -> retry
        return {"translated_text": "Invoice 100 Total 50.00", "confidence": 1.75}

    monkeypatch.setattr(llm, "complete_json", fake_complete_json)
    res = translation.translate_to_english("Factura 100 Total 50,00", "es")
    log.info("  attempts=%d | clamped_confidence=%.2f", calls["n"], res.confidence)
    assert calls["n"] == 2
    assert res.confidence == 1.0
    log.info("PASS [7/8]: Retried empty translation and clamped out-of-range confidence to 1.0")


def test_translate_empty_input_and_exhausted_retries_raise(monkeypatch: pytest.MonkeyPatch):
    """Verify whitespace-only input and persistently invalid LLM responses raise ``LLMOutputError``."""
    log.info("--- [8/8] Empty text and repeated bad LLM output raise LLMOutputError ---")
    with pytest.raises(llm.LLMOutputError, match="nothing to translate"):
        translation.translate_to_english("   \n\f\n   ", "de")

    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: {"translated_text": "", "confidence": "bad"})
    with pytest.raises(llm.LLMOutputError, match="translation failed"):
        translation.translate_to_english("Rechnung 123", "de")
    log.info("PASS [8/8]: Empty input and exhausted retries raise LLMOutputError cleanly")
