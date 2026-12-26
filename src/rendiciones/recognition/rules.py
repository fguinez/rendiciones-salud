"""Rule-based classifier for Chilean health documents (regex + keywords)."""

from __future__ import annotations

import re
import unicodedata
from datetime import date

from rendiciones import rut as rutlib
from rendiciones.domain import PAYMENT_TYPES, DocType, Extraction, TipoPrestacion
from rendiciones.recognition.base import RecognitionInput

MONTHS = {
    "ENERO": 1,
    "FEBRERO": 2,
    "MARZO": 3,
    "ABRIL": 4,
    "MAYO": 5,
    "JUNIO": 6,
    "JULIO": 7,
    "AGOSTO": 8,
    "SEPTIEMBRE": 9,
    "SETIEMBRE": 9,
    "OCTUBRE": 10,
    "NOVIEMBRE": 11,
    "DICIEMBRE": 12,
}

# (pattern, weight) per document type; patterns run on accent-free uppercase text.
DOC_TYPE_RULES: dict[DocType, list[tuple[str, float]]] = {
    DocType.COMPROBANTE_BONIFICACION: [
        (r"COMPROBANTE DE BONIFICACION", 6),
        (r"\bBONIFICACION\b", 2),
        (r"MONTO BONIFICADO", 3),
        (r"\bCOLMENA\b", 2),
        (r"\bISAPRE\b", 1.5),
        (r"\bCOPAGO\b", 1),
        (r"\bBONO\b", 1),
        (r"REEMBOLSO", 1),
    ],
    DocType.DOCUMENTO_CHUBB: [
        (r"\bCHUBB\b", 5),
        (r"SEGURO COMPLEMENTARIO", 3),
        (r"LIQUIDACION DE (SINIESTRO|REEMBOLSO)", 3),
        (r"\bSINIESTRO\b", 1.5),
        (r"\bPOLIZA\b", 1),
    ],
    DocType.BOLETA_HONORARIOS: [
        (r"BOLETA DE HONORARIOS", 7),
        (r"HONORARIOS", 2),
        (r"RETENCION", 1),
    ],
    DocType.FACTURA: [
        (r"FACTURA ELECTRONICA", 6),
        (r"\bFACTURA\b", 3),
        (r"\bIVA\b", 0.5),
    ],
    DocType.BOLETA_ELECTRONICA: [
        (r"BOLETA ELECTRONICA", 6),
        (r"\bBOLETA\b", 2),
        (r"TIMBRE ELECTRONICO", 1.5),
        (r"\bS\.?I\.?I\.?\b", 1),
        (r"VERIFIQUE (ESTE )?DOCUMENTO", 1),
    ],
    DocType.ORDEN_MEDICA: [
        (r"ORDEN MEDICA", 6),
        (r"ORDEN DE (EXAMEN|EXAMENES|ATENCION|PROCEDIMIENTO)", 5),
        (r"SOLICITUD DE EXAMEN", 4),
        (r"SE SOLICITA", 2),
        (r"\bINDICACION", 1),
        (r"DIAGNOSTICO", 1),
    ],
    DocType.RECETA: [
        (r"RECETA( MEDICA)?", 5),
        (r"\bRP\s*[:/.]", 2),
        (r"POSOLOGIA", 2),
        (r"CADA \d+ HORAS", 2),
        (r"\d+\s*MG\b", 1),
        (r"COMPRIMIDOS", 1),
    ],
    DocType.PROGRAMA_MEDICO: [
        (r"PROGRAMA MEDICO", 7),
        (r"PRESUPUESTO", 5),
        (r"COTIZACION", 3),
    ],
    DocType.INFORME_EXAMEN: [
        (r"INFORME", 3),
        (r"RESULTADO(S)? DE (EXAMEN|EXAMENES|LABORATORIO)", 5),
        (r"VALOR(ES)? DE REFERENCIA", 3),
        (r"\bRESULTADO\b", 1.5),
        (r"HEMOGRAMA|PERFIL (LIPIDICO|BIOQUIMICO)|IMPRESION DIAGNOSTICA", 1.5),
    ],
}

# Keywords found inside unrelated words are bounded; the rest also match in compounds.
PRESTACION_RULES: list[tuple[TipoPrestacion, str]] = [
    (
        TipoPrestacion.HOSPITALIZACION,
        r"HOSPITALIZACION|(?<![A-Z])DIA CAMA|PABELLON|EGRESO HOSPITAL",
    ),
    (
        TipoPrestacion.LENTES,
        r"\bLENTES\b|(?<![A-Z])OPTICA|CRISTALES|MARCO OPTICO|LENTE DE CONTACTO",
    ),
    (
        TipoPrestacion.DENTAL,
        r"(?<!ACCI)(?<!OCCI)(?<!INCI)(?<!SCEN)DENTAL|ODONTOLOG|DENTISTA|ENDODONCIA|"
        r"ORTODONCIA|PROFILAXIS",
    ),
    (
        TipoPrestacion.OTROS_PROFESIONALES,
        r"KINESIOLOG|KINESITERAPIA|PSICOLOG|PSICOTERAPIA|FONOAUDIOLOG|NUTRICIONIST|"
        r"TERAPIA OCUPACIONAL|(?<![A-Z])MATRONA",
    ),
    (
        TipoPrestacion.IMAGENOLOGIA,
        r"RADIOGRAFIA|ECOGRAFIA|ECOTOMOGRAFIA|RESONANCIA|SCANNER|TOMOGRAFIA|\bTAC\b|"
        r"MAMOGRAFIA|IMAGENOLOGIA|DENSITOMETRIA",
    ),
    (
        TipoPrestacion.EXAMENES_LABORATORIO,
        r"LABORATORIO|HEMOGRAMA|GLICEMIA|PERFIL LIPIDICO|PERFIL BIOQUIMICO|(?<![A-Z])ORINAS?\b|"
        r"\bTSH\b|CREATININA|COLESTEROL|EXAMEN(ES)? DE SANGRE",
    ),
    (
        TipoPrestacion.PROCEDIMIENTO,
        r"PROCEDIMIENTO|ENDOSCOPIA|COLONOSCOPIA|BIOPSIA|CIRUGIA MENOR|INFILTRACION",
    ),
    (TipoPrestacion.MEDICAMENTOS, r"FARMACIA|MEDICAMENTO|COMPRIMIDOS|\bRECETA\b|JARABE"),
    (TipoPrestacion.CONSULTA_MEDICA, r"CONSULTA|ATENCION MEDICA|CONTROL MEDICO|TELEMEDICINA"),
]

