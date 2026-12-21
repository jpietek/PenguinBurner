#!/usr/bin/env python3
"""Capture Profiles and its dialogs with fixed examples and no writes."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_SCALE_FACTOR", "2")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ui.components.fan_curve_editor import open_fan_curve_editor_dialog  # noqa: E402
from ui.components.vf_curve_editor import open_vf_curve_editor_dialog  # noqa: E402
from ui.design.style import install_theme  # noqa: E402
from ui.design.tokens import AppearanceSettings  # noqa: E402
from ui.dialogs import afterburner_import  # noqa: E402
from ui.features.profiles.profile_model import (  # noqa: E402
    BootEntry,
    GpuTarget,
    RuntimeState,
)
from ui.features.profiles.profiles_page import ProfilesPage  # noqa: E402
from ui.features.profiles.runtime_profiles_source import (  # noqa: E402
    RuntimeProfilesSource,
)
from ui.qt import apply_dark_palette, import_qt  # noqa: E402
from ui.styles import STYLESHEET  # noqa: E402


def capture_profiles(app, path, plan, fan):
    install_theme(app, AppearanceSettings(theme="dark", accent="penguinburner"))
    gpu = GpuTarget(0, "GPU-example", "NVIDIA GeForce RTX 5080", factory_power_w=360)
    source = Mock(spec=RuntimeProfilesSource)
    source.gpus.return_value = [gpu]
    source.profiles.return_value = [
        {
            "profile_id": tier, "profile_tier": tier, "final_verified": True,
            "path": f"/profiles/auto-uv-profile-{tier}.json", "candidate_id": tier,
            "profile_created_at": f"2026-10-25T{hour}:30:00", "profile_source": "auto-uv-final",
            "gpu_identity": {"uuid": gpu.uuid, "name": gpu.name},
            "candidate_voltage_mv": mv, "lock_clock_mhz": mhz, "memory_offset_mhz": 0,
            "avg_core_clock_mhz": effective, "avg_fps": fps, "avg_power_w": power,
            "efficiency_fps_per_w": fps / power,
        }
        for tier, hour, mv, mhz, effective, fps, power in (
            ("Performance", 14, 950, 3000, 2982.14, 66.92, 293.84),
            ("Balanced", 13, 875, 2805, 2789.33, 63.18, 243.67),
            ("Efficiency", 12, 850, 2670, 2650.77, 60.81, 212.93),
        )
    ]
    source.tier_assignments.return_value = {}
    source.tier_disabled.return_value = set()
    source.boot_entry.return_value = BootEntry("Performance", silent_fan=True)
    source.runtime.return_value = RuntimeState("Performance", gpu.uuid, running_silent_fan=True)
    source.silent_fan_preference.return_value = True
    source.fan_runtime_ready.return_value = True
    source.curve_plan.return_value = plan
    source.fan_curve.return_value = fan
    page = ProfilesPage(source)
    page.resize(1280, 610)
    page.show()
    app.processEvents()
    if not page.grab().save(str(path)):
        raise RuntimeError(f"Could not save {path}")
    print(path)
    page.close()


def main() -> None:
    QtCore, QtGui, QtWidgets, pg = import_qt()
    app = QtWidgets.QApplication([])
    app.setFont(QtGui.QFont("Noto Sans", 10))
    apply_dark_palette(app, QtGui)
    app.setStyleSheet(STYLESHEET)
    output = ROOT / "docs/assets"
    output.mkdir(parents=True, exist_ok=True)
    names = {
        "Edit VF Curve": "vf-curve-editor.png",
        "Edit Fan Curve": "fan-curve-editor.png",
        "Import Afterburner": "afterburner-import.png",
    }

    def capture(dialog):
        if dialog.windowTitle() == "Import Afterburner":
            dialog.resize(1600, 600)
            dialog.findChild(QtWidgets.QSplitter).setSizes([850, 730])
        dialog.show()
        app.processEvents()
        path = output / names[dialog.windowTitle()]
        if not dialog.grab().save(str(path)):
            raise RuntimeError(f"Could not save {path}")
        print(path)
        dialog.hide()
        dialog.deleteLater()
        return QtWidgets.QDialog.DialogCode.Rejected

    base: list[tuple[float, float]] = [
        (v, min(3100, 2000 + (v - 800) * 4.4)) for v in range(800, 1101, 25)
    ]
    plan = [
        {"index": i, "voltage_mv": v, "base_mhz": clock,
         "target_mhz": min(3000, clock + 340)}
        for i, (v, clock) in enumerate(base)
    ]
    fan: list[tuple[float, float]] = [
        (35, 0), (45, 25), (55, 35), (65, 50), (75, 70), (85, 100)
    ]
    entries = [{
        "device_profile_name": "NVIDIA GeForce RTX 5080.cfg",
        "section": "Profile1", "target": "950 mV / 3000 MHz",
        "status": "Ready to import", "importable": True,
        "target_voltage_mv": 950, "target_clock_mhz": 3000,
        "curve_points": [(p["voltage_mv"], p["target_mhz"]) for p in plan],
    }]
    with patch.object(QtWidgets.QDialog, "exec", capture):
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
                         return_value="/path/to/MSI Afterburner"),
            patch.object(afterburner_import, "afterburner_profile_entries",
                         return_value=entries),
        ):
            afterburner_import.select_afterburner_import(
                QtCore=QtCore, QtGui=QtGui, QtWidgets=QtWidgets, pg=pg, parent=None,
            )
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
    paths = QtCore.QStandardPaths
    QtGui.QIcon.setThemeSearchPaths(
        paths.locateAll(paths.GenericDataLocation, "icons", paths.LocateDirectory)
    )
    QtGui.QIcon.setThemeName("breeze")
    capture_profiles(app, output / "profiles-management.png", plan, fan)


if __name__ == "__main__":
    main()
