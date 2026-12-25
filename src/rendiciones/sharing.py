"""Rules for one orden médica used by several rendiciones without freeing any boleta."""

from __future__ import annotations

from collections.abc import Iterable

from rendiciones.domain import SUPPORT_TYPES, DocRole, DocType, DocumentView

_NEVER_CLAIMED = SUPPORT_TYPES | {DocType.COMPROBANTE_BONIFICACION, DocType.DOCUMENTO_CHUBB}


def order_fields_problem(doc: DocumentView) -> str | None:
    """Why the stored fields keep ``doc`` from being shared, or None."""
    if doc.role != DocRole.SOPORTE or doc.extraction.doc_type != DocType.ORDEN_MEDICA:
        return "no está marcado como orden médica"
    if doc.extraction.monto is not None:
        return "tiene un monto, como una boleta"
    if doc.extraction.folio is not None:
        return "tiene un N° de folio, como una boleta"
    return None


def _claims(docs: Iterable[DocumentView]) -> list[DocumentView]:
    """Documents that are, or could be, what is being claimed: "otro" and any with a monto."""
    return [
        d
        for d in docs
        if d.role == DocRole.SOPORTE
        and (d.extraction.doc_type not in _NEVER_CLAIMED or d.extraction.monto is not None)
    ]


def _folio(doc: DocumentView) -> str:
    return "".join(c for c in doc.extraction.folio or "" if c.isdigit()).lstrip("0")


def _may_match(a: object, b: object) -> bool:
    return a is None or b is None or a == b


def claim_doubt(
    own: Iterable[DocumentView], sent: Iterable[DocumentView], *, sent_complete: bool
) -> str:
    """Why ``own`` may claim again what ``sent`` already did ("" when they clearly differ).

    Both exclude the shared orders. A new scan of a sent boleta is another file, so the
    boletas must differ in their folio, and also in their fecha or monto.
    """
    ours, theirs = _claims(own), _claims(sent)
    if not ours:
        return "esta rendición no tiene una boleta propia"
    if not theirs or not sent_complete:
        return "ya no están aquí todas las boletas de ese envío para compararlas"
    if any(not _folio(d) for d in ours):
        return "falta el folio de una boleta de esta rendición"
    if any(not _folio(d) for d in theirs):
        return "falta el folio de una boleta ya enviada"
    for a in ours:
        for b in theirs:
            if _folio(a) == _folio(b):
                return "una boleta tiene el mismo folio que otra ya enviada"
            if _may_match(a.extraction.fecha, b.extraction.fecha) and _may_match(
                a.extraction.monto, b.extraction.monto
            ):
                return "una boleta puede tener la misma fecha y monto que otra ya enviada"
    return ""