RUT_RE = re.compile(r"(?<![\d.])(\d{1,2}\.?\d{3}\.?\d{3}\s?-\s?[\dK])(?![\dA-Z])")
# The guards reject days and years broken by OCR: "L5/10/2026", "1 5/10/2026", "05/10/20 26".
DATE_NUM_RE = re.compile(
    r"(?<!\d)(?<![^A-Z][OIL])(?<![\s:][0-3] (?=\d[/.-]))"
    r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2}(?!(?<=20) \d{2}\b(?!:)))(?!\d)"
)
DATE_ISO_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
DATE_TEXT_RE = re.compile(r"(\d{1,2})\s+DE\s+([A-Z]+)\s+(?:DE|DEL)\s+(\d{4})")
# Thousands are split by dots, commas or (after "$") spaces, never a mix of them.
_GROUPED = r"\d{1,3}(?:\.\d{3})+|\d{1,3}(?:,\d{3})+"
# The number goes on, maybe with a letter that OCR read in place of a digit.
_CUT_SHORT = r"\d|[.,]\d|[.,]?[ODQILSBZ][\dODQILSBZ]*(?![A-Z])"
_THREE_DIGITS = r"(?=[A-Z]*\d|OOO)[\dA-Z]{3}(?![\dA-Z])"
AMOUNT_RE = re.compile(
    rf"\$\s*:?\s*((?:{_GROUPED})(?! 000\b)|\d{{1,3}}(?: \d{{3}})+(?=\W*(?:$|\$))|\d{{4,}}"
    rf"|\d{{1,3}}(?![.,]\d| ?[.,'*-]? ?{_THREE_DIGITS}| \d{{1,3}}[.,]))"
    rf"(?:[.,]\d{{1,2}}(?!\d))?(?!{_CUT_SHORT})"
)
BARE_AMOUNT_RE = re.compile(
    rf"(?<![\d.,])(?<![^A-Z][ODQILSBZ])({_GROUPED})(?![\d.,]|\s?-|{_CUT_SHORT})"
)
# "TOTAL 28.000.-": only as the single amount of its line.
DASHED_AMOUNT_RE = re.compile(rf"^\D*(?<![^A-Z][ODQILSBZ])({_GROUPED})[.,]-+\s*$")
# Digits without separators could be any number, so the line must be just the total.
PLAIN_TOTAL_RE = re.compile(
    r"^\W*(?:(?:MONTO\s+)?TOTAL(?:\s+(?:DE\s+)?HONORARIOS?)?(?:\s+A\s+PAGAR)?"
    r"(?:\s+IVA\s+INCL(?:UIDO)?\.?)?|(?:(?:MONTO|VALOR|NETO)\s+)?A\s+PAGAR)"
    r"\s*:?\s*(\d{4,7})\s*(?:[.,]?-+)?\s*$"
)
MONEY_START_RE = re.compile(r"\$\s*:?\s*(?:\d|[ODQILSBZ][\dO.,])")
UNREADABLE_TOTAL_RE = re.compile(
    r"(?:TOTAL|HONORARIOS|A PAGAR)\W{0,3}(?=\S*\d)[\dODQILSBZ]{1,4}(?:[., ][\dOILSB]{3})+"
    r"(?![\w.,-]|\s-)"
)
# "N°", "Nº" (NFKD turns it into "NO"), "Nro.", "Número".
_NUMBER_MARK = r"(?:N\s?[°O]|NRO|NUMERO)\s*\.?"
# The SII's document type code, printed next to the title: "BOLETA ELECTRONICA (39)".
_SII_CODE = r"\(\s*(?:33|34|39|41)\s*\)"
# A document number: thousands dots allowed; never the start of a RUT, a date or an amount.
_FOLIO_NUMBER = (
    r"(?!(?:(?<=\()|(?<=\(\s))(?:33|34|39|41)\s*\))"
    r"(\d{1,3}(?:\.\d{3})+|\d{1,12})"
    # An OCR letter or gap inside the number would cut it: 45O1, 45.O1, 45 01, 45-01.
    r"(?![\dA-Z_]|[.,][\dA-Z]|[ -][A-Z]\d| ?[.,-] ?\d{2}(?![\d/.-]| DE )| \d\s*(?:\n|$)"
    r"| (?=[A-Z]?\d)[\dOILS]{2,3}(?![\w/.:-]| DE ))"
    r"(?!(?<=\d{3}[\d.]\d{3})\s?-\s?[\dK]\b)"
    r"(?!(?<!\d{3})[/-]\d{1,2}[/-]|-\d{2}-\d{2}\b)"
    rf"(?!\s+DE\s+(?:{'|'.join(MONTHS)}))"
)
# Health words only extend a title on its own line: below it they start another field.
_TITLE_WORDS = (
    r"(?:[\s()]*(?:DE|Y|O|NO|VENTAS?|SERVICIOS?|HONORARIOS?|PRESTACION|ELECTRONIC[AO]S?|"
    r"AFECT[AO]S?|EXENT[AO]S?|AL?|IVA|TERCEROS|PROFESIONALES|BOLETA)"
    r"|[ ()]*(?:FACTURA|MEDIC[AO]S?|ATENCION|CLINICAS?)"
    rf"|\s*{_SII_CODE}){{0,12}}[\s():|,./•-]*"
)
# A number tied to the document's own label: "FOLIO 1", "BOLETA ELECTRONICA N° 1", "N° BOLETA 1".
LABELLED_FOLIO_RE = re.compile(
    rf"(?<![A-Z])(?:FOLIO(?:\s+(?:DE|LA|BOLETA|FACTURA|ELECTRONIC[AO]))*(?:\s*{_SII_CODE})?"
    rf"[\s():|,./•-]*(?:{_NUMBER_MARK})?"
    rf"|(?:BOLETA|FACTURA){_TITLE_WORDS}{_NUMBER_MARK}"
    rf"|{_NUMBER_MARK}\s*(?:DE\s+)?(?:FOLIO|BOLETA|FACTURA){_TITLE_WORDS})"
    rf"\s*[:.]?\s*{_FOLIO_NUMBER}"
)
PAYMENT_TITLE_RE = re.compile(r"(?<![A-Z])(?:BOLETA|FACTURA)")
OTHER_DOCUMENT_HINT = re.compile(
    r"(?<![A-Z])(?:ANULA|REEMPLAZA|MODIFICA|REF|REFERENCIA|ASOCIAD[AO])\W*(?:A\s+)?(?:LA\s+)?$"
)
# Last resort: any "N° <digits>", accepted only where ``_is_document_number`` says so.
NUMBER_RE = re.compile(rf"(?<![A-Z]){_NUMBER_MARK}\s*:?\s*{_FOLIO_NUMBER}")
# Any "N°", even cut or followed by text: it only casts doubt on another number.
RIVAL_RE = re.compile(rf"(?<![A-Z]){_NUMBER_MARK}\s*:?\s*(\d+)")
OWN_NUMBER_LABEL = re.compile(r"(?<![A-Z])(?:DOCUMENTO|TICKET)\s*:?\s*$")
OTHER_NUMBER_LABEL = re.compile(
    r"(?<![A-Z])(?:PRESUPUESTO|PROGRAMA|COTIZACION|ORDEN|RECETA|INFORME|BONO|EXAMEN|"
    r"MEDIC[AO]|ATENCION|BONIFICACION|COMPROBANTE|RECIBO|CAJA)\s*:?\s*$"
)
# A supporting document's own title: "INFORME DE LABORATORIO N° 1", not a document it refers to.
OWN_TITLE_WORDS = {
    DocType.INFORME_EXAMEN: "INFORME",
    DocType.ORDEN_MEDICA: "ORDEN",
    DocType.RECETA: "RECETA",
    DocType.COMPROBANTE_BONIFICACION: "BONO|COMPROBANTE",
}
TITLE_REST_RE = re.compile(
    r"(?:\s+(?:DEL?|ELECTRONIC[AO]|MEDIC[AO]|EXAMEN(?:ES)?|LABORATORIO|IMAGENOLOGIA|ATENCION|"
    r"AMBULATORIA|BONIFICACION|REEMBOLSO)){0,4}\s*:?\s*$"
)
# Registry, room or client numbers, as in "Reg. N° 777".
UNRELATED_NUMBER_LABEL = re.compile(
    r"(?<![A-Z])(?:REG|REGISTRO|BOX|SALA|CLIENTE|PACIENTE|FICHA|LEY)\s*[.:]?\s*$"
)
OTHER_NUMBER_HEADING = re.compile(
    r"\W*(?:PRESUPUESTO|PROGRAMA|COTIZACION|ORDEN|RECETA|INFORME|BONO|EXAMEN|COMPROBANTE|RECIBO|"
    r"CAJA)(?![A-Z])\D*$"
)
IDENTITY_HINT = re.compile(r"IDENTI|CEDULA|(?<![A-Z])RUT(?![A-Z])")
AFTER_RUT_OR_DATE_RE = re.compile(r"(?:-\s?[\dK]|[/-]\d{2,4})\s*$")
AFTER_NUMBER_RE = re.compile(
    r"(?:-\d)?\s*\|?\s*$|\s*[|;-]?\s*(?:BOLETA|FACTURA|FECHA|R\.?U\.?T|S\.?I\.?I|"
    r"EMISION|EMITID|ORIGINAL|COPIA|"
    r"\d{1,2}[/-]\d{1,2}[/-])"
)
ADDRESS_LINE = re.compile(
    r"(?<![A-Z])(?:AV|AVDA|AVENIDA|CALLE|PASAJE|PSJE|DIRECCION|DOMICILIO|CASA MATRIZ|SUCURSAL|"
    r"CAMINO|PISO|OF|OFICINA|DEPTO|DEPARTAMENTO|LOCAL|TORRE|FONO|TELEFONOS?|TEL|CELULAR|FAX|"
    r"WHATSAPP|RES|RESOLUCION)(?![A-Z])"
)
PATIENT_HINT = re.compile(
    r"PACIENTE|BENEFICIARIO|AFILIADO|RECEPTOR|SENOR\(?ES\)?|CLIENTE|TITULAR|ASEGURADO"
)
PROVIDER_LABEL_RE = re.compile(
    r"^\s*(?:RAZON SOCIAL|EMISOR|PRESTADOR|PROFESIONAL|INSTITUCION)\s*:\s*(.+)"
)
_FECHA = r"(?<![A-Z])(?<!PROXIMA )(?<!PROX\. )(?<!PROX )(?<!NUEVA )(?<!SIGUIENTE )FECHA(?![A-Z])"
ATENCION_DATE_LABEL = re.compile(rf"{_FECHA}\s+(?:(?:Y|/|HORA|DEL?|LA)\s+)*(?:ATENCION|PRESTACION)")
NOT_CLAIMED_RE = re.compile(
    r"(?<![A-Z])(?:PROX|NUEVA|SIGUIENTE|FUTURA|ULTIMA|ANTERIOR|PREVIA|PRIMERA|OTRA|"
    r"SOLICIT(?!ANTE)|VENC|VCTO|VTO|PAGAR|HASTA|NACIM|NAC(?![A-Z])|CONTROL|CITA|"
    r"AGEND|RESERV)"
)
ATENCION_QUALIFIER = re.compile(
    r"\s*(?:(?:MEDICA|PROFESIONAL|CLINICA|AMBULATORIA|DEL? PACIENTE)\b)?"
    r"\s*(?:\(?DD.MM.A+\)?)?[\s:.|-]*(?:(?:DESDE|LUNES|MARTES|MIERCOLES|JUEVES|VIERNES|SABADO|"
    r"DOMINGO)\b[\s,]*)*"
)
DATE_LABELS = re.compile(rf"{_FECHA}\s+(?:DE\s+)?EMISION|{_FECHA}\s*:")
ANY_DATE_RE = re.compile("|".join(r.pattern for r in (DATE_NUM_RE, DATE_ISO_RE, DATE_TEXT_RE)))
TIME_OR_FILLER_RE = re.compile(
    r"\d{1,2}:\d{2}(?::\d{2})?|(?<![A-Z])(?:HRS?|AM|PM)(?![A-Z])|[\s|:.-]"
)
FECHA_CELL_RE = re.compile(rf"(?={_FECHA})")
UNRELATED_DATE_RE = re.compile(
    r"^(?:(?!\d{1,4}[/.-]\d|\d+ DE ).)*?"
    r"(?<![A-Z])(?:RES(?![A-Z])|RESOL|RESERV|IMPRES|NACIM|NAC(?![A-Z])|VENC|"
    r"VALID|PROX|PAGAR|HASTA|CONTROL|CITA|AGEND|VCTO|VTO|F\.? ?N\.|VIGENCIA|RETIRO|ENTREGA)"
)
SUBTOTAL_RE = re.compile(r"(?<![A-Z])S(?:UB)?[\s.-]*TOTAL(?:ES)?")
# Not a table header ("PRECIO DESCUENTO TOTAL"), whose amounts are on the next line.
DISCOUNT_TOTAL_RE = re.compile(
    r"(?:TOTAL(?:ES)?\s+(?:DE\s+)?DESCUENTOS?|^\W*DESCUENTOS?\s+TOTAL(?:ES)?)(?=.*\d)"
)
# Amounts before tax ("MONTO NETO") or the tax itself: only part of the total.
NET_AMOUNT_RE = re.compile(
    r"^\W*(?:(?:SUB[\s.-]*TOTAL|TOTAL|MONTO|VALOR)\s+)?"
    r"(?:NETO(?![A-Z]|\s+A\s+PAGAR)|(?:DEL?\s+)?I\.?V\.?A(?![A-Z])(?!\W*INC))"
)
PLAIN_AMOUNT_RE = re.compile(r"(?<![\d.,])\d{4,7}(?=\s*(?:[.,]?-+)?\s*$)")
# A tax listed apart, unless it is zero or exempt.
TAX_RE = re.compile(
    r"^(?!.*(?:EXENT|(?<![\d.,])0\s*%?\s*$)).*"
    r"(?<![A-Z])(?:I\.?V\.?A(?![A-Z])(?!\W*INC)|IMPUESTO(?!S?\s+INTERNOS)|IMPTO)"
)
ZERO_RE = re.compile(r"(?<![\d.,])0\s*$")
# Money on the page that is not the price: cash, change, points and discounts.
NOT_THE_PRICE_RE = re.compile(
    r"EFECTIVO|VUELTO|PUNTOS|DESCUENTO|DE?S?CTO|OFERTA|CONVENIO|PROMO|\$\s*-|-\s*\$"
)
DISCOUNT_RE = re.compile(r"DESCUENTO|DE?S?CTO|OFERTA|PROMO|SUB[\s.-]*TOTAL")
# With these, "A PAGAR" is what is left to pay, not the price.
PARTLY_PAID_RE = re.compile(
    r"(?<![A-Z])(?:ABON(?:O|AD)|APORTE|BONIF|BONO|COPAGO|PAGAD|SALDO|ANTICIPO)"
)
UNPARSED_DIGITS_RE = re.compile(r"(?<![\d.,])(?!20\d\d(?!\d))\d{4,}[^\w)]*$")
TOTAL_LABELS = re.compile(r"TOTAL|MONTO|VALOR A PAGAR|A PAGAR")
FINAL_TOTAL_RE = re.compile(r"^\W*(?:MONTO\s+)?TOTAL(?:\s+A PAGAR)?[\s:$]*[\d.,]+\W*$")
PARTIAL_AMOUNT_RE = re.compile(r"^\W*MONTO\s+(?:NETO|EXENTO|AFECTO)(?![A-Z])(?!.*(?:TOTAL|PAGAR))")
HONORARIOS_TOTAL_LABEL = re.compile(r"TOTAL\s+(?:DE\s+)?HONORARIOS?")
NET_LABELS = re.compile(r"RETEN|IMPTO|IMPUESTO|\bLIQUIDO\b")
DASHES = str.maketrans("\u2010\u2011\u2012\u2013\u2014\u2212", "------")
BONIF_LABELS = re.compile(r"BONIFICAD|BONIFICACION")
GLOSA_LABEL_RE = re.compile(r"POR\s+ATENCION\s+PROFESIONAL\s*:?")
GLOSA_LABEL_ORIGINAL_RE = re.compile(
    r"por\s+atenci(?:o\u0301?|\u00f3)n\s+profesional\s*:?", re.IGNORECASE
)
# Header lines that are never the issuer's name: document titles and document numbers.
NOT_A_NAME_RE = re.compile(
    rf"\s*(?:(?:BOLETA|FACTURA|HONORARIOS|ELECTRONICA){_TITLE_WORDS}"
    rf"(?:{_NUMBER_MARK}\s*:?\s*[\d.]+)?"
    rf"|(?:FOLIO\s*:?\s*)?(?:{_NUMBER_MARK}|FOLIO)\s*:?\s*[\d.]*|FECHA(?![A-Z]).*)\s*$"
)
TRAILING_AMOUNT_RE = re.compile(r"[\s$:]*\d{1,3}(?:\.\d{3})+\s*$")


