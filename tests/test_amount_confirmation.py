"""Tests for the confirmation a monto needs when it may add up several boletas."""

from __future__ import annotations

import io
import sqlite3
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from pytest_mock import MockerFixture

from conftest import render_pdf
from rendiciones.automation.base import SubmissionResult
from rendiciones.automation.fake import FakeChubbClient, FakeColmenaClient
from rendiciones.domain import (
    DocRole,
    DocType,
    DocumentEdit,
    RendicionView,
    Status,
    TipoPrestacion,
)
from rendiciones.pipeline import Pipeline
from rendiciones.services import (
    AmountNotConfirmedError,
    NotEditableError,
    RendicionService,
    amount_needs_confirmation,
)

AddBoletas = Callable[..., int]


def boleta_text(detail: str, monto: str, folio: str | None = None) -> str:
    """An invented boleta of one provider and day; without a folio it cannot be told apart."""
    return "\n".join(
        [
            "CENTRO MÉDICO EJEMPLO",
            "RUT: 76.123.456-0",
            "BOLETA ELECTRÓNICA",
            *([f"N° {folio}"] if folio else []),
            "FECHA: 05/10/2026",
            "PACIENTE: Juan Ficticio RUT: 11.111.111-1",
            f"{detail} $ {monto}",
            f"TOTAL $ {monto}",
        ]
    )


@pytest.fixture
def add_boletas(service: RendicionService) -> AddBoletas:
    """Upload boletas given as ``(detail, monto[, folio])`` joined in one rendición."""

    def _add(*boletas: tuple[str, ...]) -> int:
        batch = f"b{len(service.repo.list_rendiciones())}-{boletas[0][0]}"
        for number, boleta in enumerate(boletas):
            pdf = io.BytesIO(render_pdf(boleta_text(*boleta)))
            assert service.ingest(pdf, f"boleta-{number}.pdf", None, batch).ok
        grouping = service.group_pending(batch)
        rid = grouping.created[0]
        for other in grouping.created[1:]:
            for doc in service.repo.get_rendicion(other).documents:
                service.move_document(doc.id, rid)
        return rid

    return _add


@pytest.fixture
def doubtful(add_boletas: AddBoletas) -> int:
    """A borrador whose monto (56.000) adds up two boletas without folio."""
    return add_boletas(("CONSULTA MÉDICA", "28.000"), ("CONSULTA CONTROL", "28.000"))


def needs(service: RendicionService, rid: int) -> bool:
    """Whether the rendición still asks for its monto to be confirmed."""
    return amount_needs_confirmation(service.repo.get_rendicion(rid))


def force_lista(service: RendicionService, rid: int) -> None:
    """Leave it lista without the check, like a row from before it existed."""
    service.repo.transition(rid, Status.LISTA, kind="estado", detail={})


def attach_boleta(service: RendicionService, rid: int, *boleta: str) -> None:
    """Attach an invented boleta straight to the rendición."""
    pdf = io.BytesIO(render_pdf(boleta_text(*boleta)))
    service.attach_file(rid, pdf, "otra.pdf", DocRole.SOPORTE)


def test_unconfirmed_sum_cannot_become_lista(service: RendicionService, doubtful: int) -> None:
    """A monto that may add up two boletas keeps the rendición in borrador."""
    with pytest.raises(AmountNotConfirmedError, match="más de una boleta"):
        service.set_status(doubtful, Status.LISTA)

    assert service.repo.get_rendicion(doubtful).status == Status.BORRADOR


@pytest.mark.parametrize(
    "boletas",
    [
        [("CONSULTA MÉDICA", "28.000")],
        [("CONSULTA MÉDICA", "28.000", "4501"), ("CONSULTA CONTROL", "28.000", "4502")],
    ],
    ids=["lone boleta without folio", "different folios"],
)
def test_clear_amount_needs_no_confirmation(
    service: RendicionService, add_boletas: AddBoletas, boletas: list[tuple[str, ...]]
) -> None:
    """A lone boleta, or boletas known to be different, go to lista as before."""
    rid = add_boletas(*boletas)

    updated = service.set_status(rid, Status.LISTA)

    assert updated.status == Status.LISTA


