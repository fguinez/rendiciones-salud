"""Tests that documents already sent to a portal are not claimed again from any rendición."""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import date

import pytest
from fastapi.testclient import TestClient

from rendiciones import cli
from rendiciones.automation.base import PortalError, PortalState, StatusResult
from rendiciones.automation.browser.common import refuse_if_already_sent
from rendiciones.automation.fake import FakeColmenaClient, FakePortalClient
from rendiciones.config import Settings
from rendiciones.db import EarlierRequest, Repository
from rendiciones.domain import EarlierNumberError, RendicionView, Status, TipoPrestacion
from rendiciones.pipeline import Outcome, Pipeline, Portal, record_result, record_submission
from rendiciones.services import RendicionService

PORTALS = ["colmena", "chubb"]

Reuse = Callable[[RendicionService, int], int]


def split(service: RendicionService, sent: int) -> int:
    """Move the boleta to a new rendición, leaving the orden behind."""
    return service.move_document(service.repo.get_rendicion(sent).documents[0].id, None).id


def merge(service: RendicionService, sent: int) -> int:
    """Move every document into another rendición, which deletes the sent one."""
    target = service.repo.create_rendicion(confidence=1, reason="prueba")
    docs = [d.id for d in service.repo.get_rendicion(sent).documents]
    result = service.move_documents(docs, target)
    assert result.deleted_rendiciones == [sent]
    return target


def _upload_again(service: RendicionService, content: bytes) -> int:
    service.ingest(io.BytesIO(content), "otra.pdf", None, "b2")
    grouping = service.group_pending("b2")
    return (grouping.created + grouping.extended)[0]


def reupload_document(service: RendicionService, sent: int) -> int:
    """Delete the boleta and upload the same file again."""
    boleta = service.repo.get_rendicion(sent).documents[0]
    content = boleta.path.read_bytes()
    service.delete_document(boleta.id)
    return _upload_again(service, content)


def reupload_rendicion(service: RendicionService, sent: int) -> int:
    """Delete the whole rendición and upload its boleta again."""
    content = service.repo.get_rendicion(sent).documents[0].path.read_bytes()
    service.delete_rendicion(sent)
    return _upload_again(service, content)


REUSES = [split, merge, reupload_document, reupload_rendicion]


def back_to_borrador(service: RendicionService, rendicion_id: int) -> None:
    """Return a sent rendición to borrador, the only state where its documents move."""
    service.set_status(rendicion_id, Status.ERROR, error_message="x")
    service.set_status(rendicion_id, Status.BORRADOR)


@pytest.fixture
def sent_rendicion(service: RendicionService, lista_rendicion: int) -> int:
    """Rendición sent to both fake portals (COLMENA-00001, CHUBB-00001), back in borrador."""
    chubb = FakePortalClient("chubb", decide=lambda _: StatusResult(PortalState.PENDING))
    Pipeline(service, FakeColmenaClient(), chubb).run_once()
    back_to_borrador(service, lista_rendicion)
    return lista_rendicion


def check(
    service: RendicionService, portal: str, rendicion_id: int, state: PortalState
) -> RendicionView:
    """Run the guard with a fake portal that answers ``state`` for every request."""
    client = FakePortalClient(portal, decide=lambda _: StatusResult(state))
    rendicion = service.repo.get_rendicion(rendicion_id)
    refuse_if_already_sent(service.repo, portal, rendicion, client.check_status)
    return rendicion


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("state", [PortalState.PENDING, PortalState.APPROVED])
@pytest.mark.parametrize("reuse", REUSES)
def test_reused_document_is_blocked_while_its_request_is_live(
    service: RendicionService, sent_rendicion: int, portal: str, state: PortalState, reuse: Reuse
) -> None:
    """However the boleta reaches a rendición, its unrejected request blocks sending it."""
    target = reuse(service, sent_rendicion)

    with pytest.raises(PortalError, match=f"{portal.upper()}-00001"):
        check(service, portal, target, state)


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("reuse", REUSES)
def test_reused_document_can_be_sent_after_a_rejection(
    service: RendicionService, sent_rendicion: int, portal: str, reuse: Reuse
) -> None:
    """Once the portal shows the request as rejected its documents are free again."""
    target = reuse(service, sent_rendicion)

    assert check(service, portal, target, PortalState.REJECTED).id == target


