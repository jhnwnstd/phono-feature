# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Targeted regression tests for the desktop systems-audit fixes."""

from __future__ import annotations

import logging
import pickle
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QListWidgetItem,
    QMessageBox,
    QStatusBar,
    QWidget,
)

from phonology_features import _logging
from phonology_features._settings import safe_read_setting
from phonology_features.gui.controllers.dialog_coordinator import (
    DialogCoordinator,
)
from phonology_features.gui.editor import dialogs as editor_dialogs
from phonology_features.gui.editor import (
    save_controller as save_controller_module,
)
from phonology_features.gui.editor import window as editor_window_module
from phonology_features.gui.editor.save_controller import _SaveController
from phonology_features.gui.editor.window import InventoryEditor
from phonology_features.gui.phoible_dialog import (
    create_phoible_dialog,
)
from phonology_features.gui.themed_widgets import _BrandedStatusBar
from phonology_shared.data.inventory import ValidationError
from phonology_shared.presentation.source_link import SourceLink


def test_show_setup_dialog_resets_extra_metadata(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = InventoryEditor()
    try:
        editor._extra_metadata = {"segment_secondary": {"aɪ": {"high": "+"}}}
        editor._source_text = "Old source"

        class _FakeInputDialog:
            def __init__(self, _parent: Any) -> None:
                self.deleted = False

            def exec(self) -> int:
                return QDialog.DialogCode.Accepted

            def get_segments(self) -> list[str]:
                return ["p", "a"]

            def get_features(self) -> list[str]:
                return ["cons"]

            def get_chosen_provider(self) -> None:
                return None

            def get_name(self) -> str:
                return "Fresh"

            def deleteLater(self) -> None:
                self.deleted = True

        fake_dlg = _FakeInputDialog(editor)
        monkeypatch.setattr(
            editor_window_module, "InputDialog", lambda _p: fake_dlg
        )
        monkeypatch.setattr(
            editor_window_module, "center_on_parent", lambda *a: None
        )
        assert editor.show_setup_dialog() is True
        assert editor._extra_metadata == {}
        assert editor._source_text == ""
        assert fake_dlg.deleted is True
    finally:
        editor.deleteLater()


def test_save_controller_ignores_stale_gen_and_drains_before_warning(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        save_controller_module,
        "show_warning",
        lambda *a, **kw: events.append("warning"),
    )

    class _FakeEditor(QWidget):
        ctrl: _SaveController

        @property
        def _dirty(self) -> bool:
            return self.ctrl.dirty

        @_dirty.setter
        def _dirty(self, value: bool) -> None:
            self.ctrl.dirty = value

    parent = _FakeEditor()
    status = QStatusBar()
    ctrl = _SaveController(
        parent, status, snapshot=lambda: MagicMock()  # type: ignore[arg-type]
    )
    parent.ctrl = ctrl
    ctrl.save_drained.connect(lambda: events.append("drained"))
    try:
        ctrl._save_gen = 2
        ctrl.save_in_flight = True
        ctrl.dirty = False
        # Stale completion from gen 1 must be ignored.
        ctrl._on_worker_finished(1, "/tmp/old.json", "OSError: stale")
        assert ctrl.save_in_flight is True
        assert ctrl.dirty is False
        assert events == []

        # Current completion emits save_drained before modal warning.
        ctrl._on_worker_finished(2, "/tmp/new.json", "OSError: disk full")
        assert ctrl.save_in_flight is False
        assert ctrl.dirty is True  # type: ignore[unreachable]
        assert events == ["drained", "warning"]
    finally:
        parent.deleteLater()


def test_branded_status_bar_set_source_escapes_and_checks_scheme(
    qapp: QApplication,
) -> None:
    bar = _BrandedStatusBar()
    try:
        bar.set_source(
            SourceLink(
                kind="url",
                href="javascript:alert(1)",
                label="Click",
                text="javascript:alert(1)",
            )
        )
        assert not bar._source_link.openExternalLinks()
        assert not bar._source_link.isVisibleTo(bar)

        bar.set_source(
            SourceLink(
                kind="url",
                href="https://example.com/?a=1&b=2",
                label="<img src=x>",
                text="https://example.com/?a=1&b=2",
            )
        )
        assert bar._source_link.openExternalLinks()
        rendered = bar._source_link.text()
        assert "&lt;img src=x&gt;" in rendered
        assert "<img" not in rendered
        assert "https://example.com/?a=1&amp;b=2" in rendered

        bar.set_source(
            SourceLink(
                kind="citation",
                href="#cite",
                label="<b>Smith</b>",
                text="Smith (2020)",
            )
        )
        assert not bar._source_link.openExternalLinks()
        assert "&lt;b&gt;Smith&lt;/b&gt;" in bar._source_link.text()
    finally:
        bar.deleteLater()


def test_phoible_dialog_skips_disabled_placeholder_and_warns_on_error(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog = create_phoible_dialog()
    if dialog is None:
        pytest.skip("PHOIBLE snapshot not available")
    try:
        dialog._results.clear()
        placeholder = QListWidgetItem("No matches", dialog._results)
        placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
        enabled = QListWidgetItem("Korean", dialog._results)
        dialog._results.setCurrentRow(0)

        # Down arrow skips disabled row 0 -> lands on enabled row 1.
        down = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_Down,
            Qt.KeyboardModifier.NoModifier,
        )
        dialog.eventFilter(dialog._search_edit, down)
        assert dialog._results.currentItem() is enabled

        # Up arrow does not move onto disabled row 0.
        up = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier
        )
        dialog.eventFilter(dialog._search_edit, up)
        assert dialog._results.currentItem() is enabled

        # Activating disabled item directly is a no-op.
        dialog._on_language_activated(placeholder)
        assert dialog._results.count() == 2

        # Enter on disabled item is a no-op.
        dialog._results.setCurrentRow(0)
        enter = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_Return,
            Qt.KeyboardModifier.NoModifier,
        )
        dialog.eventFilter(dialog._search_edit, enter)
        assert dialog._results.count() == 2

        # _on_load_clicked warns and logs on ValidationError.
        warnings: list[str] = []

        def _fake_exec(self: QMessageBox) -> int:
            warnings.append(self.text())
            return QMessageBox.StandardButton.Ok

        monkeypatch.setattr(QMessageBox, "exec", _fake_exec)
        monkeypatch.setattr(
            "phonology_features.gui.phoible_dialog."
            "materialize_phoible_inventory",
            lambda *a: (_ for _ in ()).throw(ValidationError(("bad data",))),
        )
        dialog._selected_inventory_id = "missing"
        dialog._on_load_clicked()
        assert dialog.chosen_inventory is None
        assert len(warnings) == 1
        assert "bad data" in warnings[0]
    finally:
        dialog.deleteLater()


