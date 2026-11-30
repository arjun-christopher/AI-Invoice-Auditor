"""Text extraction from PDF / DOCX / PNG (spec 3.2).

  * PDF: embedded text layer first (pdfplumber); pages without text are
    rendered and OCR'd with Tesseract. Decided PER PAGE (mixed PDFs exist).
  * DOCX: paragraphs AND tables, in document order (invoices keep line
    items in tables).
  * PNG: Tesseract.
  * OCR uses every installed language pack ("eng+spa+deu+fra"), because the
    language is not known before OCR.
  * Pages are joined with PAGE_SEPARATOR so translation can work page by page.
"""
from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

import pdfplumber
import pytesseract
from docx import Document
from PIL import Image

from agents.domain import ExtractionResult

log = logging.getLogger(__name__)

PAGE_SEPARATOR = "\n\f\n"
MIN_CHARS_PER_PAGE = 25        # fewer real characters => treat the page as scanned
OCR_DPI = 300


class ExtractionError(RuntimeError):
    """Document cannot be read (corrupt, encrypted, empty)."""


@lru_cache
def ocr_languages() -> str:
    langs = [lang for lang in pytesseract.get_languages(config="") if lang != "osd"]
    if "eng" not in langs:
        raise ExtractionError("Tesseract 'eng' language pack is missing in the image")
    return "+".join(sorted(langs, key=lambda x: (x != "eng", x)))


def ocr_image(image: Image.Image) -> tuple[str, float]:
    """Return (text, mean word confidence 0..100)."""
    image = image.convert("L")
    lang = ocr_languages()
    text = pytesseract.image_to_string(image, lang=lang)
    data = pytesseract.image_to_data(image, lang=lang, output_type=pytesseract.Output.DICT)
    confs = [float(c) for c, w in zip(data["conf"], data["text"], strict=False)
             if str(w).strip() and float(c) >= 0]
    return text.strip(), (sum(confs) / len(confs) if confs else 0.0)


def extract_pdf(path: Path) -> ExtractionResult:
    pages: list[str] = []
    ocr_confs: list[float] = []
    used_text_layer = False
    try:
        with pdfplumber.open(path) as pdf:
            if not pdf.pages:
                raise ExtractionError("PDF has no pages")
            for page in pdf.pages:
                text = (page.extract_text() or "").strip()
                if len(text.replace(" ", "")) >= MIN_CHARS_PER_PAGE:
                    pages.append(text)
                    used_text_layer = True
                    continue
                image = page.to_image(resolution=OCR_DPI).original
                ocr_text, conf = ocr_image(image)
                pages.append(ocr_text)
                ocr_confs.append(conf)
            page_count = len(pdf.pages)
    except ExtractionError:
        raise
    except Exception as exc:  # pdfminer raises many types for broken/encrypted files
        raise ExtractionError(f"cannot read PDF: {exc}") from exc

    text = PAGE_SEPARATOR.join(pages).strip()
    if not text:
        raise ExtractionError("no text found in PDF (blank or unreadable scan)")
    if ocr_confs and used_text_layer:
        method = "pdfplumber+tesseract"
    elif ocr_confs:
        method = "tesseract"
    else:
        method = "pdfplumber"
    return ExtractionResult(text=text, method=method, page_count=page_count,
                            ocr_confidence=round(sum(ocr_confs) / len(ocr_confs), 2) if ocr_confs else None)


def extract_docx(path: Path) -> ExtractionResult:
    try:
        doc = Document(str(path))
    except Exception as exc:  # zip / xml errors
        raise ExtractionError(f"cannot read DOCX: {exc}") from exc

    lines: list[str] = []
    paragraphs = {p._p: p for p in doc.paragraphs}
    tables = {t._tbl: t for t in doc.tables}
    for child in doc.element.body.iterchildren():      # keeps document order
        if child in paragraphs:
            text = paragraphs[child].text.strip()
            if text:
                lines.append(text)
        elif child in tables:
            for row in tables[child].rows:
                cells: list[str] = []
                seen_cells: set[int] = set()
                for cell in row.cells:
                    if id(cell._tc) in seen_cells:      # a merged cell is returned once per grid column
                        continue
                    seen_cells.add(id(cell._tc))
                    cells.append(cell.text.strip())
                if any(cells):
                    lines.append("\t".join(cells))
    text = "\n".join(lines).strip()
    if not text:
        raise ExtractionError("DOCX contains no text")
    return ExtractionResult(text=text, method="python-docx", page_count=None)


def extract_image(path: Path) -> ExtractionResult:
    try:
        with Image.open(path) as img:
            img.load()
            text, conf = ocr_image(img)
    except Exception as exc:
        raise ExtractionError(f"cannot read image: {exc}") from exc
    if not text:
        raise ExtractionError("OCR found no text in the image")
    return ExtractionResult(text=text, method="tesseract", ocr_confidence=round(conf, 2), page_count=1)
