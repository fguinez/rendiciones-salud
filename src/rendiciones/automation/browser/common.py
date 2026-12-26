"""Pieces shared by the Colmena and Chubb browser clients."""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from playwright.sync_api import Page

from rendiciones.automation.base import (
    PortalError,
    PortalState,
    StatusResult,
    UncomparedExpenseError,
)
from rendiciones.config import FILE_MODE, ensure_private_dir
from rendiciones.db import EarlierRequest, SubmissionMarker
from rendiciones.domain import RendicionView

logger = logging.getLogger(__name__)

MARKER_FINAL_CLICK = "final_click"
MARKER_DONE = "done"


class SubmissionLedger(Protocol):
    """Idempotency store (implemented by ``rendiciones.db.Repository``)."""

    def get_marker(self, rendicion_id: int, portal: str) -> SubmissionMarker | None: ...

    def set_marker(
        self,
        rendicion_id: int,
        portal: str,
        state: str,
        request_id: str | None = None,
        *,
        sha256s: Sequence[str] = (),
    ) -> None: ...

    def known_request_ids(self, portal: str) -> set[str]: ...

    def earlier_requests(self, portal: str, rendicion: RendicionView) -> list[EarlierRequest]: ...


def resend_hint(rendicion_id: int) -> str:
    """How to send a rendición again on purpose after a duplicate guard moved it to error."""
    return (
        "devuélvela a su estado anterior y ejecuta `rendiciones run-pipeline "
        f"--clients playwright --allow-duplicate {rendicion_id}`"
    )


def unrejected_request_error(portal: str, request_id: str, rendicion_id: int) -> PortalError:
    """Refusal to resend a rendición whose own request the portal does not show as rejected."""
    return PortalError(
        f"Esta rendición ya tiene la solicitud N° {request_id} en {portal} y el portal no la "
        "muestra como rechazada, así que no se envió de nuevo. Para seguir con esa solicitud, "
        "devuelve la rendición a su estado anterior y registra ese N° por la API; si de verdad "
        f"quieres enviarla otra vez, {resend_hint(rendicion_id)}."
    )


def shared_documents_error(portal: str, earlier: EarlierRequest, rendicion_id: int) -> PortalError:
    """Refusal to send documents that travelled in another rendición's unrejected request."""
    other = earlier.rendicion_id
    if not earlier.request_id:
        if earlier.rendicion_exists:
            first = " primero el N° de Colmena y, ya aprobada," if portal == "Chubb" else ""
            advice = (
                f"devuelve esos documentos a la rendición {other} (ambas en borrador), déjala "
                f"lista y registra ahí{first} su N°"
            )
        else:
            advice = "devuelve la rendición a su estado anterior y registra en ella su N°"
        return PortalError(
            f"Esta rendición tiene documentos de un envío a {portal} de la rendición {other} que "
            "quedó interrumpido, así que no se envió. Revisa el portal: si la solicitud existe, "
            f"{advice} por la API; si no, ejecuta `rendiciones clear-marker {other} "
            f"{portal.lower()}` y reintenta."
        )
    if earlier.rendicion_exists:
        gone = ""
        advice = (
            f"devuélvela a borrador y mueve esos documentos a la rendición {other} (también en "
            "borrador) o elimínalos"
        )
    else:
        gone = " (eliminada)"
        advice = "devuélvela a su estado anterior y registra ese N° por la API"
    return PortalError(
        f"Esta rendición tiene documentos ya enviados a {portal} en la solicitud N° "
        f"{earlier.request_id} de la rendición {other}{gone}, que el portal no muestra como "
        f"rechazada, así que no se envió. Si es el mismo cobro, {advice}; si de verdad quieres "
        f"enviarla, {resend_hint(rendicion_id)}."
    )


def shared_order_error(portal: str, earlier: EarlierRequest, rendicion_id: int) -> PortalError:
    """Refusal when only an orden médica is shared but the files that were sent are gone."""
    return PortalError(
        f"Esta rendición comparte una orden médica con {_request_of(earlier)} de la rendición "
        f"{earlier.rendicion_id} en {portal}, y los archivos de ese envío ya no están aquí para "
        f"compararlos, así que no se envió. Si los moviste, devuélvelos a esa "
        f"rendición. Revisa el portal{_clear_marker_hint(portal, earlier)}; "
        f"si es otro cobro, {resend_hint(rendicion_id)}."
    )


