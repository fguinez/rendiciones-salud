"""What a rendición still lacks, or what is doubtful, before it is sent to Colmena and Chubb.

It only reports. Every ``FALTA`` comes from the same functions that refuse the send in the portal
clients (routing, file preparation, date window, earlier requests), run here without a browser.
What only a portal can answer is never presented as settled.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from threading import Lock

from rendiciones.automation.base import PortalError
from rendiciones.automation.browser.common import Blocks, blocking_reason, private_tmpdir
from rendiciones.automation.browser.files import (
    CHUBB_MAX_FILE,
    COLMENA_MAX_TOTAL,
    UploadFile,
    prepare_chubb,
    prepare_colmena,
)
from rendiciones.automation.browser.mappings import (
    CHUBB_MAX_AGE_DAYS,
    SLOT_LABELS,
    ColmenaPrestacion,
    ColmenaSlot,
    check_chubb_date,
    chubb_prestacion,
    colmena_hints,
    colmena_prestacion,
    patient_ruts,
    route_colmena_documents,
)
from rendiciones.db import EarlierRequest, Repository
from rendiciones.domain import DocType, DocumentView, RendicionView, TipoPrestacion
from rendiciones.recognition.text import load_image, pdf_pages

logger = logging.getLogger(__name__)

COLMENA, CHUBB = "colmena", "chubb"
CLOSING_DAYS = timedelta(days=10)  # when to warn that Chubb's window is about to close

_preparing = Lock()  # a refresh waits for the files being prepared instead of repeating them

_FIELD_NAMES = {
    "tipo_prestacion": "el tipo de prestación",
    "fecha_atencion": "la fecha de atención",
    "monto": "el monto",
}

Prepare = Callable[[Sequence[tuple[int, Path, str]], Path], list[UploadFile]]
_PREPARE: dict[str, Prepare] = {COLMENA: prepare_colmena, CHUBB: prepare_chubb}
_MAX_BYTES = {COLMENA: COLMENA_MAX_TOTAL, CHUBB: CHUBB_MAX_FILE}


class Level(StrEnum):
    """``FALTA``: as things are, it is not sent. ``REVISA``: a person should look at it."""

    FALTA = "falta"
    REVISA = "revisa"


@dataclass(frozen=True)
class Target:
    """What to open to fix it: a field, a document (and its field), a comparison or a section."""

    kind: str  # "field" | "document" | "compare" | "documents" | "history"
    field: str | None = None
    document_id: int | None = None
    rendicion_id: int | None = None


DOCUMENTS = Target("documents")
HISTORY = Target("history")


@dataclass(frozen=True)
class Item:
    """One line of the checklist."""

    level: Level
    portal: str | None  # None: it matters for both
    text: str
    target: Target
    unless_rejected: bool = False  # only holds until the portal shows a request as rejected
    from_file: bool = False  # found by opening the files, which takes longer
    damaged: bool = False  # the document's file could not be prepared


def checklist(
    repo: Repository,
    rendicion: RendicionView,
    tmp_dir: Path,
    today: date,
    *,
    chubb: bool = True,
    files: bool = True,
    sending: Callable[[], bool] = lambda: False,
) -> list[Item]:
    """Everything the app can tell before sending.

    ``chubb`` is whether the workflow uses it. Without ``files`` the documents are not opened,
    so it answers at once but says nothing about them. ``sending`` tells whether a pass is
    running: a send without its N° may then be in progress, not interrupted.
    """
    items = [
        Item(Level.FALTA, None, f"Falta {_FIELD_NAMES[name]}.", Target("field", field=name))
        for name in rendicion.missing_fields
    ]
    if rendicion.tipo_prestacion is None and not rendicion.support_documents:
        text = "Faltan los documentos. Colmena exige al menos la boleta o factura."
        items.append(Item(Level.FALTA, COLMENA, text, DOCUMENTS))
    work = tmp_dir if files else None
    items += _colmena(rendicion, work)
    items += _earlier(repo, rendicion, COLMENA, sending)
    if chubb:
        items += _chubb(rendicion, work, today)
        items += _earlier(repo, rendicion, CHUBB, sending)
    broken = {i.target.document_id for i in items if i.damaged}
    if files:
        items += _unreadable([d for d in rendicion.support_documents if d.id not in broken])
    unique: dict[tuple[Level, str, Target], Item] = {}
    for item in items:  # e.g. a file missing on disk stops both portals: say it once
        key = (item.level, item.text, item.target)
        same = unique.setdefault(key, item)
        if same.portal != item.portal:
            unique[key] = replace(same, portal=None)
    return list(unique.values())


# --------------------------------------------------------------------------- Colmena


def _colmena(rendicion: RendicionView, tmp_dir: Path | None) -> Iterator[Item]:
    if rendicion.monto == 0:
        yield Item(Level.REVISA, COLMENA, "El monto es $ 0.", Target("field", field="monto"))
    tipo, docs = rendicion.tipo_prestacion, rendicion.support_documents
    if tipo is None:
        return
    try:
        prestacion = colmena_prestacion(tipo, colmena_hints(docs), rendicion.id)
    except PortalError as exc:
        text = f"{exc}."
        if tipo != TipoPrestacion.OTRO:
            text += (
                " La app no la enviará. Si el tipo está bien, pregunta directamente a Colmena cómo "
                "pedir el reembolso; si está mal, corrígelo."
            )
        yield Item(Level.FALTA, COLMENA, text, Target("field", field="tipo_prestacion"))
        return
    name = prestacion.sub_labels[-1] if prestacion.sub_labels else prestacion.tipo_label
    routing = route_colmena_documents(prestacion, docs)
    for slot in routing.missing:
        yield Item(
            Level.FALTA,
            COLMENA,
            f"Falta «{SLOT_LABELS[slot]}», que Colmena exige para «{name}». Agrega ese documento "
            "o, si ya está, corrige su tipo.",
            DOCUMENTS,
        )
    if tmp_dir:
        yield from _files(COLMENA, [d for docs in routing.slots.values() for d in docs], tmp_dir)
    if prestacion.note:
        yield _guess(tipo, prestacion, name)
    for doc in routing.slots[ColmenaSlot.DETALLE]:
        if doc.extraction.doc_type != DocType.PROGRAMA_MEDICO:
            yield Item(
                Level.REVISA,
                COLMENA,
                f"«{doc.original_name}» irá a Colmena como «{SLOT_LABELS[ColmenaSlot.DETALLE]}». "
                "Revisa que sirva como detalle.",
                Target("document", document_id=doc.id, field="doc_type"),
            )
    for doc in routing.left_out:
        yield Item(
            Level.REVISA,
            COLMENA,
            f"«{doc.original_name}» no irá a Colmena: solo recibe una orden médica o receta.",
            Target("document", document_id=doc.id, field="doc_type"),
        )


def _guess(tipo: TipoPrestacion, prestacion: ColmenaPrestacion, name: str) -> Item:
    if tipo == TipoPrestacion.PROCEDIMIENTO:
        why = "Colmena separa las colonoscopías y endoscopías, y la app no las distingue."
    else:
        why = "Ningún documento dice de qué atención se trata: si es otra, corrige el prestador."
    return Item(
        Level.REVISA,
        COLMENA,
        f"Irá a Colmena como «{name}». {why}",
        Target("field", field="tipo_prestacion"),
    )


# ----------------------------------------------------------------------------- Chubb


def _chubb(rendicion: RendicionView, tmp_dir: Path | None, today: date) -> Iterator[Item]:
    docs = rendicion.support_documents
    if rendicion.tipo_prestacion is not None:
        try:
            chubb_prestacion(rendicion.tipo_prestacion, rendicion.id)
        except PortalError as exc:
            yield Item(Level.FALTA, CHUBB, f"{exc}.", Target("field", field="tipo_prestacion"))
    if rendicion.fecha_atencion is not None:
        try:
            check_chubb_date(rendicion.fecha_atencion, today)
        except PortalError as exc:
            text = f"{exc}. "
            if rendicion.fecha_atencion > today:
                text += "Corrígela con la de la boleta."
            else:
                text += "Corrígela solo si no coincide con la boleta."
            yield Item(Level.FALTA, CHUBB, text, Target("field", field="fecha_atencion"))
        else:
            yield from _closing_window(rendicion.fecha_atencion, today)
    if rendicion.tipo_prestacion == TipoPrestacion.LENTES and not any(
        d.extraction.doc_type == DocType.ORDEN_MEDICA for d in docs
    ):
        text = "Chubb pide una orden médica para lentes, y ningún documento está marcado así."
        if any(d.extraction.doc_type == DocType.RECETA for d in docs):
            text += " Una receta sirve en Colmena, pero no en Chubb."
        yield Item(Level.REVISA, CHUBB, text, DOCUMENTS)
    if tmp_dir:
        yield from _files(CHUBB, docs, tmp_dir)
    patients = patient_ruts(docs)
    if docs and len(patients) != 1:
        text = (
            "Los documentos tienen RUT de pacientes distintos. Si más de uno está en tu seguro de "
            "Chubb, no se enviará."
            if patients
            else "Ningún documento tiene el RUT del paciente. Si tu seguro de Chubb cubre a más de "
            "una persona, no se enviará."
        )
        first = next((d for d in docs if not d.is_shared), docs[0])
        target = Target("document", document_id=first.id, field="patient_rut")
        yield Item(Level.REVISA, CHUBB, text, target)


def _closing_window(fecha: date, today: date) -> Iterator[Item]:
    """Chubb is only sent after Colmena approves, so its last days may not be enough."""
    last = fecha + timedelta(days=CHUBB_MAX_AGE_DAYS)
    if last - today <= CLOSING_DAYS:
        text = (
            f"Solo se puede enviar a Chubb hasta el {last:%d/%m/%Y}, y antes Colmena tiene que "
            "aprobarla."
        )
        yield Item(Level.REVISA, CHUBB, text, Target("field", field="fecha_atencion"))


# ----------------------------------------------------------------------------- files


def _files(portal: str, docs: Sequence[DocumentView], tmp_dir: Path) -> Iterator[Item]:
    """Run the client's own preparation on the files; Chubb limits each one, Colmena the sum."""
    together = portal == COLMENA
    if together and _preparation_error(portal, docs, tmp_dir) is None:
        return
    found = False
    for doc in docs:
        error = _preparation_error(portal, [doc], tmp_dir)
        if error is None:
            continue
        found = True
        # Whether Chubb gets a comprobante uploaded by hand depends on the form it shows.
        by_hand = doc.extraction.doc_type == DocType.COMPROBANTE_BONIFICACION
        level = Level.REVISA if by_hand else Level.FALTA
        text = _file_text(portal, doc)
        damaged = not _too_heavy(portal, doc)
        target = Target("document", document_id=doc.id)
        yield Item(level, portal, text, target, from_file=True, damaged=damaged)
    if together and not found:
        error = _preparation_error(portal, docs, tmp_dir) or "Los archivos no se pudieron preparar"
        biggest = max(docs, key=lambda d: d.size)
        target = Target("document", document_id=biggest.id)
        yield Item(Level.FALTA, portal, f"{error}.", target, from_file=True)


