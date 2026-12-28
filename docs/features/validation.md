# Invoice Data Validation & Business Validation Guide (`rules.yaml` + `mock-erp` + LiteLLM)

> **Audience:** Written for anyone—including finance auditors, compliance reviewers, and engineers. It explains how every invoice goes through **two hybrid audit stages (Deterministic Rule Engine + LiteLLM Semantic Review)** driven by human-editable YAML files (`config/rules.yaml`, `config/pipeline.yaml`, and specialist personas in `config/personas/`): first checking the invoice's own completeness, arithmetic, dates, OCR clarity, and source-text consistency (**Data Validation**), and then verifying every line item, price, quantity, currency, vendor, tax rate, and commercial semantics against official ERP records over HTTP (**Business Validation** via `mock-erp`).

---

## 1. Why Hybrid Validation Matters (Deterministic Rules + LLM Semantic Review)

Finance teams need **both** mathematical precision and contextual understanding:
- **Layer 1 — 100% Deterministic Python `Decimal` Rule Engine (Authoritative):** Checks required fields, exact accepted currencies, exact rounding arithmetic, ERP PO/vendor/SKU existence, and exact percentage tolerances (`±5%` price, `0%` quantity, `±2%` tax). An LLM can never silently miss a 6% overcharge or override a hard `reject` policy.
- **Layer 2 — LiteLLM Semantic Review (Additive & Fail-Soft):** Runs immediately after Layer 1 in both validation agents via the shared LiteLLM Router (`integrations/llm.py` → `LLM_REASONING_MODEL` with automatic cross-model failover). It catches anomalies that purely numeric checks miss:
  - In **Data Validation** (`data_validator.yaml` + `prompts/data_validation.md`): uncaptured discounts, credit-note signs, surcharges/shipping fees mentioned in the English invoice text, duplicate or negative line items, and extracted-vs-text mismatches.
  - In **Business Validation** (`business_validator.yaml` + `prompts/business_validation.md`): item codes that match the PO numerically while their billed description or unit of measure disagrees with the PO, vendor entity/jurisdiction anomalies, or suspicious pricing patterns clustered right under tolerance thresholds.
- **Safety Guardrails (`core_agents/validation_llm.py`):**
  - **Fail-soft:** Any LLM timeout, outage, or malformed JSON logs a warning and preserves all deterministic findings cleanly—it never crashes the validation node.
  - **No unauthorized rejections:** Hard `reject` actions stay strictly deterministic; LLM findings are clamped to `pipeline.validation_llm.allowed_actions` (`info`, `flag`, `manual_review`), prefixed with `llm_`, truncated to PostgreSQL `VARCHAR(64)` column limits, deduplicated, and capped at `max_findings` (`5`).

Both YAML config files are **mounted read-only into the `agent` container** (`./config:/app/config:ro`) and validated at startup by Pydantic (`config/rules.py`):
1. **`config/rules.yaml`** *(business policies provided by Finance):* Required fields, accepted currencies (`USD`, `EUR`, `INR`, `GBP`), currency symbols, exact ERP tolerances (`±5%` unit price, `0%` quantity, `±2%` tax), and policy actions (`flag`, `manual_review`, `reject`, auto-approve confidence `0.95`).
2. **`config/pipeline.yaml`** *(operational thresholds):* Actions for additional edge cases (PO not found, vendor mismatch, unreadable values, future dates, partial invoices), arithmetic rounding tolerance (`0.05`), minimum OCR confidence (`60`), minimum vendor-name similarity (`0.60`), and `validation_llm` settings (`enabled`, `max_findings`, `max_text_chars`, `default_action`, `allowed_actions`).

---

## 2. Where Everything Lives in the Project

