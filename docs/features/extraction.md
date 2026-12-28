# Invoice Extraction Agent Guide (PDF, DOCX, PNG, TXT & OCR)

> **Audience:** Written for anyone—including non-technical reviewers and engineers. It explains how the system reads raw text out of every invoice format (digital PDFs, scanned PDFs, mixed PDFs, Word `.docx` documents with tables, scanned `.png` images, and plain `.txt` files), how Tesseract OCR confidence protects against blurry scans, and why saving the full raw text once in PostgreSQL eliminates expensive re-OCR forever.

---

## 1. What This Feature Does (in Plain English)

Suppliers send invoices in every format imaginable:
- **Digital PDFs:** Created directly by accounting software—text can be copied cleanly without OCR.
- **Scanned PDFs:** A paper invoice put through a scanner and saved as a PDF—it looks like a PDF, but inside it is just a flat picture with zero selectable text.
- **Mixed PDFs:** Page 1 is a digital cover summary, while Page 2 is a scanned delivery receipt.
- **Word Documents (`.docx`):** Text lives partly in paragraphs and partly inside tables (often with merged header cells or columns where `unit_price` and `line_total` happen to be the same number).
- **Scanned Images (`.png`):** Photos or screenshots of paper invoices.
- **Plain Text Files (`.txt`):** UTF-8 (with or without BOM), UTF-16, or Windows-1252 text invoices (up to the same `MAX_FILE_SIZE_MB` size threshold as all other formats).

The **Extraction Agent** (`core_agents/extraction.py`) uses fast, deterministic document parsers (`pdfplumber`, `python-docx`) and **Tesseract OCR** first, with an optional fail-soft **AWS Bedrock multimodal vision fallback** (`LLM_VISION_MODEL`, e.g., Amazon Nova 2 Lite) when a scan is blurry or unreadable:
1. **Checks PDFs page by page:** Uses fast direct text extraction (`pdfplumber`) on every digital page, and falls back to 300 DPI rendering + Tesseract OCR *only* on scanned pages.
2. **Handles multilingual scans out of the box:** Because we do not yet know the invoice's language before reading it, OCR runs with every installed language pack combined (`eng+deu+fra+ita+nld+spa`).
3. **Multimodal Vision Rescue (`vision_ocr_image`):** When `LLM_VISION_MODEL` is configured and `ocr.vision_fallback_enabled: true` (`config/pipeline.yaml`), any non-blank scanned PDF page or PNG whose Tesseract confidence falls below `ocr.min_confidence` (`60`) or returns empty text is resized (`ocr.vision_max_image_dim: 1600`) and transcribed verbatim in its original language via `integrations/llm.py:complete_vision()` (`method = "bedrock-vision"` or `"pdfplumber+vision"`). Solid/blank pages skip the vision LLM automatically, and vision failures degrade cleanly back to Tesseract.
4. **Measures scan clarity (`ocr_confidence`):** Computes the mean word-level confidence (`0–100`) from Tesseract. If a scan stays blurry (`< 60`) without vision rescue, Data Validation automatically flags `low_ocr_confidence` so a human double-checks the numbers against the original image.
5. **Saves the complete raw text permanently:** Storing the full raw extracted text in `audit.invoice_audit.raw_text` means any disputed audit can show *exactly* what the system read, and the Qdrant RAG index can be rebuilt later without re-OCR'ing a single file.

---

## 2. Where Everything Lives in the Project

```text
.
├── core_agents/
│   ├── Dockerfile                  # Installs tesseract-ocr, poppler-utils, and tesseract-ocr-{eng,spa,deu,fra,ita,nld}
│   └── extraction.py               # extract_pdf, extract_docx, extract_image, extract_text, ocr_image, ocr_languages, ExtractionError
├── workflows/
│   └── ingestion/
│       ├── graph.py                # Routes FileType.PDF / DOCX / PNG / TXT to extract_pdf / extract_docx / extract_image / extract_text
│       └── nodes.py                # _extraction_update writes raw_text, extraction_method, ocr_confidence, page_count
├── config/
│   └── pipeline.yaml               # ocr.min_confidence: 60 (triggers low_ocr_confidence flag)
└── tests/
    └── unit/
        ├── test_extraction.py      # 8 real-document tests (real pdfplumber, python-docx, Pillow & Tesseract OCR)
        └── test_extraction.log     # Detailed grouped log
```

---

## 3. Extraction Decision Flow

