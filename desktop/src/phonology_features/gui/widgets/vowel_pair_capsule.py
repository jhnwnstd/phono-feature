# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Segmented capsule container for a vowel PAIR or CONTRAST_SET grid.

A vowel pair or multi-row contrast grid renders as ONE segmented capsule:
a shared rounded fill holding its mates, with ALL borders painted in a
single anti-aliased overlay pass on top of the child buttons.

Every edge segment (outer perimeter, rounded corner arcs, and shared
interior edges split at neighbour corners) is classified and stroked
EXACTLY ONCE at uniform thickness, so adjacent highlighted cells never
double their shared border, spanning cells split cleanly across mixed-
state neighbours, and outer rounded corners stay crisp instead of being
clipped by the capsule mask.
"""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QColor,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QRegion,
    QResizeEvent,
    QShowEvent,
)
from PyQt6.QtWidgets import QWidget

from phonology_features.gui.widgets.segment_button import (
    SegmentButton,
    SegmentState,
)
from phonology_shared.presentation import chart_style as cs
from phonology_shared.presentation.palette import C

_TOL = 2.0


def _state_tier(state: SegmentState) -> int:
    """Visual highlight tier: 2=selected/matched, 1=suggested, 0=other."""
    if state in (SegmentState.SELECTED, SegmentState.MATCHED):
        return 2
    if state == SegmentState.SUGGESTED:
        return 1
    return 0


def _classify_outer_kind(state: SegmentState) -> str:
    if state in (
        SegmentState.SELECTED,
        SegmentState.MATCHED,
        SegmentState.SUGGESTED,
    ):
        return "accent"
    if state == SegmentState.UNMATCHED:
        return "unmatched"
    return "default"


class _CapsuleBorderOverlay(QWidget):
    """Mouse-transparent overlay that strokes every capsule edge once."""

    def __init__(self, parent: VowelPairCapsule) -> None:
        super().__init__(parent)
        self.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def paintEvent(self, event: QPaintEvent | None) -> None:
        parent = self.parentWidget()
        if not isinstance(parent, VowelPairCapsule):
            return
        w = float(self.width())
        h = float(self.height())
        if w <= 0 or h <= 0:
            return
        kids = [
            btn
            for btn in parent.findChildren(SegmentButton)
            if btn.parent() is parent and btn.isVisible()
        ]
        if not kids:
            return

        r = min(float(cs.VOWEL_CAPSULE_RADIUS_PX), w / 2.0, h / 2.0)
        std_w = float(cs.BORDER_PX["std"])
        thin_w = float(cs.BORDER_PX["thin"])
        half = std_w / 2.0
        r_in = max(0.0, r - half)

        rects = [
            (
                float(k.x()),
                float(k.y()),
                float(k.x() + k.width()),
                float(k.y() + k.height()),
                k._state,
            )
            for k in kids
        ]

        # Buckets painted in z-order: divider -> default/unmatched -> accent.
        lines: dict[str, list[tuple[float, float, float, float]]] = {
            "divider": [],
            "default": [],
            "unmatched": [],
            "accent": [],
        }
        arcs: dict[str, list[tuple[float, float, int]]] = {
            "default": [],
            "unmatched": [],
            "accent": [],
        }

        def clamp_end(val: float, limit: float) -> float:
            if val <= _TOL:
                return half
            if val >= limit - _TOL:
                return limit - half
            return val

        def emit_side(idx: int, side: str) -> None:
            x0, y0, x1, y1, st_i = rects[idx]
            vertical = side in ("left", "right")
            pos = (
                x0
                if side == "left"
                else x1 if side == "right" else (y0 if side == "top" else y1)
            )
            lo, hi = (y0, y1) if vertical else (x0, x1)
            splits = {lo, hi}
            neighbors: list[tuple[int, float, float]] = []
            for j, (ox0, oy0, ox1, oy1, _st_j) in enumerate(rects):
                if j == idx:
                    continue
                if vertical:
                    target = ox1 if side == "left" else ox0
                    if (
                        abs(target - pos) <= _TOL
                        and oy0 < hi - _TOL
                        and oy1 > lo + _TOL
                    ):
                        neighbors.append((j, oy0, oy1))
                        if lo + _TOL < oy0 < hi - _TOL:
                            splits.add(oy0)
                        if lo + _TOL < oy1 < hi - _TOL:
                            splits.add(oy1)
                else:
                    target = oy1 if side == "top" else oy0
                    if (
                        abs(target - pos) <= _TOL
                        and ox0 < hi - _TOL
                        and ox1 > lo + _TOL
                    ):
                        neighbors.append((j, ox0, ox1))
                        if lo + _TOL < ox0 < hi - _TOL:
                            splits.add(ox0)
                        if lo + _TOL < ox1 < hi - _TOL:
                            splits.add(ox1)
            pts = sorted(splits)
            for s_idx in range(len(pts) - 1):
                a, b = pts[s_idx], pts[s_idx + 1]
                if b - a <= _TOL:
                    continue
                mid = (a + b) * 0.5
                nb = next(
                    (
                        j
                        for j, n0, n1 in neighbors
                        if n0 - _TOL <= mid <= n1 + _TOL
                    ),
                    -1,
                )
                if nb >= 0:
                    if idx < nb:
                        kind = (
                            "accent"
                            if _state_tier(st_i) != _state_tier(rects[nb][4])
                            else "divider"
                        )
                        ca = clamp_end(a, h if vertical else w)
                        cb = clamp_end(b, h if vertical else w)
                        if vertical:
                            lines[kind].append((pos, ca, pos, cb))
                        else:
                            lines[kind].append((ca, pos, cb, pos))
                else:
                    kind = _classify_outer_kind(st_i)
                    if vertical:
                        on_left = pos <= _TOL
                        on_right = pos >= w - _TOL
                        px = (
                            half
                            if on_left
                            else (w - half if on_right else pos)
                        )
                        ca = (
                            max(a, r)
                            if ((on_left or on_right) and a <= _TOL)
                            else a
                        )
                        cb = (
                            min(b, h - r)
                            if ((on_left or on_right) and b >= h - _TOL)
                            else b
                        )
                        if cb > ca:
                            lines[kind].append((px, ca, px, cb))
                    else:
                        on_top = pos <= _TOL
                        on_bot = pos >= h - _TOL
                        py = half if on_top else (h - half if on_bot else pos)
                        ca = (
                            max(a, r)
                            if ((on_top or on_bot) and a <= _TOL)
                            else a
                        )
                        cb = (
                            min(b, w - r)
                            if ((on_top or on_bot) and b >= w - _TOL)
                            else b
                        )
                        if cb > ca:
                            lines[kind].append((ca, py, cb, py))

        for i in range(len(rects)):
            for side in ("left", "right", "top", "bottom"):
                emit_side(i, side)

        # Rounded outer corners owned by whichever cell covers each corner.
        corners = (
            (0.0, 0.0, r, r, 90 * 16),
            (w, 0.0, w - r, r, 0),
            (0.0, h, r, h - r, 180 * 16),
            (w, h, w - r, h - r, 270 * 16),
        )
        for kx, ky, cx, cy, start_deg16 in corners:
            for x0, y0, x1, y1, st in rects:
                if (
                    x0 - _TOL <= kx <= x1 + _TOL
                    and y0 - _TOL <= ky <= y1 + _TOL
                ):
                    arcs[_classify_outer_kind(st)].append(
                        (cx, cy, start_deg16)
                    )
                    break

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        divider_color = QColor(C["border"])
        divider_color.setAlphaF(cs.VOWEL_CAPSULE_DIVIDER_ALPHA)
        pens = {
            "divider": QPen(divider_color, 1.0, Qt.PenStyle.SolidLine),
            "default": QPen(QColor(C["border"]), std_w, Qt.PenStyle.SolidLine),
            "unmatched": QPen(
                QColor(C["border"]), thin_w, Qt.PenStyle.DotLine
            ),
            "accent": QPen(QColor(C["accent"]), std_w, Qt.PenStyle.SolidLine),
        }
        for pen in pens.values():
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

        for kind in ("divider", "default", "unmatched", "accent"):
            painter.setPen(pens[kind])
            for lx0, ly0, lx1, ly1 in lines[kind]:
                painter.drawLine(QPointF(lx0, ly0), QPointF(lx1, ly1))
            if kind != "divider" and r_in > 0:
                for cx, cy, start_deg16 in arcs[kind]:
                    painter.drawArc(
                        QRectF(cx - r_in, cy - r_in, 2.0 * r_in, 2.0 * r_in),
                        start_deg16,
                        90 * 16,
                    )
        painter.end()


class VowelPairCapsule(QWidget):
    """Paints the shared rounded fill and hosts a single-pass border
    overlay on top of its in-capsule SegmentButton children."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._overlay = _CapsuleBorderOverlay(self)

    def _radius(self) -> float:
        return float(cs.VOWEL_CAPSULE_RADIUS_PX)

    def _sync_overlay(self) -> None:
        self._overlay.setGeometry(self.rect())
        self._overlay.raise_()
        self._overlay.update()

    def refresh_borders(self) -> None:
        """Repaint the border overlay after a child state change."""
        self._overlay.update()

    def resizeEvent(self, event: QResizeEvent | None) -> None:
        radius = min(self._radius(), self.width() / 2.0, self.height() / 2.0)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), radius, radius)
        self.setMask(QRegion(path.toFillPolygon().toPolygon()))
        self._sync_overlay()
        super().resizeEvent(event)

    def showEvent(self, event: QShowEvent | None) -> None:
        self._sync_overlay()
        super().showEvent(event)

    def changeEvent(self, event: QEvent | None) -> None:
        super().changeEvent(event)
        if event is not None and event.type() == QEvent.Type.PaletteChange:
            self._overlay.update()

    def paintEvent(self, event: QPaintEvent | None) -> None:
        w = float(self.width())
        h = float(self.height())
        if w <= 0 or h <= 0:
            return
        radius = min(self._radius(), w / 2.0, h / 2.0)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(C["seg_default"]))
        painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), radius, radius)
        painter.end()
