"""How long a rendición still has to go to Chubb, by the app's own rule for the web form.

Whether a date is in time is decided by ``check_chubb_date``, the check that runs before each
submission, so the countdown cannot disagree with it. Nothing here changes what is sent.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any

from rendiciones.automation.base import PortalError
from rendiciones.automation.browser.mappings import CHUBB_MAX_AGE_DAYS, check_chubb_date
from rendiciones.domain import DocType, DocumentView, RendicionView, Status
from rendiciones.workflow import Workflow

URGENT_DAYS = 10
COLMENA_URGENT_DAYS = 3  # before the suggested date to send it to Colmena
MIN_WAITS = 5
WAIT_SHARE = 0.8
LOW_CONFIDENCE = 0.7

BEFORE_COLMENA = frozenset({Status.BORRADOR, Status.LISTA, Status.COLMENA_RECHAZADA})
BEFORE_CHUBB = BEFORE_COLMENA | {Status.COLMENA_ENVIADA, Status.COLMENA_APROBADA}
PORTAL_RECEIPTS = frozenset({DocType.COMPROBANTE_BONIFICACION, DocType.DOCUMENTO_CHUBB})


class DeadlineState(StrEnum):
    """Where a rendición stands against Chubb's window."""

    VIGENTE = "vigente"
    URGENTE = "urgente"
    VENCIDO = "vencido"
    SIN_FECHA = "sin_fecha"
    FECHA_FUTURA = "fecha_futura"


@dataclass(frozen=True)
class ChubbDeadline:
    """Countdown of one rendición; ``last_day`` is the last one the submission accepts."""

    state: DeadlineState
    fecha_atencion: date | None = None
    last_day: date | None = None
    days_left: int | None = None
    date_doubt: str | None = None
    colmena_before: date | None = None
    colmena_wait_days: int | None = None
    colmena_late: bool = False  # sent now, Colmena's usual answer may come too late

    @property
    def label(self) -> str:
        """The countdown in words."""
        if self.state == DeadlineState.SIN_FECHA:
            return "Sin fecha de atención: plazo para Chubb desconocido"
        if self.state == DeadlineState.FECHA_FUTURA:
            return "Fecha de atención en el futuro: plazo para Chubb desconocido"
        days = self.days_left or 0
        unit = "día" if abs(days) == 1 else "días"
        if self.state == DeadlineState.VENCIDO:
            return f"El plazo para Chubb venció hace {-days} {unit}"
        if days == 0:
            return "Hoy es el último día para Chubb"
        return f"{'Queda' if days == 1 else 'Quedan'} {days} {unit} para Chubb"

    @property
    def sort_key(self) -> tuple[int, int]:
        """Closest deadline first; then the unknown ones and, last, the expired ones."""
        if self.state == DeadlineState.VENCIDO:
            return (2, -(self.days_left or 0))
        return (1, 0) if self.days_left is None else (0, self.days_left)

    def as_json(self) -> dict[str, Any]:
        """Fields for the API."""
        return {
            "state": self.state.value,
            "label": self.label,
            "needs_attention": self.state != DeadlineState.VIGENTE,
            "days_left": self.days_left,
            "last_day": self.last_day.isoformat() if self.last_day else None,
            "max_age_days": CHUBB_MAX_AGE_DAYS,
            "date_doubt": self.date_doubt,
            "colmena_before": self.colmena_before.isoformat() if self.colmena_before else None,
            "colmena_wait_days": self.colmena_wait_days,
            "colmena_late": self.colmena_late,
        }


def local_today() -> date:
    """Today in the computer's time zone, as the submission uses it."""
    return date.today()


def usual_colmena_wait(waits: Sequence[tuple[datetime, datetime]]) -> int | None:
    """Local days within which Colmena approved most past requests (None with little history).

    ``waits`` are the (submitted, resolved) times of approved requests.
    """
    days = sorted(
        (resolved.astimezone().date() - submitted.astimezone().date()).days
        for submitted, resolved in waits
        if resolved >= submitted
    )
    if len(days) < MIN_WAITS:
        return None
    return days[math.ceil(len(days) * WAIT_SHARE) - 1]


def date_doubt(rendicion: RendicionView) -> str | None:
    """Why the fecha de atención may be wrong, or None."""
    fecha = rendicion.fecha_atencion
    docs = [d for d in rendicion.support_documents if d.extraction.doc_type not in PORTAL_RECEIPTS]
    boletas = [d for d in docs if d.extraction.doc_type.is_payment]
    dates = [d.extraction.fecha for d in boletas or docs if d.extraction.fecha]
    if fecha is None:
        return None
    if any(d < fecha for d in dates):
        return "hay un documento con una fecha anterior"
    if fecha not in dates:
        return None  # typed by the user
    if not boletas:
        return "no viene de una boleta"
    if len(dates) < len(boletas):
        return "hay una boleta sin fecha"
    if all(_read_with_doubts(d) for d in boletas if d.extraction.fecha == fecha):
        return "se leyó con dudas"
    return None


def _read_with_doubts(doc: DocumentView) -> bool:
    return doc.extraction.confidence < LOW_CONFIDENCE and "fecha" not in doc.edited_fields


def _chubb_has_it(rendicion: RendicionView) -> bool:
    """Whether a request already sent to Chubb was not rejected."""
    submitted, resolved = rendicion.chubb_submitted_at, rendicion.chubb_resolved_at
    if submitted is None:
        return False
    answered = resolved is not None and resolved >= submitted
    return not (answered and (rendicion.chubb_result or {}).get("outcome") == "rejected")


def chubb_deadline(
    rendicion: RendicionView, workflow: Workflow, today: date, colmena_wait: int | None = None
) -> ChubbDeadline | None:
    """Countdown to Chubb, or None when it was already sent there or Chubb is not in the flow."""
    status = rendicion.status
    if status == Status.ERROR:
        status = rendicion.status_before_error or Status.COLMENA_APROBADA
    if not workflow.includes("chubb") or status not in BEFORE_CHUBB or _chubb_has_it(rendicion):
        return None
    fecha = rendicion.fecha_atencion
    if fecha is None:
        return ChubbDeadline(DeadlineState.SIN_FECHA)
    if fecha > today:
        return ChubbDeadline(DeadlineState.FECHA_FUTURA, fecha)
    last_day = fecha + timedelta(days=CHUBB_MAX_AGE_DAYS)
    days_left = (last_day - today).days
    before = None
    try:
        check_chubb_date(fecha, today)
    except PortalError:
        state = DeadlineState.VENCIDO
    else:
        if colmena_wait is not None and status in BEFORE_COLMENA:
            before = last_day - timedelta(days=colmena_wait)
        hurry = before is not None and (before - today).days <= COLMENA_URGENT_DAYS
        urgent = days_left <= URGENT_DAYS or hurry
        state = DeadlineState.URGENTE if urgent else DeadlineState.VIGENTE
    return ChubbDeadline(
        state,
        fecha,
        last_day,
        days_left,
        date_doubt=date_doubt(rendicion),
        colmena_before=before,
        colmena_wait_days=colmena_wait if before else None,
        colmena_late=before is not None and before <= today,
    )