def _modified(path: Path) -> int | None:
    """When the file last changed, or None if it is not on disk."""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _too_heavy(portal: str, doc: DocumentView) -> bool:
    """Whether a PDF, which cannot be recompressed, is over the limit on its own."""
    return doc.mime == "application/pdf" and doc.size > _MAX_BYTES[portal]


def _file_text(portal: str, doc: DocumentView) -> str:
    name, insurer = f"«{doc.original_name}»", portal.capitalize()
    if _modified(doc.path) is None:
        return f"{name} no está en el disco. Vuelve a subir ese mismo archivo."
    limit = _MAX_BYTES[portal]
    if _too_heavy(portal, doc):
        scope = "para todos los archivos juntos" if portal == COLMENA else "por archivo"
        return (
            f"{name} pesa más de {limit // 1_000_000} MB, el máximo de {insurer} {scope}. "
            "Sube una versión más liviana."
        )
    return f"{name} no se puede preparar para {insurer}: puede estar dañado."


def _preparation_error(portal: str, docs: Sequence[DocumentView], tmp_dir: Path) -> str | None:
    """Why the client could not prepare these files, or None if it can."""
    files = tuple((d.id, d.path, d.mime, _modified(d.path)) for d in docs)
    if any(modified is None for *_, modified in files):
        return "Falta un archivo en el disco"
    try:
        with _preparing:
            return _prepare(portal, files, tmp_dir)
    except Exception as exc:  # the pipeline also stops the send on any exception
        return type(exc).__name__


