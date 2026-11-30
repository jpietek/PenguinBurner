import re
import subprocess
import threading
from pathlib import Path
from queue import Queue
from unittest.mock import patch

import pytest

from runtime.support import amd_scan_diagnostics as diagnostics
from stability import amd_opencl

PCI = "0000:03:00.0"


def test_private_report_contains_timestamped_samples_from_selected_pci(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(diagnostics, "default_user_config_dir", lambda: tmp_path)
    root = tmp_path / "pci"
    monkeypatch.setattr(diagnostics, "_PCI_DEVICES", root)
    device = root / PCI
    hwmon = device / "hwmon/hwmon4"
    hwmon.mkdir(parents=True)
    (device / "vendor").write_text("0x1002\n")
    (device / "unique_id").write_text("SECRET-BOARD-ID")
    (device / "gpu_busy_percent").write_text("99")
    for name, value in {
        "name": "amdgpu",
        "freq1_input": "2411000000",
        "freq2_input": "1030000000",
        "in0_input": "975",
        "temp1_input": "59000",
        "power1_average": "115500000",
    }.items():
        (hwmon / name).write_text(value)
    (device / "pp_dpm_sclk").write_text("0: 500Mhz\n1: 2300Mhz *\n")
    monkeypatch.setattr(diagnostics, "_SAMPLE_INTERVAL_S", 0.02)
    seen = threading.Event()
    resampled = threading.Event()
    with diagnostics.amd_scan_diagnostics() as report:
        log = report.log

        def observed(message):
            log(message)
            if message.startswith("Telemetry "):
                seen.set()
            if "2422 MHz" in message:
                resampled.set()

        with patch.object(report, "log", observed), report.monitor(PCI):
            assert seen.wait(3)
            retired = root / "detached"
            device.rename(retired)
            device.mkdir()
            (device / "vendor").write_text("0x1002")
            (device / "pp_dpm_sclk").write_text("1: 1111Mhz *")
            hwmon = retired / "hwmon/hwmon4"
            (hwmon / "freq1_input").write_text("2422000000")
            assert resampled.wait(3)
            report.log("Workload OK")
        path = report.path
    assert path is not None
    data = path.read_text()
    assert data == capsys.readouterr().err
    assert path.parent == tmp_path / "debug-logs"
    assert path.stat().st_mode & 0o777 == 0o600
    assert (
        "2411 MHz" in data
        and "VRAM 1030 MHz" in data
        and "975 mV" in data
        and "115.5 W" in data
        and "59 °C" in data
        and "99%" in data
    )
    assert "SECRET-BOARD-ID" not in data and "2300" not in data and "1111" not in data
    assert all(
        re.match(r"^\d{4}-\d{2}-\d{2}T[^ ]+\+00:00 ", line)
        for line in data.splitlines()
    )
    assert "Workload OK" in data and "completed" in data
    (hwmon / "freq1_input").unlink()
    assert "active DPM clock 2300 MHz" in diagnostics._sensor_sample(retired)
    with diagnostics.amd_scan_diagnostics() as another:
        assert another.path != path


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (
            RuntimeError("firmware readback failed"),
            "Radeon scan failed (RuntimeError): firmware readback failed",
        ),
        (KeyboardInterrupt(), "Radeon scan cancelled"),
    ],
)
def test_failure_survives_and_propagates(tmp_path, monkeypatch, error, detail):
    monkeypatch.setattr(diagnostics, "default_user_config_dir", lambda: tmp_path)
    with pytest.raises(type(error)), diagnostics.amd_scan_diagnostics() as report:
        report.log("Acquiring scan lease")
        raise error
    assert report.path is not None
    saved = report.path.read_text()
    assert (
        "Acquiring scan lease" in saved and detail in saved and "completed" not in saved
    )


def test_unreadable_sensor_and_log_directory_degrade_to_stderr(
    tmp_path, monkeypatch, capsys
):
    obstructed = tmp_path / "not-a-directory"
    obstructed.touch()
    monkeypatch.setattr(diagnostics, "default_user_config_dir", lambda: obstructed)
    with patch.object(Path, "read_text", side_effect=PermissionError()):
        assert "unavailable" in diagnostics._sensor_sample(tmp_path / PCI)
    with diagnostics.amd_scan_diagnostics() as report:
        assert report.path is None
        report.log("Continuing")
    stderr = capsys.readouterr().err
    assert "Could not open" in stderr and "Continuing" in stderr


