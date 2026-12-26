"""Group documents that belong to the same medical attention into rendiciones."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from itertools import combinations

from rendiciones.domain import PAYMENT_TYPES, SUPPORT_TYPES, DocType, TipoPrestacion

SUPPORT_MAX_DAYS = 3
FOLDER_MAX_DAYS = 45
SINGLE_DOC_CONFIDENCE = 0.6
AMBIGUOUS_CONFIDENCE = 0.6  # below the UI's review threshold


@dataclass(frozen=True)
class GroupItem:
    """Grouping features of one document."""

    doc_id: int
    doc_type: DocType
    folder: str = ""
    folio: str | None = None
    provider_rut: str | None = None
    patient_rut: str | None = None
    fecha: date | None = None
    monto: int | None = None
    tipo_prestacion: TipoPrestacion | None = None
    rendicion_id: int | None = None  # already assigned (existing borrador)
    shared: bool = False  # an orden médica of several rendiciones


@dataclass
class Group:
    """A proposed rendición."""

    doc_ids: list[int]
    confidence: float
    reasons: list[str] = field(default_factory=list)
    rendicion_id: int | None = None

    @property
    def reason(self) -> str:
        """Human-readable explanation (Spanish)."""
        return "; ".join(dict.fromkeys(self.reasons)) or "documento único"


@dataclass(frozen=True)
class _Link:
    a: int
    b: int
    confidence: float
    reason: str


class _UnionFind:
    def __init__(self, ids: list[int]) -> None:
        self.parent = {i: i for i in ids}

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _days(a: date | None, b: date | None) -> int | None:
    return abs((a - b).days) if a and b else None


def _patients_compatible(a: GroupItem, b: GroupItem) -> bool:
    return a.patient_rut is None or b.patient_rut is None or a.patient_rut == b.patient_rut


def _folder_conflict(a: GroupItem, b: GroupItem) -> bool:
    days = _days(a.fecha, b.fecha)
    if days is not None and days > FOLDER_MAX_DAYS:
        return True
    return not _patients_compatible(a, b)


def _links(items: list[GroupItem]) -> list[_Link]:
    links: list[_Link] = []
    for i, a in enumerate(items):
        for b in items[i + 1 :]:
            if not _patients_compatible(a, b):
                continue
            same_provider = bool(a.provider_rut and a.provider_rut == b.provider_rut)
            if a.folio and a.folio == b.folio:
                providers_ok = (
                    a.provider_rut is None
                    or b.provider_rut is None
                    or same_provider
                    or not (a.doc_type in PAYMENT_TYPES and b.doc_type in PAYMENT_TYPES)
                )
                if providers_ok:
                    links.append(_Link(a.doc_id, b.doc_id, 0.95, "mismo folio"))
                    continue
            if same_provider and a.fecha and a.fecha == b.fecha:
                links.append(_Link(a.doc_id, b.doc_id, 0.85, "mismo prestador y fecha"))
                continue
            if a.folder and a.folder == b.folder and not _folder_conflict(a, b):
                links.append(_Link(a.doc_id, b.doc_id, 0.75, "misma carpeta"))
    links.extend(_support_links(items))
    return links


def _support_links(items: list[GroupItem]) -> list[_Link]:
    """Attach each orden/receta/informe/programa to the nearest boleta by date."""
    links: list[_Link] = []
    payments = [p for p in items if p.doc_type in PAYMENT_TYPES and p.fecha]
    for support in items:
        if support.doc_type not in SUPPORT_TYPES or support.fecha is None:
            continue
        candidates: list[tuple[int, int, GroupItem]] = []
        for pay in payments:
            days = _days(support.fecha, pay.fecha)
            if days is None or days > SUPPORT_MAX_DAYS or not _patients_compatible(support, pay):
                continue
            provider_penalty = 0 if support.provider_rut == pay.provider_rut else 1
            candidates.append((provider_penalty, days, pay))
        if candidates:
            _, days, best = min(candidates, key=lambda c: (c[0], c[1], c[2].doc_id))
            confidence = 0.7 if days == 0 else 0.6
            links.append(_Link(support.doc_id, best.doc_id, confidence, "orden/receta con boleta"))
    return links


def _distinct_payments(a: GroupItem, b: GroupItem) -> bool:
    """True when two payment documents prove different services (folio, else date).

    Folios are numbered per provider, and an equal folio with both another date and another
    amount is a misread one.
    """
    if a.doc_type not in PAYMENT_TYPES or b.doc_type not in PAYMENT_TYPES:
        return False
    if not _patients_compatible(a, b):
        return True
    other_date = bool(a.fecha and b.fecha and a.fecha != b.fecha)
    if a.folio and b.folio:
        other_provider = bool(
            a.provider_rut and b.provider_rut and a.provider_rut != b.provider_rut
        )
        misread = other_date and _different_amounts(a, b)
        return a.folio != b.folio or other_provider or misread
    if a.folio or b.folio:
        return False
    return other_date


def _different_amounts(a: GroupItem, b: GroupItem) -> bool:
    return bool(a.monto and b.monto and a.monto != b.monto)


def _same_payment(a: GroupItem, b: GroupItem) -> bool:
    """True when two payment documents are copies of one boleta; either may lack its RUT."""
    return bool(a.folio and a.folio == b.folio and not _distinct_payments(a, b))


def _ambiguity(members: list[GroupItem]) -> str | None:
    """Why the total of a group cannot be trusted without a review (Spanish), if so."""
    payments = [m for m in members if m.doc_type in PAYMENT_TYPES]
    if len(payments) > 1 and any(p.folio is None for p in payments):
        return "falta un folio: revisa si es la misma boleta"
    for a, b in combinations(payments, 2):
        if not _same_payment(a, b):
            continue
        if _different_amounts(a, b):
            return "mismo folio con montos distintos: revisa el monto"
        if a.fecha and b.fecha and a.fecha != b.fecha:
            return "mismo folio con fechas distintas: revisa si es la misma boleta"
    return None


def may_sum_boletas(items: list[GroupItem], monto: int | None) -> bool:
    """True when ``monto`` adds up boletas that may be one, or may belong to separate claims.

    That is, boletas not known to be the same nor different, usually for lack of a folio. The
    confidence cannot tell: a lone boleta has the same one.
    """
    payments = [i for i in items if i.doc_type in PAYMENT_TYPES and i.monto]
    if monto is None or monto <= max((p.monto or 0 for p in payments), default=0):
        return False
    return any(
        not _same_payment(a, b) and not _distinct_payments(a, b)
        for a, b in combinations(payments, 2)
    )


def _payments_conflict(left: list[GroupItem], right: list[GroupItem]) -> bool:
    return any(_distinct_payments(a, b) for a in left for b in right)


def group_items(items: list[GroupItem]) -> list[Group]:
    """Cluster documents into groups using linking rules, strongest links first.

    Two components are not merged when that would mix different existing rendiciones,
    or two boletas of different services (different folios, or different dates when both
    folios are missing): each boleta is its own claim, even within the same folder. A group
    whose boletas may or may not be the same one gets a low confidence for the user to review.
    """
    by_id = {it.doc_id: it for it in items}
    uf = _UnionFind(list(by_id))
    members: dict[int, list[GroupItem]] = {it.doc_id: [it] for it in items}
    used: dict[int, list[_Link]] = {it.doc_id: [] for it in items}

    for link in sorted(_links(items), key=lambda lk: -lk.confidence):
        ra, rb = uf.find(link.a), uf.find(link.b)
        if ra == rb:
            used[ra].append(link)
            continue
        merged = members[ra] + members[rb]
        existing = {m.rendicion_id for m in merged if m.rendicion_id is not None}
        if len(existing) > 1:
            continue
        if _payments_conflict(members[ra], members[rb]):
            continue
        uf.union(ra, rb)
        root = uf.find(ra)
        other = rb if root == ra else ra
        members[root] = merged
        used[root] = used[ra] + used[rb] + [link]
        del members[other]
        del used[other]

    groups: list[Group] = []
    for root, group_members in sorted(members.items()):
        links = used[root]
        if len(group_members) == 1:
            confidence, reasons = SINGLE_DOC_CONFIDENCE, ["documento único"]
        else:
            confidence = min(lk.confidence for lk in links)
            reasons = [lk.reason for lk in links]
            ambiguity = _ambiguity(group_members)
            if ambiguity:
                confidence = min(confidence, AMBIGUOUS_CONFIDENCE)
                reasons.append(ambiguity)
        existing_ids = [m.rendicion_id for m in group_members if m.rendicion_id is not None]
        groups.append(
            Group(
                doc_ids=sorted(m.doc_id for m in group_members),
                confidence=round(confidence, 2),
                reasons=reasons,
                rendicion_id=existing_ids[0] if existing_ids else None,
            )
        )
    return groups


@dataclass(frozen=True)
class Summary:
    """Aggregated fields for a rendición derived from its documents."""

    fecha_atencion: date | None
    monto: int | None
    tipo_prestacion: TipoPrestacion | None


def summarize(items: list[GroupItem]) -> Summary:
    """Derive fecha de atención, monto total and tipo de prestación from documents."""
    relevant = [
        i
        for i in items
        if i.doc_type not in {DocType.COMPROBANTE_BONIFICACION, DocType.DOCUMENTO_CHUBB}
    ]
    payments = [i for i in relevant if i.doc_type in PAYMENT_TYPES]
    own = [i for i in relevant if i.fecha and not i.shared]
    dated = [i.fecha for i in (payments or own or relevant) if i.fecha]
    fecha = min(dated) if dated else None

    monto: int | None = None
    if payments:
        counted: list[GroupItem] = []
        for payment in sorted(payments, key=lambda p: p.provider_rut is None):
            if payment.monto is None or any(_same_payment(payment, c) for c in counted):
                continue
            counted.append(payment)
        total = sum(p.monto or 0 for p in counted)
        monto = total or None
    else:
        amounts = [i.monto for i in relevant if i.monto]
        monto = max(amounts) if amounts else None

    votes: Counter[TipoPrestacion] = Counter()
    for item in relevant:
        if item.tipo_prestacion:
            votes[item.tipo_prestacion] += 2 if item.doc_type in PAYMENT_TYPES else 1
    tipo = votes.most_common(1)[0][0] if votes else None
    return Summary(fecha_atencion=fecha, monto=monto, tipo_prestacion=tipo)
