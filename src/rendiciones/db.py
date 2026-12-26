"""SQLite persistence (stdlib sqlite3, parametrised queries only)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from rendiciones.config import FILE_MODE
from rendiciones.domain import (
    AmountReview,
    BankPaymentView,
    DateReview,
    DocRole,
    DocType,
    DocumentEdit,
    DocumentView,
    EarlierNumberError,
    Event,
    Extraction,
    RendicionView,
    SharedDocumentError,
    Status,
    TipoPrestacion,
    check_transition,
)
from rendiciones.sharing import (
    Pair,
    Side,
    order_fields_problem,
    pair_token,
    require_unsent,
    send_started,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rendiciones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL DEFAULT 'borrador',
    tipo_prestacion TEXT,
    fecha_atencion TEXT,
    monto INTEGER,
    grouping_confidence REAL NOT NULL DEFAULT 0,
    grouping_reason TEXT NOT NULL DEFAULT '',
    fields_locked INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    status_before_error TEXT,
    colmena_request_id TEXT,
    colmena_result_json TEXT,
    colmena_monto_bonificado INTEGER,
    bonificacion_document_id INTEGER,
    chubb_request_id TEXT,
    chubb_result_json TEXT,
    chubb_monto_reembolsado INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    colmena_submitted_at TEXT,
    colmena_resolved_at TEXT,
    chubb_submitted_at TEXT,
    chubb_resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rendicion_id INTEGER REFERENCES rendiciones(id) ON DELETE SET NULL,
    batch_id TEXT,
    sha256 TEXT NOT NULL UNIQUE,
    original_name TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT '',
    stored_path TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT 'soporte',
    doc_type TEXT NOT NULL DEFAULT 'otro',
    provider_name TEXT,
    provider_rut TEXT,
    patient_rut TEXT,
    fecha TEXT,
    monto INTEGER,
    folio TEXT,
    tipo_prestacion TEXT,
    confidence REAL NOT NULL DEFAULT 0,
    classifier TEXT NOT NULL DEFAULT 'rules',
    extras_json TEXT NOT NULL DEFAULT '{}',
    edited_fields_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_rendicion ON documents(rendicion_id);
CREATE INDEX IF NOT EXISTS idx_documents_batch ON documents(batch_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rendicion_id INTEGER NOT NULL REFERENCES rendiciones(id) ON DELETE CASCADE,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_rendicion ON events(rendicion_id);
CREATE TABLE IF NOT EXISTS submission_markers (
    rendicion_id INTEGER NOT NULL REFERENCES rendiciones(id) ON DELETE CASCADE,
    portal TEXT NOT NULL,
    state TEXT NOT NULL,
    request_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (rendicion_id, portal)
);
CREATE TABLE IF NOT EXISTS submitted_documents (
    rendicion_id INTEGER NOT NULL,  -- no foreign key: outlives a deleted rendición
    portal TEXT NOT NULL,
    request_id TEXT NOT NULL,  -- '' while an interrupted submission is unconfirmed
    sha256 TEXT NOT NULL,
    PRIMARY KEY (rendicion_id, portal, request_id, sha256)
);
CREATE INDEX IF NOT EXISTS idx_submitted_documents_sha ON submitted_documents(sha256);
CREATE TABLE IF NOT EXISTS shared_documents (  -- every rendición using a shared orden médica
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    rendicion_id INTEGER NOT NULL REFERENCES rendiciones(id) ON DELETE CASCADE,
    PRIMARY KEY (document_id, rendicion_id)
);
CREATE TABLE IF NOT EXISTS distinct_expenses (  -- pairs a person compared and found different
    portal TEXT NOT NULL,
    low_id INTEGER NOT NULL REFERENCES rendiciones(id) ON DELETE CASCADE,
    high_id INTEGER NOT NULL REFERENCES rendiciones(id) ON DELETE CASCADE,
    token TEXT NOT NULL,  -- digest of the files and values they saw
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (portal, low_id, high_id)
);
CREATE TABLE IF NOT EXISTS bank_payments (
    rendicion_id INTEGER NOT NULL REFERENCES rendiciones(id) ON DELETE CASCADE,
    account TEXT NOT NULL,
    state TEXT NOT NULL,
    monto INTEGER NOT NULL,
    movement_key TEXT,
    operation_id TEXT,
    movement_amount INTEGER,
    movement_date TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (rendicion_id, account)
);
"""

# Rebuilds submitted_documents for requests saved without it (an older version of the app),
# from the documents a rendición has now plus those taken out of it since the submission: its
# first final click after the previous request, or the registration if it had none. A click whose
# marker a person cleared before another one does not count, and neither does, as the previous
# request, a N° that already was of another rendición. A marker without a click since the last N°
# is a leftover.
_BACKFILL_SUBMITTED_DOCUMENTS = """
WITH numbers AS (
    SELECT rendicion_id, replace(kind, '_enviada', '') AS portal,
        json_extract(detail_json, '$.request_id') AS request_id, MIN(id) AS recorded
    FROM events WHERE kind IN ('colmena_enviada', 'chubb_enviada') GROUP BY 1, 2, 3
    UNION ALL
    SELECT m.rendicion_id, m.portal, COALESCE(m.request_id, ''), COALESCE((
        SELECT MAX(id) FROM events WHERE rendicion_id = m.rendicion_id AND m.request_id IS NOT NULL
            AND kind = m.portal || '_marcador' AND json_extract(detail_json, '$.state') = 'done'
    ), (SELECT MAX(id) + 1 FROM events))
    FROM submission_markers m
), markers AS (
    SELECT id, rendicion_id, replace(kind, '_marcador', '') AS portal,
        json_extract(detail_json, '$.state') AS state
    FROM events WHERE kind IN ('colmena_marcador', 'chubb_marcador')
    UNION ALL
    SELECT id, rendicion_id, replace(kind, '_marcador_borrado', ''), 'cleared'
    FROM events WHERE kind IN ('colmena_marcador_borrado', 'chubb_marcador_borrado')
), steps AS (
    SELECT *, LEAD(state) OVER (PARTITION BY rendicion_id, portal ORDER BY id) AS next_state
    FROM markers
), requests AS (
    SELECT r.*, COALESCE((
        SELECT MIN(c.id) FROM steps c
        WHERE c.rendicion_id = r.rendicion_id AND c.portal = r.portal
            AND c.state = 'final_click' AND c.id < r.recorded
            AND (c.next_state IS NOT 'cleared' OR NOT EXISTS (
                SELECT 1 FROM steps n WHERE n.rendicion_id = c.rendicion_id AND n.portal = c.portal
                    AND n.state = 'final_click' AND n.id > c.id AND n.id < r.recorded
            ))
            AND c.id > COALESCE((
                SELECT MAX(p.recorded) FROM numbers p WHERE p.rendicion_id = r.rendicion_id
                    AND p.portal = r.portal AND p.recorded < r.recorded AND NOT EXISTS (
                        SELECT 1 FROM numbers o WHERE o.portal = p.portal
                            AND o.request_id = p.request_id AND o.recorded < p.recorded
                    )
            ), 0)
    ), r.recorded) AS event_id
    FROM numbers r WHERE r.request_id IS NOT NULL
)
INSERT OR IGNORE INTO submitted_documents (rendicion_id, portal, request_id, sha256)
SELECT r.rendicion_id, r.portal, r.request_id, d.sha256
FROM requests r JOIN documents d ON d.rendicion_id = r.rendicion_id OR d.id IN (
    SELECT document_id FROM shared_documents u WHERE u.rendicion_id = r.rendicion_id
) OR d.id IN (
    SELECT j.value FROM events e, json_each(e.detail_json, '$.document_ids') j
    WHERE e.rendicion_id = r.rendicion_id AND e.kind = 'documento_quitado' AND e.id > r.event_id
)
WHERE (r.request_id != '' OR r.event_id < r.recorded) AND NOT EXISTS (
    SELECT 1 FROM submitted_documents s WHERE s.portal = r.portal AND s.request_id = r.request_id
        AND (s.rendicion_id = r.rendicion_id
            OR (s.request_id != '' AND s.rendicion_id NOT IN (SELECT id FROM rendiciones)))
)
ORDER BY IIF(r.request_id = '', r.event_id, r.recorded)
"""

