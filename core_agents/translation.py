"""Translation to English via AWS Bedrock (spec 3.3), with a confidence score.

Page by page (keeps each call small). Confidence = the model's own score,
lowered when numbers from the source are missing in the translation (a
cheap check that catches dropped lines). Overall confidence = weakest page.
The translated text is stored in Postgres, so an invoice is translated once.
"""
from __future__ import annotations

import logging
import re

from pydantic import BaseModel, Field

from config.config import get_settings
from config import prompts
from config.rules import load_pipeline
from integrations import cache, guardrails, llm
from core_agents.extraction import PAGE_SEPARATOR
from core_agents.language import LANGUAGE_NAMES

log = logging.getLogger(__name__)

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


class TranslationResult(BaseModel):
    """Translated English invoice text paired with a [0, 1] confidence score and serving model."""

    text: str
    confidence: float = Field(ge=0, le=1)
    model: str


def _numbers(text: str) -> set[str]:
    """Extract numeric tokens with commas and dots removed for cross-translation fidelity checks."""
    return {re.sub(r"[.,]", "", n) for n in _NUMBER.findall(text)}


class _RawTranslationOutput(BaseModel):
    """Expected JSON payload returned by the translation LLM for a single page."""

    translated_text: str = Field(min_length=1)
    confidence: float = Field(default=0.0)


_TRANSLATION_SCHEMA_GUARD = guardrails.SchemaGuard(_RawTranslationOutput, name="translation_schema")


def _translate_page(page: str, language_name: str, model: str) -> tuple[str, float]:
    """Translate one page via ``llm.complete_json`` and validate against ``_TRANSLATION_SCHEMA_GUARD``.

    Retries once with the validation error appended on malformed output, clamps confidence
    to ``[0.0, 1.0]``, and raises ``llm.LLMOutputError`` if both attempts fail.
    """
    prompt = prompts.render("translation", source_language=language_name, text=page)
    system = prompts.persona("translator")
    last_error: Exception | None = None
    for _ in range(2):
        try:
            data = llm.complete_json(prompt, model=model, system=system, max_tokens=4096, task="translation")
            validated = _TRANSLATION_SCHEMA_GUARD.validate_dict(data)
            translated = validated.translated_text.strip()
            confidence = float(validated.confidence)
            if not translated:
                raise llm.LLMOutputError("empty translated_text")
            return translated, max(0.0, min(1.0, confidence))
        except (llm.LLMOutputError, ValueError, TypeError) as exc:
            last_error = exc
            prompt += f"\n\nYour previous answer was invalid ({exc}). Return ONLY the JSON object."
    raise llm.LLMOutputError(f"translation failed: {last_error}")


def translate_to_english(text: str, source_language: str) -> TranslationResult:
    """Translate multi-page invoice text to English with caching, fidelity checks, and scoring.

    Checks Redis cache first; on a miss, splits ``text`` by ``PAGE_SEPARATOR``, translates
    each non-empty page, penalizes confidence when source numbers are missing or fidelity
    drifts, takes the minimum page confidence, caches the result, and logs observability scores.
    """
    model = get_settings().LLM_TRANSLATION_MODEL
    language_name = LANGUAGE_NAMES.get(source_language, source_language)

    # Spec 3.3 & 6.4: check ephemeral Redis translation cache before hitting Bedrock
    cached = cache.get_translation(text, source_language=source_language, model=model)
    if cached is not None:
        cached_conf = max(0.0, min(1.0, float(cached.get("confidence", 0.0))))
        cached_model = str(cached.get("model") or model)
        log.info("translation cache hit source_language=%s model=%s", source_language, cached_model)
        try:
            from integrations import observability

            observability.record_score(
                "translation_confidence",
                cached_conf,
                data_type="NUMERIC",
                comment=f"source_language={source_language} model={cached_model} cache=hit",
            )
        except Exception:  # noqa: BLE001 - fail-open
            pass
        return TranslationResult(text=str(cached["text"]), confidence=cached_conf, model=cached_model)

    out_pages: list[str] = []
    confidences: list[float] = []
    served_model = model
    for page in [p for p in text.split(PAGE_SEPARATOR) if p.strip()]:
        translated, conf = _translate_page(page, language_name, model)
        served_model = llm.last_served_model() or model
        missing = _numbers(page) - _numbers(translated)
        fid_ok, fid_drift, fid_penalty = guardrails.validate_translation_fidelity(page, translated)
        if missing:
            log.warning("translation dropped numbers %s; lowering confidence", sorted(missing)[:10])
            conf *= 0.5
        elif not fid_ok:
            log.warning("translation fidelity drift %s; lowering confidence", fid_drift[:10])
            conf *= fid_penalty
        out_pages.append(translated)
        confidences.append(conf)
    if not out_pages:
        raise llm.LLMOutputError("nothing to translate")
    final_text = PAGE_SEPARATOR.join(out_pages)
    final_conf = round(min(confidences), 4)
    try:
        ttl = int(load_pipeline().rag.cache_ttl_seconds)
    except Exception:  # noqa: BLE001 - fallback TTL if config unavailable
        ttl = 86400
    cache.put_translation(
        text,
        source_language=source_language,
        model=model,
        result={"text": final_text, "confidence": final_conf, "model": served_model},
        ttl_seconds=ttl,
    )
    try:
        from integrations import observability

        observability.record_score(
            "translation_confidence",
            final_conf,
            data_type="NUMERIC",
            comment=f"source_language={source_language} model={served_model}",
        )
    except Exception:  # noqa: BLE001 - fail-open
        pass
    return TranslationResult(text=final_text, confidence=final_conf, model=served_model)
