# Structuring Extracted Invoice Data Guide

> **Audience:** Written for anyone—including finance reviewers and developers. It explains how free-form English invoice text is turned into strictly typed, auditable financial records (exact decimal money so cents are never lost, native calendar dates, standardized 3-letter currency codes, and clean numbered line items), how unreadable values are flagged gently instead of crashing an invoice, and how deterministic fallbacks rescue missing PO or vendor numbers without calling an AI.

---

## 1. What This Feature Does (in Plain English)

After extraction and translation, an invoice is still just plain text—something like:
> `"Invoice RE-2025-004 | Date: 02.05.2025 | HafenLogistik GmbH | 40 x € 25,00 = € 1.000,00 | Total: € 1.760,00"`

A computer cannot compare `"€ 1.760,00"` against an ERP Purchase Order or run SQL sums on `"02.05.2025"` until those strings are turned into clean, typed columns.

Our **Structuring & Parsing Layer** transforms raw English text into a verified `ExtractedInvoice` in three carefully separated steps:
1. **AI Structured Parsing (`core_agents/parsing.py → _call_llm`):** Sends the translated invoice text to our reasoning model (`LLM_REASONING_MODEL` — Claude Haiku 4.5) using the `invoice_parser.yaml` persona and `prompts/invoice_parsing.md`. The AI's *only* job is to parse printed values into a JSON object (`header`, `line_items`, `extras`). It is strictly forbidden from doing math, inventing missing values, or fixing broken dates.
2. **Lenient Type Coercion (`core_agents/coerce.py`):** Pure Python helpers convert every printed string into exact types:
   - **Money & Quantities → `Decimal`:** Handles European (`1.234,56`, `€ 12,50`), US (`1,234.56`, `1,250`), and accounting negatives (`(250.75)` → `-250.75`). Uses Python `Decimal` everywhere—never binary `float`, which loses cents!
   - **Dates → `datetime.date`:** Parses 13 common international formats (`2025-05-02`, `02.05.2025`, `02/05/2025`, `25-May-2025`, `2 May 2025`, `May 2, 2025`, ISO timestamps with `T`, etc.).
   - **Currencies → 3-letter ISO code:** Maps `$ → USD`, `€ → EUR`, `₹ → INR`, `£ → GBP`, `US$ → USD`, `eur → EUR`. Unknown currencies like `JPY` stay `"JPY"` so Data Validation can reject them explicitly.
   - **Graceful handling of unreadable values:** If an invoice prints a typo like `"31/31/2025"` or `"sixty"`, **the invoice does not crash**—the field becomes `None` and the raw bad string is recorded inside `extras["invalid_fields"]`, which Data Validation immediately flags as `invalid_data_type`.
3. **Deterministic Fallbacks & Strict Domain Models (`core_agents/parsing.py` + `core_agents/domain.py`):**
   - If the AI missed a `po_number`, `vendor_id` (`VEND-004`), or currency symbol, pure regex fallbacks scan the invoice text and e-mail subject and log what they filled inside `extras["derived"]`.
   - Empty phantom rows are dropped and remaining line items are cleanly renumbered `1..N`.
   - Strict Pydantic models (`extra="forbid"`) guard every field name, enforce unique `line_no`, and serialize `Decimal` as exact strings in JSON mode for LangGraph checkpoints.

---

## 2. Where Everything Lives in the Project

```text
.
├── core_agents/
│   ├── coerce.py                         # Pure parsers: parse_decimal, parse_date, normalize_currency, clean_text
│   ├── parsing.py                        # _call_llm (2 retries), build_invoice (pure), parse_invoice (non-invoice guard)
│   └── domain.py                         # ExtractedInvoice, InvoiceHeader, LineItem, Discrepancy, Correction, HumanDecision
├── config/
│   └── personas/invoice_parser.yaml      # Specialist parser system persona (parses printed values only)
├── prompts/
│   └── invoice_parsing.md                # Jinja2 task prompt injecting OUTPUT_SHAPE JSON template
├── workflows/
│   └── ingestion/nodes.py                # parse_structured node storing parsed JSON in graph state & Postgres
└── tests/
    └── unit/
        ├── test_structuring.py           # 36 test cases across 8 functions covering coerce, parsing, fallbacks & domain
        └── test_structuring.log          # Detailed grouped log
```

