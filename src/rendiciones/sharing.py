"""Rules for one orden médica used by several rendiciones without freeing any boleta."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from rendiciones.domain import (
    EDITABLE_STATUSES,
    SUPPORT_TYPES,
    DocRole,
    DocType,
    DocumentView,
    SharedDocumentError,
)

_NEVER_CLAIMED = SUPPORT_TYPES | {DocType.COMPROBANTE_BONIFICACION, DocType.DOCUMENTO_CHUBB}


@dataclass(frozen=True)
class Claim:
    """What a rendición claims: its documents without the shared orders, and its own fecha."""

    documents: Sequence[DocumentView]
    fechas: frozenset[date | None]
    complete: bool = True  # False when something that was sent is no longer here

    @property
    def boletas(self) -> list[DocumentView]:
        """Documents that are, or could be, a boleta: "otro" and any with a monto."""
        return [
            d
            for d in self._support
            if d.extraction.doc_type not in _NEVER_CLAIMED or d.extraction.monto is not None
        ]

    @property
    def comparable(self) -> list[DocumentView]:
        """The boletas, plus whatever has a folio: its type may be wrong."""
        return [d for d in self._support if d in self.boletas or _folio(d)]

    @property
    def _support(self) -> list[DocumentView]:
        return [d for d in self.documents if d.role == DocRole.SOPORTE]


def require_unsent(status: str, rendicion_id: int) -> None:
    """Refuse if a running pass sent the rendición while the file was being read."""
    if status not in EDITABLE_STATUSES:
        raise SharedDocumentError(f"La rendición {rendicion_id} ya se envió y no se modificó")


def order_fields_problem(doc: DocumentView) -> str | None:
    """Why the stored fields keep ``doc`` from being shared, or None."""
    if doc.role != DocRole.SOPORTE or doc.extraction.doc_type != DocType.ORDEN_MEDICA:
        return "no está marcado como orden médica"
    if doc.extraction.monto is not None:
        return "tiene un monto, como una boleta"
    if doc.extraction.folio is not None:
        return "tiene un N° de folio, como una boleta"
    return None


def _folio(doc: DocumentView) -> str:
    return "".join(c for c in doc.extraction.folio or "" if c.isdigit()).lstrip("0")


def _fechas(claim: Claim, documents: Iterable[DocumentView]) -> set[date | None]:
    return {*claim.fechas} | {d.extraction.fecha for d in documents}


def claim_doubt(own: Claim, sent: Claim) -> str:
    """Why ``own`` may claim again what ``sent`` already did ("" when they clearly differ).

    A new scan of a sent boleta is another file and may be misread, so both the folio and the
    fecha must differ. A different monto proves nothing: people correct it in the rendición.
    """
    ours, theirs = own.comparable, sent.comparable
    if not own.boletas:
        return "esta rendición no tiene una boleta propia"
    if not sent.boletas or not sent.complete:
        return "ya no están aquí todas las boletas de ese envío para compararlas"
    if not all(_folio(d) for d in ours):
        return "falta el folio de una boleta de esta rendición"
    if not all(_folio(d) for d in theirs):
        return "falta el folio de una boleta ya enviada"
    if {_folio(d) for d in ours} & {_folio(d) for d in theirs}:
        return "una boleta tiene el mismo folio que otra ya enviada"
    our_fechas, their_fechas = _fechas(own, ours), _fechas(sent, theirs)
    if None in our_fechas | their_fechas:
        return "falta la fecha de una boleta"
    if our_fechas & their_fechas:
        return "una boleta tiene la misma fecha que otra ya enviada"
    return ""