def normalize_text(text: str) -> str:
    """Uppercase and strip accents so rules can use plain ASCII patterns."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.upper().replace("\r", "").translate(DASHES)


def classify_doc_type(norm: str) -> tuple[DocType, float]:
    """Return the best-scoring document type and a 0..1 confidence."""
    scores: dict[DocType, float] = {}
    for doc_type, rules in DOC_TYPE_RULES.items():
        score = sum(weight for pattern, weight in rules if re.search(pattern, norm))
        if score:
            scores[doc_type] = score
    if not scores:
        return DocType.OTRO, 0.2
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    best, best_score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0.0
    margin = (best_score - runner_up) / best_score
    confidence = min(0.95, 0.4 + min(best_score, 8) / 16 + margin * 0.15)
    return best, round(confidence, 2)


def parse_amount(raw: str) -> int | None:
    """Parse ``45.000``, ``45,000`` or ``45 000`` CLP amounts into an integer."""
    digits = re.sub(r"[.,\s]", "", raw)
    return int(digits) if digits.isdigit() else None


def _safe_date(year: int, month: int, day: int) -> date | None:
    if year < 100:
        year += 2000
    try:
        found = date(year, month, day)
    except ValueError:
        return None
    return found if 2000 <= found.year <= 2100 else None


def find_dates(line: str) -> list[date]:
    """All valid dates in a line (dd/mm/yyyy, yyyy-mm-dd, '5 de octubre de 2026')."""
    found: list[date] = []
    for d, m, y in DATE_NUM_RE.findall(line):
        parsed = _safe_date(int(y), int(m), int(d))
        if parsed:
            found.append(parsed)
    for y, m, d in DATE_ISO_RE.findall(line):
        parsed = _safe_date(int(y), int(m), int(d))
        if parsed:
            found.append(parsed)
    for d, month_name, y in DATE_TEXT_RE.findall(line):
        month = MONTHS.get(month_name)
        if month:
            parsed = _safe_date(int(y), month, int(d))
            if parsed:
                found.append(parsed)
    return found


def _is_table_header(line: str, label_start: int, rest: str) -> bool:
    """Whether the label heads the first column of a table: "FECHA ATENCION PRESTACION VALOR"."""
    is_header = label_start == 0 and not re.search(r"[\d:]", line)
    return is_header and not NOT_CLAIMED_RE.search(rest)


def _atencion_dates(lines: list[str]) -> tuple[list[date], list[date]]:
    """Dates of a plain "fecha de atención" label, and those with unknown words in between."""
    found: list[date] = []
    doubtful: list[date] = []
    for i, line in enumerate(lines):
        match = ATENCION_DATE_LABEL.search(line)
        if not match:
            continue
        before = FECHA_CELL_RE.split(line[: match.start()])[-1]
        if NOT_CLAIMED_RE.search(before):
            continue
        rest = line[match.end() :]
        qualifier = ATENCION_QUALIFIER.match(rest)
        rest = rest[qualifier.end() :] if qualifier else rest
        own = ANY_DATE_RE.match(rest)
        if own:
            found.extend(find_dates(own.group())[:1])
        elif (not rest or FECHA_CELL_RE.match(rest)) and i + 1 < len(lines):
            below = find_dates(lines[i + 1])
            only_dates = not TIME_OR_FILLER_RE.sub("", ANY_DATE_RE.sub("", lines[i + 1]))
            cells = FECHA_CELL_RE.split(line)[1:]
            empty = [n for n, cell in enumerate(cells) if not find_dates(cell)]
            position = len(FECHA_CELL_RE.split(line[: match.end()])) - 2
            if only_dates and len(below) == len(empty):
                found.append(below[empty.index(position)])
        elif i + 1 < len(lines) and _is_table_header(line, match.start(), rest):
            below = find_dates(lines[i + 1])
            is_resolution = re.search(r"(?<![A-Z])RES(?:OL|(?![A-Z]))", lines[i + 1])
            if len(below) == 1 and ANY_DATE_RE.match(lines[i + 1]) and not is_resolution:
                found.append(below[0])
        elif not NOT_CLAIMED_RE.search(rest):
            doubtful.extend(find_dates(FECHA_CELL_RE.split(rest)[0])[:1])
    return found, doubtful


def _dates_for_label(lines: list[str], index: int, label: re.Pattern[str]) -> list[date]:
    """Dates that belong to ``label`` on a line, pairing table headers with the row below."""
    line = lines[index]
    cells = FECHA_CELL_RE.split(line)[1:] or [line]
    position = next((i for i, cell in enumerate(cells) if label.match(cell)), None)
    if position is None:
        return []
    own = find_dates(cells[position])
    if own:
        return own
    if len(cells) == 1 and not UNRELATED_DATE_RE.search(line) and find_dates(line):
        return find_dates(line)
    following = lines[index + 1] if index + 1 < len(lines) else ""
    if FECHA_CELL_RE.search(following) or UNRELATED_DATE_RE.search(following):
        return []
    below = find_dates(following)
    empty = [i for i, cell in enumerate(cells) if not find_dates(cell)]
    if len(below) == len(empty):
        return [below[empty.index(position)]]
    heads_first_column = position == 0 and line.startswith(cells[0])
    return below if heads_first_column or len(below) < len(empty) else []


def _is_under_stacked_labels(lines: list[str], index: int) -> bool:
    """Whether this is the second date below two labels, one of them for an unrelated date."""
    if index < 3 or not all(ANY_DATE_RE.match(line) for line in lines[index - 1 : index + 1]):
        return False
    labels = lines[index - 3 : index - 1]
    return any(UNRELATED_DATE_RE.search(label) for label in labels) and all(
        not re.search(r"\d", label)
        and (FECHA_CELL_RE.search(label) or UNRELATED_DATE_RE.search(label))
        for label in labels
    )


def extract_date(lines: list[str]) -> date | None:
    """Prefer the fecha de atención, then other labelled dates, else the first date.

    An atención after the emission date is a future appointment, not the claimed one. Due dates,
    births and the like are never used: an empty fecha is better than a wrong one.
    """
    lines = [" ".join(line.split()) for line in lines]
    labelled = (_dates_for_label(lines, i, DATE_LABELS) for i in range(len(lines)))
    emission = next((dates[0] for dates in labelled if dates), None)
    found, doubtful = _atencion_dates(lines)
    for atencion in found:
        if emission is None or atencion <= emission:
            return atencion
    if emission and any(d < emission for d in doubtful):
        return None
    if emission:
        return emission
    for i, line in enumerate(lines):
        if _is_under_stacked_labels(lines, i):
            return None
        dates = find_dates(line)
        label = lines[i - 1] if i and ANY_DATE_RE.match(line) else ""
        if dates and not UNRELATED_DATE_RE.search(line) and not UNRELATED_DATE_RE.search(label):
            return dates[0]
    return None


def _line_amounts(line: str, labelled: bool) -> list[int]:
    raw = AMOUNT_RE.findall(line)
    if not raw and labelled:
        raw = BARE_AMOUNT_RE.findall(line) or DASHED_AMOUNT_RE.findall(line)
    return [a for a in (parse_amount(m) for m in raw) if a]


def _has_unreadable_amount(line: str) -> bool:
    """True when a line shows an amount that OCR broke, as in ``$ 28.O00``."""
    if len(MONEY_START_RE.findall(line)) > len(AMOUNT_RE.findall(line)):
        return True
    return not _line_amounts(line, labelled=True) and bool(UNREADABLE_TOTAL_RE.search(line))


def _looks_like_year(number: int) -> bool:
    return 2000 <= number < 2100


def _fallback_total(
    lines: list[str],
    plain: list[int],
    prices: list[int],
    bonif: list[int],
    before_tax: list[int],
    has_tax: bool,
) -> int | None:
    """The total when no line labels one with a well-formed amount.

    "TOTAL 2026" may be a year, so the only amount written as money beats it. An amount that
    disagrees with a labelled one is not trusted next to discounts, cash or points. A bonificación
    is the total only when it is the only amount.
    """
    largest = max(prices, default=0)
    readable = [p for p in plain if not _looks_like_year(p) or p in prices or 0 < largest <= p]
    if readable:
        total = max(readable)
        if max(prices + bonif, default=0) <= total:
            return total
        is_total = any(
            "TOTAL" in line and "PAGAR" not in line and int(match.group(1)) == total
            for line in lines
            if (match := PLAIN_TOTAL_RE.search(line)) is not None
        )
        explained = is_total or any(DISCOUNT_RE.search(line) for line in lines)
        partly_paid = any(PARTLY_PAID_RE.search(line) for line in lines)
        return total if explained and not partly_paid else None
    net = max(before_tax, default=0)
    if 0 < max(largest, net) < max(bonif, default=0):
        return None
    if net and largest <= net:
        return None if has_tax else net
    if plain and len(set(prices + bonif)) > 1:
        return None
    if (plain or net) and any(NOT_THE_PRICE_RE.search(line) for line in lines):
        return None
    if not largest and not plain and not net:
        return max(bonif, default=None)
    return largest or None


def extract_amount(lines: list[str], doc_type: DocType) -> tuple[int | None, int | None]:
    """Return ``(total, monto_bonificado)`` in CLP.

    A boleta de honorarios is claimed for its gross "Total Honorarios": retention and net
    (líquido) amounts are ignored. A label whose amount sits on the next line is supported.
    A subtotal or a total without thousands separators counts only when nothing better is
    found, and an unreadable total gives None. So does a net amount whose IVA is listed apart,
    or an unreadable partial amount unless a plain total line is readable.
    """
    is_boleta = doc_type == DocType.BOLETA_HONORARIOS
    honorarios: list[int] = []
    totals: list[int] = []
    bonif: list[int] = []
    plain: list[int] = []
    prices: list[int] = []
    before_tax: list[int] = []
    partial: list[int] = []
    has_tax = unreadable_net = False
    unreadable = unreadable_honorarios = unreadable_part = has_final_total = False
    for i, line in enumerate(lines):
        has_tax = has_tax or bool(TAX_RE.search(line))
        net = NET_LABELS.search(line) if is_boleta else None
        if net:
            line = line[: net.start()]
        line = DISCOUNT_TOTAL_RE.sub("DESCUENTO", line)
        is_honorarios = is_boleta and bool(HONORARIOS_TOTAL_LABEL.search(line))
        is_bonif = bool(BONIF_LABELS.search(line))
        is_subtotal = bool(SUBTOTAL_RE.search(line)) and "TOTAL" not in SUBTOTAL_RE.sub("", line)
        net_label = NET_AMOUNT_RE.match(line)
        is_before_tax = bool(net_label and not TOTAL_LABELS.search(line, net_label.end()))
        is_total = bool(TOTAL_LABELS.search(line)) or (not is_boleta and "LIQUIDO" in line)
        labelled = is_honorarios or is_bonif or is_total
        amounts = _line_amounts(line, labelled)
        digits = None if amounts else PLAIN_TOTAL_RE.search(line)
        if digits:
            if is_honorarios and _looks_like_year(int(digits.group(1))):
                unreadable_honorarios = True
            elif is_honorarios or not is_boleta:
                (honorarios if is_honorarios else plain).append(int(digits.group(1)))
            continue
        if is_before_tax and not amounts:
            amounts = [int(n) for n in PLAIN_AMOUNT_RE.findall(line)]
        broken = _has_unreadable_amount(line) or (
            is_honorarios and not amounts and bool(UNPARSED_DIGITS_RE.search(line))
        )
        own_zero = is_before_tax and bool(ZERO_RE.search(line))
        looks_below = labelled and not net and not own_zero and not (is_bonif and is_total)
        if not amounts and not broken and looks_below:
            following = lines[i + 1] if i + 1 < len(lines) else ""
            if not (
                NET_LABELS.search(following)
                or TOTAL_LABELS.search(following)
                or BONIF_LABELS.search(following)
            ):
                amounts = _line_amounts(following, labelled=True)
                broken = _has_unreadable_amount(following)
        is_part = is_before_tax or bool(PARTIAL_AMOUNT_RE.search(line))
        if broken and labelled and not (is_bonif or is_subtotal):
            if is_part and not is_boleta:
                unreadable_part = True
            else:
                unreadable = True
                unreadable_honorarios = unreadable_honorarios or is_honorarios
        unreadable_net = unreadable_net or (broken and is_before_tax)
        if not amounts:
            continue
        if is_before_tax:
            before_tax.extend(amounts)
            continue
        if is_bonif:
            bonif.append(amounts[-1])
            prices.extend(amounts[:-1])
            continue
        prices.extend(amounts)
        if is_honorarios:
            honorarios.append(amounts[-1])
        elif labelled and not is_subtotal:
            totals.append(amounts[-1])
            if is_part:
                partial.append(amounts[-1])
            has_final_total = has_final_total or bool(FINAL_TOTAL_RE.search(line))
    plain_total = max((p for p in plain if not _looks_like_year(p)), default=0)
    if partial and len(partial) == len(totals):
        # "MONTO EXENTO" stands for the total only when it is not one part of a larger one.
        if plain_total >= max(partial):
            totals = []
        elif before_tax:
            unreadable = True
    has_final_total = has_final_total or bool(plain_total and not totals)
    unreadable = unreadable or (unreadable_part and not has_final_total)
    if unreadable_honorarios or (unreadable and not honorarios):
        return None, max(bonif, default=None)
    if honorarios:
        total: int | None = max(honorarios)
    elif totals:
        total = max(totals)
    else:
        total = _fallback_total(lines, plain, prices, bonif, before_tax, has_tax)
        if unreadable_net and total not in plain:
            total = None
    return total, max(bonif, default=None)


def extract_glosa(original_lines: list[str], norm_lines: list[str]) -> str | None:
    """Service description of a boleta de honorarios ("Por atención profesional: …")."""
    for i, norm in enumerate(norm_lines):
        norm_match = GLOSA_LABEL_RE.search(norm)
        if not norm_match:
            continue
        match = GLOSA_LABEL_ORIGINAL_RE.search(original_lines[i]) or norm_match
        glosa = original_lines[i][match.end() :]
        following = norm_lines[i + 1] if i + 1 < len(norm_lines) else ""
        if not glosa.strip() and following and not _is_amount_label(following):
            glosa = original_lines[i + 1]
        glosa = TRAILING_AMOUNT_RE.sub("", glosa).strip(" :-")
        return glosa[:200] or None
    return None


def _is_amount_label(norm: str) -> bool:
    return any(r.search(norm) for r in (TOTAL_LABELS, HONORARIOS_TOTAL_LABEL, NET_LABELS))


def _is_document_number(norm: str, match: re.Match[str], doc_type: DocType) -> bool:
    """Whether an unlabelled "N° <digits>" can be the document's own number.

    Street numbers, phones and resolutions look the same, so the surrounding text decides. A
    payment document never takes the number of an orden or presupuesto: several boletas may
    share it, and a shared folio merges them.
    """
    start = norm.rfind("\n", 0, match.start()) + 1
    before = norm[start : match.start()]
    end = norm.find("\n", match.end())
    after = norm[match.end() : end if end >= 0 else len(norm)]
    if OWN_NUMBER_LABEL.search(before):
        return not (IDENTITY_HINT.search(before) or PATIENT_HINT.search(before))
    if doc_type not in PAYMENT_TYPES and OTHER_NUMBER_LABEL.search(before):
        return True
    own_title = re.match(rf"\W*(?:{OWN_TITLE_WORDS.get(doc_type, '(?!)')})(?![A-Z])", before)
    if own_title and TITLE_REST_RE.match(before, own_title.end()):
        return True
    if not AFTER_NUMBER_RE.match(after):
        return False
    if before.strip(" |"):
        return bool(AFTER_RUT_OR_DATE_RE.search(before))
    previous = norm[:start].rstrip("\n").rpartition("\n")[2]
    if doc_type in PAYMENT_TYPES and OTHER_NUMBER_HEADING.match(previous):
        return False
    wrapped_address = ADDRESS_LINE.search(previous) and not re.search(r"\d", previous)
    return not wrapped_address or bool(re.match(r"\s*S\.?I\.?I", norm[end + 1 :]))


def extract_folio(norm: str, doc_type: DocType) -> str | None:
    """Return the document number (folio / N° boleta), or None when no number is clearly it.

    A boleta never takes the number of another document it mentions ("Pago de factura N° 1"),
    and when a bare "N°" under its title disagrees with a later label, neither is used.
    """
    norm = re.sub(r"\n\s*\n", "\n\n", re.sub(r"[^\S\n]+", " ", norm))
    is_payment = doc_type in PAYMENT_TYPES
    labelled = [m for m in LABELLED_FOLIO_RE.finditer(norm) if not _is_row_below(norm, m)]
    if is_payment:
        labelled = [
            m
            for m in labelled
            if not OTHER_DOCUMENT_HINT.search(norm[max(0, m.start() - 40) : m.start()])
            and not _is_mention(norm, m)
        ]
    bare = [
        m
        for m in NUMBER_RE.finditer(norm)
        if not _is_row_below(norm, m) and _is_document_number(norm, m, doc_type)
    ]
    candidates = [m for m in labelled or bare if _folio_of(m)]
    if not candidates:
        return None
    first = candidates[0]
    if is_payment and labelled:
        title = PAYMENT_TITLE_RE.search(norm)
        has_own_title = title is not None and title.end() <= first.start()
        rivals = RIVAL_RE.finditer(norm, 0, first.start()) if has_own_title else ()
        if any(_folio_of(m) != _folio_of(first) and _may_be_own(norm, m) for m in rivals):
            return None
    return _folio_of(first)


def _is_mention(norm: str, match: re.Match[str]) -> bool:
    """Whether a boleta named mid-line, with the title further up, is another document.

    With the SII code, so is any second title: a list of referenced documents.
    """
    line_start = norm.rfind("\n", 0, match.start()) + 1
    if re.search(_SII_CODE, match.group()):
        # "N° 80 DEL 22-08-2014" is the SII resolution.
        if re.match(r"-\d|\s+DEL?\s+\d", norm[match.end() :]):
            return True
        if PAYMENT_TITLE_RE.search(norm, 0, match.start()):
            return True
        if norm[line_start : match.start()].strip(" |"):
            return bool(PAYMENT_TITLE_RE.search(norm, match.end()))
    return (
        bool(norm[line_start : match.start()].strip(" |"))
        and not match.group().startswith("FOLIO")
        and bool(PAYMENT_TITLE_RE.search(norm, 0, line_start))
    )


def _may_be_own(norm: str, match: re.Match[str]) -> bool:
    """Whether a bare "N°" could still be the boleta's number: not a street, office or phone."""
    before = norm[norm.rfind("\n", 0, match.start()) + 1 : match.start()]
    is_address = ADDRESS_LINE.search(before) and not re.search(r"\d", before)
    is_other = OTHER_NUMBER_LABEL.search(before) or UNRELATED_NUMBER_LABEL.search(before)
    return not is_address and not is_other