@lru_cache(maxsize=256)
def _prepare(
    portal: str, files: tuple[tuple[int, Path, str, int | None], ...], tmp_dir: Path
) -> str | None:
    """The client's refusal, if any. Remembered, as recompressing is slow; a crash is not."""
    with private_tmpdir(tmp_dir) as work:
        try:
            _PREPARE[portal]([(i, path, mime) for i, path, mime, _ in files], work)
        except PortalError as exc:
            return str(exc)
    return None


def _unreadable(docs: Sequence[DocumentView]) -> Iterator[Item]:
    for doc in docs:
        modified = _modified(doc.path)
        if modified is not None and not _opens(doc.path, doc.mime, modified):
            yield Item(
                Level.REVISA,
                None,
                f"«{doc.original_name}» no se pudo leer: puede estar dañado o tener clave. "
                "Ábrelo para comprobarlo.",
                Target("document", document_id=doc.id),
                from_file=True,
            )


@lru_cache(maxsize=1024)
def _opens(path: Path, mime: str, _modified: int) -> bool:
    if mime == "application/pdf":
        return pdf_pages(path)[0] > 0
    try:
        load_image(path)
    except Exception as exc:
        logger.info("an image could not be opened (%s)", type(exc).__name__)
        return False
    return True


# ----------------------------------------------------------------- earlier requests


