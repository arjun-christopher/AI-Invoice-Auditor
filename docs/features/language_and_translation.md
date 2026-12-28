# Language Detection & Multilingual Translation Agent Guide

> **Audience:** Written for anyone—including non-technical finance reviewers and developers. It explains how the system identifies the language of international invoices, avoids wasting AI calls on invoices that are already English, translates non-English invoices page by page using AWS Bedrock, and applies an automatic financial safety check that lowers confidence if even a single number goes missing during translation.

---

## 1. What These Two Sub-Services Do (in Plain English)

When invoices arrive from Germany (`Rechnung`), Spain (`Factura`), France (`Facture`), or the UK (`Invoice`), the downstream parser and human reviewers need consistent English text—without losing a single digit, currency, or SKU code.

This stage splits the job into two focused sub-services:

1. **Language Detection Sub-Service (`core_agents/language.py`):**
   - **Why ordinary detectors struggle on invoices:** An invoice is mostly numbers (`1760.00`), product codes (`SKU-301`, `PO-1004`), and e-mail addresses (`billing@hafenlogistik.de`), leaving very little prose.
   - **Our solution:** Strips out e-mails, uppercase alphanumeric codes, numbers, and punctuation first, then runs a deterministic (seeded) `langdetect` classifier.
   - **Smart fallback:** If the remaining text is too short (`< 20` characters) or uncertain (`probability < 0.60`), it trusts the e-mail metadata `language` hint (e.g., `"de"`). If there is no hint either, it conservatively returns `("en", 0.0)` so the pipeline *still translates* rather than risking passing foreign text through untouched.
   - **Cost-saving bypass:** If an invoice is detected as English (`"en"`) with confidence **≥ 0.90** (`pipeline.yaml → language.english_min_confidence`), translation is skipped completely.

2. **Translation Sub-Service (`core_agents/translation.py`):**
   - Translates non-English text **one page at a time** (splitting on `PAGE_SEPARATOR`) via `integrations/llm.py` (`LLM_TRANSLATION_MODEL` — AWS Bedrock primary with automatic AWS failover across Cohere Command R+ / Haiku 4.5 / Nova 2 Lite, and optional local Ollama `gemma3:1b-it-q8_0` fallback ONLY if all AWS models fail) using the `config/personas/translator.yaml` specialist persona. On local Ollama fallback, `integrations/llm.py` switches to a language-aware 1-shot plain-text translation prompt (avoiding small-model JSON-mode verbatim copying), wraps the translated text into the expected JSON contract with an echo-similarity guard, and records the actual served model ID in `translation_model`.
   - Returns **both** the English text and a numeric **confidence score (`0.0–1.0`)**.
   - **Dropped-Number Financial Guard:** Extracts every number from the original page and every number from the translated page (normalizing European `1.760,00` and US `1,760.00` to digits `176000`). If *any* number vanished during translation, the page's confidence is **cut in half (`× 0.5`)** and a `WARNING` is logged. Because company policy (`rules.yaml`) requires translation confidence `>= 0.95` for auto-approval, a dropped number automatically blocks auto-approval and sends the invoice to **Manual Review**!
   - **Multi-page weakest-link rule:** For multi-page invoices, overall `translation_confidence` is `min(page_confidences)`—one questionable page flags the whole invoice for human inspection.
   - **Translate once, keep forever + Redis Translation Cache (Spec 3.3 & 6.4):** Before invoking Bedrock, `translate_to_english()` checks Redis (`llm:{sha256(translation|lang|model|text)}`) so repeated foreign-language invoice content is served immediately without re-translating (degrading cleanly to a cache miss if Redis is down). The English translation is also persisted in `audit.invoice_audit.translated_text`, so re-validation and Qdrant re-indexing never pay to translate the invoice again.

---

## 2. Where Everything Lives in the Project

```text
.
├── core_agents/
│   ├── language.py                         # detect_language(text, hint), LANGUAGE_NAMES, format_language() ("German (de)")
│   └── translation.py                      # translate_to_english(text, source_language), _numbers(), retry loop
├── config/
│   ├── pipeline.yaml                       # language.english_min_confidence: 0.90
│   ├── rules.yaml                          # validation_policies.auto_approve_confidence_threshold: 0.95
│   └── personas/translator.yaml            # Translator persona (preserves PO-/SKU-/VEND-/GmbH/numbers)
├── prompts/
│   └── translation.md                      # Task prompt asking for JSON {"translated_text": ..., "confidence": ...}
├── workflows/
│   └── ingestion/nodes.py                  # detect_language, route_after_language, translate nodes
└── tests/
    └── unit/
        ├── test_language_and_translation.py# 11 test cases covering EN/DE/ES/FR detection, routing & translation
        └── test_language_and_translation.log# Detailed grouped log
```

---

## 3. End-to-End Detection & Translation Flow

