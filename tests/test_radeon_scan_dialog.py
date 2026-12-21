"""Exercise production setup, PCI device selection and the foreground scan lifecycle."""

import json
import signal
import socketserver
import sys
import threading

import pytest
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication

from runtime.daemon_client import amd_status
from ui.features.tuning.radeon_scan import (
    RadeonScanDialog,
    _check_summary,
    _report_path,
    _verified_result,
)


@pytest.fixture
def status_socket(monkeypatch, tmp_path):
    status = {
        "lact_active": False,
        "cards": [
            {
                "name": "RX 9070 XT",
                "board_id": "private-9070-board",
                "sclk_offset_mhz": 300,
                "pci_bus_id": "0000:01:00.0",
                "offset_mv": 0,
                "min_offset_mv": -110,
                "max_offset_mv": 0,
                "can_set_offset": True,
            },
            {
                "name": "RX 6600 XT",
                "device_id": "0x73ff",
                "device_revision": "0xc1",
                "board_id": "private-6600-board",
                "calibration_references_mv": [750, 850, 950, 1050, 1200],
                "can_test_references": True,
                "sclk_min_mhz": 500,
                "sclk_max_mhz": 2491,
                "sclk_limit_max_mhz": 2750,
                "mclk_max_mhz": 1000,
                "mclk_limit_max_mhz": 1100,
                "pci_bus_id": "0001:03:00.0",
                "offset_mv": -5,
                "min_offset_mv": -110,
                "max_offset_mv": 0,
                "can_set_offset": True,
                "offset_range_source": "navi23-experimental",
            },
        ],
    }

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            assert json.loads(self.rfile.readline()) == {"method": "amd_status"}
            self.wfile.write(
                json.dumps({"ok": True, "result": status}).encode() + b"\n"
            )

    address = tmp_path / "daemon.sock"
    monkeypatch.setenv("PENGUIN_BURNER_DAEMON_SOCKET", str(address))
    with socketserver.UnixStreamServer(str(address), Handler) as server:
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        worker.start()
        try:
            yield status
        finally:
            server.shutdown()
            worker.join()


def test_setup_scan_targets_selected_card_and_stops_gracefully(
    qtbot, offline_auto_uv, monkeypatch, tmp_path, status_socket
):
    # A real child accepts only SIGTERM and reports the same PCI address as the UI.
    stub = tmp_path / "pburn-cli"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import signal, sys\n"
        "def stop(*_):\n"
        "    print('released selected card', flush=True)\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "print(' '.join(sys.argv[1:]), flush=True)\n"
        "signal.pause()\n"
    )
    stub.chmod(0o755)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "pburn")])
    monkeypatch.setattr(
        offline_auto_uv, "ensure_daemon_ready_for_privileged_action", lambda **_: True
    )
    monkeypatch.setattr(offline_auto_uv, "amd_status", amd_status)
    page = offline_auto_uv.AutoUvPage()
    qtbot.addWidget(page)
    page.refresh_live_state()
    page.setup_button.click()
    dialog = page.radeon_dialog
    assert dialog.nvidia_button.isEnabled()
    dialog.cards.setCurrentIndex(1)
    assert "experimental Navi 23 scan range -110 to 0 mV" in dialog.details.text()
    assert dialog.step.currentData() == 5 and dialog.floor.value() == -110
    assert "every 5 mV step through -110 mV" in dialog.plan.text()
    assert "18 min" in dialog.plan.text()
    assert not dialog.output.isVisible()
    assert dialog.profile.currentData() == "efficiency" and not dialog.boost.isVisible()
    dialog.profile.setCurrentIndex(dialog.profile.findData("performance"))
    assert "25 mV lower" in dialog.plan.text() and "HTML report" in dialog.plan.text()
    assert dialog.boost.isVisible() and dialog.boost.value() == 259
    assert not dialog.tune_vram.isChecked() and not dialog.vram_boost.isVisible()
    dialog.tune_vram.click()
    assert dialog.vram_boost.isVisible() and dialog.vram_boost.value() == 100
    dialog.vram_boost.setValue(43)
    assert dialog.profile.height() >= dialog.profile.sizeHint().height()
    dialog.boost.setValue(59)
    dialog.floor.setValue(-25)
    dialog.step.setCurrentIndex(dialog.step.findData(1))
    dialog.notes.setText("6600 XT desktop with a second display")
    assert "2550 MHz" in dialog.plan.text() and "1043 driver MHz" in dialog.plan.text()
    dialog.start_button.click()
    assert page.busy() and not page.setup_button.isEnabled()
    assert not page.import_button.isEnabled() and not page.export_button.isEnabled()
    assert not dialog.nvidia_button.isEnabled()
    try:
        qtbot.waitUntil(
            lambda: (
                "--amd-auto-uv 0001:03:00.0 --amd-step-mv 1 --amd-floor-mv -25 "
                "--amd-core-boost-mhz 59 --amd-profile performance --amd-vram-boost-mhz 43 --amd-verify both"
                in dialog.output.toPlainText()
            )
        )
        dialog.reject()
        assert page.radeon_dialog is dialog and dialog.isVisible()
        dialog.stop_button.click()
        qtbot.waitUntil(lambda: not page.busy())
        assert "released selected card" in dialog.output.toPlainText()
        assert "restored" in dialog.outcome_label.text().lower()
        dialog.copy_button.click()
        report = QApplication.clipboard().text()
        assert (
            "6600 XT desktop with a second display" in report
            and "released selected card" in report
        )
        assert "private-6600-board" not in report and "board_id" not in report
        dialog.cards.setCurrentIndex(0)
        assert (
            dialog.profile.count() == 1 and dialog.profile.currentData() == "efficiency"
        )
        assert not dialog.boost.isVisible() and not dialog.output.isVisible()
        assert dialog.step.currentData() == 10
        assert not dialog.notes.text() and not dialog.outcome_label.text()
        dialog.cards.setCurrentIndex(1)
        assert (
            dialog.profile.currentData() == "performance"
            and dialog.vram_boost.value() == 43
        )
        assert dialog.floor.value() == -25 and dialog.step.currentData() == 1
        assert dialog.boost.value() == 59
        assert "restored" in dialog.outcome_label.text().lower()
        assert dialog.cards.currentData()["pci_bus_id"] == "0001:03:00.0"
    finally:
        if dialog.process:
            dialog.process.send_signal(signal.SIGTERM)
            dialog.process.wait(timeout=5)
            dialog.poll()
    assert page.setup_button.isEnabled()
    assert page.import_button.isEnabled() and page.export_button.isEnabled()
    dialog.close_button.click()
    assert page.radeon_dialog is None


