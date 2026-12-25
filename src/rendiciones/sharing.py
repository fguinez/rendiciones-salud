"""Rules for one orden médica used by several rendiciones without freeing any boleta.

Nothing here decides that two expenses are different: only a person does, for the exact files
and values they saw side by side. ``pair_token`` identifies what they saw.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from typing import Any

from rendiciones.domain import (
    EDITABLE_STATUSES,
    DocRole,
    DocType,
    DocumentView,
    RendicionView,
    SharedDocumentError,
    Status,
)


@dataclass(frozen=True)
class Side:
    """What one rendición claims at a portal."""

    rendicion: RendicionView
    documents: tuple[DocumentView, ...]

    @classmethod
    def of(cls, rendicion: RendicionView, portal: str, sent: Set[str]) -> Side:
        """Its support documents, for Chubb also the comprobantes, and whatever it already sent."""
        roles = {DocRole.SOPORTE} | ({DocRole.BONIFICACION_COLMENA} if portal == "chubb" else set())
        return cls(
            rendicion,
            tuple(d for d in rendicion.documents if d.role in roles or d.sha256 in sent),
        )

    @property
    def own(self) -> tuple[DocumentView, ...]:
        """Its documents without the shared orders."""
        return tuple(d for d in self.documents if not d.is_shared)

    def state(self) -> list[object]:
        """Everything a confirmation depends on, in a stable order."""
        r = self.rendicion
        documents = sorted(
            [
                d.sha256,
                d.role.value,
                d.extraction.doc_type.value,
                d.extraction.folio,
                str(d.extraction.fecha),
                d.extraction.monto,
                d.extraction.provider_rut,
                d.extraction.provider_name,
            ]
            for d in self.documents
        )
        return [r.id, r.tipo_prestacion, str(r.fecha_atencion), r.monto, documents]


@dataclass(frozen=True)
class Pair:
    """Two rendiciones with a common orden médica, as a person compares them for a portal."""

    portal: str
    sides: tuple[Side, Side]
    confirmed: bool = False

    @property
    def token(self) -> str:
        """Digest of both sides; any change in either gives another one."""
        return pair_token(self.portal, *self.sides)


def pair_token(portal: str, one: Side, other: Side) -> str:
    """Same digest whichever side comes first."""
    states = sorted((one.state(), other.state()), key=lambda s: str(s[0]))
    return hashlib.sha256(json.dumps([portal, states]).encode()).hexdigest()


def next_portal(rendicion: RendicionView) -> str | None:
    """Portal the rendición would be sent to next, or None if it is not waiting to be sent."""
    status = rendicion.status
    if status == Status.ERROR and rendicion.status_before_error is not None:
        status = rendicion.status_before_error
    if status in EDITABLE_STATUSES:
        return "colmena"
    return "chubb" if status == Status.COLMENA_APROBADA else None


def require_unsent(status: str, rendicion_id: int) -> None:
    """Refuse if a running pass sent the rendición while the file was being read."""
    if status not in EDITABLE_STATUSES:
        raise SharedDocumentError(f"La rendición {rendicion_id} ya se envió y no se modificó")


def send_started(
    history: Sequence[tuple[int, str, Mapping[str, Any]]], portal: str, request_id: str
) -> int:
    """Event from which the files of a rendición are those of the request.

    It is the first final click after the previous request, since any of them may be the one that
    got through, unless a person checked the portal and cleared the marker before another click.
    A N° registered again, or that already was of another rendición (``enviada_de_otra``), closes
    nothing, and neither does clearing a click that got its N°.
    Without clicks (registered by hand) it is the registration. In doubt, the earliest one.
    """
    clicks: list[int] = []
    first_click = 0
    cleared = done = False
    seen: set[object] = set()
    for at, kind, detail in history:
        if kind == "enviada_de_otra":
            seen.add(detail.get("request_id"))
        elif kind == f"{portal}_enviada":
            if request_id and detail.get("request_id") == request_id:
                return clicks[0] if clicks else at
            if detail.get("request_id") not in seen:
                clicks, cleared = [], False
            seen.add(detail.get("request_id"))
        elif kind == f"{portal}_marcador_borrado":
            cleared = not done
        elif kind == f"{portal}_marcador" and detail.get("state") == "done":
            done = True
        elif kind == f"{portal}_marcador" and detail.get("state") == "final_click":
            first_click = first_click or at
            clicks = [at] if cleared else [*clicks, at]
            cleared = done = False
    return clicks[0] if clicks and not request_id else first_click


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
    return _digits(doc.extraction.folio or "").lstrip("0")


def _digits(text: str) -> str:
    return "".join(c for c in text if c.isdigit())


def pair_warnings(pair: Pair, pages: Mapping[int, int], texts: Mapping[int, str]) -> list[str]:
    """What suggests that both sides claim the same expense. It never permits anything.

    ``pages`` and ``texts`` (embedded text, no OCR) are keyed by document id.
    """
    one, other = pair.sides
    found = []
    if {_folio(d) for d in one.own} & {_folio(d) for d in other.own} - {""}:
        found.append("Hay documentos con el mismo folio en las dos.")
    for side, against in ((one, other), (other, one)):
        for doc in side.own:
            folio = _folio(doc)
            if len(folio) < 3:
                continue
            found += [
                f"El folio {doc.extraction.folio} de «{doc.original_name}» aparece dentro de "
                f"«{d.original_name}» (#{against.rendicion.id})."
                for d in against.own
                if folio != _folio(d) and folio in _numbers(texts.get(d.id, ""))
            ]
    fechas = [
        {side.rendicion.fecha_atencion, *(d.extraction.fecha for d in side.own)} - {None}
        for side in pair.sides
    ]
    if fechas[0] & fechas[1]:
        found.append("Coincide una fecha.")
    montos = [
        {side.rendicion.monto, *(d.extraction.monto for d in side.own)} - {None}
        for side in pair.sides
    ]
    if montos[0] & montos[1]:
        found.append("Coincide un monto.")
    providers = [
        {d.extraction.provider_rut for d in side.own}
        | {(d.extraction.provider_name or "").strip().casefold() for d in side.own}
        for side in pair.sides
    ]
    if providers[0] & providers[1] - {None, ""}:
        found.append("Son del mismo prestador.")
    for side in pair.sides:
        if not side.own:
            found.append(f"La #{side.rendicion.id} solo tiene la orden, sin boleta que comparar.")
        found += [
            f"«{d.original_name}» (#{side.rendicion.id}) tiene {pages[d.id]} páginas: "
            "puede traer más de una boleta."
            for d in side.own
            if pages.get(d.id, 1) > 1
        ]
        found += [
            f"«{d.original_name}» (#{side.rendicion.id}) no se pudo leer: ábrelo y revísalo."
            for d in side.own
            if pages.get(d.id) == 0
        ]
        found += [
            f"«{d.original_name}» (#{side.rendicion.id}) no tiene folio leído."
            for d in side.own
            if not _folio(d)
        ]
    return found


def _numbers(text: str) -> set[str]:
    return {_digits(word).lstrip("0") for word in text.replace("°", " ").split()} - {""}