# Columns added after SCHEMA was first deployed; ALTERed into databases that predate them.
_ADDED_COLUMNS = (("documents", "edited_fields_json", "TEXT NOT NULL DEFAULT '[]'"),)

# ``documents.rendicion_id`` is one of the rendiciones of a shared document; the rest are here.
_DOCUMENT_COLUMNS = """documents.*, (SELECT json_group_array(rendicion_id) FROM (
    SELECT rendicion_id FROM shared_documents WHERE document_id = documents.id ORDER BY 1
)) AS used_in"""
_USES = """(SELECT id AS document_id, rendicion_id FROM documents WHERE rendicion_id IS NOT NULL
    UNION SELECT document_id, rendicion_id FROM shared_documents)"""

# A rendición lists its own documents before the shared orders.
_DOCUMENT_ORDER = "documents.id IN (SELECT document_id FROM shared_documents), documents.id"

_REQUEST_COLUMNS = {"colmena": "colmena_request_id", "chubb": "chubb_request_id"}
_EDITABLE_FIELDS = ("tipo_prestacion", "fecha_atencion", "monto")
_RESULT_FIELDS = frozenset(
    {
        "colmena_request_id",
        "colmena_result_json",
        "colmena_monto_bonificado",
        "bonificacion_document_id",
        "chubb_request_id",
        "chubb_result_json",
        "chubb_monto_reembolsado",
        "colmena_submitted_at",
        "colmena_resolved_at",
        "chubb_submitted_at",
        "chubb_resolved_at",
        "error_message",
    }
)


@dataclass(frozen=True)
class SubmissionMarker:
    """Idempotency marker written by portal clients right before the irreversible click."""

    rendicion_id: int
    portal: str
    state: str  # "final_click" (outcome unknown) | "done" (request id captured)
    request_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class EarlierRequest:
    """A request already sent to a portal with some of a rendición's documents."""

    rendicion_id: int
    request_id: str  # "" while an interrupted submission is unconfirmed
    rendicion_exists: bool = True
    to_compare: tuple[int, ...] = ()  # only a shared orden médica links them: a person decides
    files_missing: bool = False  # same, but what was sent is no longer here to compare


class NotFoundError(LookupError):
    """Raised when a rendición or document does not exist."""


class DuplicateDocumentError(ValueError):
    """Raised when inserting a file whose digest is already stored."""

    def __init__(self, existing: DocumentView) -> None:
        super().__init__(f"document {existing.id} already has this digest")
        self.existing = existing