def test_disabled_cards_explain_capability_and_external_owner(qtbot, status_socket):
    card = status_socket["cards"][0]
    card.update(can_set_offset=False, reason="Voltage offset is read-only.")
    dialog = RadeonScanDialog(None, status_socket, has_nvidia=False)
    qtbot.addWidget(dialog)
    assert not dialog.start_button.isEnabled()
    assert card["reason"] in dialog.details.text()
    status_socket["lact_active"] = True
    dialog.refresh_cards()
    dialog.cards.setCurrentIndex(1)
    assert not dialog.start_button.isEnabled()
    assert "LACT" in dialog.details.text()


def test_no_gpu_keeps_both_scan_paths_closed(qtbot, offline_auto_uv, monkeypatch):
    monkeypatch.setattr(
        offline_auto_uv, "gpu_choices_with_fallback", lambda **_: ([], 0)
    )
    monkeypatch.setattr(
        offline_auto_uv, "ensure_daemon_ready_for_privileged_action", lambda **_: True
    )
    monkeypatch.setattr(
        offline_auto_uv,
        "select_scan_tuning",
        lambda **_: pytest.fail("unexpected NVIDIA setup"),
    )
    page = offline_auto_uv.AutoUvPage()
    qtbot.addWidget(page)
    messages = []
    monkeypatch.setattr(
        page, "show_error", lambda title, detail: messages.append(detail)
    )
    page.setup_button.click()
    assert messages == ["The daemon did not detect a Radeon or NVIDIA GPU."]
    assert not page.busy() and page.radeon_dialog is None