def test_confirming_the_amount_allows_lista(service: RendicionService, doubtful: int) -> None:
    """Once confirmed, the monto is recorded in the history and stops asking."""
    service.confirm_amount(doubtful, 56000)

    assert service.set_status(doubtful, Status.LISTA).status == Status.LISTA
    assert not needs(service, doubtful)
    events = [e for e in service.repo.events(doubtful) if e.kind == "monto_confirmado"]
    assert [e.detail["monto"] for e in events] == [56000]


def test_checklist_names_the_unconfirmed_amount(service: RendicionService, doubtful: int) -> None:
    """The checklist lists the doubtful monto as stopping the send until it is confirmed."""
    before = [i for i in service.checklist(doubtful) if "más de una boleta" in i.text]
    service.confirm_amount(doubtful, 56000)

    after = [i for i in service.checklist(doubtful) if "más de una boleta" in i.text]

    assert [(i.level, i.portal, i.target.field) for i in before] == [("falta", None, "monto")]
    assert after == []


def test_confirming_a_stale_amount_is_refused(service: RendicionService, doubtful: int) -> None:
    """A confirmation of a monto that is no longer the current one does not count."""
    with pytest.raises(AmountNotConfirmedError, match="cambió"):
        service.confirm_amount(doubtful, 28000)

    assert needs(service, doubtful)


def test_typing_the_amount_clears_the_doubt(service: RendicionService, doubtful: int) -> None:
    """A monto typed by the user is reviewed, even when it equals the sum."""
    service.edit(doubtful, monto=56000)

    assert not needs(service, doubtful)


def test_editing_another_field_keeps_the_doubt(service: RendicionService, doubtful: int) -> None:
    """Changing only the tipo says nothing about the monto."""
    service.edit(doubtful, tipo_prestacion=TipoPrestacion.OTRO)

    assert needs(service, doubtful)


def test_recomputing_asks_again_after_an_edit(service: RendicionService, doubtful: int) -> None:
    """Dropping the typed monto brings back the sum, and its doubt."""
    service.edit(doubtful, monto=28000)

    service.recompute(doubtful)

    assert needs(service, doubtful)


def test_splitting_the_boletas_clears_the_doubt(service: RendicionService, doubtful: int) -> None:
    """With one boleta each, neither rendición adds anything up."""
    docs = service.repo.get_rendicion(doubtful).documents

    other = service.move_document(docs[1].id, None)

    assert not needs(service, doubtful)
    assert not needs(service, other.id)


def test_editing_the_tipo_does_not_freeze_the_sum(service: RendicionService, doubtful: int) -> None:
    """After editing only the tipo, taking a boleta out still lowers the monto."""
    service.edit(doubtful, tipo_prestacion=TipoPrestacion.OTRO)
    docs = service.repo.get_rendicion(doubtful).documents

    service.move_document(docs[1].id, None)

    rendicion = service.repo.get_rendicion(doubtful)
    assert (rendicion.monto, rendicion.tipo_prestacion) == (28000, TipoPrestacion.OTRO)


def test_typed_amount_survives_a_split(service: RendicionService, doubtful: int) -> None:
    """A monto the user typed is never recomputed on its own."""
    service.edit(doubtful, monto=40000)
    docs = service.repo.get_rendicion(doubtful).documents

    service.move_document(docs[1].id, None)

    assert service.repo.get_rendicion(doubtful).monto == 40000


def test_another_boleta_voids_the_confirmation(
    service: RendicionService, add_boletas: AddBoletas, doubtful: int
) -> None:
    """Moving a third boleta into a confirmed lista asks again and returns it to borrador."""
    service.confirm_amount(doubtful, 56000)
    service.set_status(doubtful, Status.LISTA)
    third = add_boletas(("KINESIOLOGÍA", "40.000", "4503"))
    doc = service.repo.get_rendicion(third).documents[0]

    target = service.move_document(doc.id, doubtful)

    assert target.monto == 96000
    assert target.status == Status.BORRADOR
    assert amount_needs_confirmation(target)