```text
.
├── config/
│   ├── rules.yaml                        # Finance business rules (required fields, tolerances, currencies, policies)
│   ├── pipeline.yaml                     # Operational check actions, rounding tolerance (0.05), OCR, fuzzy & validation_llm settings
│   ├── rules.py                          # Pydantic validators (Rules, Pipeline, ValidationLlmCfg) + signed exact deviation_pct()
│   └── personas/
│       ├── data_validator.yaml           # System persona for Data Validation LLM semantic review
│       └── business_validator.yaml       # System persona for Business Validation LLM ERP review
├── prompts/
│   ├── data_validation.md                # Jinja2 prompt for Invoice Data Validation LLM review
│   └── business_validation.md            # Jinja2 prompt for ERP Business Validation LLM review
├── core_agents/
│   ├── validation_llm.py                 # Shared DB-safe sanitizer (llm_ prefix, action clamping, dedupe, max_findings cap)
│   ├── data_validation.py                # Stage 1: 8 deterministic checks + review_invoice_data_with_llm()
│   └── business_validation.py            # Stage 2: enrich_from_po() + deterministic ERP checks + review_business_with_llm()
├── integrations/
│   ├── erp_client.py                     # HTTP client talking to http://mock-erp:8000 (cache + 404 + 3x retry)
│   └── llm.py                            # LiteLLM Router gateway (LLM_REASONING_MODEL with cross-model failover)
├── a2a_servers/adk/
│   └── validation_agent.py               # Google ADK SequentialAgent (`adk-validation-agent` at /a2a/v1/validation):
│                                         #   4 read/validate/build stages via ADK McpToolset -> mcp-validation (zero DB writes)
├── workflows/
│   └── validation/nodes.py               # prepare_validation (delegates via A2A SSE to adk-validation-agent when A2A_ENABLED)
│                                         #   -> data_validation -> business_validation -> atomic DB report commit & HITL interrupt()
└── tests/
    └── unit/
        ├── test_data_validation.py       # 11 unit tests for rules.yaml, pipeline.yaml, 8 data checks & LLM semantic review
        ├── test_data_validation.log      # Grouped log for test_data_validation.py
        ├── test_business_validation.py   # 11 unit tests for ERP checks, boundaries, ErpClient HTTP & LLM ERP review
        └── test_business_validation.log  # Grouped log for test_business_validation.py
```

---

## 3. Two-Stage Hybrid Validation Flow

```mermaid
flowchart TD
    EFF["Effective Invoice\n(Original Extracted + All Human Corrections)"] --> ENRICH["enrich_from_po()\nIf vendor_id missing & po_number present:\nGET /po/{po} -> fill vendor_id in extras['derived']"]

    ENRICH --> DV["STAGE 1: Data Validation Agent\n(core_agents/data_validation.py)\nLayer 1: 8 deterministic rules.yaml/pipeline.yaml checks\nLayer 2: LiteLLM semantic check vs English text (data_validator.yaml)\n[Fail-soft, actions clamped to info/flag/manual_review]"]

    DV --> BV["STAGE 2: Business Validation Agent\n(core_agents/business_validation.py + ErpClient)"]
    BV -->|GET /po/{po}| ERP["mock-erp HTTP API\n(http://mock-erp:8000)"]
    BV -->|GET /vendor/{vid}| ERP
    BV -->|GET /sku/{code}| ERP

    ERP -->|"5xx / Timeout\nafter 3 retries"| DOWN["Raise ErpUnavailableError\n-> status = 'validation_error'\n(NEVER auto-approved!)"]
    ERP -->|"200 / 404"| BVLLM["Layer 2: LiteLLM semantic ERP review\nvs HTTP erp_snapshot (business_validator.yaml)\n[Skipped if PO missing/404; fail-soft]"]
    BVLLM --> OUT["Combined Discrepancy list (1 row per mismatch)\n+ erp_snapshot (PO, Vendor, SKUs, expected_tax)\n-> Reporting Agent"]
```

---

## 4. Complete Check-by-Check Breakdown

