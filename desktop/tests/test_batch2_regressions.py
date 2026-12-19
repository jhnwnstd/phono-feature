# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Targeted regression tests for batch 2 desktop fixes."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication

from phonology_features._settings import SettingsKey, write_setting
from phonology_features.gui.main_window import MainWindow, Mode
from phonology_features.gui.widgets import SegmentState
from phonology_shared.chart.consonants import VOWEL_GROUP_NAME
from phonology_shared.presentation.palette import C, get_theme_name
from phonology_shared.theory.feature_engine import MatchMode

_INVENTORIES = Path(__file__).resolve().parent.parent / "inventories"


# ---------------------------------------------------------------------------
# 1. Undo / Complete class
# ---------------------------------------------------------------------------


def test_undo_skips_segments_from_hidden_class(window: MainWindow) -> None:
    """Hiding a class after Clear prunes its segments from Undo."""
    vowel_segs = window.engine.grouped_segments[VOWEL_GROUP_NAME]  # type: ignore[union-attr]
    vowel = vowel_segs[0]
    window._on_segment_clicked("b", True)
    window._on_segment_clicked(vowel, True)
    window._run_pending_update()

    window._clear_then_activate(Mode.SEG_TO_FEAT)
    assert window.undo_seg_btn.isVisibleTo(window.seg_panel)

    window._set_class_visible(VOWEL_GROUP_NAME, False)
    window._undo_clear()

    assert window._selected_segments == ["b"]
    assert vowel not in window._selected_segments
    assert all(
        btn._state == SegmentState.DEFAULT
        for btn in window._seg_buttons[vowel]
    )


def test_hiding_only_class_in_undo_hides_undo_button(
    window: MainWindow,
) -> None:
    """If hiding a class empties the Undo snapshot, hide Undo too."""
    vowel = window.engine.grouped_segments[VOWEL_GROUP_NAME][0]  # type: ignore[union-attr]
    window._on_segment_clicked(vowel, True)
    window._run_pending_update()

    window._clear_then_activate(Mode.SEG_TO_FEAT)
    assert window.undo_seg_btn.isVisibleTo(window.seg_panel)

    window._set_class_visible(VOWEL_GROUP_NAME, False)
    assert window._clear_undo is None
    assert not window.undo_seg_btn.isVisibleTo(window.seg_panel)


def test_complete_class_skips_hidden_segments(window: MainWindow) -> None:
    """Complete class must never select segments belonging to hidden classes."""
    vowel = window.engine.grouped_segments[VOWEL_GROUP_NAME][0]  # type: ignore[union-attr]
    window._set_class_visible(VOWEL_GROUP_NAME, False)
    window.analysis.set_suggested_segments([vowel, "b"])
    window._on_complete_class_requested()

    assert "b" in window._selected_segments
    assert vowel not in window._selected_segments
    assert all(
        btn._state == SegmentState.DEFAULT
        for btn in window._seg_buttons[vowel]
    )


def test_complete_class_only_hidden_does_not_add_or_clear_undo(
    window: MainWindow,
) -> None:
    """When all suggested segments are hidden, Complete class is a no-op."""
    vowel = window.engine.grouped_segments[VOWEL_GROUP_NAME][0]  # type: ignore[union-attr]
    window._on_segment_clicked("b", True)
    window._clear_then_activate(Mode.SEG_TO_FEAT)
    saved_undo = window._clear_undo
    assert saved_undo is not None

    window._set_class_visible(VOWEL_GROUP_NAME, False)
    window.analysis.set_suggested_segments([vowel])
    window._on_complete_class_requested()

    assert window._selected_segments == []
    assert window._clear_undo == saved_undo


