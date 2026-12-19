#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Phonology Segment & Feature Engine. Desktop app for browsing
inventories, inspecting features, computing natural classes, and
finding minimal distinguishing feature sets.

Usage:
    python -m phonology_features [inventory.json]
    python -m phonology_features -platform xcb
    python -m phonology_features -platform wayland

After ``pip install`` the ``phonology-features`` console script is
also installed with the same arguments.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading

from PyQt6.QtCore import QCommandLineParser
from PyQt6.QtWidgets import (
    QApplication,
    QProxyStyle,
    QStyle,
    QStyleHintReturn,
    QStyleOption,
    QWidget,
)

_FALLBACK_GUARD_ENV = "FEATURES_QT_PLATFORM_FALLBACK"

# Push tooltip hints back so they feel less eager on hover. Qt's
# tooltip wake-up delay is the only place this can live: the web build
# uses native ``title=`` tooltips whose timing the browser owns and
# exposes no knob for, so there is deliberately no shared constant to
# mirror here.
_TOOLTIP_EXTRA_DELAY_MS = 750


class _HoverDelayStyle(QProxyStyle):
    """Fusion, but with a longer tooltip wake-up delay.

    Overrides only ``SH_ToolTip_WakeUpDelay`` and delegates every other
    style hint, metric, and paint call to the wrapped base style, so
    the app looks identical and only the hover timing changes.
    """

    def styleHint(
        self,
        hint: QStyle.StyleHint,
        option: QStyleOption | None = None,
        widget: QWidget | None = None,
        returnData: QStyleHintReturn | None = None,
    ) -> int:
        if hint == QStyle.StyleHint.SH_ToolTip_WakeUpDelay:
            base = super().styleHint(hint, option, widget, returnData)
            return base + _TOOLTIP_EXTRA_DELAY_MS
        return super().styleHint(hint, option, widget, returnData)


def _argv_requests_qt_platform(argv: list[str]) -> bool:
    """Return True if the user already supplied a Qt platform argument."""
    for arg in argv:
        if arg == "-platform":
            return True
        if arg.startswith("-platform="):
            return True
    return False


def _auto_qt_platform() -> str | None:
    """Pick a Qt platform plugin for Linux, or None to let Qt decide."""
    is_linux = sys.platform.startswith("linux")
    if not is_linux:
        return None
    wayland_display = os.environ.get("WAYLAND_DISPLAY")
    if wayland_display:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "")
        if os.path.isabs(wayland_display):
            socket_path = wayland_display
        else:
            socket_path = os.path.join(runtime_dir, wayland_display)
        wayland_socket_exists = os.path.exists(socket_path)
        if wayland_socket_exists:
            return "wayland"
    x11_display = os.environ.get("DISPLAY")
    if x11_display:
        return "xcb"
    return None


def _is_wayland_disconnect_message(message: str | None) -> bool:
    """True if a line of Qt output reports a fatal Wayland connection drop.

    Some compositors (XWayland bridges, nested sessions, flaky VNC) accept
    the initial wl_display connection but tear it down once the client
    starts painting. The Qt wayland plugin logs this message and then
    terminates the process directly, so ``app.exec()`` never returns. We
    can only catch the death from a supervisor parent.
    """
    if message is None:
        return False
    return "wayland connection broke" in message.lower()


