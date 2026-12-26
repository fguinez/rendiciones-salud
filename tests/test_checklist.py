"""The checklist before sending, held against the portal clients' own code."""

from __future__ import annotations

import itertools
import os
from collections.abc import Callable, Sequence
from dataclasses import fields, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfWriter
from pytest_mock import MockerFixture

from conftest import fixture_text
from rendiciones.automation.base import PortalError, PortalState, StatusResult
from rendiciones.automation.browser.chubb import ChubbBrowserClient
from rendiciones.automation.browser.colmena import ColmenaBrowserClient
from rendiciones.automation.browser.mappings import COLMENA_PRESTACIONES, ChubbCard
from rendiciones.automation.browser.session import BrowserSession
from rendiciones.checklist import DOCUMENTS, HISTORY, Item, Level, Target, checklist
from rendiciones.domain import (
    DocRole,
    DocType,
    DocumentView,
    Extraction,
    RendicionView,
    Status,
    TipoPrestacion,
)
from rendiciones.locking import AutomationLock
from rendiciones.pipeline import Outcome, Portal, record_result, record_submission
from rendiciones.services import RendicionService
from test_compared_expenses import COMPARABLE, COPY, NEVER, confirm
from test_resubmission import (
    REUSES,
    Reuse,
    back_to_borrador,
    reupload_document,
    sent_rendicion,  # noqa: F401
    split,
)
from test_shared_orders import Upload, home, order, send, share, upload  # noqa: F401

# ruff: noqa: F811

pytestmark = pytest.mark.usefixtures("order_ocr")

TODAY = date(2026, 12, 1)
PORTALS = ["colmena", "chubb"]
MB = 1_000_000
STATES = (PortalState.PENDING, PortalState.APPROVED, PortalState.REJECTED)


# The cards of docs/portals.md when Isapre already reimbursed; * is obligatorio.
CHUBB_CARDS = ("*Bono o Bonificación", "Boleta o factura", "Derivación del médico", "Otros")
CHUBB_LENTES_CARDS = (
    "*Bono Isapre/Fonasa",
    "*Orden Médica",
    "*Detalle de cristales o marcos",
    "Boleta",
    "Otros",
)
NO_ORDER_FOR_LENTES = "Chubb pide una orden médica para lentes"


class FormReachedError(Exception):
    """Everything the client checks on its own passed: the rest is up to the portal."""


class ApprovedByColmena(RendicionView):
    """The same rendición once it got the comprobante that Chubb needs."""

    @property
    def receipts(self) -> list[DocumentView]:
        """Comprobantes added by the test."""
        return self.__dict__.setdefault("_receipts", [])

    @property
    def bonificacion_documents(self) -> tuple[DocumentView, ...]:
        """What Colmena would have brought."""
        return tuple(self.receipts)


def real_refusal(
    service: RendicionService, portal: str, rendicion: RendicionView, state: PortalState
) -> Exception | None:
    """Run the real client up to the portal's form, with a portal that answers ``state``."""
    if rendicion.missing_fields:  # it could not even be marked lista
        return PortalError(str(rendicion.missing_fields))
    session, data_dir = cast(BrowserSession, MagicMock()), service.settings.data_dir
    patch = pytest.MonkeyPatch()
    client: ColmenaBrowserClient | ChubbBrowserClient
    if portal == "colmena":
        client = ColmenaBrowserClient(session, service.repo, data_dir=data_dir)
        patch.setattr(client, "_open", MagicMock())
        patch.setattr(client, "fetch_requests", lambda *_: [])
        patch.setattr(client, "_request_status", lambda *_: StatusResult(state))
        patch.setattr(client, "_confirm_bank_account", MagicMock(side_effect=FormReachedError))
    else:
        client = ChubbBrowserClient(session, service.repo, data_dir=data_dir, today=lambda: TODAY)
        lentes = rendicion.tipo_prestacion == TipoPrestacion.LENTES
        titles = CHUBB_LENTES_CARDS if lentes else CHUBB_CARDS
        cards = [
            (ChubbCard(title.strip("*"), required=title.startswith("*")), MagicMock())
            for title in titles
        ]
        patch.setattr(client, "_check_status", lambda _: StatusResult(state))
        patch.setattr(client, "_read_cards", lambda _: cards)
        patch.setattr(client, "_ready_to_send", MagicMock(side_effect=FormReachedError))
        for step in ("_home", "_ensure_private", "_select_beneficiary", "_select_benefit"):
            patch.setattr(client, step, MagicMock())
        for step in ("_fill_date", "_set_previously_reimbursed"):
            patch.setattr(client, step, MagicMock())
        values = {f.name: getattr(rendicion, f.name) for f in fields(rendicion)}
        rendicion = ApprovedByColmena(**values)
        rendicion.receipts.append(bono(data_dir))
    patch.setattr(client, "_save_failure_screenshot", MagicMock())
    try:
        client._submit(rendicion)
    except FormReachedError:
        return None
    except Exception as exc:
        return exc
    return None  # an earlier send was recovered