def uncompared_error(portal: str, earlier: EarlierRequest, rendicion_id: int) -> PortalError:
    """The request shares only an orden médica: a person has to compare the boletas."""
    others = " y ".join(f"#{other}" for other in earlier.to_compare)
    return UncomparedExpenseError(
        f"La rendición {rendicion_id} comparte una orden médica con {_request_of(earlier)} en "
        f"{portal}. Queda pendiente hasta que la compares con {others} en la app y confirmes que "
        f"son gastos distintos{_clear_marker_hint(portal, earlier)}."
    )


def _request_of(earlier: EarlierRequest) -> str:
    if earlier.request_id:
        return f"la solicitud N° {earlier.request_id}"
    return "un envío interrumpido, sin N°,"


def _clear_marker_hint(portal: str, earlier: EarlierRequest) -> str:
    if earlier.request_id:
        return ""
    command = f"`rendiciones clear-marker {earlier.rendicion_id} {portal.lower()}`"
    return f"; si ese envío no existe en el portal, ejecuta {command}"


class Blocks(StrEnum):
    """Why an earlier request that is not rejected keeps a rendición from being sent."""

    OWN_REQUEST = "own_request"
    FILES_MISSING = "files_missing"
    SHARED_DOCUMENTS = "shared_documents"
    UNCOMPARED = "uncompared"  # a person can still say that the expenses are different


def blocking_reason(earlier: EarlierRequest, rendicion_id: int) -> Blocks:
    """What the guard refuses ``earlier`` for; the checklist reports the same."""
    if earlier.request_id and earlier.rendicion_id == rendicion_id:
        return Blocks.OWN_REQUEST
    if earlier.files_missing:
        return Blocks.FILES_MISSING
    return Blocks.UNCOMPARED if earlier.to_compare else Blocks.SHARED_DOCUMENTS


def refuse_if_already_sent(
    ledger: SubmissionLedger,
    portal: str,
    rendicion: RendicionView,
    status_of: Callable[[str], StatusResult],
) -> None:
    """Raise unless the portal shows every earlier request with these documents as rejected."""
    name = portal.capitalize()
    uncompared: PortalError | None = None
    for earlier in ledger.earlier_requests(portal, rendicion):
        if earlier.request_id and status_of(earlier.request_id).state == PortalState.REJECTED:
            continue
        logger.warning(
            "rendicion %d: earlier %s request of rendicion %d not rejected",
            rendicion.id,
            portal,
            earlier.rendicion_id,
        )
        match blocking_reason(earlier, rendicion.id):
            case Blocks.OWN_REQUEST:
                raise unrejected_request_error(name, earlier.request_id, rendicion.id)
            case Blocks.FILES_MISSING:
                raise shared_order_error(name, earlier, rendicion.id)
            case Blocks.SHARED_DOCUMENTS:
                raise shared_documents_error(name, earlier, rendicion.id)
            case Blocks.UNCOMPARED:
                uncompared = uncompared or uncompared_error(name, earlier, rendicion.id)
    if uncompared is not None:
        raise uncompared


class Clock(Protocol):
    """Injectable 'now' for tests."""

    def __call__(self) -> datetime: ...


def take_screenshot(page: Page, directory: Path, name: str) -> Path:
    """Full-page screenshot saved with 0600 permissions; returns its path."""
    ensure_private_dir(directory)
    path = directory / f"{name}.png"
    data = page.screenshot(full_page=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    path.chmod(FILE_MODE)
    return path


@contextmanager
def private_tmpdir(parent: Path) -> Generator[Path]:
    """Temporary 0700 directory under ``parent`` for converted uploads."""
    ensure_private_dir(parent)
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        path = Path(tmp)
        path.chmod(0o700)
        yield path


def stamp(now: datetime) -> str:
    """Filesystem-safe timestamp."""
    return now.strftime("%Y%m%dT%H%M%S")