@pytest.mark.parametrize("portal", PORTALS)
def test_unrelated_rendicion_is_not_blocked(
    service: RendicionService, sent_rendicion: int, ingest: Callable[..., int], portal: str
) -> None:
    """A rendición that shares no document with a live request is not affected by it."""
    other = service.move_document(ingest("receta"), None).id

    assert check(service, portal, other, PortalState.PENDING).id == other


def test_document_moved_while_sending_stays_tied_to_the_request(
    service: RendicionService, lista_rendicion: int
) -> None:
    """The documents of the final click count, not the ones left when the N° is recorded."""
    sending = service.repo.get_rendicion(lista_rendicion)
    service.repo.set_marker(
        lista_rendicion, "chubb", "final_click", sha256s=[d.sha256 for d in sending.documents]
    )
    target = split(service, lista_rendicion)
    service.repo.set_marker(lista_rendicion, "chubb", "done", "CHUBB-00001")

    with pytest.raises(PortalError, match=f"CHUBB-00001 de la rendición {lista_rendicion}, "):
        check(service, "chubb", target, PortalState.PENDING)


@pytest.mark.parametrize("reuse", [split, merge])
def test_interrupted_submission_blocks_its_documents_until_cleared(
    service: RendicionService,
    settings: Settings,
    lista_rendicion: int,
    reuse: Reuse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unconfirmed send blocks its documents; clear-marker frees them, rendición or not."""
    monkeypatch.setenv("RENDICIONES_DATA_DIR", str(settings.data_dir))
    sending = service.repo.get_rendicion(lista_rendicion)
    service.repo.set_marker(
        lista_rendicion, "chubb", "final_click", sha256s=[d.sha256 for d in sending.documents]
    )
    target = reuse(service, lista_rendicion)

    with pytest.raises(PortalError, match=f"clear-marker {lista_rendicion} chubb"):
        check(service, "chubb", target, PortalState.REJECTED)
    assert cli.main(["clear-marker", str(lista_rendicion), "chubb"]) == 0
    assert check(service, "chubb", target, PortalState.PENDING).id == target


@pytest.mark.parametrize(
    ("resent", "blocked"), [(False, False), (True, True)], ids=["registered", "resent"]
)
def test_interrupted_submission_of_a_deleted_rendicion_is_resolved_by_its_number(
    service: RendicionService, lista_rendicion: int, resent: bool, blocked: bool
) -> None:
    """Registering the N° by hand settles the interrupted send; a new forced send does not."""
    digests = [d.sha256 for d in service.repo.get_rendicion(lista_rendicion).documents]
    service.repo.set_marker(lista_rendicion, "colmena", "final_click", sha256s=digests)
    target = merge(service, lista_rendicion)
    service.set_status(target, Status.LISTA)
    if resent:
        service.repo.set_marker(target, "colmena", "done", "COLMENA-00001")

    record_submission(service, target, Portal.COLMENA, "COLMENA-00001")

    found = service.repo.earlier_requests("colmena", service.repo.get_rendicion(target))
    assert (EarlierRequest(lista_rendicion, "", rendicion_exists=False) in found) is blocked


@pytest.mark.parametrize("interrupted", [False, True])
def test_document_never_sent_is_not_tied_when_a_number_is_registered(
    service: RendicionService,
    lista_rendicion: int,
    ingest: Callable[..., int],
    interrupted: bool,
) -> None:
    """Registering the N° of files already sent leaves a boleta added later free to be sent."""
    digests = [d.sha256 for d in service.repo.get_rendicion(lista_rendicion).documents]
    if interrupted:
        service.repo.set_marker(lista_rendicion, "colmena", "final_click", sha256s=digests)
    else:
        record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
        back_to_borrador(service, lista_rendicion)
        service.set_status(lista_rendicion, Status.LISTA)
    added = ingest("receta")
    service.move_document(added, lista_rendicion)

    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")

    back_to_borrador(service, lista_rendicion)
    target = service.move_document(added, None).id
    assert check(service, "colmena", target, PortalState.PENDING).id == target


def test_refusal_advice_works_through_the_state_machine(
    service: RendicionService, sent_rendicion: int
) -> None:
    """The refused rendición goes back to borrador and its documents return to the sent one."""
    target = split(service, sent_rendicion)
    service.set_status(target, Status.ERROR, error_message="x")

    service.set_status(target, Status.BORRADOR)
    docs = [d.id for d in service.repo.get_rendicion(target).documents]
    result = service.move_documents(docs, sent_rendicion)

    assert result.deleted_rendiciones == [target]


@pytest.mark.parametrize("portal", PORTALS)
def test_interrupted_send_advice_works_through_the_state_machine(
    service: RendicionService, lista_rendicion: int, portal: str
) -> None:
    """The documents return to the interrupted rendición, which then takes its N°."""
    colmena, failing = FakeColmenaClient(), FakePortalClient("chubb", fail_submit=True)
    if portal == "chubb":
        Pipeline(service, colmena, failing).run_once()
        service.set_status(lista_rendicion, Status.COLMENA_APROBADA)
    interrupt(service, lista_rendicion, portal)
    back_to_borrador(service, lista_rendicion)
    target = split(service, lista_rendicion)
    with pytest.raises(PortalError) as refusal:
        check(service, portal, target, PortalState.REJECTED)

    docs = [d.id for d in service.repo.get_rendicion(target).documents]
    service.move_documents(docs, lista_rendicion)
    ready(service, lista_rendicion)
    if portal == "chubb":
        record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
        Pipeline(service, colmena, failing).run_once()
        service.set_status(lista_rendicion, Status.COLMENA_APROBADA)
    view = record_submission(service, lista_rendicion, Portal(portal), "NUEVA-1")

    assert view.status == Status(f"{portal}_enviada")
    assert f"a la rendición {lista_rendicion} (ambas en borrador)" in str(refusal.value)
    assert ("primero el N° de Colmena" in str(refusal.value)) is (portal == "chubb")
    assert len(str(refusal.value)) <= 500


def test_number_of_two_rendiciones_ties_the_documents_of_both(
    service: RendicionService, lista_rendicion: int
) -> None:
    """One request registered on two rendiciones also blocks a boleta that leaves the second."""
    second = split(service, lista_rendicion)
    for rendicion_id in (lista_rendicion, second):
        ready(service, rendicion_id)
        record_submission(service, rendicion_id, Portal.COLMENA, "COLMENA-00001")
    back_to_borrador(service, second)

    target = merge(service, second)

    with pytest.raises(PortalError, match="COLMENA-00001"):
        check(service, "colmena", target, PortalState.PENDING)


@pytest.mark.parametrize("reuse", REUSES)
def test_refusal_fits_in_the_stored_error(
    service: RendicionService, sent_rendicion: int, reuse: Reuse
) -> None:
    """The refusal names the blocking rendición and keeps its last step when stored."""
    target = reuse(service, sent_rendicion)

    with pytest.raises(PortalError) as refusal:
        check(service, "colmena", target, PortalState.PENDING)

    view = service.set_status(target, Status.ERROR, error_message=str(refusal.value))
    assert (view.error_message or "").endswith(f"--allow-duplicate {target}`.")


@pytest.mark.parametrize("moved_before_upgrade", [False, True])
def test_database_without_the_table_is_rebuilt_from_its_history(
    service: RendicionService, sent_rendicion: int, moved_before_upgrade: bool
) -> None:
    """Every request in the history of an older database is tied to its documents, once."""
    if moved_before_upgrade:
        target = split(service, sent_rendicion)
    with service.repo.connect() as conn:
        conn.execute("DROP TABLE submitted_documents")

    upgraded = Repository(service.repo.db_path)
    reopened = Repository(service.repo.db_path)
    if not moved_before_upgrade:
        target = split(service, sent_rendicion)

    for portal in PORTALS:
        found = [EarlierRequest(sent_rendicion, f"{portal.upper()}-00001")]
        assert upgraded.earlier_requests(portal, upgraded.get_rendicion(target)) == found
        assert reopened.earlier_requests(portal, reopened.get_rendicion(target)) == found


@pytest.mark.parametrize("moved_before_upgrade", [False, True])
def test_interrupted_submission_of_an_older_database_is_rebuilt(
    service: RendicionService, lista_rendicion: int, moved_before_upgrade: bool
) -> None:
    """A marker saved before the upgrade ties its documents, even one already moved out."""
    service.repo.set_marker(lista_rendicion, "chubb", "final_click")
    if moved_before_upgrade:
        target = split(service, lista_rendicion)

    upgraded = Repository(service.repo.db_path)
    if not moved_before_upgrade:
        target = split(service, lista_rendicion)

    found = upgraded.earlier_requests("chubb", upgraded.get_rendicion(target))
    assert found == [EarlierRequest(lista_rendicion, "")]


def digests(service: RendicionService, rendicion_id: int) -> list[str]:
    """Digests of the files a rendición has now."""
    return [d.sha256 for d in service.repo.get_rendicion(rendicion_id).documents]


def rebuild(service: RendicionService) -> Repository:
    """Open the database as if an older version had written it."""
    with service.repo.connect() as conn:
        conn.execute("DROP TABLE submitted_documents")
    return Repository(service.repo.db_path)


def tied(repo: Repository) -> list[tuple[object, ...]]:
    """Every file tied to a request, in the order they were linked."""
    with repo.connect() as conn:
        return [tuple(r) for r in conn.execute("SELECT rowid, * FROM submitted_documents")]


def ready(service: RendicionService, rendicion_id: int) -> int:
    """Mark a rendición lista, with the monto it lost when its boleta left."""
    service.edit(
        rendicion_id,
        tipo_prestacion=TipoPrestacion.CONSULTA_MEDICA,
        fecha_atencion=date(2026, 1, 5),
        monto=28000,
    )
    if service.repo.get_rendicion(rendicion_id).status != Status.LISTA:
        service.set_status(rendicion_id, Status.LISTA)
    return rendicion_id


def interrupt(service: RendicionService, rendicion_id: int, portal: str = "colmena") -> None:
    """Leave a send without its N° after the final click."""
    sent = digests(service, rendicion_id)
    service.repo.set_marker(rendicion_id, portal, "final_click", sha256s=sent)


@pytest.fixture
def rejected(service: RendicionService, lista_rendicion: int) -> int:
    """Rendición whose COLMENA-00001 was rejected, corrected and ready to be sent again."""
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
    record_result(service, lista_rendicion, Portal.COLMENA, Outcome.REJECTED)
    service.set_status(lista_rendicion, Status.BORRADOR)
    service.set_status(lista_rendicion, Status.LISTA)
    return lista_rendicion


@pytest.mark.parametrize("recovered", [False, True], ids=["by hand", "recovered"])
@pytest.mark.parametrize("resend", [False, True], ids=["first send", "resend"])
def test_rebuild_ties_a_boleta_moved_before_its_number_was_known(
    service: RendicionService,
    lista_rendicion: int,
    ingest: Callable[..., int],
    request: pytest.FixtureRequest,
    recovered: bool,
    resend: bool,
) -> None:
    """In an older database, files moved out between the final click and the N° are tied to it."""
    if resend:
        request.getfixturevalue("rejected")
    interrupt(service, lista_rendicion)
    service.move_document(ingest("receta"), lista_rendicion)
    target = split(service, lista_rendicion)
    ready(service, lista_rendicion)
    if recovered:
        service.repo.set_marker(lista_rendicion, "colmena", "done", "COLMENA-00002")
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00002")

    upgraded = rebuild(service)

    found = upgraded.earlier_requests("colmena", upgraded.get_rendicion(target))
    assert EarlierRequest(lista_rendicion, "COLMENA-00002") in found


@pytest.mark.parametrize("cleared", [False, True])
def test_rebuild_frees_a_boleta_moved_before_the_send_that_arrived(
    service: RendicionService, lista_rendicion: int, ingest: Callable[..., int], cleared: bool
) -> None:
    """A boleta moved out after a request was settled is not tied to the next one."""
    service.move_document(ingest("receta"), lista_rendicion)
    interrupt(service, lista_rendicion)
    if cleared:
        service.repo.clear_marker(lista_rendicion, "colmena")
        service.repo.add_event(lista_rendicion, "colmena_marcador_borrado", {})
    else:
        record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
        back_to_borrador(service, lista_rendicion)
    target = split(service, lista_rendicion)
    ready(service, lista_rendicion)
    interrupt(service, lista_rendicion)
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00002")

    upgraded = rebuild(service)

    found = upgraded.earlier_requests("colmena", upgraded.get_rendicion(target))
    assert EarlierRequest(lista_rendicion, "COLMENA-00002") not in found


def test_rebuilt_database_does_not_change_when_opened_again(
    service: RendicionService, rejected: int
) -> None:
    """Opening an upgraded database again neither adds nor changes a tied file."""
    interrupt(service, rejected)
    split(service, rejected)
    before = tied(rebuild(service))

    reopened = Repository(service.repo.db_path)

    assert before
    assert tied(reopened) == before


@pytest.mark.parametrize("deleted", [False, True])
def test_current_database_does_not_change_when_opened_again(
    service: RendicionService, lista_rendicion: int, ingest: Callable[..., int], deleted: bool
) -> None:
    """The history never adds files to a request this version already tied to what was sent."""
    interrupt(service, lista_rendicion)
    target = merge(service, lista_rendicion) if deleted else lista_rendicion
    service.move_document(ingest("receta"), target)
    ready(service, target)
    record_submission(service, target, Portal.COLMENA, "COLMENA-00001")
    sent = tied(service.repo)

    reopened = Repository(service.repo.db_path)

    assert len(sent) == 2
    assert tied(reopened) == sent


@pytest.mark.parametrize("request_id", ["COLMENA-00001", " COLMENA-00001 "])
@pytest.mark.parametrize("rebuilt", [False, True])
def test_earlier_number_does_not_settle_an_interrupted_resend(
    service: RendicionService, client: TestClient, rejected: int, rebuilt: bool, request_id: str
) -> None:
    """Registering the rejected N° again is refused, so the resend still blocks its boleta."""
    interrupt(service, rejected)
    if rebuilt:
        rebuild(service)

    response = client.post(
        f"/api/rendiciones/{rejected}/submissions",
        json={"portal": "colmena", "request_id": request_id},
    )

    assert response.status_code == 409
    assert f"clear-marker {rejected} colmena" in response.json()["detail"]
    assert service.repo.get_rendicion(rejected).status == Status.LISTA
    with pytest.raises(PortalError, match="quedó interrumpido"):
        check(service, "colmena", split(service, rejected), PortalState.REJECTED)


def test_earlier_number_does_not_settle_the_resend_of_a_deleted_rendicion(
    service: RendicionService, rejected: int
) -> None:
    """A N° already linked is not that of a deleted rendición's send, which still blocks."""
    interrupt(service, rejected)
    target = ready(service, merge(service, rejected))

    record_submission(service, target, Portal.COLMENA, "COLMENA-00001")

    with pytest.raises(PortalError, match=f"clear-marker {rejected} colmena"):
        check(service, "colmena", target, PortalState.REJECTED)


def test_new_number_settles_an_interrupted_resend(service: RendicionService, rejected: int) -> None:
    """The N° of the resend is accepted and blocks the boleta wherever it goes."""
    interrupt(service, rejected)

    record_submission(service, rejected, Portal.COLMENA, "COLMENA-00002")

    back_to_borrador(service, rejected)
    found = service.repo.earlier_requests("colmena", service.repo.get_rendicion(rejected))
    assert [e.request_id for e in found] == ["COLMENA-00002", "COLMENA-00001"]


def test_earlier_number_can_be_registered_once_the_resend_is_cleared(
    service: RendicionService, rejected: int
) -> None:
    """After checking that the resend never arrived, the earlier N° can be followed again."""
    interrupt(service, rejected)
    with pytest.raises(EarlierNumberError):
        record_submission(service, rejected, Portal.COLMENA, "COLMENA-00001")
    service.repo.clear_marker(rejected, "colmena")

    view = record_submission(service, rejected, Portal.COLMENA, "COLMENA-00001")

    assert view.status == Status.COLMENA_ENVIADA


def test_rejected_request_can_be_corrected_and_sent_again(
    service: RendicionService, rejected: int
) -> None:
    """Without an interrupted send, a rejection lets the corrected rendición through."""
    check(service, "colmena", rejected, PortalState.REJECTED)
    interrupt(service, rejected)
    service.repo.set_marker(rejected, "colmena", "done", "COLMENA-00002")

    view = record_submission(service, rejected, Portal.COLMENA, "COLMENA-00002")

    assert view.status == Status.COLMENA_ENVIADA


def test_number_registered_elsewhere_after_the_click_still_settles_the_send(
    service: RendicionService, lista_rendicion: int
) -> None:
    """A N° first registered on the rendición the boleta went to is still valid on the sender."""
    interrupt(service, lista_rendicion)
    target = split(service, lista_rendicion)
    ready(service, target)
    record_submission(service, target, Portal.COLMENA, "COLMENA-00001")
    ready(service, lista_rendicion)

    view = record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")

    assert view.status == Status.COLMENA_ENVIADA


def test_recovered_number_is_accepted_despite_the_send_of_a_deleted_rendicion(
    service: RendicionService, lista_rendicion: int
) -> None:
    """The client's own N° is registered, and the other interrupted send still blocks."""
    interrupt(service, lista_rendicion)
    service.repo.set_marker(lista_rendicion, "colmena", "done", "COLMENA-00001")
    other = split(service, lista_rendicion)
    interrupt(service, other)
    boleta = service.repo.get_rendicion(other).documents[0].id
    service.move_document(boleta, lista_rendicion)
    ready(service, lista_rendicion)

    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")

    found = service.repo.earlier_requests("colmena", service.repo.get_rendicion(lista_rendicion))
    assert EarlierRequest(other, "", rendicion_exists=False) in found


def test_number_registered_does_not_settle_two_interrupted_sends(
    service: RendicionService, lista_rendicion: int
) -> None:
    """With two deleted senders one N° cannot be of both, so neither boleta is freed by it."""
    other = split(service, lista_rendicion)
    target = service.repo.create_rendicion(confidence=1, reason="prueba")
    for sender in (lista_rendicion, other):
        interrupt(service, sender)
        docs = [d.id for d in service.repo.get_rendicion(sender).documents]
        service.move_documents(docs, target)
    ready(service, target)

    record_submission(service, target, Portal.COLMENA, "COLMENA-00001")

    found = service.repo.earlier_requests("colmena", service.repo.get_rendicion(target))
    assert {e.rendicion_id for e in found if not e.request_id} == {lista_rendicion, other}


def test_marker_left_by_a_crash_does_not_invent_an_interrupted_send(
    service: RendicionService, lista_rendicion: int
) -> None:
    """A marker that outlived its N° in an older database adds no unconfirmed send."""
    interrupt(service, lista_rendicion)
    with service.repo.connect() as conn:
        marker = tuple(conn.execute("SELECT * FROM submission_markers").fetchone())
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
    with service.repo.connect() as conn:
        conn.execute("INSERT INTO submission_markers VALUES (?, ?, ?, ?, ?, ?)", marker)

    upgraded = rebuild(service)

    found = upgraded.earlier_requests("colmena", upgraded.get_rendicion(lista_rendicion))
    assert found == [EarlierRequest(lista_rendicion, "COLMENA-00001")]


def test_rebuild_ties_a_boleta_to_the_number_that_corrected_a_wrong_one(
    service: RendicionService, rejected: int, ingest: Callable[..., int]
) -> None:
    """In an older database, a N° of another rendición registered by mistake ends no send."""
    target = service.move_document(ingest("receta"), None).id
    service.move_document(ingest("boleta_honorarios"), target)
    ready(service, target)
    service.repo.set_marker(target, "colmena", "final_click")
    record_submission(service, target, Portal.COLMENA, "COLMENA-00001")
    back_to_borrador(service, target)
    moved = split(service, target)
    ready(service, target)
    record_submission(service, target, Portal.COLMENA, "COLMENA-00002")

    upgraded = rebuild(service)

    found = upgraded.earlier_requests("colmena", upgraded.get_rendicion(moved))
    assert EarlierRequest(target, "COLMENA-00002") in found


@pytest.mark.parametrize("rebuilt", [False, True])
def test_number_that_another_interrupted_send_took_is_accepted_on_its_owner(
    service: RendicionService, lista_rendicion: int, rebuilt: bool
) -> None:
    """A N° recovered after the click by a rendición sent earlier can be registered on its owner."""
    owner = ready(service, split(service, lista_rendicion))
    ready(service, lista_rendicion)
    interrupt(service, lista_rendicion)
    interrupt(service, owner)
    service.repo.set_marker(lista_rendicion, "colmena", "done", "COLMENA-00001")
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
    if rebuilt:
        rebuild(service)

    record_submission(service, owner, Portal.COLMENA, "COLMENA-00001")

    back_to_borrador(service, owner)
    with pytest.raises(PortalError, match="COLMENA-00001"):
        check(service, "colmena", split(service, owner), PortalState.PENDING)


@pytest.mark.parametrize(("reuse", "rebuilt"), [(split, False), (split, True), (merge, False)])
def test_earlier_number_of_another_rendicion_does_not_settle_an_interrupted_send(
    service: RendicionService, rejected: int, reuse: Reuse, rebuilt: bool
) -> None:
    """The rejected N° of the rendición a boleta came from is refused, even if it was deleted."""
    target = ready(service, reuse(service, rejected))
    interrupt(service, target)
    if rebuilt:
        rebuild(service)

    with pytest.raises(EarlierNumberError, match=f"clear-marker {target} colmena"):
        record_submission(service, target, Portal.COLMENA, "COLMENA-00001")