def disagreement(
    service: RendicionService, portal: str, rendicion: RendicionView, items: Sequence[Item]
) -> str | None:
    """How the list and the real client differ for ``portal``, or None if they agree."""
    mine = [i for i in items if i.portal in (portal, None)]
    missing = [i for i in mine if i.level == Level.FALTA]
    always = any(not i.unless_rejected for i in missing)
    # The form decides this one, so it is only to check, but the documented form refuses it.
    always |= any(NO_ORDER_FOR_LENTES in i.text for i in mine)
    unless_rejected = any(i.unless_rejected for i in mine)
    never_sent = not service.repo.known_request_ids(portal) and rendicion.id == 99
    for state in STATES[:1] if never_sent else STATES:
        refusal = real_refusal(service, portal, rendicion, state)
        said = always or (unless_rejected and state != PortalState.REJECTED)
        if (refusal is not None) != said:
            return f"{portal}/{state}: {refusal!r} but {[i.text for i in mine]}"
    return None


def listed(
    service: RendicionService, rendicion: RendicionView, *, chubb: bool = True, files: bool = True
) -> list[Item]:
    """The checklist on the fixed date of these tests."""
    tmp_dir = service.settings.tmp_dir
    return checklist(service.repo, rendicion, tmp_dir, TODAY, chubb=chubb, files=files)


def pdf(path: Path, size: int = 0, password: str | None = None) -> Path:
    """A blank one-page PDF, padded to ``size`` bytes."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    if password:
        writer.encrypt(password, algorithm="RC4-128")
    writer.write(path)
    if size:
        os.truncate(path, size)
    return path


def view(path: Path, doc_id: int, doc_type: DocType, **extraction: object) -> DocumentView:
    """An invented document whose file is ``path``."""
    mimes = {".pdf": "application/pdf", ".heic": "image/heic", ".jpg": "image/jpeg"}
    return DocumentView(
        id=doc_id,
        rendicion_id=99,
        sha256=f"{doc_id:064d}",
        original_name=path.name,
        folder="",
        path=path,
        mime=mimes[path.suffix],
        size=path.stat().st_size if path.is_file() else 0,
        role=DocRole.SOPORTE,
        extraction=replace(Extraction(doc_type, patient_rut="11111111-1"), **extraction),
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
    )


def bono(data_dir: Path) -> DocumentView:
    """Colmena's comprobante, which Chubb needs and Colmena brings."""
    path = pdf(data_dir / "bono.pdf")
    doc = view(path, 900, DocType.COMPROBANTE_BONIFICACION)
    return replace(doc, role=DocRole.BONIFICACION_COLMENA)


@pytest.fixture
def base(service: RendicionService) -> RendicionView:
    """A complete rendición without documents, which no request knows."""
    rid = service.repo.create_rendicion(confidence=1, reason="prueba")
    return replace(
        service.repo.get_rendicion(rid),
        id=99,
        tipo_prestacion=TipoPrestacion.CONSULTA_MEDICA,
        fecha_atencion=TODAY - timedelta(days=5),
        monto=28_000,
    )


# ------------------------------------------------------- the list and the real rules