def _folio_of(match: re.Match[str]) -> str | None:
    return match.group(1).replace(".", "").lstrip("0") or None


def _is_row_below(norm: str, match: re.Match[str]) -> bool:
    """Whether the digits start a table row or amount below the label: "N°" / "1 CONSULTA"."""
    if not norm[: match.start(1)].rstrip(" ").endswith("\n"):
        return False
    after = norm[match.end() :].partition("\n")[0]
    is_short = len(match.group(1)) <= 3
    return "." in match.group(1) or (is_short and not AFTER_NUMBER_RE.match(after))


def extract_ruts(lines: list[str]) -> tuple[str | None, str | None, int | None]:
    """Return ``(provider_rut, patient_rut, provider_line_index)``."""
    provider: str | None = None
    provider_idx: int | None = None
    patient: str | None = None
    for i, line in enumerate(lines):
        for match in RUT_RE.finditer(line):
            canonical = rutlib.normalize(match.group(1))
            if canonical is None:
                continue
            context = line[: match.start()]
            if i > 0 and not context.strip():
                context = lines[i - 1]
            if PATIENT_HINT.search(context):
                patient = patient or canonical
            elif provider is None:
                provider, provider_idx = canonical, i
            elif patient is None and canonical != provider:
                patient = canonical
    return provider, patient, provider_idx