### A. Stage 1 — Invoice Data Validation (`core_agents/data_validation.py`)
Every check is a pure function reading `ExtractedInvoice`, `Rules`, `Pipeline`, and `ocr_confidence`:

| # | Check Code | What It Checks | Tolerance / Threshold | Action | Severity |
|---|---|---|---|---|---|
| 1 | `missing_required_field` | Header must have `invoice_no`, `invoice_date`, `vendor_id`, `currency`, `total_amount` | Non-empty | `flag` | `minor` |
| 2 | `no_line_items` / `missing_required_field` | At least 1 line item; every line must have `item_code`, `description`, `qty`, `unit_price`, `total` | Non-empty | `manual_review` / `flag` | `major` / `minor` |
| 3 | `invalid_data_type` | Any entry present in `extras["invalid_fields"]` (e.g., `"31/31/2025"`, `"sixty"`) | Exact | `flag` | `minor` |
| 4 | `invalid_currency` | `header.currency` must be in `rules.accepted_currencies` (`USD`, `EUR`, `INR`, `GBP`) | Exact | **`reject`** | **`critical`** |
| 5 | `line_total_mismatch` | `abs((qty * unit_price).quantize(0.01) - line.total) <= 0.05` | `±0.05` | `manual_review` | `major` |
| 6a | `subtotal_mismatch` | `abs(sum(line.total) - header.subtotal) <= 0.05` | `±0.05` | `manual_review` | `major` |
| 6b | `total_mismatch` | `abs((subtotal or sum(lines)) + tax_amount - total_amount) <= 0.05` | `±0.05` | `manual_review` | `major` |
| 7 | `invalid_dates` | `invoice_date <= today + 1 day` (timezone cushion) AND `due_date >= invoice_date` | Calendar date | `flag` | `minor` |
| 8 | `low_ocr_confidence` | If OCR ran, `ocr_confidence >= 60.0` | `>= 60` | `flag` | `minor` |
| 9 | `llm_*` *(Layer 2)* | LiteLLM semantic review (`data_validator.yaml` + `prompts/data_validation.md`) comparing structured fields vs English invoice text (missed discounts, credits, duplicate/negative lines, text mismatches) | Capped at `max_findings=5`; fail-soft | `info` / `flag` / `manual_review` *(never `reject`)* | `info` / `minor` / `major` |

### B. Stage 2 — Business Validation vs ERP (`core_agents/business_validation.py`)
First, `enrich_from_po(invoice, erp)` checks if `vendor_id` is empty while `po_number` is present—if so, it fetches the PO via HTTP and fills `vendor_id` without overwriting any already-printed `vendor_id`. Then `validate_against_erp()` runs:

