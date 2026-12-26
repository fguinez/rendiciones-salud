"""Yearly summary: what was spent, what each insurer covered, what is pending or was not covered.

Pure functions over ``RendicionView``. Every counted rendición splits its monto into four
buckets (Colmena, Chubb, pending, out of pocket) that always add up to it.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from statistics import median
from typing import Any

from rendiciones.domain import BankPaymentView, RendicionView, Status
from rendiciones.services import amount_needs_confirmation
from rendiciones.workflow import ABONADO, ACCOUNTS, NO_LLEGO, NodeState, Workflow

INSURERS = ("colmena", "chubb")
MIN_YEAR = 1900  # an earlier attention date is a typo
DECIDED = frozenset({NodeState.APROBADA, NodeState.RECHAZADA})


class Reason(StrEnum):
    """Why part of a monto was not covered by an insurer."""

    POR_ENVIAR = "por_enviar"
    EN_REVISION = "en_revision"
    ERROR = "error"
    SIN_INFORMAR = "sin_informar"
    NO_CUBIERTO = "no_cubierto"
    RECHAZADA = "rechazada"
    SIN_CHUBB = "sin_chubb"


PENDING = frozenset({Reason.POR_ENVIAR, Reason.EN_REVISION, Reason.ERROR, Reason.SIN_INFORMAR})


class Exclusion(StrEnum):
    """Why a rendición stays out of the totals."""

    SIN_FECHA = "sin_fecha"
    BORRADOR = "borrador"
    REABIERTA = "reabierta"
    POR_CONFIRMAR = "por_confirmar"
    SIN_MONTO = "sin_monto"


@dataclass(frozen=True)
class Split:
    """One monto divided among the insurers; ``rest`` is what they did not cover, and why.

    ``excess`` is what they approved beyond the monto: it belongs to no bucket.
    """

    monto: int
    colmena: int
    chubb: int
    rest: int
    reason: Reason
    excess: int = 0


@dataclass
class Buckets:
    """Totals of a group of rendiciones: the last four add up to ``gastado``."""

    cantidad: int = 0
    gastado: int = 0
    colmena: int = 0
    chubb: int = 0
    pendiente: int = 0
    bolsillo: int = 0

    def add(self, split: Split) -> None:
        """Count one more rendición."""
        self.cantidad += 1
        self.gastado += split.monto
        self.colmena += split.colmena
        self.chubb += split.chubb
        if split.reason in PENDING:
            self.pendiente += split.rest
        else:
            self.bolsillo += split.rest


@dataclass
class InsurerTotals:
    """What an insurer approved, how much of it was seen in the bank, and its response times."""

    aprobado: int = 0
    en_banco: int = 0
    no_llego: int = 0
    sin_confirmar: int = 0
    dias: list[float] = field(default_factory=list)


def _effective_status(rendicion: RendicionView) -> Status:
    if rendicion.status == Status.ERROR and rendicion.status_before_error is not None:
        return rendicion.status_before_error
    return rendicion.status


def _year(rendicion: RendicionView) -> int | None:
    fecha = rendicion.fecha_atencion
    return fecha.year if fecha is not None and fecha.year >= MIN_YEAR else None


def exclusion(rendicion: RendicionView) -> Exclusion | None:
    """Why ``rendicion`` stays out of the totals (None when it counts)."""
    if _year(rendicion) is None:
        return Exclusion.SIN_FECHA
    if _effective_status(rendicion) == Status.BORRADOR:
        sent = rendicion.colmena_submitted_at is not None
        return Exclusion.REABIERTA if sent else Exclusion.BORRADOR
    if rendicion.monto is None:
        return Exclusion.SIN_MONTO
    if amount_needs_confirmation(rendicion):
        return Exclusion.POR_CONFIRMAR
    return None


def _reported(insurer: str, rendicion: RendicionView) -> int | None:
    """The amount in the answer to the current request; None when missing or from an older one."""
    spec = ACCOUNTS[insurer]
    submitted, resolved = spec.submitted_at(rendicion), spec.resolved_at(rendicion)
    if submitted is not None and resolved is not None and resolved < submitted:
        return None
    return spec.monto(rendicion)


def _reason(rendicion: RendicionView, workflow: Workflow) -> Reason:
    """Where the part no insurer covered stands, from the furthest account reached."""
    colmena, chubb = (ACCOUNTS[key].state_of(rendicion) for key in INSURERS)
    if _effective_status(rendicion) == Status.COLMENA_APROBADA and not workflow.includes("chubb"):
        chubb = NodeState.POR_ENVIAR  # Colmena's answer was the final one, even after an error
    if NodeState.ERROR in (colmena, chubb):
        return Reason.ERROR
    if colmena == NodeState.RECHAZADA:
        return Reason.RECHAZADA
    current = chubb if colmena == NodeState.APROBADA else colmena
    if current == NodeState.EN_REVISION:
        return Reason.EN_REVISION
    waiting_for = "chubb" if colmena == NodeState.APROBADA else "colmena"
    if current == NodeState.POR_ENVIAR and workflow.includes(waiting_for):
        return Reason.POR_ENVIAR
    for state, key in ((colmena, "colmena"), (chubb, "chubb")):
        if state == NodeState.APROBADA and _reported(key, rendicion) is None:
            return Reason.SIN_INFORMAR
    if current == NodeState.POR_ENVIAR:
        return Reason.SIN_CHUBB
    return Reason.RECHAZADA if current == NodeState.RECHAZADA else Reason.NO_CUBIERTO


def _approved(insurer: str, rendicion: RendicionView) -> int:
    """What ``insurer`` approved for the current request; earlier requests don't count."""
    if ACCOUNTS[insurer].state_of(rendicion) != NodeState.APROBADA:
        return 0
    return max(_reported(insurer, rendicion) or 0, 0)


