import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

import stability.q2rtx.radeon as radeon_check
import stability.q2rtx.runtime as q2
from stability.q2rtx.models import Q2RTXStabilityConfig, StabilityTestError

BDF = "0001:2b:00.0"
UUID = "00112233-4455-6677-8899-aabbccddeeff"
HEX = UUID.replace("-", "")
OTHER = "0123456789abcdef0123456789abcdef"


def device(index, domain, *, uuid=UUID, vendor=0x1002):
    return f"""
GPU{index}:
VkPhysicalDeviceProperties:
---------------------------
    vendorID = {vendor:#x}
VkPhysicalDevicePCIBusInfoPropertiesEXT:
----------------------------------------
    pciDomain = {domain}
    pciBus = 43
    pciDevice = 0
    pciFunction = 0

VkPhysicalDeviceIDProperties:
-----------------------------
    deviceUUID = {uuid}
"""


def test_vulkan_selection_matches_exact_domain_and_rejects_non_unique_uuids():
    assert radeon_check._vulkan_uuid(device(0, 0, uuid=OTHER) + device(1, 1), BDF) == HEX
    for report in (
        device(0, 1) + device(1, 0),  # same UUID across different physical devices
        device(0, 1) + device(1, 1, uuid=OTHER),  # ambiguous ICD mapping
        device(0, 1, vendor=0x10DE), device(0, 0),
        device(0, 1).replace("VkPhysicalDevicePCIBusInfoPropertiesEXT", "Unknown"),
        device(0, 1, uuid="0" * 32),
    ):
        with pytest.raises(StabilityTestError, match="cannot identify"):
            radeon_check._vulkan_uuid(report, BDF)


def test_vulkan_driver_summary_names_only_the_selected_pci_device(monkeypatch):
    driver = """
VkPhysicalDeviceDriverProperties:
---------------------------------
    driverName = radv
    driverInfo = Mesa 25.2.1
    apiVersion = 1.4.318
    deviceName = AMD Radeon RX 6600 XT (RADV NAVI23)
"""
    report = device(0, 0, uuid=OTHER) + device(1, 1) + driver
    assert radeon_check.vulkan_driver(report, BDF) == (
        "deviceName AMD Radeon RX 6600 XT (RADV NAVI23), driverName radv, "
        "driverInfo Mesa 25.2.1, apiVersion 1.4.318"
    )
    assert radeon_check.vulkan_driver(device(0, 0), BDF) is None

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("vulkaninfo")

    monkeypatch.setattr(radeon_check.subprocess, "run", missing)
    assert radeon_check.radeon_vulkan_driver(BDF).startswith("unavailable")


@pytest.mark.parametrize("pins,success", [([HEX], True), ([], False), ([OTHER], False), ([HEX, OTHER], False)])
def test_pinned_runtime_uses_renderer_stdout_and_ignores_nvidia_ordinal(tmp_path, monkeypatch, pins, success):
    def unexpected(*_args):
        pytest.fail("NVIDIA ordinal path used for PCI-qualified Vulkan workload")

    monkeypatch.setattr(q2, "DaemonGpuClient", unexpected)
    monkeypatch.setattr(q2, "_query_selected_nvidia_gpu", unexpected)
    monkeypatch.setattr(q2, "_prepare_q2rtx_subprocess_env", lambda env: (env, {}, None))
    # Exercise the actual child's stdout and event pipe (bench event-fd is appended by the runner).
    script = """
import json, os, sys
assert os.environ['Q2RTX_TARGET_UUID'] == sys.argv[1]
assert '__VK_LAYER_NV_optimus' not in os.environ
for pin in json.loads(sys.argv[2]):
    print(f'Q2RTX_TARGET_UUID {pin} pinned physical device 0', flush=True)
fd = int(sys.argv[sys.argv.index("bench_event_fd") + 1])
os.write(fd, b'{"event":"done"}\\n')
"""
    run = q2._run_benchmark_process(
        config=Q2RTXStabilityConfig(vulkan_device_uuid=HEX, poll_interval_s=0.01, duration_s=1),
        command=[sys.executable, "-c", script, HEX, json.dumps(pins)], workdir=tmp_path,
        log_path=tmp_path / "bench.log", section_name="test", workload_name="demo", runtime_env=dict(os.environ, __VK_LAYER_NV_optimus='NVIDIA_only'),
    )
    assert run.exit_reason == ("completed" if success else "benchmark-target-uuid-unconfirmed")


