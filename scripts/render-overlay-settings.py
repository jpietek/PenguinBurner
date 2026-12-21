#!/usr/bin/env python3
"""Render the app’s Overlay settings using its built-in illustrative preview."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_SCALE_FACTOR", "2")
os.environ.setdefault("QT_SCALE_FACTOR_ROUNDING_POLICY", "PassThrough")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6 import QtWidgets  # noqa: E402

from overlay.config import (  # noqa: E402
    OverlayConfig,
    save_overlay_config,
)
from overlay.metrics import (  # noqa: E402
    OVERLAY_ITEM_IDS,
    OVERLAY_ITEM_SECTIONS,
)
from overlay.state import OVERLAY_STATE_ENV  # noqa: E402
from scripts.capture_game import capture_window, select_game  # noqa: E402
from ui.design.style import install_theme  # noqa: E402
from ui.design.tokens import AppearanceSettings  # noqa: E402
from ui.features.overlay import overlay_page  # noqa: E402
from ui.shell_window import OVERLAY_PAGE, ShellWindow  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--select", help="Preview the HUD over this Steam game's cached artwork.")
    parser.add_argument("--output", type=Path, default=ROOT / "docs/assets/overlay.png")
    parser.add_argument("--width", type=int, default=1745, help="Logical width in pixels.")
    parser.add_argument("--height", type=int, default=1232, help="Logical height in pixels.")
    parser.add_argument(
        "--edit-section", default="none",
        choices=["none", *(title for title, _items in OVERLAY_ITEM_SECTIONS)],
        help="Show a section's inline choices, or none for summaries only.",
    )
    args = parser.parse_args()
    if args.width <= 0 or args.height <= 0:
        parser.error("Width and height must be positive.")

    selected = {
        "base_fps", "fg_fps", "latency_ms", "nr_gpu_ms", "fps_1pct_low",
        "power_w", "temperature_c", "hotspot_temperature_c", "gpu_util_pct", "uv_offset_mv",
        "profile", "cpu_util_pct", "cpu_temp_c", "gpu_name", "resolution",
    }
    config = OverlayConfig(
        enabled=True,
        enabled_item_ids=tuple(item for item in OVERLAY_ITEM_IDS if item in selected),
        scale=1.0, font="sans", opacity=0.85,
    )
    app = QtWidgets.QApplication([])
    install_theme(app, AppearanceSettings(theme="dark", accent="penguinburner"))

    with TemporaryDirectory(prefix="penguinburner-overlay-render-") as temporary:
        config_path = Path(temporary) / "overlay.toml"
        save_overlay_config(config, config_path)
        os.environ[OVERLAY_STATE_ENV] = str(Path(temporary) / "overlay-state.txt")
        panel = overlay_page.OverlayPanel(config_path=config_path)
        with patch.object(overlay_page, "OverlayPanel", return_value=panel):
            window = capture_window(temporary) if args.select else ShellWindow()
        window.resize(args.width, args.height)
        if args.select:
            game = select_game(app, window, args.select)
            if panel.game_name != game.name or panel.preview.artwork.isNull():
                raise SystemExit(f"No Steam preview artwork for {game.name}.")
        window.tabs.setCurrentIndex(OVERLAY_PAGE)
        if args.edit_section != "none":
            panel.section_edit_buttons[args.edit_section].click()
        window.show()
        app.processEvents()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        capture = window.grab()
        if not capture.save(str(args.output)):
            raise SystemExit(f"Could not save {args.output}")
        print(f"Captured {len(panel.item_checkboxes)} metrics at {capture.width()}×{capture.height()} to {args.output}")
        window.hide()


if __name__ == "__main__":
    main()
