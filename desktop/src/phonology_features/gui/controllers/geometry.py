# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Window geometry and splitter sizing for :class:`MainWindow`.

Owns the policy that decides whether a load can change the window
shell, the splitter ratio, or the panel boundary. Reads and writes
the ownership flags (``has_saved_size``, ``has_saved_splitter``,
``anchor_pos``). Holds a back reference to MainWindow because
``resize`` / ``move`` / ``frameGeometry`` and the scroll widgets
all live there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from PyQt6 import sip
from PyQt6.QtCore import QByteArray, QPoint, QTimer
from PyQt6.QtGui import QScreen
from PyQt6.QtWidgets import QApplication

from phonology_features._settings import SettingsKey, safe_read_setting
from phonology_shared.chart.consonants import (
    VOCOID_GROUP_NAME,
    VOWEL_GROUP_NAME,
)
from phonology_shared.presentation import layout
from phonology_shared.presentation.view_models import _grouped_features

if TYPE_CHECKING:
    from PyQt6.QtCore import QSettings
    from PyQt6.QtWidgets import QSplitter

    from phonology_features.gui.main_window import MainWindow


class GeometryController:
    """Window shell sizing and splitter ratio policy."""

    # Floor for WM decoration when the WM reports zero (Wayland CSD,
    # some X11 themes). Keeps the window frame inside the screen on
    # inventory swaps even when Qt thinks frame == widget.
    MIN_DECO_W: ClassVar[int] = 8
    MIN_DECO_H: ClassVar[int] = 32
    # Preferred analysis-pane height when the feature pane already
    # fits its content. On short windows where the features need more
    # height than they'd get with this floor, ``apply_splitter_sizes``
    # gives priority to fitting the feature pane and lets the analysis
    # pane shrink past this (down to ``HARD_MIN_ANALYSIS_H``), because
    # features are the primary inspection surface and analysis text
    # reflows comfortably to whatever room is left.
    MIN_ANALYSIS_H: ClassVar[int] = layout.MIN_ANALYSIS_H
    # Absolute floor so analysis is at least its title bar + a line
    # of text on the worst-case window size.
    HARD_MIN_ANALYSIS_H: ClassVar[int] = layout.HARD_MIN_ANALYSIS_H
    # First-launch floor. The content-derived width can come out
    # around 900-1100 px depending on the inventory, which leaves the
    # analysis pane visibly cramped on a fresh install. The floor
    # lives in ``phonology_shared.presentation.layout``; the web
    # duplicates it by hand as the 1252x900 literals in style.css's
    # ``--unit`` computation, with a pointer comment back to
    # layout.py.
    MIN_FIRST_LAUNCH_W: ClassVar[int] = layout.MIN_FIRST_LAUNCH_W
    MIN_FIRST_LAUNCH_H: ClassVar[int] = layout.MIN_FIRST_LAUNCH_H

    def __init__(
        self,
        window: MainWindow,
        hsplit: QSplitter,
        vsplit: QSplitter,
        settings: QSettings,
    ) -> None:
        self._w = window
        self._hsplit = hsplit
        self._vsplit = vsplit
        self._settings = settings
        # Public state read and written directly by tests and other
        # MainWindow methods; these flags are the controller's contract.
        self.has_saved_size: bool = False
        self.has_saved_splitter: bool = False
        self.min_analysis_h: int = self.MIN_ANALYSIS_H
        # Anchor for programmatic resizes, updated only by user moves
        # (mouse drag). Reading live self.pos() each resize caused
        # leftward drift on Wayland compositors that nudge the reported
        # position by 1-2 px in response to geometry requests.
        self.anchor_pos: QPoint | None = None
        # Nonzero while we're mid-programmatic resize so the paired
        # moveEvent doesn't treat the compositor's response as a user
        # drag. A counter, not a bool, so a nested call from within a
        # programmatic resize (an inventory load that triggers
        # fit_window_to_size while another is still in its finally)
        # doesn't drop the outer guard when the inner call exits.
        self._programmatic_geom_depth: int = 0
        # Re-entrancy guard while fit_to_content() pumps processEvents()
        # so nested triggers cannot run two fits simultaneously. If a
        # nested trigger fires mid-fit, replay once after the outer fit
        # finishes instead of silently dropping it.
        self._fitting: bool = False
        self._refit_pending: bool = False

    # ------------------------------------------------------------------
    # Screen / clamping
    # ------------------------------------------------------------------
    def target_screen(self) -> QScreen | None:
        """Primary screen for initial placement. The user can drag the
        window anywhere afterwards; that position is what's persisted.
        """
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        return app.primaryScreen()

    def clamp_size_to_screen(
        self, w: int, h: int, deco_w: int = 40, deco_h: int = 40
    ) -> tuple[int, int]:
        """Clamp ``(w, h)`` so widget + decoration fits in
        ``availableGeometry``. Defaults to 40 px decoration, the
        heuristic used pre-show when real decoration isn't known.
        """
        screen = self.target_screen()
        if screen is None:
            return w, h
        avail = screen.availableGeometry()
        return (
            min(w, max(640, avail.width() - deco_w)),
            min(h, max(480, avail.height() - deco_h)),
        )

    def is_pos_visible(self, pos: QPoint, w: int, h: int) -> bool:
        """True if at least the title-bar strip of a ``(w, h)`` window
        anchored at ``pos`` lands inside any connected screen's
        :py:meth:`QScreen.availableGeometry`. Guards against stale
        saved positions from a previous monitor configuration that
        would otherwise place the window entirely off-screen, where the
        user sees the launcher succeed but no window appears.
        """
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return True
        title_strip_h = 24
        x, y = pos.x(), pos.y()
        for screen in app.screens():
            avail = screen.availableGeometry()
            inter_left = max(x, avail.left())
            inter_right = min(x + w, avail.right())
            inter_top = max(y, avail.top())
            inter_bottom = min(y + title_strip_h, avail.bottom())
            if inter_right > inter_left and inter_bottom > inter_top:
                return True
        return False

    def default_window_size(self) -> tuple[int, int]:
        """Fresh-install window size. Delegates the policy to the
        Qt-free :py:func:`layout.recommended_initial_window_size` so
        the same fraction-of-screen rule applies on both desktop and
        web. The result is then clamped to the actual screen so the
        resize never overshoots.
        """
        screen = self.target_screen()
        if screen is None:
            return self.MIN_FIRST_LAUNCH_W, self.MIN_FIRST_LAUNCH_H
        avail = screen.availableGeometry()
        w, h = layout.recommended_initial_window_size(
            avail.width(), avail.height()
        )
        return self.clamp_size_to_screen(w, h)

    def ensure_visible_on_screen(self) -> None:
        """Run after first show. Leaves the window alone when it's a
        reasonable size and intersects any screen; only recenters when
        truly off-screen. ``raise_`` / ``activateWindow`` fire only on
        the recovery path (on the happy path they cause a visible
        focus blink on some Linux WMs).
        """
        if sip.isdeleted(self._w):
            return
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        screen = self.target_screen()
        if screen is None:
            return
        frame = self._w.frameGeometry()
        sane_size = frame.width() >= 300 and frame.height() >= 200
        if sane_size and any(
            s.geometry().intersects(frame) for s in app.screens()
        ):
            return
        avail = screen.availableGeometry()
        frame.moveCenter(avail.center())
        self._w.move(frame.topLeft())
        self._w.raise_()
        self._w.activateWindow()

    # ------------------------------------------------------------------
    # Event hooks (MainWindow forwards Qt overrides into these)
    # ------------------------------------------------------------------
    def on_user_move(self, pos: QPoint) -> None:
        """Called from ``MainWindow.moveEvent``. Updates the resize
        anchor only when the move was user-initiated, not when we
        triggered it ourselves via the programmatic_geom guard.
        """
        if self._programmatic_geom_depth == 0:
            self.anchor_pos = pos

    def mark_splitter_owned(self, *_args: object) -> None:
        """Promoted to user-owned the first time a splitter handle
        moves under user input. Subsequent inventory loads then
        leave both splitters alone. Wired to splitterMoved by
        MainWindow."""
        self.has_saved_splitter = True

    # ------------------------------------------------------------------
    # Fit / restore
    # ------------------------------------------------------------------
    def fit_to_content(self) -> None:
        """Measure content and size the splitters; on first launch
        only, also size the top-level window.

        Window-geometry policy: once ``has_saved_size`` is True (either
        because settings had a saved size at startup, or because the
        first-launch auto-fit ran and claimed one), inventory changes
        must not resize or move the window. The user (or their last
        session's saved state) owns the shell, and inventory swaps only
        repaint the scrollable interior. The previous behaviour chased
        every inventory's content ``sizeHint`` with ``self.resize()``,
        which produced visible layout shift on every load and clobbered
        the user's manual window sizing.

        Guarded against post-teardown firing: this runs deferred via
        ``QTimer.singleShot(0, ...)`` after an inventory swap, so a
        close in the same tick can leave the window's C++ object
        already deleted (mirrors the ``ModeController`` guard).
        """
        if sip.isdeleted(self._w):
            return
        if self._fitting:
            self._refit_pending = True
            return
        self._fitting = True
        self._refit_pending = False
        try:
            self._fit_to_content_once()
            if self._refit_pending and not sip.isdeleted(self._w):
                self._refit_pending = False
                self._fit_to_content_once()
        finally:
            self._refit_pending = False
            self._fitting = False

    def _fit_to_content_once(self) -> None:
        """Single pass of :py:meth:`fit_to_content`."""
        QApplication.processEvents()
        # Seg panel sticks to its natural content width. Extra
        # horizontal room belongs to the feature pane (stretch=1 on
        # the splitter), not to dead space after the vowels.
        seg_content = self._w._seg_scroll.widget()
        seg_content_w = seg_content.sizeHint().width() if seg_content else 400
        seg_chrome = 28 + 6  # panel margins (14 * 2) + scrollbar
        seg_need_w = seg_content_w + seg_chrome
        feat_content = self._w._feat_scroll.widget()
        feat_content_w = (
            feat_content.sizeHint().width() if feat_content else 380
        )
        feat_chrome = 28 + 6
        feat_padding = 40
        feat_need_w = feat_content_w + feat_chrome + feat_padding
        # Heights come from the shared layout helpers, not Qt's
        # ``sizeHint``. The helpers compute from inventory data
        # directly so we don't have to wait for Qt's reflow, and so
        # the same numbers appear on the web bundle via the CSS-
        # variable relay. Falls back to ``sizeHint`` if the engine
        # isn't ready yet (e.g. early startup before _populate runs).
        engine = self._w.engine
        if engine is not None:
            cons_groups = [
                len(segs)
                for manner, segs in engine.grouped_segments.items()
                if manner not in (VOWEL_GROUP_NAME, VOCOID_GROUP_NAME)
            ]
            # Predict the eventual seg pane width (post-splitter) so
            # ``seg_pane_n_cols`` picks the column count the grid
            # will actually paint at. Neither ``seg_panel.width()``
            # nor ``hsplit.width()`` is reliable here. On the
            # first-launch synchronous path they're constructor
            # defaults (480 and 100 px respectively). The window
            # width is reliable because the caller resizes the
            # window before showing it, so derive the hsplit-available
            # width from window.width(); ``distribute_pane_widths``
            # is then a pure function that yields the eventual seg
            # pane width.
            available_w = max(
                self._w.width(),
                seg_need_w + feat_need_w + 1,
                self.MIN_FIRST_LAUNCH_W,
            )
            seg_pane_w, _ = layout.distribute_pane_widths(
                available_w,
                seg_content_w=seg_need_w,
                feat_content_w=feat_need_w,
            )
            n_cols = layout.seg_pane_n_cols(seg_pane_w)
            seg_content_h = layout.seg_grid_natural_height(cons_groups, n_cols)
            cards = _grouped_features(
                list(engine.active_features_for_mode(self._w._match_mode))
            )
            # feature_panel_natural_height already includes PANEL_CHROME_V.
            feat_content_h = layout.feature_panel_natural_height(
                [len(card["features"]) for card in cards],
                group_names=[card["name"] for card in cards],
            )
            feat_min_need = feat_content_h
        else:
            seg_content_h = (
                seg_content.sizeHint().height() if seg_content else 400
            )
            feat_content_h = (
                feat_content.sizeHint().height() if feat_content else 400
            )
            feat_min_need = feat_content_h + layout.PANEL_CHROME_V
        feat_v_padding = 20
        top_need_h = feat_content_h + 80 + feat_v_padding
        # Cap each top-pane's minimum height so the analysis pane's
        # comfortable four-row floor is always reservable. Without
        # this cap, a tall inventory (Hayes' 28 features at full
        # natural content height ~ 597 px + chrome) would push
        # ``seg_panel.minimumHeight`` past the vsplit's
        # ``total - analysis_floor`` budget. Qt's splitter respects
        # per-child mins and the analysis pane silently collapses.
        # The cap is the maximum height the panel may claim as a
        # hard splitter floor; anything beyond that flows into the
        # panel's internal QScrollArea (already wired).
        vsplit_total = self._vsplit.height()
        floor = layout.analysis_content_floor_h()
        # ``handleWidth`` is the gap QSplitter reserves between its
        # children. We zero it at construction (see main_window's
        # vsplit setup), but read the live value here so a future
        # restyle that reinstates a non-zero handleWidth still keeps
        # the budget honest. Without this subtraction the top panel
        # min-height can exceed the hsplit's allocated slot by
        # ``handleWidth``, the panel overflows its parent's rect,
        # and the active panel's 1.5 px accent border lands in the
        # analysis pane.
        handle_h = self._vsplit.handleWidth()
        max_top_min = max(
            layout.MIN_TOP_PANE_H, vsplit_total - floor - handle_h
        )
        seg_min = min(seg_content_h + layout.PANEL_CHROME_V, max_top_min)
        feat_min = min(feat_min_need, max_top_min)
        self._w.seg_panel.setMinimumHeight(seg_min)
        self._w.feat_panel.setMinimumHeight(feat_min)
        analysis_h = self.min_analysis_h
        toolbar_h = 50
        total_need_h = top_need_h + analysis_h + toolbar_h + 30
        # Paint suspended so the window doesn't flash the new size
        # with the old splitter ratio before setSizes lands.
        screen = self.target_screen()
        with self._w._batched_updates():
            # First-launch only: claim a sensible window size from
            # the first inventory's content. Subsequent loads skip
            # this and rely on the splitter to absorb width changes.
            # Width policy is content-driven with two floors:
            #   * absolute floor (``MIN_FIRST_LAUNCH_W``, currently 1252)
            #     keeps the layout safe before any inventory loads.
            #   * vowel-safe floor, per-inventory, ensures the seg
            #     pane gets ``>= VOWEL_STACK_W`` so the vowel chart
            #     stays beside the consonants. This is the user's
            #     stated "default startup width should be the minimum
            #     needed so vowels don't display under the consonant
            #     segments" preference.
            if not self.has_saved_size:
                vowel_safe_w = layout.min_vowel_safe_window_w(feat_content_w)
                target_w = max(
                    seg_need_w + feat_need_w + 1,
                    vowel_safe_w,
                    self.MIN_FIRST_LAUNCH_W,
                )
                self.fit_window_to_size(
                    screen,
                    target_w,
                    max(total_need_h, self.MIN_FIRST_LAUNCH_H),
                )
            # The hsplit ratio (left/right between seg and feat) is
            # user-draggable, so once they've established a width
            # preference we leave it alone on inventory swap. Only
            # the first launch gets a content-derived hsplit ratio.
            # The vsplit (top vs analysis) is not user-draggable
            # (the handle is disabled), so we always re-fit it to
            # the new content. Otherwise loading a smaller inventory
            # would leave the analysis pane at its old size instead
            # of growing to absorb the freed space (the user's
            # "analysis as tall as it can be" preference).
            if not self.has_saved_splitter:
                self.apply_splitter_sizes(seg_need_w, feat_need_w, top_need_h)
            else:
                # Inventory-swap path: keep the user's vsplit size
                # stable so the analysis pane does not jitter across
                # loads. The seg / feat panel ``setMinimumHeight``
                # calls above already announced the new content
                # ceiling; Qt's layout pass picks it up without us
                # writing splitter sizes.
                self.reflow_top_pane_only(top_need_h)

    def fit_window_to_size(
        self, screen: QScreen | None, need_w: int, need_h: int
    ) -> None:
        """Resize the window to ``(need_w, need_h)`` and anchor it
        in place.

        Anchors to the user's last position; only shifts when the
        title bar would otherwise be off-screen. First load centers
        instead.
        """
        if screen is None:
            return
        avail = screen.availableGeometry()
        cur_w = self._w.width()
        cur_h = self._w.height()
        if self.anchor_pos is None:
            self.anchor_pos = self._w.pos()
        anchor = self.anchor_pos
        deco_w, deco_h, left_pad, top_pad = self.decoration_padding(anchor)
        new_w, new_h = self.clamp_size_to_screen(
            need_w, need_h, deco_w, deco_h
        )
        self._programmatic_geom_depth += 1
        try:
            if not self.has_saved_size:
                self._w.resize(new_w, new_h)
                frame = self._w.frameGeometry()
                frame.moveCenter(avail.center())
                self._w.move(frame.topLeft())
                self.anchor_pos = self._w.pos()
                self.has_saved_size = True
                return
            if new_w == cur_w and new_h == cur_h:
                return
            target_x = anchor.x()
            target_y = anchor.y()
            if target_x - left_pad < avail.x():
                target_x = avail.x() + left_pad
            if target_y - top_pad < avail.y():
                target_y = avail.y() + top_pad
            # Atomic setGeometry so one xdg_toplevel configure carries
            # both size and position and the compositor places once,
            # not twice (resize then move-back drifted on Wayland).
            self._w.setGeometry(target_x, target_y, new_w, new_h)
            if target_x != anchor.x() or target_y != anchor.y():
                # Off-screen recovery promoted to the new anchor.
                self.anchor_pos = QPoint(target_x, target_y)
        finally:
            self._programmatic_geom_depth -= 1

    def decoration_padding(self, old_pos: QPoint) -> tuple[int, int, int, int]:
        """Return ``(deco_w, deco_h, left_pad, top_pad)`` for the
        current frame.

        Trusts the WM-reported decoration when nonzero; falls back
        to ``MIN_DECO_*`` only when the WM reports zero (Wayland
        CSD, pre-show callers). Inflating real values past their
        true size used to shift the anchor a few pixels per resize.
        """
        if not self._w.isVisible():
            return self.MIN_DECO_W, self.MIN_DECO_H, 0, 0
        old_frame = self._w.frameGeometry()
        deco_w_reported = max(0, old_frame.width() - self._w.width())
        deco_h_reported = max(0, old_frame.height() - self._w.height())
        deco_w = deco_w_reported if deco_w_reported else self.MIN_DECO_W
        deco_h = deco_h_reported if deco_h_reported else self.MIN_DECO_H
        left_pad = max(0, old_pos.x() - old_frame.x())
        top_pad = max(0, old_pos.y() - old_frame.y())
        return deco_w, deco_h, left_pad, top_pad

    # ------------------------------------------------------------------
    # Splitter sizing
    # ------------------------------------------------------------------
    def restore_splitter_state(self) -> bool:
        """Apply saved horizontal+vertical splitter state. Returns
        True if at least one splitter was successfully restored, so
        the caller can suppress content-based sizing.
        """
        # QByteArray is what ``saveState`` produces. A non-QByteArray
        # value (hand-edited INI, previous schema) reaching
        # ``restoreState`` can crash or silently fail; the type
        # guard falls back cleanly to the unrestored case.
        h_state = safe_read_setting(
            self._settings,
            SettingsKey.HSPLIT_STATE,
            None,
            expected_type=QByteArray,
        )
        v_state = safe_read_setting(
            self._settings,
            SettingsKey.VSPLIT_STATE,
            None,
            expected_type=QByteArray,
        )
        restored = False
        if h_state is not None:
            if self._hsplit.restoreState(h_state):
                restored = True
        if v_state is not None:
            if self._vsplit.restoreState(v_state):
                restored = True
        return restored

    def apply_splitter_sizes(
        self, seg_need_w: int, feat_need_w: int, top_need_h: int
    ) -> None:
        """Distribute splitter sizes via the shared
        :py:func:`layout.distribute_pane_widths` policy. The feat
        pane lands at ``feat_need_w + cushion`` (content-driven, kept
        relatively consistent); the seg pane absorbs the rest so it
        fans out on wide screens. Vertical splitter then leaves the
        analysis pane its ``min_analysis_h`` floor.

        Called from ``fit_to_content``, which may run before the
        window is laid out (sync path when an inventory is auto-
        loaded from settings during ``__init__``). In that case
        ``vsplit.height()`` is 0 and we can't compute a sensible top
        height. The horizontal axis still applies, but
        ``mark_splitter_owned`` flips ``has_saved_splitter`` and
        blocks any future re-attempt, so schedule a one-shot retry for
        after the post-show layout pass so the vertical splitter
        still gets sized once before the user sees the analysis
        pane at the constructor default.
        """
        # Pre-show Qt leaves un-laid-out child splitters at their
        # default 100x30 geometry, so trusting ``total > 0`` before
        # ``isVisible()`` writes bogus split ratios (and skips the
        # post-layout retry). Defer until visible so the first real
        # layout pass sizes both axes cleanly.
        if not self._w.isVisible():
            QTimer.singleShot(
                0, lambda: self.fit_vsplit_after_layout(top_need_h)
            )
            return
        available = self._hsplit.width() or (seg_need_w + feat_need_w)
        seg_w, feat_w = layout.distribute_pane_widths(
            available,
            seg_content_w=seg_need_w,
            feat_content_w=feat_need_w,
        )
        self._hsplit.setSizes([seg_w, feat_w])
        # Notify the seg-pane internals (vowel chart sizing,
        # stack-vs-side-by-side) that the seg width changed. The
        # method is defined unconditionally on MainWindow; calling it
        # directly is offensive coding, so a future rename trips mypy
        # immediately rather than silently via a getattr fallback.
        self._w._on_seg_pane_width_changed(seg_w)
        total = self._vsplit.height()
        if total > 0:
            top_h = layout.top_pane_height(top_need_h, total)
            self._vsplit.setSizes([top_h, total - top_h])
            return
        QTimer.singleShot(0, lambda: self.fit_vsplit_after_layout(top_need_h))

    def reflow_top_pane_only(self, top_need_h: int) -> None:
        """Re-run the seg-pane spillover and feature-pane layout for
        the new inventory without changing the vsplit sizes. Called
        on inventory swaps after the first launch so the user's
        established analysis-pane height stays stable.

        ``top_need_h`` is kept as a parameter for symmetry with
        :py:meth:`apply_splitter_sizes` and for the future case
        where a very tall new inventory would push the cap (the
        analysis floor is sacrosanct via ``setMinimumHeight``, so the
        top pane's content overflows into its internal scroll area
        rather than mutating the vsplit). No splitter writes here, so
        layout reflow alone via Qt's normal resize-event path picks
        up the new top-pane content from the panel's
        ``setMinimumHeight`` that ``fit_to_content`` just applied.
        """
        del top_need_h  # unused, reserved for future cap-aware logic

    def fit_vsplit_after_layout(self, top_need_h: int) -> None:
        """Vertical-only fallback for the case in
        ``apply_splitter_sizes`` where the window hadn't been laid
        out yet. Runs after one event-loop tick (post-show); if
        height is still 0 we accept the constructor default rather
        than recurse. Guarded against post-teardown firing since it is
        the ``QTimer.singleShot(0, ...)`` target in two places."""
        if (
            sip.isdeleted(self._w)
            or not self._w.isVisible()
            or self.has_saved_splitter
        ):
            return
        total = self._vsplit.height()
        if total <= 0:
            return
        top_h = layout.top_pane_height(top_need_h, total)
        self._vsplit.setSizes([top_h, total - top_h])