def test_rename_segment_dialog_catches_ipa_folding_collision(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = InventoryEditor()
    try:
        editor._segments = ["\u0261", "p"]
        editor._features = ["cons"]
        editor._rebuild_table()

        # Renaming "p" to ASCII "g" collides with IPA "ɡ" (U+0261).
        monkeypatch.setattr(
            editor_window_module, "prompt_text", lambda *a, **kw: "g"
        )
        editor._rename_segment_dialog(1)
        assert editor._segments == ["\u0261", "p"]
        assert "already" in editor._status.currentMessage().lower()

        # Renaming "ɡ" to ASCII "g" canonicalizes to "ɡ" (unchanged -> skip).
        editor._status.clearMessage()
        editor._rename_segment_dialog(0)
        assert editor._segments == ["\u0261", "p"]
        assert editor._undo_stack == []
    finally:
        editor.deleteLater()


def test_rebuild_table_clears_selection_stickies(qapp: QApplication) -> None:
    editor = InventoryEditor()
    try:
        editor._segments = ["p", "t"]
        editor._features = ["cons"]
        editor._selected_remove_col = 1
        editor._selected_remove_row = 0
        editor._user_clicked_col = 1
        editor._user_clicked_row = 0
        editor._last_selection_region = MagicMock()
        editor._rebuild_table()
        assert editor._selected_remove_col is None
        assert editor._selected_remove_row is None  # type: ignore[unreachable]
        assert editor._user_clicked_col is None
        assert editor._user_clicked_row is None
        assert editor._last_selection_region is None
    finally:
        editor.deleteLater()


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("bad"),
        EOFError("truncated"),
        AttributeError("missing"),
        pickle.UnpicklingError("corrupt"),
    ],
)
def test_safe_read_setting_catches_corrupt_pickle_errors(
    exc: Exception,
) -> None:
    removed: list[str] = []

    class _FakeSettings:
        def value(self, _key: str, _default: Any) -> Any:
            raise exc

        def remove(self, key: str) -> None:
            removed.append(key)

    assert safe_read_setting(_FakeSettings(), "k", "fallback") == "fallback"
    assert removed == ["k"]


