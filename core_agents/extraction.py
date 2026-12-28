"""Text extraction from PDF / DOCX / PNG / TXT (spec 3.2 & §7 multimodal).

* PDF: embedded text layer first (pdfplumber); pages without text are
  rendered and OCR'd with Tesseract, with optional AWS Bedrock multimodal
  vision fallback (``LLM_VISION_MODEL``) when Tesseract returns empty text
  or falls below ``ocr.min_confidence``. Decided PER PAGE (mixed PDFs exist).
* DOCX: paragraphs AND tables, in document order (invoices keep line
  items in tables).
* PNG: Tesseract OCR with optional Bedrock multimodal vision fallback on
  low-confidence or unreadable scans.
* OCR uses every installed language pack ("eng+deu+fra+ita+nld+spa"), because the
  language is not known before OCR.
* Pages are joined with PAGE_SEPARATOR so translation can work page by page.
"""

from __future__ import annotations

import io
import logging
import time
from functools import lru_cache
from pathlib import Path

import pdfplumber
import pytesseract
from docx import Document
from PIL import Image

from config.config import get_settings
from config.rules import load_pipeline
from core_agents.domain import ExtractionResult

log = logging.getLogger(__name__)

PAGE_SEPARATOR = "\n\f\n"
MIN_CHARS_PER_PAGE = 25  # fewer real characters => treat the page as scanned
OCR_DPI = 300

_VISION_OCR_SYSTEM = (
    "You are an exact optical transcription engine for AI Invoice Auditor. "
    "Transcribe every visible character, header, table row, code, date, currency symbol, "
    "and number faithfully in the invoice's ORIGINAL language (do NOT translate). "
    "Preserve table rows on separate lines. Output ONLY the transcribed text."
)
_VISION_OCR_PROMPT = (
    "Transcribe all visible text and line-item tables from this scanned invoice page verbatim "
    "in its original language. Do not invent missing values or add commentary."
)


class ExtractionError(RuntimeError):
    """Document cannot be read (corrupt, encrypted, empty)."""


@lru_cache
def ocr_languages() -> str:
    """Return a '+'-joined Tesseract language string with 'eng' first, cached per process."""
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
    confs = [float(c) for c, w in zip(data["conf"], data["text"], strict=False) if str(w).strip() and float(c) >= 0]
    return text.strip(), (sum(confs) / len(confs) if confs else 0.0)


def _is_blank_image(image: Image.Image) -> bool:
    """Return True for solid/uniform pages so blank scans never waste a vision LLM call."""
    extrema = image.convert("L").getextrema()
    if (
        isinstance(extrema, tuple)
        and len(extrema) == 2
        and isinstance(extrema[0], (int, float))
        and isinstance(extrema[1], (int, float))
    ):
        return (extrema[1] - extrema[0]) < 8
    return False


def _encode_image_for_vision(image: Image.Image, max_dim: int) -> tuple[bytes, str]:
    """Convert to RGB, bound maximum edge length, and encode as PNG bytes for Bedrock vision."""
    rgb = image.convert("RGB")
    w, h = rgb.size
    longest = max(w, h)
    if longest > max_dim and longest > 0:
        scale = max_dim / float(longest)
        rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), "image/png"


def vision_ocr_image(image: Image.Image) -> str | None:
    """Fallback multimodal transcription via ``LLM_VISION_MODEL`` (AWS Bedrock Nova Lite / Claude).

    Returns ``None`` cleanly when the image is blank, ``LLM_VISION_MODEL`` is unset,
    ``ocr.vision_fallback_enabled`` is false, or the vision API call fails.
    """
    if _is_blank_image(image):
        return None
    vision_model = (get_settings().LLM_VISION_MODEL or "").strip()
    if not vision_model:
        return None
    ocr_cfg = load_pipeline().ocr
    if not ocr_cfg.vision_fallback_enabled:
        return None
    try:
        from integrations import llm

        img_bytes, mime = _encode_image_for_vision(image, ocr_cfg.vision_max_image_dim)
        transcribed = llm.complete_vision(
            _VISION_OCR_PROMPT,
            [(img_bytes, mime)],
            model=vision_model,
            system=_VISION_OCR_SYSTEM,
            temperature=0.0,
            max_tokens=4096,
            task="vision_ocr",
        ).strip()
        return transcribed or None
    except Exception as exc:  # noqa: BLE001 - fail-soft to Tesseract output
        log.warning("event=vision_ocr_fallback_failed model=%s error=%s", vision_model, exc)
        return None