| Check Code | What It Compares Against `mock-erp` | Tolerance / Rule | Action | Concrete Example |
|---|---|---|---|---|
| `po_missing` | `header.po_number` is blank | Must exist | `manual_review` | Invoice & e-mail had no PO number |
| `po_not_found` | `GET /po/{po_number}` returns `404` | Must exist in ERP | **`reject`** | `PO-9999` not in ERP |
| `vendor_mismatch` | `header.vendor_id` vs `po["vendor_id"]` | Case/space-insensitive match | **`reject`** | Invoice says `VEND-999`, PO says `VEND-004` |
| `vendor_not_found` | `GET /vendor/{po.vendor_id}` returns `404` | Must exist in vendor master | **`reject`** | Orphan PO vendor |
| `vendor_name_mismatch` | Fuzzy `SequenceMatcher` similarity (`header.vendor_name` vs ERP `vendor_name`) | `>= 0.60` | `flag` | `"Totally Different Corp"` vs `"HafenLogistik GmbH"` |
| `currency_mismatch` | `header.currency` vs PO line-item currencies | Exact match (no FX conversion) | **`reject`** | Invoice `USD` vs PO `EUR` |
| `item_not_on_po` | Matches invoice line to PO line by `item_code` (case/space insensitive), then falls back to exact `description` match | Must match an unused PO line | `manual_review` | `SKU-999` billed but never ordered |
| `sku_not_found` | `GET /sku/{item_code}` returns `404` | Must exist in SKU master | `manual_review` | Unknown SKU code |
| `qty_mismatch` | Signed `deviation_pct(inv_qty, po_qty)` | `<= 0%` (exact match required) | `manual_review` | Billed `41` vs PO `40` (`+2.50%`) |
| `price_mismatch` | Signed `deviation_pct(inv_price, po_price)` | `<= 5%` (`+5.00%` passes; `+5.01%` flags!) | `manual_review` | Billed `11.00` vs PO `10.00` (`+10.00%`) |
| `po_line_not_invoiced` | PO line omitted from this invoice (partial delivery/billing) | Informational only | **`info`** *(never blocks approve)* | PO had 2 lines, invoice bills 1 |
| `tax_mismatch` | Invoice `tax_amount` vs `sum(line_amount * sku.gst_rate / 100)` | `<= 2%` | `manual_review` | Invoice tax `+5.25%` above 10% GST |
| `tax_missing` | `tax_amount` is `None` even though SKU GST produces `expected_tax > 0` | Present if GST > 0 | `flag` | Tax omitted on taxable goods |
| `llm_*` *(Layer 2)* | LiteLLM semantic ERP review (`business_validator.yaml` + `prompts/business_validation.md`) over the HTTP-fetched `erp_snapshot` (description/UoM conflicts, vendor anomalies, tolerance-boundary patterns) | Skipped if PO missing/404; capped at `max_findings=5`; fail-soft | `info` / `flag` / `manual_review` *(never `reject`)* | Item code matches SKU-301, but description bills office chairs instead of `Transportkisten` |