def _is_title_or_number(norm: str) -> bool:
    return bool(NOT_A_NAME_RE.match(" ".join(norm.split())))


def extract_provider_name(
    original_lines: list[str], norm_lines: list[str], provider_idx: int | None
) -> str | None:
    """Find the issuer's name from a label, the RUT line or the document header."""
    for orig, norm in zip(original_lines, norm_lines, strict=True):
        match = PROVIDER_LABEL_RE.search(norm)
        if match:
            start = match.start(1)
            name = orig[start:].strip(" :-")
            name = re.split(r"\s{2,}|\bRUT\b|R\.U\.T", name, flags=re.IGNORECASE)[0].strip()
            if len(name) >= 3:
                return name[:120]
    if provider_idx is not None:
        orig = original_lines[provider_idx]
        before = re.split(r"R\.?U\.?T\.?", orig, flags=re.IGNORECASE)[0].strip(" :-|")
        norm_before = normalize_text(before)
        if (
            len(before) >= 3
            and not RUT_RE.search(norm_before)
            and not _is_title_or_number(norm_before)
        ):
            return before[:120]
        above = provider_idx - 1
        while above >= 0 and _is_title_or_number(norm_lines[above]):
            above -= 1
        if above >= 0:
            prev = original_lines[above].strip()
            if len(prev) >= 3 and not re.search(r"\d{4,}", prev):
                return prev[:120]
    for orig, norm in zip(original_lines[:3], norm_lines[:3], strict=True):
        if _is_title_or_number(norm):
            continue
        candidate = orig.strip()
        if len(candidate) >= 3 and not re.search(r"\d{3,}", candidate):
            return candidate[:120]
    return None


