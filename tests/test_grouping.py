"""Tests for grouping documents into rendiciones."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from rendiciones.domain import DocType, TipoPrestacion
from rendiciones.grouping import (
    AMBIGUOUS_CONFIDENCE,
    SINGLE_DOC_CONFIDENCE,
    GroupItem,
    group_items,
    may_sum_boletas,
    summarize,
)

PATIENT = "11111111-1"
OTHER_PATIENT = "15555555-6"
LAB = "76123456-0"
CLINIC = "77654321-7"
THERAPIST = "22333444-K"


def boleta(doc_id: int, **kwargs: Any) -> GroupItem:
    """A boleta electrónica item with sensible synthetic defaults."""
    defaults: dict[str, Any] = {
        "doc_type": DocType.BOLETA_ELECTRONICA,
        "provider_rut": LAB,
        "patient_rut": PATIENT,
        "fecha": date(2026, 10, 3),
    }
    defaults.update(kwargs)
    return GroupItem(doc_id=doc_id, **defaults)


def test_same_folio_groups_together() -> None:
    """A boleta and the comprobante that cites its folio form one group."""
    items = [
        boleta(1, folio="981"),
        GroupItem(
            doc_id=2,
            doc_type=DocType.COMPROBANTE_BONIFICACION,
            folio="981",
            provider_rut=LAB,
            fecha=date(2026, 10, 10),
        ),
    ]

    groups = group_items(items)

    assert len(groups) == 1
    assert groups[0].doc_ids == [1, 2]
    assert groups[0].confidence == 0.95
    assert groups[0].reason == "mismo folio"


def test_same_provider_and_date_groups_together() -> None:
    """Two documents from the same provider on the same date are grouped."""
    items = [
        boleta(1, folio="10"),
        GroupItem(
            doc_id=2, doc_type=DocType.INFORME_EXAMEN, provider_rut=LAB, fecha=date(2026, 10, 3)
        ),
    ]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1, 2]]
    assert "mismo prestador y fecha" in groups[0].reason


def test_two_boletas_with_different_folios_stay_apart() -> None:
    """Same provider and date but different payment folios are separate rendiciones."""
    items = [boleta(1, folio="10"), boleta(2, folio="11")]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1], [2]]
    assert all(g.confidence == SINGLE_DOC_CONFIDENCE for g in groups)


def test_folder_hint_groups_unrelated_documents() -> None:
    """Documents uploaded in the same sub-folder are grouped with lower confidence."""
    items = [
        boleta(1, folder="consulta-octubre", folio="10"),
        GroupItem(
            doc_id=2,
            doc_type=DocType.OTRO,
            folder="consulta-octubre",
            fecha=date(2026, 10, 20),
        ),
    ]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1, 2]]
    assert groups[0].reason == "misma carpeta"
    assert groups[0].confidence == 0.75


@pytest.mark.parametrize(
    "other",
    [
        GroupItem(doc_id=2, doc_type=DocType.OTRO, folder="f", patient_rut=OTHER_PATIENT),
        GroupItem(doc_id=2, doc_type=DocType.OTRO, folder="f", fecha=date(2027, 3, 1)),
    ],
    ids=["different-patient", "too-far-apart"],
)
def test_folder_hint_respects_conflicts(other: GroupItem) -> None:
    """The folder hint does not join different patients or distant dates."""
    items = [boleta(1, folder="f", folio="10"), other]

    groups = group_items(items)

    assert len(groups) == 2


def honorarios(doc_id: int, day: int, **kwargs: Any) -> GroupItem:
    """A weekly boleta de honorarios from the same therapist, uploaded in one folder."""
    defaults: dict[str, Any] = {
        "doc_type": DocType.BOLETA_HONORARIOS,
        "folder": "terapia",
        "provider_rut": THERAPIST,
        "fecha": date(2026, 1, day),
        "monto": 40000,
        "tipo_prestacion": TipoPrestacion.OTROS_PROFESIONALES,
    }
    defaults.update(kwargs)
    return GroupItem(doc_id=doc_id, **defaults)


@pytest.mark.parametrize(
    "items",
    [
        [honorarios(i, day, folio=str(100 + i)) for i, day in enumerate([5, 12, 19, 26], 1)],
        [honorarios(i, day) for i, day in enumerate([5, 12, 19, 26], 1)],
        [
            honorarios(i, day, folio=str(100 + i), provider_rut=None, patient_rut=None)
            for i, day in enumerate([5, 12, 19, 26], 1)
        ],
    ],
    ids=["different-folios", "missing-folios", "missing-ruts"],
)
def test_weekly_boletas_in_same_folder_stay_apart(items: list[GroupItem]) -> None:
    """Each boleta de honorarios is its own rendición, even within one uploaded folder."""
    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1], [2], [3], [4]]


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        (honorarios(2, 5, folio="900"), [[1, 2]]),
        (honorarios(2, 12, folio="900"), [[1, 2]]),
        (honorarios(2, 12), [[1], [2]]),
    ],
    ids=["one-folio-same-date", "one-folio-other-date", "no-folios-other-dates"],
)
def test_boleta_dates_compared_only_without_folios(
    second: GroupItem, expected: list[list[int]]
) -> None:
    """A boleta photo without folio stays with its SII PDF; dates split only folio-less ones."""
    items = [honorarios(1, 5), second]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == expected


def test_folder_document_does_not_bridge_two_boletas() -> None:
    """A non-payment document in the folder joins one boleta without merging the others."""
    items = [
        honorarios(1, 5, folio="101"),
        honorarios(2, 12, folio="102"),
        GroupItem(doc_id=3, doc_type=DocType.OTRO, folder="terapia", fecha=date(2026, 1, 8)),
    ]

    groups = group_items(items)

    assert len(groups) == 2
    assert sorted(len(g.doc_ids) for g in groups) == [1, 2]


def test_weekly_boletas_keep_their_own_orden_medica() -> None:
    """An orden médica still joins its boleta while the other weekly boletas stay apart."""
    items = [
        honorarios(1, 5, folio="101"),
        honorarios(2, 12, folio="102"),
        GroupItem(
            doc_id=3,
            doc_type=DocType.ORDEN_MEDICA,
            folder="terapia",
            provider_rut=THERAPIST,
            fecha=date(2026, 1, 5),
        ),
        honorarios(4, 12, folio="102", folder="otra-carpeta"),
    ]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1, 3], [2, 4]]


def test_support_document_joins_nearest_boleta() -> None:
    """An orden médica within a few days is attached to the closest boleta."""
    items = [
        boleta(1, folio="10", fecha=date(2026, 10, 3)),
        boleta(2, folio="11", fecha=date(2026, 10, 20), provider_rut=CLINIC),
        GroupItem(
            doc_id=3,
            doc_type=DocType.ORDEN_MEDICA,
            provider_rut=CLINIC,
            patient_rut=PATIENT,
            fecha=date(2026, 10, 1),
        ),
    ]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1, 3], [2]]
    assert groups[0].reason == "orden/receta con boleta"


def test_documents_of_different_patients_never_group() -> None:
    """Even with the same folio, different patients are kept apart."""
    items = [boleta(1, folio="981"), boleta(2, folio="981", patient_rut=OTHER_PATIENT)]

    groups = group_items(items)

    assert len(groups) == 2


def test_existing_rendiciones_are_not_merged() -> None:
    """A new document can join one existing rendición but never merge two of them."""
    items = [
        boleta(1, folio="981", rendicion_id=10),
        GroupItem(doc_id=2, doc_type=DocType.OTRO, folio="981", rendicion_id=20),
        GroupItem(doc_id=3, doc_type=DocType.COMPROBANTE_BONIFICACION, folio="981"),
    ]

    groups = group_items(items)

    assert len(groups) == 2
    joined = next(g for g in groups if 3 in g.doc_ids)
    assert joined.rendicion_id in {10, 20}


def test_summarize_prefers_payments() -> None:
    """Summary uses boleta dates/amounts (deduplicated by folio) and weighted tipo votes."""
    items = [
        boleta(1, folio="10", monto=24000, tipo_prestacion=TipoPrestacion.EXAMENES_LABORATORIO),
        boleta(2, folio="10", monto=24000),
        boleta(3, folio="11", monto=6000, fecha=date(2026, 10, 2)),
        GroupItem(
            doc_id=4,
            doc_type=DocType.ORDEN_MEDICA,
            fecha=date(2026, 9, 1),
            tipo_prestacion=TipoPrestacion.CONSULTA_MEDICA,
        ),
    ]

    summary = summarize(items)

    assert summary.monto == 30000
    assert summary.fecha_atencion == date(2026, 10, 2)
    assert summary.tipo_prestacion == TipoPrestacion.EXAMENES_LABORATORIO


def test_summarize_ignores_portal_documents() -> None:
    """Comprobantes and Chubb documents do not affect the rendición summary."""
    items = [
        GroupItem(doc_id=1, doc_type=DocType.COMPROBANTE_BONIFICACION, monto=99999),
        GroupItem(doc_id=2, doc_type=DocType.PROGRAMA_MEDICO, monto=5000),
    ]

    summary = summarize(items)

    assert summary.monto == 5000


@pytest.mark.parametrize("ruts", [(LAB, None), (None, LAB), (None, None), (LAB, LAB)])
def test_summarize_counts_copies_of_one_boleta_once(ruts: tuple[str | None, str | None]) -> None:
    """Copies with the same folio add their amount once, even if one lacks the provider RUT."""
    items = [
        boleta(i, folio="4501", provider_rut=rut, monto=28000) for i, rut in enumerate(ruts, 1)
    ]

    summary = summarize(items)

    assert summary.monto == 28000


def test_copy_without_rut_does_not_bridge_two_providers() -> None:
    """The same folio from two providers is two boletas, whatever a copy without RUT says."""
    items = [
        boleta(1, folio="4501", monto=28000),
        boleta(2, folio="4501", monto=28000, provider_rut=None),
        boleta(3, folio="4501", monto=40000, provider_rut=CLINIC),
    ]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1, 2], [3]]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"folio": "4501"}, {}),
        ({}, {}),
        ({"folio": "4501", "folder": "f"}, {"folder": "f", "fecha": date(2026, 10, 5)}),
        ({"folio": "4501", "monto": 28000}, {"folio": "4501", "monto": 40000}),
        (
            {"folio": "4501", "monto": 28000},
            {"folio": "4501", "monto": 28000, "fecha": date(2026, 10, 10)},
        ),
    ],
    ids=[
        "one-folio-missing",
        "both-folios-missing",
        "linked-by-folder",
        "amounts-disagree",
        "dates-disagree",
    ],
)
def test_ambiguous_boletas_are_left_for_review(
    first: dict[str, Any], second: dict[str, Any]
) -> None:
    """A group whose total depends on a guess gets a confidence below the review threshold."""
    items = [boleta(1, **first), boleta(2, **second)]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1, 2]]
    assert groups[0].confidence == AMBIGUOUS_CONFIDENCE
    assert "revisa" in groups[0].reason


def test_same_folio_with_other_date_and_amount_stays_apart() -> None:
    """Two boletas whose folio was misread as the same number are not merged."""
    items = [
        boleta(1, folio="1234", monto=28000),
        boleta(2, folio="1234", monto=40000, fecha=date(2026, 10, 10)),
    ]

    groups = group_items(items)

    assert [g.doc_ids for g in groups] == [[1], [2]]


def test_support_document_does_not_bridge_two_patients() -> None:
    """An orden without patient RUT cannot join the boletas of two different patients."""
    items = [
        boleta(1, folio="4501", monto=28000),
        boleta(2, folio="4501", monto=28000, patient_rut=OTHER_PATIENT),
        GroupItem(
            doc_id=3, doc_type=DocType.ORDEN_MEDICA, provider_rut=LAB, fecha=date(2026, 10, 3)
        ),
    ]

    groups = group_items(items)

    assert len(groups) == 2


@pytest.mark.parametrize(
    ("boletas", "monto", "expected"),
    [
        ([{"monto": 28000}, {"monto": 28000}], 56000, True),
        ([{"monto": 28000, "folio": "4501"}, {"monto": 40000}], 68000, True),
        ([{"monto": 28000}, {"monto": 40000}], 40000, False),
        ([{"monto": 28000}, {"monto": 28000}], None, False),
        ([{"monto": 28000}, {"monto": None}], 28000, False),
        ([{"monto": 28000}], 28000, False),
        ([{"monto": 28000, "folio": "4501"}, {"monto": 40000, "folio": "4502"}], 68000, False),
        ([{"monto": 28000}, {"monto": 28000, "fecha": date(2026, 10, 9)}], 56000, False),
    ],
    ids=[
        "no folios",
        "one folio",
        "monto of one boleta",
        "no monto",
        "one unread monto",
        "lone boleta",
        "different folios",
        "different dates",
    ],
)
def test_may_sum_boletas(boletas: list[dict[str, Any]], monto: int | None, expected: bool) -> None:
    """Only a monto above every boleta, with a pair that cannot be told apart, is doubtful."""
    items = [boleta(i, **fields) for i, fields in enumerate(boletas, start=1)]

    assert may_sum_boletas(items, monto) is expected
