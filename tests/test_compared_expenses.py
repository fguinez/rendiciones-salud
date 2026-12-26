"""Two boletas with one orden médica: nothing goes that #18 blocks until a person compares them."""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pytest_mock import MockerFixture

from conftest import fixture_text
from rendiciones.automation.base import (
    PortalError,
    PortalState,
    StatusResult,
    SubmissionResult,
    UncomparedExpenseError,
)
from rendiciones.automation.browser.common import refuse_if_already_sent
from rendiciones.automation.fake import FakeChubbClient, FakeColmenaClient
from rendiciones.cli import main
from rendiciones.config import Settings
from rendiciones.db import NotFoundError, Repository
from rendiciones.domain import (
    DocRole,
    DocType,
    DocumentEdit,
    DocumentView,
    RendicionView,
    SharedDocumentError,
    Status,
    TipoPrestacion,
)
from rendiciones.pipeline import (
    Outcome,
    Pipeline,
    PipelineReport,
    Portal,
    record_result,
    record_submission,
)
from rendiciones.services import RendicionService
from rendiciones.sharing import send_started
from test_shared_orders import (
    BOLETA_TEXT,
    OTHER_BOLETA,
    PORTALS,
    Upload,
    files_of,
    home,
    order,  # noqa: F401
    other,  # noqa: F401
    send,
    share,
    upload,  # noqa: F401
)

# ruff: noqa: F811

pytestmark = pytest.mark.usefixtures("order_ocr")

COPY = BOLETA_TEXT + "Copia cliente"
VOUCHER = OTHER_BOLETA.replace("000982", "777123").replace("40.000", "24.000")


def check(
    service: RendicionService, portal: str, target: int, state: PortalState = PortalState.PENDING
) -> None:
    """Run the guard with a portal that answers ``state`` for every request."""
    rendicion = service.repo.get_rendicion(target)
    refuse_if_already_sent(service.repo, portal, rendicion, lambda _: StatusResult(state))


def confirm(service: RendicionService, portal: str, one: int, two: int) -> None:
    """Say that both are different expenses, as they are now."""
    service.repo.confirm_distinct(portal, one, two, service.repo.pair(portal, one, two).token)


def blocked_before(service: RendicionService, portal: str, rendicion: RendicionView) -> bool:
    """The rule of #18: any file of the rendición, or the rendición itself, in some request."""
    with service.repo.connect() as conn:
        sent = conn.execute(
            "SELECT rendicion_id, sha256 FROM submitted_documents WHERE portal = ?", (portal,)
        ).fetchall()
    digests = {d.sha256 for d in rendicion.documents}
    return any(s["rendicion_id"] == rendicion.id or s["sha256"] in digests for s in sent)


Scenario = Callable[[RendicionService, DocumentView, Upload, str], int]


def _with(text: str, sent: str | None = None) -> Scenario:
    """Another file next to the shared order; ``sent`` replaces the boleta that was sent."""

    def scenario(
        service: RendicionService, order: DocumentView, upload: Upload, portal: str
    ) -> int:
        if sent is not None:
            boleta = files_of(service, home(order))[0]
            service.move_document(upload(sent).id, home(order))
            service.delete_document(boleta)
        target = home(upload(text))
        share(service, order, target)
        send(service, portal, home(order))
        return target

    return scenario


def _corrected(service: RendicionService, order: DocumentView, upload: Upload, portal: str) -> int:
    target = _with(OTHER_BOLETA)(service, order, upload, portal)
    service.edit(target, fecha_atencion=date(2026, 10, 3), monto=24000)
    return target


def _mistyped(service: RendicionService, order: DocumentView, upload: Upload, portal: str) -> int:
    target = home(upload(OTHER_BOLETA))
    copy = upload(COPY)
    service.edit_document(copy.id, DocumentEdit.build(doc_type=DocType.RECETA, monto=None))
    service.move_document(copy.id, target)
    share(service, order, target)
    send(service, portal, home(order))
    return target


def _interrupted(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str
) -> int:
    target = home(upload(COPY))
    share(service, order, target)
    digests = [d.sha256 for d in service.repo.get_rendicion(home(order)).documents]
    service.repo.set_marker(home(order), portal, "final_click", sha256s=digests)
    return target


