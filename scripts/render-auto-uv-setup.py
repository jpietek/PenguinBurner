#!/usr/bin/env python3
"""Render Auto UV from a scan replay and the setup dialog from fixed GPU facts."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_SCALE_FACTOR", "2")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6 import QtCore, QtGui, QtWidgets  # noqa: E402

from scripts.capture_plot import scale_plot_pens  # noqa: E402
from ui.assets import asset_image_path  # noqa: E402
from ui.design.style import focus_visible, install_theme  # noqa: E402
from ui.design.tokens import AppearanceSettings  # noqa: E402
from ui.dialogs import scan_tuning  # noqa: E402
from ui.features.profiles import runtime_profiles_source as profiles  # noqa: E402
from ui.features.tuning import auto_uv_page  # noqa: E402
from ui.features.tuning.auto_uv_view import scan_page_stylesheet  # noqa: E402
from ui.features.tuning.gpu_selection import GpuChoice  # noqa: E402
from ui.features.tuning.tuning import AutoUvNvmlInfo  # noqa: E402
from ui.shell_window import ShellWindow  # noqa: E402

ASSETS = ROOT / "docs/assets"


def replay_events():
    """Expand the public voltage bins and probe summaries into scan events."""
    stock, *events = map(json.loads, (ASSETS / "auto-uv-demo.jsonl").read_text().splitlines())

    def curve(clocks):
        return [
            {"voltage_mv": v, "clock_mhz": f}
            for v, f in zip(stock["mv"], clocks, strict=True)
        ]

    yield {"event": "base_curve", "points": curve(stock["mhz"])}
    tier = {}
    for row in events:
        if row["event"] == "tier_started":
            tier = row
        elif row["event"] == "probe_result":
            keys = ("stage", "label", "voltage_mv", "clock_mhz", "target_duration_s")
            probe = {k: row[k] for k in keys}
            if "mhz" in row:
                points = curve(row.pop("mhz"))
                if row["stage"] == "final-verify":
                    yield dict(
                        tier, event="tier_confirmed", points=points,
                        voltage_mv=row["voltage_mv"], target_mhz=row["clock_mhz"],
                    )
                yield dict(probe, event="candidate_curve", points=points)
            yield dict(probe, event="probe_start", elapsed_s=0)
            for sample in row.pop("samples"):
                yield dict(probe, event="load_telemetry", **sample)
            row["measured_clock_mhz"] = row["avg_core_clock_mhz"]
            row["measured_voltage_mv"] = row["avg_voltage_mv"]
            row["efficiency_fps_per_w"] = row["fps"] / row["power_w"]
        yield row


def encode_tour(directory, frames):
    scan_frames = len(frames)
    size = QtGui.QImageReader(str(directory / "0.png")).size()
    for view in ("profiles-management", "game-library-steam", "perf-efficiency", "overlay"):
        source = ASSETS / f"{view}.png"
        if QtGui.QImageReader(str(source)).size() != size:
            raise RuntimeError(f"Expected {source} at {size.width()} × {size.height()}")
        (directory / source.name).symlink_to(source)
        frames.append((view, 3.6))
    timeline = directory / "frames.txt"
    timeline.write_text("".join(
        f"file {name}.png\nduration {delay}\n" for name, delay in frames
    ))
    output = ASSETS / "auto-uv-full-scan-demo.gif"
    # One palette keeps the scan stable. Give each subsequent page its own palette.
    filters = (
        "split=3[video][scan][pages];"
        f"[scan]trim=end_frame={scan_frames},palettegen[shared];"
        f"[pages]trim=start_frame={scan_frames},palettegen=stats_mode=single[local];"
        "[shared][local]interleave[palettes];"
        "[video][palettes]paletteuse=new=1:dither=none"
    )
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "concat", "-i", str(timeline),
        "-filter_complex", filters,
        "-fps_mode", "vfr", "-loop", "0",
        "-final_delay", str(round(frames[-1][1] * 100)), str(output),
    ], check=True)
    print(output)


def render_scan(app: QtWidgets.QApplication, gif: bool) -> None:
    """Drive the production window without starting the scanner or applying its result."""
    gpu = GpuChoice(0, "NVIDIA GeForce RTX 5080", uuid="GPU-example")
    output = ASSETS / "auto-uv-scan.png"
    with (
        TemporaryDirectory() as temporary,
        scale_plot_pens(app),
        patch.object(auto_uv_page, "gpu_choices_with_fallback", return_value=([gpu], 0)),
        patch.object(profiles, "detected_gpu_choices", return_value=[gpu]),
        patch.object(profiles, "read_auto_uv_profile_summaries", return_value=[]),
        patch.object(profiles, "live_profile_status", return_value=({}, {})),
    ):
        window = ShellWindow(gpu_index=0)
        window.resize(1320, 932)
        page = window.auto_uv_page
        frames = []
        directory = Path(temporary)
        with patch.object(page.engine.scan_controller, "is_running", return_value=True) as running:
            page.session.start({"gpu_index": 0, "auto_uv_mode": "adaptive"})
            window.show()
            for event in replay_events():
                kind = event["event"]
                page.apply_update(page.session.handle_event(event))
                if kind == "final_result":
                    running.return_value = False
                    page.session.finish(0, False)
                    page.plot.clear_load_markers()
                elif kind == "probe_start":
                    page.append_log(str(event["label"]))
                if kind not in ("load_telemetry", "final_result"):
                    continue
                final = event.get("stage") == "final-verify"
                poster = final and page.session.active_tier == "performance" and event.get("workload") == "cuda"
                if not gif and not poster:
                    continue
                page.refresh_view()
                QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
                app.processEvents()
                # Fit six complete rows, including when the status bar returns at the end.
                extra = 6 * page.table.rowHeight(0) - page.table.viewport().height()
                if extra:
                    plot, runs = page.splitter.sizes()
                    page.splitter.setSizes([plot - extra, runs + extra])
                page.table.scrollToBottom()
                log = page.log_view.verticalScrollBar()
                log.setValue(log.maximum())
                app.processEvents()
                frame = window.grab()
                if poster and not frame.save(str(output)):
                    raise RuntimeError(f"Could not save {output}")
                if gif:
                    index = len(frames)
                    if not frame.save(str(directory / f"{index}.png")):
                        raise RuntimeError(f"Could not save frame {index}")
                    delay = 2.4 if kind == "final_result" else 0.32 if final else 0.2
                    frames.append((index, delay))
            window.hide()
        if gif:
            encode_tour(directory, frames)
    print(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gif", action="store_true", help="Also generate the README tour with ffmpeg.")
    args = parser.parse_args()
    app = QtWidgets.QApplication([])
    install_theme(app, AppearanceSettings(theme="dark", accent="penguinburner"))
    render_scan(app, args.gif)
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
    output = ASSETS / "auto-uv-setup.png"

    make_icon = scan_tuning._bias_icon

    def capture_icon(*, filename, **options):
        # Ask Qt for the original artwork at the capture's device pixel ratio.
        label = make_icon(filename=filename, **options)
        path = asset_image_path(filename)
        if path:
            label.setPixmap(QtGui.QIcon(str(path)).pixmap(label.pixmap().size()))
        return label

    def capture(dialog):
        dialog.resize(800, dialog.height())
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
        patch.object(scan_tuning, "_bias_icon", capture_icon),
        patch.object(QtWidgets.QDialog, "exec", capture),
    ):
        scan_tuning.select_scan_tuning(
            QtCore=QtCore, QtGui=QtGui, QtWidgets=QtWidgets, parent=page, gpu_index=0
        )
    print(output)


if __name__ == "__main__":
    main()