```mermaid
flowchart TD
    RAW["Raw Extracted Text\n(+ optional email_metadata.language hint)"] --> STRIP["Strip emails, PO/SKU codes,\nnumbers & punctuation"]
    STRIP --> LEN{"Cleaned text\n>= 20 chars?"}
    LEN -->|No| HINT1["Return (hint, 0.5)\nor ('en', 0.0) if no hint"]
    LEN -->|Yes| DET["Thread-locked langdetect\n(DetectorFactory.seed = 0)"]
    DET --> LOW{"prob < 0.60\nAND hint exists?"}
    LOW -->|Yes| HINT2["Return (hint, 0.6)"]
    LOW -->|No| RES["Return (iso_lang, round(prob, 4))"]

    HINT1 --> GATE
    HINT2 --> GATE
    RES --> GATE{"lang == 'en' AND\nconf >= 0.90?"}
    GATE -->|Yes| SKIP["Skip Translation!\nenglish_text = raw_text\ntranslation_confidence = None"]
    GATE -->|No| SPLIT["Split pages by PAGE_SEPARATOR\nMap 'de'->'German', 'es'->'Spanish', etc."]
    SPLIT --> CALL["For each page: llm.complete_json()\nmodel=LLM_TRANSLATION_MODEL\nsystem=persona('translator')\n(up to 2 attempts on invalid JSON)"]
    CALL --> CLAMP["Clamp confidence to [0.0, 1.0]"]
    CLAMP --> NUMS{"Any digits in source page\nmissing from translation?"}
    NUMS -->|Yes| HALF["conf = conf * 0.5\nLog WARNING dropped numbers"]
    NUMS -->|No| KEEP["Keep page confidence"]
    HALF --> AGG["Join pages with PAGE_SEPARATOR\nOverall conf = min(page confidences)"]
    KEEP --> AGG
```

---

## 4. Detailed Script Walkthrough

### A. `core_agents/language.py`
- **Deterministic & Thread-Safe:** `langdetect` uses a random seed by default and loads language profiles lazily (which is not thread-safe!). At import time, `core_agents/language.py` sets `DetectorFactory.seed = 0`, calls `init_factory()` once upfront, and wraps `detect_langs()` in `_LOCK = threading.Lock()` so concurrent ingestion worker threads never race.
- **Regex Cleaning Order:**
  1. `_EMAIL`: removes `user@domain.com`
  2. `_CODES`: removes uppercase tokens like `PO-1004`, `SKU-301`, `RE-2025-004`
  3. `_NOISE`: replaces digits, underscores, and symbols with spaces
- **Hint Normalization:** `hint = (hint or "").strip().lower()[:2] or None` cleanly converts locale tags like `"de-DE"` into ISO 639-1 `"de"`.
- **`LANGUAGE_NAMES` & `format_language(code, empty="-")`:** Maintains a comprehensive ISO 639-1 code-to-name dictionary covering all `langdetect` languages and formats codes consistently as `"Full Name (code)"` (e.g., `"German (de)"`, `"English (en)"`, `"Spanish (es)"`) for HTML/PDF audit reports (with a matching formatter in `streamlit_ui/lib/views.py` for dashboard metrics and document headers).

### B. `core_agents/translation.py`
- **Shared `LANGUAGE_NAMES`:** Imports `LANGUAGE_NAMES` from `core_agents/language.py` to map ISO codes to readable names for the prompt (`"Translate the following invoice text from German to English."`). Unknown ISO codes pass through gracefully as-is.
- **`_numbers(text) -> set[str]`:** Uses `\d+(?:[.,]\d+)*` and strips `.` and `,` so European `"1.760,00"` and English `"1,760.00"` both normalize to `"176000"`—no false alarms when decimal separators switch from comma to dot, while genuinely missing amounts (`"176000"` absent!) immediately trigger the `0.5×` penalty!
- **`_translate_page(...)` Retry Loop:** Allows 2 attempts. If the LLM returns empty `translated_text`, non-numeric confidence, or invalid JSON, it appends `"Your previous answer was invalid (<exc>). Return ONLY the JSON object."` and retries while keeping the exact same `translator` system persona.
- **`TranslationResult`:** Validated Pydantic model `{text: str, confidence: float (0..1), model: str}`.

### C. Connection to Auto-Approval (`rules.yaml`)
| Source Language | Translation Confidence | Discrepancies | Resulting System Recommendation |
|---|---|---|---|
| English (`conf >= 0.90`) | `None` *(not translated)* | `0` | **`approve`** |
| German → English | `0.98` (`>= 0.95`) | `0` | **`approve`** |
| Spanish → English | `0.95` *(exact threshold)* | `0` | **`approve`** |
| Spanish → English | `0.80` (`< 0.95`) | `0` | **`manual_review`** *(blocked by confidence threshold)* |
| German → English (1 number dropped!) | `0.96 × 0.5 = 0.48` (`< 0.95`) | `0` | **`manual_review`** *(caught by dropped-number guard)* |

---

## 5. Automated Tests & Grouped Log

- **Test Script:** [tests/unit/test_language_and_translation.py](../../tests/unit/test_language_and_translation.py) (11 test cases across 8 test functions)
- **Grouped Log:** [tests/unit/test_language_and_translation.log](../../tests/unit/test_language_and_translation.log)