def test_document_edit_that_makes_the_amount_doubtful_demotes(
    service: RendicionService, add_boletas: AddBoletas
) -> None:
    """A lista rendición returns to borrador when a boleta loses its folio."""
    rid = add_boletas(("CONSULTA MÉDICA", "28.000", "4501"), ("CONSULTA CONTROL", "28.000", "4502"))
    service.set_status(rid, Status.LISTA)
    doc = service.repo.get_rendicion(rid).documents[0]

    service.edit_document(doc.id, DocumentEdit(folio=None, sent=frozenset({"folio"})))

    assert service.repo.get_rendicion(rid).status == Status.BORRADOR
    assert needs(service, rid)


def test_error_retry_needs_the_confirmation(service: RendicionService, doubtful: int) -> None:
    """Retrying from error does not skip the question."""
    force_lista(service, doubtful)
    service.set_status(doubtful, Status.ERROR, "Falla de prueba")

    with pytest.raises(AmountNotConfirmedError):
        service.set_status(doubtful, Status.LISTA)

    service.confirm_amount(doubtful, 56000)
    assert not needs(service, doubtful)


def test_attaching_a_boleta_voids_the_confirmation(
    service: RendicionService, doubtful: int
) -> None:
    """A boleta attached to a confirmed lista updates the monto and returns it to borrador."""
    service.confirm_amount(doubtful, 56000)
    service.set_status(doubtful, Status.LISTA)

    attach_boleta(service, doubtful, "KINESIOLOGÍA", "40.000", "4503")

    rendicion = service.repo.get_rendicion(doubtful)
    assert (rendicion.monto, rendicion.status) == (96000, Status.BORRADOR)
    assert amount_needs_confirmation(rendicion)


def test_attaching_to_a_sent_rendicion_keeps_it(
    service: RendicionService, lista_rendicion: int
) -> None:
    """After it was sent, an attachment changes neither the monto nor the status."""
    service.repo.transition(lista_rendicion, Status.COLMENA_ENVIADA, kind="estado", detail={})
    before = service.repo.get_rendicion(lista_rendicion)

    attach_boleta(service, lista_rendicion, "KINESIOLOGÍA", "40.000", "4503")

    after = service.repo.get_rendicion(lista_rendicion)
    assert (after.monto, after.status) == (before.monto, before.status)


@pytest.mark.parametrize("change", ["delete", "move out", "attach"])
def test_typed_amount_asks_again_when_the_boletas_change(
    service: RendicionService, doubtful: int, change: str
) -> None:
    """A typed monto is kept, but it was typed for other boletas: lista is lost until confirmed."""
    service.edit(doubtful, monto=56000)
    service.set_status(doubtful, Status.LISTA)
    doc = service.repo.get_rendicion(doubtful).documents[1]

    if change == "delete":
        service.delete_document(doc.id)
    elif change == "move out":
        service.move_document(doc.id, None)
    else:
        attach_boleta(service, doubtful, "KINESIOLOGÍA", "40.000", "4503")

    rendicion = service.repo.get_rendicion(doubtful)
    assert (rendicion.monto, rendicion.status) == (56000, Status.BORRADOR)
    assert amount_needs_confirmation(rendicion)
    service.confirm_amount(doubtful, 56000)
    assert service.set_status(doubtful, Status.LISTA).status == Status.LISTA


def test_typed_amount_that_matches_what_is_left_is_clear(
    service: RendicionService, doubtful: int
) -> None:
    """Taking out the repeated boleta leaves nothing to ask when the monto is the other's."""
    service.edit(doubtful, monto=28000)

    service.delete_document(service.repo.get_rendicion(doubtful).documents[1].id)

    assert not needs(service, doubtful)


def test_typed_amount_ignores_other_documents(
    service: RendicionService, doubtful: int, pdf_of: Callable[[str], bytes]
) -> None:
    """An orden médica is not a boleta: attaching it keeps the typed monto reviewed."""
    service.edit(doubtful, monto=40000)
    service.set_status(doubtful, Status.LISTA)

    service.attach_file(doubtful, io.BytesIO(pdf_of("orden_medica")), "orden.pdf", DocRole.SOPORTE)

    assert service.repo.get_rendicion(doubtful).status == Status.LISTA


