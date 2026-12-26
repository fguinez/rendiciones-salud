"""Yearly summary: buckets that always add up, exclusions, bank figures and response times."""

from __future__ import annotations

import itertools
import logging
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rendiciones.automation.fake import FakeColmenaClient, FakePortalClient
from rendiciones.bank.fake import PayingFakeBank
from rendiciones.bank.settings import BankSettings
from rendiciones.domain import (
    AmountReview,
    BankPaymentView,
    DocRole,
    DocType,
    DocumentView,
    Extraction,
    RendicionView,
    Status,
    TipoPrestacion,
)
from rendiciones.pipeline import Pipeline
from rendiciones.services import RendicionService
from rendiciones.summary import yearly_summary
from rendiciones.workflow import ABONADO, DEFAULT_WORKFLOW, NO_LLEGO, build

SENT = datetime(2026, 3, 10, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
ONLY_COLMENA = build([["colmena"]])
WITH_BANK = build([["colmena"], ["chubb", "abono_colmena"], ["abono_chubb"]])
BUCKETS = ("colmena", "chubb", "pendiente", "bolsillo")


def _boleta(
    doc_id: int,
    name: str | None = "CLÍNICA DEMO",
    rut: str | None = None,
    doc_type: DocType = DocType.BOLETA_ELECTRONICA,
    monto: int = 40_000,
) -> DocumentView:
    return DocumentView(
        id=doc_id,
        rendicion_id=1,
        sha256=str(doc_id),
        original_name=f"{doc_id}.pdf",
        folder="",
        path=Path(f"{doc_id}.pdf"),
        mime="application/pdf",
        size=1,
        role=DocRole.SOPORTE,
        extraction=Extraction(
            doc_type=doc_type,
            provider_name=name,
            provider_rut=rut,
            fecha=date(2026, 3, 1),
            monto=monto,
            folio=str(doc_id),
        ),
        created_at=SENT,
    )


def _rendicion(rid: int = 1, status: Status = Status.LISTA, **changes: Any) -> RendicionView:
    base = RendicionView(
        id=rid,
        status=status,
        tipo_prestacion=TipoPrestacion.CONSULTA_MEDICA,
        fecha_atencion=date(2026, 3, 1),
        monto=40_000,
        grouping_confidence=1.0,
        grouping_reason="",
        fields_locked=False,
        error_message=None,
        status_before_error=None,
        colmena_request_id=None,
        colmena_result=None,
        colmena_monto_bonificado=None,
        bonificacion_document_id=None,
        chubb_request_id=None,
        chubb_result=None,
        chubb_monto_reembolsado=None,
        created_at=SENT,
        updated_at=SENT,
        colmena_submitted_at=None,
        colmena_resolved_at=None,
        chubb_submitted_at=None,
        chubb_resolved_at=None,
        documents=(_boleta(rid),),
    )
    return replace(base, **changes)


def _payment(account: str, state: str = ABONADO, monto: int = 20_000, **changes: Any) -> Any:
    base = BankPaymentView(
        account=account,
        state=state,
        monto=monto,
        movement_key="k" if state == ABONADO else None,
        operation_id=None,
        movement_amount=monto,
        movement_date=date(2026, 3, 20) if state == ABONADO else None,
        updated_at=SENT + timedelta(days=30),
    )
    return {account: replace(base, **changes)}


def _summary(
    *items: RendicionView, workflow: Any = DEFAULT_WORKFLOW, year: int | None = 2026
) -> Any:
    return yearly_summary(items, workflow, 2026, year)


def _totals(row: dict[str, Any]) -> tuple[int, ...]:
    return tuple(row[key] for key in BUCKETS)


def _every_case() -> Iterator[RendicionView]:
    """Every status, status before an error, amounts (also absurd ones) and bank state."""
    states = [(s, None) for s in Status] + [(Status.ERROR, s) for s in Status if s != Status.ERROR]
    amounts = (None, 0, 1, 25_000, 90_000)
    payments: tuple[dict[str, BankPaymentView], ...] = (
        {},
        _payment("abono_colmena", monto=30_000),
        _payment("abono_chubb", NO_LLEGO),
    )
    cases = itertools.product(states, (None, 0, 1, 40_000), amounts, amounts, payments)
    for rid, ((status, before), monto, colmena, chubb, bank) in enumerate(cases, start=1):
        yield _rendicion(
            rid,
            status,
            status_before_error=before,
            monto=monto,
            colmena_monto_bonificado=colmena,
            chubb_monto_reembolsado=chubb,
            colmena_submitted_at=SENT,
            bank_payments=bank,
            tipo_prestacion=list(TipoPrestacion)[rid % 3] if rid % 4 else None,
            documents=(_boleta(rid, f"CENTRO MÉDICO EJEMPLO {rid % 5}"),),
        )


@pytest.mark.parametrize("workflow", [DEFAULT_WORKFLOW, ONLY_COLMENA, WITH_BANK])
def test_buckets_always_add_up(workflow: Any) -> None:
    """For every state and amount, alone and together, no peso is lost, repeated or negative."""
    cases = list(_every_case())

    results = [_summary(case, workflow=workflow) for case in cases]
    everything = _summary(*cases, workflow=workflow)

    for case, result in zip(cases, [*results], strict=True):
        total = result["total"]
        left_out = sum(len(ids) for ids in result["excluidas"].values())
        assert total["cantidad"] + left_out == 1
        assert total["gastado"] == (case.monto or 0) * total["cantidad"] == sum(_totals(total))
        assert min(_totals(total)) >= 0
        assert sum(result["pendiente"].values()) == total["pendiente"]
        assert sum(result["bolsillo"].values()) == total["bolsillo"]
    for key in ("gastado", "cantidad", *BUCKETS):
        expected = sum(r["total"][key] for r in results)
        assert everything["total"][key] == expected
        assert sum(row[key] for row in everything["por_tipo"]) == expected
        assert sum(row[key] for row in everything["por_prestador"]) == expected
    for insurer in everything["aseguradoras"]:
        seen = insurer["en_banco"] + insurer["no_llego"] + insurer["sin_confirmar"]
        assert seen == insurer["aprobado"] == everything["total"][insurer["account"]]


OLD = {"colmena_monto_bonificado": 25_000, "chubb_monto_reembolsado": 10_000}


@pytest.mark.parametrize(
    ("status", "before", "buckets", "reason"),
    [
        (Status.LISTA, None, (0, 0, 40_000, 0), "por_enviar"),
        (Status.COLMENA_ENVIADA, None, (0, 0, 40_000, 0), "en_revision"),
        (Status.COLMENA_APROBADA, None, (25_000, 0, 15_000, 0), "por_enviar"),
        (Status.COLMENA_RECHAZADA, None, (0, 0, 0, 40_000), "rechazada"),
        (Status.CHUBB_ENVIADA, None, (25_000, 0, 15_000, 0), "en_revision"),
        (Status.CHUBB_APROBADA, None, (25_000, 10_000, 0, 5_000), "no_cubierto"),
        (Status.CHUBB_RECHAZADA, None, (25_000, 0, 0, 15_000), "rechazada"),
        (Status.ERROR, None, (0, 0, 40_000, 0), "error"),
        (Status.ERROR, Status.LISTA, (0, 0, 40_000, 0), "error"),
        (Status.ERROR, Status.COLMENA_ENVIADA, (0, 0, 40_000, 0), "error"),
        (Status.ERROR, Status.COLMENA_APROBADA, (25_000, 0, 15_000, 0), "error"),
        (Status.ERROR, Status.CHUBB_ENVIADA, (25_000, 0, 15_000, 0), "error"),
        (Status.ERROR, Status.CHUBB_APROBADA, (25_000, 10_000, 0, 5_000), "no_cubierto"),
        (Status.ERROR, Status.COLMENA_RECHAZADA, (0, 0, 0, 40_000), "rechazada"),
    ],
)
def test_bucket_of_each_state(
    status: Status, before: Status | None, buckets: tuple[int, ...], reason: str
) -> None:
    """Each state has its bucket; amounts left by an earlier request are ignored."""
    result = _summary(_rendicion(status=status, status_before_error=before, **OLD))

    assert _totals(result["total"]) == buckets
    assert (result["pendiente"] | result["bolsillo"])[reason] == buckets[2] + buckets[3]


@pytest.mark.parametrize(
    ("changes", "group"),
    [
        ({"status": Status.BORRADOR}, "borrador"),
        ({"status": Status.ERROR, "status_before_error": Status.BORRADOR}, "borrador"),
        ({"status": Status.BORRADOR, "colmena_submitted_at": SENT, **OLD}, "reabierta"),
        ({"monto": None}, "sin_monto"),
        ({"fecha_atencion": None}, "sin_fecha"),
        ({"fecha_atencion": date(202, 3, 1)}, "sin_fecha"),
        ({"monto": 1, "amount_review": AmountReview(typed=True)}, "por_confirmar"),
    ],
)
def test_left_out_and_counted_apart(changes: dict[str, Any], group: str) -> None:
    """Drafts, re-opened drafts, unconfirmed or missing amounts and dates are only listed."""
    result = _summary(_rendicion(7, **changes))

    assert result["total"]["cantidad"] == 0
    assert {k: ids for k, ids in result["excluidas"].items() if ids} == {group: [7]}


def test_approval_without_amount_is_pending() -> None:
    """An approval whose amount was not reported never counts as money out of pocket."""
    item = _rendicion(status=Status.CHUBB_APROBADA, colmena_monto_bonificado=25_000)

    result = _summary(item)

    assert _totals(result["total"]) == (25_000, 0, 15_000, 0)
    assert result["pendiente"]["sin_informar"] == 15_000


def test_amount_of_an_earlier_request_is_not_reported() -> None:
    """Approved again by hand, without a new amount: the old one is not the current answer."""
    dates = {"colmena_submitted_at": SENT, "colmena_resolved_at": SENT - timedelta(days=5)}
    item = _rendicion(status=Status.CHUBB_RECHAZADA, **OLD, **dates)

    result = _summary(item)

    assert _totals(result["total"]) == (0, 0, 40_000, 0)
    assert result["pendiente"]["sin_informar"] == 40_000


def test_without_chubb_in_the_workflow_nothing_else_is_expected() -> None:
    """What Colmena left is out of pocket, labelled, only when Chubb is not in the workflow."""
    item = _rendicion(status=Status.COLMENA_APROBADA, colmena_monto_bonificado=25_000)

    result = _summary(item, workflow=ONLY_COLMENA)

    assert _totals(result["total"]) == (25_000, 0, 0, 15_000)
    assert result["bolsillo"]["sin_chubb"] == 15_000


@pytest.mark.parametrize(
    ("before", "buckets", "reason"),
    [
        (Status.COLMENA_APROBADA, (25_000, 0, 0, 15_000), "sin_chubb"),
        (Status.CHUBB_ENVIADA, (25_000, 0, 15_000, 0), "error"),
    ],
)
def test_error_after_the_final_answer_without_chubb(
    before: Status, buckets: tuple[int, ...], reason: str
) -> None:
    """Colmena's answer is final without Chubb, unless a request to Chubb was already sent."""
    item = _rendicion(status=Status.ERROR, status_before_error=before, **OLD)

    result = _summary(item, workflow=ONLY_COLMENA)

    assert _totals(result["total"]) == buckets
    assert (result["pendiente"] | result["bolsillo"])[reason] == 15_000


def test_excess_over_the_monto_is_reported_apart() -> None:
    """Approvals beyond the monto don't inflate any bucket."""
    amounts = {"colmena_monto_bonificado": 35_000, "chubb_monto_reembolsado": 10_000}

    result = _summary(_rendicion(3, Status.CHUBB_APROBADA, **amounts))

    assert _totals(result["total"]) == (35_000, 5_000, 0, 0)
    assert result["exceso"] == {"monto": 5_000, "ids": [3]}


@pytest.mark.parametrize(
    ("bank", "expected"),
    [
        ({}, (0, 0, 20_000)),
        (_payment("abono_colmena"), (20_000, 0, 0)),
        (_payment("abono_colmena", monto=23_000), (20_000, 0, 0)),
        (_payment("abono_colmena", NO_LLEGO), (0, 20_000, 0)),
        (_payment("abono_colmena", movement_date=date(2026, 3, 2)), (0, 0, 20_000)),
        (
            _payment("abono_colmena", movement_date=SENT.date(), updated_at=SENT - HOUR),
            (0, 0, 20_000),
        ),
        (_payment("abono_colmena", NO_LLEGO, updated_at=SENT - HOUR), (0, 0, 20_000)),
    ],
    ids=[
        "unchecked",
        "arrived",
        "with excedentes",
        "missing",
        "of an earlier request",
        "of an earlier request the same day",
        "missing from an earlier request the same day",
    ],
)
def test_approved_is_kept_apart_from_the_bank(bank: Any, expected: tuple[int, ...]) -> None:
    """The bank figures split the approved amount, without excedentes or older transfers."""
    item = _rendicion(
        status=Status.COLMENA_APROBADA,
        colmena_monto_bonificado=20_000,
        colmena_submitted_at=SENT,
        bank_payments=bank,
    )

    colmena = _summary(item, workflow=WITH_BANK)["aseguradoras"][0]

    assert colmena["aprobado"] == 20_000
    assert (colmena["en_banco"], colmena["no_llego"], colmena["sin_confirmar"]) == expected


def test_median_days_only_uses_answered_requests() -> None:
    """Pending requests, and answers older than the current request, don't enter the median."""

    def answered(rid: int, days: float, status: Status = Status.COLMENA_RECHAZADA) -> RendicionView:
        resolved = SENT + timedelta(days=days)
        return _rendicion(rid, status, colmena_submitted_at=SENT, colmena_resolved_at=resolved)

    items = [answered(1, 2), answered(2, 5), answered(3, 20), answered(4, -3)]
    items.append(answered(5, 90, Status.COLMENA_ENVIADA))

    colmena, chubb = _summary(*items)["aseguradoras"]

    assert (colmena["mediana_dias"], colmena["respuestas"]) == (5, 3)
    assert (chubb["mediana_dias"], chubb["respuestas"]) == (None, 0)


def test_groups_providers_by_rut_or_name() -> None:
    """A provider's boletas are one row even without RUT; mixed ones are not split by guess."""
    clinic, lab = "CLÍNICA DEMO", "LABORATORIO CLÍNICO DEMO SPA"
    doctor = _boleta(9, "Juan Ficticio", "15.555.555-6", DocType.ORDEN_MEDICA)
    documents = [
        (_boleta(1, clinic, "76.123.456-0"), doctor),
        (_boleta(2, "Clínica  Demo"),),
        (_boleta(3, clinic, "76.123.456-0", monto=20_000), _boleta(4, lab, monto=20_000)),
        (_boleta(5, None),),
    ]
    items = [_rendicion(i, Status.COLMENA_ENVIADA, documents=d) for i, d in enumerate(documents, 1)]

    rows = _summary(*items)["por_prestador"]

    found = {(r["nombre"], r["rut"], r["varios"], r["cantidad"]) for r in rows}
    assert found == {
        (clinic, "76.123.456-0", False, 2),
        (None, None, True, 1),
        (None, None, False, 1),
    }


def test_year_is_the_one_of_the_attention() -> None:
    """A December attention sent and answered in the next year stays in its own year."""
    december = _rendicion(1, Status.COLMENA_ENVIADA, fecha_atencion=date(2025, 12, 31))
    january = _rendicion(2, fecha_atencion=date(2026, 1, 1), monto=28_000)

    by_year = {
        y: _summary(december, january, year=y)["total"]["gastado"] for y in (2024, 2025, 2026)
    }

    assert by_year == {2024: 0, 2025: 40_000, 2026: 28_000}


@pytest.mark.parametrize(
    ("years", "expected"), [([], 2026), ([2024, 2026], 2026), ([2023, 2024], 2024)]
)
def test_default_year(years: list[int], expected: int) -> None:
    """This year when it has rendiciones or nothing does, else the latest year with some."""
    items = [_rendicion(i, fecha_atencion=date(y, 5, 1)) for i, y in enumerate(years, 1)]

    result = _summary(*items, year=None)

    assert (result["year"], result["years"]) == (expected, sorted(years, reverse=True))


def test_api_without_data(client: TestClient) -> None:
    """With an empty database the endpoint answers zeros for the current year."""
    body = client.get("/api/summary").json()

    assert (body["year"], body["years"]) == (date.today().year, [])
    assert set(body["total"].values()) == {0}


@pytest.mark.parametrize("year", ["0", "10000", "abc"])
def test_api_rejects_an_impossible_year(client: TestClient, year: str) -> None:
    """A year out of range is a validation error."""
    assert client.get(f"/api/summary?year={year}").status_code == 422


def test_api_after_a_fake_pass(
    client: TestClient,
    service: RendicionService,
    lista_rendicion: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fake pass ends with both insurers' amounts seen in the bank and nothing logged."""
    bank = PayingFakeBank(service.repo, BankSettings())
    pipeline = Pipeline(
        service, FakeColmenaClient(), FakePortalClient("chubb"), workflow=WITH_BANK, bank=bank
    )
    pipeline.run_once()
    view = service.repo.get_rendicion(lista_rendicion)
    assert view.fecha_atencion is not None
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="rendiciones"):
        body = client.get(f"/api/summary?year={view.fecha_atencion.year}").json()

    total = body["total"]
    assert (total["gastado"], total["colmena"]) == (view.monto, view.colmena_monto_bonificado)
    assert (total["pendiente"], sum(_totals(total))) == (0, view.monto)
    assert [a["en_banco"] for a in body["aseguradoras"]] == [total["colmena"], total["chubb"]]
    assert [r for r in caplog.records if r.name.startswith("rendiciones")] == []
