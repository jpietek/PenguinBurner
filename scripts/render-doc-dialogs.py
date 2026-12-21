#!/usr/bin/env python3
"""Capture Profiles and its dialogs with fixed examples and no writes."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_SCALE_FACTOR", "2")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtTest import QTest  # noqa: E402

from scripts.capture_plot import scale_plot_pens  # noqa: E402
from ui.components.fan_curve_editor import open_fan_curve_editor_dialog  # noqa: E402
from ui.components.vf_curve_editor import open_vf_curve_editor_dialog  # noqa: E402
from ui.design.style import install_theme  # noqa: E402
from ui.design.tokens import AppearanceSettings  # noqa: E402
from ui.dialogs import afterburner_import  # noqa: E402
from ui.features.profiles import profiles_shell  # noqa: E402
from ui.features.profiles.profile_model import (  # noqa: E402
    BootEntry,
    GpuTarget,
    RuntimeState,
)
from ui.features.profiles.runtime_profiles_source import (  # noqa: E402
    RuntimeProfilesSource,
)
from ui.qt import import_qt  # noqa: E402
from ui.shell_window import PROFILES_TAB, ShellWindow  # noqa: E402


def capture_profiles(app, path, fan, stock, verified):
    gpu = GpuTarget(0, "GPU-example", "NVIDIA GeForce RTX 5080", factory_power_w=360)
    source = Mock(spec=RuntimeProfilesSource)
    source.gpus.return_value = [gpu]
    source.profiles.return_value = [
        {
            "profile_id": tier, "profile_tier": tier, "final_verified": True,
            "path": f"/profiles/auto-uv-profile-{tier}.json", "candidate_id": tier,
            "profile_created_at": f"2026-10-25T{hour}:30:00", "profile_source": "auto-uv-final",
            "gpu_identity": {"uuid": gpu.uuid, "name": gpu.name},
            "candidate_voltage_mv": row["voltage_mv"], "lock_clock_mhz": row["clock_mhz"],
            "memory_offset_mhz": 0, "avg_core_clock_mhz": row["avg_core_clock_mhz"],
            "avg_fps": row["fps"], "avg_power_w": row["power_w"],
            "efficiency_fps_per_w": row["fps"] / row["power_w"],
        }
        for tier, hour, row in zip(
            ("Performance", "Balanced", "Efficiency"), (14, 13, 12), reversed(verified), strict=True
        )
    ]
    source.tier_assignments.return_value = {}
    source.tier_disabled.return_value = set()
    source.boot_entry.return_value = BootEntry("Performance", silent_fan=True)
    source.runtime.return_value = RuntimeState("Performance", gpu.uuid, running_silent_fan=True)
    source.silent_fan_preference.return_value = True
    source.fan_runtime_ready.return_value = True
    source.curve_plan.return_value = [
        {"index": i, "voltage_mv": v, "base_mhz": base, "target_mhz": target}
        for i, (v, base, target) in enumerate(
            zip(stock["mv"], stock["mhz"], verified[-1]["mhz"], strict=True)
        )
    ]
    source.fan_curve.return_value = fan
    source.lact_directories.return_value = ["/home/user/Documents/LACT"]
    with patch.object(profiles_shell, "RuntimeProfilesSource", return_value=source):
        window = ShellWindow()
    window.resize(1320, 932)
    window.tabs.setCurrentIndex(PROFILES_TAB)
    window.show()
    app.processEvents()
    if not window.grab().save(str(path)):
        raise RuntimeError(f"Could not save {path}")
    print(path)
    window.profiles_tab.page.export_lact("Performance")
    source.export_lact.assert_not_called()
    window.hide()


def main() -> None:
    QtCore, QtGui, QtWidgets, pg = import_qt()
    app = QtWidgets.QApplication([])
    install_theme(app, AppearanceSettings(theme="dark", accent="penguinburner"))
    paths = QtCore.QStandardPaths
    QtGui.QIcon.setThemeSearchPaths(
        paths.locateAll(paths.GenericDataLocation, "icons", paths.LocateDirectory)
    )
    QtGui.QIcon.setThemeName("breeze-dark")
    output = ROOT / "docs/assets"
    output.mkdir(parents=True, exist_ok=True)
    names = {
        "Edit VF Curve": "vf-curve-editor.png",
        "Edit Fan Curve": "fan-curve-editor.png",
        "Import Afterburner": "afterburner-import.png",
        "Export LACT": "export-lact.png",
    }

    def capture(dialog):
        if dialog.windowTitle() == "Import Afterburner":
            dialog.resize(1080, 340)
            table = dialog.findChild(QtWidgets.QTableWidget)
            table.horizontalHeader().setStretchLastSection(False)
            for column, width in enumerate((220, 154, 148, 120)):
                table.setColumnWidth(column, width)
            table.horizontalHeader().setStretchLastSection(True)
            dialog.findChild(QtWidgets.QSplitter).setSizes([650, 400])
            dialog.setFocus()
        dialog.show()
        shortcuts = dialog.findChild(QtWidgets.QToolButton, "curveEditorShortcutToggle")
        if shortcuts:
            shortcuts.click()
            app.processEvents()
            # Move the draft away from the original so both curves are visible.
            for _ in range(5):
                QTest.keyClick(dialog, QtCore.Qt.Key.Key_Down)
        app.processEvents()
        path = output / names[dialog.windowTitle()]
        if not dialog.grab().save(str(path)):
            raise RuntimeError(f"Could not save {path}")
        print(path)
        dialog.hide()
        dialog.deleteLater()
        return QtWidgets.QDialog.DialogCode.Rejected

    base: list[tuple[float, float]] = [
        (v, min(3100, 2000 + (v - 800) * 4.4)) for v in range(775, 1101, 25)
    ]
    plan = [
        {"index": i, "voltage_mv": v, "base_mhz": clock,
         "target_mhz": min(3000, clock + 340)}
        for i, (v, clock) in enumerate(base)
    ]
    fan: list[tuple[float, float]] = [
        (35, 0), (45, 25), (55, 35), (65, 50), (75, 70), (85, 100)
    ]
    stock, *events = map(json.loads, (output / "auto-uv-demo.jsonl").read_text().splitlines())
    verified = [row for row in events if row.get("stage") == "final-verify"]
    entries = [
        {
            "device_profile_name": "NVIDIA GeForce RTX 5080.cfg",
            "section": f"Profile{i}",
            "target": f"{row['voltage_mv']} mV / {row['clock_mhz']} MHz",
            "status": "Ready to import", "importable": True,
            "target_voltage_mv": row["voltage_mv"], "target_clock_mhz": row["clock_mhz"],
            "curve_points": list(zip(stock["mv"], row["mhz"], strict=True)),
        }
        for i, row in enumerate(reversed(verified), 1)
    ]
    with scale_plot_pens(app), patch.object(QtWidgets.QDialog, "exec", capture):
        open_vf_curve_editor_dialog(
            QtCore=QtCore, QtGui=QtGui, QtWidgets=QtWidgets, pg=pg, parent=None,
            plan=plan, base_points=base, anchor=(950, 3000),
            save_callback=lambda _edit: None,
        )
        open_fan_curve_editor_dialog(
            QtCore=QtCore, QtGui=QtGui, QtWidgets=QtWidgets, pg=pg, parent=None,
            curve_points=fan,
            measured_points=[(40, 0), (50, 30), (60, 40), (70, 60), (80, 85)],
            target_point=(65, 50), save_callback=lambda _edit: None,
        )
        with (
            patch.object(afterburner_import, "configured_afterburner_root",
                         return_value="/mnt/windows/Program Files (x86)/MSI Afterburner"),
            patch.object(afterburner_import, "afterburner_profile_entries",
                         return_value=entries),
        ):
            afterburner_import.select_afterburner_import(
                QtCore=QtCore, QtGui=QtGui, QtWidgets=QtWidgets, pg=pg, parent=None,
            )
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    with patch.object(QtWidgets.QDialog, "exec", capture):
        capture_profiles(app, output / "profiles-management.png", fan, stock, verified)


if __name__ == "__main__":
    main()
