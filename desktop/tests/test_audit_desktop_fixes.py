# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Targeted regressions for the 2026-12-19 desktop audit fixes."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QPoint, QSettings, Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QComboBox, QStatusBar, QWidget

from phonology_features.gui.controllers import inventory_dir as inv_dir_mod
from phonology_features.gui.editor import save_controller as save_ctrl_mod
from phonology_features.gui.editor import window as editor_win_mod
from phonology_features.gui.editor.save_controller import _SaveController
from phonology_features.gui.editor.window import InventoryEditor
from phonology_features.gui.main_window import MainWindow
from phonology_shared.data.inventory import Inventory

_INV = Path(__file__).resolve().parent.parent / "inventories"


def _pump(qapp: QApplication, ms: int) -> None:
    end = time.monotonic() + ms / 1000.0
    while time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.005)


def test_h3_non_utf8_json_does_not_crash_inventory_dir(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H3: Latin-1 / UTF-16 .json files in the inventories dir must
    fall back to filename labels instead of crashing startup."""
    latin1 = tmp_path / "latin1.json"
    latin1.write_bytes(
        '{"metadata": {"name": "Fran\u00e7ais"}}'.encode("latin-1")
    )
    utf16 = tmp_path / "utf16.json"
    utf16.write_bytes('{"name": "x"}'.encode("utf-16"))
    assert inv_dir_mod._read_metadata_name(str(latin1)) is None
    assert inv_dir_mod._read_metadata_name(str(utf16)) is None

    monkeypatch.setattr(
        inv_dir_mod.InventoryDirController,
        "get_inventories_dir",
        staticmethod(lambda: str(tmp_path)),
    )

    class _Host(QWidget):
        def _load_path(self, _path: str) -> bool:
            return True

    host = _Host()
    combo = QComboBox()
    settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    try:
        ctl = inv_dir_mod.InventoryDirController(host, settings, combo)  # type: ignore[arg-type]
        assert ctl is not None
        assert combo.count() >= 3  # placeholder + 2 fallback files
    finally:
        host.deleteLater()
        combo.deleteLater()


def test_h4_wait_for_save_keeps_guard_on_timeout(qapp: QApplication) -> None:
    """H4: wait_for_save must NOT clear save_in_flight on timeout while
    a background worker may still be writing."""
    host = QWidget()
    ctrl = _SaveController(host, QStatusBar(), lambda: None)  # type: ignore[arg-type]
    try:
        ctrl.save_in_flight = True
        assert ctrl.wait_for_save(timeout_ms=50) is False
        assert ctrl.save_in_flight is True
    finally:
        host.deleteLater()


def test_h5_check_unsaved_drains_or_blocks_on_timeout(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H5: check_unsaved must drain an in-flight save and return False
    if it times out, preventing Open/New from re-targeting mid-write."""
    monkeypatch.setattr(save_ctrl_mod, "show_warning", lambda *a, **k: None)
    gate = threading.Event()
    real_write = Inventory.write_atomic

    def gated_write(self: Inventory, path: str | os.PathLike[str]) -> None:
        gate.wait(10)
        real_write(self, path)

    monkeypatch.setattr(Inventory, "write_atomic", gated_write)
    a_path = tmp_path / "a.json"
    shutil.copy(_INV / "english_features.json", a_path)
    ed = InventoryEditor(load_path=str(a_path))
    try:
        ed._dirty = True
        ed._write_json(str(a_path))
        assert ed._save_in_flight is True
        # Shorten timeout inside wait_for_save to keep the test fast.
        orig_wait = ed._save_ctrl.wait_for_save
        monkeypatch.setattr(
            ed._save_ctrl,
            "wait_for_save",
            lambda timeout_ms=5000: orig_wait(timeout_ms=80),
        )
        assert ed._check_unsaved() is False
        assert ed._save_in_flight is True
        gate.set()
        _pump(qapp, 300)
        assert ed._save_in_flight is False
        assert ed._check_unsaved() is True
    finally:
        gate.set()
        _pump(qapp, 100)
        ed.deleteLater()


def test_e5_header_click_sticky_invalidated(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E5: selecting a cell or removing a column must clear the sticky
    header-click marker so re-clicking that header index selects it."""
    monkeypatch.setattr(
        editor_win_mod,
        "ask_question",
        lambda *a, **k: editor_win_mod.QMessageBox.StandardButton.Yes,
    )
    ed = InventoryEditor(load_path=str(_INV / "english_features.json"))
    ed.resize(1000, 700)
    ed.show()
    try:
        QTest.qWaitForWindowExposed(ed)
        table = ed._table
        h = table.horizontalHeader()
        assert h is not None

        def click_col(col: int) -> None:
            x = h.sectionViewportPosition(col) + h.sectionSize(col) // 2
            QTest.mouseClick(
                h.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, 5)
            )
            qapp.processEvents()

        def sel_cols() -> list[int]:
            sm = table.selectionModel()
            assert sm is not None
            return sorted({i.column() for i in sm.selectedIndexes()})

        click_col(2)
        assert sel_cols() == [2]
        assert ed._rm_seg_btn.isEnabled()

        # Cell click in another column invalidates sticky col 2.
        rect = table.visualRect(table.model().index(0, 5))
        QTest.mouseClick(
            table.viewport(), Qt.MouseButton.LeftButton, pos=rect.center()
        )
        qapp.processEvents()
        click_col(2)
        assert sel_cols() == [2]
        assert ed._rm_seg_btn.isEnabled()

        # Removing column 3 invalidates sticky col 3.
        click_col(3)
        ed._remove_segment()
        qapp.processEvents()
        assert ed._user_clicked_col is None
        click_col(3)
        assert sel_cols() == [3]
        assert ed._rm_seg_btn.isEnabled()
    finally:
        ed._dirty = False
        ed.close()
        ed.deleteLater()


def test_e6_rename_migrates_contour_metadata(qapp: QApplication) -> None:
    """E6: renaming a contour segment migrates its segment_sequences /
    segment_secondary entry to the canonical new label (and back on undo)."""
    ed = InventoryEditor(load_path=str(_INV / "german_features.json"))
    try:
        channel_key = (
            "segment_sequences"
            if ed._extra_metadata.get("segment_sequences")
            else "segment_secondary"
        )
        channel = ed._extra_metadata[channel_key]
        seg = next(iter(channel))
        before_seqs = {
            k: v
            for k, v in ed._to_inventory().sequences(seg).items()
            if len(v) > 1
        }
        assert before_seqs
        col = ed._segments.index(seg)
        new_label = seg + "X"
        ed._rename_segment_at(col, new_label)
        after_inv = ed._to_inventory()
        after_seqs = {
            k: v
            for k, v in after_inv.sequences(new_label).items()
            if len(v) > 1
        }
        assert after_seqs == before_seqs
        assert seg not in after_inv.metadata.get(channel_key, {})
    finally:
        ed.deleteLater()


def test_e7_e8_inventory_dir_watch_and_debounce(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E7: unrelated directoryChanged must not cancel a pending reload.
    E8: clear_current_path must unwatch the previous file and dir."""
    inv_dir = tmp_path / "bundled"
    other_dir = tmp_path / "other"
    inv_dir.mkdir()
    other_dir.mkdir()
    monkeypatch.setattr(
        inv_dir_mod.InventoryDirController,
        "get_inventories_dir",
        staticmethod(lambda: str(inv_dir)),
    )

    class _Host(QWidget):
        def _load_path(self, _path: str) -> bool:
            return True

    host = _Host()
    combo = QComboBox()
    settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    a = other_dir / "a.json"
    b = other_dir / "b.json"
    for p in (a, b):
        p.write_text('{"name": "x"}', encoding="utf-8")
    try:
        ctl = inv_dir_mod.InventoryDirController(host, settings, combo)  # type: ignore[arg-type]
        ctl.register_loaded_path(str(a))
        assert str(a) in ctl._watcher.files()
        ctl.clear_current_path()
        assert str(a) not in ctl._watcher.files()
        assert str(other_dir) not in ctl._watcher.directories()

        ctl.register_loaded_path(str(b))
        ctl._on_file_changed(str(b))
        assert ctl._reload_timer.isActive()
        # Unrelated sibling file churn must preserve the pending reload.
        (other_dir / "4913").write_text("", encoding="utf-8")
        ctl._on_directory_changed(str(other_dir))
        assert ctl._reload_timer.isActive()
        ctl._reload_timer.stop()
    finally:
        host.deleteLater()
        combo.deleteLater()


def test_failed_save_shows_unsaved_bullet(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOW: failed save on a clean file must set dirty via editor's
    setter so the meta-strip label shows the '•' unsaved marker."""
    monkeypatch.setattr(save_ctrl_mod, "show_warning", lambda *a, **k: None)
    p = tmp_path / "a.json"
    shutil.copy(_INV / "english_features.json", p)
    ed = InventoryEditor(load_path=str(p))

    def fail_write(_self: Inventory, _path: str | os.PathLike[str]) -> None:
        raise PermissionError("read-only disk")

    monkeypatch.setattr(Inventory, "write_atomic", fail_write)
    try:
        assert ed._dirty is False
        assert ed._file_label.text() == "a.json"
        ed._save()
        assert ed._wait_for_save(timeout_ms=3000) is True
        assert ed._dirty is True
        assert ed._file_label.text() == "a.json •"
    finally:
        ed.deleteLater()


def test_m4_show_event_refits_even_with_saved_splitter(
    window: MainWindow, qapp: QApplication
) -> None:
    """M4.1: showEvent must schedule fit_to_content even when
    has_saved_splitter is True so pane minimums don't stay stale."""
    calls: list[int] = []
    window._geom.has_saved_splitter = True
    window._did_first_show = False
    orig_fit = window._geom.fit_to_content
    window._geom.fit_to_content = lambda: calls.append(1)  # type: ignore[method-assign]
    try:
        window.show()
        t = QTimer()
        t.setSingleShot(True)
        t.timeout.connect(qapp.quit)
        t.start(50)
        qapp.exec()
        assert calls
    finally:
        window._geom.fit_to_content = orig_fit  # type: ignore[method-assign]


def test_m1_cap_counter_includes_contour_sequences(
    qapp: QApplication, tmp_path: Path
) -> None:
    """M1: editor cap counter passes contour sequences into
    inventory_cap_status so rising diphthongs match the chart."""
    inv_path = tmp_path / "rising.json"
    data: dict[str, Any] = {
        "metadata": {
            "name": "Rising",
            "segment_sequences": {
                "ja": {"Syllabic": ["-", "+"], "High": ["+", "-"]},
            },
        },
        "features": ["Syllabic", "High", "Consonantal"],
        "segments": {
            "a": {"Syllabic": "+", "High": "-", "Consonantal": "-"},
            "ja": {"Syllabic": "-", "High": "+", "Consonantal": "-"},
        },
    }
    inv_path.write_text(json.dumps(data), encoding="utf-8")
    ed = InventoryEditor(load_path=str(inv_path))
    try:
        assert ed._sequences_for_cap_counter({"a": {}, "ja": {}}) is not None
        assert "Vowels 2/" in ed._cap_label.text()
    finally:
        ed.deleteLater()
