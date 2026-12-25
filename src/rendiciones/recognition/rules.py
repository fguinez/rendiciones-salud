"""Rule-based classifier for Chilean health documents (regex + keywords)."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from itertools import chain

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
DATE_NUM_RE = re.compile(r"(?<!\d)(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})(?!\d)")
DATE_ISO_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
DATE_TEXT_RE = re.compile(r"(\d{1,2})\s+DE\s+([A-Z]+)\s+(?:DE|DEL)\s+(\d{4})")
# Thousands are split by dots, commas or (after "$") spaces, never a mix of them.
_GROUPED = r"\d{1,3}(?:\.\d{3})+|\d{1,3}(?:,\d{3})+"
# The number goes on, maybe with a letter that OCR read in place of a digit.
_CUT_SHORT = r"\d|[.,]\d|[.,]?[ODQILSBZ][\dODQILSBZ]*(?![A-Z])"
AMOUNT_RE = re.compile(
    rf"\$\s*:?\s*({_GROUPED}|\d{{1,3}}(?: \d{{3}})+|\d{{4,}}"
    r"|\d{1,3}(?![.,]\d| (?=[A-Z]*\d|OOO)[\dOILSB]{3}\b))"
    rf"(?:[.,]\d{{1,2}}(?!\d))?(?!{_CUT_SHORT})"
)
BARE_AMOUNT_RE = re.compile(rf"(?<![\d.,])({_GROUPED})(?![\d.,]|\s?-|{_CUT_SHORT})")
MONEY_START_RE = re.compile(r"\$\s*:?\s*[\dO]")
UNREADABLE_BARE_RE = re.compile(
    r"(?<![\w.,-])\d[\dOILSB]{0,2}(?:[., ][\dOILSB]{3})+(?![\w.,-]|\s-)"
)
# "N°", "Nº" (NFKD turns it into "NO"), "Nro.", "Número".
_NUMBER_MARK = r"(?:N\s?[°O]|NRO|NUMERO)\s*\.?"
# A document number: thousands dots allowed; never the start of a RUT, a date or an amount.
_FOLIO_NUMBER = (
    r"(\d{1,3}(?:\.\d{3})+|\d{1,12})"
    # An OCR letter or gap inside the number would cut it: 45O1, 45.O1, 45 01.
    r"(?![\dA-Z]|[.,][\dA-Z]|[ -][A-Z]\d| (?=[A-Z]?\d)[\dOIL]{2,3}(?![\w/.-]))"
    r"(?!(?<=\d{3}[\d.]\d{3})\s?-\s?[\dK]\b)"
    r"(?!(?<!\d{3})[/-]\d{1,2}[/-]|-\d{2}-\d{2}\b)"
    rf"(?!\s+DE\s+(?:{'|'.join(MONTHS)}))"
)
# Health words only extend a title on its own line: below it they start another field.
_TITLE_WORDS = (
    r"(?:[\s()]*(?:DE|Y|O|NO|VENTAS?|SERVICIOS?|HONORARIOS?|PRESTACION|ELECTRONIC[AO]S?|"
    r"AFECT[AO]S?|EXENT[AO]S?|AL?|IVA|TERCEROS|PROFESIONALES|BOLETA|FACTURA)"
    r"|[ ()]*(?:MEDIC[AO]S?|ATENCION|CLINICAS?))*[\s():|,./•-]*"
)
# A number tied to the document's own label: "FOLIO 1", "BOLETA ELECTRONICA N° 1", "N° BOLETA 1".
LABELLED_FOLIO_RE = re.compile(
    rf"(?<![A-Z])(?:FOLIO(?! (?:DE )?ATENCION| ?\n\d+ [A-Z]){_TITLE_WORDS}(?:{_NUMBER_MARK})?"
    rf"|(?:BOLETA|FACTURA){_TITLE_WORDS}{_NUMBER_MARK}"
    rf"|{_NUMBER_MARK}\s*(?:DE\s+)?(?:FOLIO|BOLETA|FACTURA){_TITLE_WORDS})"
    rf"\s*[:.]?\s*{_FOLIO_NUMBER}"
)
OTHER_DOCUMENT_HINT = re.compile(
    r"(?<![A-Z])(?:ANULA|REEMPLAZA|MODIFICA|REF|REFERENCIA|ASOCIAD[AO])\W*(?:A\s+)?(?:LA\s+)?$"
)
# Last resort: any "N° <digits>", accepted only where ``_is_document_number`` says so.
NUMBER_RE = re.compile(rf"(?<![A-Z]){_NUMBER_MARK}\s*:?\s*{_FOLIO_NUMBER}")
OWN_NUMBER_LABEL = re.compile(r"(?<![A-Z])(?:DOCUMENTO|COMPROBANTE|RECIBO|TICKET)\s*:?\s*$")
OTHER_NUMBER_LABEL = re.compile(
    r"(?<![A-Z])(?:PRESUPUESTO|PROGRAMA|COTIZACION|ORDEN|RECETA|INFORME|BONO|EXAMEN|"
    r"MEDIC[AO]|ATENCION|BONIFICACION)\s*:?\s*$"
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
ATENCION_QUALIFIER = re.compile(r"\s*(?:(?:MEDICA|PROFESIONAL|CLINICA|DEL? PACIENTE)\b)?[\s:.|-]*")
DATE_LABELS = re.compile(rf"{_FECHA}\s+(?:DE\s+)?EMISION|{_FECHA}\s*:")
ANY_DATE_RE = re.compile("|".join(r.pattern for r in (DATE_NUM_RE, DATE_ISO_RE, DATE_TEXT_RE)))
TIME_OR_FILLER_RE = re.compile(
    r"\d{1,2}:\d{2}(?::\d{2})?|(?<![A-Z])(?:HRS?|AM|PM)(?![A-Z])|[\s|:.-]"
)
FECHA_CELL_RE = re.compile(rf"(?={_FECHA})")
UNRELATED_DATE_RE = re.compile(
    r"^(?:(?!\d{1,4}[/.-]\d|\d+ DE ).)*?"
    r"(?<![A-Z])(?:RES(?![A-Z])|RESOL|RESERV|IMPRES|NACI|NAC(?![A-Z])|VENC|"
    r"VALID|PROX|PAGAR|HASTA|CONTROL|CITA|AGEND)"
)
SUBTOTAL_RE = re.compile(r"SUB[\s-]?TOTAL(?:ES)?")
TOTAL_LABELS = re.compile(r"TOTAL|MONTO|VALOR A PAGAR|A PAGAR")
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


def _atencion_dates(lines: list[str]) -> list[date]:
    """Dates right after a plain "fecha de atención" label, or alone on the row below it."""
    found: list[date] = []
    for i, line in enumerate(lines):
        match = ATENCION_DATE_LABEL.search(line)
        if not match:
            continue
        before = FECHA_CELL_RE.split(line[: match.start()])[-1]
        if re.search(r"[A-Z]\W*$", before) and not DATE_LABELS.fullmatch(before.strip()):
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
    return found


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
    return below


def extract_date(lines: list[str]) -> date | None:
    """Prefer the fecha de atención, then other labelled dates, else the first date.

    An atención after the emission date is a future appointment, not the claimed one. Due dates,
    births and the like are never used: an empty fecha is better than a wrong one.
    """
    lines = [" ".join(line.split()) for line in lines]
    labelled = (_dates_for_label(lines, i, DATE_LABELS) for i in range(len(lines)))
    emission = next((dates[0] for dates in labelled if dates), None)
    for atencion in _atencion_dates(lines):
        if emission is None or atencion <= emission:
            return atencion
    if emission:
        return emission
    for line in lines:
        dates = find_dates(line)
        if dates and not UNRELATED_DATE_RE.search(line):
            return dates[0]
    return None


def _line_amounts(line: str, labelled: bool) -> list[int]:
    raw = AMOUNT_RE.findall(line)
    if not raw and labelled:
        raw = BARE_AMOUNT_RE.findall(line)
    return [a for a in (parse_amount(m) for m in raw) if a]


def _has_unreadable_amount(line: str) -> bool:
    """True when a line shows an amount that OCR broke, as in ``$ 28.O00``."""
    if len(MONEY_START_RE.findall(line)) > len(AMOUNT_RE.findall(line)):
        return True
    return not _line_amounts(line, labelled=True) and bool(UNREADABLE_BARE_RE.search(line))


def extract_amount(lines: list[str], doc_type: DocType) -> tuple[int | None, int | None]:
    """Return ``(total, monto_bonificado)`` in CLP.

    A boleta de honorarios is claimed for its gross "Total Honorarios": retention and net
    (líquido) amounts are ignored. A label whose amount sits on the next line is supported.
    A subtotal counts only when there is no total, and an unreadable total gives None.
    """
    is_boleta = doc_type == DocType.BOLETA_HONORARIOS
    honorarios: list[int] = []
    totals: list[int] = []
    bonif: list[int] = []
    every: list[int] = []
    unreadable = unreadable_honorarios = False
    for i, line in enumerate(lines):
        net = NET_LABELS.search(line) if is_boleta else None
        if net:
            line = line[: net.start()]
        is_honorarios = is_boleta and bool(HONORARIOS_TOTAL_LABEL.search(line))
        is_bonif = bool(BONIF_LABELS.search(line))
        is_subtotal = bool(SUBTOTAL_RE.search(line)) and "TOTAL" not in SUBTOTAL_RE.sub("", line)
        is_total = bool(TOTAL_LABELS.search(line)) or (not is_boleta and "LIQUIDO" in line)
        labelled = is_honorarios or is_bonif or is_total
        amounts = _line_amounts(line, labelled)
        broken = _has_unreadable_amount(line)
        if not amounts and not broken and labelled and not net and not (is_bonif and is_total):
            following = lines[i + 1] if i + 1 < len(lines) else ""
            if not (
                NET_LABELS.search(following)
                or TOTAL_LABELS.search(following)
                or BONIF_LABELS.search(following)
            ):
                amounts = _line_amounts(following, labelled=True)
                broken = _has_unreadable_amount(following)
        if broken and labelled and not is_bonif and not is_subtotal:
            unreadable = True
            unreadable_honorarios = unreadable_honorarios or is_honorarios
        if not amounts:
            continue
        every.extend(amounts)
        if is_bonif:
            bonif.append(amounts[-1])
        elif is_honorarios:
            honorarios.append(amounts[-1])
        elif labelled and not is_subtotal:
            totals.append(amounts[-1])
    if unreadable_honorarios or (unreadable and not honorarios):
        return None, max(bonif, default=None)
    if honorarios:
        total: int | None = max(honorarios)
    else:
        total = max(totals) if totals else (max(every) if every else None)
    bonificado = max(bonif) if bonif else None
    if doc_type != DocType.COMPROBANTE_BONIFICACION and bonificado and not total:
        total = bonificado
    return total, bonificado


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
    if not AFTER_NUMBER_RE.match(after):
        return False
    if before.strip(" |"):
        return bool(AFTER_RUT_OR_DATE_RE.search(before))
    previous = norm[:start].rstrip("\n").rpartition("\n")[2]
    wrapped_address = ADDRESS_LINE.search(previous) and not re.search(r"\d", previous)
    return not wrapped_address or bool(re.match(r"\s*S\.?I\.?I", norm[end + 1 :]))


def extract_folio(norm: str, doc_type: DocType) -> str | None:
    """Return the document number (folio / N° boleta), or None when no number is clearly it."""
    norm = re.sub(r"[^\S\n]+", " ", norm)
    labelled = (
        m
        for m in LABELLED_FOLIO_RE.finditer(norm)
        if doc_type not in PAYMENT_TYPES
        or not OTHER_DOCUMENT_HINT.search(norm[max(0, m.start() - 40) : m.start()])
    )
    unlabelled = (m for m in NUMBER_RE.finditer(norm) if _is_document_number(norm, m, doc_type))
    for match in chain(labelled, unlabelled):
        folio = match.group(1).replace(".", "").lstrip("0")
        if folio:
            return folio
    return None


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
