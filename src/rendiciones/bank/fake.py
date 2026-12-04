"""In-memory bank clients for tests and demos."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date

from rendiciones.bank import BankMovement
from rendiciones.bank.expected import expected_transfer
from rendiciones.bank.settings import INSURER_RUTS, BankSettings
from rendiciones.db import Repository, utcnow


class FakeBankClient:
    """Returns scripted abonos; ``reads`` counts how often the cartola was read."""

    name = "fake-bank"

    def __init__(
        self, movements: Sequence[BankMovement] = (), fail: Exception | None = None
    ) -> None:
        self.movements = list(movements)
        self.fail = fail
        self.reads = 0

    def credits(self, since: date, wanted: Callable[[str], bool]) -> list[BankMovement]:
        """Scripted abonos on or after ``since`` whose glosa is wanted."""
        self.reads += 1
        if self.fail is not None:
            raise self.fail
        return [m for m in self.movements if m.occurred_on >= since and wanted(m.description)]


class PayingFakeBank(FakeBankClient):
    """Demo bank that has already received every approved reimbursement (one transfer each)."""

    def __init__(self, repo: Repository, settings: BankSettings) -> None:
        super().__init__()
        self.repo = repo
        self.settings = settings

    def credits(self, since: date, wanted: Callable[[str], bool]) -> list[BankMovement]:
        """One abono per approved insurer amount, with a glosa carrying that insurer's RUT."""
        self.movements = []
        today = utcnow().date()
        for rendicion in self.repo.list_rendiciones():
            for insurer in ("colmena", "chubb"):
                monto = expected_transfer(insurer, rendicion)
                if not monto:
                    continue
                key = f"fake:{insurer}:{rendicion.id}"
                glosa = "Pago:proveedores 0" + INSURER_RUTS[insurer].replace("-", "")
                self.movements.append(BankMovement(key, key, today, monto, glosa))
        return super().credits(since, wanted)