def test_clear_with_only_opposite_mode_saved_state_hides_undo(
    window: MainWindow,
) -> None:
    """Clear in an empty active mode must not show a dead Undo button."""
    window._on_segment_clicked("b", True)
    window._mode_ctrl.saved_seg_state = ["b"]
    window._mode_ctrl.saved_feat_state = {}
    window._mode_ctrl.mode = Mode.FEAT_TO_SEG
    window._selected_segments.clear()
    window._selected_features.clear()

    window._clear_then_activate(Mode.FEAT_TO_SEG)
    assert window._clear_undo is None
    assert not window.undo_feat_btn.isVisibleTo(window.feat_panel)
    assert not window.undo_seg_btn.isVisibleTo(window.seg_panel)


def test_second_empty_clear_preserves_undo_state(window: MainWindow) -> None:
    """A second Clear that changes nothing must keep the Undo snapshot."""
    window._on_segment_clicked("b", True)
    window._on_segment_clicked("d", True)
    window._run_pending_update()

    window._clear_then_activate(Mode.SEG_TO_FEAT)
    assert window._clear_undo is not None
    assert window.undo_seg_btn.isVisibleTo(window.seg_panel)

    # Second Clear with nothing selected.
    window._clear_then_activate(Mode.SEG_TO_FEAT)
    assert window._clear_undo is not None
    assert window.undo_seg_btn.isVisibleTo(window.seg_panel)

    window._undo_clear()
    assert window._selected_segments == ["b", "d"]


def test_undo_preserves_exact_selection_order(window: MainWindow) -> None:
    """Undo restores selection in click order, not grid insertion order."""
    # Choose segments in reverse of typical grid order.
    order = ["k", "d", "b"]
    for seg in order:
        window._on_segment_clicked(seg, True)
    window._run_pending_update()
    assert window._selected_segments == order

    window._clear_then_activate(Mode.SEG_TO_FEAT)
    window._undo_clear()
    assert window._selected_segments == order


# ---------------------------------------------------------------------------
# 2. Fresh-install splitter height
# ---------------------------------------------------------------------------


def test_fresh_install_fits_vsplit_after_show(
    qapp: QApplication, tmp_path: Path
) -> None:
    """Fresh launch must defer vsplit sizing until visible so the initial
    analysis pane height matches the laid-out window instead of pre-show
    default geometry.
    """
    settings_dir = tmp_path / "fresh_settings"
    settings_dir.mkdir()
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    for fmt in (QSettings.Format.NativeFormat, QSettings.Format.IniFormat):
        QSettings.setPath(fmt, QSettings.Scope.UserScope, str(settings_dir))

    w = MainWindow(startup_path=str(_INVENTORIES / "hayes_features.json"))
    # Pre-show vsplit must not have been forced to the 15/15 bogus split.
    assert w._vsplit.sizes() != [15, 15]
    assert not w._geom.has_saved_splitter

    w.resize(1536, 1080)
    w.show()
    qapp.processEvents()
    qapp.processEvents()

    # On 1536x1080 with Hayes, the analysis pane gets more than the 252 px
    # minimum floor once post-show fit_to_content runs.
    assert w._vsplit.sizes()[1] > 252
    assert w.analysis.height() == w._vsplit.sizes()[1]
    w.close()


def test_close_before_show_does_not_persist_splitter_state(
    qapp: QApplication, tmp_path: Path
) -> None:
    """Closing a window that was never shown must not persist seed splitters."""
    settings_dir = tmp_path / "unshown_settings"
    settings_dir.mkdir()
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    for fmt in (QSettings.Format.NativeFormat, QSettings.Format.IniFormat):
        QSettings.setPath(fmt, QSettings.Scope.UserScope, str(settings_dir))

    w = MainWindow(startup_path=str(_INVENTORIES / "hayes_features.json"))
    w._settings.remove(str(SettingsKey.HSPLIT_STATE))
    w._settings.remove(str(SettingsKey.VSPLIT_STATE))
    w.close()

    assert w._settings.value(str(SettingsKey.VSPLIT_STATE)) is None
    assert w._settings.value(str(SettingsKey.HSPLIT_STATE)) is None


# ---------------------------------------------------------------------------
# 3. Blank analysis pane after switching inventory
# ---------------------------------------------------------------------------