@pytest.mark.parametrize("tipo", [*TipoPrestacion, None])
def test_list_and_client_agree_on_every_mix_of_documents(
    service: RendicionService, base: RendicionView, tmp_path: Path, tipo: TipoPrestacion | None
) -> None:
    """For each tipo and up to three documents of any type, both refuse or both accept."""
    file = pdf(tmp_path / "a.pdf")
    kinds = [t for t in DocType if t not in (DocType.BOLETA_HONORARIOS, DocType.DOCUMENTO_CHUBB)]
    mixes = [mix for n in range(4) for mix in itertools.combinations_with_replacement(kinds, n)]

    found = []
    for mix in mixes[:: 1 if tipo == TipoPrestacion.EXAMENES_LABORATORIO else 3]:
        docs = tuple(view(file, i, kind) for i, kind in enumerate(mix, 1))
        rendicion = replace(base, tipo_prestacion=tipo, documents=docs)
        items = listed(service, rendicion)
        found.append(disagreement(service, "colmena", rendicion, items))
        # Nothing reaches Chubb's obligatory cards for lentes unless Colmena took it first.
        stuck = any(i.level == Level.FALTA and i.portal == "colmena" for i in items)
        if tipo != TipoPrestacion.LENTES or not stuck:
            found.append(disagreement(service, "chubb", rendicion, items))

    assert [d for d in found if d] == []


FILES: dict[str, Callable[[Path], Path]] = {
    "good": lambda d: pdf(d / "bueno.pdf"),
    "2MB": lambda d: pdf(d / "medio.pdf", 2 * MB),
    "6MB": lambda d: pdf(d / "grande.pdf", 6 * MB),
    "11MB": lambda d: pdf(d / "enorme.pdf", 11 * MB),
    "locked": lambda d: pdf(d / "clave.pdf", password="demo"),
    "tiny": lambda d: _write(d / "vacio.pdf", b"%PDF"),
    "gone": lambda d: d / "perdido.pdf",
    "broken-heic": lambda d: _write(d / "roto.heic", b"no es una imagen" * 10),
    "broken-jpeg": lambda d: _write(d / "roto.jpg", b"no es una imagen" * 10),
    "photo": lambda d: _photo(d / "foto.jpg"),
}


