"""Configure the PCI-bound Radeon scan and show its plan, progress and result."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from auto_uv.amd_region_scan import calibration_clock_range, calibration_plan
from auto_uv.amd_sweep import (
    FINAL_SECONDS,
    MARGIN_MV,
    RUNG_SECONDS,
    SCAN_FLOOR_MV,
    STEP_OPTIONS_MV,
    clock_headroom,
    clock_rungs,
    core_clock_key,
    default_step_mv,
    describe_offsets,
    preview_offsets,
    uses_full_voltage_ladder,
    voltage_ladder_summary,
)
from common.penguin_burner_paths import default_user_config_dir
from runtime.daemon_client import amd_status

FINAL_CHECKS = "OpenCL and Quake II RTX"


@dataclass
class CardScan:
    card: dict
    floor: int
    step: int
    profile: str = "efficiency"
    boost: int | None = None
    curve_clock_enabled: bool = False
    curve_boost: int | None = None
    vram_enabled: bool = False
    vram_boost: int | None = None
    fine_tune: bool = True
    reset_history: bool = False
    notes: str = ""
    run_plan: str = ""
    output: str = ""
    outcome: str = ""
    html_report: Path | None = None

    @property
    def core_bound(self) -> int:
        return (self.boost or 0) if self.profile == "performance" else 0

    @property
    def calibration(self) -> bool:
        return self.profile in ("five-zone", "six-zone")

    @property
    def chained(self) -> bool:
        """Efficiency and Performance continue with five-point calibration on an RX 6600 XT."""
        return (
            not self.calibration
            and len(self.card.get("calibration_references_mv") or ()) == 5
            and bool(self.card.get("can_test_references"))
        )

    @property
    def vram_bound(self) -> int:
        return (
            (self.vram_boost or 0)
            if self.vram_enabled and self.profile == "performance"
            else 0
        )


def _identity(card: dict):
    return card.get("pci_bus_id"), card.get("board_id")


def _verified_result(result: dict, *, vram_requested: bool) -> str:
    summary = _scan_result(result, vram_requested=vram_requested)
    comparison = voltage_ladder_summary(result)
    if comparison:
        summary += f"\n{comparison}"
    summary += _calibration_summary(result.get("calibration"))
    if result.get("html_report"):
        summary += f"\nHTML report in debug-logs/{result['html_report']}."
    return summary


def _calibration_summary(stage: object) -> str:
    """One line for the five-point stage of a chained RX 6600 XT run."""
    if not isinstance(stage, dict):
        return ""
    problem = stage.get("error") or stage.get("skipped")
    if problem:
        return f"\nFive-point calibration: {problem}"
    row = (stage.get("measured_profiles") or {}).get("efficiency") or {}
    refs = row.get("references_mv") or ()
    coverage = ""
    responses = stage.get("reference_dose_response") or []
    if len(responses) == 5:
        count = sum(
            any(probe.get("matched_vddgfx_change_mv") is not None for probe in response.get("probes", ()))
            for response in responses
        )
        coverage = f" Measured voltage at comparable clocks for {count} of 5 references."
    if row.get("stock_fallback") or not refs:
        return "\nFive-point calibration found no measured gain over the global offset." + coverage
    return (
        "\nFive-point calibration on top: Efficiency references "
        + ", ".join(f"{mv:g}" for mv in refs)
        + " mV (temporary; restored after the scan)."
        + coverage
    )


def _scan_result(result: dict, *, vram_requested: bool) -> str:
    offset = result.get("verified_offset_mv")
    mode = result.get("verification")
    profile = result.get("profile")
    if profile in ("five-zone", "six-zone") and mode == "both":
        outcomes = []
        for key in ("efficiency", "performance"):
            row = (result.get("measured_profiles") or {}).get(key, {})
            if not all(isinstance(row.get(k), (int, float)) for k in ("avg_fps", "avg_power_w")):
                return "Scan finished without both confirmed profiles."
            six = profile == "six-zone"
            refs = row.get("offsets_mv" if six else "references_mv") or ()
            if len(refs) != (6 if six else 5) or any(not isinstance(mv, (int, float)) for mv in refs):
                return "Scan finished without a confirmed curve."
            clock = row.get("core_mhz" if six else "sclk_max_mhz")
            setting = ""
            if type(clock) is int:
                if result.get("curve_core_key") == "sclk_offset_mhz":
                    setting = f" · core offset {clock:+d} MHz"
                else:
                    setting = f" · core ceiling {clock} MHz"
            outcomes.append(f"{key.title()} {', '.join(f'{mv:g}' for mv in refs)} mV{setting} · "
                            f"{row['avg_fps']:.1f} FPS at {row['avg_power_w']:.1f} W")
        return "\n".join(outcomes)
    if (
        type(offset) is not int
        or mode != "both"
        or profile not in {"efficiency", "performance"}
    ):
        return "Scan finished without a verified candidate."
    starting_offset = result.get("initial_sclk_offset_mhz")
    signed = starting_offset is not None
    original = (
        f"core clock offset {starting_offset:+d} MHz" if signed else "the original core ceiling"
    )
    efficiency = f"Efficiency verified at {offset:+d} mV at {original} with {FINAL_CHECKS}."
    if profile == "efficiency":
        return efficiency
    core, delta = (
        result.get("final_sclk_offset_mhz" if signed else "final_sclk_max_mhz"),
        result.get("verified_core_boost_mhz"),
    )
    raised = core is not None and delta is not None and delta > 0
    if not raised:
        setting = "core clock offset" if signed else "core ceiling"
        message = f"{efficiency} No raised {setting} passed Performance verification."
    else:
        setting = f"core clock offset {core:+d} MHz" if signed else f"{core} MHz core ceiling"
        message = f"Performance verified at {offset:+d} mV and {setting} (+{delta} MHz) with {FINAL_CHECKS}."
    if signed:
        baseline_fps = result.get("voltage_only_q2rtx_fps")
        final_fps = result.get("verified_q2rtx_fps")
        if isinstance(baseline_fps, (float, int)) and isinstance(final_fps, (float, int)):
            message += (
                f" Quake II RTX measured {baseline_fps:.1f} FPS at the starting clock offset"
                f" and {final_fps:.1f} FPS at the selected offset."
            )
    if raised and vram_requested:
        memory, delta = (
            result.get("final_mclk_max_mhz"),
            result.get("verified_vram_boost_mhz"),
        )
        if memory is not None and delta is not None and delta > 0:
            message += f" Verified VRAM ceiling {memory} MHz (+{delta} driver MHz)."
        else:
            message += " No VRAM increase passed final verification."
    return message


def _check_summary(output: str, code: int) -> str:
    """Summarize `--amd-plan` workload checks for a tester before the first scan."""
    problems = [line.split("Problem: ", 1)[1].strip() for line in output.splitlines() if "Problem: " in line]
    if problems:
        return "Fix before scanning:\n" + "\n".join(f"• {problem}" for problem in problems)
    if code == 0:
        return "Ready to scan: OpenCL, Vulkan ray tracing and Quake II RTX checks passed."
    return f"Requirement check failed (exit code {code}). See the output."


def _final_result(output: str) -> dict:
    # CLI stdout holds the result, while merged stderr can log completion after it.
    pos = output.rfind("\n{")
    try:
        result, _ = json.JSONDecoder().raw_decode(output[pos + 1 :].lstrip())
    except ValueError:
        return {}
    return result if isinstance(result, dict) else {}


def _report_path(result: dict) -> Path | None:
    name = result.get("html_report")
    if not isinstance(name, str) or not name.startswith("amd-scan-") or not name.endswith(".html"):
        return None
    if Path(name).name != name:
        return None
    path = default_user_config_dir() / "debug-logs" / name
    return path if path.is_file() and not path.is_symlink() else None


class RadeonScanDialog(W.QDialog):
    running_changed = C.Signal(bool)
    nvidia_requested = C.Signal()

    def __init__(self, parent, status: dict, *, has_nvidia: bool):
        super().__init__(parent)
        self.setWindowTitle("Experimental Radeon Auto UV")
        self.resize(660, 530)
        self.process: subprocess.Popen | None = None
        self.log_file = None
        self.log_pos = 0
        self.checking = False
        self.lact_active = False
        self.history: dict[tuple, CardScan] = {}
        self.selected: CardScan | None = None
        self.loading = False
        self.plan_valid = False
        outer = W.QVBoxLayout(self)
        scroll = self.scroll_area = W.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(W.QFrame.Shape.NoFrame)
        body = W.QWidget()
        layout = W.QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self.cards = W.QComboBox()
        self.cards.setAccessibleName("Radeon GPU")
        layout.addWidget(self.cards)
        self.details = W.QLabel()
        self.details.setWordWrap(True)
        layout.addWidget(self.details)
        self.options = W.QWidget()
        form = self.form = W.QFormLayout(self.options)
        form.setContentsMargins(0, 4, 0, 4)
        self.profile = W.QComboBox()
        form.addRow("Scan profile", self.profile)
        self.floor = W.QSpinBox()
        self.floor.setSuffix(" mV")
        form.addRow("Lowest offset to test", self.floor)
        self.step = W.QComboBox()
        for mv in STEP_OPTIONS_MV:
            self.step.addItem(f"{mv} mV", mv)
        form.addRow("Voltage step", self.step)
        self.boost = W.QSpinBox()
        self.boost.setPrefix("+")
        self.boost.setSuffix(" MHz")
        self.boost_label = W.QLabel("Max core ceiling increase")
        form.addRow(self.boost_label, self.boost)
        self.test_curve_clock = W.QCheckBox("Test higher core clocks after calibration")
        form.addRow(self.test_curve_clock)
        self.curve_boost = W.QSpinBox()
        self.curve_boost.setSuffix(" MHz")
        self.curve_boost.setPrefix("+")
        self.curve_boost.setSingleStep(25)
        form.addRow("Max core increase", self.curve_boost)
        self.tune_vram = W.QCheckBox("Scan VRAM ceiling")
        form.addRow(self.tune_vram)
        self.fine_tune = W.QCheckBox(
            "Then fine-tune five calibration points · experimental"
        )
        self.fine_tune.setToolTip(
            "Holds the verified global offset and lowers each firmware voltage reference "
            "where measurements show a gain. Uncheck to skip."
        )
        form.addRow(self.fine_tune)
        self.reset_history = W.QCheckBox("Forget this card's earlier failed settings")
        self.reset_history.setToolTip(
            "Use after a crash that was not caused by the GPU settings, such as a closed "
            "terminal or a power cut, which would otherwise limit the next scan."
        )
        form.addRow(self.reset_history)
        self.vram_boost = W.QSpinBox()
        self.vram_boost.setPrefix("+")
        self.vram_boost.setSuffix(" MHz")
        form.addRow("Max VRAM increase (driver MHz)", self.vram_boost)
        self.options.setSizePolicy(
            W.QSizePolicy.Policy.Preferred, W.QSizePolicy.Policy.Fixed
        )
        for control in (
            self.profile,
            self.floor,
            self.step,
            self.boost,
            self.vram_boost,
        ):
            control.setMinimumHeight(control.sizeHint().height())
        layout.addWidget(self.options)
        self.plan = W.QLabel()
        self.plan.setWordWrap(True)
        self.plan.setTextFormat(C.Qt.TextFormat.PlainText)
        self.plan.setAccessibleName("Scan plan")
        layout.addWidget(self.plan)
        self.plan_details = W.QToolButton()
        self.plan_details.setText("Full scan plan")
        self.plan_details.setCheckable(True)
        self.plan_details.setToolButtonStyle(C.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.plan_details.toggled.connect(self.update_plan)
        layout.addWidget(self.plan_details, 0, C.Qt.AlignmentFlag.AlignLeft)
        self.full_plan = ""
        self.output = W.QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setAccessibleName("Scan output")
        layout.addWidget(self.output, 1)
        self.outcome_label = W.QLabel()
        self.outcome_label.setWordWrap(True)
        self.outcome_label.setTextFormat(C.Qt.TextFormat.PlainText)
        layout.addWidget(self.outcome_label)
        self.open_report = W.QPushButton("Open HTML report")
        self.open_report.setAutoDefault(False)
        self.open_report.clicked.connect(self.open_html_report)
        layout.addWidget(self.open_report, alignment=C.Qt.AlignmentFlag.AlignLeft)
        self.notes = W.QLineEdit()
        self.notes.setPlaceholderText("Tester notes for the report")
        self.notes.setAccessibleName("Tester notes")
        layout.addWidget(self.notes)
        layout.addStretch()
        buttons = W.QDialogButtonBox()
        action_role = W.QDialogButtonBox.ButtonRole.ActionRole
        self.copy_button = buttons.addButton("Copy report", action_role)
        self.check_button = buttons.addButton("Check requirements", action_role)
        self.check_button.setToolTip(
            "Read-only: confirm OpenCL, Vulkan ray tracing and Quake II RTX work on this card"
        )
        self.start_button = buttons.addButton("Start offset scan", action_role)
        self.stop_button = buttons.addButton("Stop scan", action_role)
        self.nvidia_button = (
            buttons.addButton("Set up NVIDIA…", action_role) if has_nvidia else None
        )
        if self.nvidia_button:
            self.nvidia_button.clicked.connect(self.select_nvidia)
        self.close_button = buttons.addButton(W.QDialogButtonBox.StandardButton.Close)
        outer.addWidget(buttons)
        self.timer = C.QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.poll)
        self.cards.currentIndexChanged.connect(self.show_card)
        self.profile.currentIndexChanged.connect(self.update_plan)
        self.vram_boost.valueChanged.connect(self.update_plan)
        self.test_curve_clock.toggled.connect(self.update_plan)
        self.curve_boost.valueChanged.connect(self.update_plan)
        self.tune_vram.toggled.connect(self.update_plan)
        self.fine_tune.toggled.connect(self.update_plan)
        self.reset_history.toggled.connect(self.update_plan)
        self.floor.valueChanged.connect(self.update_plan)
        self.step.currentIndexChanged.connect(self.update_plan)
        self.boost.valueChanged.connect(self.update_plan)
        self.notes.textChanged.connect(self.update_notes)
        self.copy_button.clicked.connect(self.copy_report)
        self.check_button.clicked.connect(self.check_requirements)
        self.start_button.clicked.connect(self.start_scan)
        self.stop_button.clicked.connect(self.stop_scan)
        self.close_button.clicked.connect(self.reject)
        self.start_button.setAutoDefault(False)
        self.close_button.setDefault(True)
        self.stop_button.hide()
        self.refresh_cards(status)
        app = W.QApplication.instance()
        if app:
            app.aboutToQuit.connect(self.stop_scan)

    def select_nvidia(self):
        if self.process is None:
            self.accept()
            self.nvidia_requested.emit()

    def refresh_cards(self, status=None):
        previous = _identity(self.selected.card) if self.selected else None
        error = ""
        try:
            if status is None:
                status = amd_status()
        except (OSError, RuntimeError, ValueError) as exc:
            status = {}
            error = f"Radeon status unavailable. {exc}"
        self.lact_active = bool(status.get("lact_active"))
        cards = {_identity(c): c for c in status.get("cards", [])}
        # Keep a finished run available to copy even after a device disappears or the daemon fails.
        for key, record in self.history.items():
            if key not in cards and record.run_plan:
                cards[key] = {
                    **record.card,
                    "can_set_offset": False,
                    "unavailable": True,
                    "can_test_references": False,
                    "can_test_boundaries": False,
                    "can_test_reference_clocks": False,
                    "reason": error or "The selected card is no longer available.",
                }
        with C.QSignalBlocker(self.cards):
            self.cards.clear()
            for key, card in cards.items():
                self.cards.addItem(
                    f"{card.get('name') or 'Radeon'} · {card['pci_bus_id']}", card
                )
                if key == previous:
                    self.cards.setCurrentIndex(self.cards.count() - 1)
        self.show_card()
        if error and not cards:
            self.details.setText(error)

    def show_card(self):
        card = self.cards.currentData() or {}
        self.loading = True
        self.selected = None
        if card:
            lowest = max(card.get("min_offset_mv") or -1, SCAN_FLOOR_MV)
            key = _identity(card)
            if key not in self.history:
                self.history[key] = CardScan(card, lowest, default_step_mv(card))
            record = self.selected = self.history[key]
            record.card = card
            self.floor.setRange(
                min(
                    lowest if card.get("min_offset_mv") is not None else record.floor,
                    -1,
                ),
                -1,
            )
            self.floor.setValue(record.floor)
            self.step.setCurrentIndex(self.step.findData(record.step))
            core_room = clock_headroom(card, "sclk")
            signed = core_clock_key(card) == "sclk_offset_mhz"
            memory_room = clock_headroom(card, "mclk")
            self.profile.clear()
            self.profile.addItem("Efficiency", "efficiency")
            if core_room:
                self.profile.addItem("Performance", "performance")
            if card.get("calibration_references_mv"):
                self.profile.addItem("Five-point calibration · experimental", "five-zone")
            if card.get("voltage_boundaries"):
                self.profile.addItem("Six-point voltage curve · experimental", "six-zone")
            self.profile.setCurrentIndex(max(0, self.profile.findData(record.profile)))
            self.test_curve_clock.setChecked(record.curve_clock_enabled)
            curve_profile = "six-zone" if card.get("voltage_boundaries") else "five-zone"
            bounds = calibration_clock_range(card, curve_profile)
            room = (bounds[1] - bounds[0]) if bounds else 0
            self.curve_boost.setRange(int(room > 0), room)
            self.curve_boost.setValue(room if record.curve_boost is None else record.curve_boost)
            self.boost_label.setText("Highest core clock offset" if signed else "Max core ceiling increase")
            self.boost.setPrefix("" if signed else "+")
            self.boost.setSingleStep(25 if signed else 1)
            start = (card.get("sclk_offset_mhz") or 0) if signed else 0
            self.boost.setRange(start + int(core_room > 0), start + core_room)
            self.boost.setValue(start + (core_room if record.boost is None else record.boost))
            self.vram_boost.setRange(1 if memory_room else 0, memory_room)
            self.vram_boost.setValue(
                memory_room if record.vram_boost is None else record.vram_boost
            )
            self.tune_vram.setChecked(record.vram_enabled and memory_room > 0)
            self.fine_tune.setChecked(record.fine_tune)
            self.reset_history.setChecked(record.reset_history)
            self.notes.setText(record.notes)
        else:
            self.notes.clear()
        self.loading = False
        self.options.setVisible(bool(card))
        self.notes.setEnabled(bool(card))
        self.copy_button.setEnabled(bool(card))
        self.output.setPlainText(self.selected.output if self.selected else "")
        self.output.setVisible(bool(self.selected and self.selected.run_plan))
        self.show_outcome(self.selected.outcome if self.selected else "")
        self.update_plan()

    def update_notes(self, text):
        if self.selected and not self.loading:
            self.selected.notes = text

    def update_plan(self):
        if self.loading:
            return
        record = self.selected
        self.plan_valid = False
        self.full_plan = ""
        if record is None:
            self.plan_details.hide()
            self.details.setText("The daemon found no Radeon cards.")
            self.plan.clear()
        else:
            card = record.card
            record.floor, record.step = self.floor.value(), self.step.currentData()
            record.profile = self.profile.currentData()
            key = core_clock_key(card)
            signed = key == "sclk_offset_mhz"
            record.boost, record.vram_boost = (
                self.boost.value() - ((card.get(key) or 0) if signed else 0),
                self.vram_boost.value(),
            )
            record.vram_enabled = self.tune_vram.isChecked()
            record.fine_tune = self.fine_tune.isChecked()
            record.reset_history = self.reset_history.isChecked()
            self.form.setRowVisible(self.fine_tune, record.chained)
            performance = record.profile == "performance"
            reference_mode = record.calibration
            core_option = reference_mode and self.curve_boost.maximum() > 0
            self.form.setRowVisible(self.test_curve_clock, core_option)
            record.curve_clock_enabled = self.test_curve_clock.isChecked() and self.curve_boost.maximum() > 0
            record.curve_boost = self.curve_boost.value()
            self.form.setRowVisible(self.curve_boost, core_option and record.curve_clock_enabled)
            self.form.setRowVisible(self.floor, not reference_mode)
            self.form.setRowVisible(self.step, not reference_mode)
            self.form.setRowVisible(self.boost, performance)
            self.form.setRowVisible(
                self.tune_vram, performance and self.vram_boost.maximum() > 0
            )
            self.form.setRowVisible(self.vram_boost, bool(record.vram_bound))
            offset = card.get("offset_mv")
            info = [
                f"Current voltage offset {offset} mV"
                if offset is not None
                else "Current voltage offset unavailable"
            ]
            references = card.get("calibration_references_mv")
            if references:
                info.append("Firmware voltage references " + ", ".join(f"{mv:g}" for mv in references) + " mV")
            low, high = card.get("min_offset_mv"), card.get("max_offset_mv")
            if low is not None and high is not None:
                category = (
                    "experimental Navi 23 scan range"
                    if card.get("offset_range_source") == "navi23-experimental"
                    else "available scan range"
                )
                info.append(f"{category} {low} to {high} mV")
            lower, upper = card.get("sclk_min_mhz"), card.get("sclk_max_mhz")
            if signed:
                if card.get(key) is not None:
                    info.append(f"configured core clock offset {card[key]:+d} MHz")
                low_clock = card.get("sclk_offset_min_mhz")
                high_clock = card.get("sclk_offset_max_mhz")
                if low_clock is not None and high_clock is not None:
                    info.append(f"driver offset range {low_clock:+d} to {high_clock:+d} MHz")
            elif upper is not None:
                clocks = f"{lower}–{upper}" if lower is not None else str(upper)
                info.append(f"configured core clocks {clocks} MHz")
            if not signed and card.get("sclk_limit_max_mhz") is not None:
                info.append(f"driver ceiling limit {card['sclk_limit_max_mhz']} MHz")
            if clock_headroom(card, "sclk"):
                info.append(f"core headroom +{clock_headroom(card, 'sclk')} MHz")
            elif card.get("can_set_offset"):
                info.append("Efficiency only · no adjustable core clock headroom reported")
            memory, memory_limit = (
                card.get("mclk_max_mhz"),
                card.get("mclk_limit_max_mhz"),
            )
            if not signed and memory is not None:
                info.append(f"VRAM ceiling {memory} driver MHz")
            if not signed and memory_limit is not None:
                info.append(f"VRAM driver limit {memory_limit} MHz")
            reason = "LACT is active." if self.lact_active else card.get("reason")
            if reason:
                info.append(reason)
            self.details.setText(" · ".join(info))
            if reference_mode and record.profile == "six-zone":
                data = card.get("voltage_boundaries") or []
                if data:
                    self.details.setText("Signed voltage offsets " + ", ".join(f"{r['offset_mv']:+d}" for r in data) + " mV")
            if reference_mode:
                six = record.profile == "six-zone"
                self.plan_valid = bool(card.get("can_test_boundaries" if six else "can_test_references") and not self.lact_active)
                self.plan_details.setVisible(six and self.plan_valid)
                reason = "LACT is managing this card." if self.lact_active else card.get("boundary_reason" if six else "reference_reason")
                bounds = calibration_clock_range(card, record.profile)
                target = bounds[0] + record.curve_boost if record.curve_clock_enabled and bounds else None
                if self.plan_valid:
                    self.full_plan = calibration_plan(record.profile, card, target)
                    plan = self.full_plan
                    if six:
                        expanded = self.plan_details.isChecked()
                        arrow = C.Qt.ArrowType.DownArrow if expanded else C.Qt.ArrowType.RightArrow
                        self.plan_details.setArrowType(arrow)
                        if expanded:
                            plan = plan.replace(" Index ", "\nIndex ")
                        else:
                            plan = (
                                "Lower each offset in 10 mV steps. OpenCL and Quake II RTX take "
                                "about 2 min per probe and 4 min per full check, plus control runs. "
                                "Each trial restores the starting settings."
                            )
                            if target is not None:
                                clock = "core offsets" if card.get("boundary_core_key") == "sclk_offset_mhz" else "core ceilings"
                                plan += f" Then test {clock} through {target} MHz."
                else:
                    plan = reason or "Calibration unavailable."
                self.plan.setText(plan)
                self.options.setEnabled(self.process is None)
                self.start_button.setText("Start six-point test" if six else "Start five-point test")
                self.start_button.setEnabled(self.plan_valid and self.process is None)
                self.check_button.setEnabled(self.process is None)
                return
            self.plan_details.hide()
            try:
                if self.lact_active:
                    raise RuntimeError("Close the LACT service before scanning.")
                offsets = preview_offsets(
                    card,
                    record.step,
                    record.floor,
                    record.core_bound,
                    mode=record.profile,
                )
                original = card.get(key)
                core_steps = (
                    clock_rungs(original, original + record.core_bound)
                    if original is not None and record.core_bound
                    else ()
                )
                memory_steps = (
                    clock_rungs(memory, memory + record.vram_bound)
                    if memory is not None and record.vram_bound
                    else ()
                )
                estimate = describe_offsets(
                    offsets,
                    clock_rung_count=len(core_steps),
                    memory_rung_count=len(memory_steps),
                    signed_core=signed,
                    full_voltage_ladder=uses_full_voltage_ladder(card),
                )
                baseline = "the original core ceiling"
                if signed:
                    baseline = (
                        f"core clock offset {original:+d} MHz"
                        if original is not None else "the starting core clock setting"
                    )
                if uses_full_voltage_ladder(card):
                    verification = (
                        f"Compare 0 mV and the finalist at {baseline} with {FINAL_SECONDS} s of measured Q2RTX. "
                        f"Verify the finalist with {FINAL_SECONDS} s of OpenCL. After instability, allow {MARGIN_MV} mV headroom."
                        " The HTML report is saved beside the scan log."
                    )
                else:
                    verification = (
                        f"Efficiency tests voltage at {baseline} for {RUNG_SECONDS} s per step, then "
                        f"adds up to {MARGIN_MV} mV of headroom and verifies with {FINAL_CHECKS} for {FINAL_SECONDS} s each."
                    )
                plan = f"Software cutoff {record.floor} mV. {estimate} Setup may add time.\n{verification}"
                if core_steps:
                    target = (
                        f"core clock offsets in 25 MHz steps from {original:+d} up to {core_steps[-1]:+d} MHz"
                        if signed else f"higher core ceilings in 25 MHz steps up to {core_steps[-1]} MHz"
                    )
                    plan += (
                        f"\nPerformance then tests {target} (+{record.core_bound} MHz)"
                        " at the verified voltage offset and verifies the final clock."
                    )
                    if signed:
                        plan += " The final Quake II RTX result must match or exceed the voltage-only baseline FPS."
                if memory_steps:
                    plan += (
                        f" VRAM then climbs in 25 MHz steps up to {memory_steps[-1]} driver MHz (+{record.vram_bound} MHz). "
                        "The final core, voltage and memory combination is verified together."
                    )
                if record.chained and record.fine_tune:
                    plan += (
                        "\nThen hold the verified offset and fine-tune five calibration points at the original"
                        " core ceiling, testing each measured reference individually. Broad coverage can take over an hour."
                    )
                elif record.chained:
                    plan += "\nFive-point calibration is switched off for this scan."
                elif uses_full_voltage_ladder(card) or card.get("calibration_references_mv"):
                    reason = card.get("reference_reason") or "unavailable on this card right now"
                    plan += f"\nFive-point calibration will be skipped: {reason}"
                plan += " The scan restores the starting settings."
                self.plan_valid = True
            except (RuntimeError, ValueError, OSError) as exc:
                plan = str(exc)
            self.plan.setText(plan)
        self.start_button.setText("Start offset scan")
        self.check_button.setEnabled(record is not None and self.process is None)
        self.options.setEnabled(
            self.process is None
            and bool(
                record
                and not self.lact_active
                and (record.card.get("can_set_offset")
                     or record.card.get("calibration_references_mv")
                     or record.card.get("voltage_boundaries"))
            )
        )
        self.start_button.setEnabled(self.plan_valid and self.process is None)

    def plan_report(self, record: CardScan) -> str:
        return "\n".join(
            (
                self.cards.currentText(),
                f"Linux {os.uname().release}",
                self.details.text(),
                f"{record.profile} calibration · OpenCL and Quake II RTX" if record.calibration else f"{record.profile.title()} · Floor {record.floor} mV · Step {record.step} mV · {FINAL_CHECKS}",
                self.full_plan or self.plan.text(),
            )
        )

    def copy_report(self):
        record = self.selected
        if record is None:
            return
        sections = [record.run_plan or self.plan_report(record)]
        if record.outcome:
            sections.append(record.outcome)
        if record.output.strip():
            sections.append(record.output.strip())
        if record.notes.strip():
            sections.append(f"Tester notes\n{record.notes.strip()}")
        report = "\n\n".join(sections)
        board_id = record.card.get("board_id")
        if board_id:
            report = report.replace(board_id, "[private board identifier]")
        W.QApplication.clipboard().setText(report)

    def show_outcome(self, message):
        if self.selected:
            self.selected.outcome = message
        self.outcome_label.setText(message)
        self.outcome_label.setVisible(bool(message))
        self.open_report.setVisible(bool(self.selected and self.selected.html_report))

    def open_html_report(self):
        path = self.selected.html_report if self.selected else None
        if path is None:
            return
        if not path.is_file() or path.is_symlink() or not G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(path))):
            W.QMessageBox.warning(self, "HTML report", f"Could not open {path.name}.")

    @staticmethod
    def _cli() -> list[str]:
        sibling = Path(sys.argv[0]).absolute().with_name("pburn-cli")
        return [str(sibling)] if sibling.is_file() else [sys.executable, "-m", "penguin_burner"]

    def check_requirements(self):
        """Run the read-only `--amd-plan` checks in the background before a first scan."""
        record = self.selected
        if record is None or self.process is not None:
            return
        address = record.card["pci_bus_id"]
        command = [*self._cli(), "--amd-plan", address]
        if record.calibration:
            command.extend(["--amd-profile", record.profile])
        self.checking = True
        if not self._launch(record, command, f"Checking requirements on {address}…"):
            self.checking = False

    def start_scan(self):
        record = self.selected
        if (
            record is None
            or self.process is not None
            or not self.start_button.isEnabled()
        ):
            return
        address = record.card["pci_bus_id"]
        command = self._cli()
        command.extend(["--amd-auto-uv", address])
        if not record.calibration:
            command.extend(["--amd-step-mv", str(record.step), "--amd-floor-mv", str(record.floor)])
        if record.profile == "performance":
            command.extend(["--amd-core-boost-mhz", str(record.core_bound)])
        elif record.calibration and record.curve_clock_enabled:
            command.extend(["--amd-core-boost-mhz", str(record.curve_boost)])
        command.extend(["--amd-profile", record.profile])
        if record.vram_bound:
            command.extend(["--amd-vram-boost-mhz", str(record.vram_bound)])
        if record.chained and not record.fine_tune:
            command.append("--amd-skip-calibration")
        if record.reset_history:
            command.append("--amd-reset-history")
        command.extend(["--amd-verify", "both"])
        record.run_plan = self.plan_report(record)
        if self._launch(record, command, f"Scanning {address}…"):
            self.stop_button.setEnabled(True)
            self.stop_button.show()

    def _launch(self, record: CardScan, command: list[str], status: str) -> bool:
        record.output = ""
        record.html_report = None
        self.output.clear()
        self.output.show()
        self.log_pos = 0
        # A regular file leaves the CLI free to restore the card even if the GUI exits.
        try:
            self.log_file = TemporaryFile()  # noqa: SIM115 - held until the scan exits
            self.process = subprocess.Popen(
                command,
                stdout=self.log_file,
                stderr=subprocess.STDOUT,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
        except OSError as exc:
            if self.log_file is not None:
                self.log_file.close()
                self.log_file = None
            self.show_outcome(f"Could not start the scan. {exc}")
            self.output.hide()
            return False
        self.show_outcome(status)
        self.cards.setEnabled(False)
        self.options.setEnabled(False)
        self.start_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.close_button.setEnabled(False)
        if self.nvidia_button:
            self.nvidia_button.setEnabled(False)
        self.running_changed.emit(True)
        self.timer.start()
        return True

    def poll(self):
        record = self.selected
        if self.process is None or self.log_file is None or record is None:
            return
        code = self.process.poll()
        data = os.pread(self.log_file.fileno(), 65536, self.log_pos)
        if data:
            self.log_pos += len(data)
            chunk = data.decode(errors="replace")
            record.output += chunk
            self.output.moveCursor(G.QTextCursor.MoveOperation.End)
            self.output.insertPlainText(chunk)
            if len(data) == 65536:
                return
        if code is None:
            return
        self.timer.stop()
        self.process = None
        self.log_file.close()
        self.log_file = None
        if self.checking:
            self.checking = False
            self.close_button.setEnabled(True)
            if self.nvidia_button:
                self.nvidia_button.setEnabled(True)
            self.cards.setEnabled(True)
            self.update_plan()
            self.show_outcome(_check_summary(record.output, code))
            self.running_changed.emit(False)
            return
        curve_profile = record.profile if record.calibration else None
        tested_curve_clock = record.curve_clock_enabled
        before = record.card
        tested_clock, tested_memory = bool(record.core_bound), bool(record.vram_bound)
        stopped = not self.stop_button.isEnabled()
        self.close_button.setEnabled(True)
        if self.nvidia_button:
            self.nvidia_button.setEnabled(True)
        self.cards.setEnabled(True)
        self.stop_button.hide()
        self.refresh_cards()
        after = record.card
        result = _final_result(record.output)
        record.html_report = _report_path(result)
        restored = not after.get("unavailable") and after.get(
            "offset_mv"
        ) == before.get("offset_mv")
        if tested_clock:
            key = core_clock_key(before)
            restored = restored and before.get(key) is not None and after.get(key) == before[key]
        if tested_memory:
            restored = restored and after.get("mclk_max_mhz") == before.get(
                "mclk_max_mhz"
            )
        if stopped and code in {0, 130, -15} and result.get("verified_offset_mv") is None:
            message = "Scan stopped."
        elif stopped and code in {0, 130, -15}:
            # Stopped during the five-point stage: the verified global result stands.
            message = "Scan stopped during calibration. " + _verified_result(
                result, vram_requested=tested_memory
            )
        elif code == 0:
            message = _verified_result(result, vram_requested=tested_memory)
        else:
            message = f"Scan failed (exit code {code}). See scan output."
        setting = (
            "voltage offset and core ceiling" if tested_clock else "voltage offset"
        )
        if tested_clock and core_clock_key(before) == "sclk_offset_mhz":
            setting = "voltage offset and core clock offset"
        if tested_memory:
            setting = "voltage offset, core ceiling and VRAM ceiling"
        if curve_profile is not None:
            six = curve_profile == "six-zone"
            field = "voltage_boundaries" if six else "calibration_references_mv"
            saved = before.get(field) or []
            expected = [r["offset_mv"] for r in saved] if six else saved
            receipt = result.get("restored_offsets_mv" if six else "restored_references_mv")
            setting = "voltage offsets" if six else "calibration references"
            restored = bool(
                not after.get("unavailable") and saved and after.get(field) == saved
                and code == 0 and result.get("pci_bus_id") == before["pci_bus_id"]
                and result.get("profile") == curve_profile and result.get("verification") == "both"
                and receipt == expected
            )
            if tested_curve_clock:
                key = before.get("boundary_core_key") if six else "sclk_max_mhz"
                restored = restored and key is not None and before.get(key) is not None and (
                    before[key] == after.get(key) == result.get("restored_curve_core_mhz"))
                setting += " and core clock"
        message += (
            f" Starting {setting} restored."
            if restored
            else f" Starting {setting} could not be confirmed."
        )
        self.show_outcome(message)
        if record.html_report:
            C.QTimer.singleShot(0, self, lambda: self.scroll_area.ensureWidgetVisible(self.open_report))
        self.running_changed.emit(False)

    def stop_scan(self):
        if (
            self.process is not None
            and self.stop_button.isEnabled()
            and self.process.poll() is None
        ):
            self.process.terminate()
            self.stop_button.setEnabled(False)
            self.show_outcome("Stopping and restoring the card…")

    def reject(self):
        if self.process is None:
            super().reject()