```mermaid
flowchart TD
    IN["Invoice File\n(after checksum & duplicate check)"] --> TYPE{"File Type"}

    TYPE -->|".pdf"| OPEN["pdfplumber.open(path)\nIterate every page"]
    OPEN --> CHARS{"len(page_text without spaces)\n>= 25 chars?"}
    CHARS -->|Yes| TEXT["Keep embedded digital text\n(used_text_layer = True)"]
    CHARS -->|No| RASTER["page.to_image(resolution=300)\n-> Grayscale -> Tesseract OCR\nRecord page mean confidence"]
    TEXT --> JOIN["Join pages with PAGE_SEPARATOR ('\\n\\f\\n')"]
    RASTER --> JOIN
    JOIN --> METH["Determine method:\n- text only -> 'pdfplumber'\n- OCR only  -> 'tesseract'\n- both      -> 'pdfplumber+tesseract'"]

    TYPE -->|".docx"| BODY["Iterate doc.element.body.iterchildren()\n(preserves exact reading order)"]
    BODY --> PARA["Paragraph -> strip & append"]
    BODY --> TBL["Table row -> dedup merged cells via id(cell._tc)\nKeep equal adjacent cells -> tab-join ('\\t')"]

    TYPE -->|".png"| IMG["PIL.Image.open -> .convert('L') grayscale\nTesseract OCR (eng+deu+fra+ita+nld+spa)\nmethod='tesseract', page_count=1"]

    TYPE -->|".txt"| TXT["Decode UTF-8 / UTF-16 / cp1252\nReject binary NUL bytes & blank text\nmethod='plain-text', page_count=None"]
```

---

## 4. Detailed Script Walkthrough (`core_agents/extraction.py`)