def _write(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    return path


def _photo(path: Path) -> Path:
    """A photo over 5 MB that fits once recompressed."""
    Image.effect_noise((2500, 2500), 90).convert("RGB").save(path, "JPEG", quality=97)
    return path


@pytest.mark.parametrize("first", FILES)
def test_list_and_client_agree_on_every_mix_of_files(
    service: RendicionService, base: RendicionView, tmp_path: Path, first: str
) -> None:
    """Heavy, damaged, locked and missing files, alone and together, of types sent or not."""
    kinds = [DocType.BOLETA_ELECTRONICA, DocType.OTRO, DocType.COMPROBANTE_BONIFICACION]
    paths = {name: make(tmp_path) for name, make in FILES.items()}

    found = []
    for second, kind in itertools.product([None, *FILES], kinds):
        docs = [view(paths[first], 1, kind), view(paths["good"], 4, DocType.ORDEN_MEDICA)]
        if second:
            docs += [view(paths[second], 2, DocType.FACTURA), view(paths["2MB"], 3, DocType.OTRO)]
        rendicion = replace(
            base, tipo_prestacion=TipoPrestacion.EXAMENES_LABORATORIO, documents=tuple(docs)
        )
        items = listed(service, rendicion)
        found += [disagreement(service, portal, rendicion, items) for portal in PORTALS]

    assert [d for d in found if d] == []


@pytest.mark.parametrize("monto", [None, 0, 28_000])
@pytest.mark.parametrize("days", [None, -1, 0, 59, 60, 61, 400])
def test_list_and_client_agree_on_the_fields(
    service: RendicionService,
    base: RendicionView,
    tmp_path: Path,
    monto: int | None,
    days: int | None,
) -> None:
    """Missing or out-of-window values are refused by both, and nothing else is."""
    boleta = view(pdf(tmp_path / "a.pdf"), 1, DocType.BOLETA_ELECTRONICA)
    fecha = None if days is None else TODAY - timedelta(days=days)
    rendicion = replace(base, monto=monto, fecha_atencion=fecha, documents=(boleta,))

    items = listed(service, rendicion)

    assert [disagreement(service, portal, rendicion, items) for portal in PORTALS] == [None, None]


def complete(service: RendicionService, upload: Upload, rendicion_id: int) -> None:
    """Leave nothing pending in a rendición but its earlier requests."""
    service.edit(
        rendicion_id,
        tipo_prestacion=TipoPrestacion.CONSULTA_MEDICA,
        fecha_atencion=TODAY - timedelta(days=5),
        monto=28_000,
    )
    boleta = fixture_text("boleta_laboratorio").replace("000981", "000955")
    service.move_document(upload(boleta).id, rendicion_id)


@pytest.mark.parametrize("compared", [False, True])
@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("name", [*COMPARABLE, *NEVER])
def test_list_and_guard_agree_on_shared_orders(
    service: RendicionService,
    order: DocumentView,
    upload: Upload,
    portal: str,
    name: str,
    compared: bool,
) -> None:
    """Every way of sharing an orden médica with a sent request, compared or not."""
    target = {**COMPARABLE, **NEVER}[name](service, order, upload, portal)
    complete(service, upload, target)
    if compared and name != "sender-deleted":
        confirm(service, portal, home(order), target)
    rendicion = service.repo.get_rendicion(target)

    items = listed(service, rendicion)

    if name == "interrupted" and portal == "chubb" and not compared:
        assert real_refusal(service, portal, rendicion, PortalState.REJECTED)
        assert any("compararlas para Chubb" in i.text for i in items)
    else:
        assert disagreement(service, portal, rendicion, items) is None


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("reuse", [None, *REUSES])
def test_list_and_guard_agree_on_reused_documents(
    service: RendicionService,
    sent_rendicion: int,
    upload: Upload,
    portal: str,
    reuse: Reuse | None,
) -> None:
    """The request of these documents blocks until the portal shows it as rejected."""
    target = reuse(service, sent_rendicion) if reuse else sent_rendicion
    complete(service, upload, target)
    rendicion = service.repo.get_rendicion(target)

    items = listed(service, rendicion)

    assert disagreement(service, portal, rendicion, items) is None
    assert any(f"{portal.upper()}-00001" in i.text for i in items if i.level == Level.FALTA)


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("reuse", [None, *REUSES])
def test_list_and_guard_agree_on_interrupted_sends(
    service: RendicionService,
    lista_rendicion: int,
    upload: Upload,
    portal: str,
    reuse: Reuse | None,
) -> None:
    """A send without a N° blocks its rendición and its documents whatever the portal says."""
    digests = [d.sha256 for d in service.repo.get_rendicion(lista_rendicion).documents]
    service.repo.set_marker(lista_rendicion, portal, "final_click", sha256s=digests)
    target = reuse(service, lista_rendicion) if reuse else lista_rendicion
    complete(service, upload, target)
    rendicion = service.repo.get_rendicion(target)

    items = listed(service, rendicion)

    assert disagreement(service, portal, rendicion, items) is None
    assert any(f"clear-marker {lista_rendicion} {portal}" in i.text for i in items)


@pytest.mark.parametrize("compared", [False, True])
@pytest.mark.parametrize("portal", PORTALS)
def test_list_and_guard_agree_on_an_order_shared_after_the_send(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str, compared: bool
) -> None:
    """A request that went without the order also waits for the comparison."""
    sender, target = home(upload(COPY)), home(order)
    digests = [d.sha256 for d in service.repo.get_rendicion(sender).documents]
    service.repo.set_marker(sender, portal, "final_click", sha256s=digests)
    service.repo.set_marker(sender, portal, "done", "COLMENA-00009")
    share(service, order, sender)
    complete(service, upload, target)
    if compared:
        confirm(service, portal, sender, target)
    rendicion = service.repo.get_rendicion(target)

    items = listed(service, rendicion)

    assert disagreement(service, portal, rendicion, items) is None
    assert any(i.unless_rejected for i in items) is not compared


# ----------------------------------------------------------------- what each line says


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("reuse", [None, *REUSES])
def test_send_in_progress_is_not_called_interrupted(
    service: RendicionService,
    lista_rendicion: int,
    upload: Upload,
    portal: str,
    reuse: Reuse | None,
) -> None:
    """While a pass runs, nobody is told to drop the marker that guards its send."""
    digests = [d.sha256 for d in service.repo.get_rendicion(lista_rendicion).documents]
    service.repo.set_marker(lista_rendicion, portal, "final_click", sha256s=digests)
    target = reuse(service, lista_rendicion) if reuse else lista_rendicion
    complete(service, upload, target)

    with AutomationLock.for_data_dir(service.settings.data_dir).hold("prueba"):
        during = service.checklist(target)
    after = service.checklist(target)

    assert not any("clear-marker" in i.text for i in during)
    [line] = [i for i in during if "Espera a que termine" in i.text]
    assert (line.level, line.portal) == (Level.FALTA, portal)
    assert any(f"clear-marker {lista_rendicion} {portal}" in i.text for i in after)


@pytest.mark.parametrize(
    ("portal", "text"),
    [("colmena", "la próxima pasada registrará"), ("chubb", "cuando Colmena la apruebe")],
)
def test_number_already_obtained_says_when_it_is_recorded(
    service: RendicionService, lista_rendicion: int, portal: str, text: str
) -> None:
    """Chubb's turn only comes once Colmena approves."""
    service.repo.set_marker(lista_rendicion, portal, "done", "PRUEBA-1")

    [line] = [i for i in service.checklist(lista_rendicion) if "PRUEBA-1" in i.text]

    assert text in line.text


@pytest.mark.parametrize("reuse", [None, split, reupload_document])
def test_every_recorded_rejection_is_only_a_check(
    service: RendicionService, lista_rendicion: int, upload: Upload, reuse: Reuse | None
) -> None:
    """An older rejected request is no more of a blocker than the latest one."""
    service.set_status(lista_rendicion, Status.BORRADOR)
    for request_id in ("COLMENA-00001", "COLMENA-00002"):
        service.set_status(lista_rendicion, Status.LISTA)
        record_submission(service, lista_rendicion, Portal.COLMENA, request_id)
        record_result(service, lista_rendicion, Portal.COLMENA, Outcome.REJECTED)
        service.set_status(lista_rendicion, Status.BORRADOR)
    target = reuse(service, lista_rendicion) if reuse else lista_rendicion
    complete(service, upload, target)

    items = service.checklist(target)

    lines = [i for i in items if "COLMENA-0000" in i.text]
    assert len(lines) == 2
    assert {i.level for i in lines} == {Level.REVISA}


def test_rejected_request_registered_again_blocks(
    service: RendicionService, lista_rendicion: int
) -> None:
    """Its old rejection says nothing about what the portal answers now."""
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
    record_result(service, lista_rendicion, Portal.COLMENA, Outcome.REJECTED)
    service.set_status(lista_rendicion, Status.BORRADOR)
    service.set_status(lista_rendicion, Status.LISTA)
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
    back_to_borrador(service, lista_rendicion)

    [line] = [i for i in service.checklist(lista_rendicion) if "COLMENA-00001" in i.text]

    assert line.level == Level.FALTA


def test_rejected_request_is_only_a_check(
    service: RendicionService, lista_rendicion: int, upload: Upload
) -> None:
    """After a recorded rejection the list does not say that it will be refused."""
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
    record_result(service, lista_rendicion, Portal.COLMENA, Outcome.REJECTED)
    service.set_status(lista_rendicion, Status.BORRADOR)
    complete(service, upload, lista_rendicion)
    rendicion = service.repo.get_rendicion(lista_rendicion)

    items = listed(service, rendicion)

    [line] = [i for i in items if "COLMENA-00001" in i.text]
    assert (line.level, line.target) == (Level.REVISA, HISTORY)
    assert disagreement(service, "colmena", rendicion, items) is None


def test_every_missing_block_is_listed(service: RendicionService, base: RendicionView) -> None:
    """The client stops at the first missing document; the list names them all."""
    rendicion = replace(base, tipo_prestacion=TipoPrestacion.EXAMENES_LABORATORIO)

    items = [i for i in listed(service, rendicion) if i.level == Level.FALTA]

    assert len(items) == 3
    assert {i.target for i in items} == {DOCUMENTS}


def test_empty_rendicion_without_tipo_asks_for_documents(
    service: RendicionService, base: RendicionView
) -> None:
    """The boleta is obligatory for every tipo that Colmena takes, so it is asked for at once."""
    kinds = [None, *(t for t, p in COLMENA_PRESTACIONES.items() if p)]

    lines = [listed(service, replace(base, tipo_prestacion=tipo)) for tipo in kinds]

    assert all(
        any(
            i.level == Level.FALTA and "boleta" in i.text.lower()
            for i in found
            if i.target == DOCUMENTS
        )
        for found in lines
    )


def test_old_date_is_only_for_chubb_and_may_be_right(
    service: RendicionService, base: RendicionView, tmp_path: Path
) -> None:
    """Colmena still takes it, and nobody is invited to change a true date."""
    boleta = view(pdf(tmp_path / "a.pdf"), 1, DocType.BOLETA_ELECTRONICA)
    old = replace(base, fecha_atencion=TODAY - timedelta(days=90), documents=(boleta,))

    [line] = listed(service, old)

    assert (line.level, line.portal) == (Level.FALTA, "chubb")
    assert "solo si no coincide con la boleta" in line.text


def test_quick_answer_is_the_full_one_without_the_files(
    service: RendicionService, base: RendicionView, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Without opening a document it gives every other line, in the same words."""
    docs = tuple(
        view(FILES[name](tmp_path), i, DocType.BOLETA_ELECTRONICA)
        for i, name in enumerate(("6MB", "locked", "broken-heic"), 1)
    )
    lab = replace(base, tipo_prestacion=TipoPrestacion.EXAMENES_LABORATORIO, documents=docs)
    full = listed(service, lab)
    opened = [mocker.patch(f"rendiciones.checklist.{f}") for f in ("_prepare", "_opens")]

    quick = listed(service, lab, files=False)

    assert quick == [i for i in full if not i.from_file] != full
    assert not any(mock.called for mock in opened)


@pytest.mark.parametrize(
    ("name", "text", "level"),
    [
        ("6MB", "pesa más de 5 MB, el máximo de Colmena", Level.FALTA),
        ("11MB", "pesa más de 10 MB, el máximo de Chubb", Level.FALTA),
        ("gone", "no está en el disco", Level.FALTA),
        ("broken-heic", "no se puede preparar para Colmena", Level.FALTA),
        ("locked", "puede estar dañado o tener clave", Level.REVISA),
        ("broken-jpeg", "puede estar dañado o tener clave", Level.REVISA),
    ],
)
def test_file_problems_name_the_file(
    service: RendicionService,
    base: RendicionView,
    tmp_path: Path,
    name: str,
    text: str,
    level: Level,
) -> None:
    """Each problem says which file it is and leads to it."""
    path = FILES[name](tmp_path)
    rendicion = replace(base, documents=(view(path, 7, DocType.BOLETA_ELECTRONICA),))

    [line] = [i for i in listed(service, rendicion) if text in i.text]

    assert path.name in line.text
    assert (line.level, line.target) == (level, Target("document", document_id=7))


def test_unreadable_file_is_listed_once_and_never_hidden(
    service: RendicionService, base: RendicionView, tmp_path: Path
) -> None:
    """The heaviest file may also be locked, and a damaged one needs a single line."""
    locked = pdf(tmp_path / "clave.pdf", password="demo")
    locked.write_bytes(locked.read_bytes().ljust(4 * MB, b"\0"))
    docs = (
        view(locked, 1, DocType.BOLETA_ELECTRONICA),
        view(pdf(tmp_path / "otro.pdf", 2 * MB), 2, DocType.BOLETA_ELECTRONICA),
        view(FILES["broken-heic"](tmp_path), 3, DocType.COMPROBANTE_BONIFICACION),
    )
    lab = replace(base, tipo_prestacion=TipoPrestacion.EXAMENES_LABORATORIO, documents=docs)

    texts = [i.text for i in listed(service, lab)]

    assert sum("suman" in t for t in texts) == 1
    assert sum("«clave.pdf» no se pudo leer" in t for t in texts) == 1
    assert sum("«roto.heic»" in t for t in texts) == 1


@pytest.mark.parametrize(("days", "warned"), [(49, False), (50, True), (60, True), (61, False)])
def test_closing_window_of_chubb_is_to_check(
    service: RendicionService, base: RendicionView, days: int, warned: bool
) -> None:
    """Colmena has to approve first, so the last days are pointed out."""
    items = listed(service, replace(base, fecha_atencion=TODAY - timedelta(days=days)))

    lines = [i for i in items if "Solo se puede enviar a Chubb hasta el" in i.text]

    assert [i.level for i in lines] == [Level.REVISA] * warned


def test_heavy_total_without_a_heavy_file(
    service: RendicionService, base: RendicionView, tmp_path: Path
) -> None:
    """Files that fit one by one but not together lead to the heaviest."""
    sizes = {1: 2, 2: 3, 3: 1}
    docs = tuple(
        view(pdf(tmp_path / f"{i}.pdf", mb * MB), i, DocType.BOLETA_ELECTRONICA)
        for i, mb in sizes.items()
    )
    lab = replace(base, tipo_prestacion=TipoPrestacion.EXAMENES_LABORATORIO, documents=docs)

    [line] = [i for i in listed(service, lab) if "suman 6.0 MB" in i.text]

    assert (line.portal, line.target.document_id) == ("colmena", 2)


@pytest.mark.parametrize(
    ("ruts", "text"),
    [
        ([None], "Ningún documento tiene el RUT del paciente"),
        (["11111111-1", "22333444-K"], "RUT de pacientes distintos"),
        (["11111111-1", None], None),
    ],
)
def test_doubtful_patient(
    service: RendicionService,
    base: RendicionView,
    tmp_path: Path,
    ruts: list[str | None],
    text: str | None,
) -> None:
    """Chubb's beneficiary depends on who it insures, so it is never said to be refused."""
    file = pdf(tmp_path / "a.pdf")
    docs = [view(file, i, DocType.BOLETA_ELECTRONICA, patient_rut=r) for i, r in enumerate(ruts)]

    items = listed(service, replace(base, documents=tuple(docs)))

    lines = [i for i in items if i.target.field == "patient_rut"]
    assert [i.level for i in lines] == ([Level.REVISA] if text else [])
    assert all(text and text in i.text for i in lines)


def test_guesses_and_leftovers_are_to_check(
    service: RendicionService, base: RendicionView, tmp_path: Path
) -> None:
    """A guessed prestación, an extra receta and a boleta used as detalle are pointed out."""
    file = pdf(tmp_path / "a.pdf")
    kinds = [DocType.FACTURA, DocType.FACTURA, DocType.ORDEN_MEDICA, DocType.RECETA]
    docs = tuple(view(file, i, kind) for i, kind in enumerate(kinds, 1))
    rendicion = replace(base, tipo_prestacion=TipoPrestacion.PROCEDIMIENTO, documents=docs)

    items = listed(service, rendicion)

    assert {i.level for i in items} == {Level.REVISA}
    assert [i.target.document_id for i in items] == [None, 2, 4]


def test_chubb_is_left_out_when_the_workflow_does_not_use_it(
    service: RendicionService, base: RendicionView, tmp_path: Path
) -> None:
    """Without Chubb nothing is said about its rules."""
    boleta = view(pdf(tmp_path / "a.pdf"), 1, DocType.BOLETA_ELECTRONICA, patient_rut=None)
    old = replace(base, fecha_atencion=TODAY - timedelta(days=90), documents=(boleta,))

    assert listed(service, old, chubb=False) == []
    assert {i.portal for i in listed(service, old)} == {"chubb"}


# ----------------------------------------------------------------------------- API


def test_api_reports_without_changing_anything(client: TestClient, pdf_of: Callable) -> None:
    """The endpoint lists what is missing and leaves the rendición as it was."""
    client.post("/api/uploads", files=[("files", ("orden.pdf", pdf_of("orden_medica")))])
    before = client.get("/api/rendiciones/1").json()

    items = client.get("/api/rendiciones/1/checklist").json()

    [line] = [i for i in items if i["text"] == "Falta el monto."]
    assert line["level"] == "falta"
    assert line["target"] == {
        "kind": "field",
        "field": "monto",
        "document_id": None,
        "rendicion_id": None,
    }
    assert client.get("/api/rendiciones/1").json() == before
    assert client.get("/api/rendiciones/77/checklist").status_code == 404


def test_shared_order_leads_to_the_comparison(
    service: RendicionService, order: DocumentView, upload: Upload
) -> None:
    """The line of a pending comparison names the rendición to compare with."""
    target = COMPARABLE["another"](service, order, upload, "colmena")

    [line] = [i for i in service.checklist(target) if i.target.kind == "compare"]

    assert (line.level, line.target.rendicion_id) == (Level.FALTA, home(order))


def test_sent_rendicion_has_no_checklist(service: RendicionService, lista_rendicion: int) -> None:
    """Once sent there is nothing left to prepare."""
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")

    assert service.checklist(lista_rendicion) == []