COMPARABLE: dict[str, Scenario] = {
    "another": _with(OTHER_BOLETA),
    "rescan": _with(COPY),
    "misread": _with(OTHER_BOLETA.replace("40.000", "24.000")),
    "same-day": _with(BOLETA_TEXT.replace("000981", "000982")),
    "no-folio": _with(OTHER_BOLETA.replace("N° 000982", "")),
    "no-boleta": _with(fixture_text("receta")),
    "two-boletas-sent": _with(COPY, sent=OTHER_BOLETA + BOLETA_TEXT),
    "two-boletas-own": _with(OTHER_BOLETA + BOLETA_TEXT),
    "voucher": _with(VOUCHER),
    "attention-number": _with(COPY.replace("N° 000981", "N° 555444").replace("03/10", "09/10")),
    "corrected": _corrected,
    "mistyped": _mistyped,
    "interrupted": _interrupted,
}


def _boleta_moved(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str
) -> int:
    target = _with(OTHER_BOLETA)(service, order, upload, portal)
    service.move_document(files_of(service, home(order))[0], target)
    return target


def _sender_deleted(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str
) -> int:
    target = _with(OTHER_BOLETA)(service, order, upload, portal)
    service.delete_rendicion(home(order))
    return target


def _sent_boleta_swapped(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str
) -> int:
    target = _with(OTHER_BOLETA)(service, order, upload, portal)
    boleta = files_of(service, home(order))[0]
    service.move_document(upload(OTHER_BOLETA.replace("000982", "000990")).id, home(order))
    service.move_document(boleta, None)
    return target


def _order_moved(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str
) -> int:
    target = home(upload(OTHER_BOLETA))
    send(service, portal, home(order))
    service.move_document(order.id, target)
    return target


def _own_request(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str
) -> int:
    target = _with(OTHER_BOLETA)(service, order, upload, portal)
    send(service, portal, target)
    return target


NEVER: dict[str, Scenario] = {
    "boleta-moved": _boleta_moved,
    "sender-deleted": _sender_deleted,
    "sent-boleta-swapped": _sent_boleta_swapped,
    "order-moved": _order_moved,
    "own-request": _own_request,
}


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("name", [*COMPARABLE, *NEVER])
def test_whatever_was_blocked_still_is(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str, name: str
) -> None:
    """Without a comparison every scenario blocks under the rule of #18 and under this one."""
    target = {**COMPARABLE, **NEVER}[name](service, order, upload, portal)

    assert blocked_before(service, portal, service.repo.get_rendicion(target))
    with pytest.raises(PortalError) as refusal:
        check(service, portal, target)

    assert isinstance(refusal.value, UncomparedExpenseError) is (name in COMPARABLE)


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("name", COMPARABLE)
def test_compared_expenses_can_be_sent(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str, name: str
) -> None:
    """Whatever the folios and fechas say, the person who compared both files decides."""
    target = COMPARABLE[name](service, order, upload, portal)

    confirm(service, portal, home(order), target)

    check(service, portal, target)


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("name", NEVER)
def test_no_comparison_frees_what_is_not_only_a_shared_order(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str, name: str
) -> None:
    """The boleta itself, or files that are gone, block even after a confirmation."""
    target = NEVER[name](service, order, upload, portal)

    if name == "sender-deleted":
        with pytest.raises(NotFoundError):
            confirm(service, portal, home(order), target)
    else:
        confirm(service, portal, home(order), target)

    with pytest.raises(PortalError) as refusal:
        check(service, portal, target)
    assert not isinstance(refusal.value, UncomparedExpenseError)


@pytest.mark.parametrize("portal", PORTALS)
@pytest.mark.parametrize("numbered", [True, False])
@pytest.mark.parametrize("shared", ["after", "in-flight"])
def test_request_sent_without_the_order_is_compared(
    service: RendicionService,
    order: DocumentView,
    upload: Upload,
    portal: str,
    numbered: bool,
    shared: str,
) -> None:
    """The order may join the sent rendición later, or while its form is being filled."""
    sender = home(upload(COPY))
    digests = [d.sha256 for d in service.repo.get_rendicion(sender).documents]
    if shared == "in-flight":
        share(service, order, sender)
    service.repo.set_marker(sender, portal, "final_click", sha256s=digests)
    if numbered:
        service.repo.set_marker(sender, portal, "done", "COLMENA-00009")
    if shared == "after":
        share(service, order, sender)

    with pytest.raises(UncomparedExpenseError):
        check(service, portal, home(order))
    confirm(service, portal, sender, home(order))

    check(service, portal, home(order))


