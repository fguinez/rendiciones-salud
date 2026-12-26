"""Strict proof that a file is an orden médica and nothing that could be claimed.

It reads the file itself: the stored fields are guesses that a person can edit.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageStat

from rendiciones.domain import DocType
from rendiciones.recognition import text as reader
from rendiciones.recognition.rules import extract_from_text, normalize_text

logger = logging.getLogger(__name__)

MIN_CHARS = 40
MAX_PAGES = 5
OCR_SCALE = 200 / 72
GRID = (40, 56)
MIN_WORD_CONFIDENCE = 60
MIN_CONTRAST = 3  # standard deviation of the greys of a cell that has something printed
MAX_UNREAD = 0.02  # share of the page: a small signature fits, a small tilted boleta does not

PAYMENT_WORDS = re.compile(
    r"\$|\b(?:BOLETAS?|FACTURAS?|HONORARIOS?|RECIBOS?|VOUCHER|COMPROBANTES?|TICKET|TIMBRE|"
    r"S\.?I\.?I|I\.?V\.?A|CLP|PESOS|PAGO|PAGOS|PAGAD[AO]S?|PAGAR|COPAGO|CANCELAD[AO]S?|"
    r"CANCELAR|BONO|BONOS|HONOR|TRIBUTARI[AO]S?|REDCOMPRA|TRANSBANK|COBROS?|COSTOS?|RECIBI|"
    r"BONIFICA\w*|REEMBOLSO|MONTO|PRECIO|ARANCEL|NETO|SUBTOTAL|VUELTO|EN EFECTIVO|TARJETA|"
    r"TRANSFERENCIA|DEBITO|CREDITO)\b"
)
# Searched with every separator removed and look-alike digits read as letters.
GLUED_WORDS = re.compile(r"B[O0]LETA|FACTURA|H[O0]N[O0]RARI[O0]|T[O0]TALAPAGAR|C[O0]MPR[O0]BANTE")
AMOUNT = re.compile(
    r"(?<!\d)\d{1,3}(?:[.,' \u2019]\d{3})+(?!\d)|(?<![\d.])[1-9]\d{1,3}000(?!\d)"
    r"|\d{1,3}[.,]\s\d{3}(?!\d)|\d{4,}\s?[.,]\s?-|\d{4,}\W{0,3}EFECTIVO"
    r"|\b(?:TOTAL|VALOR|CONSULTAS?|ATENCION(?:ES)?)\W{0,10}(?:\d{4,}|\d{1,3}[.,]\d{2}\s\d\b)"
)
# Numbers that are not amounts: RUTs, exam codes (03.02.075) and phones of 8 to 11 digits.
OTHER_NUMBERS = re.compile(
    r"(?<!\d)\d{1,2}\.?\d{3}\.?\d{3}\s?-\s?[\dK]\b"
    r"|(?<![\d.])\d{2}([. -])\d{2}\1\d{3}(?![\d.])"
    r"|\b(?:FONO|TELEFONO|TEL|CELULAR|CONTACTO)\W{0,3}(?:\d[ -]?){7,10}\d(?!\d)"
)
LETTER_O = re.compile(r"\d[\dO.,' ]*O[\dO]*(?![A-Z])")  # 28.5OO
INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u2060\ufeff]")

NO_OCR = "para revisarlo se necesita Tesseract, que no está instalado"
UNREADABLE = (
    "no se pudo leer completo, así que no se puede descartar que incluya una boleta "
    f"(todo lo impreso debe ser legible y derecho, sin formularios ni notas, en un máximo de "
    f"{MAX_PAGES} páginas)"
)
NOT_AN_ORDER = "al leer el archivo no se reconoce como orden médica"
HAS_PAYMENT = "el archivo menciona montos o un pago, como una boleta"
HAS_FOLIO = "el archivo tiene un N° de folio, como una boleta"


def order_file_problem(path: Path, mime: str) -> str | None:
    """Why the file may be something other than an orden médica, or None when it is proven."""
    if reader.tesseract_path() is None:
        return NO_OCR
    try:
        texts = _read_pdf(path) if mime == "application/pdf" else _read_image(path, mime)
    except Exception as exc:
        logger.warning("order check could not read a file (%s)", type(exc).__name__)
        return UNREADABLE
    if not texts:
        return UNREADABLE
    if any(map(_mentions_payment, texts)):
        return HAS_PAYMENT
    text = "\n".join(texts)
    found = extract_from_text(text)
    if found.monto is not None:
        return HAS_PAYMENT
    if found.doc_type != DocType.ORDEN_MEDICA:
        return NOT_AN_ORDER
    if found.folio is not None or re.search(r"\bFOLIO\b", normalize_text(text)):
        return HAS_FOLIO
    return None


def _mentions_payment(text: str) -> bool:
    norm = INVISIBLE.sub("", normalize_text(text))
    norm = LETTER_O.sub(lambda m: m[0].replace("O", "0"), norm)
    norm = OTHER_NUMBERS.sub(" ", norm)
    glued = re.sub(r"[\W_]", "", norm)
    return bool(PAYMENT_WORDS.search(norm) or AMOUNT.search(norm) or GLUED_WORDS.search(glued))


def _read_image(path: Path, mime: str) -> list[str]:
    return [_legible(reader.load_image(path))] if mime.startswith("image/") else []


def _read_pdf(path: Path) -> list[str]:
    """Embedded text and OCR of each page; nothing if the file holds more than its pages show."""
    import pypdfium2 as pdfium
    from pypdf import PdfReader

    pages = PdfReader(str(path)).pages
    if len(pages) > MAX_PAGES or any(_has_notes(page) for page in pages):
        return []
    texts: list[str] = []
    pdf = pdfium.PdfDocument(str(path))
    try:
        for index, page in enumerate(pages):
            image = pdf[index].render(scale=OCR_SCALE).to_pil().convert("RGB")
            texts += [_legible(image), page.extract_text() or ""]
        return texts
    finally:
        pdf.close()


def _has_notes(page: Any) -> bool:
    """Whether the page has form fields or notes, which are not part of its text."""
    return any(note.get_object().get("/Subtype") != "/Link" for note in page.annotations or [])


def _legible(image: Image.Image) -> str:
    """Text of a page, or ValueError if part of what is printed on it was not read.

    A tilted or blurry boleta next to a legible order gives no text, only unread ink.
    """
    text = reader.ocr_image(image)
    if len(text.strip()) < MIN_CHARS or _unread_share(image) > MAX_UNREAD:
        raise ValueError("illegible")
    return text


def _unread_share(image: Image.Image) -> float:
    """Share of the page with something printed where no word was read with confidence."""
    grey = image.convert("L")
    draw = ImageDraw.Draw(grey)
    for left, top, right, bottom in reader.ocr_word_boxes(image, MIN_WORD_CONFIDENCE):
        around = (max(left - 4, 0), max(top - 4, 0), right + 4, bottom + 4)
        draw.rectangle(around, fill=grey.getpixel(around[:2]))
    columns, rows = GRID
    width, height = grey.width / columns, grey.height / rows
    cells = [
        grey.crop((int(x * width), int(y * height), int((x + 1) * width), int((y + 1) * height)))
        for x in range(columns)
        for y in range(rows)
    ]
    return sum(ImageStat.Stat(c).stddev[0] > MIN_CONTRAST for c in cells) / len(cells)
