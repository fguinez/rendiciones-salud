"""Strict proof that a file is an orden médica and nothing that could be claimed.

It reads the file itself: the stored fields are guesses that a person can edit.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from rendiciones.domain import DocType
from rendiciones.recognition import text as reader
from rendiciones.recognition.rules import BARE_AMOUNT_RE, extract_from_text, normalize_text

logger = logging.getLogger(__name__)

MIN_PAGE_CHARS = 40
MAX_PAGES = 5
OCR_SCALE = 200 / 72

PAYMENT_WORDS = re.compile(
    r"\$|\b(?:BOLETAS?|FACTURAS?|HONORARIOS?|RECIBOS?|VOUCHER|COMPROBANTES?|TIMBRE|S\.?I\.?I|"
    r"I\.?V\.?A|CLP|PESOS|PAGO|PAGOS|PAGAD[AO]S?|PAGAR|COPAGO|BONO|BONOS|BONIFICA\w*|REEMBOLSO|"
    r"MONTO|PRECIO|NETO|SUBTOTAL|VUELTO)\b"
)
PLAIN_TOTAL = re.compile(r"\b(?:TOTAL|VALOR)\W{0,10}\d{4,}")

UNREADABLE = (
    "no se pudo leer completo, así que no se puede descartar que incluya una boleta "
    f"(se necesita texto legible en cada página y un máximo de {MAX_PAGES} páginas)"
)
NOT_AN_ORDER = "al leer el archivo no se reconoce como orden médica"
HAS_PAYMENT = "el archivo menciona montos o un pago, como una boleta"
HAS_FOLIO = "el archivo tiene un N° de folio, como una boleta"


def order_file_problem(path: Path, mime: str) -> str | None:
    """Why the file may be something other than an orden médica, or None when it is proven."""
    pages = _pages(path, mime)
    if not pages:
        return UNREADABLE
    text = "\n".join(pages)
    norm = normalize_text(text)
    found = extract_from_text(text)
    if (
        PAYMENT_WORDS.search(norm)
        or PLAIN_TOTAL.search(norm)
        or BARE_AMOUNT_RE.search(norm)
        or found.monto is not None
    ):
        return HAS_PAYMENT
    if found.doc_type != DocType.ORDEN_MEDICA:
        return NOT_AN_ORDER
    if found.folio is not None:
        return HAS_FOLIO
    return None


def _pages(path: Path, mime: str) -> list[str]:
    """Text of every page, or nothing when any part of the file could not be read."""
    try:
        pages = _pdf_pages(path) if mime == "application/pdf" else _image_page(path, mime)
    except Exception as exc:
        logger.warning("order check could not read a file (%s)", type(exc).__name__)
        return []
    return pages if all(len(p.strip()) >= MIN_PAGE_CHARS for p in pages) else []


def _image_page(path: Path, mime: str) -> list[str]:
    return [reader.ocr_image(reader.load_image(path))] if mime.startswith("image/") else []


def _pdf_pages(path: Path) -> list[str]:
    """Embedded text plus OCR: a boleta may be a picture on a page that also has text."""
    import pypdfium2 as pdfium
    from pypdf import PdfReader

    pages = PdfReader(str(path)).pages
    if len(pages) > MAX_PAGES:
        return []
    can_ocr = reader.tesseract_path() is not None
    pdf = pdfium.PdfDocument(str(path))
    try:
        texts: list[str] = []
        for index, page in enumerate(pages):
            embedded = page.extract_text() or ""
            if can_ocr:
                seen = reader.ocr_image(pdf[index].render(scale=OCR_SCALE).to_pil().convert("RGB"))
                if len(seen.strip()) < MIN_PAGE_CHARS:
                    return []
                embedded += "\n" + seen
            elif len(page.images):
                return []
            texts.append(embedded)
        return texts
    finally:
        pdf.close()