@pytest.mark.parametrize("exit_code", [0, 7])
def test_report_preserves_verified_or_failed_run_after_refresh(
    qtbot, monkeypatch, tmp_path, status_socket, exit_code
):
    monkeypatch.setattr("ui.features.tuning.radeon_scan.default_user_config_dir", lambda: tmp_path)
    html = tmp_path / "debug-logs/amd-scan-example.html"
    html.parent.mkdir()
    html.write_text("<title>Example</title>")
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)
    status_socket["cards"] = status_socket["cards"][1:]
    card = status_socket["cards"][0]
    child = tmp_path / "pburn-cli"
    result = {
        "verified_offset_mv": -10,
        "deepest_passed_mv": -30,
        "profile": "performance",
        "verified_core_boost_mhz": 9,
        "verified_vram_boost_mhz": 43,
        "final_mclk_max_mhz": 1043,
        "verification": "both",
        "restored_offset_mv": -5,
        "final_sclk_max_mhz": 2500,
        "html_report": "amd-scan-example.html",
    }
    child.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "print('OpenCL baseline passed', flush=True)\n"
        + (
            f"print({json.dumps(result, indent=2)!r}, flush=True)\n"
            "print('[12:34:56] Radeon scan completed.', file=sys.stderr, flush=True)\n"
            if not exit_code
            else "print('Q2RTX exited before verification completed')\n"
        )
        + f"sys.exit({exit_code})\n"
    )
    child.chmod(0o755)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "pburn")])
    dialog = RadeonScanDialog(None, status_socket, has_nvidia=False)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.profile.setCurrentIndex(dialog.profile.findData("performance"))
    dialog.boost.setValue(9)
    dialog.tune_vram.click()
    dialog.vram_boost.setValue(43)
    dialog.notes.setText("Mesa Rusticl · second pass")
    dialog.start_button.click()
    qtbot.waitUntil(lambda: dialog.process is None)
    if exit_code:
        assert not dialog.open_report.isVisible()
        assert "failed (exit code 7)" in dialog.outcome_label.text()
        status_socket["cards"] = []
        dialog.refresh_cards()
        assert not dialog.start_button.isEnabled() and dialog.copy_button.isEnabled()
    else:
        assert (
            "Performance verified at -10 mV and 2500 MHz core ceiling (+9 MHz) with OpenCL and Quake II RTX"
            in dialog.outcome_label.text()
        )
    dialog.copy_button.click()
    report = QApplication.clipboard().text()
    assert "RX 6600 XT" in report and "OpenCL baseline passed" in report
    assert dialog.outcome_label.text() in report and "second pass" in report
    assert card["board_id"] not in report
    assert "Starting voltage offset, core ceiling and VRAM ceiling restored" in report
    if not exit_code:
        assert "Verified VRAM ceiling 1043 MHz (+43 driver MHz)" in report
        assert "debug-logs/amd-scan-example.html" in report
        qtbot.waitUntil(lambda: dialog.open_report.visibleRegion().boundingRect().height() == dialog.open_report.height())
        assert opened == []
        dialog.open_report.click()
        assert opened == [str(html)]
        assert _report_path({"html_report": "amd-scan-x/../amd-scan-example.html"}) is None
        link = html.with_name("amd-scan-link.html")
        link.symlink_to(html)
        assert _report_path({"html_report": link.name}) is None


def test_missing_clock_candidate_reports_only_checked_phases():
    result = {
        "verified_offset_mv": -10,
        "profile": "efficiency",
        "verification": "both",
        "verified_core_boost_mhz": None,
        "final_sclk_max_mhz": None,
    }
    assert _verified_result(result, vram_requested=False) == (
        "Efficiency verified at -10 mV at the original core ceiling with OpenCL and Quake II RTX."
    )
    result["profile"] = "performance"
    text = _verified_result(result, vram_requested=True)
    assert "Efficiency verified" in text and "No raised core ceiling passed" in text
    assert "Performance verified" not in text and "Verified VRAM" not in text
    result.update(
        final_sclk_max_mhz=2516,
        verified_core_boost_mhz=25,
        final_mclk_max_mhz=None,
        verified_vram_boost_mhz=None,
    )
    text = _verified_result(result, vram_requested=True)
    assert (
        "Performance verified" in text
        and "No VRAM increase passed final verification" in text
    )


def test_reference_mode_uses_its_own_capability_and_controls(qtbot, status_socket):
    dialog = RadeonScanDialog(None, amd_status(), has_nvidia=False)
    qtbot.addWidget(dialog)
    dialog.show()
    assert dialog.profile.findData("five-zone") < 0
    dialog.cards.setCurrentIndex(1)
    assert dialog.profile.currentData() == "efficiency"
    assert "750, 850, 950, 1050, 1200 mV" in dialog.details.text()
    dialog.profile.setCurrentIndex(dialog.profile.findData("five-zone"))
    assert not dialog.floor.isVisible() and not dialog.boost.isVisible()
    assert dialog.start_button.isEnabled() and dialog.start_button.text() == "Start five-point test"
    status_socket["cards"][1].update(can_test_references=False, reference_reason="Unsupported active tuning")
    dialog.refresh_cards()
    assert not dialog.start_button.isEnabled()
    assert dialog.plan.text() == "Unsupported active tuning"