def split(rendicion: RendicionView, workflow: Workflow) -> Split:
    """Divide the monto of a counted rendición."""
    monto = max(rendicion.monto or 0, 0)
    approved = {key: _approved(key, rendicion) for key in INSURERS}
    colmena = min(approved["colmena"], monto)
    chubb = min(approved["chubb"], monto - colmena)
    return Split(
        monto=monto,
        colmena=colmena,
        chubb=chubb,
        rest=monto - colmena - chubb,
        reason=_reason(rendicion, workflow),
        excess=sum(approved.values()) - colmena - chubb,
    )


def _current_payment(insurer: str, rendicion: RendicionView) -> BankPaymentView | None:
    """The bank check of the current request; one left by an earlier request is ignored."""
    payment = rendicion.bank_payments.get(f"abono_{insurer}")
    submitted = ACCOUNTS[insurer].submitted_at(rendicion)
    if payment is None or submitted is None:
        return payment
    moved = payment.movement_date
    earlier = payment.updated_at < submitted or (moved is not None and moved < submitted.date())
    return None if earlier else payment


def _add_insurer(
    totals: InsurerTotals, insurer: str, rendicion: RendicionView, approved: int
) -> None:
    payment = _current_payment(insurer, rendicion)
    arrived = min(payment.monto, approved) if payment and payment.state == ABONADO else 0
    missing = approved if payment and payment.state == NO_LLEGO else 0
    totals.aprobado += approved
    totals.en_banco += arrived
    totals.no_llego += missing
    totals.sin_confirmar += approved - arrived - missing
    days = _response_days(insurer, rendicion)
    if days is not None:
        totals.dias.append(days)


def _response_days(insurer: str, rendicion: RendicionView) -> float | None:
    spec = ACCOUNTS[insurer]
    submitted: datetime | None = spec.submitted_at(rendicion)
    resolved: datetime | None = spec.resolved_at(rendicion)
    if spec.state_of(rendicion) not in DECIDED or submitted is None or resolved is None:
        return None
    return (resolved - submitted).total_seconds() / 86400 if resolved >= submitted else None


Provider = tuple[str | None, str | None]


def _providers(rendicion: RendicionView) -> set[Provider]:
    """Distinct (name, RUT) of the boletas, or of the other documents when they name none."""
    docs = rendicion.support_documents
    for group in ([d for d in docs if d.extraction.doc_type.is_payment], docs):
        found = {
            (d.extraction.provider_name, d.extraction.provider_rut)
            for d in group
            if _fold(d.extraction.provider_name) or d.extraction.provider_rut
        }
        if found:
            return found
    return set()


def _fold(name: str | None) -> str:
    return " ".join((name or "").split()).casefold()