def utcnow() -> datetime:
    """Current UTC time (seconds precision)."""
    return datetime.now(UTC).replace(microsecond=0)


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _d(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _json(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    loaded = json.loads(value)
    return loaded if isinstance(loaded, dict) else None


class Repository:
    """Data access for rendiciones, documents and events."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._add_missing_columns(conn)
            conn.execute(_BACKFILL_SUBMITTED_DOCUMENTS)
        db_path.chmod(FILE_MODE)

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection]:
        """Open a short-lived connection inside a transaction."""
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # ---------------------------------------------------------------- documents

    def find_document_by_sha(self, sha256: str) -> DocumentView | None:
        """Return the document with this digest, if already stored."""
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE sha256 = ?",  # noqa: S608
                (sha256,),
            ).fetchone()
        return self._doc(row) if row else None

    def add_document(
        self,
        *,
        sha256: str,
        original_name: str,
        folder: str,
        path: Path,
        mime: str,
        size: int,
        extraction: Extraction,
        batch_id: str | None = None,
        rendicion_id: int | None = None,
        role: DocRole = DocRole.SOPORTE,
    ) -> int:
        """Insert a document and return its id.

        Raises DuplicateDocumentError if the digest is already stored, e.g. by a
        simultaneous upload of the same file.
        """
        ex = extraction
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO documents (rendicion_id, batch_id, sha256, original_name, folder,
                    stored_path, mime, size, role, doc_type, provider_name, provider_rut,
                    patient_rut, fecha, monto, folio, tipo_prestacion, confidence, classifier,
                    extras_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (sha256) DO NOTHING""",
                (
                    rendicion_id,
                    batch_id,
                    sha256,
                    original_name,
                    folder,
                    str(path),
                    mime,
                    size,
                    role.value,
                    ex.doc_type.value,
                    ex.provider_name,
                    ex.provider_rut,
                    ex.patient_rut,
                    ex.fecha.isoformat() if ex.fecha else None,
                    ex.monto,
                    ex.folio,
                    ex.tipo_prestacion.value if ex.tipo_prestacion else None,
                    ex.confidence,
                    ex.classifier,
                    json.dumps(ex.extras, default=str),
                    utcnow().isoformat(),
                ),
            )
            if cur.rowcount == 0:
                row = conn.execute("SELECT * FROM documents WHERE sha256 = ?", (sha256,)).fetchone()
                raise DuplicateDocumentError(self._doc(row))
            return int(cur.lastrowid or 0)

    def get_document(self, doc_id: int) -> DocumentView:
        """Return one document or raise NotFoundError."""
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE id = ?",  # noqa: S608
                (doc_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"documento {doc_id}")
        return self._doc(row)

    def ungrouped_documents(self, batch_id: str | None = None) -> list[DocumentView]:
        """Documents not yet assigned to a rendición (optionally of one batch)."""
        query = "SELECT * FROM documents WHERE rendicion_id IS NULL AND role = 'soporte'"
        params: tuple[Any, ...] = ()
        if batch_id is not None:
            query += " AND batch_id = ?"
            params = (batch_id,)
        with self.connect() as conn:
            rows = conn.execute(query + " ORDER BY id", params).fetchall()
        return [self._doc(r) for r in rows]

    def adopt_document(self, doc: DocumentView, batch_id: str, folder: str) -> bool:
        """Move an ungrouped document to another batch; False if it changed since read.

        ``folder`` replaces the stored one unless empty, because grouping uses it.
        """
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE documents SET batch_id = ?, folder = ? WHERE id = ? AND batch_id IS ? "
                "AND rendicion_id IS NULL AND role = 'soporte'",
                (batch_id, folder or doc.folder, doc.id, doc.batch_id),
            )
        return cur.rowcount == 1

    def documents_of(self, rendicion_ids: Sequence[int]) -> list[DocumentView]:
        """All documents belonging to the given rendiciones."""
        if not rendicion_ids:
            return []
        marks = ",".join("?" for _ in rendicion_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM documents "  # noqa: S608
                f"WHERE rendicion_id IN ({marks}) ORDER BY id",
                tuple(rendicion_ids),
            ).fetchall()
        return [self._doc(r) for r in rows]

    def set_document_rendicion(self, doc_id: int, rendicion_id: int | None) -> None:
        """Assign a document to a rendición (or detach it), and to no other."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_unshared(conn, doc_id)
            conn.execute(
                "UPDATE documents SET rendicion_id = ? WHERE id = ?", (rendicion_id, doc_id)
            )
            conn.execute(
                "DELETE FROM shared_documents WHERE document_id = ? AND rendicion_id IS NOT ?",
                (doc_id, rendicion_id),
            )

    def move_documents(self, doc_ids: Sequence[int], rendicion_id: int) -> None:
        """Move documents to one rendición, all or none; a shared one is refused."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for doc_id in doc_ids:
                self._require_unshared(conn, doc_id)
            conn.executemany(
                "UPDATE documents SET rendicion_id = ? WHERE id = ?",
                [(rendicion_id, doc_id) for doc_id in doc_ids],
            )
            conn.executemany(
                "DELETE FROM shared_documents WHERE document_id = ? AND rendicion_id != ?",
                [(doc_id, rendicion_id) for doc_id in doc_ids],
            )

    def _require_unshared(self, conn: sqlite3.Connection, doc_id: int) -> None:
        """Refuse to change a document that was shared after the caller looked at it."""
        row = conn.execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE id = ?",  # noqa: S608
            (doc_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"documento {doc_id}")
        if self._doc(row).is_shared:
            raise SharedDocumentError("El documento se acaba de compartir y no se modificó")

    def share_document(self, confirmed: DocumentView, rendicion_ids: Sequence[int]) -> None:
        """Let more rendiciones use a document, if it is still as it was when confirmed."""
        doc_id = confirmed.id
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE id = ?",  # noqa: S608
                (doc_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"documento {doc_id}")
            doc = self._doc(row)
            if (doc.rendicion_id, doc.role, doc.extraction) != (
                confirmed.rendicion_id,
                confirmed.role,
                confirmed.extraction,
            ):
                raise SharedDocumentError("El documento cambió mientras se revisaba: reintenta")
            for rendicion_id in rendicion_ids:
                require_unsent(self._require(conn, rendicion_id)["status"], rendicion_id)
                self._event(
                    conn, rendicion_id, "orden_compartida", None, None, {"document_id": doc_id}
                )
            conn.executemany(
                "INSERT OR IGNORE INTO shared_documents VALUES (?, ?)",
                [(doc_id, rid) for rid in (doc.rendicion_id, *rendicion_ids)],
            )

    def unshare_document(self, doc_id: int, rendicion_id: int) -> None:
        """Stop using a shared document in one rendición; the others keep it."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            require_unsent(self._require(conn, rendicion_id)["status"], rendicion_id)
            self._hand_over(conn, rendicion_id, doc_id)
            conn.execute(
                "DELETE FROM shared_documents WHERE document_id = ? AND rendicion_id = ?",
                (doc_id, rendicion_id),
            )

    @staticmethod
    def _hand_over(conn: sqlite3.Connection, rendicion_id: int, doc_id: int | None = None) -> None:
        """Place the shared documents of a rendición (or just one) in another that uses them."""
        conn.execute(
            "UPDATE documents SET rendicion_id = (SELECT MIN(rendicion_id) FROM shared_documents "
            "WHERE document_id = documents.id AND rendicion_id != ?) "
            "WHERE rendicion_id = ? AND (? IS NULL OR id = ?) AND id IN "
            "(SELECT document_id FROM shared_documents WHERE rendicion_id != ?)",
            (rendicion_id, rendicion_id, doc_id, doc_id, rendicion_id),
        )

    def update_document_fields(self, doc_id: int, edit: DocumentEdit) -> None:
        """Overwrite extraction fields with user values and mark them as edited."""
        if not edit.sent:
            return
        columns = sorted(edit.sent)
        assignments = ", ".join(f"{c} = ?" for c in columns)
        params = [self._sql_value(getattr(edit, c)) for c in columns]
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_unshared(conn, doc_id)
            row = conn.execute(
                "SELECT edited_fields_json FROM documents WHERE id = ?", (doc_id,)
            ).fetchone()
            edited = sorted(set(json.loads(row["edited_fields_json"])) | edit.sent)
            conn.execute(
                f"UPDATE documents SET {assignments}, edited_fields_json = ? WHERE id = ?",  # noqa: S608
                (*params, json.dumps(edited), doc_id),
            )

    def set_document_role(self, doc_id: int, role: DocRole) -> None:
        """Change why a document is attached."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_unshared(conn, doc_id)
            conn.execute("UPDATE documents SET role = ? WHERE id = ?", (role.value, doc_id))

    def delete_document(self, doc_id: int) -> DocumentView:
        """Delete a document row and return what was deleted."""
        doc = self.get_document(doc_id)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_unshared(conn, doc_id)
            conn.execute(
                "UPDATE rendiciones SET bonificacion_document_id = NULL "
                "WHERE bonificacion_document_id = ?",
                (doc_id,),
            )
            conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        return doc

    # --------------------------------------------------------------- rendiciones

    def create_rendicion(
        self,
        *,
        confidence: float,
        reason: str,
        tipo_prestacion: TipoPrestacion | None = None,
        fecha_atencion: date | None = None,
        monto: int | None = None,
    ) -> int:
        """Create a rendición in ``borrador`` and log a creation event."""
        now = utcnow().isoformat()
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rendiciones (status, tipo_prestacion, fecha_atencion, monto,
                    grouping_confidence, grouping_reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    Status.BORRADOR.value,
                    tipo_prestacion.value if tipo_prestacion else None,
                    fecha_atencion.isoformat() if fecha_atencion else None,
                    monto,
                    confidence,
                    reason,
                    now,
                    now,
                ),
            )
            rid = int(cur.lastrowid or 0)
            self._event(conn, rid, "creada", None, Status.BORRADOR, {"reason": reason})
        return rid

    def get_rendicion(self, rendicion_id: int) -> RendicionView:
        """Return one rendición with its documents or raise NotFoundError."""
        with self.connect() as conn:
            row = self._require(conn, rendicion_id)
            docs = conn.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE id IN "  # noqa: S608
                f"(SELECT document_id FROM {_USES} WHERE rendicion_id = ?) "
                f"ORDER BY {_DOCUMENT_ORDER}",
                (rendicion_id,),
            ).fetchall()
            payments = conn.execute(
                "SELECT * FROM bank_payments WHERE rendicion_id = ?", (rendicion_id,)
            ).fetchall()
            reviews = self._amount_reviews(conn, rendicion_id)
            dates = self._date_reviews(conn, rendicion_id)
        return self._rendicion(
            row,
            [self._doc(d) for d in docs],
            {p["account"]: self._payment(p) for p in payments},
            reviews.get(rendicion_id),
            dates.get(rendicion_id),
        )

    def list_rendiciones(self, status: Status | None = None) -> list[RendicionView]:
        """List rendiciones (newest first) with their documents."""
        with self.connect() as conn:
            if status is None:
                rows = conn.execute("SELECT * FROM rendiciones ORDER BY id DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM rendiciones WHERE status = ? ORDER BY id", (status.value,)
                ).fetchall()
            docs = conn.execute(
                f"SELECT {_DOCUMENT_COLUMNS}, uses.rendicion_id AS user_id FROM documents "  # noqa: S608
                f"JOIN {_USES} uses ON uses.document_id = documents.id ORDER BY {_DOCUMENT_ORDER}"
            ).fetchall()
            payments = conn.execute("SELECT * FROM bank_payments").fetchall()
            reviews = self._amount_reviews(conn)
            dates = self._date_reviews(conn)
        by_rid: dict[int, list[DocumentView]] = {}
        for d in docs:
            by_rid.setdefault(int(d["user_id"]), []).append(self._doc(d))
        paid: dict[int, dict[str, BankPaymentView]] = {}
        for p in payments:
            paid.setdefault(int(p["rendicion_id"]), {})[p["account"]] = self._payment(p)
        return [
            self._rendicion(
                r,
                by_rid.get(int(r["id"]), []),
                paid.get(int(r["id"]), {}),
                reviews.get(int(r["id"])),
                dates.get(int(r["id"])),
            )
            for r in rows
        ]

    def count_by_status(self) -> dict[str, int]:
        """Number of rendiciones per status."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM rendiciones GROUP BY status"
            ).fetchall()
        return {str(r["status"]): int(r["n"]) for r in rows}

    def update_fields(
        self,
        rendicion_id: int,
        values: dict[str, Any],
        *,
        lock: bool,
        event_kind: str = "editada",
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Update tipo_prestacion / fecha_atencion / monto; ``detail`` is added to the event."""
        unknown = set(values) - set(_EDITABLE_FIELDS)
        if unknown:
            raise ValueError(f"campos no editables: {sorted(unknown)}")
        if not values:
            return
        assignments = ", ".join(f"{k} = ?" for k in values)
        params = [self._sql_value(v) for v in values.values()]
        with self.connect() as conn:
            self._require(conn, rendicion_id)
            conn.execute(
                f"UPDATE rendiciones SET {assignments}, fields_locked = MAX(fields_locked, ?), "  # noqa: S608
                "updated_at = ? WHERE id = ?",
                (*params, 1 if lock else 0, utcnow().isoformat(), rendicion_id),
            )
            if lock:
                event = {"fields": sorted(values), **(detail or {})}
                self._event(conn, rendicion_id, event_kind, None, None, event)

    def unlock_fields(self, rendicion_id: int) -> None:
        """Let tipo_prestacion / fecha_atencion / monto follow the documents again."""
        with self.connect() as conn:
            self._require(conn, rendicion_id)
            conn.execute(
                "UPDATE rendiciones SET fields_locked = 0, updated_at = ? WHERE id = ?",
                (utcnow().isoformat(), rendicion_id),
            )
            self._event(conn, rendicion_id, "valores_desbloqueados", None, None, {})

    def set_grouping(self, rendicion_id: int, confidence: float, reason: str) -> None:
        """Update the grouping confidence and reason."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE rendiciones SET grouping_confidence = ?, grouping_reason = ?, "
                "updated_at = ? WHERE id = ?",
                (confidence, reason, utcnow().isoformat(), rendicion_id),
            )

    def transition(
        self,
        rendicion_id: int,
        target: Status,
        *,
        kind: str = "estado",
        detail: dict[str, Any] | None = None,
        updates: dict[str, Any] | None = None,
        guard: Callable[[RendicionView], None] | None = None,
    ) -> RendicionView:
        """Validate and apply a status change, plus optional result fields, atomically.

        ``guard`` may raise to refuse it; nobody else can write between the guard and the change.
        """
        updates = dict(updates or {})
        unknown = set(updates) - _RESULT_FIELDS
        if unknown:
            raise ValueError(f"campos desconocidos: {sorted(unknown)}")
        with self.connect() as conn:
            if guard:
                conn.execute("BEGIN IMMEDIATE")
            row = self._require(conn, rendicion_id)
            current = Status(row["status"])
            previous = Status(row["status_before_error"]) if row["status_before_error"] else None
            check_transition(current, target, previous)
            if guard:
                guard(self.get_rendicion(rendicion_id))
            if target == Status.ERROR:
                updates["status_before_error"] = current.value
            elif current == Status.ERROR:
                updates["status_before_error"] = None
                updates.setdefault("error_message", None)
            updates["status"] = target.value
            updates["updated_at"] = utcnow().isoformat()
            assignments = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(
                f"UPDATE rendiciones SET {assignments} WHERE id = ?",  # noqa: S608
                (*[self._sql_value(v) for v in updates.values()], rendicion_id),
            )
            for portal, column in _REQUEST_COLUMNS.items():
                if updates.get(column):
                    self._refuse_number_of_earlier_send(conn, rendicion_id, portal, updates[column])
                    self._resolve_orphans(conn, rendicion_id, portal, updates[column])
                    self._tie_documents(conn, rendicion_id, portal, updates[column])
                    conn.execute(
                        "DELETE FROM submission_markers WHERE rendicion_id = ? AND portal = ?",
                        (rendicion_id, portal),
                    )
            self._event(conn, rendicion_id, kind, current, target, detail or {})
        return self.get_rendicion(rendicion_id)

    def record_fields(
        self, rendicion_id: int, updates: dict[str, Any], *, kind: str, detail: dict[str, Any]
    ) -> None:
        """Store result fields without a status change (e.g. attaching a receipt)."""
        unknown = set(updates) - _RESULT_FIELDS
        if unknown:
            raise ValueError(f"campos desconocidos: {sorted(unknown)}")
        updates = {**updates, "updated_at": utcnow().isoformat()}
        assignments = ", ".join(f"{k} = ?" for k in updates)
        with self.connect() as conn:
            self._require(conn, rendicion_id)
            conn.execute(
                f"UPDATE rendiciones SET {assignments} WHERE id = ?",  # noqa: S608
                (*[self._sql_value(v) for v in updates.values()], rendicion_id),
            )
            self._event(conn, rendicion_id, kind, None, None, detail)

    def add_event(self, rendicion_id: int, kind: str, detail: dict[str, Any]) -> None:
        """Append a free-form event."""
        with self.connect() as conn:
            self._event(conn, rendicion_id, kind, None, None, detail)

    def delete_rendicion(self, rendicion_id: int) -> list[DocumentView]:
        """Delete a rendición and its documents; return the removed documents.

        A shared document stays with the other rendiciones that use it.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require(conn, rendicion_id)
            self._hand_over(conn, rendicion_id)
            docs = [
                self._doc(r)
                for r in conn.execute(
                    "SELECT * FROM documents WHERE rendicion_id = ?", (rendicion_id,)
                ).fetchall()
            ]
            conn.execute("DELETE FROM documents WHERE rendicion_id = ?", (rendicion_id,))
            conn.execute("DELETE FROM rendiciones WHERE id = ?", (rendicion_id,))
        return docs

    def events(self, rendicion_id: int) -> list[Event]:
        """History of a rendición, oldest first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE rendicion_id = ? ORDER BY id", (rendicion_id,)
            ).fetchall()
        return [
            Event(
                id=int(r["id"]),
                rendicion_id=int(r["rendicion_id"]),
                at=datetime.fromisoformat(r["at"]),
                kind=str(r["kind"]),
                from_status=Status(r["from_status"]) if r["from_status"] else None,
                to_status=Status(r["to_status"]) if r["to_status"] else None,
                detail=json.loads(r["detail_json"]),
            )
            for r in rows
        ]

    def colmena_waits(self, limit: int = 20) -> list[tuple[datetime, datetime]]:
        """(submitted, resolved) times of the latest requests that Colmena approved."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT colmena_submitted_at, colmena_resolved_at FROM rendiciones "
                "WHERE colmena_resolved_at >= colmena_submitted_at "
                "AND json_extract(colmena_result_json, '$.outcome') = 'approved' "
                "ORDER BY colmena_resolved_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            (datetime.fromisoformat(submitted), datetime.fromisoformat(resolved))
            for submitted, resolved in rows
        ]

    # ----------------------------------------------------------- submission markers

    def get_marker(self, rendicion_id: int, portal: str) -> SubmissionMarker | None:
        """Return the submission marker of ``rendicion_id`` on ``portal``, if any."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM submission_markers WHERE rendicion_id = ? AND portal = ?",
                (rendicion_id, portal),
            ).fetchone()
        if row is None:
            return None
        return SubmissionMarker(
            rendicion_id=int(row["rendicion_id"]),
            portal=str(row["portal"]),
            state=str(row["state"]),
            request_id=row["request_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def set_marker(
        self,
        rendicion_id: int,
        portal: str,
        state: str,
        request_id: str | None = None,
        *,
        sha256s: Sequence[str] = (),
    ) -> None:
        """Create or update the submission marker (committed before returning).

        ``sha256s`` are the documents being sent, tied to the request from then on.
        """
        now = utcnow().isoformat()
        with self.connect() as conn:
            self._require(conn, rendicion_id)
            conn.execute(
                "INSERT INTO submission_markers "
                "(rendicion_id, portal, state, request_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(rendicion_id, portal) DO UPDATE SET state = excluded.state, "
                "request_id = COALESCE(excluded.request_id, request_id), "
                "updated_at = excluded.updated_at",
                (rendicion_id, portal, state, request_id, now, now),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO submitted_documents VALUES (?, ?, '', ?)",
                [(rendicion_id, portal, sha256) for sha256 in sha256s],
            )
            if request_id:
                self._tie_documents(conn, rendicion_id, portal, request_id)
            self._event(conn, rendicion_id, f"{portal}_marcador", None, None, {"state": state})

    def clear_marker(self, rendicion_id: int, portal: str) -> bool:
        """Forget an unconfirmed submission, even of a deleted rendición; True if there was one."""
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM submission_markers WHERE rendicion_id = ? AND portal = ?",
                (rendicion_id, portal),
            )
            pending = conn.execute(
                "DELETE FROM submitted_documents "
                "WHERE rendicion_id = ? AND portal = ? AND request_id = ''",
                (rendicion_id, portal),
            )
        return cur.rowcount > 0 or pending.rowcount > 0

    def earlier_requests(self, portal: str, rendicion: RendicionView) -> list[EarlierRequest]:
        """Requests of the rendición or with any of its documents, its own latest first.

        Those of a rendición it shares an orden médica with count even if they went without it.
        One linked only by a confirmed orden médica names the rendiciones a person still has to
        compare in ``to_compare``, and is left out once they said that the expenses are different.
        """
        with self.connect() as conn:
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT s.rendicion_id, s.request_id, r.id IS NOT NULL AS alive "
                "FROM submitted_documents s LEFT JOIN rendiciones r ON r.id = s.rendicion_id "
                "WHERE s.portal = ? AND (s.rendicion_id = ? "
                "OR s.sha256 IN (SELECT value FROM json_each(?)) OR s.rendicion_id IN ("
                "SELECT theirs.rendicion_id FROM shared_documents ours "
                "JOIN shared_documents theirs USING (document_id) WHERE ours.rendicion_id = ?)) "
                "GROUP BY s.rendicion_id, s.request_id "
                "ORDER BY s.rendicion_id != ?, MAX(s.rowid) DESC",
                (
                    portal,
                    rendicion.id,
                    json.dumps([d.sha256 for d in rendicion.documents]),
                    rendicion.id,
                    rendicion.id,
                ),
            ).fetchall()
            # A N° registered after a deleted rendición had it may have no files linked.
            column = _REQUEST_COLUMNS[portal]
            rows += conn.execute(
                f"SELECT DISTINCT r.id, r.{column}, 1 FROM shared_documents ours "  # noqa: S608
                "JOIN shared_documents theirs USING (document_id) "
                "JOIN rendiciones r ON r.id = theirs.rendicion_id "
                f"WHERE ours.rendicion_id = ? AND r.id != ? AND r.{column} IS NOT NULL",
                (rendicion.id, rendicion.id),
            ).fetchall()
            linked = [
                self._linked_request(
                    conn, portal, rendicion, EarlierRequest(r[0], str(r[1]), bool(r[2]))
                )
                for r in rows
            ]
        own_id = getattr(rendicion, _REQUEST_COLUMNS[portal])
        found = [EarlierRequest(rendicion.id, own_id)] if own_id else []
        found += [earlier for earlier in linked if earlier is not None]
        unique: dict[str | int, EarlierRequest] = {}
        for earlier in found:
            unique.setdefault(earlier.request_id or earlier.rendicion_id, earlier)
        return list(unique.values())

    def _linked_request(
        self,
        conn: sqlite3.Connection,
        portal: str,
        rendicion: RendicionView,
        earlier: EarlierRequest,
    ) -> EarlierRequest | None:
        """The request with what a person has to do about it, or None if they already did.

        It comes back untouched, so it blocks for good, unless a shared order is all they share.
        """
        if earlier.rendicion_id == rendicion.id:
            return earlier
        senders = self._senders(conn, portal, earlier.rendicion_id, earlier.request_id)
        sent = {
            rid: {
                str(r[0])
                for r in conn.execute(
                    "SELECT sha256 FROM submitted_documents "
                    "WHERE portal = ? AND rendicion_id = ? AND request_id = ?",
                    (portal, rid, earlier.request_id),
                )
            }
            for rid in senders
        }
        current = self._views(conn, [rendicion.id, *senders])
        own = current.get(rendicion.id)
        orders = {
            d.sha256
            for d in (own.documents if own else ())
            if d.is_shared and order_fields_problem(d) is None
        }
        digests = {d.sha256 for v in (rendicion, own) if v is not None for d in v.documents}
        held = {rid: {d.sha256 for d in view.documents} for rid, view in current.items()}
        theirs = set().union(*sent.values(), *(held.get(s, set()) for s in senders))
        if own is None or digests & theirs - orders:
            return earlier
        others = [s for s in senders if s != rendicion.id]
        if any(
            s not in current
            or sent[s] - held[s]
            or self._deleted_after(conn, portal, s, earlier.request_id)
            for s in others
        ):
            return replace(earlier, files_missing=True)
        ours = self._side(conn, portal, own)
        stale = Side.of(rendicion, portal, self._sent(conn, portal, own.id)).state() != ours.state()
        sides = {s: self._side(conn, portal, current[s]) for s in others}
        pending = tuple(
            s for s in others if stale or not self._is_distinct(conn, portal, ours, sides[s])
        )
        return replace(earlier, to_compare=pending) if pending else None

    @staticmethod
    def _deleted_after(
        conn: sqlite3.Connection, portal: str, rendicion_id: int, request_id: str
    ) -> bool:
        """Whether a document was deleted from it since the send that got this N°.

        Its digest is unknown if that happened in a version without ``submitted_documents``.
        """
        rows = conn.execute(
            "SELECT id, kind, detail_json FROM events WHERE rendicion_id = :id AND kind IN "
            "('documento_quitado', :p || '_enviada', :p || '_marcador', :p || '_marcador_borrado') "
            "UNION ALL SELECT id, 'enviada_de_otra', detail_json FROM events "
            "WHERE rendicion_id != :id AND kind = :p || '_enviada' ORDER BY id",
            {"id": rendicion_id, "p": portal},
        ).fetchall()
        history = [(int(r["id"]), str(r["kind"]), json.loads(r["detail_json"])) for r in rows]
        start = send_started(history, portal, request_id)
        here = {int(r[0]) for r in conn.execute("SELECT id FROM documents")}
        return any(
            kind == "documento_quitado" and at > start and not here.issuperset(d["document_ids"])
            for at, kind, d in history
        )

    def _views(
        self, conn: sqlite3.Connection, rendicion_ids: Sequence[int]
    ) -> dict[int, RendicionView]:
        """The given rendiciones that exist, read in this transaction."""
        found = {}
        for rendicion_id in rendicion_ids:
            row = conn.execute("SELECT * FROM rendiciones WHERE id = ?", (rendicion_id,)).fetchone()
            if row is not None:
                docs = conn.execute(
                    f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE id IN "  # noqa: S608
                    f"(SELECT document_id FROM {_USES} WHERE rendicion_id = ?) "
                    f"ORDER BY {_DOCUMENT_ORDER}",
                    (rendicion_id,),
                )
                found[rendicion_id] = self._rendicion(row, [self._doc(d) for d in docs])
        return found

    @staticmethod
    def _sent(conn: sqlite3.Connection, portal: str, rendicion_id: int) -> set[str]:
        rows = conn.execute(
            "SELECT sha256 FROM submitted_documents WHERE portal = ? AND rendicion_id = ?",
            (portal, rendicion_id),
        )
        return {str(r[0]) for r in rows}

    def _side(self, conn: sqlite3.Connection, portal: str, rendicion: RendicionView) -> Side:
        return Side.of(rendicion, portal, self._sent(conn, portal, rendicion.id))

    @staticmethod
    def _is_distinct(conn: sqlite3.Connection, portal: str, one: Side, other: Side) -> bool:
        ids = sorted((one.rendicion.id, other.rendicion.id))
        row = conn.execute(
            "SELECT token FROM distinct_expenses WHERE portal = ? AND low_id = ? AND high_id = ?",
            (portal, *ids),
        ).fetchone()
        return row is not None and row["token"] == pair_token(portal, one, other)

    def pair(self, portal: str, rendicion_id: int, other_id: int) -> Pair:
        """Both rendiciones as they are now, to compare them."""
        with self.connect() as conn:
            conn.execute("BEGIN")
            return self._pair(conn, portal, rendicion_id, other_id)

    def _pair(
        self, conn: sqlite3.Connection, portal: str, rendicion_id: int, other_id: int
    ) -> Pair:
        views = self._views(conn, [rendicion_id, other_id])
        for rid in (rendicion_id, other_id):
            if rid not in views:
                raise NotFoundError(f"rendición {rid}")
        one, other = (self._side(conn, portal, views[rid]) for rid in (rendicion_id, other_id))
        if rendicion_id == other_id:
            raise SharedDocumentError("Una rendición no se compara consigo misma")
        return Pair(portal, (one, other), self._is_distinct(conn, portal, one, other))

    def confirm_distinct(self, portal: str, rendicion_id: int, other_id: int, token: str) -> None:
        """Record that a person compared both, exactly as ``token`` says, and they are different."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._pair(conn, portal, rendicion_id, other_id).token != token:
                raise SharedDocumentError(
                    "Algo cambió en una de las dos rendiciones: vuelve a compararlas"
                )
            low, high = sorted((rendicion_id, other_id))
            conn.execute(
                "INSERT OR REPLACE INTO distinct_expenses VALUES (?, ?, ?, ?, ?)",
                (portal, low, high, token, utcnow().isoformat()),
            )
            for rid, against in ((low, high), (high, low)):
                detail = {"portal": portal, "rendicion_id": against}
                self._event(conn, rid, "gasto_distinto", None, None, detail)

    @staticmethod
    def _senders(
        conn: sqlite3.Connection, portal: str, rendicion_id: int, request_id: str
    ) -> list[int]:
        """Every rendición with the same N°, which may have been registered on several by hand."""
        if not request_id:
            return [rendicion_id]
        rows = conn.execute(
            "SELECT rendicion_id FROM submitted_documents WHERE portal = ? AND request_id = ? "  # noqa: S608
            f"UNION SELECT id FROM rendiciones WHERE {_REQUEST_COLUMNS[portal]} = ?",
            (portal, request_id, request_id),
        )
        return [int(r[0]) for r in rows]

    def known_request_ids(self, portal: str) -> set[str]:
        """Request ids already linked to some rendición on ``portal``."""
        column = _REQUEST_COLUMNS[portal]
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {column} AS rid FROM rendiciones WHERE {column} IS NOT NULL"  # noqa: S608
            ).fetchall()
            markers = conn.execute(
                "SELECT request_id FROM submission_markers "
                "WHERE portal = ? AND request_id IS NOT NULL",
                (portal,),
            ).fetchall()
        return {str(r["rid"]) for r in rows} | {str(r["request_id"]) for r in markers}

    # -------------------------------------------------------------- bank payments

    def set_bank_payment(
        self,
        rendicion_id: int,
        account: str,
        state: str,
        monto: int,
        *,
        movement_key: str | None = None,
        operation_id: str | None = None,
        movement_amount: int | None = None,
        movement_date: date | None = None,
        excedente: int = 0,
    ) -> None:
        """Record what the bank check found for ``account`` (an ``abono_*`` node).

        ``excedente`` is the part of ``monto`` paid from the surplus contributions.
        """
        now = utcnow().isoformat()
        with self.connect() as conn:
            self._require(conn, rendicion_id)
            conn.execute(
                "INSERT INTO bank_payments (rendicion_id, account, state, monto, movement_key, "
                "operation_id, movement_amount, movement_date, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(rendicion_id, account) DO UPDATE SET state = excluded.state, "
                "monto = excluded.monto, movement_key = excluded.movement_key, "
                "operation_id = excluded.operation_id, "
                "movement_amount = excluded.movement_amount, "
                "movement_date = excluded.movement_date, updated_at = excluded.updated_at",
                (
                    rendicion_id,
                    account,
                    state,
                    monto,
                    movement_key,
                    operation_id,
                    movement_amount,
                    movement_date.isoformat() if movement_date else None,
                    now,
                ),
            )
            detail: dict[str, Any] = {"account": account, "operation_id": operation_id}
            if excedente:
                detail["monto"] = monto
                detail["excedente"] = excedente
            self._event(conn, rendicion_id, f"abono_{state}", None, None, detail)

    def used_movement_keys(self) -> frozenset[str]:
        """Transfers already linked to some rendición."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT movement_key FROM bank_payments WHERE movement_key IS NOT NULL"
            ).fetchall()
        return frozenset(str(r["movement_key"]) for r in rows)

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _sql_value(value: Any) -> Any:
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        if hasattr(value, "value") and isinstance(value.value, str):
            return value.value
        if isinstance(value, dict):
            return json.dumps(value, default=str)
        return value

    @staticmethod
    def _tie_documents(
        conn: sqlite3.Connection, rendicion_id: int, portal: str, request_id: str
    ) -> None:
        """Link a request to the documents sent at the final click.

        Without any linked yet it takes the current ones; otherwise they may never have been sent.
        Those of a deleted rendición count if its documents are here. Another one with the same N°
        does not: both were registered by hand and each has its own boletas.
        """
        sent = conn.execute(
            "DELETE FROM submitted_documents "
            "WHERE rendicion_id = ? AND portal = ? AND request_id = '' RETURNING sha256",
            (rendicion_id, portal),
        ).fetchall()
        conn.executemany(
            "INSERT OR IGNORE INTO submitted_documents VALUES (?, ?, ?, ?)",
            [(rendicion_id, portal, request_id, row["sha256"]) for row in sent],
        )
        conn.execute(
            "INSERT INTO submitted_documents SELECT ?, ?, ?, sha256 FROM documents "  # noqa: S608
            f"WHERE id IN (SELECT document_id FROM {_USES} WHERE rendicion_id = ?) AND NOT EXISTS "
            "(SELECT 1 FROM submitted_documents s WHERE portal = ? AND request_id = ? AND "
            "(s.rendicion_id = ? OR (s.rendicion_id NOT IN (SELECT id FROM rendiciones) "
            "AND s.sha256 IN (SELECT sha256 FROM documents WHERE rendicion_id = ? "
            "AND id NOT IN (SELECT document_id FROM shared_documents)))))",
            (
                *(rendicion_id, portal, request_id, rendicion_id),
                *(portal, request_id, rendicion_id, rendicion_id),
            ),
        )

    @staticmethod
    def _refuse_number_of_earlier_send(
        conn: sqlite3.Connection, rendicion_id: int, portal: str, request_id: str
    ) -> None:
        """Refuse to settle an interrupted send with a N° linked before it: it is not its N°.

        Rows are inserted at the final click and again when their N° is linked, so rowids tell
        which happened first.
        """
        row = conn.execute(
            "SELECT 1 FROM submitted_documents p JOIN submitted_documents s "
            "ON s.portal = p.portal AND s.request_id = ? AND s.rowid < p.rowid "
            "WHERE p.rendicion_id = ? AND p.portal = ? AND p.request_id = ''",
            (request_id, rendicion_id, portal),
        ).fetchone()
        if row is not None:
            raise EarlierNumberError(portal, request_id, rendicion_id)

    @staticmethod
    def _resolve_orphans(
        conn: sqlite3.Connection, rendicion_id: int, portal: str, request_id: str
    ) -> None:
        """Give a new N° registered by hand to the interrupted send of a deleted rendición.

        Not if several were interrupted, as it is the N° of only one. A marker means the client
        has just sent a new request, which confirms nothing about it. Neither does an orden médica
        that was shared: the send was of another boleta.
        """
        sent = conn.execute(
            "DELETE FROM submitted_documents "
            "WHERE portal = ? AND request_id = '' "
            "AND rendicion_id = (SELECT MIN(s.rendicion_id) FROM submitted_documents s "
            "JOIN documents d ON d.sha256 = s.sha256 "
            "WHERE d.rendicion_id = ? AND s.portal = ? AND s.request_id = '' "
            "AND s.rendicion_id NOT IN (SELECT id FROM rendiciones) "
            "AND d.id NOT IN (SELECT document_id FROM shared_documents) "
            "HAVING COUNT(DISTINCT s.rendicion_id) = 1) "
            "AND NOT EXISTS (SELECT 1 FROM submission_markers "
            "WHERE rendicion_id = ? AND portal = ?) "
            "AND NOT EXISTS (SELECT 1 FROM submitted_documents "
            "WHERE portal = ? AND request_id = ?) RETURNING rendicion_id, sha256",
            (portal, rendicion_id, portal, rendicion_id, portal, portal, request_id),
        ).fetchall()
        conn.executemany(
            "INSERT INTO submitted_documents VALUES (?, ?, ?, ?)",
            [(row["rendicion_id"], portal, request_id, row["sha256"]) for row in sent],
        )

    @staticmethod
    def _add_missing_columns(conn: sqlite3.Connection) -> None:
        for table, column, declaration in _ADDED_COLUMNS:
            existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    @staticmethod
    def _require(conn: sqlite3.Connection, rendicion_id: int) -> sqlite3.Row:
        row: sqlite3.Row | None = conn.execute(
            "SELECT * FROM rendiciones WHERE id = ?", (rendicion_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"rendición {rendicion_id}")
        return row

    @staticmethod
    def _event(
        conn: sqlite3.Connection,
        rendicion_id: int,
        kind: str,
        from_status: Status | None,
        to_status: Status | None,
        detail: dict[str, Any],
    ) -> None:
        conn.execute(
            "INSERT INTO events (rendicion_id, at, kind, from_status, to_status, detail_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                rendicion_id,
                utcnow().isoformat(),
                kind,
                from_status.value if from_status else None,
                to_status.value if to_status else None,
                json.dumps(detail, default=str),
            ),
        )

    @staticmethod
    def _doc(row: sqlite3.Row) -> DocumentView:
        extraction = Extraction(
            doc_type=DocType(row["doc_type"]),
            provider_name=row["provider_name"],
            provider_rut=row["provider_rut"],
            patient_rut=row["patient_rut"],
            fecha=_d(row["fecha"]),
            monto=row["monto"],
            folio=row["folio"],
            tipo_prestacion=TipoPrestacion(row["tipo_prestacion"])
            if row["tipo_prestacion"]
            else None,
            confidence=float(row["confidence"]),
            classifier=str(row["classifier"]),
            extras=json.loads(row["extras_json"]),
        )
        return DocumentView(
            id=int(row["id"]),
            rendicion_id=row["rendicion_id"],
            sha256=str(row["sha256"]),
            original_name=str(row["original_name"]),
            folder=str(row["folder"]),
            path=Path(row["stored_path"]),
            mime=str(row["mime"]),
            size=int(row["size"]),
            role=DocRole(row["role"]),
            extraction=extraction,
            created_at=datetime.fromisoformat(row["created_at"]),
            used_in=tuple(json.loads(row["used_in"])) if "used_in" in row.keys() else (),  # noqa: SIM118
            edited_fields=frozenset(json.loads(row["edited_fields_json"])),
            batch_id=row["batch_id"],
        )

    @staticmethod
    def _amount_reviews(
        conn: sqlite3.Connection, rendicion_id: int | None = None
    ) -> dict[int, AmountReview]:
        """Replay the events that settle a monto: typed, confirmed or recomputed.

        Older edits did not record their boletas: they count until the documents change.
        """
        rows = conn.execute(
            "SELECT rendicion_id, kind, detail_json FROM events "
            "WHERE kind IN ('editada', 'monto_confirmado', 'valores_desbloqueados', "
            "'documento_movido', 'documento_quitado', 'documento_adjuntado', "
            "'documentos_agregados', 'documento_editado') "
            "AND (? IS NULL OR rendicion_id = ?) ORDER BY id",
            (rendicion_id, rendicion_id),
        ).fetchall()
        reviews: dict[int, AmountReview] = {}
        for row in rows:
            rid, detail = int(row["rendicion_id"]), json.loads(row["detail_json"])
            review = reviews.get(rid, AmountReview())
            unconfirmed = replace(review, confirmed_monto=None, document_ids=frozenset())
            if row["kind"] == "monto_confirmado":
                reviews[rid] = replace(
                    review,
                    confirmed_monto=detail["monto"],
                    document_ids=frozenset(detail["document_ids"]),
                )
            elif row["kind"] == "valores_desbloqueados":
                recorded = review if review.document_ids is not None else unconfirmed
                reviews[rid] = replace(recorded, typed=False)
            elif row["kind"] == "documento_editado":
                if review.typed and detail.get("sum_changed"):
                    reviews[rid] = unconfirmed
            elif row["kind"] != "editada":
                if review.document_ids is None:
                    reviews[rid] = unconfirmed
            elif "monto" in detail["fields"]:
                ids = detail.get("document_ids")
                reviews[rid] = AmountReview(
                    typed=True,
                    confirmed_monto=detail.get("monto"),
                    document_ids=None if ids is None else frozenset(ids),
                )
        return reviews

    @staticmethod
    def _date_reviews(
        conn: sqlite3.Connection, rendicion_id: int | None = None
    ) -> dict[int, DateReview]:
        """Replay the events that settle a fecha de atención: typed, confirmed or recomputed."""
        rows = conn.execute(
            "SELECT rendicion_id, kind, detail_json FROM events "
            "WHERE kind IN ('editada', 'fecha_confirmada', 'valores_desbloqueados') "
            "AND (? IS NULL OR rendicion_id = ?) ORDER BY id",
            (rendicion_id, rendicion_id),
        ).fetchall()
        reviews: dict[int, DateReview] = {}
        for row in rows:
            rid, detail = int(row["rendicion_id"]), json.loads(row["detail_json"])
            review = reviews.get(rid, DateReview())
            if row["kind"] == "fecha_confirmada":
                seen = detail.get("documents", [])  # absent in this feature's first events
                sources = frozenset((i, kind, _d(fecha)) for i, kind, fecha in seen)
                reviews[rid] = replace(review, confirmed=_d(detail["fecha"]), documents=sources)
            elif row["kind"] == "valores_desbloqueados":
                reviews[rid] = replace(review, typed=False)
            elif "fecha_atencion" in detail["fields"]:
                reviews[rid] = replace(review, typed=True)
        return reviews

    @staticmethod
    def _payment(row: sqlite3.Row) -> BankPaymentView:
        return BankPaymentView(
            account=str(row["account"]),
            state=str(row["state"]),
            monto=int(row["monto"]),
            movement_key=row["movement_key"],
            operation_id=row["operation_id"],
            movement_amount=row["movement_amount"],
            movement_date=_d(row["movement_date"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _rendicion(
        row: sqlite3.Row,
        docs: list[DocumentView],
        payments: dict[str, BankPaymentView] | None = None,
        amount_review: AmountReview | None = None,
        date_review: DateReview | None = None,
    ) -> RendicionView:
        return RendicionView(
            id=int(row["id"]),
            status=Status(row["status"]),
            tipo_prestacion=TipoPrestacion(row["tipo_prestacion"])
            if row["tipo_prestacion"]
            else None,
            fecha_atencion=_d(row["fecha_atencion"]),
            monto=row["monto"],
            grouping_confidence=float(row["grouping_confidence"]),
            grouping_reason=str(row["grouping_reason"]),
            fields_locked=bool(row["fields_locked"]),
            error_message=row["error_message"],
            status_before_error=Status(row["status_before_error"])
            if row["status_before_error"]
            else None,
            colmena_request_id=row["colmena_request_id"],
            colmena_result=_json(row["colmena_result_json"]),
            colmena_monto_bonificado=row["colmena_monto_bonificado"],
            bonificacion_document_id=row["bonificacion_document_id"],
            chubb_request_id=row["chubb_request_id"],
            chubb_result=_json(row["chubb_result_json"]),
            chubb_monto_reembolsado=row["chubb_monto_reembolsado"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            colmena_submitted_at=_dt(row["colmena_submitted_at"]),
            colmena_resolved_at=_dt(row["colmena_resolved_at"]),
            chubb_submitted_at=_dt(row["chubb_submitted_at"]),
            chubb_resolved_at=_dt(row["chubb_resolved_at"]),
            documents=tuple(docs),
            bank_payments=payments or {},
            amount_review=amount_review or AmountReview(),
            date_review=date_review or DateReview(),
        )


def extraction_to_dict(ex: Extraction) -> dict[str, Any]:
    """JSON-friendly representation of an extraction."""
    data = asdict(ex)
    data["doc_type"] = ex.doc_type.value
    data["tipo_prestacion"] = ex.tipo_prestacion.value if ex.tipo_prestacion else None
    data["fecha"] = ex.fecha.isoformat() if ex.fecha else None
    return data
