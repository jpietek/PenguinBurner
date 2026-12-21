#!/usr/bin/env python3
"""Render Auto UV from a scan replay and the setup dialog from fixed GPU facts."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_SCALE_FACTOR", "1")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6 import QtCore, QtGui, QtWidgets  # noqa: E402

from ui.design.style import focus_visible, install_theme  # noqa: E402
from ui.design.tokens import AppearanceSettings  # noqa: E402
from ui.dialogs import scan_tuning  # noqa: E402
from ui.features.profiles import runtime_profiles_source as profiles  # noqa: E402
from ui.features.tuning import auto_uv_page  # noqa: E402
from ui.features.tuning.auto_uv_view import scan_page_stylesheet  # noqa: E402
from ui.features.tuning.gpu_selection import GpuChoice  # noqa: E402
from ui.features.tuning.tuning import AutoUvNvmlInfo  # noqa: E402
from ui.shell_window import ShellWindow  # noqa: E402


def render_scan(app: QtWidgets.QApplication) -> None:
    """Replay the RTX 3080 fixture through the third Performance probe."""
    events = ROOT / "tests/fixtures/auto_uv_scan/issue109-launch3-resume-complete.jsonl"
    gpu = GpuChoice(0, "NVIDIA GeForce RTX 3080", uuid="GPU-example")
    output = ROOT / "docs/assets/auto-uv-scan.png"
    with (
        patch.object(auto_uv_page, "gpu_choices_with_fallback", return_value=([gpu], 0)),
        patch.object(profiles, "detected_gpu_choices", return_value=[gpu]),
        patch.object(profiles, "read_auto_uv_profile_summaries", return_value=[]),
        patch.object(profiles, "live_profile_status", return_value=({}, {})),
    ):
        window = ShellWindow(gpu_index=0)
        window.resize(1280, 860)
        page = window.auto_uv_page
        with patch.object(page.engine.scan_controller, "is_running", return_value=True):
            page.session.start({"gpu_index": 0, "auto_uv_mode": "adaptive"})
            for line in events.read_text().splitlines()[:44]:
                event = json.loads(line)
                page.session.handle_event(event)
                if event["event"] == "probe_start":
                    page.engine.log_lines.append(event["label"])
            page.render_all()
            window.show()
            app.processEvents()
            page.table.scrollToBottom()
            app.processEvents()
            if not window.grab().save(str(output)):
                raise RuntimeError(f"Could not save {output}")
            window.hide()
    print(output)


def main() -> None:
    app = QtWidgets.QApplication([])
    install_theme(app, AppearanceSettings(theme="dark", accent="penguinburner"))
    render_scan(app)
    page = QtWidgets.QWidget()
    page.setStyleSheet(focus_visible(scan_page_stylesheet()))
    name = "NVIDIA GeForce RTX 5080"
    info = AutoUvNvmlInfo(
        power_management_enabled=True,
        power_limit_set_supported=True,
        power_limit_w=360,
        power_limit_default_w=360,
        power_limit_min_w=300,
        power_limit_max_w=400,
        graphics_clock_mhz=210,
        memory_clock_mhz=405,
        supported_memory_clocks_mhz=(15001,),
        supported_graphics_clock_steps_mhz=tuple(range(210, 3151, 15)),
    )
    output = ROOT / "docs/assets/auto-uv-setup.png"

    def capture(dialog):
        dialog.resize(860, dialog.height())
        dialog.show()
        for button in dialog.findChildren(QtWidgets.QPushButton, "autoUvPresetButton"):
            if button.property("presetId") == "performance":
                button.click()
        app.processEvents()
        scroll = dialog.findChild(QtWidgets.QScrollArea)
        dialog.resize(dialog.width(), dialog.height() + scroll.verticalScrollBar().maximum())
        app.processEvents()
        if not dialog.grab().save(str(output)):
            raise RuntimeError(f"Could not save {output}")
        dialog.hide()
        return QtWidgets.QDialog.DialogCode.Rejected

    client = SimpleNamespace(
        capabilities=lambda: SimpleNamespace(identity=SimpleNamespace(name=name))
    )
    with (
        patch.object(
            scan_tuning,
            "gpu_choices_with_fallback",
            return_value=([SimpleNamespace(index=0, label=name)], 0),
        ),
        patch.object(scan_tuning, "DaemonGpuClient", return_value=client),
        patch.object(scan_tuning, "read_auto_uv_nvml_info", return_value=info),
        patch.object(
            scan_tuning, "auto_uv_voltage_floor_range_mv", return_value=(725, 1240)
        ),
        patch.object(scan_tuning, "memory_offset_mhz_range", return_value=(0, 4000)),
        patch.object(QtWidgets.QDialog, "exec", capture),
    ):
        scan_tuning.select_scan_tuning(
            QtCore=QtCore, QtGui=QtGui, QtWidgets=QtWidgets, parent=page, gpu_index=0
        )
    print(output)


if __name__ == "__main__":
    main()
