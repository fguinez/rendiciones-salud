"""Which upload batches are still in use, so another batch does not take their documents."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager

# A request only counts once its body has arrived, so leave room for a slow file to be sent.
IDLE_SECONDS = 30.0


class BatchActivity:
    """In-memory record of the uploads and groupings running per batch."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: Counter[str] = Counter()
        self._last_seen: dict[str, float] = {}

    @contextmanager
    def track(self, batch_id: str | None) -> Generator[None]:
        """Mark a batch as in use during the block and for ``IDLE_SECONDS`` after it."""
        if batch_id is None:
            yield
            return
        with self._lock:
            self._running[batch_id] += 1
        try:
            yield
        finally:
            with self._lock:
                self._running[batch_id] -= 1
                if not self._running[batch_id]:
                    del self._running[batch_id]
                self._last_seen[batch_id] = time.monotonic()
                self._last_seen = {b: t for b, t in self._last_seen.items() if self._recent(t)}

    @contextmanager
    def if_idle(self, batch_id: str | None) -> Generator[bool]:
        """Yield whether a batch is unused; it cannot start new work during the block."""
        with self._lock:
            last_seen = self._last_seen.get(batch_id) if batch_id is not None else None
            running = batch_id is not None and batch_id in self._running
            yield not running and (last_seen is None or not self._recent(last_seen))

    @staticmethod
    def _recent(last_seen: float) -> bool:
        return time.monotonic() - last_seen < IDLE_SECONDS
