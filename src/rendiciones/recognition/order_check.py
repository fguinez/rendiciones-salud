"""Strict proof that a file is an orden médica and nothing that could be claimed.

It reads the file itself: the stored fields are guesses that a person can edit.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rendiciones.domain import DocType
from rendiciones.recognition import text as reader
from rendiciones.recognition.rules import extract_from_text, normalize_text

if TYPE_CHECKING:
    from PIL import Image

logger = logging.getLogger(__name__)

MIN_CHARS = 40
MAX_PAGES = 5
OCR_SCALE = 200 / 72
PICTURE_AREA = 0.1  # share of the page from which a picture must be legible by itself

PAYMENT_WORDS = re.compile(
    r"\$|\b(?:BOLETAS?|FACTURAS?|HONORARIOS?|RECIBOS?|VOUCHER|COMPROBANTES?|TICKET|TIMBRE|"
    r"S\.?I\.?I|I\.?V\.?A|CLP|PESOS|PAGO|PAGOS|PAGAD[AO]S?|PAGAR|COPAGO|CANCELAD[AO]S?|BONO|BONOS|"
    r"BONIFICA\w*|REEMBOLSO|MONTO|PRECIO|ARANCEL|NETO|SUBTOTAL|VUELTO|EFECTIVO|TARJETA|"
    r"TRANSFERENCIA|DEBITO|CREDITO)\b"
)
# Searched with every separator removed and look-alike digits read as letters.
GLUED_WORDS = re.compile(r"B[O0]LETA|FACTURA|H[O0]N[O0]RARI[O0]|T[O0]TALAPAGAR|C[O0]MPR[O0]BANTE")
AMOUNT = re.compile(
    r"(?<!\d)\d{1,3}(?:[.,' \u2019]\d{3})+(?!\d)|(?<![\d.])[1-9]\d{1,3}000(?!\d)"
    r"|\b(?:TOTAL|VALOR)\W{0,10}\d{4,}"
)
RUT = re.compile(r"(?<!\d)\d{1,2}\.?\d{3}\.?\d{3}\s?-\s?[\dK]\b")
INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u2060\ufeff]")

NO_OCR = "para revisarlo se necesita Tesseract, que no está instalado"
UNREADABLE = (
    "no se pudo leer completo, así que no se puede descartar que incluya una boleta "
    f"(se necesita texto legible en cada página, sin formularios ni notas, y un máximo de "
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
        upright, turned = _read_pdf(path) if mime == "application/pdf" else _read_image(path, mime)
    except Exception as exc:
        logger.warning("order check could not read a file (%s)", type(exc).__name__)
        return UNREADABLE
    if not upright:
        return UNREADABLE
    if any(map(_mentions_payment, upright)) or any(map(_glued_payment, turned)):
        return HAS_PAYMENT
    text = "\n".join(upright)
    found = extract_from_text(text)
    if found.monto is not None:
        return HAS_PAYMENT
    if found.doc_type != DocType.ORDEN_MEDICA:
        return NOT_AN_ORDER
    if found.folio is not None or re.search(r"\bFOLIO\b", normalize_text(text)):
        return HAS_FOLIO
    return None


def _mentions_payment(text: str) -> bool:
    norm = RUT.sub(" ", INVISIBLE.sub("", normalize_text(text)))
    return bool(PAYMENT_WORDS.search(norm) or AMOUNT.search(norm)) or _glued_payment(norm)


def _glued_payment(text: str) -> bool:
    """Clear words only: digits read sideways are noise that looks like amounts."""
    return bool(GLUED_WORDS.search(re.sub(r"[\W_]", "", normalize_text(text))))


def _legible(image: Image.Image) -> str:
    text = reader.ocr_image(image)
    if len(text.strip()) < MIN_CHARS:
        raise ValueError("illegible")
    return text


def _turned(image: Image.Image) -> list[str]:
    """What the image says sideways or upside down, where a second document could be."""
    return [reader.ocr_image(image.rotate(angle, expand=True)) for angle in (90, 180, 270)]


def _read_image(path: Path, mime: str) -> tuple[list[str], list[str]]:
    if not mime.startswith("image/"):
        return [], []
    image = reader.load_image(path)
    return [_legible(image)], _turned(image)


def _read_pdf(path: Path) -> tuple[list[str], list[str]]:
    """Embedded text, each rendered page and each large picture; nothing if it hides more."""
    import pypdfium2 as pdfium
    from pypdf import PdfReader

    pages = PdfReader(str(path)).pages
    if len(pages) > MAX_PAGES or any(_has_notes(page) for page in pages):
        return [], []
    upright: list[str] = []
    turned: list[str] = []
    pdf = pdfium.PdfDocument(str(path))
    try:
        for index, page in enumerate(pages):
            image = pdf[index].render(scale=OCR_SCALE).to_pil().convert("RGB")
            upright += [_legible(image), page.extract_text() or ""]
            upright += [_legible(picture) for picture in _pictures(pdf[index], image)]
            turned += _turned(image)
        return upright, turned
    finally:
        pdf.close()


def _has_notes(page: Any) -> bool:
    """Whether the page has form fields or notes, which are not part of its text."""
    return any(note.get_object().get("/Subtype") != "/Link" for note in page.annotations or [])


def _pictures(page: Any, image: Image.Image) -> list[Image.Image]:
    """Crops of the large pictures: an illegible one is missed next to legible text."""
    import pypdfium2.raw as raw

    width, height = page.get_size()
    crops = []
    for item in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE], max_depth=15):
        if item.level:
            raise ValueError("picture nested where its place on the page is unknown")
        left, bottom, right, top = item.get_bounds()
        if (right - left) * (top - bottom) >= PICTURE_AREA * width * height:
            sx, sy = image.width / width, image.height / height
            box = (left * sx, image.height - top * sy, right * sx, image.height - bottom * sy)
            crops.append(image.crop(tuple(round(v) for v in box)))
    return crops