### Complete Test Coverage Table
| # | Test Function | What It Verifies |
|---|---|---|
| 1 | `test_detect_language_multilingual_invoices` (4 params: `en`, `de`, `es`, `fr`) | Strips injected email + `PO-1004` + `SKU-301` + numbers and detects all 4 languages with `>= 0.90` confidence. |
| 2 | `test_detect_language_short_text_and_metadata_hint` | Short numeric-only invoice uses normalized hint `("de", 0.5)` from `"de-DE"`, or conservative `("en", 0.0)` with no hint. |
| 3 | `test_detect_language_uses_hint_on_low_confidence_and_exception` | Probability `0.45 < 0.6` falls back to hint `("es", 0.6)`; `LangDetectException` degrades to `(hint, 0.5)` / `("en", 0.0)`. |
| 4 | `test_route_after_language_skips_only_confident_english` | Verifies exact `0.90` boundary (`0.95`/`0.90` → `parse_structured`; `0.89`/German → `translate`; `status="failed"` → `handle_failure`). |
| 5 | `test_translate_page_by_page_and_min_confidence` | 2-page German text invokes LLM per page with `"German"`, preserves `PAGE_SEPARATOR`, returns `min(0.99, 0.93) = 0.93`. |
| 6 | `test_translate_dropped_numbers_halves_confidence` | Source contains `1760,00` omitted in translated reply → logs `WARNING` and halves `0.96 → 0.48`. |
| 7 | `test_translate_clamps_confidence_and_retries_invalid_output` | Empty first reply triggers retry #2; out-of-range `1.75` confidence clamped to `1.0`. |
| 8 | `test_translate_empty_input_and_exhausted_retries_raise` | Blank/separator-only input and 2 consecutive invalid LLM replies raise `LLMOutputError`. |

### Real Log Excerpt from `tests/unit/test_language_and_translation.log`

```text
2026-11-20 04:55:43 | INFO    | test_language_and_translation | === START: Language Detection & Translation Unit Tests ===
2026-11-20 04:55:43 | INFO    | test_language_and_translation | --- [1/8] Detecting language=de ---
2026-11-20 04:55:43 | INFO    | test_language_and_translation |   detected=(de, 1.0000) | expected=de | text=Rechnung fuer Transportkisten und Sicherheitswesten. Zahlbar innerhalb von dreis...
2026-11-20 04:55:43 | INFO    | test_language_and_translation | PASS [1/8-de]: Correctly detected de with confidence 1.0000
2026-11-20 04:55:43 | INFO    | test_language_and_translation | --- [4/8] route_after_language enforces english_min_confidence (0.90) ---
2026-11-20 04:55:43 | INFO    | test_language_and_translation |   state={'source_language': 'en', 'language_confidence': 0.9} -> route=parse_structured
2026-11-20 04:55:43 | INFO    | test_language_and_translation |   state={'source_language': 'en', 'language_confidence': 0.89} -> route=translate
2026-11-20 04:55:43 | INFO    | test_language_and_translation | --- [5/8] Multi-page translation splits on PAGE_SEPARATOR and takes weakest page confidence ---
2026-11-20 04:55:43 | INFO    | test_language_and_translation |   pages_called=2 | confidence=0.9300 | model=fake
2026-11-20 04:55:43 | INFO    | test_language_and_translation | --- [6/8] Dropped source numbers trigger 0.5x confidence penalty ---
2026-11-20 04:55:43 | WARNING | core_agents.translation | translation dropped numbers ['176000']; lowering confidence
2026-11-20 04:55:43 | INFO    | test_language_and_translation |   reported_conf=0.96 -> penalized_conf=0.4800 (dropped 1760.00)
2026-11-20 04:55:43 | INFO    | test_language_and_translation | PASS [6/8]: Missing numeric tokens halved confidence from 0.96 -> 0.48
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_language_and_translation.py -v
```

---

## 6. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Domain Glossary Enforcement** | Translates page by page using LLM prompts with dropped-number confidence penalty (`0.5x`). | Load an optional `config/glossary.yaml` of accounting/logistics terms (e.g., VAT/MwSt/IVA, Incoterms) so translations stay consistent across vendors. |
| **Mixed-Language Document Handling** | Detects one primary language per document and skips translation if detected as English. | Run per-page or per-section language detection so bilingual invoices (e.g., English header + German line descriptions) translate non-English sections accurately. |
| **Non-Latin Script Support** | Configured for Latin European languages (`eng`, `spa`, `deu`, `fra`, `ita`, `nld`). | Extend Tesseract packs (`TESS_LANGS`) and language-hint rules for CJK, Arabic, and Cyrillic supplier invoices. |
| **Confidence-Triggered Retry** | Drops confidence by `0.5x` when source numeric tokens are missing in translated text. | Automatically trigger one targeted re-translation pass with an explicit numeric-preservation prompt before lowering confidence. |
