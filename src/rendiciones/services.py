"""Application services: ingest uploads, group, edit rendiciones."""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import BinaryIO

from rendiciones.batches import BatchActivity
from rendiciones.checklist import Item, Level, Target, checklist
from rendiciones.config import Settings, prepare_data_dir
from rendiciones.db import DuplicateDocumentError, Repository
from rendiciones.domain import (
    EDITABLE_STATUSES,
    DocRole,
    DocumentEdit,
    DocumentView,
    IncompleteRendicionError,
    RendicionView,
    SharedDocumentError,
    Status,
    TipoPrestacion,
    check_transition,
)
from rendiciones.grouping import GroupItem, group_items, may_sum_boletas, summarize
from rendiciones.locking import AutomationLock
from rendiciones.recognition.base import Classifier, RecognitionInput
from rendiciones.recognition.order_check import order_file_problem
from rendiciones.recognition.text import extract_text, pdf_pages
from rendiciones.sharing import Pair, next_portal, order_fields_problem, pair_warnings
from rendiciones.storage import FileStore, UploadError, sanitize_filename, sanitize_relative_folder

logger = logging.getLogger(__name__)


class NotEditableError(ValueError):
    """Raised when editing a rendición that already left borrador/lista."""


class AmountNotConfirmedError(ValueError):
    """Raised when a monto that may add up several boletas needs the user's confirmation."""


class DateNotConfirmedError(ValueError):
    """Raised when the fecha being confirmed is no longer the rendición's."""


@dataclass
class FileResult:
    """Outcome of ingesting one uploaded file."""

    name: str
    ok: bool
    document_id: int | None = None
    duplicate: bool = False
    adopted: bool = False  # duplicate that had no rendición: this batch will group it
    error: str | None = None
    doc_type: str | None = None
    rendicion_id: int | None = None


@dataclass
class GroupingResult:
    """Rendiciones created or extended by a grouping run."""

    created: list[int] = field(default_factory=list)
    extended: list[int] = field(default_factory=list)


@dataclass
class MoveResult:
    """Rendición that received the documents and the emptied sources that were deleted."""

    rendicion_id: int
    deleted_rendiciones: list[int] = field(default_factory=list)


def to_item(doc: DocumentView) -> GroupItem:
    """Grouping features of a stored document."""
    ex = doc.extraction
    return GroupItem(
        doc_id=doc.id,
        doc_type=ex.doc_type,
        folder=doc.folder,
        folio=ex.folio,
        provider_rut=ex.provider_rut,
        patient_rut=ex.patient_rut,
        fecha=ex.fecha,
        monto=ex.monto,
        tipo_prestacion=ex.tipo_prestacion,
        rendicion_id=doc.rendicion_id,
        shared=doc.is_shared,
    )


def _payment_ids(rendicion: RendicionView) -> frozenset[int]:
    return frozenset(d.id for d in rendicion.support_documents if d.extraction.doc_type.is_payment)


def amount_confirmed(rendicion: RendicionView) -> bool:
    """Whether the user typed or confirmed this very monto for these very boletas."""
    review = rendicion.amount_review
    if review.document_ids is None:
        return True
    return review.confirmed_monto is not None and (
        (review.confirmed_monto, review.document_ids) == (rendicion.monto, _payment_ids(rendicion))
    )


def amount_differs(rendicion: RendicionView) -> bool:
    """Whether a typed monto is not what the documents add up to."""
    items = [to_item(d) for d in rendicion.support_documents]
    return rendicion.amount_review.typed and rendicion.monto != summarize(items).monto


def amount_needs_confirmation(rendicion: RendicionView) -> bool:
    """Whether nobody checked an unsent monto that is in doubt.

    It may add up several boletas, or it was typed before the boletas changed.
    """
    status = rendicion.status
    if status == Status.ERROR and rendicion.status_before_error is not None:
        status = rendicion.status_before_error
    if status not in EDITABLE_STATUSES or amount_confirmed(rendicion):
        return False
    return amount_differs(rendicion) or may_sum_boletas(
        [to_item(d) for d in rendicion.support_documents], rendicion.monto
    )


@dataclass(frozen=True)
class Comparison:
    """Another rendición with the same orden médica, and whether a person told them apart."""

    rendicion_id: int
    confirmed: bool
    required: bool  # it was already sent, so this one waits for the comparison