---

## 3. End-to-End Structuring Pipeline

```mermaid
flowchart TD
    TXT["English Invoice Text\n+ Optional EmailMetadata"] --> LLM["_call_llm() (max 2 attempts)\nLLM_REASONING_MODEL + invoice_parser persona"]
    LLM --> SHAPE{"Valid JSON with\ndict 'header' &\nlist 'line_items'?"}
    SHAPE -->|No & attempt 1| RETRY["Append error hint & retry\n(preserving system persona)"]
    RETRY --> LLM
    SHAPE -->|Yes| BUILD["build_invoice() — Pure Python"]

    BUILD --> COERCE["core_agents/coerce.py\n- subtotal/tax/total/qty/price -> Decimal\n- invoice_date/due_date -> date\n- currency -> ISO 3-letter\n- text -> clean_text()"]
    COERCE --> INVALID["Unreadable non-empty value?\n-> field = None\n-> extras['invalid_fields'][path] = raw"]
    INVALID --> FALLBACK["Deterministic Fallbacks (no LLM):\n1. po_number from text / email subject\n2. vendor_id via \\bVEND-\\d+\\b\n3. currency via symbol_map scan\n-> recorded in extras['derived']"]
    FALLBACK --> LINES["Drop blank rows\nRenumber line_no 1..N"]
    LINES --> GUARD{"Any core invoice field\nor line item present?"}
    GUARD -->|No| ERR["Raise ValueError\n('does not look like an invoice')\n-> data/failed/"]
    GUARD -->|Yes| MODEL["ExtractedInvoice\n(strict Pydantic, exact Decimal JSON)"]
```

---

## 4. Detailed Script-by-Script Walkthrough

### A. `core_agents/coerce.py` — International Number, Date & Currency Coercion
| Function | Concrete Input Examples | Exact Output | Edge-Case Rules |
|---|---|---|---|
| `parse_decimal(value)` | `"1.234,56"`, `"1,234.56"`, `"€ 12,50"`, `"1,250"`, `"(250.75)"`, `40`, `True`, `"N/A"` | `Decimal("1234.56")`, `Decimal("1234.56")`, `Decimal("12.50")`, `Decimal("1250")`, `Decimal("-250.75")`, `Decimal("40")`, `None`, `None` | If both `,` and `.` appear, the right-most separator is the decimal point. If only `,` appears with 3 trailing digits (`"1,250"`), treats `,` as thousands; otherwise European decimal (`"12,50"`). Explicitly rejects Python `bool` (`isinstance(True, int)` trap!). |
| `parse_date(value)` | `"2025-05-02"`, `"2025-05-02T14:30:00Z"`, `"02.05.2025"`, `"02/05/2025"`, `"25-May-2025"`, `"2 May 2025"`, `"May 2, 2025"`, `"31/31/2025"` | `date(2025, 5, 2)` ... `None` | Strips `T...` timestamp suffix on ISO strings, tries all 13 `_DATE_FORMATS`, passes `date`/`datetime` objects straight through, returns `None` on impossible dates. |
| `normalize_currency(value, map)` | `"€"`, `"$"`, `"₹"`, `"£"`, `"US$"`, `"eur"`, `"JPY"`, `"   "` | `"EUR"`, `"USD"`, `"INR"`, `"GBP"`, `"USD"`, `"EUR"`, `"JPY"`, `None` | Exact map match first → 3-letter ISO regex → substring symbol match (`US$`) → uppercase fallback so Data Validation flags unknown currencies. |
| `clean_text(value)` | `"  HafenLogistik  \n GmbH \t "`, `"   "` | `"HafenLogistik GmbH"`, `None` | Collapses internal newlines/tabs/multiple spaces into single spaces; turns blank strings into `None`. |

