"""One orden médica used by several rendiciones, without any boleta being claimed twice."""

from __future__ import annotations

import io
import re
import shutil
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageFilter
from pypdfium2 import PdfDocument
from pytest_mock import MockerFixture
from reportlab.pdfgen import canvas

from conftest import fixture_text, render_pdf
from rendiciones.config import Settings
from rendiciones.db import EarlierRequest, NotFoundError, Repository
from rendiciones.domain import (
    DocRole,
    DocType,
    DocumentEdit,
    DocumentView,
    SharedDocumentError,
    Status,
)
from rendiciones.pipeline import Portal, record_submission
from rendiciones.recognition.order_check import order_file_problem
from rendiciones.services import NotEditableError, RendicionService
from rendiciones.storage import UploadError

pytestmark = pytest.mark.usefixtures("order_ocr")

PORTALS = ["colmena", "chubb"]
PDF = "application/pdf"
ORDER_TEXT = fixture_text("orden_medica")
BOLETA_TEXT = fixture_text("boleta_laboratorio")
OTHER_BOLETA = (
    BOLETA_TEXT.replace("000981", "000982")
    .replace("03/10/2026", "10/10/2026")
    .replace("8.500", "24.500")
    .replace("24.000", "40.000")
)

Upload = Callable[[str], DocumentView]


@pytest.fixture
def upload(service: RendicionService) -> Upload:
    """Store a one-page PDF with this text in a rendición of its own."""

    def _upload(text: str) -> DocumentView:
        result = service.ingest(io.BytesIO(render_pdf(text)), "archivo.pdf", None, "b9")
        assert result.document_id is not None
        service.move_document(result.document_id, None)
        return service.repo.get_document(result.document_id)

    return _upload


def home(doc: DocumentView) -> int:
    """The rendición that holds ``doc``."""
    assert doc.rendicion_id is not None
    return doc.rendicion_id


@pytest.fixture
def order(service: RendicionService, lista_rendicion: int) -> DocumentView:
    """The orden médica of ``lista_rendicion``, next to its boleta."""
    return service.repo.get_rendicion(lista_rendicion).documents[1]


@pytest.fixture
def other(upload: Upload) -> int:
    """A rendición with a boleta of another folio, fecha and monto."""
    return home(upload(OTHER_BOLETA))


def share(service: RendicionService, order: DocumentView, *targets: int) -> DocumentView:
    """Share after confirming this very file."""
    return service.share_order(order.id, list(targets), order.sha256)


def send(service: RendicionService, portal: str, rendicion_id: int) -> str:
    """Tie the files of a rendición to a request, as the final click does."""
    request_id = f"{portal.upper()}-0000{rendicion_id}"
    digests = [d.sha256 for d in service.repo.get_rendicion(rendicion_id).documents]
    service.repo.set_marker(rendicion_id, portal, "final_click", sha256s=digests)
    service.repo.set_marker(rendicion_id, portal, "done", request_id)
    return request_id


def files_of(service: RendicionService, rendicion_id: int) -> list[int]:
    """Ids of the documents a rendición would send."""
    return [d.id for d in service.repo.get_rendicion(rendicion_id).documents]


def test_shared_order_is_a_document_of_every_rendicion(
    service: RendicionService, order: DocumentView, other: int, upload: Upload
) -> None:
    """Each rendición lists the order among its files, and the order lists them all."""
    third = home(upload(OTHER_BOLETA.replace("000982", "000983")))

    shared = share(service, order, other, third)

    assert shared.used_in == (home(order), other, third)
    assert all(order.id in files_of(service, rid) for rid in shared.used_in)
    assert files_of(service, other)[-1] == order.id
    listed = {r.id: [d.id for d in r.documents] for r in service.repo.list_rendiciones()}
    assert listed == {rid: files_of(service, rid) for rid in shared.used_in}


