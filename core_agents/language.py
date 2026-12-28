"""Source language detection (langdetect, deterministic) with the e-mail
metadata language as a fallback hint."""
from __future__ import annotations

import re
import threading

from langdetect import DetectorFactory, LangDetectException, detect_langs
from langdetect.detector_factory import init_factory

DetectorFactory.seed = 0          # langdetect is random unless seeded
init_factory()                    # load language profiles once, at import (lazy loading is not thread-safe)
_LOCK = threading.Lock()          # invoices are processed in parallel threads

_NOISE = re.compile(r"[\d\W_]+", re.UNICODE)
_CODES = re.compile(r"\b[A-Z]{2,}[-/]?\d+[\w-]*\b")   # PO-1004, SKU-301, RE-2025-004
_EMAIL = re.compile(r"\S+@\S+")

# Comprehensive ISO 639-1 language code -> full English name mapping (covers all langdetect languages)
LANGUAGE_NAMES: dict[str, str] = {
    "af": "Afrikaans",
    "ar": "Arabic",
    "bg": "Bulgarian",
    "bn": "Bengali",
    "bs": "Bosnian",
    "ca": "Catalan",
    "cs": "Czech",
    "cy": "Welsh",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "fi": "Finnish",
    "fr": "French",
    "ga": "Irish",
    "gl": "Galician",
    "gu": "Gujarati",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "id": "Indonesian",
    "is": "Icelandic",
    "it": "Italian",
    "ja": "Japanese",
    "kn": "Kannada",
    "ko": "Korean",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "mk": "Macedonian",
    "ml": "Malayalam",
    "mr": "Marathi",
    "ms": "Malay",
    "mt": "Maltese",
    "nb": "Norwegian Bokmal",
    "ne": "Nepali",
    "nl": "Dutch",
    "nn": "Norwegian Nynorsk",
    "no": "Norwegian",
    "pa": "Punjabi",
    "pl": "Polish",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sk": "Slovak",
    "sl": "Slovenian",
    "so": "Somali",
    "sq": "Albanian",
    "sr": "Serbian",
    "sv": "Swedish",
    "sw": "Swahili",
    "ta": "Tamil",
    "te": "Telugu",
    "th": "Thai",
    "tl": "Tagalog",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "vi": "Vietnamese",
    "zh": "Chinese",
    "zh-cn": "Chinese",
    "zh-tw": "Chinese",
}


def format_language(code: str | None, *, empty: str = "-") -> str:
    """Format an ISO language code as 'Full Name (code)', e.g. 'German (de)'."""
    raw = str(code or "").strip()
    if not raw:
        return empty
    low = raw.lower()
    if low in LANGUAGE_NAMES:
        return f"{LANGUAGE_NAMES[low]} ({low})"
    base = low.split("-", 1)[0].split("_", 1)[0]
    if base in LANGUAGE_NAMES:
        return f"{LANGUAGE_NAMES[base]} ({low})"
    return raw


def detect_language(text: str, hint: str | None = None) -> tuple[str, float]:
    """Return (ISO 639-1 code, confidence 0..1).

    Numbers, codes and e-mails are removed first: invoices are mostly numbers.
    If the text is too short or detection fails, the metadata hint is used
    with confidence 0.5; with no hint, ("en", 0.0) so the pipeline translates
    to be safe.
    """
    cleaned = _EMAIL.sub(" ", text)
    cleaned = _CODES.sub(" ", cleaned)
    cleaned = " ".join(_NOISE.sub(" ", cleaned).split())
    hint = (hint or "").strip().lower()[:2] or None
    if len(cleaned) < 20:
        return (hint, 0.5) if hint else ("en", 0.0)
    try:
        with _LOCK:
            best = detect_langs(cleaned)[0]
    except LangDetectException:
        return (hint, 0.5) if hint else ("en", 0.0)
    lang, prob = best.lang.split("-")[0], float(best.prob)
    if prob < 0.6 and hint:
        return hint, 0.6
    return lang, round(prob, 4)