@pytest.mark.parametrize(
    ("start", "maximum", "target", "readback", "restoration"),
    [(-75, 0, -25, -75, "restored"), (0, 300, 75, 25, "could not be confirmed")],
)
def test_signed_core_offset_plan_scan_and_readback(
    qtbot, status_socket, monkeypatch, tmp_path, start, maximum, target, readback, restoration
):
    card = status_socket["cards"][0]
    card.update(sclk_offset_mhz=start, sclk_offset_min_mhz=-300, sclk_offset_max_mhz=maximum,
                mclk_max_mhz=1280, mclk_limit_max_mhz=1400)
    delta = target - start
    result = {
        "profile": "performance", "verification": "both", "verified_offset_mv": -20,
        "initial_sclk_offset_mhz": start, "final_sclk_offset_mhz": target,
        "verified_core_boost_mhz": delta,
        "voltage_only_q2rtx_fps": 50.2, "verified_q2rtx_fps": 51.4,
    }
    child = tmp_path / "pburn-cli"
    child.write_text(
        f"#!{sys.executable}\nimport sys\nprint(' '.join(sys.argv[1:]))\n"
        f"print({json.dumps(result, indent=2)!r})\n"
    )
    child.chmod(0o755)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "pburn")])
    dialog = RadeonScanDialog(None, amd_status(), has_nvidia=False)
    qtbot.addWidget(dialog)
    dialog.show()
    assert dialog.profile.currentData() == "efficiency"
    assert f"driver offset range -300 to {maximum:+d} MHz" in dialog.details.text()
    dialog.profile.setCurrentIndex(dialog.profile.findData("performance"))
    assert dialog.boost.isVisible() and dialog.boost.value() == maximum
    assert dialog.boost.singleStep() == 25
    assert not dialog.tune_vram.isVisible() and not dialog.vram_boost.isVisible()
    dialog.boost.setValue(target)
    dialog.refresh_cards()
    assert dialog.boost.value() == target
    assert f"steps from {start:+d} up to {target:+d} MHz" in dialog.plan.text()
    assert dialog.start_button.isEnabled()
    dialog.start_button.click()
    card["sclk_offset_mhz"] = readback
    qtbot.waitUntil(lambda: dialog.process is None)
    dialog.copy_button.click()
    report = QApplication.clipboard().text()
    assert f"--amd-core-boost-mhz {delta} --amd-profile performance --amd-verify both" in report
    assert "--amd-vram-boost-mhz" not in report
    assert f"core clock offset {target:+d} MHz (+{delta} MHz)" in report
    assert "50.2 FPS at the starting clock offset and 51.4 FPS at the selected offset" in report
    assert f"Starting voltage offset and core clock offset {restoration}." in report
    assert "private-9070-board" not in report


def test_signed_zero_clock_target_and_verified_efficiency_fallback():
    result = {
        "profile": "performance", "verification": "both", "verified_offset_mv": -10,
        "initial_sclk_offset_mhz": -25, "final_sclk_offset_mhz": 0, "verified_core_boost_mhz": 25,
    }
    assert "core clock offset +0 MHz (+25 MHz)" in _verified_result(result, vram_requested=False)
    result.update(final_sclk_offset_mhz=-25, verified_core_boost_mhz=0)
    outcome = _verified_result(result, vram_requested=False)
    assert "Efficiency verified at -10 mV at core clock offset -25 MHz" in outcome
    assert "No raised core clock offset passed Performance verification." in outcome


def test_unreadable_signed_setting_keeps_voltage_scan_available(qtbot, status_socket):
    card = status_socket["cards"][0]
    card.update(sclk_offset_mhz=None, sclk_offset_min_mhz=-300, sclk_offset_max_mhz=300)
    dialog = RadeonScanDialog(None, status_socket, has_nvidia=False)
    qtbot.addWidget(dialog)
    assert dialog.profile.findData("performance") < 0
    assert "driver offset range -300 to +300 MHz" in dialog.details.text()
    assert "starting core clock setting" in dialog.plan.text()
    assert dialog.start_button.isEnabled()