def test_rejected_request_needs_no_comparison(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """A request that the portal shows as rejected blocks nothing, as before."""
    share(service, order, other)
    send(service, "colmena", home(order))

    check(service, "colmena", other, PortalState.REJECTED)


@pytest.mark.parametrize("side", ["own", "sent"])
@pytest.mark.parametrize(
    "change", ["folio", "fecha", "monto", "rendicion", "tipo", "added", "removed"]
)
def test_any_change_voids_the_comparison(
    service: RendicionService,
    order: DocumentView,
    other: int,
    upload: Upload,
    side: str,
    change: str,
) -> None:
    """A confirmation is for the files and values the person saw, on both sides."""
    share(service, order, other)
    changed = other if side == "own" else home(order)
    extra = upload(fixture_text("receta"))
    if change == "removed":
        service.move_document(extra.id, changed)
    confirm(service, "colmena", other, home(order))
    if change in ("folio", "fecha", "monto"):
        value = {"folio": "000777", "fecha": date(2026, 10, 9), "monto": 1000}[change]
        service.edit_document(files_of(service, changed)[0], DocumentEdit.build(**{change: value}))
    elif change == "rendicion":
        service.edit(changed, monto=1000)
    elif change == "tipo":
        service.edit(changed, tipo_prestacion=TipoPrestacion.CONSULTA_MEDICA)
    elif change == "added":
        service.move_document(extra.id, changed)
    else:
        service.delete_document(extra.id)
    send(service, "colmena", home(order))

    with pytest.raises(UncomparedExpenseError):
        check(service, "colmena", other)


def test_change_during_a_pass_counts(
    service: RendicionService, order: DocumentView, upload: Upload
) -> None:
    """Neither the data the pass loaded nor the newer one is sent if they differ."""
    boleta = upload(OTHER_BOLETA)
    target = home(boleta)
    share(service, order, target)
    send(service, "colmena", home(order))
    loaded = service.repo.get_rendicion(target)
    confirm(service, "colmena", target, home(order))
    service.edit_document(boleta.id, DocumentEdit.build(folio="000981"))

    before = service.repo.earlier_requests("colmena", loaded)
    confirm(service, "colmena", target, home(order))
    after = service.repo.earlier_requests("colmena", loaded)

    assert [e.to_compare for e in (*before, *after)] == [(home(order),)] * 2


def test_token_of_an_older_comparison_is_refused(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """If something changed while the person was looking, they have to look again."""
    share(service, order, other)
    pair, _ = service.pair(other, home(order))
    service.edit(home(order), monto=1000)

    with pytest.raises(SharedDocumentError, match="vuelve a compararlas"):
        service.confirm_distinct(other, home(order), pair.token)

    assert not service.pair(other, home(order))[0].confirmed


def test_each_pair_is_compared(
    service: RendicionService, order: DocumentView, other: int, upload: Upload
) -> None:
    """Telling one rendición apart says nothing about a third one."""
    third = home(upload(COPY))
    share(service, order, other, third)
    send(service, "colmena", home(order))
    confirm(service, "colmena", other, home(order))
    confirm(service, "colmena", other, third)

    check(service, "colmena", other)
    with pytest.raises(UncomparedExpenseError):
        check(service, "colmena", third)


def test_same_number_on_two_rendiciones_needs_both(
    service: RendicionService, order: DocumentView, other: int, upload: Upload
) -> None:
    """A N° registered by hand on two rendiciones is compared with each of them."""
    copy = home(upload(OTHER_BOLETA + "Copia cliente"))
    share(service, order, other, copy)
    service.edit(other, monto=40000, fecha_atencion=date(2026, 10, 10))
    service.set_status(other, Status.LISTA)
    for rendicion_id in (home(order), other):
        record_submission(service, rendicion_id, Portal.COLMENA, "COLMENA-00001")
    confirm(service, "colmena", copy, home(order))

    with pytest.raises(UncomparedExpenseError, match=f"con #{other} en la app"):
        check(service, "colmena", copy)


@pytest.mark.parametrize("deleted", [False, True])
def test_same_number_follows_the_second_boleta(
    service: RendicionService, order: DocumentView, other: int, upload: Upload, deleted: bool
) -> None:
    """The boleta of the second rendición stays tied to the N° when it goes elsewhere."""
    share(service, order, other)
    service.edit(other, monto=40000, fecha_atencion=date(2026, 10, 10))
    service.set_status(other, Status.LISTA)
    for rendicion_id in (home(order), other):
        record_submission(service, rendicion_id, Portal.COLMENA, "COLMENA-00001")
    service.set_status(other, Status.ERROR, error_message="x")
    service.set_status(other, Status.BORRADOR)
    if deleted:
        service.delete_rendicion(other)
        target = home(upload(OTHER_BOLETA))
    else:
        target = service.move_document(files_of(service, other)[0], None).id
    share(service, order, target)
    confirm(service, "colmena", target, home(order))

    with pytest.raises(PortalError, match="COLMENA-00001"):
        check(service, "colmena", target)


def test_comprobante_is_compared_for_chubb(
    service: RendicionService, order: DocumentView, other: int, tmp_path: Path
) -> None:
    """Colmena's comparison is not Chubb's, which also gets the comprobantes."""
    share(service, order, other)
    send(service, "chubb", home(order))
    confirm(service, "colmena", other, home(order))
    with pytest.raises(UncomparedExpenseError):
        check(service, "chubb", other)
    confirm(service, "chubb", other, home(order))
    check(service, "chubb", other)
    pdf = tmp_path / "bono.pdf"
    pdf.write_bytes(Path(service.repo.get_document(order.id).path).read_bytes() + b"\n%")

    service.attach_file(other, pdf, "bono.pdf", DocRole.BONIFICACION_COLMENA)

    with pytest.raises(UncomparedExpenseError):
        check(service, "chubb", other)
    assert service.repo.pair("colmena", other, home(order)).confirmed


@pytest.mark.parametrize("portal", PORTALS)
def test_refusals_say_what_to_do(
    service: RendicionService, order: DocumentView, upload: Upload, portal: str
) -> None:
    """An interrupted send names clear-marker, and nothing suggests going back to borrador."""
    target = _interrupted(service, order, upload, portal)
    with pytest.raises(PortalError) as pending:
        check(service, portal, target)
    service.move_document(files_of(service, home(order))[0], None)
    with pytest.raises(PortalError) as gone:
        check(service, portal, target)

    for refusal in (str(pending.value), str(gone.value)):
        assert f"clear-marker {home(order)} {portal}" in refusal
        assert "borrador" not in refusal
        assert len(refusal) <= 500
    assert str(gone.value).endswith(f"--allow-duplicate {target}`.")


def test_warnings_point_at_what_looks_the_same(
    service: RendicionService, order: DocumentView, upload: Upload
) -> None:
    """The screen says when a folio is inside another file, even if it was read as another one."""
    target = COMPARABLE["two-boletas-sent"](service, order, upload, "colmena")

    warnings = " ".join(service.pair(target, home(order))[1])

    assert "El folio 981" in warnings
    assert "aparece dentro de" in warnings
    assert "mismo prestador" in warnings


def test_same_provider_name_is_a_warning(
    service: RendicionService, order: DocumentView, upload: Upload
) -> None:
    """The name counts even when the RUT was read differently."""
    target = home(upload(OTHER_BOLETA))
    share(service, order, target)
    for rendicion_id, rut in ((home(order), "76.123.456-0"), (target, "77.654.321-7")):
        document_id = files_of(service, rendicion_id)[0]
        service.edit_document(document_id, DocumentEdit.build(provider_rut=rut))

    assert "Son del mismo prestador." in service.pair(target, home(order))[1]


def test_boleta_deleted_in_an_older_version_cannot_be_compared(
    service: RendicionService, settings: Settings, order: DocumentView, other: int
) -> None:
    """Without the digest of what was sent, the deletion in the history is enough to block."""
    sender = home(order)
    record_submission(service, sender, Portal.COLMENA, "COLMENA-00001")
    with service.repo.connect() as conn:
        conn.execute("DELETE FROM submitted_documents")
    service.set_status(sender, Status.ERROR)
    service.set_status(sender, Status.BORRADOR)
    service.delete_document(files_of(service, sender)[0])
    service.repo = Repository(settings.db_path)
    share(service, order, other)

    confirm(service, "colmena", other, sender)

    with pytest.raises(PortalError, match="ya no están aquí"):
        check(service, "colmena", other)


def _old(service: RendicionService, settings: Settings) -> None:
    """Reopen the database as if an older version, without digests, had written it."""
    with service.repo.connect() as conn:
        conn.execute("DELETE FROM submitted_documents")
    service.repo = Repository(settings.db_path)


def _register(
    service: RendicionService, rendicion_id: int, request_id: str, *, clicks: bool
) -> None:
    """Send to Colmena, with the marker of the client or registered by hand."""
    view = service.repo.get_rendicion(rendicion_id)
    if view.status == Status.BORRADOR:
        service.set_status(rendicion_id, Status.LISTA)
    if clicks:
        digests = [d.sha256 for d in view.documents]
        service.repo.set_marker(rendicion_id, "colmena", "final_click", sha256s=digests)
        service.repo.set_marker(rendicion_id, "colmena", "done", request_id)
    record_submission(service, rendicion_id, Portal.COLMENA, request_id)


def test_number_recovered_on_a_new_rendicion_counts(
    service: RendicionService, order: DocumentView, upload: Upload
) -> None:
    """Its files stay linked to the deleted sender, so they cannot be compared either."""
    sender = home(upload(COPY))
    _register(service, sender, "COLMENA-00001", clicks=True)
    service.set_status(sender, Status.ERROR, error_message="x")
    service.set_status(sender, Status.BORRADOR)
    service.delete_rendicion(sender)
    again = home(upload(COPY))
    share(service, order, again)

    _register(service, again, "COLMENA-00001", clicks=False)

    with pytest.raises(PortalError, match="ya no están aquí"):
        check(service, "colmena", home(order))


def _resent(service: RendicionService, sender: int, upload: Upload, *, clicks: bool) -> int:
    """Send, get a rejection, replace the scan of the boleta and send again; the new scan."""
    _register(service, sender, "COLMENA-00001", clicks=clicks)
    record_result(service, sender, Portal.COLMENA, Outcome.REJECTED)
    service.set_status(sender, Status.BORRADOR)
    replaced = files_of(service, sender)[0]
    scan = upload(BOLETA_TEXT + "Copia nítida").id
    service.move_document(scan, sender)
    service.delete_document(replaced)
    _register(service, sender, "COLMENA-00002", clicks=clicks)
    return scan


def _states(request_id: str) -> StatusResult:
    rejected = request_id == "COLMENA-00001"
    return StatusResult(PortalState.REJECTED if rejected else PortalState.PENDING)


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("clicks", [False, True])
def test_corrected_and_resent_can_be_compared(
    service: RendicionService,
    settings: Settings,
    order: DocumentView,
    other: int,
    upload: Upload,
    clicks: bool,
    old: bool,
) -> None:
    """A scan replaced after a rejection says nothing about the request that is live."""
    sender = home(order)
    _resent(service, sender, upload, clicks=clicks)
    if old:
        _old(service, settings)
    share(service, order, other)
    target = service.repo.get_rendicion(other)

    offered = service.comparisons(target)
    with pytest.raises(UncomparedExpenseError):
        refuse_if_already_sent(service.repo, "colmena", target, _states)
    confirm(service, "colmena", other, sender)

    assert [(c.rendicion_id, c.required) for c in offered] == [(sender, True)]
    refuse_if_already_sent(service.repo, "colmena", target, _states)


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("clicks", [False, True])
def test_scan_deleted_after_the_live_request_still_blocks(
    service: RendicionService,
    settings: Settings,
    order: DocumentView,
    other: int,
    upload: Upload,
    clicks: bool,
    old: bool,
) -> None:
    """The earlier rejection does not excuse a file deleted after the second request."""
    sender = home(order)
    scan = _resent(service, sender, upload, clicks=clicks)
    service.set_status(sender, Status.ERROR)
    service.set_status(sender, Status.BORRADOR)
    service.delete_document(scan)
    if old:
        _old(service, settings)
    share(service, order, other)
    confirm(service, "colmena", other, sender)

    with pytest.raises(PortalError, match="ya no están aquí"):
        refuse_if_already_sent(service.repo, "colmena", service.repo.get_rendicion(other), _states)


def test_deletion_after_a_wrong_number_still_blocks(
    service: RendicionService,
    settings: Settings,
    order: DocumentView,
    other: int,
    upload: Upload,
) -> None:
    """In an older version a N° of another rendición could be noted for an interrupted send."""
    sender = home(order)
    third = home(upload(OTHER_BOLETA.replace("000982", "000990").replace("20/12", "15/08")))
    _register(service, third, "COLMENA-00001", clicks=False)
    service.repo.set_marker(sender, "colmena", "final_click")
    record_submission(service, sender, Portal.COLMENA, "COLMENA-00001")
    record_result(service, sender, Portal.COLMENA, Outcome.REJECTED)
    service.set_status(sender, Status.BORRADOR)
    service.delete_document(files_of(service, sender)[0])
    service.edit(sender, monto=1000, fecha_atencion=date(2026, 10, 3))
    _register(service, sender, "COLMENA-00002", clicks=False)
    _old(service, settings)
    share(service, order, other)
    confirm(service, "colmena", other, sender)

    with pytest.raises(PortalError, match="ya no están aquí"):
        refuse_if_already_sent(service.repo, "colmena", service.repo.get_rendicion(other), _states)


CLICK = ("colmena_marcador", {"state": "final_click"})
DONE = ("colmena_marcador", {"state": "done"})
CLEARED = ("colmena_marcador_borrado", {"via": "cli"})
FIRST, SECOND = (("colmena_enviada", {"request_id": n}) for n in ("N1", "N2"))
OF_ANOTHER = ("enviada_de_otra", {"request_id": "N1"})
OF_CHUBB = ("chubb_marcador", {"state": "final_click"})


@pytest.mark.parametrize(
    ("history", "request_id", "start"),
    [
        ([CLICK, DONE, FIRST], "N1", 1),
        ([CLICK, DONE, FIRST, CLICK, DONE, SECOND], "N2", 4),
        ([CLICK, DONE, FIRST, CLICK, DONE, SECOND], "N1", 1),
        ([CLICK, DONE, FIRST, SECOND], "N2", 4),
        ([FIRST, SECOND], "N2", 2),
        ([FIRST, SECOND, FIRST], "N1", 1),
        ([CLICK, CLICK, FIRST], "N1", 1),
        ([CLICK, CLEARED, CLICK, FIRST], "N1", 3),
        ([CLICK, CLEARED, FIRST], "N1", 1),
        ([CLICK, FIRST, CLICK, FIRST, SECOND], "N2", 3),
        ([CLICK, DONE, CLEARED, CLICK, DONE, SECOND], "N2", 1),
        ([OF_ANOTHER, CLICK, FIRST, SECOND], "N2", 2),
        ([OF_ANOTHER, CLICK, FIRST], "N1", 2),
        ([CLICK, FIRST, OF_ANOTHER, SECOND], "N2", 4),
        ([CLICK, DONE, FIRST, CLICK], "", 4),
        ([CLICK, DONE, FIRST, CLICK], "N2", 1),
        ([OF_CHUBB, CLICK, FIRST], "N1", 2),
        ([], "N1", 0),
    ],
)
def test_files_of_a_request_count_from_its_first_click(
    history: list[tuple[str, dict[str, str]]], request_id: str, start: int
) -> None:
    """An interrupted click may be the one that got through, so in doubt the earliest counts."""
    numbered = [(at, kind, detail) for at, (kind, detail) in enumerate(history, start=1)]

    assert send_started(numbered, "colmena", request_id) == start


def test_missing_file_cannot_be_compared_until_it_is_uploaded_again(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """Nobody can have looked at a file that is not on disk; the same upload brings it back."""
    share(service, order, other)
    missing = service.repo.get_document(files_of(service, home(order))[0])
    content = missing.path.read_bytes()
    missing.path.unlink()
    token = service.pair(other, home(order))[0].token
    with pytest.raises(SharedDocumentError, match="no está en el disco"):
        service.confirm_distinct(other, home(order), token)

    service.ingest(io.BytesIO(content), "boleta.pdf", None, None)
    service.confirm_distinct(other, home(order), token)

    assert service.pair(other, home(order))[0].confirmed


def test_useless_comparison_is_not_offered(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """If the sent boleta is no longer there, comparing would not free anything."""
    share(service, order, other)
    send(service, "colmena", home(order))
    before = service.comparisons(service.repo.get_rendicion(other))
    service.move_document(files_of(service, home(order))[0], None)

    after = service.comparisons(service.repo.get_rendicion(other))

    assert [c.rendicion_id for c in before] == [home(order)]
    assert after == []


def test_rendicion_deleted_meanwhile_is_left_out(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """The list of comparisons survives a rendición deleted after it was read."""
    share(service, order, other)
    listed = service.repo.get_rendicion(other)
    service.delete_rendicion(home(order))

    assert service.comparisons(listed) == []


class GuardedColmena(FakeColmenaClient):
    """A fake Colmena that runs the guard of the browser client."""

    service: RendicionService

    def submit(self, rendicion: RendicionView) -> SubmissionResult:
        """Check, then send and tie the files."""
        check(self.service, "colmena", rendicion.id)
        result = super().submit(rendicion)
        digests = [d.sha256 for d in rendicion.documents]
        self.service.repo.set_marker(rendicion.id, "colmena", "final_click", sha256s=digests)
        return result


def test_unattended_pass_leaves_it_pending(
    service: RendicionService, order: DocumentView, other: int
) -> None:
    """The pass reports it without touching its status, and sends it after the comparison."""
    share(service, order, other)
    service.edit(other, monto=40000, fecha_atencion=date(2026, 10, 10))
    service.set_status(other, Status.LISTA)
    colmena = GuardedColmena(decide=lambda _: StatusResult(PortalState.PENDING))
    colmena.service = service
    pipeline = Pipeline(service, colmena, FakeChubbClient())

    first = pipeline.run_once()
    waiting = service.repo.get_rendicion(other).status
    confirm(service, "colmena", other, home(order))
    second = pipeline.run_once()

    assert (first.colmena_submitted, first.uncompared, first.errors) == ([home(order)], [other], [])
    assert waiting == Status.LISTA
    assert (second.colmena_submitted, second.uncompared) == ([other], [])


def test_console_names_the_ones_to_compare(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``run-pipeline`` says which rendiciones wait for a comparison and where to do it."""
    monkeypatch.setenv("RENDICIONES_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("RENDICIONES_BROWSER_PROFILE", str(settings.data_dir / "profile"))
    report = PipelineReport(uncompared=[2, 5])
    mocker.patch("rendiciones.pipeline.Pipeline.run_once", return_value=report)

    main(["run-pipeline", "--clients", "fake"])

    assert "compararlas en la app" in (err := capsys.readouterr().err)
    assert "#2, #5" in err


def test_api_compares_and_confirms(client: TestClient, tmp_path: Path) -> None:
    """The API needs the token of what it showed, and tells which rendiciones are waiting."""
    from conftest import render_pdf

    ids = []
    for index, text in enumerate((BOLETA_TEXT, OTHER_BOLETA, fixture_text("orden_medica"))):
        files = {"files": (f"a{index}.pdf", render_pdf(text), "application/pdf")}
        body = client.post("/api/uploads", files=files, data={"group": "false"}).json()
        doc = body["files"][0]["document_id"]
        ids.append((doc, client.post(f"/api/documents/{doc}/move", json={}).json()["id"]))
    (_, first), (_, second), (order_id, _) = ids
    client.post(f"/api/documents/{order_id}/move", json={"rendicion_id": first})
    digest = client.get(f"/api/rendiciones/{first}").json()["documents"][-1]["sha256"]
    uses = {"rendicion_ids": [second], "confirmed_sha256": digest}
    assert client.post(f"/api/documents/{order_id}/uses", json=uses).status_code == 200
    url = f"/api/rendiciones/{second}/comparisons/{first}"

    seen = client.get(url).json()
    refused = [client.post(url, json=b).status_code for b in ({}, {"token": "0" * 64})]
    confirmed = client.post(url, json={"token": seen["token"]})

    assert [s["rendicion_id"] for s in seen["sides"]] == [second, first]
    assert refused == [422, 409]
    assert confirmed.status_code == 200
    assert client.get("/api/comparisons").json()[str(second)] == [
        {"rendicion_id": first, "confirmed": True, "required": False}
    ]
    assert client.get(url).json()["confirmed"]