def _compose_pdf_method(used_text_layer: bool, used_tesseract: bool, used_vision: bool) -> str:
    """Return a concise ``extraction_method`` label fitting ``VARCHAR(32)``."""
    parts: list[str] = []
    if used_text_layer:
        parts.append("pdfplumber")
    if used_tesseract:
        parts.append("tesseract")
    if used_vision:
        parts.append("vision" if parts else "bedrock-vision")
    return "+".join(parts) or "pdfplumber"


def extract_pdf(path: Path) -> ExtractionResult:
    """Extract PDF text page by page using pdfplumber, Tesseract OCR, and optional Bedrock vision fallback."""
    t0 = time.perf_counter()
    pages: list[str] = []
    ocr_confs: list[float] = []
    used_text_layer = False
    used_tesseract = False
    used_vision = False
    min_ocr_conf = float(load_pipeline().ocr.min_confidence)
    try:
        with pdfplumber.open(path) as pdf:
            if not pdf.pages:
                raise ExtractionError("PDF has no pages")
            for page_idx, page in enumerate(pdf.pages, start=1):
                text = (page.extract_text() or "").strip()
                if len(text.replace(" ", "")) >= MIN_CHARS_PER_PAGE:
                    pages.append(text)
                    used_text_layer = True
                    continue
                log.info("event=ocr_fallback file=%s page=%d/%d dpi=%d", path.name, page_idx, len(pdf.pages), OCR_DPI)
                image = page.to_image(resolution=OCR_DPI).original
                ocr_text, conf = ocr_image(image)
                if not ocr_text or conf < min_ocr_conf:
                    vision_text = vision_ocr_image(image)
                    if vision_text:
                        log.info(
                            "event=vision_ocr_used file=%s page=%d/%d tesseract_conf=%.1f vision_chars=%d",
                            path.name,
                            page_idx,
                            len(pdf.pages),
                            conf,
                            len(vision_text),
                        )
                        pages.append(vision_text)
                        used_vision = True
                        continue
                pages.append(ocr_text)
                used_tesseract = True
                ocr_confs.append(conf)
            page_count = len(pdf.pages)
    except ExtractionError:
        raise
    except Exception as exc:  # pdfminer raises many types for broken/encrypted files
        raise ExtractionError(f"cannot read PDF: {exc}") from exc

    text = PAGE_SEPARATOR.join(pages).strip()
    if not text:
        raise ExtractionError("no text found in PDF (blank or unreadable scan)")
    method = _compose_pdf_method(used_text_layer, used_tesseract, used_vision)
    ocr_conf = round(sum(ocr_confs) / len(ocr_confs), 2) if ocr_confs else None
    log.info(
        "event=extract_complete file=%s method=%s pages=%d ocr_pages=%d vision=%s ocr_conf=%s chars=%d duration_ms=%.1f",
        path.name,
        method,
        page_count,
        len(ocr_confs),
        used_vision,
        ocr_conf if ocr_conf is not None else "-",
        len(text),
        (time.perf_counter() - t0) * 1000.0,
    )
    return ExtractionResult(text=text, method=method, page_count=page_count, ocr_confidence=ocr_conf)


