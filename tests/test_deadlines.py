"""Countdown to Chubb: same rule as the submission, doubtful dates and Colmena's usual wait."""

from __future__ import annotations

import io
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pytest_mock import MockerFixture

from rendiciones import deadlines
from rendiciones.automation.base import PortalError
from rendiciones.automation.browser.mappings import check_chubb_date
from rendiciones.cli import main
from rendiciones.config import Settings
from rendiciones.db import Repository
from rendiciones.deadlines import DeadlineState, chubb_deadline, date_doubt, usual_colmena_wait
from rendiciones.domain import DateReview, DocRole, DocType, DocumentEdit, RendicionView, Status
from rendiciones.pipeline import Outcome, Portal, record_result, record_submission
from rendiciones.services import RendicionService
from rendiciones.workflow import DEFAULT_WORKFLOW, build

TODAY = date(2026, 12, 10)
SENT = datetime(2026, 11, 2, 15, tzinfo=UTC)


@pytest.fixture
def view(service: RendicionService, lista_rendicion: int) -> RendicionView:
    """A lista rendición whose boleta gives the fecha de atención with confidence."""
    return service.repo.get_rendicion(lista_rendicion)


@pytest.fixture
def santiago(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run the test in a time zone behind UTC."""
    monkeypatch.setenv("TZ", "America/Santiago")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _aged(view: RendicionView, days: int) -> RendicionView:
    return replace(view, fecha_atencion=TODAY - timedelta(days=days))


def _with_boleta(view: RendicionView, **changes: object) -> RendicionView:
    """The rendición with its boleta's extraction changed."""
    docs = tuple(
        replace(d, extraction=replace(d.extraction, **changes))
        if d.extraction.doc_type.is_payment
        else d
        for d in view.documents
    )
    return replace(view, documents=docs)


@pytest.mark.parametrize(
    ("age", "state", "label"),
    [
        (0, DeadlineState.VIGENTE, "Quedan 60 días para Chubb"),
        (49, DeadlineState.VIGENTE, "Quedan 11 días para Chubb"),
        (50, DeadlineState.URGENTE, "Quedan 10 días para Chubb"),
        (59, DeadlineState.URGENTE, "Queda 1 día para Chubb"),
        (60, DeadlineState.URGENTE, "Hoy es el último día para Chubb"),
        (61, DeadlineState.VENCIDO, "El plazo para Chubb venció hace 1 día"),
        (63, DeadlineState.VENCIDO, "El plazo para Chubb venció hace 3 días"),
        (-1, DeadlineState.FECHA_FUTURA, "Fecha de atención en el futuro"),
    ],
)
def test_countdown(view: RendicionView, age: int, state: DeadlineState, label: str) -> None:
    """Day 60 is the last valid one and day 61 is expired."""
    deadline = chubb_deadline(_aged(view, age), DEFAULT_WORKFLOW, TODAY)

    assert deadline is not None
    assert deadline.state == state
    assert deadline.label.startswith(label)


def test_countdown_agrees_with_the_submission_check(view: RendicionView) -> None:
    """A date counts as in time exactly when the submission accepts it."""
    for age in range(-3, 70):
        aged = _aged(view, age)
        try:
            accepted = check_chubb_date(aged.fecha_atencion, TODAY) is not None
        except PortalError:
            accepted = False
        deadline = chubb_deadline(aged, DEFAULT_WORKFLOW, TODAY)

        assert deadline is not None
        assert (deadline.state in {DeadlineState.VIGENTE, DeadlineState.URGENTE}) == accepted
        assert not accepted or (deadline.days_left or 0) >= 0


def test_the_submission_check_decides(view: RendicionView, mocker: MockerFixture) -> None:
    """The countdown calls the check itself instead of keeping a copy of its rule."""
    mocker.patch("rendiciones.deadlines.check_chubb_date", side_effect=PortalError("no"))

    deadline = chubb_deadline(_aged(view, 1), DEFAULT_WORKFLOW, TODAY)

    assert deadline is not None
    assert deadline.state == DeadlineState.VENCIDO


def test_missing_date_is_said(view: RendicionView) -> None:
    """Without a fecha de atención the deadline is unknown, not absent."""
    deadline = chubb_deadline(replace(view, fecha_atencion=None), DEFAULT_WORKFLOW, TODAY)

    assert deadline is not None
    assert deadline.state == DeadlineState.SIN_FECHA
    assert deadline.as_json()["needs_attention"] is True


@pytest.mark.parametrize(
    ("status", "before", "shown"),
    [
        (Status.BORRADOR, None, True),
        (Status.LISTA, None, True),
        (Status.COLMENA_ENVIADA, None, True),
        (Status.COLMENA_APROBADA, None, True),
        (Status.COLMENA_RECHAZADA, None, True),
        (Status.CHUBB_ENVIADA, None, False),
        (Status.CHUBB_APROBADA, None, False),
        (Status.CHUBB_RECHAZADA, None, False),
        (Status.ERROR, Status.COLMENA_APROBADA, True),
        (Status.ERROR, Status.CHUBB_ENVIADA, False),
        (Status.ERROR, None, True),
    ],
)
def test_shown_only_before_chubb(
    view: RendicionView, status: Status, before: Status | None, shown: bool
) -> None:
    """The countdown disappears once the rendición was sent to Chubb."""
    rendicion = replace(_aged(view, 5), status=status, status_before_error=before)

    assert (chubb_deadline(rendicion, DEFAULT_WORKFLOW, TODAY) is not None) == shown


@pytest.mark.parametrize(
    ("outcome", "resolved_after", "already"),
    [
        (None, 1, True),
        ("approved", 1, True),
        ("rejected", 1, False),
        ("rejected", -1, True),
    ],
)
def test_back_to_borrador_after_chubb(
    view: RendicionView, outcome: str | None, resolved_after: int, already: bool
) -> None:
    """The countdown is back, as it would be sent again, and tells of a request not rejected."""
    rendicion = replace(
        _aged(view, 5),
        status=Status.BORRADOR,
        chubb_submitted_at=SENT,
        chubb_resolved_at=SENT + timedelta(days=resolved_after) if outcome else None,
        chubb_result={"outcome": outcome} if outcome else None,
    )

    deadline = chubb_deadline(rendicion, DEFAULT_WORKFLOW, TODAY)

    assert deadline is not None
    assert deadline.already_at_chubb == already


def test_hidden_without_chubb_in_the_flow(view: RendicionView) -> None:
    """A flow with only Colmena has no deadline."""
    assert chubb_deadline(_aged(view, 5), build([["colmena"]]), TODAY) is None


@pytest.mark.parametrize(
    ("changes", "fecha", "doubt"),
    [
        ({}, None, None),
        ({"confidence": 0.5}, None, "se leyó con dudas"),
        ({"confidence": 0.5}, date(2020, 1, 1), None),
        ({}, date(2030, 1, 1), "hay una boleta con una fecha anterior"),
        ({"doc_type": DocType.INFORME_EXAMEN}, None, "no viene de una boleta"),
    ],
)
def test_doubtful_dates(
    view: RendicionView, changes: dict[str, object], fecha: date | None, doubt: str | None
) -> None:
    """A date read badly says so; one typed by hand is trusted unless a boleta is older."""
    boleta = next(d for d in view.documents if d.extraction.doc_type.is_payment)
    rendicion = replace(
        _with_boleta(view, **changes),
        fecha_atencion=fecha or boleta.extraction.fecha,
        date_review=DateReview(typed=fecha is not None),
    )
    if "doc_type" in changes:
        rendicion = replace(
            rendicion, documents=tuple(d for d in rendicion.documents if d.id == boleta.id)
        )

    assert date_doubt(rendicion) == doubt


def test_boleta_without_a_date_is_a_doubt(view: RendicionView) -> None:
    """Another boleta without a date may be older than the one that counts."""
    boleta = next(d for d in view.documents if d.extraction.doc_type.is_payment)
    undated = replace(boleta, id=99, extraction=replace(boleta.extraction, fecha=None))

    doubt = date_doubt(replace(view, documents=(*view.documents, undated)))

    assert doubt == "hay una boleta sin fecha"


def test_another_boleta_read_badly_is_a_doubt(view: RendicionView) -> None:
    """A boleta read with doubts may really be older than the one that counts."""
    boleta = next(d for d in view.documents if d.extraction.doc_type.is_payment)
    fecha = boleta.extraction.fecha
    assert fecha is not None
    later = replace(boleta.extraction, fecha=fecha + timedelta(days=5), confidence=0.45)

    doubt = date_doubt(
        replace(view, documents=(*view.documents, replace(boleta, id=99, extraction=later)))
    )

    assert doubt == "hay otra boleta leída con dudas"


def test_correcting_the_date_clears_the_doubt(view: RendicionView) -> None:
    """A fecha corrected in the document no longer counts as badly read."""
    doubtful = _with_boleta(view, confidence=0.5)
    edited = tuple(replace(d, edited_fields=frozenset({"fecha"})) for d in doubtful.documents)

    assert date_doubt(replace(doubtful, documents=edited)) is None


def test_usual_wait_needs_history() -> None:
    """Four approvals say nothing; with five, the wait covers four of them."""
    waits = [(SENT, SENT + timedelta(days=d)) for d in (2, 30, 3, 6, 4)]

    assert usual_colmena_wait(waits[:4]) is None
    assert usual_colmena_wait(waits) == 6


@pytest.mark.usefixtures("santiago")
def test_usual_wait_counts_local_days() -> None:
    """23:00 and 01:00 of the next local day are a day apart, although UTC has one date."""
    submitted = datetime(2026, 6, 11, 3, tzinfo=UTC)

    assert usual_colmena_wait([(submitted, submitted + timedelta(hours=2))] * 5) == 1


def test_today_is_the_local_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two time zones 26 hours apart never share the day, so today follows the computer's."""
    days = []

    for zone in ("Etc/GMT+12", "Etc/GMT-14"):
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        days.append(deadlines.local_today())
    monkeypatch.undo()
    time.tzset()

    assert days[0] < days[1]


@pytest.mark.parametrize(
    ("age", "status", "state", "before", "late"),
    [
        (20, Status.LISTA, DeadlineState.VIGENTE, 30, False),
        (46, Status.LISTA, DeadlineState.VIGENTE, 4, False),
        (47, Status.LISTA, DeadlineState.URGENTE, 3, False),
        (50, Status.LISTA, DeadlineState.URGENTE, 0, False),
        (51, Status.LISTA, DeadlineState.URGENTE, -1, True),
        (47, Status.COLMENA_ENVIADA, DeadlineState.VIGENTE, None, False),
        (61, Status.LISTA, DeadlineState.VENCIDO, None, False),
    ],
)
def test_suggested_date_for_colmena(
    view: RendicionView,
    age: int,
    status: Status,
    state: DeadlineState,
    before: int | None,
    late: bool,
) -> None:
    """Before Colmena, its usual wait is discounted; a date already near is urgent."""
    rendicion = replace(_aged(view, age), status=status)

    deadline = chubb_deadline(rendicion, DEFAULT_WORKFLOW, TODAY, colmena_wait=10)

    assert deadline is not None
    assert (deadline.state, deadline.colmena_late) == (state, late)
    expected = TODAY + timedelta(days=before) if before is not None else None
    assert deadline.colmena_by == expected
    assert deadline.colmena_wait_days == (10 if before is not None else None)


def test_only_current_approvals_count_as_history(
    service: RendicionService, lista_rendicion: int
) -> None:
    """Neither a rejection nor the approval of an earlier request is part of the usual wait."""
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00001")
    assert service.repo.colmena_waits() == []
    record_result(service, lista_rendicion, Portal.COLMENA, Outcome.REJECTED)
    assert service.repo.colmena_waits() == []
    service.set_status(lista_rendicion, Status.BORRADOR)
    service.set_status(lista_rendicion, Status.LISTA)
    record_submission(service, lista_rendicion, Portal.COLMENA, "COLMENA-00002")

    record_result(service, lista_rendicion, Portal.COLMENA, Outcome.APPROVED, 20000)

    assert len(service.repo.colmena_waits()) == 1
    with service.repo.connect() as conn:
        conn.execute("UPDATE rendiciones SET colmena_submitted_at = '2999-01-01T00:00:00+00:00'")
    assert service.repo.colmena_waits() == []


def _approvals(repo: Repository, days: Sequence[int]) -> None:
    """One approved Colmena request per wait in ``days``, each resolved after the previous one."""
    for index, wait in enumerate(days):
        rid = repo.create_rendicion(confidence=1.0, reason="prueba")
        resolved = SENT + timedelta(hours=index)
        with repo.connect() as conn:
            conn.execute(
                "UPDATE rendiciones SET status = 'chubb_aprobada', colmena_submitted_at = ?, "
                "colmena_resolved_at = ?, colmena_result_json = ? WHERE id = ?",
                (
                    (resolved - timedelta(days=wait)).isoformat(),
                    resolved.isoformat(),
                    '{"outcome": "approved"}',
                    rid,
                ),
            )


def test_history_keeps_the_latest_approvals(service: RendicionService) -> None:
    """Only the newest requests count, so an old slow period is forgotten."""
    _approvals(service.repo, [40, 3, 4])

    waits = service.repo.colmena_waits(limit=2)

    assert [(resolved - submitted).days for submitted, resolved in waits] == [4, 3]


def test_api_exposes_the_deadline(
    client: TestClient, pdf_of: Callable[[str], bytes], mocker: MockerFixture
) -> None:
    """The deadline follows an edited date and goes away when Chubb leaves the flow."""
    pdf = pdf_of("boleta_laboratorio")
    client.post("/api/uploads", files=[("files", ("b.pdf", pdf, "application/pdf"))])
    mocker.patch("rendiciones.deadlines.local_today", return_value=TODAY)

    edited = client.patch("/api/rendiciones/1", json={"fecha_atencion": "2026-10-20"}).json()

    assert edited["chubb_deadline"]["label"] == "Quedan 9 días para Chubb"
    assert edited["chubb_deadline"]["last_day"] == "2026-12-19"
    client.put("/api/workflow", json={"stages": [["colmena"]]})
    assert client.get("/api/rendiciones").json()[0]["chubb_deadline"] is None


def test_confirming_a_doubtful_date(
    client: TestClient, pdf_of: Callable[[str], bytes], service: RendicionService
) -> None:
    """Confirming the date on screen clears the doubt until the date or the documents change."""
    pdf = pdf_of("boleta_laboratorio")
    client.post("/api/uploads", files=[("files", ("b.pdf", pdf, "application/pdf"))])
    with service.repo.connect() as conn:
        conn.execute("UPDATE documents SET confidence = 0.5")
    before = client.get("/api/rendiciones/1").json()
    url = "/api/rendiciones/1/confirm-date"

    stale = client.post(url, json={"fecha_atencion": "2020-01-01"})
    confirmed = client.post(url, json={"fecha_atencion": before["fecha_atencion"]}).json()

    assert before["chubb_deadline"]["date_doubt"] == "se leyó con dudas"
    assert stale.status_code == 409
    assert confirmed["chubb_deadline"]["date_doubt"] is None
    assert client.get("/api/rendiciones").json()[0]["chubb_deadline"]["date_doubt"] is None
    assert {k: v for k, v in confirmed.items() if k != "chubb_deadline"} == {
        k: v for k, v in before.items() if k != "chubb_deadline"
    }
    view = service.repo.get_rendicion(1)
    other = replace(view.documents[0], id=99)
    assert date_doubt(replace(view, documents=(*view.documents, other))) is not None


def _doubt(service: RendicionService, rendicion_id: int) -> str | None:
    return date_doubt(service.repo.get_rendicion(rendicion_id))


def test_changing_a_document_type_voids_the_confirmation(
    service: RendicionService, view: RendicionView
) -> None:
    """An older document that turns out to be a boleta brings the doubt back."""
    assert view.fecha_atencion is not None
    order = next(d for d in view.documents if not d.extraction.doc_type.is_payment)
    older = view.fecha_atencion - timedelta(days=30)
    service.edit(view.id, monto=28000)
    service.edit_document(order.id, DocumentEdit.build(fecha=older))
    service.confirm_date(view.id, view.fecha_atencion)

    service.edit_document(order.id, DocumentEdit.build(doc_type=DocType.BOLETA_ELECTRONICA))

    assert _doubt(service, view.id) == "hay una boleta con una fecha anterior"


def test_editing_a_document_elsewhere_voids_the_confirmation(
    service: RendicionService, view: RendicionView
) -> None:
    """Moving a boleta out, changing its fecha and moving it back is not what was confirmed."""
    assert view.fecha_atencion is not None
    order = next(d for d in view.documents if not d.extraction.doc_type.is_payment)
    service.edit_document(order.id, DocumentEdit.build(doc_type=DocType.BOLETA_ELECTRONICA))
    service.edit(view.id, monto=28000)
    fecha = service.repo.get_rendicion(view.id).fecha_atencion
    assert fecha is not None
    service.confirm_date(view.id, fecha)
    other = service.move_document(order.id, None)

    service.edit_document(order.id, DocumentEdit.build(fecha=fecha - timedelta(days=30)))
    service.move_document(order.id, view.id)

    assert other.id != view.id
    assert _doubt(service, view.id) == "hay una boleta con una fecha anterior"


def test_a_confirmation_without_its_documents_does_not_count(
    service: RendicionService, view: RendicionView
) -> None:
    """The first confirmations recorded only ids: they are asked again, and nothing breaks."""
    assert view.fecha_atencion is not None
    with service.repo.connect() as conn:
        conn.execute("UPDATE documents SET confidence = 0.5")
    detail = {"fecha": view.fecha_atencion.isoformat(), "document_ids": [1, 2]}

    service.repo.add_event(view.id, "fecha_confirmada", detail)

    assert [date_doubt(r) for r in service.repo.list_rendiciones()] == ["se leyó con dudas"]


def test_a_date_left_behind_by_the_documents_is_a_doubt(
    service: RendicionService, view: RendicionView
) -> None:
    """Typing the monto also freezes the fecha, which nobody typed; one typed is trusted."""
    assert view.fecha_atencion is not None
    boleta = next(d for d in view.documents if d.extraction.doc_type.is_payment)
    later = view.fecha_atencion + timedelta(days=30)
    service.edit(view.id, monto=28000)
    service.edit_document(boleta.id, DocumentEdit.build(fecha=later))
    left_behind = service.repo.get_rendicion(view.id)

    service.edit(view.id, fecha_atencion=view.fecha_atencion)

    assert left_behind.fecha_atencion == view.fecha_atencion
    assert date_doubt(left_behind) == "no coincide con los documentos"
    assert _doubt(service, view.id) is None


def test_recomputing_forgets_the_typed_date(service: RendicionService, view: RendicionView) -> None:
    """After recalcular, a later edit of only the monto does not make the fecha a typed one."""
    assert view.fecha_atencion is not None
    boleta = next(d for d in view.documents if d.extraction.doc_type.is_payment)
    service.edit(view.id, fecha_atencion=view.fecha_atencion - timedelta(days=1))
    service.recompute(view.id)
    service.edit(view.id, monto=28000)

    later = view.fecha_atencion + timedelta(days=30)
    service.edit_document(boleta.id, DocumentEdit.build(fecha=later))

    assert _doubt(service, view.id) == "no coincide con los documentos"


def test_moving_a_document_out_and_back_keeps_the_confirmation(
    service: RendicionService, view: RendicionView
) -> None:
    """The confirmation counts again once the documents are the ones it was given for."""
    assert view.fecha_atencion is not None
    order = next(d for d in view.documents if not d.extraction.doc_type.is_payment)
    with service.repo.connect() as conn:
        conn.execute("UPDATE documents SET confidence = 0.5")
    service.confirm_date(view.id, view.fecha_atencion)

    service.move_document(order.id, None)
    apart = _doubt(service, view.id)
    service.move_document(order.id, view.id)

    assert apart == "se leyó con dudas"
    assert _doubt(service, view.id) is None


def test_api_uses_the_usual_wait(
    client: TestClient,
    pdf_of: Callable[[str], bytes],
    service: RendicionService,
    mocker: MockerFixture,
) -> None:
    """With enough approvals the API suggests when to send it to Colmena."""
    _approvals(service.repo, [10] * 5)
    pdf = pdf_of("boleta_laboratorio")
    client.post("/api/uploads", files=[("files", ("b.pdf", pdf, "application/pdf"))])
    mocker.patch("rendiciones.deadlines.local_today", return_value=TODAY)

    url = "/api/rendiciones/6"
    deadline = client.patch(url, json={"fecha_atencion": "2026-12-01"}).json()["chubb_deadline"]

    assert (deadline["colmena_wait_days"], deadline["colmena_by"]) == (10, "2027-01-20")
    listed = client.get("/api/rendiciones").json()[0]["chubb_deadline"]
    assert listed["colmena_by"] == "2027-01-20"


def test_cli_status_says_what_to_check(
    service: RendicionService,
    settings: Settings,
    pdf_of: Callable[[str], bytes],
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`status` prints the doubt on a date and when to send it to Colmena."""
    _approvals(service.repo, [10] * 5)
    for index, fecha in enumerate(("2026-10-20", "2026-12-01"), start=1):
        service.ingest(io.BytesIO(pdf_of("boleta_laboratorio") + b"\n" * index), "b.pdf", None, "b")
        rid = service.repo.create_rendicion(confidence=1.0, reason="prueba")
        service.repo.set_document_rendicion(index, rid)
        service.edit(rid, fecha_atencion=date.fromisoformat(fecha))
    with service.repo.connect() as conn:
        conn.execute("UPDATE documents SET fecha = '2026-12-01', confidence = 0.5")
        conn.execute("UPDATE rendiciones SET chubb_submitted_at = '2026-11-02' WHERE id = 7")
    monkeypatch.setenv("RENDICIONES_DATA_DIR", str(settings.data_dir))
    mocker.patch("rendiciones.deadlines.local_today", return_value=TODAY)

    main(["status"])

    late, doubtful = [x for x in capsys.readouterr().out.splitlines() if x.startswith("#")]
    assert late.endswith("con lo que suele demorar Colmena, puede no alcanzar")
    assert "fecha dudosa: se leyó con dudas" in doubtful
    assert "enviar a Colmena a más tardar el 2027-01-20" in doubtful
    assert doubtful.endswith("ya tiene una solicitud en Chubb")


def test_cli_status_lists_the_deadlines(
    service: RendicionService,
    settings: Settings,
    pdf_of: Callable[[str], bytes],
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`status` prints the closest deadline first and the expired ones last."""
    for index, fecha in enumerate(("2026-10-01", "2026-12-01", "2026-10-20"), start=1):
        service.ingest(io.BytesIO(pdf_of("boleta_laboratorio") + b"\n" * index), "b.pdf", None, "b")
        rid = service.repo.create_rendicion(confidence=1.0, reason="prueba")
        service.repo.set_document_rendicion(index, rid)
        service.edit(rid, fecha_atencion=date.fromisoformat(fecha))
    monkeypatch.setenv("RENDICIONES_DATA_DIR", str(settings.data_dir))
    mocker.patch("rendiciones.deadlines.local_today", return_value=TODAY)

    main(["status"])

    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("#")]
    assert [line.split()[0] for line in lines] == ["#3", "#2", "#1"]
    assert "Quedan 9 días para Chubb · atención 2026-10-20" in lines[0]


def test_portal_receipts_do_not_make_a_date_doubtful(view: RendicionView) -> None:
    """Colmena's comprobante has its own date and is not the attention's."""
    boleta = view.documents[0]
    receipt = replace(
        boleta,
        id=98,
        role=DocRole.BONIFICACION_COLMENA,
        extraction=replace(boleta.extraction, fecha=date(2020, 1, 1)),
    )

    assert date_doubt(replace(view, documents=(*view.documents, receipt))) is None