def test_opencl_report_only_collects_worker_diagnostics(monkeypatch):
    lines = []

    def worker(command, **_kwargs):
        assert "--diagnostics" in command
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=f"ICD unrelated output\nOpenCL PCI {PCI}: 41 CPU-verified dispatches in 60.03s\n",
            stderr="",
        )

    monkeypatch.setattr(amd_opencl.subprocess, "run", worker)
    assert amd_opencl.check_amd_opencl(PCI, 60, log=lines.append)
    assert lines == [f"OpenCL PCI {PCI}: 41 CPU-verified dispatches in 60.03s"]


def test_opencl_watchdog_preserves_worker_identity_on_timeout(monkeypatch):
    line = f"OpenCL PCI {PCI}: device gfx1032, driver Mesa"

    def timeout(command, **_kwargs):
        raise subprocess.TimeoutExpired(
            command, timeout=31, output=(line + "\n").encode()
        )

    monkeypatch.setattr(amd_opencl.subprocess, "run", timeout)
    logged = []
    with pytest.raises(amd_opencl.AmdWorkloadInterrupted):
        amd_opencl.check_amd_opencl(PCI, 1, log=logged.append)
    assert logged == [line]


@pytest.fixture
def region_device(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "_PCI_DEVICES", tmp_path)
    device = tmp_path / PCI
    sensors = device / "hwmon/hwmon2"
    sensors.mkdir(parents=True)
    (device / "vendor").write_text("0x1002")
    (device / "gpu_busy_percent").write_text("97")
    for key, value in {
        "name": "amdgpu",
        "in0_label": "vddgfx",
        "in0_input": "755",
        "freq1_input": "2250000000",
        "temp1_input": "58000",
        "power1_input": "100000000",
    }.items():
        (sensors / key).write_text(value)
    return device, sensors


REGION_REFS = (750.0, 850.0, 950.0, 1050.0, 1200.0)


@pytest.mark.parametrize("references", [REGION_REFS, None], ids=["five-references", "six-boundaries"])
def test_region_meter_pairs_exact_board_samples_only_within_render(
    region_device, monkeypatch, references
):
    device, sensors = region_device
    now = [0.0]
    (sensors / "power1_cap").write_text("120000000")
    (sensors / "fan1_input").write_text("1530")
    monkeypatch.setattr(diagnostics, "monotonic", lambda: now[0])
    logs = Queue()
    with diagnostics.radeon_region_meter(PCI, references, log=logs.put) as meter:
        meter.progress({"benchmark_phase": "warmup"})
        moved = device.with_name("detached")
        device.rename(moved)
        device.mkdir()
        sensors = moved / "hwmon" / sensors.name
        for i in range(10):
            now[0] = float(i)
            if i == 3:
                (sensors / "in0_input").write_text("945")
                (sensors / "power1_average").write_text("120000000")
            if i == 7:
                (sensors / "freq1_input").unlink()
            if i == 8:
                (sensors / "freq1_input").write_text("2400000000")
            meter.progress({"benchmark_phase": "measure", "net_elapsed_s": i})
            message = logs.get(timeout=2)
            assert (
                PCI in message
                and f"render_s={i:.3f}" in message
                and "load_pct=97" in message
                and "power_cap_w=120" in message
                and "fan_rpm=1530" in message
                and f"power_source={'power1_input' if i < 3 else 'power1_average'}" in message
            )
            assert f"paired={i != 7}" in message
        meter.progress({"benchmark_phase": "done"})
    result = meter.result(64.25, 10.0)
    assert result["avg_fps"] == 64.25 and result["sample_count"] == 8
    assert result["avg_power_w"] == 112.5 and result["temperature_c"] == 58
    with pytest.raises(RuntimeError, match="8 of 60"):
        meter.result(64.25, 60)
    with pytest.raises(RuntimeError, match="positive measured FPS"):
        meter.result(float("nan"), 10)
    if references is None:
        assert result["avg_voltage_mv"] == 873.75 and result["avg_clock_mhz"] == 2268.75
        assert result["power_cap_w"] == 120 and result["cap_residency_fraction"] == 5 / 8
        assert result["clock_residency_100mhz_bins_s"] == {2200: 7, 2400: 1}
        assert "regions" not in result
        return
    assert [r["sample_count"] for r in result["regions"]] == [3, 0, 5, 0, 0]
    first, empty, third = result["regions"][:3]
    assert (first["avg_voltage_mv"], first["avg_clock_mhz"], first["avg_power_w"]) == (
        755,
        2250,
        100,
    )
    assert empty["avg_clock_mhz"] is None and empty["avg_power_w"] is None
    assert (third["avg_voltage_mv"], third["avg_clock_mhz"], third["avg_power_w"]) == (
        945,
        2280,
        120,
    )