def extract_docx(path: Path) -> ExtractionResult:
    """Extract paragraphs and deduplicated table cells from a DOCX file in original body order."""
    t0 = time.perf_counter()
    try:
        doc = Document(str(path))
    except Exception as exc:  # zip / xml errors
        raise ExtractionError(f"cannot read DOCX: {exc}") from exc

    lines: list[str] = []
    paragraphs = {p._p: p for p in doc.paragraphs}
    tables = {t._tbl: t for t in doc.tables}
    for child in doc.element.body.iterchildren():  # keeps document order
        if child in paragraphs:
            text = paragraphs[child].text.strip()
            if text:
                lines.append(text)
        elif child in tables:
            for row in tables[child].rows:
                cells: list[str] = []
                seen_cells: set[int] = set()
                for cell in row.cells:
                    if id(cell._tc) in seen_cells:  # a merged cell is returned once per grid column
                        continue
                    seen_cells.add(id(cell._tc))
                    cells.append(cell.text.strip())
                if any(cells):
                    lines.append("\t".join(cells))
    text = "\n".join(lines).strip()
    if not text:
        raise ExtractionError("DOCX contains no text")
    log.info(
        "event=extract_complete file=%s method=python-docx paragraphs=%d tables=%d chars=%d duration_ms=%.1f",
        path.name,
        len(paragraphs),
        len(tables),
        len(text),
        (time.perf_counter() - t0) * 1000.0,
    )
    return ExtractionResult(text=text, method="python-docx", page_count=None)


def extract_image(path: Path, *, prefer_vision: bool = False) -> ExtractionResult:
    """Run Tesseract OCR on a raster image with optional AWS Bedrock multimodal vision fallback."""
    t0 = time.perf_counter()
    min_ocr_conf = float(load_pipeline().ocr.min_confidence)
    method = "tesseract"
    ocr_conf: float | None = None
    try:
        with Image.open(path) as img:
            img.load()
            if prefer_vision:
                vision_text = vision_ocr_image(img)
                if vision_text:
                    text = vision_text
                    method = "bedrock-vision"
                else:
                    text, conf = ocr_image(img)
                    ocr_conf = round(conf, 2)
            else:
                text, conf = ocr_image(img)
                if not text or conf < min_ocr_conf:
                    vision_text = vision_ocr_image(img)
                    if vision_text:
                        log.info(
                            "event=vision_ocr_used file=%s tesseract_conf=%.1f vision_chars=%d",
                            path.name,
                            conf,
                            len(vision_text),
                        )
                        text = vision_text
                        method = "bedrock-vision"
                    else:
                        ocr_conf = round(conf, 2)
                else:
                    ocr_conf = round(conf, 2)
    except Exception as exc:
        raise ExtractionError(f"cannot read image: {exc}") from exc
    if not text:
        raise ExtractionError("OCR found no text in the image")
    log.info(
        "event=extract_complete file=%s method=%s pages=1 ocr_conf=%s chars=%d duration_ms=%.1f",
        path.name,
        method,
        ocr_conf if ocr_conf is not None else "-",
        len(text),
        (time.perf_counter() - t0) * 1000.0,
    )
    return ExtractionResult(text=text, method=method, ocr_confidence=ocr_conf, page_count=1)


def extract_text(path: Path) -> ExtractionResult:
    """Read a plain-text file with UTF-16/UTF-8-SIG/CP1252 decoding and reject binary NUL content."""
    t0 = time.perf_counter()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ExtractionError(f"cannot read text file: {exc}") from exc
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise ExtractionError(f"cannot decode UTF-16 text file: {exc}") from exc
    else:
        if b"\x00" in raw:
            raise ExtractionError("text file contains binary NUL bytes")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ExtractionError("text file contains no text")
    log.info(
        "event=extract_complete file=%s method=plain-text chars=%d duration_ms=%.1f",
        path.name,
        len(text),
        (time.perf_counter() - t0) * 1000.0,
    )
    return ExtractionResult(text=text, method="plain-text", page_count=None)
