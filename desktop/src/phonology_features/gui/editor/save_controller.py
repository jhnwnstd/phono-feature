# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Background save coordinator for the inventory editor.

Owns the save state machine: ``save_in_flight``, ``dirty``,
``draining_save`` flags, plus the QObject signals (``save_finished``,
``save_drained``) that carry the save worker's completion back to
the main thread.

A QObject subclass because pyqtSignal must be a class attribute on
a QObject. Holds a back reference to the InventoryEditor so it can
call back into the grid serialization (``_to_inventory``) and the
existing modal helpers (``show_warning``, ``ask_question``). The
editor still owns the table widget, the undo stack, and the
inventory name; this controller owns only the save lifecycle.

Snapshot semantics: ``request_save`` captures ``_to_inventory``
synchronously (validation on the main thread) and clears ``dirty``,
then the disk write runs on a worker thread. Any edit between snapshot
and completion re-dirties via the normal chokepoint (``_push_undo``),
so the completion handler does NOT touch ``dirty`` on the success path.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QMessageBox

from phonology_features._logging import get_logger
from phonology_features.gui.editor.dialogs import ask_question, show_warning
from phonology_shared.data.inventory import (
    Inventory,
    ValidationError,
)

if TYPE_CHECKING:
    from PyQt6.QtWidgets import QStatusBar

    from phonology_features.gui.editor.window import InventoryEditor

_log = get_logger(__name__)