def _earlier(
    repo: Repository, rendicion: RendicionView, portal: str, sending: Callable[[], bool]
) -> Iterator[Item]:
    """Requests that make the duplicate guard refuse, or ask the portal before sending."""
    name = portal.capitalize()
    marker = repo.get_marker(rendicion.id, portal)
    if marker is not None:  # the client settles that send instead of making another
        if not marker.request_id and sending():
            yield _in_progress(portal, HISTORY)
        else:
            yield _interrupted(portal, rendicion.id, marker.request_id)
        return
    for earlier in repo.earlier_requests(portal, rendicion):
        reason = blocking_reason(earlier, rendicion.id)
        target = HISTORY if reason == Blocks.OWN_REQUEST else DOCUMENTS
        others = " y ".join(f"#{other}" for other in earlier.to_compare)
        if earlier.request_id and _known_rejected(repo, portal, earlier):
            own = earlier.rendicion_id == rendicion.id
            of = "" if own else f" de la rendición #{earlier.rendicion_id}, con la que comparte"
            of += "" if own else " documentos,"
            text = (
                f"La solicitud N° {earlier.request_id}{of} figura aquí como rechazada. Esta solo "
                f"se enviará si {name} todavía la muestra así."
            )
            yield Item(Level.REVISA, portal, text, target, unless_rejected=True)
        elif reason != Blocks.UNCOMPARED and not earlier.request_id and sending():
            yield _in_progress(portal, target)
        elif reason != Blocks.UNCOMPARED:
            text = _blocking_text(name, reason, earlier)
            yield Item(Level.FALTA, portal, text, target, unless_rejected=bool(earlier.request_id))
        elif portal == CHUBB:  # the app compares for Chubb once Colmena approves
            text = (
                f"Usa la misma orden médica que {others}, con un envío a Chubb. Cuando Colmena "
                "apruebe esta rendición, tendrás que compararlas para Chubb."
            )
            yield Item(Level.REVISA, portal, text, target, unless_rejected=bool(earlier.request_id))
        else:
            for other in earlier.to_compare:
                yield Item(
                    Level.FALTA,
                    portal,
                    f"Falta compararla con #{other}, que usa la misma orden médica. No se enviará "
                    f"hasta que confirmes que son gastos distintos{_unless(name, earlier)}.",
                    Target("compare", rendicion_id=other),
                    unless_rejected=bool(earlier.request_id),
                )