def test_order_of_a_sent_rendicion_can_be_shared(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """The usual case: the first boleta is already sent when the next one arrives."""
    record_submission(service, home(order), Portal.COLMENA, "COLMENA-00001")

    share(service, order, other)

    assert order.id in files_of(service, other)


def test_order_is_not_added_to_a_sent_rendicion(
    service: RendicionService, order: DocumentView, other: int, upload: Upload
) -> None:
    """A rendición that left borrador/lista gains no files, and then nobody gets the order."""
    service.edit(other, monto=40000, fecha_atencion=date(2026, 10, 10))
    service.set_status(other, Status.LISTA)
    record_submission(service, other, Portal.COLMENA, "COLMENA-00001")
    third = home(upload(OTHER_BOLETA.replace("000982", "000983")))

    with pytest.raises(NotEditableError):
        share(service, order, third, other)

    assert not service.repo.get_document(order.id).is_shared


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        ({"doc_type": DocType.BOLETA_ELECTRONICA}, "no está marcado como orden médica"),
        ({"monto": 40000}, "tiene un monto"),
        ({"folio": "123"}, "folio"),
    ],
)
def test_order_whose_fields_look_like_a_boleta_is_refused(
    service: RendicionService,
    order: DocumentView,
    other: int,
    edit: dict[str, object],
    reason: str,
) -> None:
    """The type, monto and folio on record must all be those of an orden médica."""
    service.repo.update_document_fields(order.id, DocumentEdit.build(**edit))

    with pytest.raises(SharedDocumentError, match=reason):
        share(service, order, other)


def test_boleta_relabelled_as_order_is_refused(
    service: RendicionService, lista_rendicion: int, other: int
) -> None:
    """Editing the type and clearing monto and folio does not turn a boleta into an order."""
    boleta = service.repo.get_rendicion(lista_rendicion).documents[0]
    edit = DocumentEdit.build(doc_type=DocType.ORDEN_MEDICA, monto=None, folio=None)
    service.edit_document(boleta.id, edit)

    with pytest.raises(SharedDocumentError, match="menciona montos o un pago"):
        share(service, service.repo.get_document(boleta.id), other)

    assert files_of(service, other) != [boleta.id]