@pytest.mark.parametrize("deleted", [False, True], ids=["same boletas", "one deleted"])
def test_amount_typed_before_the_upgrade(
    service: RendicionService, doubtful: int, deleted: bool
) -> None:
    """An edit saved without its boletas counts until a document is added or taken out."""
    service.repo.update_fields(doubtful, {"monto": 56000}, lock=True)

    if deleted:
        service.delete_document(service.repo.get_rendicion(doubtful).documents[1].id)

    assert needs(service, doubtful) is deleted


def test_amount_typed_before_the_upgrade_asks_when_an_upload_joins(
    service: RendicionService, add_boletas: AddBoletas
) -> None:
    """A boleta that grouping adds later was not part of the old typed monto."""
    rid = add_boletas(("CONSULTA MÉDICA", "28.000"))
    service.repo.update_fields(rid, {"monto": 28000}, lock=True)

    service.ingest(
        io.BytesIO(render_pdf(boleta_text("KINESIOLOGÍA", "40.000"))), "otra.pdf", None, "later"
    )
    grouping = service.group_pending("later")

    assert grouping.extended == [rid]
    assert needs(service, rid)


def test_recomputing_an_amount_typed_before_the_upgrade_asks(
    service: RendicionService, doubtful: int
) -> None:
    """Dropping an old typed monto does not confirm the sum that replaces it."""
    service.repo.update_fields(doubtful, {"monto": 28000}, lock=True)

    service.recompute(doubtful)

    assert needs(service, doubtful)


@pytest.mark.parametrize(
    ("edit", "asks"),
    [
        (DocumentEdit(monto=40000, sent=frozenset({"monto"})), True),
        (
            DocumentEdit(doc_type=DocType.OTRO, monto=40000, sent=frozenset({"doc_type", "monto"})),
            True,
        ),
        (DocumentEdit(folio="4501", sent=frozenset({"folio"})), False),
    ],
    ids=["another monto", "no longer a boleta", "same sum"],
)
def test_typed_amount_asks_again_when_a_boleta_is_corrected(
    service: RendicionService, doubtful: int, edit: DocumentEdit, asks: bool
) -> None:
    """Correcting a boleta voids the typed monto only when it changes what they add up to."""
    if edit.doc_type is not None:
        service.delete_document(service.repo.get_rendicion(doubtful).documents[1].id)
    service.edit(doubtful, monto=56000)
    service.set_status(doubtful, Status.LISTA)

    service.edit_document(service.repo.get_rendicion(doubtful).documents[0].id, edit)

    assert needs(service, doubtful) is asks
    expected = Status.BORRADOR if asks else Status.LISTA
    assert service.repo.get_rendicion(doubtful).status == expected


def test_change_during_the_check_cannot_leave_lista(
    service: RendicionService, add_boletas: AddBoletas, mocker: MockerFixture
) -> None:
    """The check and the move to lista are one step: another writer waits for both."""
    rid = add_boletas(("CONSULTA MÉDICA", "28.000"))
    locked: list[bool] = []

    def check(_: object) -> bool:
        with sqlite3.connect(service.repo.db_path, timeout=0) as other:
            try:
                other.execute("UPDATE rendiciones SET monto = 1")
            except sqlite3.OperationalError:
                locked.append(True)
        return False

    mocker.patch("rendiciones.services.amount_needs_confirmation", side_effect=check)

    service.set_status(rid, Status.LISTA)

    assert locked == [True]