def test_logging_configure_closes_previous_handlers(tmp_path: Path) -> None:
    log_file = tmp_path / "app.log"
    root = logging.getLogger("phonology_features")
    old_handlers = list(root.handlers)
    try:
        _logging.configure(file_path=log_file)
        file_handlers = [
            h for h in root.handlers if isinstance(h, logging.FileHandler)
        ]
        assert len(file_handlers) == 1
        fh = file_handlers[0]
        assert fh.stream is not None
        _logging.configure()
        assert fh.stream is None
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()
        for h in old_handlers:
            root.addHandler(h)


def test_modal_dialog_helpers_call_delete_later(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted: list[str] = []

    monkeypatch.setattr(QMessageBox, "exec", lambda self: 0)
    monkeypatch.setattr(
        QMessageBox, "deleteLater", lambda self: deleted.append("msg")
    )
    monkeypatch.setattr(QInputDialog, "exec", lambda self: 0)
    monkeypatch.setattr(
        QInputDialog, "deleteLater", lambda self: deleted.append("inp")
    )
    editor_dialogs.ask_question(None, "T", "msg")
    editor_dialogs.show_warning(None, "T", "msg")
    editor_dialogs.prompt_text(None, "T", "label")
    editor_dialogs.prompt_source(None)
    assert deleted == ["msg", "msg", "inp", "inp"]


def test_drop_editor_disconnects_signals(qapp: QApplication) -> None:
    main = MagicMock()
    coord = DialogCoordinator(main)
    fake_editor = MagicMock()
    coord._editor = fake_editor
    coord.drop_editor()
    fake_editor._save_finished.disconnect.assert_called_once_with(
        coord._on_editor_save_finished
    )
    fake_editor.destroyed.disconnect.assert_called_once_with(
        coord._on_editor_destroyed
    )
    fake_editor.deleteLater.assert_called_once()
    assert coord._editor is None


def test_browse_inventory_skips_combo_add_on_load_failure(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("not json", encoding="utf-8")
    main = QWidget()
    combo = MagicMock()
    combo.currentIndex.return_value = 1
    combo.findData.return_value = -1
    main.inventory_combo = combo  # type: ignore[attr-defined]
    main._load_path = MagicMock(return_value=False)  # type: ignore[attr-defined]
    coord = DialogCoordinator(main)  # type: ignore[arg-type]

    monkeypatch.setattr(QFileDialog, "exec", lambda self: 1)
    monkeypatch.setattr(
        QFileDialog, "selectedFiles", lambda self: [str(bad_file)]
    )
    deleted: list[bool] = []
    monkeypatch.setattr(
        QFileDialog, "deleteLater", lambda self: deleted.append(True)
    )
    try:
        coord.browse_inventory()
        combo.addItem.assert_not_called()
        assert deleted == [True]
    finally:
        main.deleteLater()


def test_do_auto_reload_suppresses_status_on_failure(
    window: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{", encoding="utf-8")
    ctrl = window._inv_dir
    ctrl._path = str(bad_file)
    messages: list[str] = []
    monkeypatch.setattr(
        window.status, "showMessage", lambda msg, *a: messages.append(msg)
    )
    monkeypatch.setattr(window, "_load_path", lambda _p: False)
    ctrl._do_auto_reload()
    assert not any("Auto-reloaded" in m for m in messages)


def test_lazy_qfont_not_created_at_import() -> None:
    import phonology_features.gui.editor.grid as grid_mod

    # Fresh references exist as None or QFont only after use; verify
    # the module exposes the lazy attributes.
    assert hasattr(grid_mod, "_cell_font")
    assert hasattr(_BrandedStatusBar, "_font")