@pytest.mark.parametrize("changed_cap", [121.0, None])
def test_boundary_summary_withholds_residency_for_changing_or_missing_cap(changed_cap):
    meter = diagnostics.RadeonRegionMeter(None, lambda _line: None)
    meter._samples = [
        (float(i), diagnostics._RegionSample(950, 2200, 120, 63, 120.0 if i < 4 else changed_cap))
        for i in range(5)
    ]
    report = meter.result(60, 5)
    assert "power_cap_w" not in report and "cap_residency_fraction" not in report


def test_region_meter_stalled_read_never_holds_render_loop_or_teardown(
    region_device, monkeypatch
):
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    logged = []

    def stalled(device, hwmon):
        entered.set()
        release.wait(5)
        try:
            # The worker must still own its original PCI directory descriptor after teardown.
            assert (device / "vendor").read_text() == "0x1002"
        finally:
            exited.set()
        return diagnostics._RegionSample(950, 2200, 110, 63), "delayed"

    monkeypatch.setattr(diagnostics, "_region_sample", stalled)
    try:
        with diagnostics.radeon_region_meter(
            PCI, REGION_REFS, log=logged.append
        ) as meter:
            meter.progress({"benchmark_phase": "warmup"})
            assert not entered.wait(0.05)
            meter.progress({"benchmark_phase": "measure", "net_elapsed_s": 0})
            assert entered.wait(1)
            for i in range(1, 60):
                meter.progress({"benchmark_phase": "measure", "net_elapsed_s": i})
        # The reader is still blocked even though every progress callback and cleanup returned.
        assert not exited.is_set()
        with pytest.raises(RuntimeError, match="0 of 60"):
            meter.result(44, 60)
    finally:
        release.set()
    assert exited.wait(1) and not logged


def test_region_meter_rejects_wrong_pci_vendor_or_bad_voltage_channel(region_device):
    device, sensors = region_device
    (device / "vendor").write_text("0x10de")
    with (
        pytest.raises(RuntimeError, match="no longer present"),
        diagnostics.radeon_region_meter(PCI, REGION_REFS, log=print),
    ):
        pytest.fail("Expected a Radeon adapter")
    (device / "vendor").write_text("0x1002")
    (sensors / "in0_label").write_text("vddnb")
    logs = Queue()
    with diagnostics.radeon_region_meter(PCI, REGION_REFS, log=logs.put) as meter:
        meter.progress({"benchmark_phase": "measure", "net_elapsed_s": 1})
        assert "paired=False" in logs.get(timeout=2)
    with pytest.raises(RuntimeError, match="0 of 10"):
        meter.result(48, 10)


def test_region_meter_rejects_sensor_reads_spanning_two_operating_points(
    region_device, monkeypatch
):
    now = [0.0]
    monkeypatch.setattr(diagnostics, "monotonic", lambda: now[0])
    original = diagnostics._region_sample

    def slow(device, hwmon):
        sample = original(device, hwmon)
        now[0] += 1.5
        return sample

    monkeypatch.setattr(diagnostics, "_region_sample", slow)
    logs = Queue()
    with diagnostics.radeon_region_meter(PCI, REGION_REFS, log=logs.put) as meter:
        for elapsed in range(0, 10, 2):
            now[0] = elapsed
            meter.progress({"benchmark_phase": "measure", "net_elapsed_s": elapsed})
            message = logs.get(timeout=2)
            assert "power_w=100.0" in message and "paired=False" in message
    with pytest.raises(RuntimeError, match="0 of 10"):
        meter.result(60, 10)