### C. `integrations/erp_client.py` — HTTP Service Boundary Client
- **Per-session cache (`self._cache`):** Caches both `200` JSON responses *and* `404 → None` lookups within a single validation run so repeated SKU/PO checks never make duplicate network requests.
- **URL escaping:** Uses `urllib.parse.quote(id, safe="")` so special characters like `SKU/1` safely hit `/sku/SKU%2F1`.
- **Retry & Fail-Closed Reliability:** HTTP `5xx` or `httpx.TransportError` retries **3 times** (`0.5s`, `1.0s`, `1.5s` backoff) and then raises `ErpUnavailableError`. `validate_against_erp()` intentionally lets `ErpUnavailableError` propagate—including across the A2A Protocol boundary (`adk-validation-agent` maps it to typed JSON-RPC code `-32053` `ERP_UNAVAILABLE`, and `integrations/a2a_client.py` re-raises `ErpUnavailableError` without masking it or falling back)—so the LangGraph validation graph marks the invoice `validation_error` (recoverable later via `POST /invoices/{id}/revalidate`). See [A2A Protocol v1.0+ Guide](a2a_protocol.md#c-google-adk-validation-specialist-a2a_serversadkvalidation_agentpy).

---

## 5. Automated Tests & Grouped Logs

### A. Data Validation & YAML Config Suite
- **Test Script:** [tests/unit/test_data_validation.py](../../tests/unit/test_data_validation.py) (11 tests) → [tests/unit/test_data_validation.log](../../tests/unit/test_data_validation.log)

| # | Test Function | What It Verifies |
|---|---|---|
| 1 | `test_rules_yaml_and_pipeline_yaml_load_and_validate` | Loads real `rules.yaml` & `pipeline.yaml`, checks currencies, tolerances (`5/0/2`), policies, `max_review_cycles=3`, and unknown check fail-safe (`manual_review`). |
| 2 | `test_pipeline_yaml_rejects_invalid_constraints_and_unknown_keys` | Rejects `chunk_overlap >= chunk_size`, `rerank_top_n > top_k`, and typo keys (`extra="forbid"`). |
| 3 | `test_deviation_pct_exact_decimal_math` | Verifies `+5%`, `-5%`, `0 vs 0 -> 0%`, and `5 vs 0 -> 100%`. |
| 4 | `test_clean_invoice_produces_zero_findings` | Clean invoice with `ocr_confidence=92.5` returns `[]`. |
| 5 | `test_missing_required_header_and_line_fields` | Catches missing header/line fields (`flag`) and empty line list (`no_line_items -> manual_review`). |
| 6 | `test_invalid_data_type_and_invalid_currency` | Unaccepted `CHF` → `reject`; `extras["invalid_fields"]` → `invalid_data_type (flag)`. |
| 7 | `test_arithmetic_checks_and_rounding_tolerance_boundary` | Off by `0.04` passes cleanly; off beyond `0.05` emits `line_total_mismatch`, `subtotal_mismatch`, and `total_mismatch`. |
| 8 | `test_total_mismatch_when_subtotal_missing_uses_lines_sum` | Uses sum of line items (`1760.00`) when `header.subtotal` is `None`. |
| 9 | `test_date_validations_future_and_due_before_invoice` | Flags future `invoice_date` and `due_date < invoice_date`. |
| 10 | `test_ocr_confidence_threshold_boundary` | `ocr_confidence=60.0` passes; `59.9` emits `low_ocr_confidence (flag)`. |
| 11 | `test_llm_semantic_review_adds_sanitized_findings_clamps_actions_and_fails_soft` | Verifies LLM semantic findings (`llm_*`), clamping of disallowed `reject` → `flag`, `<= 64` char DB truncation, deduplication, `use_llm=False` opt-out, and fail-soft fallback on LLM outage. |

### B. Business Validation & `ErpClient` Suite
- **Test Script:** [tests/unit/test_business_validation.py](../../tests/unit/test_business_validation.py) (11 tests) → [tests/unit/test_business_validation.log](../../tests/unit/test_business_validation.log)

| # | Test Function | What It Verifies |
|---|---|---|
| 1 | `test_enrich_from_po_fills_missing_vendor_id_without_overwriting` | Fills `None` `vendor_id` from PO (`extras["derived"]`); leaves existing `VEND-999` untouched. |
| 2 | `test_clean_invoice_matches_erp_with_zero_discrepancies` | Exact match returns `0` discrepancies + complete `erp_snapshot` (`po`, `vendor`, `skus`, `expected_tax="160.00"`). |
| 3 | `test_po_missing_and_po_not_found` | Missing PO → `manual_review`; unknown PO → `reject`. |
| 4 | `test_vendor_mismatch_vendor_not_found_and_fuzzy_name_mismatch` | Wrong `vendor_id` (`reject`), missing vendor master (`reject`), low name similarity (`flag`). |
| 5 | `test_currency_mismatch_against_po_recommends_reject` | `USD` invoice vs `EUR` PO → `currency_mismatch (reject)`. |
| 6 | `test_price_quantity_and_tax_tolerance_boundaries` | Exact `+5.00%` price + `0%` qty + `+2.00%` tax → `0` findings; `+6%` price / `+2.5%` qty / `+5.25%` tax → all 3 flagged `manual_review`. |
| 7 | `test_line_matching_by_description_unmatched_item_unknown_sku_and_partial_invoice` | Description fallback match, `item_not_on_po`, `po_line_not_invoiced (info)`, `sku_not_found`, `tax_missing (flag)`. |
| 8 | `test_erp_unavailable_error_propagates_never_swallowed` | Confirms `ErpUnavailableError` propagates cleanly out of `validate_against_erp`. |
| 9 | `test_erp_client_http_endpoints_caching_404_and_url_quoting` | Verifies `/health`, `/po`, `/vendor`, `/sku`, deduplicated session caching (1 HTTP call for 2 lookups), 404 caching, and `/sku/SKU%2F1` escaping. |
| 10 | `test_erp_client_retries_5xx_and_transport_errors` | Proves transient `503` recovers on attempt #3; persistent `ConnectError` retries 3 times then raises `ErpUnavailableError` and `health() == False`. |
| 11 | `test_llm_semantic_erp_review_augments_deterministic_checks_and_fails_soft` | Verifies LLM semantic ERP findings (`llm_*`), clamping of disallowed `reject` → `flag`, skipping LLM on unknown PO, and fail-soft preservation of deterministic ERP findings on LLM outage. |

### Real Log Excerpt from `tests/unit/test_business_validation.log`

```text
2026-11-20 04:55:38 | INFO    | test_business_validation | === START: Business Validation Agent & ERP HTTP Client Unit Tests ===
2026-11-20 04:55:38 | INFO    | test_business_validation | --- [6/10] Tolerance boundaries: price (+/-5%), quantity (0%), tax (+/-2%) ---
2026-11-20 04:55:38 | INFO    | test_business_validation |   exact boundary (+5.00% price, 0% qty, +2.00% tax) -> 0 findings
2026-11-20 04:55:38 | INFO    | test_business_validation |   exceeded tolerances -> {'qty_mismatch': (<Action.MANUAL_REVIEW: 'manual_review'>, '2.5000'), 'price_mismatch': (<Action.MANUAL_REVIEW: 'manual_review'>, '6.0000'), 'tax_mismatch': (<Action.MANUAL_REVIEW: 'manual_review'>, '5.2476')}
2026-11-20 04:55:38 | INFO    | test_business_validation | PASS [6/10]: Exact tolerance boundaries pass; deviations beyond tolerance produce discrepancies
2026-11-20 04:55:38 | INFO    | test_business_validation | --- [9/10] ErpClient HTTP calls (/po, /vendor, /sku, /health), caching, 404 -> None, URL quoting ---
2026-11-20 04:55:38 | INFO    | test_business_validation |   HTTP paths invoked (deduped by cache): ['/health', '/po/PO-1004', '/vendor/VEND-004', '/sku/SKU-301', '/sku/SKU%2F1', '/po/PO-UNKNOWN']
2026-11-20 04:55:38 | INFO    | test_business_validation | --- [10/10] ErpClient retries 5xx/transport errors (3 attempts) and raises ErpUnavailableError ---
2026-11-20 04:55:38 | WARNING | integrations.erp_client | mock-erp /po/PO-1004 failed (HTTP 503), attempt 1/3
2026-11-20 04:55:38 | WARNING | integrations.erp_client | mock-erp /po/PO-1004 failed (HTTP 503), attempt 2/3
2026-11-20 04:55:38 | INFO    | test_business_validation | PASS [10/10]: Retry recovery (attempt 3) and exhausted failure -> ErpUnavailableError verified
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_data_validation.py tests/unit/test_business_validation.py -v
```

---

## 6. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **3-Way Matching (PO + GRN + Invoice)** | Performs 2-way reconciliation against Purchase Orders, Vendors, and SKUs via `mock-erp`. | Add Goods Receipt Note (GRN) quantity verification so billed quantities are checked against actually received goods. |
| **Multi-Currency FX Normalization** | Flags currency mismatches directly against the PO currency (`rules.yaml`). | Support optional FX-rate tolerance lookups when vendors bill in a different settlement currency than the PO. |
| **Semantic Duplicate Detection** | Deduplicates exact files via BLAKE3 checksum; does not cross-check re-scanned copies with identical `(vendor_id, invoice_no, total_amount)`. | Add a PostgreSQL business-key duplicate check warning when the same vendor + invoice number appears across different uploaded files. |
| **Tiered Approval Thresholds** | Uses global discrepancy tolerances from `config/rules.yaml`. | Support vendor-tier or invoice-value approval rules (e.g., stricter tolerance or dual sign-off above `$50,000`). |
