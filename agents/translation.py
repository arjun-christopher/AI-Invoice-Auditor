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
from integrations import llm
from agents.extraction import PAGE_SEPARATOR
from agents.language import LANGUAGE_NAMES

log = logging.getLogger(__name__)

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


class TranslationResult(BaseModel):
    text: str
    confidence: float = Field(ge=0, le=1)
    model: str


def _numbers(text: str) -> set[str]:
    return {re.sub(r"[.,]", "", n) for n in _NUMBER.findall(text)}


def _translate_page(page: str, language_name: str, model: str) -> tuple[str, float]:
    prompt = prompts.render("translation", source_language=language_name, text=page)
    system = prompts.persona("translator")
    last_error: Exception | None = None
    for _ in range(2):
        try:
            data = llm.complete_json(prompt, model=model, system=system, max_tokens=4096)
            translated = str(data.get("translated_text") or "").strip()
            confidence = float(data.get("confidence", 0.0))
            if not translated:
                raise llm.LLMOutputError("empty translated_text")
            return translated, max(0.0, min(1.0, confidence))
        except (llm.LLMOutputError, ValueError, TypeError) as exc:
            last_error = exc
            prompt += f"\n\nYour previous answer was invalid ({exc}). Return ONLY the JSON object."
    raise llm.LLMOutputError(f"translation failed: {last_error}")


def translate_to_english(text: str, source_language: str) -> TranslationResult:
    model = get_settings().LLM_TRANSLATION_MODEL
    language_name = LANGUAGE_NAMES.get(source_language, source_language)
    out_pages: list[str] = []
    confidences: list[float] = []
    for page in [p for p in text.split(PAGE_SEPARATOR) if p.strip()]:
        translated, conf = _translate_page(page, language_name, model)
        missing = _numbers(page) - _numbers(translated)
        if missing:
            log.warning("translation dropped numbers %s; lowering confidence", sorted(missing)[:10])
            conf *= 0.5
        out_pages.append(translated)
        confidences.append(conf)
    if not out_pages:
        raise llm.LLMOutputError("nothing to translate")
    return TranslationResult(text=PAGE_SEPARATOR.join(out_pages), confidence=round(min(confidences), 4),
                             model=model)