@dataclass(frozen=True)
class _Placement:
    """Where a reused document was before an attach, to put it back on rollback."""

    rendicion_id: int | None
    role: DocRole


class RendicionService:
    """Facade used by the API and the CLI."""

    def __init__(self, settings: Settings, classifier: Classifier) -> None:
        prepare_data_dir(settings)
        self.settings = settings
        self.repo = Repository(settings.db_path)
        self.store = FileStore(settings.files_dir, settings.tmp_dir, settings.max_upload_bytes)
        self.classifier = classifier
        self.batches = BatchActivity()
        self._grouping = threading.Lock()

    # ------------------------------------------------------------------ ingest

    def ingest(
        self,
        stream: BinaryIO,
        filename: str,
        relative_path: str | None,
        batch_id: str | None,
    ) -> FileResult:
        """Store, recognise and persist one uploaded file (not yet grouped).

        A duplicate that never reached a rendición joins this batch, unless the batch it
        came from is still in use.
        """
        with self.batches.track(batch_id):
            return self._ingest(stream, filename, relative_path, batch_id)

    def _ingest(
        self,
        stream: BinaryIO,
        filename: str,
        relative_path: str | None,
        batch_id: str | None,
    ) -> FileResult:
        name = sanitize_filename(filename or "archivo")
        try:
            folder = sanitize_relative_folder(relative_path)
            stored = self.store.save_stream(stream)
        except UploadError as exc:
            return FileResult(name=name, ok=False, error=str(exc))
        existing = self.repo.find_document_by_sha(stored.sha256)
        if existing is not None:
            return self._duplicate(name, existing, batch_id, folder)
        text, method = extract_text(stored.path, stored.mime)
        extraction = self.classifier.classify(
            RecognitionInput(path=stored.path, mime=stored.mime, text=text, folder=folder)
        )
        try:
            doc_id = self.repo.add_document(
                sha256=stored.sha256,
                original_name=name,
                folder=folder,
                path=stored.path,
                mime=stored.mime,
                size=stored.size,
                extraction=extraction,
                batch_id=batch_id,
            )
        except DuplicateDocumentError as exc:
            return self._duplicate(name, exc.existing, batch_id, folder)
        logger.info(
            "document %d ingested (method=%s, classifier=%s)", doc_id, method, extraction.classifier
        )
        return FileResult(
            name=name, ok=True, document_id=doc_id, doc_type=extraction.doc_type.value
        )

    def _duplicate(
        self, name: str, existing: DocumentView, batch_id: str | None, folder: str
    ) -> FileResult:
        """Report an already stored file, adopting it into the batch if it is an orphan."""
        adopted = self._adopt(existing, batch_id, folder)
        logger.info("duplicate upload of document %d (adopted=%s)", existing.id, adopted)
        return FileResult(
            name=name,
            ok=True,
            document_id=existing.id,
            duplicate=True,
            adopted=adopted,
            doc_type=existing.extraction.doc_type.value,
            rendicion_id=existing.rendicion_id,
        )

    def _adopt(self, doc: DocumentView, batch_id: str | None, folder: str) -> bool:
        """Make an ungrouped document part of the batch; True if the batch will group it."""
        if batch_id is None or doc.rendicion_id is not None:
            return False
        if doc.batch_id == batch_id:
            return True
        with self.batches.if_idle(doc.batch_id) as idle:
            return idle and self.repo.adopt_document(doc, batch_id, folder)

    # ---------------------------------------------------------------- grouping

    def group_pending(self, batch_id: str | None = None) -> GroupingResult:
        """Group ungrouped documents, possibly joining existing borrador rendiciones.

        One grouping runs at a time: two reading the same documents would both create
        rendiciones for them and leave one empty.
        """
        with self.batches.track(batch_id), self._grouping:
            return self._group_pending(batch_id)

    def _group_pending(self, batch_id: str | None) -> GroupingResult:
        pending = self.repo.ungrouped_documents(batch_id)
        result = GroupingResult()
        if not pending:
            return result
        drafts = [r.id for r in self.repo.list_rendiciones(Status.BORRADOR)]
        existing_docs = [
            d
            for d in self.repo.documents_of(drafts)
            if d.role == DocRole.SOPORTE and not d.is_shared
        ]
        items = [to_item(d) for d in pending + existing_docs]
        pending_ids = {d.id for d in pending}
        for group in group_items(items):
            new_ids = [i for i in group.doc_ids if i in pending_ids]
            if not new_ids:
                continue
            if group.rendicion_id is not None:
                rid = group.rendicion_id
                result.extended.append(rid)
                self.repo.add_event(rid, "documentos_agregados", {"document_ids": new_ids})
            else:
                rid = self.repo.create_rendicion(confidence=group.confidence, reason=group.reason)
                result.created.append(rid)
            for doc_id in new_ids:
                self.repo.set_document_rendicion(doc_id, rid)
            self.repo.set_grouping(rid, group.confidence, group.reason)
            self.refresh_summary(rid)
        logger.info(
            "grouping: %d docs, %d created, %d extended",
            len(pending),
            len(result.created),
            len(result.extended),
        )
        return result

    def refresh_summary(self, rendicion_id: int) -> None:
        """Recompute fecha/monto/tipo from documents unless the user edited them.

        Editing only tipo or fecha does not freeze the monto, or it would keep adding up
        boletas that are no longer there.
        """
        rendicion = self.repo.get_rendicion(rendicion_id)
        summary = summarize([to_item(d) for d in rendicion.support_documents])
        if rendicion.fields_locked:
            if not rendicion.amount_review.typed:
                self.repo.update_fields(rendicion_id, {"monto": summary.monto}, lock=False)
            return
        self.repo.update_fields(
            rendicion_id,
            {
                "tipo_prestacion": summary.tipo_prestacion,
                "fecha_atencion": summary.fecha_atencion,
                "monto": summary.monto,
            },
            lock=False,
        )

    # ----------------------------------------------------------------- editing

    def _require_editable(self, rendicion: RendicionView) -> None:
        if rendicion.status not in EDITABLE_STATUSES:
            raise NotEditableError(
                f"La rendición {rendicion.id} está en estado {rendicion.status} "
                "y no se puede editar"
            )

    def _require_unshared(self, doc: DocumentView) -> None:
        if doc.is_shared:
            uses = ", ".join(f"#{rid}" for rid in doc.used_in)
            raise SharedDocumentError(
                f"«{doc.original_name}» se usa en varias rendiciones ({uses}). "
                "Quítala de las otras antes de moverla, corregirla o eliminarla"
            )

    def share_order(self, doc_id: int, rendicion_ids: list[int], sha256: str) -> DocumentView:
        """Use one orden médica in more rendiciones, all or none.

        ``sha256`` is the file the user looked at and confirmed as an orden médica. The stored
        fields are not enough: the file is read again and must show nothing of a payment.
        """
        doc = self.repo.get_document(doc_id)
        targets = [rid for rid in dict.fromkeys(rendicion_ids) if rid != doc.rendicion_id]
        targets = [rid for rid in targets if rid not in doc.used_in]
        if doc.rendicion_id is None or not targets:
            raise SharedDocumentError("Elige otra rendición donde usar la orden médica")
        for rendicion_id in targets:
            self._require_editable(self.repo.get_rendicion(rendicion_id))
        if sha256 != doc.sha256:
            raise SharedDocumentError("El archivo confirmado no es este documento: revísalo")
        problem = order_fields_problem(doc) or order_file_problem(doc.path, doc.mime)
        if problem:
            logger.info("document %d refused as a shared order", doc_id)
            raise SharedDocumentError(
                f"«{doc.original_name}» no se puede usar en varias rendiciones: {problem}. "
                "Es para no cobrar dos veces la misma boleta"
            )
        self.repo.share_document(doc, targets)
        for rendicion_id in targets:
            self.refresh_summary(rendicion_id)
            self._demote_if_incomplete(rendicion_id, via="orden_compartida")
        logger.info("document %d shared with %d more rendiciones", doc_id, len(targets))
        return self.repo.get_document(doc_id)

    def unshare_order(self, doc_id: int, rendicion_id: int) -> None:
        """Take a shared orden médica out of one rendición; the others keep it."""
        doc = self.repo.get_document(doc_id)
        self._require_editable(self.repo.get_rendicion(rendicion_id))
        if not doc.is_shared or rendicion_id not in doc.used_in:
            raise SharedDocumentError("Ese documento no se comparte con esta rendición")
        self.repo.unshare_document(doc_id, rendicion_id)
        self._after_removal(rendicion_id, [doc_id])

    def checklist(self, rendicion_id: int, *, chubb: bool = True, files: bool = True) -> list[Item]:
        """What a rendición lacks or should be checked before it is sent; only reports."""
        rendicion = self.repo.get_rendicion(rendicion_id)
        if rendicion.status not in EDITABLE_STATUSES:
            return []
        tmp_dir, today = self.settings.tmp_dir, date.today()
        lock = AutomationLock.for_data_dir(self.settings.data_dir)
        items = checklist(
            self.repo,
            rendicion,
            tmp_dir,
            today,
            chubb=chubb,
            files=files,
            sending=lambda: lock.holder() is not None,
        )
        if amount_needs_confirmation(rendicion):
            doubt = (
                "El monto escrito no coincide con las boletas"
                if amount_differs(rendicion)
                else "El monto puede sumar más de una boleta"
            )
            text = f"{doubt}: confírmalo o corrígelo."
            items.insert(0, Item(Level.FALTA, None, text, Target("field", field="monto")))
        return items

    def comparisons(self, rendicion: RendicionView) -> list[Comparison]:
        """Rendiciones to compare with this one before sending it, as they share an order."""
        portal = next_portal(rendicion)
        peers = {rid for d in rendicion.documents if d.is_shared for rid in d.used_in}
        if portal is None or not peers:
            return []
        requests = self.repo.earlier_requests(portal, rendicion)
        pending = {rid for earlier in requests for rid in earlier.to_compare}
        useless = {e.rendicion_id for e in requests if not e.to_compare}
        found = []
        for rid in sorted((peers - useless | pending) - {rendicion.id}):
            try:
                pair = self.repo.pair(portal, rendicion.id, rid)
            except LookupError:  # deleted meanwhile
                continue
            found.append(Comparison(rid, pair.confirmed, rid in pending))
        return found

    def pair(self, rendicion_id: int, other_id: int) -> tuple[Pair, list[str]]:
        """Both rendiciones side by side, with what suggests that they are the same expense."""
        portal = next_portal(self.repo.get_rendicion(rendicion_id))
        if portal is None:
            raise SharedDocumentError(f"La rendición {rendicion_id} no está por enviarse")
        pair = self.repo.pair(portal, rendicion_id, other_id)
        pages: dict[int, int] = {}
        texts: dict[int, str] = {}
        for doc in (d for side in pair.sides for d in side.own if d.mime == "application/pdf"):
            pages[doc.id], texts[doc.id] = pdf_pages(doc.path)
        return pair, pair_warnings(pair, pages, texts)

    def confirm_distinct(self, rendicion_id: int, other_id: int, token: str) -> None:
        """Record that the user compared both and they are different expenses.

        ``token`` is the one of the comparison they saw; any later change makes it void.
        """
        portal = next_portal(self.repo.get_rendicion(rendicion_id))
        if portal is None:
            raise SharedDocumentError(f"La rendición {rendicion_id} no está por enviarse")
        for side in self.repo.pair(portal, rendicion_id, other_id).sides:
            for doc in side.documents:
                if not doc.path.is_file():
                    raise SharedDocumentError(
                        f"«{doc.original_name}», de la #{side.rendicion.id}, no está en el disco y "
                        "no se puede comparar. Vuelve a subir ese mismo archivo para recuperarlo"
                    )
        self.repo.confirm_distinct(portal, rendicion_id, other_id, token)
        logger.info("rendiciones %d and %d compared for %s", rendicion_id, other_id, portal)

    def edit(
        self,
        rendicion_id: int,
        *,
        tipo_prestacion: TipoPrestacion | None = None,
        fecha_atencion: date | None = None,
        monto: int | None = None,
    ) -> RendicionView:
        """Apply user edits; edited fields are no longer recomputed automatically."""
        rendicion = self.repo.get_rendicion(rendicion_id)
        self._require_editable(rendicion)
        values: dict[str, object] = {}
        if tipo_prestacion is not None:
            values["tipo_prestacion"] = tipo_prestacion
        if fecha_atencion is not None:
            values["fecha_atencion"] = fecha_atencion
        if monto is not None:
            if monto < 0:
                raise ValueError("El monto no puede ser negativo")
            values["monto"] = monto
        seen = {"monto": monto, "document_ids": sorted(_payment_ids(rendicion))}
        self.repo.update_fields(
            rendicion_id, values, lock=True, detail=seen if monto is not None else None
        )
        return self.repo.get_rendicion(rendicion_id)

    def recompute(self, rendicion_id: int) -> RendicionView:
        """Drop the user's manual values and recompute fecha/monto/tipo from documents."""
        self._require_editable(self.repo.get_rendicion(rendicion_id))
        self.repo.unlock_fields(rendicion_id)
        self.refresh_summary(rendicion_id)
        self._demote_if_incomplete(rendicion_id, via="recalculado")
        return self.repo.get_rendicion(rendicion_id)

    def confirm_amount(self, rendicion_id: int, monto: int) -> RendicionView:
        """Record that the user checked ``monto``, the one they saw, against the boletas."""
        rendicion = self.repo.get_rendicion(rendicion_id)
        if rendicion.status != Status.ERROR:
            self._require_editable(rendicion)
        if rendicion.monto != monto:
            raise AmountNotConfirmedError(
                f"El monto de la rendición {rendicion_id} cambió: revísalo y vuelve a confirmarlo"
            )
        if amount_needs_confirmation(rendicion):
            detail = {"monto": monto, "document_ids": sorted(_payment_ids(rendicion))}
            self.repo.add_event(rendicion_id, "monto_confirmado", detail)
        return self.repo.get_rendicion(rendicion_id)

    def confirm_date(self, rendicion_id: int, fecha: date) -> RendicionView:
        """Record that the user checked ``fecha``, the one they saw, against the documents."""
        rendicion = self.repo.get_rendicion(rendicion_id)
        if rendicion.fecha_atencion != fecha:
            raise DateNotConfirmedError(
                f"La fecha de la rendición {rendicion_id} cambió: revísala y vuelve a confirmarla"
            )
        detail = {
            "fecha": fecha.isoformat(),
            "documents": [
                [doc_id, doc_type, seen.isoformat() if seen else None]
                for doc_id, doc_type, seen in sorted(rendicion.date_sources, key=lambda s: s[0])
            ],
        }
        self.repo.add_event(rendicion_id, "fecha_confirmada", detail)
        return self.repo.get_rendicion(rendicion_id)

    def restore_grouping(self, rendicion_id: int, confidence: float, reason: str) -> RendicionView:
        """Put back the grouping confidence and reason a rendición had before a move was undone."""
        self._require_editable(self.repo.get_rendicion(rendicion_id))
        if not 0 <= confidence <= 1:
            raise ValueError("La confianza debe estar entre 0 y 1")
        self.repo.set_grouping(rendicion_id, confidence, reason)
        self.repo.add_event(
            rendicion_id, "agrupacion_restaurada", {"confidence": confidence, "reason": reason}
        )
        return self.repo.get_rendicion(rendicion_id)

    def edit_document(self, doc_id: int, edit: DocumentEdit) -> DocumentView:
        """Correct a document's extracted fields and refresh its rendición's summary."""
        doc = self.repo.get_document(doc_id)
        self._require_unshared(doc)
        if doc.rendicion_id is not None:
            self._require_editable(self.repo.get_rendicion(doc.rendicion_id))
        if not edit.sent:
            return doc
        before = self._documents_sum(doc.rendicion_id)
        self.repo.update_document_fields(doc_id, edit)
        if doc.rendicion_id is not None:
            after = self._documents_sum(doc.rendicion_id)
            detail = {
                "document_id": doc_id,
                "fields": sorted(edit.sent),
                "sum_changed": after is not None and after != before,
            }
            self.repo.add_event(doc.rendicion_id, "documento_editado", detail)
            self.refresh_summary(doc.rendicion_id)
            self._demote_if_incomplete(doc.rendicion_id, via="documento_editado")
        return self.repo.get_document(doc_id)

    def _documents_sum(self, rendicion_id: int | None) -> int | None:
        if rendicion_id is None:
            return None
        documents = self.repo.get_rendicion(rendicion_id).support_documents
        return summarize([to_item(d) for d in documents]).monto

    def _demote_if_incomplete(self, rendicion_id: int, *, via: str) -> None:
        """Send a lista rendición back to borrador when it lost tipo, fecha or monto.

        Also when its monto became one that needs the user's confirmation.
        """
        rendicion = self.repo.get_rendicion(rendicion_id)
        if rendicion.status != Status.LISTA:
            return
        missing = rendicion.missing_fields
        if missing:
            self.repo.transition(
                rendicion_id,
                Status.BORRADOR,
                kind="estado",
                detail={"via": via, "missing": missing},
            )
        elif amount_needs_confirmation(rendicion):
            self.repo.transition(
                rendicion_id,
                Status.BORRADOR,
                kind="estado",
                detail={"via": via, "monto_por_confirmar": True},
            )

    def move_document(self, doc_id: int, target_rendicion_id: int | None) -> RendicionView:
        """Move a document to another rendición, or to a new one when target is None."""
        result = self.move_documents([doc_id], target_rendicion_id)
        return self.repo.get_rendicion(result.rendicion_id)

    def move_documents(self, doc_ids: list[int], target_rendicion_id: int | None) -> MoveResult:
        """Move documents to one rendición (a new one when target is None).

        Every source and the target are checked before anything changes; sources left
        without documents are deleted.
        """
        docs = [self.repo.get_document(doc_id) for doc_id in dict.fromkeys(doc_ids)]
        for doc in docs:
            self._require_unshared(doc)
        sources = list(dict.fromkeys(d.rendicion_id for d in docs if d.rendicion_id is not None))
        for source_id in sources:
            self._require_editable(self.repo.get_rendicion(source_id))
        created = target_rendicion_id is None
        if target_rendicion_id is None:
            target_rendicion_id = self.repo.create_rendicion(
                confidence=1.0, reason="creada manualmente"
            )
        else:
            self._require_editable(self.repo.get_rendicion(target_rendicion_id))
        moved = [d for d in docs if d.rendicion_id != target_rendicion_id]
        result = MoveResult(rendicion_id=target_rendicion_id)
        if not moved:
            return result
        try:
            self.repo.move_documents([d.id for d in moved], target_rendicion_id)
        except SharedDocumentError:
            if created:
                self.repo.delete_rendicion(target_rendicion_id)
            raise
        self.repo.add_event(
            target_rendicion_id, "documento_movido", {"document_ids": [d.id for d in moved]}
        )
        self.repo.set_grouping(target_rendicion_id, 1.0, "ajustada manualmente")
        self.refresh_summary(target_rendicion_id)
        self._demote_if_incomplete(target_rendicion_id, via="documento_movido")
        for source_id in sources:
            if source_id == target_rendicion_id:
                continue
            removed = [d.id for d in moved if d.rendicion_id == source_id]
            if self._after_removal(source_id, removed):
                result.deleted_rendiciones.append(source_id)
        self._demote_if_incomplete(target_rendicion_id, via="documento_movido")
        return result

    def _after_removal(self, rendicion_id: int, doc_ids: list[int]) -> bool:
        """Delete the rendición if it was left empty (return True), else refresh it."""
        source = self.repo.get_rendicion(rendicion_id)
        if not source.documents:
            self.repo.delete_rendicion(rendicion_id)
            logger.info("rendicion %d removed (empty)", rendicion_id)
            return True
        self.repo.add_event(rendicion_id, "documento_quitado", {"document_ids": doc_ids})
        self.repo.set_grouping(rendicion_id, 1.0, "ajustada manualmente")
        self.refresh_summary(rendicion_id)
        self._demote_if_incomplete(rendicion_id, via="documento_quitado")
        return False

    def delete_document(self, doc_id: int) -> None:
        """Delete a document (row and file)."""
        doc = self.repo.get_document(doc_id)
        self._require_unshared(doc)
        if doc.rendicion_id is not None:
            self._require_editable(self.repo.get_rendicion(doc.rendicion_id))
        self.repo.delete_document(doc_id)
        self.store.delete(doc.path)
        if doc.rendicion_id is not None:
            self._after_removal(doc.rendicion_id, [doc_id])

    def delete_rendicion(self, rendicion_id: int) -> int:
        """Delete a rendición with its documents and files; return files removed."""
        self._require_editable(self.repo.get_rendicion(rendicion_id))
        docs = self.repo.delete_rendicion(rendicion_id)
        for doc in docs:
            self.store.delete(doc.path)
        logger.info("rendicion %d deleted with %d documents", rendicion_id, len(docs))
        return len(docs)

    def set_status(
        self, rendicion_id: int, target: Status, error_message: str | None = None
    ) -> RendicionView:
        """State-machine-validated status change; ``lista`` also needs tipo, fecha and monto."""
        updates: dict[str, object] = {}
        if target == Status.LISTA:
            rendicion = self.repo.get_rendicion(rendicion_id)
            check_transition(rendicion.status, target, rendicion.status_before_error)
            if rendicion.missing_fields:
                raise IncompleteRendicionError(rendicion_id, rendicion.missing_fields)
        if target == Status.ERROR:
            updates["error_message"] = (error_message or "Error sin detalle")[:500]
        return self.repo.transition(
            rendicion_id,
            target,
            kind="estado",
            detail={"via": "api"},
            updates=updates,
            guard=self._require_confirmed_amount if target == Status.LISTA else None,
        )

    def _require_confirmed_amount(self, rendicion: RendicionView) -> None:
        if not amount_needs_confirmation(rendicion):
            return
        differs = amount_differs(rendicion)
        problem = "no coincide con las boletas" if differs else "puede sumar más de una boleta"
        raise AmountNotConfirmedError(
            f"El monto de la rendición {rendicion.id} {problem}: "
            "confírmalo o corrígelo antes de marcarla como lista"
        )

    def attach_file(
        self, rendicion_id: int, source: Path | BinaryIO, filename: str, role: DocRole
    ) -> DocumentView:
        """Store a file and attach it to a rendición with the given role."""
        return self._attach(rendicion_id, source, filename, role)[0]

    def attach_files(
        self, rendicion_id: int, paths: Sequence[Path], role: DocRole
    ) -> list[DocumentView]:
        """Attach every file or none: a failed batch leaves the rendición as it found it."""
        main_before = self.repo.get_rendicion(rendicion_id).bonificacion_document_id
        attached: list[tuple[DocumentView, _Placement | None]] = []
        try:
            for path in paths:
                attached.append(
                    self._attach(rendicion_id, path, path.name, role, set_main=not attached)
                )
        except Exception:
            for doc, before in reversed(attached):
                if before is None:
                    self.repo.delete_document(doc.id)
                    self.store.delete(doc.path)
                else:
                    self.repo.set_document_rendicion(doc.id, before.rendicion_id)
                    self.repo.set_document_role(doc.id, before.role)
            if attached and role == DocRole.BONIFICACION_COLMENA:
                self.repo.record_fields(
                    rendicion_id,
                    {"bonificacion_document_id": main_before},
                    kind="adjuntos_revertidos",
                    detail={"document_ids": [doc.id for doc, _ in attached]},
                )
            logger.warning("rendicion %d: attach batch rolled back", rendicion_id)
            raise
        return [doc for doc, _ in attached]

    def _attach(
        self,
        rendicion_id: int,
        source: Path | BinaryIO,
        filename: str,
        role: DocRole,
        *,
        set_main: bool = True,
    ) -> tuple[DocumentView, _Placement | None]:
        """Attach one file; also return where a reused document was before (None if new).

        ``set_main=False`` attaches a Colmena comprobante without making it the main one.
        """
        rendicion = self.repo.get_rendicion(rendicion_id)
        if isinstance(source, Path):
            stored = self.store.save_path(source)
        else:
            stored = self.store.save_stream(source)
        existing = self.repo.find_document_by_sha(stored.sha256)
        before = None
        if existing is not None:
            before = _Placement(existing.rendicion_id, existing.role)
            if existing.rendicion_id not in (None, rendicion_id) or existing.is_shared:
                raise UploadError("El archivo ya pertenece a otra rendición")
            doc_id = existing.id
            self.repo.set_document_rendicion(doc_id, rendicion_id)
            self.repo.set_document_role(doc_id, role)
        else:
            text, _ = extract_text(stored.path, stored.mime)
            extraction = self.classifier.classify(
                RecognitionInput(path=stored.path, mime=stored.mime, text=text)
            )
            doc_id = self.repo.add_document(
                sha256=stored.sha256,
                original_name=sanitize_filename(filename),
                folder="",
                path=stored.path,
                mime=stored.mime,
                size=stored.size,
                extraction=extraction,
                rendicion_id=rendicion.id,
                role=role,
            )
        if role == DocRole.BONIFICACION_COLMENA and set_main:
            self.repo.record_fields(
                rendicion_id,
                {"bonificacion_document_id": doc_id},
                kind="comprobante_adjuntado",
                detail={"document_id": doc_id},
            )
        elif role == DocRole.RESPUESTA_CHUBB:
            self.repo.add_event(rendicion_id, "liquidacion_adjuntada", {"document_id": doc_id})
        else:
            self.repo.add_event(
                rendicion_id, "documento_adjuntado", {"document_id": doc_id, "role": role.value}
            )
        if rendicion.status in EDITABLE_STATUSES:
            self.refresh_summary(rendicion_id)
            self._demote_if_incomplete(rendicion_id, via="documento_adjuntado")
        return self.repo.get_document(doc_id), before