def _in_progress(portal: str, target: Target) -> Item:
    """Never offers ``clear-marker``: it would drop the guard of the send being made."""
    text = (
        f"Un envío a {portal.capitalize()} de esta rendición, o de una con la que comparte "
        "documentos, todavía no tiene N°, y la app está usando el navegador. Espera a que termine."
    )
    return Item(Level.FALTA, portal, text, target)


def _interrupted(portal: str, rendicion_id: int, request_id: str | None) -> Item:
    name = portal.capitalize()
    if request_id:
        when = "la próxima pasada" if portal == COLMENA else "cuando Colmena la apruebe, la app"
        text = (
            f"Un envío anterior ya obtuvo la solicitud N° {request_id} en {name}: no se enviará "
            f"otra, {when} registrará esa."
        )
        return Item(Level.REVISA, portal, text, HISTORY)
    text = f"Un envío anterior a {name} quedó interrumpido, así que no se enviará de nuevo. "
    if portal == COLMENA:
        text += "La próxima pasada buscará esa solicitud en Colmena; si no la encuentra, revisa"
    else:
        text += "Revisa"
    text += f" el portal y, si no existe, {_clear_marker(rendicion_id, portal)}."
    return Item(Level.FALTA, portal, text, HISTORY)


def _blocking_text(name: str, reason: Blocks, earlier: EarlierRequest) -> str:
    unless = _unless(name, earlier)
    if reason == Blocks.OWN_REQUEST:
        return (
            f"Ya tiene la solicitud N° {earlier.request_id} en {name}. No se enviará otra vez"
            f"{unless}."
        )
    gone = "" if earlier.rendicion_exists else " (eliminada)"
    of = f"de la rendición #{earlier.rendicion_id}{gone}"
    if earlier.request_id:
        request = f"la solicitud N° {earlier.request_id} {of} en {name}"
    else:
        request = f"un envío interrumpido a {name} {of}"
    if reason == Blocks.FILES_MISSING:
        text = (
            f"Comparte la orden médica con {request}, y los archivos de ese envío ya no están "
            f"para compararlos. No se enviará{unless}."
        )
    else:
        text = f"Tiene documentos que ya usó {request}. No se enviará{unless}."
    if not earlier.request_id:
        command = _clear_marker(earlier.rendicion_id, name.lower())
        text += f" Revisa el portal y, si no existe, {command}."
    return text


def _clear_marker(rendicion_id: int, portal: str) -> str:
    command = f"uv run rendiciones clear-marker {rendicion_id} {portal}"
    return f"abre la Terminal en la carpeta de la app y ejecuta «{command}»"


def _unless(name: str, earlier: EarlierRequest) -> str:
    """Only the portal knows whether that request was rejected; the guard asks it when sending."""
    return f", salvo que {name} muestre rechazada esa solicitud" if earlier.request_id else ""


def _known_rejected(repo: Repository, portal: str, earlier: EarlierRequest) -> bool:
    """Whether the app itself recorded that this request, the latest or not, was rejected."""
    current, rejected = None, False
    for event in repo.events(earlier.rendicion_id):
        if event.kind == f"{portal}_enviada":
            current = event.detail.get("request_id")
            rejected = rejected and current != earlier.request_id
        elif event.kind == f"{portal}_resultado" and current == earlier.request_id:
            rejected = event.detail.get("outcome") == "rejected"
    return rejected