@pytest.mark.parametrize("index", [0, 1])
def test_switch_back_to_efficiency_launches_voltage_only(
    qtbot, monkeypatch, tmp_path, status_socket, index
):
    status_socket["cards"][0].update(sclk_offset_min_mhz=-300, sclk_offset_max_mhz=500)
    child = tmp_path / "pburn-cli"
    child.write_text(f"#!{sys.executable}\nimport sys\nprint(' '.join(sys.argv[1:]))\n")
    child.chmod(0o755)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "pburn")])
    dialog = RadeonScanDialog(None, status_socket, has_nvidia=False)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.cards.setCurrentIndex(index)
    assert dialog.profile.currentData() == "efficiency" and not dialog.boost.isVisible()
    dialog.profile.setCurrentIndex(dialog.profile.findData("performance"))
    assert dialog.boost.isVisible()
    if index == 1:
        dialog.tune_vram.click()
        assert dialog.vram_boost.isVisible()
    dialog.profile.setCurrentIndex(dialog.profile.findData("efficiency"))
    assert not dialog.boost.isVisible() and not dialog.vram_boost.isVisible()
    # Only the RX 6600 XT offers the five-point stage; RDNA4 launches unchanged.
    assert dialog.fine_tune.isVisible() == (index == 1)
    if index == 1:
        assert "fine-tune five calibration points" in dialog.plan.text()
        dialog.fine_tune.click()
    dialog.start_button.click()
    qtbot.waitUntil(lambda: dialog.process is None)
    args = dialog.output.toPlainText()
    assert "--amd-profile efficiency" in args
    assert "--amd-core-boost-mhz" not in args and "--amd-vram-boost-mhz" not in args
    assert ("--amd-skip-calibration" in args) == (index == 1)


@pytest.mark.parametrize(
    ("profile", "boost", "readback_ok"),
    [("six-zone", False, True), ("six-zone", True, False), ("five-zone", True, True)],
)
def test_curve_controls_launch_and_confirm_the_selected_board_and_clock(
    qtbot, status_socket, monkeypatch, tmp_path, profile, boost, readback_ok
):
    six = profile == "six-zone"
    card = status_socket["cards"][0 if six else 1]
    clocks = (-25, 50) if six else (2491, 2750)
    if six:
        original = [-15, -5, 0, -10, -5, 0]
        card.update(
            can_set_offset=False,
            reason="The voltage boundaries have distinct offsets.",
            voltage_boundaries=[{"offset_mv": v, "min_mv": -100, "max_mv": 0} for v in original],
            can_test_boundaries=True,
            boundary_core_key="sclk_offset_mhz",
            boundary_core_mhz=clocks[0],
            boundary_core_max_mhz=clocks[1],
            sclk_offset_mhz=clocks[0],
        )
    else:
        original = card["calibration_references_mv"]
        card["can_test_reference_clocks"] = True
    clock_key = "sclk_offset_mhz" if six else "sclk_max_mhz"
    vector_key = "offsets_mv" if six else "references_mv"
    row = {vector_key: original, "avg_fps": 60, "avg_power_w": 140}
    perf = {**row, "avg_fps": 62}
    if boost:
        perf["core_mhz" if six else "sclk_max_mhz"] = clocks[0] + 25
    result = {
        "profile": profile,
        "pci_bus_id": card["pci_bus_id"],
        "verification": "both",
        "measured_profiles": {"efficiency": row, "performance": perf},
        "restored_" + vector_key: original,
        "restored_curve_core_mhz": clocks[0] if boost else None,
        "curve_core_key": clock_key if boost else None,
    }
    stub = tmp_path / "pburn-cli"
    stub.write_text(
        f"#!{sys.executable}\nimport sys\nprint(' '.join(sys.argv[1:]))\n"
        f"print({json.dumps(result, indent=2)!r})\n"
    )
    stub.chmod(0o755)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "pburn")])
    dialog = RadeonScanDialog(None, amd_status(), has_nvidia=False)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.cards.setCurrentIndex(0 if six else 1)
    if six:
        assert not dialog.start_button.isEnabled() and dialog.profile.isEnabled()
    dialog.profile.setCurrentIndex(dialog.profile.findData(profile))
    assert dialog.test_curve_clock.isVisible() and not dialog.test_curve_clock.isChecked()
    assert not dialog.curve_boost.isVisible() and not dialog.floor.isVisible()
    assert not dialog.tune_vram.isVisible() and dialog.start_button.isEnabled()
    if six:
        assert dialog.plan_details.isVisible() and not dialog.plan_details.isChecked()
        assert "10 mV" in dialog.plan.text() and "4 min" in dialog.plan.text()
        assert "Index 6:" not in dialog.plan.text()
        dialog.plan_details.click()
        assert "\nIndex 6:" in dialog.plan.text()
        dialog.plan_details.click()
        dialog.copy_button.click()
        assert "Index 6:" in QApplication.clipboard().text()
        qtbot.waitUntil(lambda: dialog.notes.visibleRegion().boundingRect().height() == dialog.notes.height())
    else:
        assert not dialog.plan_details.isVisible()
    if boost:
        dialog.test_curve_clock.click()
        assert dialog.curve_boost.isVisible() and dialog.curve_boost.value() == clocks[1] - clocks[0]
        dialog.curve_boost.setValue(25)
        assert f"through {clocks[0] + 25} MHz" in dialog.plan.text()
    dialog.start_button.click()
    if not readback_ok:
        # A driver capability disappearing must not erase the requested clock from the receipt check.
        card["boundary_core_max_mhz"] = None
        card[clock_key] = clocks[0] + 25
    qtbot.waitUntil(lambda: dialog.process is None)
    args = dialog.output.toPlainText().splitlines()[0].split()
    opts = ["--amd-core-boost-mhz", "25"] if boost else []
    assert args == ["--amd-auto-uv", card["pci_bus_id"], *opts, "--amd-profile", profile, "--amd-verify", "both"]
    dialog.copy_button.click()
    report = QApplication.clipboard().text()
    assert "60.0 FPS at 140.0 W" in report and "62.0 FPS at 140.0 W" in report
    setting = "voltage offsets" if six else "calibration references"
    if boost:
        setting += " and core clock"
        assert ("core offset +0 MHz" if six else "core ceiling 2516 MHz") in report
    assert f"Starting {setting} {'restored' if readback_ok else 'could not be confirmed'}." in report


