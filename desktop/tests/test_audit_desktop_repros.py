# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Repros for open desktop findings. Each test asserts the CORRECT
behaviour, so a failure is the repro."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication

from phonology_features.gui.main_window import MainWindow, Mode
from phonology_shared.theory.feature_engine import MatchMode

_INV = Path(__file__).resolve().parent.parent / "inventories"


def _spin(qapp: QApplication, ms: int = 150) -> None:
    t = QTimer()
    t.setSingleShot(True)
    t.timeout.connect(qapp.quit)
    t.start(ms)
    qapp.exec()


def test_cancelled_close_keeps_pending_analysis(
    window: MainWindow, qapp: QApplication
) -> None:
    """closeEvent stops the debounce BEFORE asking the editor; a
    cancelled close then drops the user's last click from the analysis."""
    window.show()
    _spin(qapp)
    before = window.analysis._tab_class.toPlainText()
    window._on_segment_clicked("b", True)
    assert window._debounce.isActive()
    window._dialogs.try_close_editor = lambda: False  # user cancels
    ev = QCloseEvent()
    window.closeEvent(ev)
    assert not ev.isAccepted()
    _spin(qapp, 120)
    assert window._selected_segments == ["b"]
    assert window.analysis._tab_class.toPlainText() != before


def test_copy_disabled_without_selection(window: MainWindow) -> None:
    """Contract (e): Copy is enabled only with an active selection."""
    window._run_pending_update()
    assert window._selected_segments == []
    assert not window.analysis.copy_btn.isEnabled()


def test_match_mode_toggle_refits_pane_minimums(
    window: MainWindow, qapp: QApplication
) -> None:
    """Toggling strict->wildcard surfaces extra rows (Spanish 27->29)
    but never re-runs fit_to_content, so the feature pane keeps the
    strict-mode minimum height."""
    if window._match_mode is MatchMode.WILDCARD:
        window._toggle_match_mode()
    window.resize(1600, 1000)
    window.show()
    window._load_path(str(_INV / "spanish_features.json"))
    _spin(qapp)
    strict_min = window.feat_panel.minimumHeight()
    try:
        window._toggle_match_mode()
        _spin(qapp)
        after_toggle = window.feat_panel.minimumHeight()
        window._geom.fit_to_content()
        refit = window.feat_panel.minimumHeight()
        assert refit != strict_min, "precondition: wildcard needs more"
        assert after_toggle == refit
    finally:
        if window._match_mode is MatchMode.WILDCARD:
            window._toggle_match_mode()


def test_feat_mode_swap_disables_contrasts(
    window: MainWindow, qapp: QApplication
) -> None:
    window.show()
    window._set_mode(Mode.FEAT_TO_SEG)
    _spin(qapp)
    window._load_path(str(_INV / "spanish_features.json"))
    _spin(qapp)
    assert not window.analysis.tabs.isTabEnabled(2)
    assert window.analysis._tab_class.toPlainText().strip()


def test_other_card_rows_compact_hindi_wildcard(window: MainWindow) -> None:
    if window._match_mode is MatchMode.STRICT:
        window._toggle_match_mode()
    try:
        window._load_path(str(_INV / "hindi_features.json"))
        row = window._feat_rows["LowerLarynx"]
        assert row not in window._feat_row_pool.values()
        assert row._compact is True
    finally:
        if window._match_mode is MatchMode.WILDCARD:
            window._toggle_match_mode()


def test_panphon_prewarm_builds_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """lru_cache does not serialise concurrent first calls: a New click
    during prewarm builds the ~2 s table a second time on the UI thread."""
    import phonology_features.providers as prov
    from phonology_features.providers import panphon_provider

    built = []

    class Slow:
        def __init__(self) -> None:
            time.sleep(0.3)
            built.append(1)

    monkeypatch.setattr(panphon_provider, "PanPhonFeatureProvider", Slow)
    prov._panphon_instance.cache_clear()
    try:
        t = threading.Thread(target=prov._panphon_instance)
        t.start()
        time.sleep(0.05)
        prov._panphon_instance()
        t.join()
        assert len(built) == 1
    finally:
        prov._panphon_instance.cache_clear()