class _SaveController(QObject):
    """Save state machine + background worker coordinator.

    Public state (tests and the editor read/write these directly):
        save_in_flight: True between save start and worker completion.
        dirty: True when the in-memory grid has unsaved edits.
        draining_save: True while wait_for_save is running a nested
            QEventLoop (used to gate user-triggered file actions so
            they don't re-enter mid-drain).

    Public signals:
        save_finished(path, error): emitted from the save worker
            thread; Qt picks QueuedConnection automatically for
            cross-thread emit, so the slot runs on the main thread.
        save_drained(): emitted from _on_save_finished after the
            state flags settle, on the main thread. wait_for_save
            connects loop.quit to this so a worker that fired BEFORE
            the wait was set up still triggers the quit: the queued
            save_finished dispatches inside the nested loop, runs
            _on_save_finished, which direct-connect emits save_drained
            into the freshly-connected loop.quit. Connecting loop.quit
            to save_finished itself would miss this case because queued
            signals capture their slot list at emit time, so a slot
            connected after the emit never runs.
    """

    save_finished = pyqtSignal(str, str)
    _worker_finished = pyqtSignal(int, str, str)
    save_drained = pyqtSignal()

    def __init__(
        self,
        editor: InventoryEditor,
        status_bar: QStatusBar,
        snapshot: Callable[[], Inventory],
    ) -> None:
        super().__init__(editor)
        self._b = editor
        self._status = status_bar
        # Callback into the editor's grid serializer, held as a
        # callable so the controller never touches grid internals.
        self._snapshot = snapshot
        self.save_in_flight: bool = False
        self.dirty: bool = False
        self.draining_save: bool = False
        self._save_gen: int = 0
        self._worker_finished.connect(self._on_worker_finished)

    # ------------------------------------------------------------------
    # Save entry / completion
    # ------------------------------------------------------------------
    def request_save(self, path: str) -> None:
        """Save the grid via the shared Inventory contract.

        Validation and Inventory construction run on the main thread
        (they touch grid widgets); the disk write runs on a worker so
        a slow or network disk does not freeze the window for hundreds
        of ms. The atomic write means a reader sees either the old or
        the new file, never a half-written one. The re-entrancy guard
        (``save_in_flight``) drops a second click rather than racing
        two writers on the same path. Completion hops back via the
        ``save_finished`` signal (cross-thread queued), so the worker
        never touches GUI state and dirty/status mutate only on the
        main thread.
        """
        basename = os.path.basename(path)
        if self.save_in_flight:
            _log.info("save rejected (already in flight): %s", basename)
            self._status.showMessage("Save already in progress; ignored.")
            return
        try:
            inventory = self._snapshot()
        except ValidationError as e:
            _log.warning(
                "save aborted: grid failed validation (%d issue%s)",
                len(e.issues),
                "" if len(e.issues) == 1 else "s",
            )
            show_warning(
                self._b,
                "Cannot save inventory",
                "The grid does not satisfy the inventory contract:\n\n"
                + "\n".join(f"• {issue}" for issue in e.issues),
            )
            return

        self.save_in_flight = True
        self._save_gen += 1
        gen = self._save_gen
        # Clear dirty at snapshot time. Any edit before completion
        # re-dirties via _push_undo. Without this clear here,
        # _on_save_finished would unconditionally clear dirty and
        # silently mark post-snapshot edits as saved, losing them on
        # close-without-save.
        self.dirty = False
        _log.info(
            "save start: %s (%d segments, %d features)",
            basename,
            len(inventory.segments),
            len(inventory.features),
        )
        self._status.showMessage(f"Saving {basename}...")

        def worker() -> None:
            # ``err`` defaults non-empty so a BaseException past the
            # inner ``except Exception`` (KeyboardInterrupt, SystemExit)
            # still makes the ``finally`` emit a failure completion; the
            # main thread then clears ``save_in_flight`` and the user is
            # not told "saved" on an unwritten file. Cleared to "" only
            # on the success path.
            err: str = "save interrupted unexpectedly"
            try:
                inventory.write_atomic(path)
                err = ""
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                _log.exception("save worker failed: %s", basename)
            finally:
                try:
                    self._worker_finished.emit(gen, path, err)
                except RuntimeError:
                    # The window was destroyed mid-write (close drain
                    # timed out, Qt deleted the C++ widget), so PyQt
                    # raises "wrapped C/C++ object has been deleted" on
                    # this thread. Harmless (already shutting down), but
                    # log it to avoid the silent thread death the finally
                    # block exists to prevent.
                    _log.debug(
                        "save worker: receiver destroyed before "
                        "completion emit: %s",
                        basename,
                    )

        threading.Thread(target=worker, daemon=True).start()

    def _on_worker_finished(self, gen: int, path: str, error: str) -> None:
        """Gate internal worker completions on generation before
        dispatching state updates and public ``save_finished``."""
        if gen != self._save_gen:
            _log.debug(
                "ignoring stale save completion (gen %d != %d): %s",
                gen,
                self._save_gen,
                os.path.basename(path),
            )
            return
        self._on_save_finished(path, error)

    def _on_save_finished(self, path: str, error: str) -> None:
        """Main-thread completion handler for the background save.
        ``error`` is empty on success; otherwise the worker's
        ``TypeName: message`` string (or its interrupted-save default).

        Emit ``save_drained`` BEFORE presenting any modal warning so
        ``wait_for_save``'s timeout timer does not expire while the user
        is reading the dialog.
        """
        self.save_in_flight = False
        basename = os.path.basename(path)
        if error:
            # Snapshot didn't reach disk; in-memory state diverges
            # from the file. Re-dirty through the editor's setter so
            # both the close guard and the meta-strip unsaved bullet
            # reflect the unsaved state.
            self._b._dirty = True
            _log.warning("save failed: %s: %s", basename, error)
            self.save_drained.emit()
            self.save_finished.emit(path, error)
            show_warning(
                self._b,
                "Save failed",
                f"Could not write '{path}':\n{error}",
            )
        else:
            # Success: do NOT touch dirty. It was cleared at save start
            # and re-set by any concurrent edit via _push_undo, which
            # is the authoritative source here. The write is confirmed,
            # so adopt the path as the backing file now (not
            # optimistically at start) and refresh the title + meta.
            _log.info("save complete: %s", basename)
            self._b._current_path = path
            self._b._update_title()
            self._status.showMessage(f"Saved to {basename}")
            self.save_drained.emit()
            self.save_finished.emit(path, error)

    # ------------------------------------------------------------------
    # Drain helpers (Save+Close, Save-As, post-close)
    # ------------------------------------------------------------------
    def wait_for_save(self, timeout_ms: int = 5000) -> bool:
        """Block on a nested QEventLoop until the background save
        completes or ``timeout_ms`` elapses. Returns True if the
        save finished, False on timeout.

        Used by check_unsaved (Save+Close flow), the Save-As path
        (drain before second write), and the editor's closeEvent
        (post-close cleanup). Without this, a window close while
        the save thread is still running would let the worker emit
        save_finished on a QObject that's being destroyed by Qt.
        """
        if not self.save_in_flight:
            return True
        from PyQt6.QtCore import QEventLoop, QTimer

        loop = QEventLoop()
        self.save_drained.connect(loop.quit)
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        timer.start(timeout_ms)
        self.draining_save = True
        try:
            loop.exec()
        finally:
            self.draining_save = False
            timer.stop()
            try:
                self.save_drained.disconnect(loop.quit)
            except TypeError:
                # Disconnect raises TypeError if the signal-slot pair
                # is no longer connected. Benign: nothing to clean up.
                pass
        completed = not self.save_in_flight
        if not completed:
            # Keep save_in_flight True while the worker may still be
            # writing to disk; releasing it early lets a second save
            # race the first and corrupt or overwrite newer edits.
            _log.warning(
                "save drain timed out after %d ms; keeping the "
                "in-flight guard set while the worker may still run",
                timeout_ms,
            )
        return completed

    def check_unsaved(self) -> bool:
        """Return True if it's OK to discard changes (or there are
        none). Used by the editor's closeEvent and the Open File
        flow."""
        # Drain any in-flight save first: dirty was cleared at snapshot
        # time, so proceeding while the worker still writes lets Open
        # or New point the editor at the wrong file when the late
        # completion updates _current_path.
        if self.save_in_flight and not self.wait_for_save():
            return False
        if not self.dirty:
            return True
        reply = ask_question(
            self._b,
            "Unsaved changes",
            "You have unsaved changes. Discard them?",
            buttons=(
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel
            ),
            default=QMessageBox.StandardButton.Cancel,
        )
        if reply == QMessageBox.StandardButton.Save:
            # The editor's _save() handles "no current path -> Save
            # As" routing; route back through it rather than
            # duplicating the dialog logic here.
            self._b._save()
            # _save is async (background thread + signal). Block
            # until the worker finishes so ``not dirty`` reflects
            # the ACTUAL outcome. Without the wait, dirty is still
            # True at this point and Close would get refused even
            # though the user asked for Save+Close.
            self.wait_for_save()
            return bool(not self.dirty)
        return bool(reply == QMessageBox.StandardButton.Discard)