def test_chained_result_reports_the_calibration_stage():
    base = {"verified_offset_mv": -10, "verification": "both", "profile": "efficiency"}
    plain = _verified_result(base, vram_requested=False)
    assert "\n" not in plain
    refs = [743.75, 850, 950, 1050, 1200]
    stage = {"measured_profiles": {"efficiency": {"references_mv": refs, "stock_fallback": False}}}
    assert _verified_result({**base, "calibration": stage}, vram_requested=False) == (
        plain + "\nFive-point calibration on top: Efficiency references "
        "743.75, 850, 950, 1050, 1200 mV (temporary; restored after the scan)."
    )
    fallback: dict = {"measured_profiles": {"efficiency": {"references_mv": refs, "stock_fallback": True}}}
    assert "no measured gain" in _verified_result({**base, "calibration": fallback}, vram_requested=False)
    fallback["reference_dose_response"] = [
        {"probes": [{"matched_vddgfx_change_mv": delta}]} for delta in (None, None, 0.0, -6.25, None)
    ]
    assert "2 of 5 references" in _verified_result({**base, "calibration": fallback}, vram_requested=False)
    failed = {**base, "calibration": {"error": "OpenCL failed"}}
    assert _verified_result(failed, vram_requested=False).endswith("Five-point calibration: OpenCL failed")


def test_check_summary_lists_every_problem_or_confirms_readiness():
    output = "Build: x\nReady: Quake II RTX: installed\nProblem: OpenCL: missing\nProblem: Vulkan: no ray tracing\n"
    assert _check_summary(output, 0) == "Fix before scanning:\n• OpenCL: missing\n• Vulkan: no ray tracing"
    assert _check_summary("Ready: OpenCL: ok\n", 0).startswith("Ready to scan")
    assert "exit code 1" in _check_summary("error: daemon socket not found\n", 1)


def test_check_requirements_runs_the_read_only_plan(qtbot, monkeypatch, tmp_path, status_socket):
    child = tmp_path / "pburn-cli"
    child.write_text(
        f"#!{sys.executable}\nimport sys\nprint(' '.join(sys.argv[1:]))\nprint('Problem: OpenCL: missing')\n"
    )
    child.chmod(0o755)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "pburn")])
    dialog = RadeonScanDialog(None, status_socket, has_nvidia=False)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.cards.setCurrentIndex(1)
    assert dialog.check_button.isEnabled()
    dialog.check_button.click()
    qtbot.waitUntil(lambda: dialog.process is None)
    assert dialog.output.toPlainText().startswith("--amd-plan 0001:03:00.0")
    assert dialog.outcome_label.text() == "Fix before scanning:\n• OpenCL: missing"
    assert dialog.start_button.isEnabled() and dialog.check_button.isEnabled()