def _spawn_gui_child(platform: str) -> tuple[int, bool]:
    """Run the GUI as a child process pinned to ``platform``. Returns
    (exit_code, wayland_disconnect_seen). The child's stderr is streamed
    to ours in real time.
    """
    child_env = dict(os.environ)
    child_env[_FALLBACK_GUARD_ENV] = "1"
    child_env["QT_QPA_PLATFORM"] = platform
    proc = subprocess.Popen(
        [sys.executable, *sys.argv],
        env=child_env,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    disconnect_seen = [False]

    def pump_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            sys.stderr.write(line)
            sys.stderr.flush()
            if _is_wayland_disconnect_message(line):
                disconnect_seen[0] = True

    pump = threading.Thread(target=pump_stderr, daemon=True)
    pump.start()
    exit_code = proc.wait()
    pump.join(timeout=1.0)
    return exit_code, disconnect_seen[0]


def _run_gui(argv: list[str]) -> int:
    """Run the Qt GUI in this process. Doesn't return on Wayland disconnect."""
    # Install logging FIRST so anything that fails during startup is
    # captured. Default to INFO on console; PHONOLOGY_LOG_LEVEL /
    # PHONOLOGY_LOG_FILE env vars let users opt into debug without
    # a rebuild when filing a bug.
    from phonology_features._logging import configure

    configure()
    app = QApplication(argv)
    app.setApplicationName("Phonology Segment & Feature Engine")
    app.setOrganizationName("Phonology Research Tools")
    # Wayland uses this to map the process to a .desktop file; without
    # it, WSLg / GNOME / KDE show a generic fallback icon.
    app.setDesktopFileName("phonology-features")
    from PyQt6.QtGui import QColor, QIcon, QPixmap

    icon_pix = QPixmap(64, 64)
    icon_pix.fill(QColor("#2563EB"))
    app.setWindowIcon(QIcon(icon_pix))
    app.setStyle(_HoverDelayStyle("Fusion"))
    # Seed Qt's default palette + app-wide background BEFORE any window
    # is constructed. Without this, the compositor's initial surface
    # is filled by Qt against its default light palette; in dark mode
    # the user sees a brief light flash inside any region our QSS
    # hasn't painted yet (typical on Wayland/WSLg). Reading the saved
    # theme here keeps this in sync with whatever MainWindow will pick.
    from PyQt6.QtCore import QSettings

    from phonology_features.gui.controllers.theme import detect_system_theme
    from phonology_shared.presentation.constants import (
        SETTINGS_APP,
        SETTINGS_ORG,
    )
    from phonology_shared.presentation.palette import ALLOWED_THEMES, set_theme

    _settings = QSettings(SETTINGS_ORG, SETTINGS_APP)
    # safe_read_setting defends against stale-pickled-enum SystemError
    # AND wrong-type values; without it a corrupt theme value would
    # crash startup before MainWindow's own settings reads ever ran,
    # leaving the user with no in-app way to recover.
    from phonology_features._settings import SettingsKey, safe_read_setting

    _fallback_theme = detect_system_theme()
    _seed_theme = safe_read_setting(
        _settings, SettingsKey.THEME, _fallback_theme, expected_type=str
    )
    if _seed_theme not in ALLOWED_THEMES:
        _seed_theme = _fallback_theme
    set_theme(_seed_theme)
    from phonology_features.gui.style_utils import (
        app_qss,
        apply_app_palette,
        apply_tooltip_palette,
    )

    app.setStyleSheet(app_qss())
    # Apply the full palette (Window, Base, Text, Button, Highlight,
    # ...) before any window construction so system dialogs that
    # spawn during startup (validation errors on auto-load, etc.)
    # render with the right colors instead of black-on-dark.
    apply_app_palette()
    apply_tooltip_palette()
    parser = QCommandLineParser()
    parser.setApplicationDescription("Phonology Segment & Feature Engine")
    parser.addHelpOption()
    parser.addPositionalArgument(
        "inventory",
        "Path to a JSON inventory file to load on startup.",
        "[inventory]",
    )
    parser.process(app)
    positional = parser.positionalArguments()
    startup_path = positional[0] if positional else None
    # Lazy import: skip loading the GUI tree when --help exits early.
    from phonology_features.gui.main_window import MainWindow

    window = MainWindow(startup_path=startup_path)
    # Force-realize the native handle so Qt commits the final geometry
    # in one xdg_toplevel.configure round on Wayland, not two (default
    # size -> our size). Cuts the brief flash where the compositor maps
    # at minimum size before our resize takes effect.
    window.winId()
    window.show()
    app.processEvents()
    return app.exec()


def main() -> int:
    argv = sys.argv[:]
    # Supervised child: just run, no recursive supervision.
    if os.environ.get(_FALLBACK_GUARD_ENV):
        return _run_gui(argv)
    user_set_platform = bool(
        os.environ.get("QT_QPA_PLATFORM")
    ) or _argv_requests_qt_platform(argv)
    if user_set_platform:
        return _run_gui(argv)
    auto_platform = _auto_qt_platform()
    have_x11_fallback = bool(os.environ.get("DISPLAY"))
    needs_supervision = auto_platform == "wayland" and have_x11_fallback
    if not needs_supervision:
        if auto_platform is not None:
            argv[1:1] = ["-platform", auto_platform]
        return _run_gui(argv)
    # Try Wayland under supervision; silently relaunch on xcb if the
    # compositor drops the connection.
    rc, disconnect_seen = _spawn_gui_child("wayland")
    if disconnect_seen:
        rc, _ = _spawn_gui_child("xcb")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