def test_missing_vulkaninfo_refuses_q2rtx_before_install_or_launch(monkeypatch):
    def missing(*_, **kwargs):
        raise FileNotFoundError("vulkaninfo")

    monkeypatch.setattr(subprocess, "run", missing)
    monkeypatch.setattr(radeon_check, "_managed_assets_ready", lambda: pytest.fail("asset lookup before identity"))
    with pytest.raises(StabilityTestError, match="vulkan-tools"):
        radeon_check.check_amd_q2rtx(BDF, 1)


def test_installs_only_missing_assets_and_requires_complete_measured_run(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(stdout=device(0, 1)))
    checks = iter((False, True, True))
    monkeypatch.setattr(radeon_check, "_managed_assets_ready", lambda: next(checks))
    installed = []
    monkeypatch.setattr(radeon_check, "install_latest_q2rtx", lambda **kwargs: installed.append(kwargs))
    summary = SimpleNamespace(render_frames=69, measured_s=2.1, fps_avg=32.9)
    def run(config):
        assert config.log_dir.name == f"radeon-{BDF}"
        assert config.vulkan_device_uuid == HEX and config.duration_s == 2 and config.companion_command is None
        return SimpleNamespace(success=True, benchmark_summary=summary, log_path="renderer.log", pinned_device_lost_during_measurement=False)
    monkeypatch.setattr(radeon_check, "run_q2rtx_stability_test", run)
    assert radeon_check.check_amd_q2rtx(BDF, 2)
    assert installed == [{"show_progress": False, "clear_logs": False}]
    captured = capsys.readouterr()
    assert captured.out == "" and BDF in captured.err and "69 rendered frames" in captured.err
    summary.measured_s = 0.2
    with pytest.raises(StabilityTestError, match="only"):
        radeon_check.check_amd_q2rtx(BDF, 2)


def test_unavailable_rt_api_reports_selected_device_failure(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(stdout=device(0, 1)))
    monkeypatch.setattr(radeon_check, "_managed_assets_ready", lambda: True)
    failed = SimpleNamespace(
        success=False, pinned_device_lost_during_measurement=False, reason="fatal-q2rtx-output", benchmark_summary=None, log_path="renderer.log",
        output_tail=[f"Q2RTX_TARGET_UUID {HEX} does not support a ray tracing API."],
    )
    monkeypatch.setattr(radeon_check, "run_q2rtx_stability_test", lambda _config: failed)
    with pytest.raises(StabilityTestError, match="no usable ray-tracing API"):
        radeon_check.check_amd_q2rtx(BDF, 1)


