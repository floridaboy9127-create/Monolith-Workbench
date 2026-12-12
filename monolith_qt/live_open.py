"""Safe adoption of an immutable checkpoint before a main-canvas live session.

This module deliberately stops at the lifecycle boundary.  It downloads and
parses the authorized immutable head, asks the live service to confirm that
exact revision/digest epoch, re-checks the user's local document, and only then
adopts it in place.  The operation/lease controller lives in
``live_collaboration``; the panel only presents these two collaborators.
"""

from __future__ import annotations

import os

from PySide6.QtCore import QObject, Signal

from monolith_core.model_document import DEFAULT_DOCUMENT_RESOURCE_POLICY
from monolith_qt.collaboration_capture import RevisionTarget
from monolith_qt.commands import _DocumentLoadWorker, _confirm_leave_current


class LiveOpenCoordinator(QObject):
    """One cancellable, generation-guarded Open Live transaction."""

    changed = Signal()

    def __init__(self, context, collaboration_session, controller, parent=None):
        super().__init__(parent)
        self.context = context
        self.session = collaboration_session
        self.controller = controller
        self.busy = False
        self.message = ""
        self._serial = 0
        self._group = None
        self._verified = None
        self._worker = None
        self._parsed = None
        self._project_id = None
        self._document_id = None
        self._actor_id = None
        self._confirmed_generation = None
        self._retry_count = 0

    def _set_message(self, message):
        self.message = str(message or "")
        self.changed.emit()

    def _selection_is_current(self, serial):
        session = self.session
        project = getattr(session, "project", None)
        return bool(
            self.busy
            and serial == self._serial
            and session.state == "joined"
            and isinstance(project, dict)
            and project.get("id") == self._project_id
            and session.document_id == self._document_id
            and session.account == self._actor_id
        )

    def open(self, parent):
        """Begin opening the selected shared document on the main canvas."""
        if self.busy or self.controller.active:
            return False
        session = self.session
        project = getattr(session, "project", None)
        transport = getattr(session, "transport", None)
        if (session.state != "joined" or not isinstance(project, dict)
                or session.document_id is None or session.account is None):
            self._set_message("Join a project and select a shared document first.")
            return False
        if transport is None or not transport.room_live:
            self._set_message(
                "This room supports chat and revisions, but not live canvas editing."
            )
            return False
        if not _confirm_leave_current(
                self.context, parent, "Open Live Document"):
            self._set_message("Open Live cancelled; the current canvas was kept.")
            return False

        self._serial += 1
        self.busy = True
        self._group = object()
        self._project_id = project["id"]
        self._document_id = session.document_id
        self._actor_id = session.account
        self._confirmed_generation = self.context.document.edit_generation()
        self._retry_count = 0
        self._set_message("Resolving the current shared checkpoint…")
        self._fetch_head(self._serial)
        return True

    def _fetch_head(self, serial):
        if not self._selection_is_current(serial):
            return

        def ready(revision_id, error):
            if not self._selection_is_current(serial):
                return
            if revision_id is None:
                self._finish(error or "No current shared revision is available.")
                return
            self._set_message("Downloading and verifying the shared checkpoint…")
            self.session.fetch_revision(
                revision_id,
                lambda verified, message: self._downloaded(
                    serial, revision_id, verified, message),
                group=self._group,
            )

        self.session.fetch_current_revision(ready, group=self._group)

    def _downloaded(self, serial, revision_id, verified, error):
        if not self._selection_is_current(serial):
            if verified is not None:
                verified.close()
            return
        if verified is None:
            self._finish(error or "The checkpoint download did not complete.")
            return
        if verified.manifest.revision_id != revision_id:
            verified.close()
            self._finish("The downloaded checkpoint identity did not match the head.")
            return
        self._verified = verified
        self._set_message("Validating the shared document…")
        limit = min(
            int(self.session.max_bytes),
            DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes,
        )
        worker = self._worker = _DocumentLoadWorker(
            os.fspath(verified.path), limit,
            repository=self.context.asset_repository,
        )
        # The production loader emits ``(document, loaded_revision)`` so the
        # ordinary Open path can bind the revision read in the same snapshot.
        # Live Open already pins the independently verified ``revision_id``
        # above, and older loader-compatible test doubles emit only the
        # document.  Accept both signal shapes at this adapter boundary; the
        # verified live epoch remains the sole revision authority here.
        worker.done.connect(
            lambda document, *_loaded_revision: self._parsed_ready(
                serial, revision_id, document))
        worker.failed.connect(
            lambda error, phase: self._parse_failed(serial, error, phase))
        worker.finished.connect(lambda: self._worker_finished(worker))
        worker.start()

    def _worker_finished(self, worker):
        if self._worker is worker:
            self._worker = None
        worker.deleteLater()
        # A cancelled/stale worker still owned the verified temporary folder
        # until its final read.  It is now safe to remove.
        if not self.busy:
            self._close_verified()

    def _parse_failed(self, serial, error, phase):
        if not self._selection_is_current(serial):
            return
        label = "read" if phase == "read" else "parse"
        self._finish("The shared checkpoint failed its %s validation: %s" %
                     (label, error))

    def _parsed_ready(self, serial, revision_id, document):
        if not self._selection_is_current(serial):
            return
        verified = self._verified
        if verified is None or verified.manifest.revision_id != revision_id:
            self._finish("The checkpoint changed while it was being validated.")
            return
        self._parsed = document
        epoch = {
            "checkpoint_id": revision_id,
            "checkpoint_digest": "sha256:" + verified.manifest.sha256,
        }
        self._set_message("Confirming the live checkpoint epoch…")
        self.session.transport.open_live_document(
            self._project_id, self._document_id, epoch,
            lambda response: self._live_opened(serial, epoch, response),
            group=self._group,
        )

    def _live_opened(self, serial, epoch, response):
        if not self._selection_is_current(serial):
            return
        if not response.ok:
            if (response.status == 409
                    and response.data.get("error") == "stale_live_epoch"
                    and self._retry_count < 1):
                self._retry_count += 1
                self._close_verified()
                self._parsed = None
                self._set_message(
                    "The shared head advanced while opening; verifying the new checkpoint…"
                )
                self._fetch_head(serial)
                return
            self._finish(self._open_error(response))
            return

        # Strict service-response validation happens before the current canvas
        # is touched.  start() performs it and installs live mode; to keep that
        # ordering, validate through the controller's side-effect-free helper.
        try:
            self.controller.validate_start(
                self._project_id, self._document_id, epoch, response.data)
        except (TypeError, ValueError, RuntimeError) as error:
            self._finish("The live service returned an invalid open response: %s" % error)
            return

        parent = self.parent()
        document = self.context.document
        if document.edit_generation() != self._confirmed_generation:
            if not _confirm_leave_current(
                    self.context, parent, "Open Live Document"):
                self._finish(
                    "Open Live cancelled because the current canvas changed while loading."
                )
                return

        barrier = getattr(self.context, "edit_barrier", None)
        if barrier is not None:
            barrier.acquire()
        try:
            document.replace_state_from(self._parsed)
            # The adopted remote checkpoint is not a local bound path.  A
            # later ordinary Save therefore goes through Save As instead of
            # overwriting the document that happened to be open beforehand.
            self.context._last_save_path = None
            self.context._last_known_revision = None
            # The verified checkpoint is the authority for this newly adopted
            # document lineage even though it has no local file path.  Record
            # that base in the existing working-copy ledger so Leave Live ->
            # Publish Revision cannot be rejected as ancestry-free.
            self.session.working_copy.adopted(
                document.persist_lineage(), document.persist_generation(),
                RevisionTarget(
                    self._project_id, self._document_id,
                    epoch["checkpoint_id"],
                ),
            )
            self.context.repaint()
            self.controller.start(
                self._project_id, self._document_id, self._actor_id,
                epoch, response.data,
            )
        except Exception as error:
            # replace_state_from() is atomic at its adoption boundary; if the
            # controller refuses afterward it restores conventional editing.
            try:
                self.controller.stop("Live mode could not start.", release=False)
            except Exception:
                pass
            self._finish("Open Live failed safely: %s" % error)
            return
        finally:
            if barrier is not None:
                barrier.release()

        self._finish("", success=True)

    @staticmethod
    def _open_error(response):
        code = response.data.get("error")
        if code == "live_checkpoint_required":
            return "Publish an immutable revision before opening this document live."
        if code == "stale_live_epoch":
            return "The shared checkpoint changed. Try Open Live again."
        if response.status == 403:
            return "This account may view the document but cannot open it live."
        if response.status in (401, 404):
            return "The selected shared document is no longer available to this account."
        return "The live service could not open this document."

    def cancel(self, message="Open Live cancelled."):
        if not self.busy:
            return
        self._serial += 1
        group, self._group = self._group, None
        if group is not None:
            self.session.transport.cancel(group)
        self.busy = False
        self._parsed = None
        if self._worker is None:
            self._close_verified()
        self._set_message(message)

    def _finish(self, message, *, success=False):
        group, self._group = self._group, None
        if group is not None:
            self.session.transport.cancel(group)
        self.busy = False
        self._parsed = None
        if self._worker is None:
            self._close_verified()
        if success:
            self.message = ""
            self.changed.emit()
        else:
            self._set_message(message)

    def _close_verified(self):
        verified, self._verified = self._verified, None
        if verified is not None:
            verified.close()

    def shutdown(self):
        """Invalidate callbacks, join the loader, then remove staged bytes.

        ``_DocumentLoadWorker`` is deliberately unparented and may still be
        reading the verified temporary package.  Application teardown must
        not destroy its QThread or remove that package until ``run()`` has
        returned.  ``wait()`` is the worker's documented join primitive and
        is safe here because cancellation/generation invalidation happens
        first, so any queued ``done``/``failed`` callback is already inert.
        """
        self.cancel("Open Live stopped.")
        if not self.busy:
            self._serial += 1
        worker = self._worker
        if worker is None:
            self._close_verified()
            return
        worker.wait()
        # The queued finished callback may not run while the GUI thread is
        # synchronously joining. Perform its ownership cleanup here; a later
        # delivery is harmless because both operations are idempotent.
        if self._worker is worker:
            self._worker = None
        worker.deleteLater()
        self._close_verified()


__all__ = ["LiveOpenCoordinator"]