def test_analysis_pane_populated_after_switching_inventory(
    window: MainWindow, qapp: QApplication
) -> None:
    """Switching inventory when visible must not leave analysis tabs blank."""
    window.show()
    qapp.processEvents()
    qapp.processEvents()

    window._load_path(str(_INVENTORIES / "spanish_features.json"))
    assert window.analysis._tab_class.toPlainText().strip() != ""
    assert window.analysis._tab_features.toPlainText().strip() != ""
    assert window.analysis._tab_contrasts.toPlainText().strip() != ""


# ---------------------------------------------------------------------------
# 4. Match mode toggle styling + Other card compact density
# ---------------------------------------------------------------------------


def test_toggle_match_mode_styles_new_and_other_rows(
    window: MainWindow,
) -> None:
    """Toggling wildcard mode immediately applies active theme, mode
    interactivity, and compact density (including Other-card rows).
    """
    if window._match_mode is MatchMode.WILDCARD:
        window._toggle_match_mode()
    if get_theme_name() != "light":
        window._theme.toggle()
    try:
        window._load_path(str(_INVENTORIES / "spanish_features.json"))
        strict_feats = set(window._feat_rows)
        window._set_mode(Mode.FEAT_TO_SEG)
        window._theme.toggle()  # dark theme while all-0 rows are hidden

        window._toggle_match_mode()
        new_feats = set(window._feat_rows) - strict_feats
        assert new_feats, "expected Spanish wildcard mode to reveal all-0 rows"

        for feat in new_feats:
            row = window._feat_rows[feat]
            assert row._panel_active is True
            assert row.plus_btn.isVisibleTo(window.feat_panel)
            assert not row.badge.isVisibleTo(window.feat_panel)
            assert row._compact is True
            assert row.height() == 26
            assert C["text"] in row.name_label.styleSheet()
    finally:
        write_setting(
            window._settings, SettingsKey.MATCH_MODE, str(MatchMode.STRICT)
        )
        write_setting(window._settings, SettingsKey.THEME, "light")


def test_other_card_rows_get_compact_in_seg_mode(window: MainWindow) -> None:
    """Newly revealed Other-card rows in SEG mode show badge and compact."""
    if window._match_mode is MatchMode.WILDCARD:
        window._toggle_match_mode()
    try:
        window._load_path(str(_INVENTORIES / "spanish_features.json"))
        strict_feats = set(window._feat_rows)
        window._set_mode(Mode.SEG_TO_FEAT)

        window._toggle_match_mode()
        new_feats = set(window._feat_rows) - strict_feats
        assert "LowerLarynx" in new_feats
        row = window._feat_rows["LowerLarynx"]
        assert row._panel_active is False
        assert row.badge.isVisibleTo(window.feat_panel)
        assert not row.plus_btn.isVisibleTo(window.feat_panel)
        assert row._compact is True
        assert row.height() == 26
    finally:
        write_setting(
            window._settings, SettingsKey.MATCH_MODE, str(MatchMode.STRICT)
        )


# ---------------------------------------------------------------------------
# 5. Theme toggle restyles seg_filter_btn and Vocoids label
# ---------------------------------------------------------------------------


def test_theme_toggle_restyles_seg_filter_btn_and_vocoid_label(
    window: MainWindow,
) -> None:
    """Switching theme updates seg_filter_btn and Vocoids label colors."""
    if get_theme_name() != "light":
        window._theme.toggle()
    try:
        assert get_theme_name() == "light"
        light_filter_css = window.seg_filter_btn.styleSheet()
        light_vocoid_css = window._vocoid_label.styleSheet()

        window._theme.toggle()
        assert get_theme_name() == "dark"
        dark_filter_css = window.seg_filter_btn.styleSheet()
        dark_vocoid_css = window._vocoid_label.styleSheet()

        assert dark_filter_css != light_filter_css
        assert C["text"] in dark_filter_css
        assert C["border"] in dark_filter_css
        assert dark_vocoid_css != light_vocoid_css
        assert C["text_dim"] in dark_vocoid_css
    finally:
        write_setting(window._settings, SettingsKey.THEME, "light")