@pytest.mark.parametrize("dry_run", [False, True])
def test_pass_never_sends_an_unconfirmed_sum(
    service: RendicionService,
    doubtful: int,
    lista_rendicion: int,
    caplog: pytest.LogCaptureFixture,
    dry_run: bool,
) -> None:
    """A pass skips an unconfirmed lista, however it got there, and still handles the others."""
    force_lista(service, doubtful)
    colmena = FakeColmenaClient()
    pipeline = Pipeline(service, colmena, FakeChubbClient(), dry_run=dry_run)

    with caplog.at_level("INFO"):
        report = pipeline.run_once()

    handled = report.dry_run if dry_run else report.colmena_submitted
    assert (report.unconfirmed, handled) == ([doubtful], [lista_rendicion])
    assert service.repo.get_rendicion(doubtful).status == Status.LISTA
    assert f"rendicion {doubtful} not sent" in caplog.text
    assert "56000" not in caplog.text


@pytest.mark.parametrize("change", ["attach", "to borrador", "delete"])
def test_pass_rereads_each_rendicion_before_sending(
    service: RendicionService,
    add_boletas: AddBoletas,
    mocker: MockerFixture,
    change: str,
) -> None:
    """A lista edited while the previous one is being sent is not sent as it was before."""
    first = add_boletas(("CONSULTA MÉDICA", "28.000", "4501"))
    second = add_boletas(("KINESIOLOGÍA", "40.000", "4502"))
    for rid in (first, second):
        service.set_status(rid, Status.LISTA)
    colmena = FakeColmenaClient()
    send = colmena.submit

    def submit(rendicion: RendicionView) -> SubmissionResult:
        if change == "attach":
            attach_boleta(service, second, "CONSULTA CONTROL", "40.000")
        elif change == "to borrador":
            service.set_status(second, Status.BORRADOR)
        else:
            service.delete_rendicion(second)
        return send(rendicion)

    spy = mocker.patch.object(colmena, "submit", side_effect=submit)

    report = Pipeline(service, colmena, FakeChubbClient()).run_once()

    assert spy.call_count == 1
    assert (report.colmena_submitted, report.errors) == ([first], [])
    assert report.unconfirmed == ([second] if change == "attach" else [])


def test_pass_sends_it_once_confirmed(service: RendicionService, doubtful: int) -> None:
    """Confirming the monto of a skipped lista is enough for the next pass."""
    force_lista(service, doubtful)
    pipeline = Pipeline(service, FakeColmenaClient(), FakeChubbClient())
    pipeline.run_once()

    service.confirm_amount(doubtful, 56000)

    assert pipeline.run_once().colmena_submitted == [doubtful]


def test_sent_rendicion_cannot_be_confirmed(
    service: RendicionService, lista_rendicion: int
) -> None:
    """After it was sent there is nothing left to confirm."""
    service.repo.transition(lista_rendicion, Status.COLMENA_ENVIADA, kind="estado", detail={})

    with pytest.raises(NotEditableError):
        service.confirm_amount(lista_rendicion, 28000)


@pytest.fixture
def uploaded(client: TestClient) -> int:
    """A rendición with a doubtful monto, uploaded through the API."""
    files = [
        ("files", (f"{n}.pdf", render_pdf(boleta_text(detail, "28.000")), "application/pdf"))
        for n, detail in enumerate(["CONSULTA MÉDICA", "CONSULTA CONTROL"])
    ]
    client.post("/api/uploads", files=files).raise_for_status()
    [rendicion] = client.get("/api/rendiciones").json()
    assert rendicion["monto_por_confirmar"] is True
    return rendicion["id"]


def test_api_refuses_lista_until_confirmed(client: TestClient, uploaded: int) -> None:
    """The status endpoint answers 409 until the monto is confirmed."""
    url = f"/api/rendiciones/{uploaded}"

    refused = client.post(f"{url}/status", json={"status": "lista"})
    confirmed = client.post(f"{url}/confirm-amount", json={"monto": 56000})
    accepted = client.post(f"{url}/status", json={"status": "lista"})

    assert refused.status_code == 409
    assert "más de una boleta" in refused.json()["detail"]
    assert confirmed.json()["monto_por_confirmar"] is False
    assert accepted.json()["status"] == "lista"


def test_api_refuses_a_stale_confirmation(client: TestClient, uploaded: int) -> None:
    """Confirming a monto other than the current one answers 409."""
    response = client.post(f"/api/rendiciones/{uploaded}/confirm-amount", json={"monto": 28000})

    assert response.status_code == 409