def suggest_prestacion(norm: str, doc_type: DocType) -> TipoPrestacion | None:
    """Suggest the 'tipo de prestación' from keywords."""
    for tipo, pattern in PRESTACION_RULES:
        if re.search(pattern, norm):
            return tipo
    if doc_type == DocType.RECETA:
        return TipoPrestacion.MEDICAMENTOS
    if doc_type == DocType.BOLETA_HONORARIOS:
        return TipoPrestacion.CONSULTA_MEDICA
    return None


class RuleBasedClassifier:
    """Default offline classifier."""

    name = "rules"

    def classify(self, doc: RecognitionInput) -> Extraction:
        """Classify ``doc`` with regex/keyword rules."""
        return extract_from_text(doc.text)


def extract_from_text(text: str) -> Extraction:
    """Apply all rules to raw text."""
    original_lines = [line for line in text.replace("\r", "").split("\n") if line.strip()]
    norm_lines = [normalize_text(line) for line in original_lines]
    norm = "\n".join(norm_lines)
    if not norm.strip():
        return Extraction(doc_type=DocType.OTRO, confidence=0.0, classifier="rules")
    doc_type, confidence = classify_doc_type(norm)
    provider_rut, patient_rut, provider_idx = extract_ruts(norm_lines)
    total, bonificado = extract_amount(norm_lines, doc_type)
    extras: dict[str, object] = {}
    if bonificado is not None:
        extras["monto_bonificado"] = bonificado
    if doc_type == DocType.BOLETA_HONORARIOS:
        glosa = extract_glosa(original_lines, norm_lines)
        if glosa:
            extras["descripcion"] = glosa
    return Extraction(
        doc_type=doc_type,
        provider_name=extract_provider_name(original_lines, norm_lines, provider_idx),
        provider_rut=provider_rut,
        patient_rut=patient_rut,
        fecha=extract_date(norm_lines),
        monto=total,
        folio=extract_folio(norm, doc_type),
        tipo_prestacion=suggest_prestacion(norm, doc_type),
        confidence=confidence,
        classifier="rules",
        extras=extras,
    )