### Key Constants & Return Shape
- **`PAGE_SEPARATOR = "\n\f\n"`:** Form-feed separator placed between PDF pages so the downstream translation agent can split and translate page-by-page cleanly without overflowing LLM context windows.
- **`MIN_CHARS_PER_PAGE = 25`:** Threshold separating real digital text layers from noisy blank/scanned pages (e.g., a scanned PDF that only has a tiny `"Page 1"` watermark still gets OCR'd!).
- **`OCR_DPI = 300`:** Standard high-clarity print DPI for crisp Tesseract character recognition on small invoice tables.
- **`ExtractionResult` (Pydantic model):** Returns `{text, method, ocr_confidence, page_count}`.

### Function-by-Function Breakdown
1. **`ocr_languages() -> str` (cached via `@lru_cache`):**
   - Calls `pytesseract.get_languages(config="")` and filters out `osd` (orientation/script metadata).
   - Verifies `"eng"` is installed (raises `ExtractionError` loudly if the container image is missing English Tesseract data).
   - Sorts packs with `eng` first (`"eng+deu+fra+ita+nld+spa"` inside the `agent` container).
2. **`ocr_image(image: PIL.Image) -> tuple[str, float]`:**
   - Converts the image to 8-bit grayscale (`.convert("L")`) for cleaner thresholding.
   - Runs `pytesseract.image_to_string(image, lang=lang)` for the text and `pytesseract.image_to_data(..., output_type=DICT)` to compute the mean word confidence over every non-whitespace token whose confidence is `>= 0`.
3. **`extract_pdf(path: Path) -> ExtractionResult`:**
   - Checks `if not pdf.pages: raise ExtractionError("PDF has no pages")`.
   - Processes each page independently so mixed digital+scanned PDFs get the exact right treatment on each page (`method = "pdfplumber+tesseract"`), averaging `ocr_confidence` across only the OCR'd pages.
   - Wraps any `pdfminer`/encryption/corruption exception cleanly into `ExtractionError("cannot read PDF: ...")`.
4. **`extract_docx(path: Path) -> ExtractionResult`:**
   - Maps `doc.paragraphs` and `doc.tables` by underlying XML element (`_p`, `_tbl`) and walks `doc.element.body.iterchildren()` so a header paragraph, line-item table, and trailing total paragraph appear in exact document order.
   - **Merged cell vs equal adjacent cell trick:** In `python-docx`, a merged cell returns the *same* underlying XML `<w:tc>` object across columns, whereas two separate adjacent cells containing the same value (e.g., `unit_price = 120.00` and `line_total = 120.00` when `qty = 1`) have *different* `id(cell._tc)` values! Deduplicating by `id(cell._tc)` prevents repeating merged headers while never accidentally dropping identical numeric columns.
5. **`extract_image(path: Path) -> ExtractionResult`:**
   - Opens and force-loads (`img.load()`) with Pillow so truncated/corrupt PNGs fail immediately, runs `ocr_image()`, rejects blank images (`"OCR found no text"`), and returns `method="tesseract", page_count=1`.
6. **`extract_text(path: Path) -> ExtractionResult`:**
   - Reads raw bytes, supports UTF-16 (BOM), UTF-8 / UTF-8-SIG, and Windows-1252 fallback, rejects binary files masquerading as `.txt` (`NUL` bytes) and empty/whitespace-only files, normalizes line endings, and returns `method="plain-text", page_count=None`.

---

## 5. Failure Modes & Safeguards

| Scenario | What Happens |
|---|---|
| Corrupt, truncated, or encrypted PDF | Raises `ExtractionError("cannot read PDF: ...")` → ingestion moves file to `data/failed/` and logs `failed` event. |
| Blank white scan (PDF or PNG) | Extracted text is empty → raises `ExtractionError("no text found...")`, never feeds empty text to LLM! |
| Blurry scan with `ocr_confidence = 48.5` | Extraction succeeds so the auditor isn't blocked, and Data Validation flags `low_ocr_confidence` (`< 60`) forcing `manual_review`. |
| Missing Tesseract language pack (`deu`/`spa`/`fra`/`ita`/`nld`) | Prevented at Docker build time (`core_agents/Dockerfile` installs `TESS_LANGS="eng spa deu fra ita nld"` and runs `tesseract --list-langs`), and verified by `test_docker_containerization.py`. |

---

## 6. Automated Tests & Grouped Log

All 8 tests in [tests/unit/test_extraction.py](../../tests/unit/test_extraction.py) synthesize **real valid PDF, DOCX, and PNG files in memory/temp dirs** and execute the real `pdfplumber`, `python-docx`, `Pillow`, and `Tesseract` engines.

- **Test Script:** [tests/unit/test_extraction.py](../../tests/unit/test_extraction.py) (10 tests)
- **Grouped Log:** [tests/unit/test_extraction.log](../../tests/unit/test_extraction.log)

### Complete Test Coverage Table
| # | Test Function | What It Verifies |
|---|---|---|
| 1 | `test_extract_digital_pdf_uses_pdfplumber` | Real digital PDF 1.4 with embedded Helvetica text extracts via `pdfplumber` (`ocr_confidence=None`, `page_count=1`). |
| 2 | `test_extract_scanned_pdf_falls_back_to_tesseract_ocr` | Real image-only PDF falls back to Tesseract OCR (`method="tesseract"`, `ocr_confidence=94.00`, reads invoice number & total). |
| 3 | `test_extract_mixed_pdf_combines_pdfplumber_and_tesseract_with_page_separator` | Real 2-page PDF (page 1 digital + page 2 raster scan merged via `pypdf`) returns `method="pdfplumber+tesseract"`, `page_count=2`, split cleanly by `PAGE_SEPARATOR`. |
| 4 | `test_extract_docx_preserves_order_tables_merged_and_equal_adjacent_cells` | Real DOCX with paragraph → table (merged header + equal `120.00\t120.00` cells) → trailing paragraph preserves exact order and cells. |
| 5 | `test_extract_png_image_via_tesseract_ocr` | Real rendered PNG invoice extracted via Pillow + Tesseract (`method="tesseract"`, `ocr_confidence=91.44`, `page_count=1`). |
| 6 | `test_ocr_languages_prioritizes_eng_and_guards_missing_eng` | Combines `['osd', 'spa', 'deu', 'eng', 'fra']` into `'eng+deu+fra+spa'` and raises `ExtractionError` when `'eng'` is absent. |
| 7 | `test_extraction_errors_on_corrupt_and_blank_files` | Corrupt PDF, corrupt DOCX, empty DOCX, corrupt PNG, and blank white PNG all raise `ExtractionError`. |
| 8 | `test_extract_blank_pdf_raises_extraction_error` | Blank white scanned PDF raises `ExtractionError("no text found")`. |
| 9 | `test_extract_text_encodings_and_error_guards` | Plain `.txt` extraction handles UTF-8 BOM, Windows-1252 (`€`), and UTF-16, while rejecting blank and binary NUL-byte `.txt` files. |
| 10 | `test_multimodal_bedrock_vision_fallback_and_blank_guard` | Low-confidence PNG/mixed PDF scans automatically invoke Bedrock vision (`method="bedrock-vision"` / `"pdfplumber+vision"`), blank pages skip vision, and vision errors fail soft to Tesseract. |

### Real Log Excerpt from `tests/unit/test_extraction.log`

```text
2026-11-20 04:55:38 | INFO    | test_extraction | === START: Invoice Extraction Agent Unit Tests (PDF / DOCX / PNG / OCR) ===
2026-11-20 04:55:38 | INFO    | test_extraction | --- [1/8] Digital PDF extraction via pdfplumber (no OCR needed) ---
2026-11-20 04:55:38 | INFO    | test_extraction |   method=pdfplumber | pages=1 | ocr_conf=None | chars=157 | preview=INVOICE RE-2025-004 Vendor: HafenLogistik GmbH PO Number: PO-1004 SKU-301 Transport crates Qty 40 Unit Price 25.00 To...
2026-11-20 04:55:38 | INFO    | test_extraction | PASS [1/8]: Digital PDF extracted directly with pdfplumber (zero OCR overhead)
2026-11-20 04:55:38 | INFO    | test_extraction | --- [2/8] Scanned PDF (no text layer) -> automatic Tesseract OCR fallback ---
2026-11-20 04:55:39 | INFO    | test_extraction |   method=tesseract | pages=1 | ocr_conf=94.00 | preview=INVOICE INV-SCAN-101 PO-1001 Global Logistics Ltd TOTAL 1250.00 USD
2026-11-20 04:55:39 | INFO    | test_extraction | PASS [2/8]: Scanned PDF fell back cleanly to Tesseract OCR with confidence=94.00
2026-11-20 04:55:39 | INFO    | test_extraction | --- [3/8] Mixed PDF (page 1 digital + page 2 scanned) -> pdfplumber+tesseract ---
2026-11-20 04:55:40 | INFO    | test_extraction |   method=pdfplumber+tesseract | page_count=2 | ocr_conf=95.00 | split_pages=2
2026-11-20 04:55:40 | INFO    | test_extraction | PASS [3/8]: Mixed PDF used per-page decision and joined pages with PAGE_SEPARATOR
2026-11-20 04:55:40 | INFO    | test_extraction | --- [4/8] DOCX extraction: document order, tables, merged cells, and equal adjacent cells ---
2026-11-20 04:55:40 | INFO    | test_extraction |   method=python-docx | lines=5 | text_preview=Rechnung RE-2025-004 Item Unit Price Line Total SKU-401 Fuel Surcharge 120.00 120.00 SKU-402 Express Boxes 4.50 112.50 Total: 255.75 USD
2026-11-20 04:55:40 | INFO    | test_extraction | PASS [4/8]: DOCX paragraphs, tables, merged cells, and equal adjacent cells extracted accurately
2026-11-20 04:55:40 | INFO    | test_extraction | --- [5/8] Scanned PNG extraction via Pillow + Tesseract OCR ---
2026-11-20 04:55:40 | INFO    | test_extraction |   method=tesseract | page_count=1 | ocr_conf=91.44 | preview=INVOICE INV-PNG-501 OceanFreight Pvt Ltd PO-1006 TOTAL 44000.00 INR
2026-11-20 04:55:40 | INFO    | test_extraction | PASS [5/8]: PNG extracted with Tesseract OCR (confidence=91.44)
```

### How to Run

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True pytest tests/unit/test_extraction.py -v
```

---

## 7. Future Work & Simple Enhancements

| Area | Current Behavior | Simple Future Enhancement |
|---|---|---|
| **Complex Table & Multi-Column OCR** | Uses `pdfplumber` text/table extraction and Tesseract OCR fallback (6 Latin language packs). | Add an optional layout-aware OCR / Vision-LLM fallback (e.g., Bedrock Nova multimodal or AWS Textract) for skewed scans, handwritten notes, or nested borderless tables. |
| **Image Preprocessing** | Passes scanned images directly to Pillow + Tesseract. | Add lightweight deskew, contrast normalization, and DPI upscaling before Tesseract to boost OCR confidence on low-quality phone scans. |
| **Additional File Formats** | Supports `.pdf`, `.docx`, `.png`, and `.txt` invoices. | Add native support for `.jpg`/`.jpeg`/`.tiff` scans and structured e-invoices (`.xml` UBL / Peppol / Factur-X) to bypass OCR completely when available. |
| **Bounding-Box Provenance** | Extracts page text and OCR confidence without storing field coordinates. | Capture word/line bounding boxes so the Streamlit Document Viewer can highlight extracted fields directly on the invoice page image. |
