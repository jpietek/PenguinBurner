#!/usr/bin/env python3
"""Capture Game Library and saved Perf Profiles from the real Qt window."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_SCALE_FACTOR", "1")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6 import QtCore, QtWidgets  # noqa: E402

from scripts.capture_game import capture_window, select_game  # noqa: E402
from ui.components.game_library_panel import game_key, library_status_text  # noqa: E402
from ui.design.style import install_theme  # noqa: E402
from ui.design.tokens import AppearanceSettings  # noqa: E402


def main(temporary: str) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--select", default="", help="Select a game by name.")
    parser.add_argument("--height", type=int, default=840, help="Logical height in pixels.")
    parser.add_argument(
        "--view", choices=("library", "recorded", "peek", "profile", "frames"), default="library"
    )
    parser.add_argument("--output", type=Path, default=ROOT / "docs/assets/game-library.png")
    args = parser.parse_args()
    if args.height <= 0:
        parser.error("Height must be positive.")
    app = QtWidgets.QApplication([])
    install_theme(app, AppearanceSettings(theme="dark", accent="penguinburner"))
    window = capture_window(temporary)
    window.resize(1320, args.height)
    selected = select_game(app, window, args.select)
    tab = window.library_tab
    panel = tab.library.panel
    key = game_key(selected)
    capture = window
    if args.view != "library":
        recording = tab.perf_source.record(key)
        if not recording or recording.live or not recording.summary:
            raise SystemExit(f"No archived session for {selected.name}.")
        if args.view == "recorded":
            panel.filters_button.click()
            panel.record_filter.setCurrentIndex(panel.record_filter.findData("on"))
            tab.library.select_game(key)
        elif args.view == "peek":
            panel.perf_button.show_peek()
            capture = panel.perf_button.peek
        else:
            panel.perf_button.click()
            if tab.currentWidget() != tab.perf_page:
                raise SystemExit("Perf Profile did not open.")
            if args.view == "frames":
                tab.perf_page.figure.live_switch.click()
                tab.perf_page.figure.set_window(60)
    window.setFocus()
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    app.processEvents()
    if args.view in ("profile", "frames"):
        scroll = tab.perf_page.scroll_area
        window.resize(window.width(), window.height() + scroll.verticalScrollBar().maximum())
        app.processEvents()
    # Omit the launcher's signed-in account from public captures.
    panel.status_label.setText(library_status_text(panel._games))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if not capture.grab().save(str(args.output)):
        raise SystemExit(f"Could not save {args.output}")
    print(f"Captured {selected.launcher}: {selected.name} to {args.output}")
    window.hide()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="penguinburner-library-render-") as directory:
        main(directory)