### B. `core_agents/parsing.py` — LLM Parsing & Deterministic Enrichment
- **`OUTPUT_SHAPE` & Placeholder Sanitization:** `OUTPUT_SHAPE` is dynamically generated from `InvoiceHeader.model_fields` and `LineItem.model_fields` so the JSON schema shown to the LLM never drifts out of sync with the Python domain models. Before coercion, `_strip_schema_placeholder()` converts literal template echoes (`"string or null"`, `"string"`, `"integer"`, `"<...>"`) to `None` so small fallback models cannot bypass non-invoice rejection or populate `"STR"` / `invalid_fields` noise.
- **Local Ollama Fallback Guard (Ollama-only):** When AWS Bedrock succeeds, `parse_invoice()` runs unmodified. Only when `llm.last_served_model()` is a local Ollama fallback (`ollama_chat/` / `ollama/`), `_looks_like_invoice_text()` verifies genuine billing labels + monetary evidence (rejecting non-invoices such as architecture diagrams cleanly to `data/failed/`) and `_sanitize_ollama_data()` drops ungrounded hallucinations while backfilling empty fields from the English invoice text.
- **Concrete Example of `build_invoice()` Output:**
  ```json
  {
    "header": {
      "invoice_no": "RE-2025-004", "invoice_date": null, "due_date": "2025-06-01",
      "po_number": "PO-1004", "vendor_id": "VEND-004", "vendor_name": "HafenLogistik GmbH",
      "currency": "EUR", "subtotal": "1600.00", "tax_amount": null, "total_amount": "1760.00"
    },
    "line_items": [
      {"line_no": 1, "item_code": "SKU-301", "description": "Crates", "qty": "40", "unit_price": "25.00", "total": "1000.00"}
    ],
    "extras": {
      "iban": "DE89370400440532013000",
      "invalid_fields": {"header.invoice_date": "99/99/2025", "header.tax_amount": "approx"},
      "derived": {"po_number": "found in invoice text / e-mail subject"}
    }
  }
  ```
- **Why Separate `extras` JSONB?** Format-specific fields that vary by country (IBAN, VAT registration, payment terms, `invalid_fields`, `derived`, `corrected_fields`) go into PostgreSQL's `extras JSONB` column rather than cluttering core typed columns.

### C. `core_agents/domain.py` — Shared Data Contracts
- **Enums:** `InvoiceStatus`, `FINAL_STATUSES`, `FileType`, `SUPPORTED_EXTENSIONS`, `Action`, `ACTION_SEVERITY` (`reject→critical`, `manual_review→major`, `flag→minor`, `info→info`), `Recommendation`, `HumanAction`, `FinalDecision`, `SourceType`.
- **Invoice Models (`extra="forbid"`):** `InvoiceHeader`, `LineItem` (`line_no >= 1`), `ExtractedInvoice` (`@model_validator` rejects duplicate `line_no` values).
- **HITL Models:**
  - `Correction`: Validates `field_path` strictly via `FIELD_PATH_RE` (`header.<valid_header_field>` or `line_items[<1-based-line_no>].<valid_line_field>`). Rejects `line_items[1].line_no` or unknown columns!
  - `HumanDecision`: Enforces that `corrections` can **only** be sent with `action="manual_review"` and no `field_path` may appear twice in one submission.

---

## 5. Automated Tests & Grouped Log

- **Test Script:** [tests/unit/test_structuring.py](../../tests/unit/test_structuring.py) (36 parametrized & unit test cases across 8 functions)
- **Grouped Log:** [tests/unit/test_structuring.log](../../tests/unit/test_structuring.log)