def _by_provider(counted: Sequence[tuple[RendicionView, Split]]) -> list[dict[str, Any]]:
    """Buckets per provider: same RUT, or same name when a document lacks the RUT."""
    providers = {r.id: _providers(r) for r, _ in counted}
    ruts: dict[str, set[str]] = defaultdict(set)
    for name, rut in (p for found in providers.values() for p in found):
        if name and rut:
            ruts[_fold(name)].add(rut)

    def key_of(provider: Provider) -> str:
        name, rut = provider
        known = ruts[_fold(name)] if name else set()
        return rut or (next(iter(known)) if len(known) == 1 else _fold(name))

    groups: dict[tuple[str, ...], Buckets] = defaultdict(Buckets)
    names: dict[str, Counter[str]] = defaultdict(Counter)
    known_ruts: dict[str, str] = {}
    for rendicion, part in counted:
        found = providers[rendicion.id]
        keys = sorted({key_of(p) for p in found})
        groups[tuple(keys) if len(keys) < 2 else ("", "")].add(part)
        for provider in found:
            name, rut = provider
            key = key_of(provider)
            if name:
                names[key][name] += 1
            if rut:
                known_ruts[key] = rut
    rows = []
    for keys, buckets in groups.items():
        key = keys[0] if len(keys) == 1 else ""
        best = sorted(names[key].items(), key=lambda item: (-item[1], item[0])) if key else []
        rows.append(
            {
                "nombre": best[0][0] if best else None,
                "rut": known_ruts.get(key),
                "varios": len(keys) > 1,
                **asdict(buckets),
            }
        )
    return sorted(rows, key=lambda r: (-r["gastado"], r["nombre"] or "", r["rut"] or ""))


def _by_tipo(counted: Sequence[tuple[RendicionView, Split]]) -> list[dict[str, Any]]:
    groups: dict[str | None, Buckets] = defaultdict(Buckets)
    for rendicion, part in counted:
        tipo = rendicion.tipo_prestacion
        groups[tipo.value if tipo else None].add(part)
    rows = [{"tipo": tipo, **asdict(buckets)} for tipo, buckets in groups.items()]
    return sorted(rows, key=lambda r: (-r["gastado"], r["tipo"] or ""))


def yearly_summary(
    rendiciones: Iterable[RendicionView],
    workflow: Workflow,
    current_year: int,
    year: int | None = None,
) -> dict[str, Any]:
    """Summary of the rendiciones attended in ``year``, as JSON-ready data.

    Without ``year``: ``current_year`` when it has rendiciones, else the latest one that does.
    Those without a valid date belong to no year, so they are reported in every summary.
    """
    items = sorted(rendiciones, key=lambda r: r.id)
    years = sorted({y for y in map(_year, items) if y is not None}, reverse=True)
    if year is None:
        year = current_year if current_year in years or not years else years[0]

    excluded: dict[str, list[int]] = {reason.value: [] for reason in Exclusion}
    counted: list[tuple[RendicionView, Split]] = []
    total = Buckets()
    reasons: dict[Reason, int] = dict.fromkeys(Reason, 0)
    insurers = {key: InsurerTotals() for key in INSURERS}
    excess_ids: list[int] = []
    excess = 0
    for rendicion in items:
        if _year(rendicion) not in (None, year):
            continue
        why_not = exclusion(rendicion)
        if why_not is not None:
            excluded[why_not.value].append(rendicion.id)
            continue
        part = split(rendicion, workflow)
        counted.append((rendicion, part))
        total.add(part)
        reasons[part.reason] += part.rest
        _add_insurer(insurers["colmena"], "colmena", rendicion, part.colmena)
        _add_insurer(insurers["chubb"], "chubb", rendicion, part.chubb)
        if part.excess:
            excess += part.excess
            excess_ids.append(rendicion.id)

    return {
        "year": year,
        "years": years,
        "total": asdict(total),
        "pendiente": {r.value: reasons[r] for r in Reason if r in PENDING},
        "bolsillo": {r.value: reasons[r] for r in Reason if r not in PENDING},
        "aseguradoras": [
            {
                "account": key,
                "label": ACCOUNTS[key].label,
                "aprobado": t.aprobado,
                "en_banco": t.en_banco,
                "no_llego": t.no_llego,
                "sin_confirmar": t.sin_confirmar,
                "verifica_banco": workflow.includes(f"abono_{key}"),
                "respuestas": len(t.dias),
                "mediana_dias": round(median(t.dias), 1) if t.dias else None,
            }
            for key, t in insurers.items()
        ],
        "por_tipo": _by_tipo(counted),
        "por_prestador": _by_provider(counted),
        "excluidas": excluded,
        "exceso": {"monto": excess, "ids": excess_ids},
    }