def test_confirmation_is_for_one_file(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """Confirming another file does not share this one."""
    with pytest.raises(SharedDocumentError, match="archivo confirmado"):
        service.share_order(order.id, [other], "0" * 64)

    assert not service.repo.get_document(order.id).is_shared


@pytest.mark.parametrize("target", ["home", "again", "missing"])
def test_sharing_needs_another_existing_rendicion(
    service: RendicionService, order: DocumentView, other: int, target: str
) -> None:
    """Its own rendición, one that already has it and one that does not exist are refused."""
    share(service, order, other)
    rendicion_id = {"home": home(order), "again": other, "missing": 999}[target]

    with pytest.raises((SharedDocumentError, NotFoundError)):
        share(service, order, rendicion_id)

    assert service.repo.get_document(order.id).used_in == (home(order), other)


Draw = Callable[[canvas.Canvas], object]


def _pages_pdf(path: Path, pages: list[str], draw: Draw | None = None) -> Path:
    pdf = canvas.Canvas(str(path), invariant=True)
    for text in pages:
        for index, line in enumerate(text.splitlines()):
            pdf.drawString(40, 800 - 16 * index, line)
        if draw:
            draw(pdf)
        pdf.showPage()
    pdf.save()
    return path


@pytest.mark.parametrize(
    ("pages", "reason"),
    [
        ([ORDER_TEXT, BOLETA_TEXT], "menciona montos"),
        ([ORDER_TEXT] * 6, "no se pudo leer completo"),
        ([fixture_text("informe_examen")], "menciona montos|no se reconoce"),
        ([ORDER_TEXT + "Folio: A-981"], "N° de folio"),
        ([ORDER_TEXT, ORDER_TEXT], None),
    ],
    ids=["boleta", "long", "informe", "folio", "order"],
)
def test_order_file_is_read_whole(
    tmp_path: Path, mocker: MockerFixture, pages: list[str], reason: str | None
) -> None:
    """Every page must be of an order, without a folio or any trace of a payment."""
    mocker.patch("rendiciones.recognition.text.ocr_image", side_effect=lambda _: "." * 40)

    problem = order_file_problem(_pages_pdf(tmp_path / "orden.pdf", pages), PDF)

    assert problem is None if reason is None else re.search(reason, problem or "")


@pytest.mark.parametrize(
    "line",
    [
        "Copago pendiente",
        "Total 28000",
        "Consulta 28.000",
        "Consulta 28.000.-",
        "Consulta 28.000,00",
        "Consulta 28,000",
        "Consulta 28 000",
        "Consulta 28'000",
        "Consulta 28000",
        "BOLETAELECTRONICA 981",
        "B O L E T A",
        "BOLE\nTA",
        "B0LETA",
        "TOTALAPAGAR",
        "Ticket 981",
        "Cancelado en efectivo",
        "Total a cancelar 990",
        "Consulta 35500 recibi conforme",
        "Atencion 24990 efectivo",
        "Costo 35500",
        "Cobro 12500 redcompra",
        "Consulta 28500.-",
        "Consulta 28. 500",
        "Consulta 28.5OO",
        "Consulta 28,50 0",
        "Honor. medico 35500 cta. cte.",
        "Documento tributario electronico 982 28500",
    ],
)
def test_any_trace_of_a_payment_is_refused(tmp_path: Path, line: str) -> None:
    """Amounts and payment words count however they are written, spaced or misread."""
    path = _pages_pdf(tmp_path / "orden.pdf", [ORDER_TEXT + line])

    assert "menciona montos" in (order_file_problem(path, PDF) or "")


@pytest.mark.parametrize(
    "line",
    [
        "Contacto 600 360 7777",
        "Codigo 03.02.075 Hemograma",
        "Codigo 03 02 075",
        "Codigo 0302075",
        "tratamiento poco efectivo",
        "0,25 1 al dia",
    ],
)
def test_other_numbers_of_an_order_are_not_amounts(tmp_path: Path, line: str) -> None:
    """Phones and exam codes do not get an ordinary order refused."""
    path = _pages_pdf(tmp_path / "orden.pdf", [ORDER_TEXT + line])

    assert order_file_problem(path, PDF) is None


def test_blurry_page_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page whose OCR gives almost nothing is not taken from its embedded text."""
    monkeypatch.setattr("rendiciones.recognition.text.ocr_image", lambda _: "borroso")
    path = _pages_pdf(tmp_path / "orden.pdf", [ORDER_TEXT])

    assert "no se pudo leer completo" in (order_file_problem(path, PDF) or "")


def test_boleta_only_seen_by_the_ocr_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A boleta that is a picture next to the text of an order is not missed."""
    monkeypatch.setattr("rendiciones.recognition.text.ocr_image", lambda _: BOLETA_TEXT)
    path = _pages_pdf(tmp_path / "orden.pdf", [ORDER_TEXT])

    assert "menciona montos" in (order_file_problem(path, PDF) or "")


def test_form_field_is_refused(tmp_path: Path) -> None:
    """What a PDF holds in fields or notes is not in its text, so it is not accepted."""

    def field(pdf: canvas.Canvas) -> None:
        pdf.acroForm.textfield(name="x", value="BOLETA", x=40, y=100)

    path = _pages_pdf(tmp_path / "orden.pdf", [ORDER_TEXT], field)

    assert "sin formularios ni notas" in (order_file_problem(path, PDF) or "")


def test_nothing_is_shared_without_tesseract(tmp_path: Path, mocker: MockerFixture) -> None:
    """Embedded text alone cannot tell what else the page shows."""
    mocker.patch("rendiciones.recognition.text.tesseract_path", return_value=None)

    problem = order_file_problem(_pages_pdf(tmp_path / "orden.pdf", [ORDER_TEXT]), PDF)

    assert "Tesseract" in (problem or "")


def test_unreadable_file_is_refused(tmp_path: Path) -> None:
    """A file that cannot even be opened proves nothing."""
    path = tmp_path / "orden.pdf"
    path.write_bytes(b"%PDF-1.4 roto")

    assert "no se pudo leer completo" in (order_file_problem(path, PDF) or "")


@pytest.mark.parametrize("remove", ["delete-home", "delete-other", "unshare-home", "unshare-other"])
def test_order_stays_in_the_other_rendicion(
    service: RendicionService, order: DocumentView, other: int, remove: str
) -> None:
    """Deleting a rendición, or taking the order out of it, leaves the file in the rest."""
    share(service, order, other)
    gone, kept = (home(order), other) if remove.endswith("home") else (other, home(order))

    if remove.startswith("delete"):
        service.delete_rendicion(gone)
    else:
        service.unshare_order(order.id, gone)
        assert order.id not in files_of(service, gone)

    assert order.id in files_of(service, kept)
    assert order.path.exists()
    assert not service.repo.get_document(order.id).is_shared


def test_splitting_a_rendicion_keeps_the_order_in_both(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """Moving the boleta out leaves the order where it was, in every rendición."""
    share(service, order, other)
    boleta = files_of(service, home(order))[0]

    service.move_document(boleta, None)

    assert files_of(service, home(order)) == [order.id]
    assert order.id in files_of(service, other)


def test_last_rendicion_takes_the_file_with_it(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """Once nobody uses the order its file is deleted, as with any document."""
    share(service, order, other)

    service.delete_rendicion(home(order))
    service.delete_rendicion(other)

    assert not order.path.exists()


def test_unsharing_the_only_document_deletes_the_rendicion(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """A rendición left without documents disappears, as when they are moved."""
    share(service, order, other)
    service.move_document(files_of(service, home(order))[0], None)

    service.unshare_order(order.id, home(order))

    assert home(order) not in {r.id for r in service.repo.list_rendiciones()}
    assert order.id in files_of(service, other)


@pytest.mark.parametrize("action", ["move", "edit", "delete", "attach"])
def test_shared_order_is_not_changed_behind_the_others(
    service: RendicionService, order: DocumentView, other: int, action: str
) -> None:
    """Moving, correcting, deleting or uploading it again would alter every rendición."""
    share(service, order, other)
    edit = DocumentEdit.build(folio="1")
    actions: dict[str, Callable[[], object]] = {
        "move": lambda: service.move_document(order.id, None),
        "edit": lambda: service.edit_document(order.id, edit),
        "delete": lambda: service.delete_document(order.id),
        "attach": lambda: service.attach_file(other, order.path, "x.pdf", DocRole.SOPORTE),
    }

    with pytest.raises((SharedDocumentError, UploadError)):
        actions[action]()

    assert service.repo.get_document(order.id).used_in == (home(order), other)


def test_moving_an_order_ends_its_confirmation(
    service: RendicionService, order: DocumentView, other: int, upload: Upload
) -> None:
    """After unsharing, moving the order elsewhere leaves it unconfirmed there."""
    share(service, order, other)
    service.unshare_order(order.id, other)
    target = home(upload(OTHER_BOLETA.replace("000982", "000983")))

    service.move_document(order.id, target)

    assert service.repo.get_document(order.id).used_in == ()


def test_new_upload_is_not_grouped_through_a_shared_order(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """A shared order does not pull a new boleta into one of its rendiciones by itself."""
    share(service, order, other)
    text = BOLETA_TEXT.replace("000981", "000990").replace("76.123.456-0", "22.333.444-K")
    service.ingest(io.BytesIO(render_pdf(text)), "nueva.pdf", None, "b3")

    grouping = service.group_pending("b3")

    assert service.repo.get_document(order.id).used_in == (home(order), other)
    assert not set(grouping.created) & {home(order), other}


def test_rendicion_sent_while_the_file_is_read_gets_nothing(
    service: RendicionService, order: DocumentView, other: int, mocker: MockerFixture
) -> None:
    """The status is checked again when the order is added, after the slow reading."""

    def sent_meanwhile(*_: object) -> None:
        service.edit(other, monto=40000, fecha_atencion=date(2026, 10, 10))
        service.set_status(other, Status.LISTA)
        record_submission(service, other, Portal.COLMENA, "COLMENA-00001")

    mocker.patch("rendiciones.services.order_file_problem", side_effect=sent_meanwhile)

    with pytest.raises(SharedDocumentError, match="ya se envió"):
        share(service, order, other)

    assert not service.repo.get_document(order.id).is_shared


@pytest.mark.parametrize("change", ["monto", "type", "move"])
def test_document_changed_while_it_is_read_is_not_shared(
    service: RendicionService, order: DocumentView, other: int, mocker: MockerFixture, change: str
) -> None:
    """What was checked is what gets shared: any change during the slow reading refuses it."""

    def meanwhile(*_: object) -> None:
        if change == "move":
            service.move_document(order.id, None)
        else:
            values = (
                {"monto": 24000} if change == "monto" else {"doc_type": DocType.BOLETA_HONORARIOS}
            )
            service.edit_document(order.id, DocumentEdit.build(**values))

    mocker.patch("rendiciones.services.order_file_problem", side_effect=meanwhile)

    with pytest.raises(SharedDocumentError, match="cambió mientras"):
        share(service, order, other)

    assert not service.repo.get_document(order.id).is_shared


@pytest.mark.parametrize("action", ["edit", "move", "move-new", "delete"])
def test_order_shared_at_the_last_moment_is_not_changed(
    service: RendicionService, order: DocumentView, other: int, mocker: MockerFixture, action: str
) -> None:
    """An action that looked at the order before it was shared does not take it from the others."""
    before = len(service.repo.list_rendiciones())
    share(service, order, other)
    mocker.patch.object(service, "_require_unshared")
    run = {
        "edit": lambda: service.edit_document(order.id, DocumentEdit.build(monto=1000)),
        "move": lambda: service.move_document(order.id, other),
        "move-new": lambda: service.move_document(order.id, None),
        "delete": lambda: service.delete_document(order.id),
    }[action]

    with pytest.raises(SharedDocumentError, match="se acaba de compartir"):
        run()

    kept = service.repo.get_document(order.id)
    assert (kept.used_in, kept.extraction.monto) == ((home(order), other), None)
    assert kept.path.exists()
    assert len(service.repo.list_rendiciones()) == before


def test_shared_order_does_not_change_the_fecha(
    service: RendicionService, order: DocumentView, upload: Upload
) -> None:
    """The fecha of the order is not the one of the atención it is added to."""
    unknown = upload(OTHER_BOLETA)
    service.edit_document(unknown.id, DocumentEdit.build(doc_type=DocType.OTRO))

    share(service, order, home(unknown))

    assert service.repo.get_rendicion(home(unknown)).fecha_atencion == date(2026, 10, 10)


def test_shared_order_does_not_resolve_the_send_of_another_boleta(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """The N° of one rendición says nothing of an interrupted send that shared its order."""
    share(service, order, other)
    digests = [d.sha256 for d in service.repo.get_rendicion(home(order)).documents]
    service.repo.set_marker(home(order), "colmena", "final_click", sha256s=digests)
    service.delete_rendicion(home(order))
    service.edit(other, monto=40000, fecha_atencion=date(2026, 10, 10))
    service.set_status(other, Status.LISTA)

    record_submission(service, other, Portal.COLMENA, "COLMENA-00002")

    found = service.repo.earlier_requests("colmena", service.repo.get_rendicion(other))
    assert ("", False) in {(e.request_id, e.rendicion_exists) for e in found}


NEW_TABLES = re.compile("shared_documents|distinct_expenses")


def test_older_database_is_upgraded_without_losing_anything(
    service: RendicionService, settings: Settings, order: DocumentView, other: int
) -> None:
    """The new table is added empty, every other row stays, and earlier requests still block."""
    send(service, "colmena", home(order))
    with service.repo.connect() as conn:
        conn.execute("DROP TABLE shared_documents")
        conn.execute("DROP TABLE distinct_expenses")
        before = list(conn.iterdump())

    for _ in range(2):
        upgraded = Repository(settings.db_path)

    with upgraded.connect() as conn:
        after = list(conn.iterdump())
        assert conn.execute("SELECT COUNT(*) FROM shared_documents").fetchone()[0] == 0
    assert [line for line in after if not NEW_TABLES.search(line)] == before
    found = upgraded.earlier_requests("colmena", upgraded.get_rendicion(home(order)))
    assert found == [EarlierRequest(home(order), f"COLMENA-0000{home(order)}")]


def test_api_shares_and_unshares(client: TestClient) -> None:
    """The endpoints share an order, say where it is used and take it out of one rendición."""
    files = [
        ("files", ("boleta.pdf", render_pdf(BOLETA_TEXT), PDF)),
        ("files", ("orden.pdf", render_pdf(ORDER_TEXT), PDF)),
    ]
    client.post("/api/uploads", files=files).raise_for_status()
    first = client.get("/api/rendiciones").json()[0]
    text = OTHER_BOLETA.replace("76.123.456-0", "22.333.444-K").replace("10/10", "20/12")
    client.post("/api/uploads", files=[("files", ("otra.pdf", render_pdf(text), PDF))])
    second = next(r for r in client.get("/api/rendiciones").json() if r["id"] != first["id"])
    order = next(d for d in first["documents"] if d["doc_type"] == "orden_medica")
    uses = f"/api/documents/{order['id']}/uses"
    body = {"rendicion_ids": [second["id"]], "confirmed_sha256": order["sha256"]}

    shared = client.post(uses, json=body)
    refused = client.delete(f"/api/documents/{order['id']}")
    removed = client.delete(f"{uses}/{first['id']}")

    assert shared.json()["used_in"] == [first["id"], second["id"]]
    assert (refused.status_code, removed.status_code) == (409, 200)
    left = client.get(f"/api/rendiciones/{second['id']}").json()["documents"]
    assert [d["used_in"] for d in left if d["id"] == order["id"]] == [[]]


@pytest.mark.parametrize("sha256", [None, "", "x" * 64])
def test_api_requires_the_confirmed_file(client: TestClient, sha256: str | None) -> None:
    """Without the digest of the confirmed file nothing is shared."""
    body = {"rendicion_ids": [1], "confirmed_sha256": sha256}

    assert client.post("/api/documents/1/uses", json=body).status_code == 422


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract no instalado")
@pytest.mark.parametrize(
    ("angle", "blur", "ink", "shared"),
    [(0, 0, 0, True), (0, 0, 1, False), (20, 0, 1, False), (0, 8, 1, False), (0, 0, 0.06, False)],
    ids=["order", "boleta", "tilted-boleta", "blurry-boleta", "pale-boleta"],
)
def test_photo_is_read_with_tesseract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    angle: int,
    blur: int,
    ink: float,
    shared: bool,
) -> None:
    """With the real OCR, a photo of an order passes unless anything else is next to it."""
    monkeypatch.undo()
    photo = _photo(ORDER_TEXT)
    if ink:
        boleta = _photo(BOLETA_TEXT).crop((0, 0, 1190, 700)).filter(ImageFilter.GaussianBlur(blur))
        boleta = Image.blend(Image.new("RGB", boleta.size, "white"), boleta, ink)
        photo.paste(boleta.rotate(angle, expand=True, fillcolor="white"), (0, 550))
    path = tmp_path / "foto.png"
    photo.save(path)

    assert (order_file_problem(path, "image/png") is None) is shared


def _photo(text: str) -> Image.Image:
    return PdfDocument(render_pdf(text))[0].render(scale=2).to_pil().convert("RGB")