@pytest.mark.parametrize(("pin", "phase", "diagnostic", "lost"), [
    (HEX, "measure", "VK_ERROR_DEVICE_LOST", True),
    (HEX, "measure", "Device lost!", True),
    (HEX, "startup", "VK_ERROR_DEVICE_LOST", False),
    (OTHER, "measure", "VK_ERROR_DEVICE_LOST", False),
    ("", "measure", "VK_ERROR_DEVICE_LOST", False),
    (HEX, "done", "VK_ERROR_DEVICE_LOST", False),
    (HEX, "measure", "Missing shader", False),
])
def test_only_measured_pinned_device_loss_bounds_amd_scan(tmp_path, monkeypatch, pin, phase, diagnostic, lost):
    from auto_uv.amd_sweep import run_amd_scan
    from stability.amd_opencl import AmdWorkloadInterrupted

    renderer = tmp_path / "renderer"
    renderer.write_text(f"""#!{sys.executable}
import json, os, sys
fd = int(sys.argv[sys.argv.index("bench_event_fd") + 1])
def event(**payload):
    os.write(fd, (json.dumps(payload) + "\\n").encode())
event(event="start")
if {bool(pin)!r}:
    print("Q2RTX_TARGET_UUID {pin} pinned physical device 0", flush=True)
if {phase!r} in ("measure", "done"):
    event(event="phase", name="measure_start", elapsed_ms=500)
if {phase!r} == "done":
    event(event="done")
if {diagnostic!r} == "Device lost!":
    print("Device lost!", flush=True)
else:
    event(event="fatal", message={diagnostic!r})
sys.exit(1)
""")
    renderer.chmod(0o755)
    result = q2._run_benchmark_session(
        config=Q2RTXStabilityConfig(vulkan_device_uuid=HEX, poll_interval_s=0.01, duration_s=1),
        executable_path=renderer, workdir=tmp_path, workload_name="demo", demo_path=None,
        log_path=tmp_path / "render.log", runtime_env=dict(os.environ),
    )
    assert not result.success and result.pinned_device_lost_during_measurement is lost
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: SimpleNamespace(stdout=device(0, 1)))
    monkeypatch.setattr(radeon_check, "_managed_assets_ready", lambda: True)
    monkeypatch.setattr(radeon_check, "run_q2rtx_stability_test", lambda _config: result)
    writes = [-5]
    with pytest.raises(AmdWorkloadInterrupted if lost else StabilityTestError):
        run_amd_scan(
            BDF, board_id="test-board", voltage_range_mv=(-40, 0), mode="efficiency",
            read_offset=lambda: writes[-1], write_offset=writes.append, stress=lambda *_args: True,
            graphics_check=lambda bdf, sec: sec == 1 or radeon_check.check_amd_q2rtx(bdf, sec),
            journal_dir=tmp_path,
        )
    assert writes[-1] == -5
    journal, = tmp_path.glob("*.json")
    assert json.loads(journal.read_text()) == {"in_progress_mv": None, "limit_mv": -20 if lost else None}


def test_radeon_benchmark_leaves_shutdown_time_after_the_measured_interval(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        radeon_check.subprocess, "run", lambda *_a, **_k: SimpleNamespace(stdout=device(0, 1))
    )
    monkeypatch.setattr(radeon_check, "_managed_assets_ready", lambda: True)

    def capture(config):
        seen["timeout"] = config.single_pass_timeout_s
        raise StabilityTestError("stop")

    monkeypatch.setattr(radeon_check, "run_q2rtx_stability_test", capture)
    with pytest.raises(StabilityTestError):
        radeon_check.benchmark_amd_q2rtx(BDF, 120)
    # The 120 s final check must not time out at exactly its own duration.
    assert seen["timeout"] >= 180


def test_vulkan_check_needs_vulkaninfo_and_ray_tracing(monkeypatch):
    def missing():
        raise FileNotFoundError("vulkaninfo")

    monkeypatch.setattr(radeon_check, "_vulkaninfo", missing)
    passed, line = radeon_check.radeon_vulkan_check(BDF)
    assert not passed and "vulkan-tools" in line
    reports = [device(0, 1)]
    monkeypatch.setattr(radeon_check, "_vulkaninfo", lambda: reports[-1])
    passed, line = radeon_check.radeon_vulkan_check(BDF)
    assert not passed and "ray tracing" in line
    reports.append(reports[0] + "\nDevice Extensions: count = 1\n\tVK_KHR_ray_query : extension revision 1\n")
    passed, line = radeon_check.radeon_vulkan_check(BDF)
    assert passed and "ray tracing available" in line