### Complete Test Coverage Table
| # | Test Function | What It Verifies |
|---|---|---|
| 1 | `test_coerce_parse_decimal_formats` (16 params) | EU/US decimals, currency prefixes, thousands separators, `(250.75)` negatives, numeric types, bool/None/invalid rejection. |
| 2 | `test_coerce_parse_date_formats` (14 params) | ISO dates & `T` timestamps, EU dots/slashes/dashes, month names, Python `date`/`datetime`, impossible dates (`31/31/2025`). |
| 3 | `test_coerce_currency_and_clean_text` | Symbol map (`€`, `$`, `₹`, `£`, `US$`), ISO case normalization, unknown currency pass-through, whitespace collapsing. |
| 4 | `test_build_invoice_lenient_coercion_and_invalid_fields` | Unreadable date/tax/qty recorded in `extras["invalid_fields"]`; blank & non-dict lines dropped; remaining lines renumbered `[1, 2]`. |
| 5 | `test_build_invoice_deterministic_fallbacks_from_text_and_metadata` | Rescues missing `po_number` (e-mail subject), `vendor_id` (`VEND-001`), and `currency` (`GBP` from `£`) and records all 3 in `extras["derived"]`. |
| 6 | `test_parse_invoice_retries_bad_structure_and_rejects_non_invoice` | Retries malformed `line_items` shape once; strips echoed schema placeholders (`"string or null"`); raises `ValueError` for non-invoice documents (including architecture diagrams under Ollama fallback); verifies clean Ollama fallback extraction on real invoices. |
| 7 | `test_domain_models_strictness_decimal_json_and_unique_lines` | `extra="forbid"`, stringified exact Decimal in `model_dump(mode="json")`, duplicate `line_no` rejection, and `Discrepancy.severity`. |
| 8 | `test_correction_and_human_decision_validators` | Blocks invalid `field_path`s, blocks corrections with `action="approve"`, blocks duplicate correction paths. |

### Real Log Excerpt from `tests/unit/test_structuring.log`

```text
2026-11-20 04:55:46 | INFO    | test_structuring | === START: Structuring Extracted Data Unit Tests (Coerce, Parsing, Domain) ===
2026-11-20 04:55:46 | INFO    | test_structuring |   [1/8] parse_decimal('1.234,56') -> Decimal('1234.56') | PASS
2026-11-20 04:55:46 | INFO    | test_structuring |   [1/8] parse_decimal('(250.75)') -> Decimal('-250.75') | PASS
2026-11-20 04:55:46 | INFO    | test_structuring |   [2/8] parse_date('02.05.2025') -> datetime.date(2025, 5, 2) | PASS
2026-11-20 04:55:46 | INFO    | test_structuring | --- [4/8] build_invoice lenient coercion tracks unreadable values in extras['invalid_fields'] ---
2026-11-20 04:55:46 | INFO    | test_structuring |   header={... 'po_number': 'PO-1004', 'currency': 'EUR', 'total_amount': Decimal('1760.00')} | line_nos=[1, 2] | invalid_fields={'header.invoice_date': '99/99/2025', 'header.tax_amount': 'approx', 'line_items[4].qty': 'sixty'}
2026-11-20 04:55:46 | INFO    | test_structuring | --- [5/8] build_invoice deterministic fallbacks (PO, vendor_id, currency symbol) ---
2026-11-20 04:55:46 | INFO    | test_structuring |   derived={'po_number': 'found in invoice text / e-mail subject', 'vendor_id': 'found in invoice text', 'currency': 'symbol £ in invoice text'} | po=PO-1001 | vendor_id=VEND-001 | currency=GBP
2026-11-20 04:55:46 | INFO    | test_structuring | PASS [8/8]: All Correction & HumanDecision validator rules verified
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_structuring.py -v
```

---

## 6. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Per-Field Extraction Confidence** | Tracks unreadable fields in `extras['invalid_fields']` and derived fields in `extras['derived']`, without per-field numeric confidence scores. | Emit per-field confidence scores (`0.0–1.0`) so `1_Review.py` can visually highlight low-confidence fields for faster auditor inspection. |
| **Additional Financial Fields** | Parses core header fields (`invoice_no`, `po_number`, `vendor_id`, `currency`, `subtotal`, `tax_amount`, `total_amount`) and line items. | Extend `domain.py` with optional bank/IBAN details, payment terms (`Net 30`), discount lines, and credit-note reference numbers. |
| **Vendor-Specific Few-Shot Templates** | Uses a single universal structuring prompt (`prompts/invoice_parsing.md`) for all suppliers. | Allow optional per-vendor extraction hints for recurring suppliers with unusual layouts or custom SKU formats. |
| **Structured JSON Mode Enforcement** | Parses LLM JSON responses with resilient cleanup and Pydantic coercion. | Enable provider-native structured outputs / JSON Schema tool-calling where supported to reduce parse retries. |
