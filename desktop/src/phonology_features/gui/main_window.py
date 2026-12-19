# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""
gui/main_window.py
PyQt6 GUI for the Segment & Feature Engine.
"""

from __future__ import annotations

import os
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, cast

from PyQt6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QSettings,
    QSize,
    Qt,
    QTimer,
)
from PyQt6.QtGui import (
    QCloseEvent,
    QColor,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QMoveEvent,
    QPalette,
    QResizeEvent,
    QShowEvent,
)
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from phonology_features._logging import get_logger
from phonology_features._settings import (
    SettingsKey,
    safe_read_setting,
    write_setting,
)
from phonology_features.gui.controllers.dialog_coordinator import (
    DialogCoordinator,
)
from phonology_features.gui.controllers.geometry import GeometryController
from phonology_features.gui.controllers.inventory_dir import (
    InventoryDirController,
    phoible_entry_name,
)
from phonology_features.gui.controllers.mode import ModeController
from phonology_features.gui.controllers.theme import (
    ThemeController,
    detect_system_theme,
)
from phonology_features.gui.help import (
    ClickableLabel,
    help_hint_html,
    show_help_dialog,
)
from phonology_features.gui.style_utils import (
    set_css,
)
from phonology_features.gui.themed_widgets import (
    _BrandedStatusBar,
    _clear_btn_style,
    _match_mode_btn_style,
    _ThemedCard,
    _ThemedSplitter,
)
from phonology_features.gui.vowel_chart import VowelChartWidget
from phonology_features.gui.widgets import (
    AnalysisPanel,
    FeatureRow,
    SegmentButton,
    SegmentGridWidget,
    SegmentState,
)
from phonology_shared.application import SessionState
from phonology_shared.chart.consonants import (
    VOCOID_GROUP_NAME,
    VOWEL_GROUP_NAME,
    visible_groups,
)
from phonology_shared.data.inventory import Inventory, ValidationError
from phonology_shared.editor.grid import load_inventory_checked
from phonology_shared.editor.phoible_provider import phoible_loaded_message
from phonology_shared.presentation import chart_style, layout
from phonology_shared.presentation.analysis import render_validation_report
from phonology_shared.presentation.constants import (
    FEATURE_GROUPS,
    FEATURE_ORDER,
    SETTINGS_APP,
    SETTINGS_ORG,
    format_segment_accessible_label,
    scrollbar_style,
    sort_features,
)
from phonology_shared.presentation.help_text import (
    FEATURES_HELP_HTML,
    FEATURES_HELP_TITLE,
    SEGMENTS_HELP_HTML,
    SEGMENTS_HELP_TITLE,
)
from phonology_shared.presentation.layout import (
    ANALYSIS_MIN_VISIBLE_ROWS,
    TOOLBAR_BTN_H,
    distribute_feature_groups,
)
from phonology_shared.presentation.mode_logic import (
    Mode,
    clipboard_copy_message,
    inventory_load_failure_message,
    inventory_loaded_message,
    mode_status_text,
)
from phonology_shared.presentation.palette import (
    ALLOWED_PALETTE_MODES,
    ALLOWED_THEMES,
    C,
    set_palette_mode,
    set_theme,
)
from phonology_shared.presentation.view_models import (
    AnalysisTabsPayload,
    summarize_feature_query,
    summarize_segment_selection,
)
from phonology_shared.theory.feature_engine import FeatureEngine, MatchMode

if TYPE_CHECKING:
    from phonology_features.gui.editor import InventoryEditor

_log = get_logger(__name__)


# Cached enum member. eventFilter runs on every Qt event (10k+ per user
# action); binding the comparison target to a name avoids resolving
# QEvent.Type.MouseButtonPress through the enum machinery each call.
_QEVENT_MOUSE_BUTTON_PRESS = QEvent.Type.MouseButtonPress

# Toolbar chrome: shared with the web (relayed to ``--control-h-md``)
# so a single edit to ``layout.TOOLBAR_BTN_H`` updates both surfaces.
_TOOLBAR_BTN_H = TOOLBAR_BTN_H
# Width floor for the inventory dropdown; wide enough to show the
# longest bundled-inventory name ("Hayes (2009) Features") without
# truncation at the 1x baseline.
_INVENTORY_COMBO_MIN_W = 176
# Theme + colorblind toggles. Square so the glyph centres cleanly.
_TOGGLE_BTN_SIZE = 32
# Clear buttons inside the seg / feat pane headers; smaller than
# toolbar so the header row stays compact.
_CLEAR_BTN_H = 26
_FILTER_MIN_W = 64
_FILTER_MAX_W = 120


class _FilterLineEdit(QLineEdit):
    """Compact filter input where Escape clears text and unfocuses."""

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        if a0 is not None and a0.key() == Qt.Key.Key_Escape:
            if self.text():
                self.clear()
            self.clearFocus()
            a0.accept()
            return
        super().keyPressEvent(a0)


class MainWindow(QMainWindow):
    def __init__(self, startup_path: str | None = None) -> None:
        super().__init__()
        # Shared application state. Engine, match mode, selection, and
        # hidden classes live on the session, not as loose MainWindow
        # fields; ``engine`` / ``_match_mode`` / ``_selected_segments`` /
        # ``_selected_features`` / ``_hidden_segment_classes`` are
        # delegating properties over it (see the property block after
        # __init__), so call sites are unchanged but the desktop and the
        # session cannot drift.
        self._session = SessionState()
        # Mode controller owns ``mode``, ``saved_seg_state``, and
        # ``saved_feat_state``. Reach through ``self._mode_ctrl`` at
        # call sites; do not add forwarding properties here.
        self._mode_ctrl = ModeController(self)
        # glyph -> its SegmentButton INSTANCES for the active inventory. A
        # multi-membership consonant renders in several manner rows, so a
        # glyph maps to a LIST; selection / analysis state fans out to
        # every instance.
        self._seg_buttons: dict[str, list[SegmentButton]] = {}
        # Cross-inventory pool keyed by PLACEMENT (see ``_pkey``: area +
        # manner + glyph), not glyph, so a glyph rendered in two manner
        # rows owns two widgets (Qt gives a widget one parent). Reused
        # across loads since /p t k m n s/ etc. are nearly universal;
        # avoids the QPushButton + setStyleSheet cost on every swap.
        self._seg_button_pool: dict[str, SegmentButton] = {}
        self._feat_rows: dict[str, FeatureRow] = {}  # active subset
        # Watcher, MRU, dropdown population, and delete-fallback all
        # live in the InventoryDirController, built after _build_ui
        # because it needs the combobox widget.
        self._inv_dir: InventoryDirController  # populated below
        self._did_first_show = False
        # Browse / PHOIBLE launchers + the Editor window lifecycle live
        # here; the ``_editor`` property + ``_open_editor`` etc. forward.
        self._dialogs = DialogCoordinator(self)
        # Last-seen segment-pane width; ``_on_seg_pane_width_changed``
        # short-circuits when the width hasn't changed across a
        # Qt-internal layout pass. Initialized to -1 so the first real
        # width always falls through.
        self._last_seg_pane_w: int = -1
        # Pool of every FeatureRow ever created (FEATURE_ORDER plus any
        # inventory-specific Other-card extras). ``_feat_rows`` above is
        # the active subset; external code reads from _feat_rows.
        self._feat_row_pool: dict[str, FeatureRow] = {}
        self._feat_cards: list[tuple[QFrame, list[str]]] = []
        self._other_card: QFrame | None = None
        self._feature_pool_initialized: bool = False
        # Depth counter so nested ``_batched_updates`` scopes share one
        # setUpdatesEnabled(False/True) pair.
        self._batched_depth: int = 0
        # Single-level undo snapshot for Clear: (mode, segs, feats).
        self._clear_undo: tuple[Mode, list[str], dict[str, str]] | None = None
        # Geometry / splitter policy lives in a controller built in
        # _build_central once the splitter widgets exist. Holds the
        # anchor_pos, programmatic_geom flag, and the sizing rules
        # that previously lived inline as MainWindow methods.
        self._geom: GeometryController  # populated in _build_central
        self.setWindowTitle("Feature visualizer")
        self.setMinimumSize(640, 480)
        self._settings = QSettings(SETTINGS_ORG, SETTINGS_APP)
        # Apply theme BEFORE the window background so its own bg picks
        # up the right palette. First launch follows the OS scheme;
        # subsequent launches honour the user's last manual toggle.
        saved_theme = self._read_setting_str(
            SettingsKey.THEME, detect_system_theme()
        )
        # Validate at the trust boundary: a corrupt QSettings value
        # would crash ``set_theme`` (strict since the silent-coercion
        # fix), so map unknown values back to the OS default before
        # calling in.
        if saved_theme not in ALLOWED_THEMES:
            saved_theme = detect_system_theme()
        set_theme(saved_theme)
        # Restore the user's standard/colorblind palette choice so chrome
        # built before ``apply()`` runs picks up the right hues from
        # ``C`` directly (avoids a one-frame flash of standard colors).
        saved_mode = self._read_setting_str(
            SettingsKey.PALETTE_MODE, "standard"
        )
        if saved_mode not in ALLOWED_PALETTE_MODES:
            saved_mode = "standard"
        set_palette_mode(saved_mode)
        # Restore the user's strict/wildcard matching-mode choice.
        # Wildcard is opt-in: anything other than the literal
        # ``"wildcard"`` reads as strict (the default).
        saved_match_mode = self._read_setting_str(
            SettingsKey.MATCH_MODE, str(MatchMode.STRICT)
        )
        self._match_mode = (
            MatchMode.WILDCARD
            if saved_match_mode == str(MatchMode.WILDCARD)
            else MatchMode.STRICT
        )
        set_css(self, f"background-color: {C['bg']};")
        # 150 ms debounce for selection-change analysis.
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(150)
        self._debounce.timeout.connect(self._run_pending_update)
        # Theme controller built before ``_build_ui`` because the
        # toolbar wires its toggle into the theme button click signal.
        self._theme = ThemeController(self)
        self._build_ui()
        # Constructed AFTER _build_ui: needs the inventory_combo
        # widget that _build_toolbar creates.
        self._inv_dir = InventoryDirController(
            self, self._settings, self.inventory_combo
        )
        # Initial mode is already SEG_TO_FEAT, so _set_mode would no-op;
        # apply chrome directly.
        self._mode_ctrl.apply_phases()
        self._restore_settings(startup_path)
        # The first PaletteChange after a palette-mode swap triggers a
        # full polish cascade that can sub-pixel-shift widgets (visible
        # as a "shake" on the user's first colorblind toggle). One
        # synthetic round-trip now lets Qt finish that work invisibly.
        self._warm_palette_cache()
        # Build the PanPhon FeatureTable in a daemon thread so the first
        # Editor "New" click does not pay the ~2 s panphon-data-load cost
        # on the UI thread. The dialog's ``available_providers()`` hits a
        # warm cache once the thread finishes; a sooner New click blocks
        # on the same lock the daemon holds and gets the result as soon
        # as it lands. Safe when ``panphon`` is not installed: the
        # registry helper short-circuits on ``find_spec``.
        from phonology_features.providers import prewarm_in_background

        prewarm_in_background()

    # ------------------------------------------------------------------
    # Session-state delegation. These names are the historical MainWindow
    # fields; they now read/write the shared ``SessionState`` so the
    # desktop frontend and the session cannot drift. Call sites are
    # unchanged. The three collections are only mutated in place, so they
    # expose no setter (the session owns the container).
    # ------------------------------------------------------------------
    @property
    def engine(self) -> FeatureEngine | None:
        return self._session.engine

    @engine.setter
    def engine(self, value: FeatureEngine | None) -> None:
        self._session.engine = value

    @property
    def _match_mode(self) -> MatchMode:
        return self._session.match_mode

    @_match_mode.setter
    def _match_mode(self, value: MatchMode) -> None:
        self._session.match_mode = value

    @property
    def _selected_segments(self) -> list[str]:
        return self._session.selected_segments

    @property
    def _selected_features(self) -> dict[str, str]:
        return self._session.selected_features

    @property
    def _hidden_segment_classes(self) -> set[str]:
        return self._session.hidden_segment_classes

    def _warm_palette_cache(self) -> None:
        """Cycle the active palette mode once to pre-build cached
        style strings and exercise Qt's PaletteChange path for both
        modes. The intermediate state is never shown because
        ``setUpdatesEnabled(False)`` is held for the whole pair of
        toggles. Idempotent: calling twice does no extra work since
        the second pass is a cache hit.
        """
        from phonology_shared.presentation.palette import (
            PaletteMode,
            get_palette_mode,
            set_palette_mode,
        )

        original = PaletteMode(get_palette_mode())
        alternate = (
            PaletteMode.COLORBLIND
            if original is PaletteMode.STANDARD
            else PaletteMode.STANDARD
        )
        with self._batched_updates():
            set_palette_mode(alternate)
            self._theme.apply()
            set_palette_mode(original)
            self._theme.apply()

    def _set_mode(self, mode: Mode | str) -> None:
        """Thin wrapper around the mode-controller transition.

        Reparents keyboard focus to the active pane after the
        transition so a Tab-navigating user lands in the pane
        they just activated, not the one they came from.
        """
        self._mode_ctrl.set_mode(mode)
        resolved = mode if isinstance(mode, Mode) else Mode(mode)
        target = (
            self.seg_grid_widget
            if resolved == Mode.SEG_TO_FEAT
            else self.feat_panel
        )
        if target is not None:
            target.setFocus(Qt.FocusReason.OtherFocusReason)

    def _build_ui(self) -> None:
        self._build_toolbar()
        self._build_central()
        self._build_status_bar()

    def _build_toolbar(self) -> None:
        """Build the top toolbar.

        Every widget gets a parent at construction; a parent-less
        :class:`QToolBar` would take the ``Qt.Tool`` window flag and
        flash as a transient floating window on Wayland.
        """
        self._toolbar = QToolBar(self)
        self._toolbar.setMovable(False)
        self.addToolBar(self._toolbar)
        toolbar = self._toolbar
        self._nav_buttons: list[QPushButton] = []
        self.inventory_combo = QComboBox(toolbar)
        self.inventory_combo.setFont(QFont("Noto Sans", 10))
        # Minimum (not fixed) height so the combo grows with font
        # metrics on 200%+ scaled displays without clipping.
        self.inventory_combo.setMinimumHeight(_TOOLBAR_BTN_H)
        self.inventory_combo.setMinimumWidth(_INVENTORY_COMBO_MIN_W)
        set_css(self.inventory_combo, ThemeController.combo_style())
        # Populated by ``InventoryDirController.__init__``, which
        # runs after ``_build_ui`` because it needs the combo widget.
        self.inventory_combo.activated.connect(self._on_inventory_selected)
        toolbar.addWidget(self.inventory_combo)

        def add_nav(
            label: str,
            slot: Callable[[], object],
            tooltip: str = "",
        ) -> QPushButton:
            btn = QPushButton(label, toolbar)
            btn.setFont(QFont("Noto Sans", 10))
            btn.setMinimumHeight(_TOOLBAR_BTN_H)
            if tooltip:
                btn.setToolTip(tooltip)
            btn.clicked.connect(slot)
            toolbar.addWidget(btn)
            self._nav_buttons.append(btn)
            return btn

        add_nav(
            "Browse\u2026",
            self._browse_inventory,
            "Load an inventory from a JSON file on your computer",
        )
        add_nav(
            "Editor",
            self._open_editor,
            "Create or edit an inventory in the grid editor",
        )
        add_nav("PHOIBLE", self._open_phoible_picker)
        # Spacer pushes the theme toggle to the far right.
        spacer = QWidget(toolbar)
        spacer.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        set_css(spacer, "background: transparent;")
        toolbar.addWidget(spacer)
        # Colorblind toggle; text/tooltip/styling set by
        # :py:meth:`ThemeController.apply_cb_btn`.
        self._cb_btn = QPushButton("", toolbar)
        self._cb_btn.setFont(QFont("Noto Sans", 12))
        self._cb_btn.setFixedSize(_TOGGLE_BTN_SIZE, _TOGGLE_BTN_SIZE)
        self._cb_btn.clicked.connect(self._theme.toggle_palette_mode)
        toolbar.addWidget(self._cb_btn)
        cb_gap = QWidget(toolbar)
        cb_gap.setFixedWidth(8)
        set_css(cb_gap, "background: transparent;")
        toolbar.addWidget(cb_gap)
        # Theme button text and tooltip are set later by
        # :py:meth:`ThemeController.apply_theme_btn`.
        self._theme_btn = QPushButton("", toolbar)
        self._theme_btn.setFont(QFont("Noto Sans", 12))
        self._theme_btn.setFixedSize(_TOGGLE_BTN_SIZE, _TOGGLE_BTN_SIZE)
        self._theme_btn.clicked.connect(self._theme.toggle)
        toolbar.addWidget(self._theme_btn)
        self._theme._restyle_toolbar()

    def _build_central(self) -> None:
        """Build the central widget: horizontal split (seg | feat) over
        the analysis panel. Every widget gets a parent at construction
        so none are transiently top-level during the build.
        """
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        splitter = _ThemedSplitter(Qt.Orientation.Horizontal, central)
        # DPR-scaled so the handle stays the same physical size
        # under fractional/integer OS scaling. Fall back to 1.0
        # only in headless tests where Qt reports no screen.
        primary = QApplication.primaryScreen()
        dpr = primary.devicePixelRatio() if primary is not None else 1.0
        splitter.setHandleWidth(layout.scaled_handle_w(dpr))
        self.seg_panel = self._build_segment_panel(splitter)
        # Floors so the user can't drag a pane to zero. Below
        # SEG_MIN_W the segments grid + vowel chart genuinely can't
        # render; below FEAT_MIN_W feature card titles clip.
        self.seg_panel.setMinimumWidth(layout.SEG_MIN_W)
        splitter.addWidget(self.seg_panel)
        self.feat_panel = self._build_feature_panel(splitter)
        self.feat_panel.setMinimumWidth(layout.FEAT_MIN_W)
        splitter.addWidget(self.feat_panel)
        # And prevent the splitter from collapsing either child even
        # if the user double-clicks the handle.
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        # Filter installed on each panel directly (not the QApplication)
        # so it only fires on empty-area clicks; clicks on child buttons
        # / rows trigger mode-switch via their own pressed handlers.
        self.seg_panel.installEventFilter(self)
        self.feat_panel.installEventFilter(self)
        self._hsplit = splitter
        # Initial split. ``apply_splitter_sizes`` reroutes through the
        # shared ``layout.distribute_pane_widths`` on the first
        # inventory load and from then on; this seed is what users
        # see for the ~50 ms between window paint and inventory mount.
        initial_seg, initial_feat = layout.distribute_pane_widths(
            900, seg_content_w=500, feat_content_w=380
        )
        splitter.setSizes([initial_seg, initial_feat])
        # Stretch policy: seg pane absorbs extra horizontal width on
        # resize (more room for segments → more columns → less
        # crowded). Feat pane stays at its content-driven width
        # (kept "relatively consistent" per the user's request).
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        self.analysis = AnalysisPanel(central)
        self.analysis.copied_message.connect(self._on_analysis_copied)
        self.analysis.complete_class_requested.connect(
            self._on_complete_class_requested
        )
        self._vsplit = _ThemedSplitter(Qt.Orientation.Vertical, central)
        self._vsplit.addWidget(splitter)
        self._vsplit.addWidget(self.analysis)
        # First-paint seed: reserve the comfortable analysis floor so
        # the 50 ms pre-fit_to_content paint shows the analysis pane
        # at its real minimum, not the historical 220 px stub. The top
        # half gets whatever remains of MIN_FIRST_LAUNCH_H after the
        # toolbar / status bar / floor reservation; on the first
        # ``fit_to_content`` call those numbers get re-applied against
        # the live vsplit height.
        _initial_analysis_h = layout.analysis_content_floor_h()
        _initial_top_h = max(
            layout.MIN_TOP_PANE_H,
            layout.MIN_FIRST_LAUNCH_H - _initial_analysis_h - 100,
        )
        self._vsplit.setSizes([_initial_top_h, _initial_analysis_h])
        # Vertical handle is not user-draggable; the split is driven by
        # the analysis pane's four-row floor plus the top pane's
        # content-derived minimum. Qt's initial style polish resets
        # ``handleWidth`` back to the platform default (~4 px) AFTER
        # construction returns, so a synchronous ``setHandleWidth(0)``
        # here doesn't stick; the ``singleShot(0, ...)`` below re-applies
        # after the polish. The geometry controller's budget cap also
        # subtracts ``handleWidth()`` from the analysis-floor reservation
        # as a guard against any future polish reintroducing a non-zero
        # value, and the handle widget is disabled and clamped to zero
        # height so it can never render a drag cursor or stripe.
        self._vsplit.setHandleWidth(0)
        # Deferred re-apply after Qt's post-construction polish (see above).
        QTimer.singleShot(0, lambda: self._vsplit.setHandleWidth(0))
        handle = self._vsplit.handle(1)
        if handle is not None:
            handle.setEnabled(False)
            handle.setCursor(Qt.CursorShape.ArrowCursor)
            handle.setMaximumHeight(0)
            handle.setMinimumHeight(0)
        # Vertical stretch: extra height goes to the TOP pane (seg
        # + feat). The analysis pane keeps its comfortable four-row
        # floor; spare vertical room is what lets the segment grid
        # fit more rows / reduce its internal scrollbar, and what
        # the feature panel uses to drop its own scrollbar.
        self._vsplit.setStretchFactor(0, 1)
        self._vsplit.setStretchFactor(1, 0)
        self._geom = GeometryController(
            self, self._hsplit, self._vsplit, self._settings
        )
        # The widget's ``minimumSizeHint`` already returns the
        # comfortable four-row floor via
        # ``REGION_CONSTRAINTS['analysis_panel'].min_h``. Setting an
        # explicit ``setMinimumHeight`` here would lock that into a
        # second authority and break the degenerate-window fallback;
        # leave Qt's minimum-resolution machinery to read the hint.
        self._vsplit.setCollapsible(1, False)
        root.addWidget(self._vsplit)
        # A manual drag owns the ratio until the next inventory
        # load; without this flag, ``fit_to_content`` would clobber
        # it. Initialised in _restore_settings.
        self._hsplit.splitterMoved.connect(self._geom.mark_splitter_owned)
        self._vsplit.splitterMoved.connect(self._geom.mark_splitter_owned)
        # Push horizontal drag into seg-pane internals so the vowel
        # chart resizes and flips at the ``VOWEL_STACK_W`` threshold.
        self._hsplit.splitterMoved.connect(self._on_hsplit_moved)

    def _build_status_bar(self) -> None:
        # _BrandedStatusBar.__init__ already applies its chrome QSS via
        # apply_theme(); no second set here (it would just re-set the
        # byte-identical string the widget owns end to end, including
        # the theme restyle path).
        self.status = _BrandedStatusBar(self)
        self.setStatusBar(self.status)
        # The bottom border shows ONLY the loaded-inventory summary
        # (name, segment x feature counts, Source link for PHOIBLE),
        # set via ``set_summary`` so it persists across mode toggles,
        # focus, and hover. The "select an inventory" prompt lives in
        # the segment pane's own hint label, so the status bar starts
        # empty rather than echoing a mode hint here.
        self.status.set_summary("")

    def _build_segment_panel(self, parent: QWidget | None = None) -> QFrame:
        """Build the left (segment) panel: title, Clear button, scroll
        area containing the consonant grid + vowel chart side by side.
        The container's stylesheet has both active and inactive rules
        keyed off the ``active`` Qt property so mode toggles polish
        in place without cascading through descendants.
        """
        container = QFrame(parent)
        container.setObjectName("seg_panel")
        set_css(container, ModeController.panel_chrome_qss("seg_panel"))
        vlay = QVBoxLayout(container)
        vlay.setContentsMargins(14, 14, 14, 10)
        vlay.setSpacing(10)
        header = QHBoxLayout()
        self._seg_title = ClickableLabel(help_hint_html("SEGMENTS"))
        self._seg_title.setFont(QFont("Noto Sans", 9, QFont.Weight.Bold))
        self._seg_title.setStyleSheet(
            f"color: {C['text_dim']}; letter-spacing: 1.5px;"
        )
        self._seg_title.setToolTip("How to read the segment displays")
        self._seg_title.clicked.connect(
            lambda: show_help_dialog(
                self, SEGMENTS_HELP_TITLE, SEGMENTS_HELP_HTML
            )
        )
        self.clear_seg_btn = QPushButton("Clear", container)
        self.clear_seg_btn.setFixedHeight(_CLEAR_BTN_H)
        self.clear_seg_btn.setFont(QFont("Noto Sans", 9))
        set_css(self.clear_seg_btn, _clear_btn_style())
        self.clear_seg_btn.setAccessibleName("Clear segment selection")
        self.clear_seg_btn.setAccessibleDescription(
            "Deselects every segment in the segment pane and "
            "resets the analysis view."
        )
        self.clear_seg_btn.clicked.connect(
            lambda: self._clear_then_activate(Mode.SEG_TO_FEAT)
        )
        self.undo_seg_btn = QPushButton("Undo", container)
        self.undo_seg_btn.setFixedHeight(_CLEAR_BTN_H)
        self.undo_seg_btn.setFont(QFont("Noto Sans", 9))
        set_css(self.undo_seg_btn, ThemeController.undo_btn_style())
        self.undo_seg_btn.setAccessibleName("Undo last clear")
        self.undo_seg_btn.setToolTip("Restore the selection before Clear")
        self.undo_seg_btn.clicked.connect(self._undo_clear)
        self.undo_seg_btn.hide()
        self.seg_filter_input = _FilterLineEdit(container)
        self.seg_filter_input.setPlaceholderText("Filter...")
        self.seg_filter_input.setClearButtonEnabled(True)
        self.seg_filter_input.setAccessibleName("Filter segments")
        self.seg_filter_input.setFixedHeight(_CLEAR_BTN_H)
        self.seg_filter_input.setMinimumWidth(_FILTER_MIN_W)
        self.seg_filter_input.setMaximumWidth(_FILTER_MAX_W)
        self.seg_filter_input.setFont(QFont("Noto Sans", 9))
        set_css(self.seg_filter_input, ThemeController.filter_input_style())
        self.seg_filter_input.textChanged.connect(self._on_seg_filter_changed)
        # Class-visibility filter. A single header button (not a +/-
        # per class label) opens a checkable menu of the loaded
        # inventory's classes so the user can hide ones they are not
        # interested in and reclaim the pane space.
        self.seg_filter_btn = QPushButton("⊟", container)  # squared minus
        self.seg_filter_btn.setFixedHeight(_CLEAR_BTN_H)
        self.seg_filter_btn.setFont(QFont("Noto Sans", 11))
        set_css(self.seg_filter_btn, _clear_btn_style())
        self.seg_filter_btn.setAccessibleName("Show or hide segment classes")
        self.seg_filter_btn.setAccessibleDescription(
            "Opens a menu to hide or show whole segment classes so the "
            "segment pane reclaims the freed space."
        )
        self.seg_filter_btn.clicked.connect(self._open_class_filter_menu)
        header.addWidget(self._seg_title)
        header.addStretch()
        header.addWidget(self.seg_filter_input)
        header.addWidget(self.seg_filter_btn)
        header.addWidget(self.undo_seg_btn)
        header.addWidget(self.clear_seg_btn)
        vlay.addLayout(header)
        self._seg_scroll = QScrollArea(container)
        self._seg_scroll.setWidgetResizable(True)
        self._seg_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._seg_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._seg_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._seg_scroll.setStyleSheet(
            "QScrollArea { background: transparent; }" + scrollbar_style()
        )
        seg_content = QWidget(self._seg_scroll)
        set_css(seg_content, "background: transparent;")
        # VBox root so the vowel chart can move between beside-
        # and below-consonants slots when the seg pane is narrow.
        # ``_on_seg_pane_width_changed`` flips at ``VOWEL_STACK_W``.
        seg_content_layout = QVBoxLayout(seg_content)
        seg_content_layout.setContentsMargins(0, 0, 0, 0)
        seg_content_layout.setSpacing(12)
        self._seg_h_pair = QHBoxLayout()
        self._seg_h_pair.setContentsMargins(0, 0, 0, 0)
        self._seg_h_pair.setSpacing(12)
        left_wrap = QWidget(seg_content)
        set_css(left_wrap, "background: transparent;")
        left_lay = QVBoxLayout(left_wrap)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(0)
        self.seg_grid_widget = SegmentGridWidget(left_wrap)
        # Stretch=1 + ``MinimumExpanding`` vertical policy on the widget
        # (set inside SegmentGridWidget.__init__) lets the consonant
        # grid absorb whatever vertical space left_wrap holds, so
        # the spillover algorithm sees the FULL available column-of-
        # consonants height as its budget instead of just the
        # natural-content height. No trailing ``addStretch`` so the
        # widget actually claims that space.
        left_lay.addWidget(self.seg_grid_widget, stretch=1)
        self.vowel_chart_widget = VowelChartWidget(seg_content)
        self.vowel_chart_widget.hide()
        # The diphthong display mode is per-inventory state: the
        # widget starts in MONOPHTHONG and ``set_vowels`` resets it
        # on every inventory load, so no persisted value is
        # restored here.
        # Seed with the per-pane width default; the splitter-drag
        # callback pushes the adapted value in later. We can't read
        # ``self._hsplit`` here because it's still being built.
        self.vowel_chart_widget.set_target_width(layout.vowel_chart_width())
        # Consonants take stretch so they fan out across whatever
        # width the seg pane has; vowels stay at their target width.
        self._seg_h_pair.addWidget(left_wrap, stretch=1)
        self._seg_h_pair.addWidget(
            self.vowel_chart_widget,
            stretch=0,
            alignment=Qt.AlignmentFlag.AlignTop,
        )
        seg_content_layout.addLayout(self._seg_h_pair, stretch=1)
        # Vocoid strip: vowel-like segments that fit no class, shown as a
        # flat labelled list beneath the consonants + chart (kin to the
        # vowels, like the contoid catch-all renders among consonants).
        # Hidden unless the rare inventory produces one. Placed in the
        # outer VBox (not the chart's column) so it never perturbs the
        # delicate stack-vs-side chart layout.
        self._vocoid_strip = QWidget(seg_content)
        set_css(self._vocoid_strip, "background: transparent;")
        _vstrip_lay = QHBoxLayout(self._vocoid_strip)
        _vstrip_lay.setContentsMargins(0, 6, 0, 0)
        _vstrip_lay.setSpacing(8)
        # Title-case + the shared SEG_GROUP_HEADER_* tokens so this strip
        # header reads identically to the consonant class headers, the
        # vowel chart title, and the diphthong header (one quiet label
        # voice, no all-caps shouting, no per-widget font drift).
        _vocoid_label = QLabel("Vocoids")
        _vocoid_font = QFont("Noto Sans")
        _vocoid_font.setPixelSize(chart_style.SEG_GROUP_HEADER_FONT_PX)
        _vocoid_font.setWeight(
            QFont.Weight(chart_style.SEG_GROUP_HEADER_FONT_WEIGHT)
        )
        _vocoid_label.setFont(_vocoid_font)
        set_css(
            _vocoid_label,
            f"color: {C['text_dim']}; letter-spacing: "
            f"{chart_style.SEG_GROUP_HEADER_LETTER_SPACING_PX}px;",
        )
        _vstrip_lay.addWidget(
            _vocoid_label, alignment=Qt.AlignmentFlag.AlignVCenter
        )
        self._vocoid_row = QHBoxLayout()
        self._vocoid_row.setSpacing(4)
        _vstrip_lay.addLayout(self._vocoid_row)
        _vstrip_lay.addStretch()
        self._vocoid_strip.hide()
        seg_content_layout.addWidget(self._vocoid_strip)
        # Tracks whether the chart is currently in the bottom-stacked
        # slot (True) or the right-side slot (False). Flipped by
        # ``_on_seg_pane_width_changed``.
        self._seg_vowels_stacked: bool = False
        self._seg_content_layout = seg_content_layout
        self._seg_scroll.setWidget(seg_content)
        vp = self._seg_scroll.viewport()
        assert vp is not None
        set_css(vp, "background: transparent;")
        vlay.addWidget(self._seg_scroll, stretch=1)
        # Sources the same "no inventory" text both UIs use; the
        # left arrow is desktop-only decoration that points at the
        # dropdown to the left of the seg pane.
        self.seg_hint = QLabel(
            "\u2190 " + mode_status_text(Mode.SEG_TO_FEAT, has_engine=False)
        )
        self.seg_hint.setFont(QFont("Noto Sans", 9))
        set_css(self.seg_hint, f"color: {C['text_dim']};")
        self.seg_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        vlay.addWidget(self.seg_hint)
        return container

    def _build_feature_panel(self, parent: QWidget | None = None) -> QFrame:
        container = QFrame(parent)
        container.setObjectName("feat_panel")
        set_css(container, ModeController.panel_chrome_qss("feat_panel"))
        # Width floor + stretch policy from the constraint table. The
        # hsplit applies the panel's ``FEAT_MIN_W`` separately (at the
        # splitter-add site) so a future ``setMinimumWidth(0)`` reset
        # for a drag operation doesn't silently let cards crush; the
        # policy keeps the panel "Preferred" so it absorbs leftover
        # width up to the splitter handle.
        _fp = layout.REGION_CONSTRAINTS["feature_panel"]
        container.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )
        container.setMinimumHeight(_fp.min_h)
        vlay = QVBoxLayout(container)
        vlay.setContentsMargins(14, 14, 14, 10)
        vlay.setSpacing(10)
        header = QHBoxLayout()
        self._feat_title = ClickableLabel(help_hint_html("FEATURES"))
        self._feat_title.setFont(QFont("Noto Sans", 9, QFont.Weight.Bold))
        self._feat_title.setStyleSheet(
            f"color: {C['text_dim']}; letter-spacing: 1.5px;"
        )
        self._feat_title.setToolTip("How to read and query features")
        self._feat_title.clicked.connect(
            lambda: show_help_dialog(
                self, FEATURES_HELP_TITLE, FEATURES_HELP_HTML
            )
        )
        # Wildcard / match-mode toggle. Lives in the Features-pane
        # header (not the toolbar) so the natural-class-policy
        # control sits next to the panel whose results it modifies.
        # Style helper re-evaluates against the active palette
        # after a theme or colorblind swap; ``setCheckable`` makes
        # ``:checked`` flip the QSS accent state.
        self._match_mode_btn = QPushButton("≈", container)
        self._match_mode_btn.setFixedHeight(_CLEAR_BTN_H)
        self._match_mode_btn.setFont(QFont("Noto Sans", 11))
        self._match_mode_btn.setCheckable(True)
        set_css(self._match_mode_btn, _match_mode_btn_style())
        self._match_mode_btn.setAccessibleName("Underspecified matching mode")
        self._match_mode_btn.setAccessibleDescription(
            "Toggle between strict and underspecified feature "
            "matching. Underspecified matching allows segments with "
            "0 or absent values to still match +/− queries."
        )
        self._match_mode_btn.clicked.connect(self._toggle_match_mode)
        self.clear_feat_btn = QPushButton("Clear", container)
        self.clear_feat_btn.setFixedHeight(_CLEAR_BTN_H)
        self.clear_feat_btn.setFont(QFont("Noto Sans", 9))
        set_css(self.clear_feat_btn, _clear_btn_style())
        self.clear_feat_btn.setAccessibleName("Clear feature query")
        self.clear_feat_btn.setAccessibleDescription(
            "Resets every feature row to neutral and clears the "
            "feature panel's natural-class query."
        )
        self.clear_feat_btn.clicked.connect(
            lambda: self._clear_then_activate(Mode.FEAT_TO_SEG)
        )
        self.undo_feat_btn = QPushButton("Undo", container)
        self.undo_feat_btn.setFixedHeight(_CLEAR_BTN_H)
        self.undo_feat_btn.setFont(QFont("Noto Sans", 9))
        set_css(self.undo_feat_btn, ThemeController.undo_btn_style())
        self.undo_feat_btn.setAccessibleName("Undo last clear")
        self.undo_feat_btn.setToolTip("Restore the selection before Clear")
        self.undo_feat_btn.clicked.connect(self._undo_clear)
        self.undo_feat_btn.hide()
        self.feat_filter_input = _FilterLineEdit(container)
        self.feat_filter_input.setPlaceholderText("Filter...")
        self.feat_filter_input.setClearButtonEnabled(True)
        self.feat_filter_input.setAccessibleName("Filter features")
        self.feat_filter_input.setFixedHeight(_CLEAR_BTN_H)
        self.feat_filter_input.setMinimumWidth(_FILTER_MIN_W)
        self.feat_filter_input.setMaximumWidth(_FILTER_MAX_W)
        self.feat_filter_input.setFont(QFont("Noto Sans", 9))
        set_css(self.feat_filter_input, ThemeController.filter_input_style())
        self.feat_filter_input.textChanged.connect(
            self._on_feat_filter_changed
        )
        header.addWidget(self._feat_title)
        # Wildcard toggle sits adjacent to the FEATURES label so the
        # natural-class-policy control reads as part of the panel's
        # title cluster. ``addStretch()`` AFTER it pushes the Clear
        # button to the far right.
        header.addWidget(self._match_mode_btn)
        header.addStretch()
        header.addWidget(self.feat_filter_input)
        header.addWidget(self.undo_feat_btn)
        header.addWidget(self.clear_feat_btn)
        vlay.addLayout(header)
        self._apply_match_mode_btn()
        self._feat_scroll = QScrollArea(container)
        self._feat_scroll.setWidgetResizable(True)
        self._feat_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._feat_scroll.setStyleSheet(
            "QScrollArea { background: transparent; }" + scrollbar_style()
        )
        self._feat_content = QWidget(self._feat_scroll)
        set_css(self._feat_content, "background: transparent;")
        feat_main_layout = QHBoxLayout(self._feat_content)
        feat_main_layout.setContentsMargins(0, 0, 0, 0)
        feat_main_layout.setSpacing(8)
        self._feat_left_col = QWidget(self._feat_content)
        set_css(self._feat_left_col, "background: transparent;")
        self._feat_left_layout = QVBoxLayout(self._feat_left_col)
        self._feat_left_layout.setContentsMargins(0, 0, 0, 0)
        self._feat_left_layout.setSpacing(8)
        self._feat_left_layout.addStretch()
        self._feat_right_col = QWidget(self._feat_content)
        set_css(self._feat_right_col, "background: transparent;")
        self._feat_right_layout = QVBoxLayout(self._feat_right_col)
        self._feat_right_layout.setContentsMargins(0, 0, 0, 0)
        self._feat_right_layout.setSpacing(8)
        self._feat_right_layout.addStretch()
        feat_main_layout.addWidget(self._feat_left_col, stretch=1)
        feat_main_layout.addWidget(self._feat_right_col, stretch=1)
        self._feat_scroll.setWidget(self._feat_content)
        vlay.addWidget(self._feat_scroll, stretch=1)
        return container

    def showEvent(self, event: QShowEvent | None) -> None:
        super().showEvent(event)
        if not self._did_first_show:
            self._did_first_show = True
            QTimer.singleShot(0, self._geom.ensure_visible_on_screen)

    def moveEvent(self, event: QMoveEvent | None) -> None:
        """Forward to the geometry controller so it can update its
        anchor (only on user-initiated moves; programmatic geometry
        changes are guarded inside the controller)."""
        super().moveEvent(event)
        self._geom.on_user_move(self.pos())

    def resizeEvent(self, event: QResizeEvent | None) -> None:
        # Seg / feat pane width changes fan out via the eventFilter
        # installed on seg_panel + feat_panel (see ``eventFilter``);
        # the MainWindow override only exists to keep Qt's MRO happy.
        super().resizeEvent(event)

    def _read_setting_str(self, key: str, default: str) -> str:
        return safe_read_setting(
            self._settings, key, default, expected_type=str
        )

    def _restore_settings(self, startup_path: str | None) -> None:
        """Restore window size/position, splitter state, mode, and
        last inventory."""
        # Drop the old binary geometry blob: it encodes absolute
        # positions that can place the window off-screen after a
        # display configuration change.
        self._settings.remove("geometry")
        # expected_type guards against a hand-edited INI or a previous
        # schema putting a string / int / wrong shape under these keys.
        # Without the check ``size.width()`` would AttributeError-crash
        # startup; with the check the bad value falls back to default.
        size = safe_read_setting(
            self._settings, SettingsKey.WINDOW_SIZE, None, expected_type=QSize
        )
        pos = safe_read_setting(
            self._settings, SettingsKey.WINDOW_POS, None, expected_type=QPoint
        )
        screen = self._geom.target_screen()
        if size is not None:
            # Floor against MIN_FIRST_LAUNCH so a stale saved size
            # from a crashed mid-resize doesn't stick forever.
            w = max(size.width(), self._geom.MIN_FIRST_LAUNCH_W)
            h = max(size.height(), self._geom.MIN_FIRST_LAUNCH_H)
            self.resize(*self._geom.clamp_size_to_screen(w, h))
        else:
            # Fresh install: 75% of the primary screen.
            self.resize(*self._geom.default_window_size())
        self._geom.has_saved_size = True
        # Fall back to centering when the saved position would put the
        # window entirely off-screen. Stale geometry from a previous
        # monitor configuration would otherwise leave the user with
        # no visible window even though the app started cleanly.
        if pos is not None and self._geom.is_pos_visible(
            pos, self.width(), self.height()
        ):
            self.move(pos)
        elif screen is not None:
            frame = self.frameGeometry()
            frame.moveCenter(screen.availableGeometry().center())
            self.move(frame.topLeft())
        # Restore BEFORE the inventory load so fit_to_content sees
        # the saved-splitter flag and skips its content-derived
        # sizing. Returns False on empty/incompatible blob; the
        # first-launch path picks up.
        self._geom.has_saved_splitter = self._geom.restore_splitter_state()
        path = startup_path or safe_read_setting(
            self._settings, SettingsKey.LAST_INVENTORY, None, expected_type=str
        )
        if path and os.path.isfile(path):
            idx = self.inventory_combo.findData(path)
            if idx >= 0:
                self.inventory_combo.setCurrentIndex(idx)
            self._load_path(path)
        else:
            # Fresh install: auto-pick the first bundled .json (skip
            # the disabled placeholder at index 0) so the user opens
            # to a populated UI instead of a blank shell.
            for idx in range(1, self.inventory_combo.count()):
                auto_path = self.inventory_combo.itemData(idx)
                if auto_path and os.path.isfile(auto_path):
                    self.inventory_combo.setCurrentIndex(idx)
                    self._load_path(auto_path)
                    break
        # Mode stored as a plain string so it survives package renames
        # that would invalidate a pickled enum.
        saved_mode = self._read_setting_str(
            SettingsKey.MODE, Mode.SEG_TO_FEAT.value
        )
        if saved_mode in (Mode.SEG_TO_FEAT.value, Mode.FEAT_TO_SEG.value):
            self._set_mode(Mode(saved_mode))

    def closeEvent(self, event: QCloseEvent | None) -> None:
        # Stop pending timers before any Qt teardown. A click ~100 ms
        # before close otherwise leaves the debounce timer armed; its
        # slot then fires on a half-destroyed window. Calling stop()
        # is safe even if the timer is not active.
        self._debounce.stop()
        # Let a visible editor prompt for unsaved changes. Without this,
        # Qt parent-child cleanup destroys it without firing its
        # closeEvent and unsaved edits are silently dropped.
        if not self._dialogs.try_close_editor():
            if event is not None:
                event.ignore()
            return
        self._settings.remove("geometry")
        if self.isMaximized() or self.isFullScreen():
            normal = self.normalGeometry()
            write_setting(
                self._settings, SettingsKey.WINDOW_POS, normal.topLeft()
            )
            write_setting(
                self._settings, SettingsKey.WINDOW_SIZE, normal.size()
            )
        else:
            write_setting(self._settings, SettingsKey.WINDOW_POS, self.pos())
            write_setting(self._settings, SettingsKey.WINDOW_SIZE, self.size())
        # Persist splitter state so reopening + inventory swaps don't
        # snap the panel boundary back to the content-derived ratio.
        # Stored as the Qt-native QByteArray from ``saveState`` so the
        # round-trip matches Qt's internal format exactly.
        write_setting(
            self._settings, SettingsKey.HSPLIT_STATE, self._hsplit.saveState()
        )
        write_setting(
            self._settings, SettingsKey.VSPLIT_STATE, self._vsplit.saveState()
        )
        write_setting(
            self._settings, SettingsKey.MODE, self._mode_ctrl.mode.value
        )
        current_path = self._inv_dir.current_path
        if current_path:
            write_setting(
                self._settings, SettingsKey.LAST_INVENTORY, current_path
            )
        # Flush settings to disk synchronously. Without sync(), a hard
        # process exit between the setValue calls and QSettings'
        # destructor can lose the last update (window geometry,
        # last_inventory, theme).
        self._settings.sync()
        super().closeEvent(event)

    def _on_inventory_selected(self, index: int) -> None:
        """Load the inventory chosen from the dropdown.

        Item data is either a file path (bundled / saved entries) or
        a ``phoible::<name>`` key for the session's PHOIBLE group,
        which reloads from the in-memory cache instead of reopening
        the picker.
        """
        data = self.inventory_combo.itemData(index)
        phoible_name = phoible_entry_name(data)
        if phoible_name is not None:
            cached = self._inv_dir.get_phoible_entry(phoible_name)
            if cached is not None:
                self._adopt_phoible_inventory(cached)
            return
        if data:
            self._load_path(data)

    @property
    def _editor(self) -> InventoryEditor | None:
        """The live Editor window, owned by the DialogCoordinator."""
        return self._dialogs.editor

    def _browse_inventory(self) -> None:
        self._dialogs.browse_inventory()

    def _open_phoible_picker(self) -> None:
        self._dialogs.open_phoible_picker()

    def _activate_inventory(
        self,
        inventory: Inventory,
        *,
        summary_msg: str,
        register: Callable[[], None],
    ) -> None:
        """Swap the engine to ``inventory``, set the status summary, run
        the caller's registration, then repopulate the widgets.

        The shared tail of every successful load. ``register`` runs
        AFTER ``set_summary`` and BEFORE ``_populate_after_load``
        because the file-path registration reads the still-current
        path before reassigning it. Grouping/normalization
        caches live on the engine (cached_property), so a new engine
        starts fresh; no manual invalidation needed.
        """
        # The shared session owns the swap: it rebuilds the engine,
        # classifies the source, and resets the per-inventory selection +
        # hidden classes. The frontend below only repaints from it.
        self._session.load_inventory(inventory)
        # Advisories (e.g. "unusually large feature set") go to the log
        # only, not the status bar: diagnostics, not window chrome.
        for note in inventory.advisories:
            _log.info("inventory advisory: %s: %s", inventory.name, note)
        self.status.set_summary(summary_msg)
        register()
        self._populate_after_load()

    def _adopt_phoible_inventory(self, inventory: Inventory) -> None:
        """Swap the engine to a PHOIBLE-materialised inventory and
        register it in the dropdown's session PHOIBLE group.

        Shared by the picker's accept path and the dropdown's
        re-select path so a once-searched inventory loads
        identically both times. Engine swap mirrors
        :py:meth:`_load_path` after a successful ``Inventory.load``
        (there is no file path to register or remember);
        grouping/normalization caches live on the engine, so the
        new engine starts with fresh caches.
        """

        def register() -> None:
            # Clear any path-based registration so the combo does not
            # point at a stale file when the user later picks a bundled
            # entry, then cache + select the PHOIBLE entry so it can be
            # reloaded without reopening the picker.
            self._inv_dir.clear_current_path()
            self._inv_dir.add_phoible_entry(inventory)

        # Terse shared composition: language + source + counts. The full
        # display name (with the dialect parenthetical) stays on the
        # inventory for the dropdown and save flows.
        self._activate_inventory(
            inventory,
            summary_msg=phoible_loaded_message(inventory),
            register=register,
        )

    def _open_editor(self) -> None:
        self._dialogs.open_editor()

    def _load_path(self, path: str) -> None:
        """Load an inventory JSON. Shared by the dropdown, Browse, and
        the file-system watcher's auto-reload path. One try/except
        handles every failure mode because ``Inventory.load`` wraps
        ``OSError`` and ``JSONDecodeError`` as ``ValidationError``."""
        path = os.path.abspath(path)
        fname = os.path.basename(path)
        _log.info("load path: %s", fname)
        try:
            inventory = load_inventory_checked(path)
        except ValidationError as e:
            # Inventory.load already logged the failure category; here
            # we just record what the GUI did about it.
            _log.info("surfacing validation error to user: %s", fname)
            self.status.showMessage(
                inventory_load_failure_message(fname=fname, issue=e.issues[0])
            )
            self.analysis.set_html(render_validation_report(e.issues))
            # The combo was already moved to the failed inventory (the
            # dropdown selection or Browse). The engine and the
            # controller's current_path still hold the previously-loaded
            # inventory, so move the combo back: it must not name an
            # inventory that is not actually loaded. ``activated`` is
            # user-only, so a programmatic setCurrentIndex does not
            # re-fire the load. Index 0 is the disabled placeholder,
            # used when nothing was previously loaded.
            prev_path = self._inv_dir.current_path
            idx = self.inventory_combo.findData(prev_path) if prev_path else -1
            self.inventory_combo.setCurrentIndex(idx if idx >= 0 else 0)
            return
        # Counts come from the inventory (engine.segments/features are
        # the inventory's own), so the message is independent of the
        # swap order inside _activate_inventory.
        self._activate_inventory(
            inventory,
            summary_msg=inventory_loaded_message(
                name=inventory.name,
                n_segments=len(inventory.segments),
                n_features=len(inventory.features),
            ),
            register=lambda: self._inv_dir.register_loaded_path(path),
        )

    def _populate_after_load(self) -> None:
        """Rebuild segment + feature widgets for the freshly-loaded engine.
        Startup runs ``_geom.fit_to_content`` synchronously so the
        first paint is already at the right size; runtime swaps defer
        one event-loop tick so pending paints drain before we resize.
        """
        self._mode_ctrl.reset_saved_state()
        self._clear_undo_reset()
        # Reset panel filters on inventory load so stale queries from
        # the previous inventory never hide new segments or features.
        for filt in (self.seg_filter_input, self.feat_filter_input):
            filt.blockSignals(True)
            filt.clear()
            filt.blockSignals(False)
        # Status-bar "Source" affordance: the session classified it from
        # ``metadata.source`` during load_inventory (URL/DOI link, plain
        # citation, or none). Read it rather than reclassify.
        self.status.set_source(self._session.source)
        # ``load_inventory`` already reset selection + cleared the hidden
        # classes, so the populate below starts from a clean slate.
        with self._batched_updates():
            self._populate_segments()
            self._populate_features()
            self._apply_feature_density()
            self._mode_ctrl.apply_to_new_widgets()
            self.analysis.clear()
        if self.isVisible():
            QTimer.singleShot(0, self._geom.fit_to_content)
        else:
            self._geom.fit_to_content()

    def _populate_segments(self) -> None:
        """Populate the seg grid + vowel chart from the active engine.
        Reuses pooled SegmentButtons where possible; detaches pool
        entries not in the current inventory.
        """
        if self.engine is None:
            return
        self._selected_segments.clear()
        self.seg_hint.hide()
        # grouped_segments/normalized_segment_feats are cached_property
        # on the engine itself, so swapping engines (in _load_path)
        # automatically invalidates them.
        groups = dict(self.engine.grouped_segments)  # shallow; pop mutates
        norm_feats = self.engine.normalized_segment_feats
        # The grouper emits the vowel group under one fixed name; pop it
        # out so only consonant groups remain for the seg grid.
        vowel_segs = groups.pop(VOWEL_GROUP_NAME, [])
        # Vowel-like catch-all renders in its own strip under the chart,
        # not in the consonant grid.
        vocoid_segs = groups.pop(VOCOID_GROUP_NAME, [])
        # glyph -> instances, fanned to every placement below. Rebuilt
        # each swap (the pool caches the widgets across swaps).
        seg_buttons: dict[str, list[SegmentButton]] = defaultdict(list)
        # Consonant grid: a DISTINCT button per (manner, seg) placement so
        # a multi-membership consonant occupies every manner row it
        # reaches. The multiclass count (rows the glyph spans) drives the
        # display cue; it is a DISPLAY count, read from the producer's
        # grouping, never fed back into membership.
        multiclass = {
            seg: sum(seg in segs for segs in groups.values())
            for segs in groups.values()
            for seg in segs
        }
        consonant_buttons: dict[tuple[str, str], SegmentButton] = {}
        for manner, segs in groups.items():
            for seg in segs:
                btn = self._placement_button(self._pkey("c", seg, manner), seg)
                btn.set_multiclass_count(multiclass.get(seg, 1))
                consonant_buttons[(manner, seg)] = btn
                seg_buttons[seg].append(btn)
        self.seg_grid_widget.set_groups(groups, consonant_buttons)
        vocoid_buttons: dict[str, SegmentButton] = {}
        for seg in vocoid_segs:
            btn = self._placement_button(self._pkey("x", seg), seg)
            vocoid_buttons[seg] = btn
            seg_buttons[seg].append(btn)
        self._populate_vocoid_strip(vocoid_buttons)
        vowel_buttons: dict[str, SegmentButton] = {}
        if vowel_segs:
            for seg in vowel_segs:
                btn = self._placement_button(self._pkey("v", seg), seg)
                vowel_buttons[seg] = btn
                seg_buttons[seg].append(btn)
            if norm_feats is not None:
                # PHOIBLE-loaded inventories stash their diphthong
                # secondary bundles in metadata; the geometry uses
                # them to detect contour vowels and route them to the
                # chip strip below the chart instead of a cell.
                segment_secondary = self.engine.inventory.metadata.get(
                    "segment_secondary"
                )
                self.vowel_chart_widget.set_vowels(
                    vowel_segs,
                    vowel_buttons,
                    norm_feats,
                    segment_secondary=(
                        segment_secondary
                        if isinstance(segment_secondary, Mapping)
                        else None
                    ),
                )
                self.vowel_chart_widget.show()
        else:
            self.vowel_chart_widget.clear()
            self.vowel_chart_widget.hide()
        self._seg_buttons = dict(seg_buttons)
        # Evict pool entries the new inventory does not use: detach AND
        # drop them so the pool cannot grow without bound. Without the
        # drop, every placement ever rendered stays alive as a hidden
        # orphan, so a long PHOIBLE-browsing session (thousands of distinct
        # segments) leaks memory. Shared placements were already reused
        # above, so only genuinely unused leftovers are pruned. Keyed by
        # PLACEMENT (see ``_pkey``) so a glyph's other rows are not evicted
        # when one row is. ``hide()`` before ``setParent(None)`` so a
        # button never briefly becomes a top-level window; ``deleteLater``
        # frees it once the current event cycle unwinds.
        active = (
            {self._pkey("c", s, m) for m, segs in groups.items() for s in segs}
            | {self._pkey("x", s) for s in vocoid_segs}
            | {self._pkey("v", s) for s in vowel_segs}
        )
        for sym in [s for s in self._seg_button_pool if s not in active]:
            btn = self._seg_button_pool.pop(sym)
            btn.hide()
            btn.setParent(None)
            btn.deleteLater()

    def _populate_vocoid_strip(
        self, buttons: dict[str, SegmentButton]
    ) -> None:
        """Fill the vocoid strip with the given (pooled) buttons, or hide
        it when there are none. Reusing pooled buttons keeps these
        segments wired into the same selection / analysis machinery as
        the grid and the chart.
        """
        while self._vocoid_row.count():
            item = self._vocoid_row.takeAt(0)
            if item is None:
                continue
            w = item.widget()
            if w is not None:
                w.setParent(None)
        if not buttons:
            self._vocoid_strip.hide()
            return
        for btn in buttons.values():
            self._vocoid_row.addWidget(btn)
        self._vocoid_strip.show()

    def _open_class_filter_menu(self) -> None:
        """Show a checkable menu of the loaded inventory's segment
        classes; unchecking one hides that whole class so the pane
        reclaims its space. Built fresh on each open so it tracks the
        inventory and any prior toggles.
        """
        if self.engine is None:
            return
        menu = QMenu(self)
        # Free the menu (and its actions + lambda connections) when it
        # closes; otherwise each open leaves one more menu parented to
        # the long-lived window, an unbounded slow accumulation.
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        for label in self.engine.grouped_segments:
            act = menu.addAction(label)
            if act is None:  # pragma: no cover (Qt always returns one)
                continue
            act.setCheckable(True)
            act.setChecked(label not in self._hidden_segment_classes)
            act.toggled.connect(
                lambda shown, lbl=label: self._set_class_visible(lbl, shown)
            )
        menu.exec(
            self.seg_filter_btn.mapToGlobal(
                self.seg_filter_btn.rect().bottomLeft()
            )
        )

    def _set_class_visible(self, label: str, shown: bool) -> None:
        """Hide or show one segment class, then re-lay the pane.

        Hiding a class drops its segments from the active selection (so
        the analysis can't keep reflecting a segment whose button is
        gone); showing one refreshes its buttons' palette, since a theme
        toggle while they were detached would have skipped them.
        """
        if self.engine is None:
            return
        # Ignore labels that no longer name a class in the live
        # inventory: a file-watcher auto-reload can swap the engine
        # (clearing the hidden set) while the filter menu is still open
        # on the previous inventory's labels, so a late menu click must
        # not pollute the set with an inert phantom label.
        if label not in self.engine.grouped_segments:
            return
        if shown:
            self._hidden_segment_classes.discard(label)
            # Buttons detached while hidden were skipped by any theme
            # toggle in between (it skips orphaned pool entries), so
            # refresh their palette before they reappear.
            for seg in self.engine.grouped_segments.get(label, []):
                for btn in self._seg_buttons.get(seg, []):
                    btn.apply_theme()
        else:
            self._hidden_segment_classes.add(label)
            self._deselect_hidden_class(label)
        self._apply_class_visibility()

    def _deselect_hidden_class(self, label: str) -> None:
        """Drop from the selection the segments a newly-hidden class
        ORPHANS, and reset their buttons. Without this a selected segment
        with no visible button stays in ``_selected_segments`` (still
        driving the analysis) with nothing to deselect. Under the MULTISET
        a segment can render in several classes, so hiding one class must
        NOT deselect a segment still shown in another visible class; only
        a segment left with no visible placement is dropped. The caller
        re-runs the analysis against the pruned selection, so no refresh
        here.
        """
        if self.engine is None:
            return
        groups = self.engine.grouped_segments
        still_visible: set[str] = set()
        for name, segs in groups.items():
            if name not in self._hidden_segment_classes:
                still_visible.update(segs)
        for seg in groups.get(label, []):
            if seg in still_visible:
                continue
            if seg in self._selected_segments:
                self._selected_segments.remove(seg)
            for btn in self._seg_buttons.get(seg, []):
                btn.setChecked(False)
                btn.set_state(SegmentState.DEFAULT)

    def _apply_class_visibility(self) -> None:
        """Re-lay the seg grid + vowel chart for the current visibility
        set, REUSING pooled buttons so the selection and per-button
        states survive a class toggle (``_populate_segments`` rebuilds
        and would reset them). Hiding a consonant class drops it from
        the grid; hiding the vowel class hides the chart, whose space
        the stretch=1 consonant column then reclaims automatically.
        ``self._seg_buttons`` is left as the FULL set so click and
        analysis handlers still resolve a hidden class' buttons.
        """
        if self.engine is None:
            return
        groups = visible_groups(
            dict(self.engine.grouped_segments),
            self._hidden_segment_classes,
        )
        groups.pop(VOWEL_GROUP_NAME, None)
        # Vocoids render in their own strip, never in the consonant grid.
        groups.pop(VOCOID_GROUP_NAME, None)
        consonant_buttons = {
            (manner, seg): self._seg_button_pool[self._pkey("c", seg, manner)]
            for manner, segs in groups.items()
            for seg in segs
            if self._pkey("c", seg, manner) in self._seg_button_pool
        }
        self.seg_grid_widget.set_groups(groups, consonant_buttons)
        has_vowels = bool(self.engine.grouped_segments.get(VOWEL_GROUP_NAME))
        if has_vowels and VOWEL_GROUP_NAME not in self._hidden_segment_classes:
            self.vowel_chart_widget.show()
        else:
            self.vowel_chart_widget.hide()
        # Vocoid strip mirrors the chart: hidden if its class is hidden,
        # else its pooled buttons (selection state preserved).
        if VOCOID_GROUP_NAME in self._hidden_segment_classes:
            self._vocoid_strip.hide()
        else:
            self._populate_vocoid_strip(
                {
                    seg: self._seg_button_pool[self._pkey("x", seg)]
                    for seg in self.engine.grouped_segments.get(
                        VOCOID_GROUP_NAME, []
                    )
                    if self._pkey("x", seg) in self._seg_button_pool
                }
            )
        # A vowel-chart show/hide changes the consonant grid's width;
        # make the resulting resize relayout at once (the spillover
        # budget is otherwise only refreshed on the next interaction).
        self.seg_grid_widget.request_sync_relayout()
        # Repaint every button against the live selection/query. Showing
        # a class re-attaches its buttons in their DEFAULT state (hiding
        # forced them there); without re-running the analysis they would
        # render neutral instead of their MATCHED/UNMATCHED/SUGGESTED
        # state until the next unrelated interaction.
        self._apply_seg_filter()
        self._mode_ctrl.refresh_analysis()

    @staticmethod
    def _pkey(area: str, seg: str, manner: str = "") -> str:
        """Pool key for a PLACEMENT (a glyph in one display slot). A
        multi-membership consonant renders in several manner rows and a Qt
        widget has ONE parent, so each placement needs its own instance;
        the pool is keyed by placement, not glyph. ``\\x00`` never appears
        in an IPA glyph or a manner label, so the parts can't collide."""
        return f"{area}\x00{manner}\x00{seg}"

    def _placement_button(self, pkey: str, seg: str) -> SegmentButton:
        """Return the SegmentButton for a placement (see :meth:`_pkey`),
        creating it on first use. Reused buttons reset to DEFAULT since the
        previous inventory may have left them checked or styled. Selection
        / analysis state is fanned out to every placement of a glyph via
        ``self._seg_buttons`` (glyph -> instances).
        """
        btn = self._seg_button_pool.get(pkey)
        if btn is None:
            btn = SegmentButton(seg)
            btn.pressed.connect(self._on_segment_pressed)
            btn.clicked.connect(
                lambda checked, s=seg: self._on_segment_clicked(s, checked)
            )
            btn.right_clicked.connect(self._on_segment_right_clicked)
            # Accessible name for screen readers: ``/x/`` (IPA
            # phoneme notation). Shared formatter so the web's
            # ``aria-label="/x/"`` and desktop's
            # ``setAccessibleName("/x/")`` stay in sync.
            btn.setAccessibleName(format_segment_accessible_label(seg))
            self._seg_button_pool[pkey] = btn
            return btn
        # Refresh theme on pool reuse defensively: a button reused from
        # the previously loaded inventory should already carry the
        # current palette, but re-applying is a cheap no-op when current
        # and guards against any missed toggle.
        btn.apply_theme()
        btn.setChecked(False)
        btn.set_state(SegmentState.DEFAULT)
        btn.setToolTip("")
        return btn

    def _build_feature_group(
        self, title: str, features: list[str]
    ) -> QFrame | None:
        """Build one labelled group card. Returns None if no features
        in this group are active in the current inventory. Parented to
        the left-column container; ``_redistribute_feature_cards`` will
        re-parent to whichever column the LPT balancer picks.
        """
        active = [f for f in features if f in self._feat_rows]
        if not active:
            return None
        group_frame = _ThemedCard(self._feat_left_col)
        glay = QVBoxLayout(group_frame)
        glay.setContentsMargins(0, 6, 0, 6)
        glay.setSpacing(1)
        title_label = QLabel(title)
        title_label.setFont(QFont("Noto Sans", 8, QFont.Weight.Bold))
        # Static styling once; color comes from QPalette so theme
        # changes only need setPalette (no setStyleSheet polish).
        title_label.setStyleSheet(
            "letter-spacing: 1px; background: transparent;"
            " border: none; padding: 0 8px 2px 8px;"
        )
        self._apply_title_palette(title_label)
        glay.addWidget(title_label)
        for feat in active:
            glay.addWidget(self._feat_rows[feat])
        return group_frame

    @staticmethod
    def _apply_title_palette(label: QLabel) -> None:
        """Set the card-title color via QPalette (live ``text_dim``)."""
        pal = label.palette()
        pal.setColor(QPalette.ColorRole.WindowText, QColor(C["text_dim"]))
        label.setPalette(pal)

    def _init_feature_pool(self) -> None:
        """Pre-create a FeatureRow per FEATURE_ORDER entry and build the
        FEATURE_GROUPS cards. Column placement happens per-inventory in
        ``_redistribute_feature_cards`` because card heights depend on
        the active feature count (e.g. Tongue-Root has 1 active feature
        in Hayes but 4 in Blevins).

        ``_feat_row_pool`` keeps every row created; ``_feat_rows`` is
        the active subset and is what external code iterates.
        """
        for feat in FEATURE_ORDER:
            if feat not in self._feat_row_pool:
                row = FeatureRow(feat)
                row.value_changed.connect(self._on_feature_changed)
                row.plus_btn.pressed.connect(self._on_feature_pressed)
                row.minus_btn.pressed.connect(self._on_feature_pressed)
                self._feat_row_pool[feat] = row
        if self._feature_pool_initialized and self._feat_cards:
            return
        # Temporarily expose pool rows via _feat_rows so
        # _build_feature_group can find them while constructing cards.
        self._feat_rows = dict(self._feat_row_pool)
        for title, feats_list in FEATURE_GROUPS:
            card = self._build_feature_group(title, feats_list)
            if card is not None:
                card.hide()
                self._feat_cards.append((card, list(feats_list)))
        # Reset to the active-only contract; _populate_features will
        # repopulate for the current inventory.
        self._feat_rows = {}
        for row in self._feat_row_pool.values():
            row.setVisible(False)
        self._feature_pool_initialized = True

    def _populate_features(self) -> None:
        """Show / hide / reset pool rows for the active feature set, build
        the Other card for non-FEATURE_ORDER features, then balance the
        cards across the two columns.
        """
        if self.engine is None:
            return
        # Shared filter. STRICT drops features that are uniformly
        # ``0`` across the inventory (a +f request would return ∅).
        # WILDCARD surfaces every feature: a request relaxes
        # against unspecified values, so the row IS interactable.
        # Same source the web bridge reads via
        # ``build_inventory_summary(..., mode=...)``.
        active_feature_set: set[str] = set(
            self.engine.active_features_for_mode(self._match_mode)
        )
        self._init_feature_pool()
        self._selected_features.clear()
        self._feat_rows = {}
        for feat, row in self._feat_row_pool.items():
            if feat in active_feature_set:
                row.setVisible(True)
                # Pick up any palette change that happened while this
                # row was hidden (``theme.apply`` skips inactive rows);
                # a cheap no-op when the row's theme is already current.
                row.apply_theme()
                row.reset()
                self._feat_rows[feat] = row
            else:
                row.setVisible(False)
        # Build the Other card BEFORE redistribute so it joins the
        # same column-balancing pass as the standard cards.
        unknown_active = sort_features(
            [f for f in active_feature_set if f not in set(FEATURE_ORDER)]
        )
        self._refresh_other_card(unknown_active)
        self._redistribute_feature_cards(active_feature_set)
        self._apply_feat_filter()

    def _refresh_other_card(self, unknown_active: list[str]) -> None:
        """Rebuild the dynamic "Other" card for inventory-specific
        features that don't appear in FEATURE_ORDER. Doesn't place it
        in a column; that happens in ``_redistribute_feature_cards``.
        """
        if self._other_card is not None:
            for feat in list(self._feat_rows.keys()):
                if feat not in self._feat_row_pool:
                    orphan = self._feat_rows.pop(feat)
                    orphan.hide()
                    orphan.setParent(None)
            self._other_card.hide()
            self._other_card.setParent(None)
            self._other_card.deleteLater()
            self._other_card = None
        if not unknown_active:
            return
        for feat in unknown_active:
            row = FeatureRow(feat)
            row.value_changed.connect(self._on_feature_changed)
            row.plus_btn.pressed.connect(self._on_feature_pressed)
            row.minus_btn.pressed.connect(self._on_feature_pressed)
            self._feat_rows[feat] = row
        self._other_card = self._build_feature_group("Other", unknown_active)
        if self._other_card is not None:
            self._other_card.hide()

    def _redistribute_feature_cards(self, active: set[str]) -> None:
        """Place cards in left/right columns using soft pins + LPT.
        Re-runs on every inventory load because card heights vary
        with the active feature count.

        Placement is delegated to
        :py:func:`phonology_shared.presentation.layout.distribute_feature_groups`
        so the web app uses the same algorithm via Pyodide. This
        function only does the Qt-specific work: clear and refill
        the column layouts and toggle card visibility.
        """
        self._take_cards_out_of_columns()
        cards_by_title: dict[str, QFrame] = {}
        sizes: dict[str, int] = {}
        for card, feats in self._feat_cards:
            n_active = sum(1 for f in feats if f in active)
            title = self._card_title(card)
            if not title:
                continue
            cards_by_title[title] = card
            sizes[title] = n_active
            card.setVisible(n_active > 0)
        group_order = [t for t, _ in FEATURE_GROUPS]
        if self._other_card is not None:
            other_title = self._card_title(self._other_card) or "Other"
            n_active = sum(1 for f in active if f not in self._feat_row_pool)
            cards_by_title[other_title] = self._other_card
            sizes[other_title] = n_active
            self._other_card.setVisible(n_active > 0)
            if other_title not in group_order:
                group_order.append(other_title)
        left_names, right_names = distribute_feature_groups(
            sizes, group_order=group_order
        )
        for name in left_names:
            self._feat_left_layout.addWidget(cards_by_title[name])
        for name in right_names:
            self._feat_right_layout.addWidget(cards_by_title[name])
        self._feat_left_layout.addStretch()
        self._feat_right_layout.addStretch()

    def _apply_feature_density(self) -> None:
        """Flip every pooled :py:class:`FeatureRow` between comfortable
        and compact density based on the active feature count.

        Applied to the ENTIRE pool (not just active rows) because the
        next inventory might re-activate a row that was hidden during
        this load, and we want a clean inherited density on the
        re-show path. The density set is idempotent, so the bulk apply
        is cheap on rapid inventory swaps. Threshold lives in
        :py:data:`layout.FEAT_COMPACT_THRESHOLD` so a future web
        parity implementation reads the same number.
        """
        compact = len(self._feat_rows) >= layout.FEAT_COMPACT_THRESHOLD
        for row in self._feat_row_pool.values():
            row.set_compact(compact)

    def _take_cards_out_of_columns(self) -> None:
        """Empty both column layouts. Card widgets stay alive (held by
        ``_feat_cards`` / ``_other_card``); spacer items get released.
        """
        for col_layout in (self._feat_left_layout, self._feat_right_layout):
            while col_layout.count():
                col_layout.takeAt(0)

    @staticmethod
    def _card_title(card: QFrame) -> str:
        """Read the title text from a feature-group card. The card's
        first child is always a QLabel(title) per ``_build_feature_group``.
        """
        card_layout = card.layout()
        if card_layout is None or card_layout.count() == 0:
            return ""
        item = card_layout.itemAt(0)
        if item is None:
            return ""
        first = item.widget()
        if first is not None and hasattr(first, "text"):
            return cast(str, first.text())
        return ""

    @contextmanager
    def _batched_updates(self) -> Iterator[None]:
        """Suspend Qt paint events for the duration. Depth-aware so
        nested scopes share one setUpdatesEnabled(False/True) pair,
        which prevents an inner exit from re-enabling paint mid-rebuild.
        """
        if self._batched_depth == 0:
            self.setUpdatesEnabled(False)
        self._batched_depth += 1
        try:
            yield
        finally:
            self._batched_depth -= 1
            if self._batched_depth == 0:
                self.setUpdatesEnabled(True)

    def _on_hsplit_moved(self, *_args: object) -> None:
        """Splitter-drag callback. Re-runs the seg-pane layout rules
        (vowel chart width + stack-vs-side-by-side) using the new
        seg-pane width. The widgets themselves don't re-measure on
        resize; width is pushed in from here, so a drag is one
        cheap layout invalidation instead of the per-pixel widget
        churn an earlier attempt produced.
        """
        sizes = self._hsplit.sizes()
        if not sizes:
            return
        self._on_seg_pane_width_changed(sizes[0])

    def _on_seg_pane_width_changed(self, seg_pane_w: int) -> None:
        """Apply the shared layout rules to the seg pane internals
        whenever the seg-pane width changes (initial layout, splitter
        drag, window resize, or inventory-load fit). Pure-Python
        decisions come from ``phonology_shared.presentation.layout``; this
        method just wires the results into Qt.

        Decisions delegated:
          * ``vowel_chart_width()`` → push into the chart
            via ``set_target_width``.
          * ``should_stack_vowels(seg_pane_w)`` → flip the chart
            between the side-by-side slot (right of consonants) and
            the bottom-stacked slot (under consonants). Run at most
            once per threshold crossing so a continuous drag doesn't
            churn the layout.

        Idempotent on same-width calls. The resize event filter
        fires this on every resizeEvent, including Qt's own internal
        layout passes; the early-return below keeps that cheap.
        """
        if seg_pane_w == self._last_seg_pane_w:
            return
        self._last_seg_pane_w = seg_pane_w
        self.vowel_chart_widget.set_target_width(layout.vowel_chart_width())
        should_stack = layout.should_stack_vowels(seg_pane_w)
        if should_stack == self._seg_vowels_stacked:
            return
        self._seg_vowels_stacked = should_stack
        # Move the chart between the two slots. ``QLayout.removeWidget``
        # detaches without reparenting; we re-add to the new container,
        # which is owned by the same parent widget either way.
        if should_stack:
            self._seg_h_pair.removeWidget(self.vowel_chart_widget)
            # Insert at index 1, directly under the consonants pair,
            # before the trailing stretch.
            self._seg_content_layout.insertWidget(
                1,
                self.vowel_chart_widget,
                stretch=0,
                alignment=Qt.AlignmentFlag.AlignLeft
                | Qt.AlignmentFlag.AlignTop,
            )
        else:
            self._seg_content_layout.removeWidget(self.vowel_chart_widget)
            self._seg_h_pair.addWidget(
                self.vowel_chart_widget,
                stretch=0,
                alignment=Qt.AlignmentFlag.AlignTop,
            )

    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:
        """Activate the clicked panel on a press in its empty area,
        and keep the seg-pane-dependent layout state (vowel chart
        width, stack-vs-side-by-side flag) in sync whenever the seg
        panel changes width, not only on splitter drag.

        Installed on ``seg_panel`` / ``feat_panel`` only, so ``a0`` is
        always one of the two.
        """
        if a1 is None:
            return False
        # Width-change hook: any time the seg panel is resized (window
        # drag, splitter drag, programmatic resize, even the initial
        # show event), re-run the shared layout policy so the vowel
        # chart and stack flag stay aligned with the seg pane's
        # actual width. QSplitter's ``splitterMoved`` only fires on
        # user-drag, not on automatic stretch-factor redistribution,
        # so we hook the widget's own resize instead.
        if a0 is self.seg_panel and a1.type() == QEvent.Type.Resize:
            self._on_seg_pane_width_changed(self.seg_panel.width())
            return False
        if a1.type() != _QEVENT_MOUSE_BUTTON_PRESS:
            return False
        if a0 is self.seg_panel and self._mode_ctrl.mode != Mode.SEG_TO_FEAT:
            self._set_mode(Mode.SEG_TO_FEAT)
        elif (
            a0 is self.feat_panel and self._mode_ctrl.mode != Mode.FEAT_TO_SEG
        ):
            self._set_mode(Mode.FEAT_TO_SEG)
        return False

    # State changes are immediate; analysis is debounced via _debounce.
    def _on_segment_clicked(self, segment: str, checked: bool) -> None:
        # Selection is keyed by the GLYPH; the display fans out to every
        # placement (a multi-membership consonant has one button per
        # manner row) so its rows never disagree.
        instances = self._seg_buttons.get(segment, [])
        if self._mode_ctrl.mode != Mode.SEG_TO_FEAT:
            # Real mouse clicks switch mode via _on_segment_pressed
            # before the clicked signal fires; this branch protects
            # programmatic / test callers from mutating state.
            for btn in instances:
                btn.setChecked(False)
            return
        target = SegmentState.SELECTED if checked else SegmentState.DEFAULT
        for btn in instances:
            btn.setChecked(checked)
            btn.set_state(target)
        self._clear_undo_reset()
        self._session.toggle_segment(segment, checked)
        self._debounce.start()

    def _on_segment_right_clicked(self, segment: str) -> None:
        """Copy the segment symbol to the clipboard when the user
        right-clicks a segment button. Gated to ``Mode.SEG_TO_FEAT``
        because that's when the segments pane drives interaction; in
        FEAT_TO_SEG mode the buttons are display-only (matched /
        unmatched paint) and a right-click "copy" would surprise.

        Status-bar feedback confirms the copy so the user gets the
        same affordance they'd see from a Qt-style "Copied X" toast
        without us pulling in a transient overlay widget.
        """
        if self._mode_ctrl.mode != Mode.SEG_TO_FEAT:
            return
        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        clipboard = app.clipboard()
        status = self.statusBar()
        if clipboard is None or status is None:
            return
        clipboard.setText(segment)
        # Transient confirmation: shows briefly, then auto-reverts to
        # the persistent inventory summary so copying never leaves the
        # bottom border stuck on "Copied ...".
        status.showMessage(clipboard_copy_message(segment), 2500)

    def _on_segment_pressed(self) -> None:
        """Mouse press on a segment button: switch to seg mode before
        the click signal lands.
        """
        if self._mode_ctrl.mode != Mode.SEG_TO_FEAT:
            self._set_mode(Mode.SEG_TO_FEAT)

    def _on_feature_changed(self, feature: str, value: str) -> None:
        if self._mode_ctrl.mode != Mode.FEAT_TO_SEG:
            return
        self._clear_undo_reset()
        self._session.set_feature(feature, value)
        self._debounce.start()

    def _on_feature_pressed(self) -> None:
        """Mouse press on a +/- button: switch to feat mode before the
        value_changed signal lands.
        """
        if self._mode_ctrl.mode != Mode.FEAT_TO_SEG:
            self._set_mode(Mode.FEAT_TO_SEG)

    def _run_pending_update(self) -> None:
        """Fired by the debounce timer; dispatches to the active mode."""
        with self._batched_updates():
            if self._mode_ctrl.mode == Mode.SEG_TO_FEAT:
                self._update_seg_to_feat()
            else:
                self._update_feat_to_seg()

    def _apply_match_mode_btn(self) -> None:
        """Reflect ``self._match_mode`` on the panel-header button:
        checked state + tooltip. The accent fill comes from the
        ``:checked`` rule in :py:func:`_match_mode_btn_style`, so a
        theme or palette-mode swap that re-runs the style helper
        propagates the new accent here automatically: no per-mode
        inline CSS to keep in sync.

        Tooltip strings come from the shared constants module so
        the desktop and the web's ``title`` attribute render
        identical hover text."""
        from phonology_shared.presentation.constants import (
            MATCH_MODE_TOOLTIP_STRICT_ACTIVE,
            MATCH_MODE_TOOLTIP_WILDCARD_ACTIVE,
        )

        is_wild = self._match_mode is MatchMode.WILDCARD
        self._match_mode_btn.setChecked(is_wild)
        self._match_mode_btn.setToolTip(
            MATCH_MODE_TOOLTIP_WILDCARD_ACTIVE
            if is_wild
            else MATCH_MODE_TOOLTIP_STRICT_ACTIVE
        )

    def _toggle_match_mode(self) -> None:
        """Flip strict↔wildcard, persist the choice, refresh the
        feature pane (wildcard surfaces all-0 features that strict
        hides), and re-run the active analysis."""
        self._match_mode = (
            MatchMode.STRICT
            if self._match_mode is MatchMode.WILDCARD
            else MatchMode.WILDCARD
        )
        write_setting(
            self._settings, SettingsKey.MATCH_MODE, str(self._match_mode)
        )
        self._apply_match_mode_btn()
        if self.engine is None:
            return
        # Feature pane filter is mode-aware; rebuild it before re-
        # running the analysis so the rows the new mode wants to
        # surface are present. The rebuild clears the live FEAT query,
        # so capture it first and re-apply it onto the rebuilt rows
        # (dropping features the new mode no longer surfaces) through
        # the same restore loop a SEG↔FEAT switch uses, mirroring the
        # web, which keeps the query across a strict↔wildcard toggle.
        saved_query = dict(self._selected_features)
        self._populate_features()
        self._mode_ctrl.restore_feature_selection(saved_query)
        self._run_pending_update()

    def _analysis_spec_rows_per_col(self) -> int:
        """How many minimal-spec rows the Class tab shows before it must
        scroll. Passed to the shared renderer so a long minimal-spec
        list fills the pane's height then wraps into columns instead of
        scrolling in a single column. Unlike the web pane (height-locked
        to the shared floor), the desktop pane grows with the window, so
        this is measured from the live tab each refresh rather than
        assumed constant."""
        view = self.analysis.content
        viewport = view.viewport()
        if viewport is None:
            return ANALYSIS_MIN_VISIBLE_ROWS
        metrics = QFontMetrics(view.font())
        line = metrics.lineSpacing()
        # Each column is one multi-line cell, so a spec row is basically
        # one text line plus the table's per-row border-spacing (2 px).
        row_h = line + 2
        # Reserve the "Minimal specifications (N):" heading (a line plus
        # its paragraph gap) and the table's top/bottom cell padding.
        available = viewport.height() - line * 2 - 6
        return max(ANALYSIS_MIN_VISIBLE_ROWS, available // row_h)

    def _update_seg_to_feat(self) -> None:
        """Apply the SEG-mode summary to the panels. The shared
        ``summarize_segment_selection`` returns one payload for any
        input (including the empty selection), so there is no special
        empty-selection branch here. ``segment_states`` is sparse, so
        each button reads its state as
        ``.get(seg, default_segment_state)``. The web bridge path
        consumes the same payload shape.
        """
        if not self.engine:
            return
        summary = summarize_segment_selection(
            self.engine,
            self._selected_segments,
            mode=self._match_mode,
            rows_per_column=self._analysis_spec_rows_per_col(),
        )
        for feat, row in self._feat_rows.items():
            state = summary["feature_rows"][feat]
            row.set_display(
                state["value"],
                bool(state["shared"]),
                contrastive=bool(state["contrastive"]),
                badge=state["badge"],
            )
        seg_states = summary["segment_states"]
        seg_default = summary["default_segment_state"]
        for seg, btns in self._seg_buttons.items():
            seg_state = seg_states.get(seg, seg_default)
            for btn in btns:
                btn.set_state(seg_state)
        self.analysis.set_suggested_segments(summary["suggested"])
        self._apply_analysis_tabs(summary["analysis_tabs"])

    def _update_feat_to_seg(self) -> None:
        """Apply the FEAT-mode summary to the panels. Like
        :py:meth:`_update_seg_to_feat`, the shared helper returns one
        payload for any input (including the empty spec), with a sparse
        ``segment_states`` over a ``default_segment_state`` baseline, so
        there is no separate empty-selection branch."""
        if not self.engine:
            return
        summary = summarize_feature_query(
            self.engine,
            self._selected_features,
            mode=self._match_mode,
        )
        seg_states = summary["segment_states"]
        seg_default = summary["default_segment_state"]
        for seg, btns in self._seg_buttons.items():
            state = seg_states.get(seg, seg_default)
            for btn in btns:
                btn.set_state(state)
        self.analysis.set_suggested_segments([])
        self._apply_analysis_tabs(summary["analysis_tabs"])

    def _on_analysis_copied(self, message: str) -> None:
        self.status.showMessage(message, 2500)

    def _on_complete_class_requested(self) -> None:
        """Append any suggested segments to form a natural class."""
        if not self.engine or self._mode_ctrl.mode != Mode.SEG_TO_FEAT:
            return
        suggested = list(self.analysis._suggested_segments)
        if not suggested:
            return
        self._clear_undo_reset()
        added = False
        for seg in suggested:
            if seg not in self._selected_segments:
                self._session.toggle_segment(seg, True)
                added = True
            for btn in self._seg_buttons.get(seg, []):
                btn.setChecked(True)
                btn.set_state(SegmentState.SELECTED)
        if added:
            self._debounce.stop()
            with self._batched_updates():
                self._update_seg_to_feat()

    def _on_seg_filter_changed(self, _text: str = "") -> None:
        self._apply_seg_filter()

    def _apply_seg_filter(self) -> None:
        """Filter consonant grid buttons and group headers by glyph."""
        query = (
            unicodedata.normalize("NFC", self.seg_filter_input.text())
            .strip()
            .casefold()
        )
        grid = self.seg_grid_widget
        groups_items = list(grid._groups.items())
        headers = grid._headers
        buttons = grid._buttons
        if not query:
            for hdr in headers:
                hdr.setVisible(True)
            for btn in buttons.values():
                btn.setVisible(True)
            return
        for idx, (manner, segs) in enumerate(groups_items):
            any_match = False
            for seg in segs:
                matches = query in unicodedata.normalize("NFC", seg).casefold()
                seg_btn = buttons.get((manner, seg))
                if seg_btn is not None:
                    seg_btn.setVisible(matches)
                if matches:
                    any_match = True
            if idx < len(headers):
                headers[idx].setVisible(any_match)

    def _on_feat_filter_changed(self, _text: str = "") -> None:
        self._apply_feat_filter()

    def _apply_feat_filter(self) -> None:
        """Filter feature rows and group cards by feature name."""
        query = self.feat_filter_input.text().strip().casefold()
        cards: list[tuple[QFrame, list[str]]] = list(self._feat_cards)
        if self._other_card is not None:
            other_feats = [
                f for f in self._feat_rows if f not in self._feat_row_pool
            ]
            cards.append((self._other_card, other_feats))
        for card, feats in cards:
            any_visible = False
            for feat in feats:
                row = self._feat_rows.get(feat)
                if row is None:
                    continue
                matches = not query or query in feat.casefold()
                row.setVisible(matches)
                if matches:
                    any_visible = True
            card.setVisible(any_visible)

    def _clear_undo_reset(self) -> None:
        self._clear_undo = None
        self.undo_seg_btn.hide()
        self.undo_feat_btn.hide()

    def _undo_clear(self) -> None:
        """Restore the exact mode and selection captured before Clear."""
        snapshot = self._clear_undo
        if snapshot is None:
            return
        self._clear_undo_reset()
        self._debounce.stop()
        saved_mode, saved_segs, saved_feats = snapshot
        self._mode_ctrl.mode = saved_mode
        self._mode_ctrl.saved_seg_state = list(saved_segs)
        self._mode_ctrl.saved_feat_state = dict(saved_feats)
        with self._batched_updates():
            self._mode_ctrl.apply_panel_chrome()
            self._mode_ctrl.apply_row_interactivity()
            self._mode_ctrl.restore_segment_selection()
            self._mode_ctrl.restore_feature_selection()
        self._run_pending_update()

    def _apply_analysis_tabs(self, tabs: AnalysisTabsPayload) -> None:
        """Unpack ``analysis_tabs`` into ``AnalysisPanel.set_sections``.
        Manual unpack because ``"class"`` is a Python keyword and can't
        ride ``**tabs``.
        """
        self.analysis.set_sections(
            tabs["class"],
            tabs["features"],
            tabs["contrasts"],
            contrasts_enabled=tabs["contrasts_enabled"],
            class_state=tabs["class_state"],
        )

    def _clear_then_activate(self, mode: Mode) -> None:
        """Clear button handler: empty the selection, snap to ``mode``,
        and render the empty-selection state.

        Clear is "make the selection empty", not a distinct UI state.
        The view-model's empty-selection payload produces the default
        placeholder text (same shape as app launch), so the post-clear
        analysis re-renders through the normal pipeline:
        :py:meth:`ModeController.apply_phases` schedules the deferred
        refresh on a mode change; the same-mode branch refreshes
        directly.
        """
        pane = "seg" if mode == Mode.SEG_TO_FEAT else "feat"
        self._reset_both_sides(silent=False, pane=pane)
        if self._mode_ctrl.mode != mode:
            self._set_mode(mode)
        else:
            self._mode_ctrl.refresh_analysis()

    def _reset_both_sides(
        self, silent: bool = False, pane: str | None = None
    ) -> None:
        """Reset segments and features to their neutral state. Shared
        implementation behind both Clear buttons. "Clear means clear":
        the two panes are wired together, so each Clear wipes both.
        ``silent=True`` is the inventory-load path: visible selection
        resets but the saved cross-mode state survives (the user
        did not press Clear). The analysis pane is never wiped here;
        the caller's subsequent refresh re-renders the empty-selection
        state through the normal view-model pipeline, which is what
        produces the default placeholder text.
        """
        if not silent:
            has_state = bool(
                self._selected_segments
                or self._selected_features
                or self._mode_ctrl.saved_seg_state
                or self._mode_ctrl.saved_feat_state
            )
            if has_state:
                self._clear_undo = (
                    self._mode_ctrl.mode,
                    list(self._selected_segments),
                    dict(self._selected_features),
                )
                target_pane = pane or (
                    "seg"
                    if self._mode_ctrl.mode == Mode.SEG_TO_FEAT
                    else "feat"
                )
                self.undo_seg_btn.setVisible(target_pane == "seg")
                self.undo_feat_btn.setVisible(target_pane == "feat")
            else:
                self._clear_undo_reset()
        self._session.reset_selection()
        for btns in self._seg_buttons.values():
            for btn in btns:
                if btn._state != SegmentState.DEFAULT:
                    btn.set_state(SegmentState.DEFAULT)
                    btn.setChecked(False)
        for row in self._feat_rows.values():
            row.reset()
        if not silent:
            self._mode_ctrl.reset_saved_state()
