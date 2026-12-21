import json
import signal
from functools import partial
from types import SimpleNamespace

import pytest

from cli import amd, entry
from runtime import daemon_client
from runtime.support import amd_scan_diagnostics

PCI = "0001:04:00.0"
START = {"offset_mv": -5, "sclk_max_mhz": 2450, "mclk_max_mhz": 1000}


def run(*args):
    return entry.dispatch_cli(
        program_file="pburn-cli",
        argv=list(args),
        main_callback=lambda *a, **kw: pytest.fail("entered NVIDIA route"),
    )


class Radeon:
    def __init__(self):
        self.card = dict(
            START,
            name="Radeon RX 6600 XT",
            pci_bus_id=PCI,
            board_id="private-board-identity",
            min_offset_mv=-30,
            max_offset_mv=0,
            can_set_offset=True,
            offset_range_source="navi23-experimental",
            sclk_limit_max_mhz=2520,
            mclk_limit_max_mhz=1060,
        )
        self.requests = []
        self.daemon = {"version": "0.9.0+amd", "build": "test", "protocol_major": 2, "capabilities": ["amd-offset-scan-v1", "amd-reference-offset-v1"]}
        self.workloads = []
        self.checks = [(True, "OpenCL: device found"), (True, "Vulkan: radv, ray tracing available")]
        self.lease_active = False
        self.lease_start = {}

    def request(self, req, **_kwargs):
        if req["method"] == "status":
            # Read-only diagnostics header; not part of the scan's request log.
            return self.daemon
        self.requests.append(req.copy())
        if req["method"] == "amd_status":
            return {"cards": [self.card.copy()], "lact_active": False}
        assert req["pci_bus_id"] == PCI
        if req["method"] == "amd_release_offset":
            assert self.lease_active, "duplicate release"
            self.lease_active = False
            self.card.update(self.lease_start)
        else:
            if not self.lease_active:
                self.lease_start = {k: self.card[k] for k in (*START, "sclk_offset_mhz") if k in self.card}
            assert req["method"] == "amd_set_offset" and req["temporary"] is True
            assert req["expected_offset_mv"] == self.card["offset_mv"]
            changes = {"offset_mv": req["offset_mv"]}
            for key in ("sclk_max_mhz", "mclk_max_mhz", "sclk_offset_mhz"):
                if "target_" + key in req:
                    if req["expected_" + key] != self.card[key]:
                        raise RuntimeError(f"{key} changed since last read")
                    changes[key] = req["target_" + key]
            self.lease_active = True
            self.card.update(changes)
        return {key: self.card[key] for key in self.lease_start}

    def workload(self, kind, pci, seconds, *, log):
        assert pci == PCI
        self.workloads.append((kind, seconds, *(self.card[k] for k in START)))
        log(f"{kind} checked {pci} for {seconds}s")
        return True

    def assert_released(self):
        writes = [req for req in self.requests if req["method"] != "amd_status"]
        release = {"method": "amd_release_offset", "pci_bus_id": PCI}
        assert writes[-1] == release and writes.count(release) == 1
        assert not self.lease_active
        assert {k: self.card[k] for k in self.lease_start} == self.lease_start


@pytest.fixture(autouse=True)
def config_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("PENGUIN_BURNER_HOME", str(tmp_path))
    return tmp_path / ".config/PenguinBurner"


@pytest.fixture
def radeon(monkeypatch):
    board = Radeon()
    monkeypatch.setattr(daemon_client, "daemon_payload_request", board.request)
    monkeypatch.setattr(amd, "check_amd_opencl", partial(board.workload, "OpenCL"))
    monkeypatch.setattr(amd, "check_amd_q2rtx", partial(board.workload, "Q2RTX"))
    monkeypatch.setattr(amd, "radeon_vulkan_driver", lambda _pci: "driverName radv, driverInfo Mesa 25.2.1")
    monkeypatch.setattr(amd, "radeon_workload_checks", lambda _pci: board.checks)
    monkeypatch.setattr(
        amd_scan_diagnostics, "_daemon_journal", lambda _since: ["Daemon journal: lease restored"]
    )
    return board


def test_status_and_plans_are_private_and_read_only(radeon, config_dir, capsys):
    assert run("--amd-status") == 0
    public = json.loads(capsys.readouterr().out)["cards"][0]
    assert public == {k: v for k, v in radeon.card.items() if k != "board_id"}
    assert run("--amd-plan", "--amd-profile", "performance", "--amd-vram-max") == 0
    plan = capsys.readouterr().out
    assert "2450 → 2520 MHz" in plan and "1000 → 1060 MHz" in plan and "Q2RTX" in plan
    assert run("--amd-plan", "--amd-step-mv", "1", "--amd-floor-mv", "-8") == 0
    assert "steps from 0 down to -8 mV" in capsys.readouterr().out
    assert {q["method"] for q in radeon.requests} == {"amd_status"}
    assert not config_dir.exists()


@pytest.mark.parametrize(
    "unsupported",
    [
        {"sclk_limit_max_mhz": None},
        {"mclk_limit_max_mhz": None},
        {"can_set_offset": False, "reason": "OverDrive unavailable"},
    ],
)
def test_unsupported_controls_fail_before_any_write(radeon, unsupported, capsys):
    radeon.card.update(unsupported)
    assert (
        run("--amd-auto-uv", PCI, "--amd-profile", "performance", "--amd-vram-max") == 1
    )
    assert {q["method"] for q in radeon.requests} == {"amd_status"}
    assert not radeon.workloads
    assert "error:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ("--amd-floor-mv", "-50"),
        ("--amd-core-boost-mhz", "71"),
        ("--amd-vram-boost-mhz", "61"),
        ("--amd-profile", "efficiency", "--amd-vram-max"),
    ],
)
def test_invalid_scan_limits_never_write(radeon, args):
    assert run("--amd-auto-uv", PCI, *args) == 1
    assert {q["method"] for q in radeon.requests} == {"amd_status"}


def test_wrong_or_ambiguous_pci_cannot_start(radeon, monkeypatch, capsys):
    assert run("--amd-auto-uv", "0000:04:00.0") == 1
    assert {q["method"] for q in radeon.requests} == {"amd_status"}
    monkeypatch.setattr(
        amd,
        "amd_status",
        lambda: {"cards": [radeon.card, dict(radeon.card, pci_bus_id="0000:04:00.0")]},
    )
    assert run("--amd-auto-uv") == 1
    assert "Specify a full PCI address" in capsys.readouterr().err
    assert not radeon.workloads


@pytest.mark.parametrize(
    "args",
    [("--amd-status", "--restore-stock"), ("--amd-auto-uv", "--amd-verify", "opencl")],
)
def test_rejects_mixed_routing_and_single_workload_shortcuts(radeon, args):
    with pytest.raises(SystemExit) as exc:
        run(*args)
    assert exc.value.code == 2
    assert radeon.requests == []


def test_default_efficiency_verifies_voltage_without_clock_writes(
    radeon, config_dir, capsys
):
    assert run("--amd-auto-uv", PCI) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["profile"] == "efficiency" and result["verification"] == "both"
    assert result["verified_offset_mv"] == -10
    assert result["restored_settings"] == {"offset_mv": -5}
    assert [w[:3] for w in radeon.workloads[:3]] == [
        ("OpenCL", 0, -5),
        ("Q2RTX", 1, -5),
        ("OpenCL", 60, -10),  # the first coarse rung of a shallow range; stock is not a rung
    ]
    assert radeon.workloads[-2:] == [
        ("OpenCL", 120, -10, 2450, 1000),
        ("Q2RTX", 120, -10, 2450, 1000),
    ]
    assert not any(key.startswith("target_") for req in radeon.requests for key in req)
    radeon.assert_released()
    (report,) = list((config_dir / "debug-logs").glob("amd-scan-*.log"))
    text = report.read_text()
    for evidence in (
        "Linux ",
        PCI,
        "Daemon request",
        "Daemon applied",
        "OpenCL checked",
        "Q2RTX checked",
        "Daemon release readback",
        "Final result",
        "Build: PenguinBurner",
        "System: ",
        "Daemon: version 0.9.0+amd",
        f"Vulkan {PCI}: driverName radv, driverInfo Mesa 25.2.1",
        "Daemon journal: lease restored",
    ):
        assert evidence in text
    assert "private-board-identity" not in text


@pytest.mark.parametrize(
    ("opts", "core_rungs", "memory_rungs"),
    [
        ((), [2475, 2500, 2520], []),
        (("--amd-vram-max",), [2475, 2500, 2520], [1025, 1050, 1060]),
        (
            ("--amd-core-boost-mhz", "39", "--amd-vram-boost-mhz", "42"),
            [2475, 2489],
            [1025, 1042],
        ),
    ],
)
def test_performance_sweeps_requested_bounds_then_verifies_joint_tuple(
    radeon, opts, core_rungs, memory_rungs, capsys
):
    assert run("--amd-auto-uv", PCI, "--amd-profile", "performance", *opts) == 0
    result = json.loads(capsys.readouterr().out)
    end_core = core_rungs[-1]
    end_mem = memory_rungs[-1] if memory_rungs else 1000
    steps = [
        w[3:]
        for w in radeon.workloads
        if w[:2] == ("OpenCL", 60) and (w[3] > 2450 or w[4] > 1000)
    ]
    assert steps == [(c, 1000) for c in core_rungs] + [
        (end_core, m) for m in memory_rungs
    ]
    finals = [w for w in radeon.workloads if w[1] == 120]
    endpoints = [(2450, 1000), (end_core, 1000)] + (
        [(end_core, end_mem)] if memory_rungs else []
    )
    assert finals == [
        (workload, 120, -10, c, m)
        for c, m in endpoints
        for workload in ("OpenCL", "Q2RTX")
    ]
    assert result["final_sclk_max_mhz"] == end_core
    assert result["final_mclk_max_mhz"] == (end_mem if memory_rungs else None)
    if not memory_rungs:
        assert not any("target_mclk_max_mhz" in req for req in radeon.requests)
    radeon.assert_released()


@pytest.mark.parametrize(
    ("failure", "code"), [("q2rtx", 1), ("cancel", 130), ("write", 1), ("deferred", 1)]
)
def test_vram_stage_restores_all_settings_after_failure(
    radeon, config_dir, monkeypatch, capsys, failure, code
):
    if failure in ("write", "deferred"):
        apply = amd.amd_set_offset

        def fail_write(pci, mv, **options):
            if options.get("target_mclk_max_mhz") == 1042:
                # A partially committed change fails readback. The daemon rolls
                # all three controls back before sending the error to the CLI.
                if failure == "write":
                    radeon.card.update(START)
                else:
                    # Voltage/core received their prior values. VRAM remains
                    # partially committed until the explicit lease release.
                    radeon.card["mclk_max_mhz"] = 1042
                raise RuntimeError("Driver rejected joint commit")
            return apply(pci, mv, **options)

        monkeypatch.setattr(amd, "amd_set_offset", fail_write)
    else:

        def finish(pci, seconds, *, log):
            radeon.workload("Q2RTX", pci, seconds, log=log)
            if seconds == 120 and radeon.card["mclk_max_mhz"] == 1042:
                if failure == "cancel":
                    signal.raise_signal(signal.SIGTERM)
                raise RuntimeError("Q2RTX renderer lost the target device")
            return True

        monkeypatch.setattr(amd, "check_amd_q2rtx", finish)
    assert (
        run(
            "--amd-auto-uv",
            PCI,
            "--amd-profile",
            "performance",
            "--amd-core-boost-mhz",
            "39",
            "--amd-vram-boost-mhz",
            "42",
        )
        == code
    )
    output = capsys.readouterr()
    assert not output.out
    radeon.assert_released()
    (report,) = list((config_dir / "debug-logs").glob("amd-scan-*.log"))
    evidence = report.read_text()
    assert "Daemon release readback" in evidence and "Final result" not in evidence
    assert {
        "write": "Driver rejected joint commit",
        "deferred": "Driver rejected joint commit",
        "q2rtx": "Q2RTX renderer lost",
        "cancel": "scan cancelled",
    }[failure] in evidence
    for path in (config_dir / "amd-scans").glob("*.json"):
        record = json.loads(path.read_text())
        assert all(v is None for k, v in record.items() if k.startswith("in_progress_"))


def rdna4(board, initial=-25):
    board.card.update(
        name="Radeon RX 9070 XT", offset_range_source="driver", min_offset_mv=-50,
        sclk_max_mhz=None, sclk_limit_max_mhz=None, sclk_offset_mhz=initial,
        sclk_offset_min_mhz=-300, sclk_offset_max_mhz=350,
    )


@pytest.mark.parametrize("initial", [-50, 0, 300])
@pytest.mark.parametrize("profile", [(), ("--amd-profile", "efficiency")])
def test_rdna4_voltage_only_keeps_existing_core_offset(radeon, capsys, initial, profile):
    rdna4(radeon, initial)
    assert run("--amd-auto-uv", PCI, *profile) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["final_sclk_offset_mhz"] == initial
    assert report["final_sclk_max_mhz"] is None
    assert report["verified_core_boost_mhz"] == 0
    assert all(not any(k.startswith("target_") for k in req) for req in radeon.requests)
    # The RX 6600 XT calibration stage never chains onto RDNA3/4 cards.
    assert report["calibration"] is None
    assert {req["method"] for req in radeon.requests} <= {
        "amd_status",
        "amd_set_offset",
        "amd_release_offset",
    }
    radeon.assert_released()
    assert run("--amd-plan", PCI, *profile) == 0
    assert "Stage 2" not in capsys.readouterr().out


@pytest.mark.parametrize("initial,delta", [(-25, 30), (0, 50), (300, 30)])
def test_rdna4_performance_uses_signed_rpc_and_measured_lower_finalist(radeon, monkeypatch, capsys, initial, delta):
    rdna4(radeon, initial)
    scores = {initial: 104.0, initial + delta: 101.0, initial + 25: 106.0}
    samples = []

    def benchmark(pci, seconds, *, log):
        assert pci == PCI and seconds == 120
        clock = radeon.card["sclk_offset_mhz"]
        samples.append((clock, radeon.card["offset_mv"]))
        return SimpleNamespace(fps_avg=scores[clock])

    monkeypatch.setattr(amd, "benchmark_amd_q2rtx", benchmark)
    assert run("--amd-auto-uv", PCI, "--amd-core-boost-mhz", str(delta)) == 0
    report = json.loads(capsys.readouterr().out)
    voltage = report["verified_offset_mv"]
    assert samples == [(initial, voltage), (initial + delta, voltage), (initial + 25, voltage)]
    assert report["initial_sclk_offset_mhz"] == initial
    assert report["requested_sclk_offset_mhz"] == initial + delta
    assert report["final_sclk_offset_mhz"] == initial + 25
    assert report["final_sclk_max_mhz"] is None and report["performance_ceiling_mhz"] is None
    assert report["voltage_only_q2rtx_fps"] == 104 and report["verified_q2rtx_fps"] == 106
    assert report["core_q2rtx_trials"] == [
        {"sclk_offset_mhz": initial + delta, "avg_fps": 101.0}, {"sclk_offset_mhz": initial + 25, "avg_fps": 106.0},
    ]
    assert report["restored_settings"] == {"offset_mv": -5, "sclk_offset_mhz": initial}
    assert not any("target_sclk_max_mhz" in req or "target_mclk_max_mhz" in req for req in radeon.requests)
    radeon.assert_released()


@pytest.mark.parametrize("profile,flags", [
    ("performance", ["--amd-vram-max"]), ("performance", ["--amd-vram-boost-mhz", "5"]),
    ("efficiency", ["--amd-core-boost-mhz", "10"]), ("efficiency", ["--amd-vram-max"]),
    ("efficiency", ["--amd-core-boost-mhz", "0"]),
])
def test_rdna4_contradictory_controls_rejected_before_hardware(radeon, profile, flags):
    rdna4(radeon)
    assert run("--amd-auto-uv", PCI, "--amd-profile", profile, *flags) == 1
    assert {q["method"] for q in radeon.requests} == {"amd_status"}


@pytest.mark.parametrize("changes", [
    {"sclk_offset_max_mhz": None}, {"sclk_offset_mhz": 351}, {"sclk_offset_min_mhz": 1000},
    {"sclk_offset_mhz": None}, {"sclk_limit_max_mhz": 2500},
])
def test_invalid_or_ambiguous_signed_limits_do_not_fall_back_to_absolute(radeon, changes):
    rdna4(radeon)
    radeon.card.update(changes)
    assert run("--amd-plan", PCI, "--amd-profile", "performance") == 1
    assert {q["method"] for q in radeon.requests} == {"amd_status"}


@pytest.mark.parametrize("kwargs", [
    {"target_sclk_offset_mhz": 0}, {"expected_sclk_offset_mhz": -25},
    {"target_sclk_offset_mhz": 0, "expected_sclk_offset_mhz": -25, "target_sclk_max_mhz": 2300, "expected_sclk_max_mhz": 2250},
    {"target_sclk_offset_mhz": 0, "expected_sclk_offset_mhz": -25, "target_mclk_max_mhz": 1000, "expected_mclk_max_mhz": 950},
])
def test_signed_socket_arguments_reject_mixed_dialects_and_partial_cas(radeon, kwargs):
    with pytest.raises(ValueError):
        daemon_client.amd_set_offset(PCI, -10, expected_offset_mv=-5, **kwargs)
    assert not radeon.requests


@pytest.fixture
def rx6600xt(radeon, monkeypatch):
    radeon.card.update(
        device_id="0x73ff", device_revision="0xc1", min_offset_mv=-110,
        calibration_references_mv=[750, 850, 950, 1050, 1200], can_test_references=True
    )
    calls = []

    def measure(pci, seconds, *, log):
        radeon.workload("measured Q2RTX", pci, seconds, log=log)
        mv = radeon.card["offset_mv"]
        return {"avg_fps": 60, "avg_clock_mhz": 2500, "avg_power_w": 140 + mv / 10, "avg_voltage_mv": 1100 + mv}

    monkeypatch.setattr(amd, "_measure_voltage", measure)

    def calibrate(card, diag, *, lact_active, global_offset_mv=None, per_reference=True, **_kwargs):
        assert per_reference
        # Stage 2 starts only after the global lease restored the card.
        assert not radeon.lease_active and card["offset_mv"] == START["offset_mv"]
        calls.append((diag is None, global_offset_mv))
        if radeon.calibration_error:
            raise RuntimeError(radeon.calibration_error)
        return None if diag is None else {"held_global_offset_mv": global_offset_mv}

    radeon.calibration_error = None
    monkeypatch.setattr(amd, "calibrate_references", calibrate)
    return radeon, calls


def test_rx6600xt_fine_tunes_calibration_on_the_verified_global_offset(rx6600xt, capsys):
    radeon, calls = rx6600xt
    assert run("--amd-auto-uv", PCI) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["verified_offset_mv"] == -110
    assert result["calibration"] == {"held_global_offset_mv": -110}
    assert result["tested_offsets_mv"] == list(range(-5, -111, -5))
    assert result["voltage_search_stop"] == "scan floor reached"
    assert result["stock_q2rtx"]["avg_power_w"] == 140
    assert result["verified_voltage_q2rtx"]["avg_power_w"] == 129
    timings = [(5, 10)] * 6 + [(10, 20)] * 6 + [(15, 30)] * 10
    expected = [
        (load, seconds, -5 * index)
        for index, (compute, render) in enumerate(timings, start=1)
        for load, seconds in (("OpenCL", compute), ("Q2RTX", render))
    ]
    assert [row[:3] for row in radeon.workloads] == [
        ("OpenCL", 0, -5), ("Q2RTX", 1, -5), ("measured Q2RTX", 120, 0),
        *expected, ("OpenCL", 120, -110), ("measured Q2RTX", 120, -110)
    ]
    assert calls == [(False, -110)]
    radeon.assert_released()


def test_rx6600xt_performance_reports_sustained_clocks_after_restore(rx6600xt, monkeypatch, capsys, config_dir):
    board, calls = rx6600xt

    def measure(pci, seconds, *, log):
        board.workload("measured Q2RTX", pci, seconds, log=log)
        raised = board.card["sclk_max_mhz"] > START["sclk_max_mhz"]
        return dict(avg_fps=62 if raised else 60, avg_voltage_mv=1100 + board.card["offset_mv"],
                    avg_clock_mhz=2420 if raised else 2400, avg_power_w=135, measured_s=seconds,
                    temperature_c=65, power_cap_w=145)

    monkeypatch.setattr(amd, "_measure_voltage", measure)
    assert run("--amd-auto-uv", "--amd-profile", "performance", "--amd-core-boost-mhz", "50") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["verified_core_boost_mhz"] == 25
    assert result["performance_q2rtx"]["avg_clock_mhz"] == 2420
    assert "2420 MHz" in amd.amd_sweep.voltage_ladder_summary(result)
    assert calls == [(False, -110)]
    board.assert_released()
    report = config_dir / "debug-logs" / result["html_report"]
    assert report.stat().st_mode & 0o777 == 0o600
    doc = report.read_text()
    assert "2420.0" in doc and "+20.0" in doc and "Clock trials" in doc
    assert PCI not in doc and board.card["board_id"] not in doc


def test_html_write_failure_keeps_verified_result(rx6600xt, monkeypatch, capsys):
    def unavailable(_path):
        raise OSError("no space left")

    monkeypatch.setattr(amd, "write_scan_report", unavailable)
    assert run("--amd-auto-uv") == 0
    output = capsys.readouterr()
    assert "HTML report unavailable" in output.err
    assert json.loads(output.out)["verified_offset_mv"] == -110
    rx6600xt[0].assert_released()


def test_skip_flag_or_failed_stage_keeps_the_global_result(rx6600xt, capsys):
    radeon, calls = rx6600xt
    assert run("--amd-auto-uv", PCI, "--amd-skip-calibration") == 0
    assert "--amd-skip-calibration" in json.loads(capsys.readouterr().out)["calibration"]["skipped"]
    assert calls == []
    radeon.calibration_error = "OpenCL failed at reference 2"
    assert run("--amd-auto-uv", PCI) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["verified_offset_mv"] == -110
    assert result["calibration"] == {"error": "OpenCL failed at reference 2"}
    with pytest.raises(SystemExit):
        run("--amd-status", "--amd-skip-calibration")


def test_plan_previews_the_calibration_stage_without_writes(rx6600xt, capsys):
    radeon, calls = rx6600xt
    assert run("--amd-plan", PCI) == 0
    assert "Stage 2: hold the verified global offset" in capsys.readouterr().out
    assert calls == [(True, None)]
    assert run("--amd-plan", PCI, "--amd-skip-calibration") == 0
    assert "--amd-skip-calibration" in capsys.readouterr().out
    assert {q["method"] for q in radeon.requests} == {"amd_status"}


def test_workload_problems_are_listed_together_before_any_write(radeon, capsys):
    radeon.checks = [
        (False, "OpenCL: No AMD OpenCL GPU matches PCI"),
        (False, "Vulkan: vulkaninfo failed"),
        (True, "Quake II RTX: downloads on first use"),
    ]
    assert run("--amd-plan", PCI) == 0
    plan = capsys.readouterr().out
    assert "Problem: OpenCL" in plan and "Problem: Vulkan" in plan and "Ready: Quake II RTX" in plan
    assert run("--amd-auto-uv", PCI) == 1
    err = capsys.readouterr().err
    assert "no GPU setting was changed" in err and "OpenCL" in err and "vulkaninfo" in err
    assert {q["method"] for q in radeon.requests} == {"amd_status"}
    assert not radeon.workloads


def test_tunable_card_is_chosen_next_to_an_integrated_radeon(radeon, monkeypatch, capsys):
    igpu = {"pci_bus_id": "0000:0c:00.0", "name": "Radeon 780M", "can_set_offset": False}
    monkeypatch.setattr(amd, "amd_status", lambda: {"cards": [igpu, radeon.card], "lact_active": False})
    assert run("--amd-plan") == 0
    assert PCI in capsys.readouterr().out


def test_stale_daemon_is_refused_with_a_reinstall_hint(radeon, capsys):
    radeon.daemon = {"version": "0.9.0+amd", "protocol_major": 2, "capabilities": []}
    assert run("--amd-auto-uv", PCI) == 1
    assert "--install-systemd-service" in capsys.readouterr().err
    assert {q["method"] for q in radeon.requests} == {"amd_status"}


def test_unavailable_stage2_reason_is_shown_in_plan_and_report(radeon, capsys):
    radeon.card.update(
        calibration_references_mv=[750, 850, 950, 1050, 1200],
        can_test_references=False,
        reference_reason="Firmware reference trials require automatic fan control",
    )
    assert run("--amd-plan", PCI) == 0
    assert "will be skipped: Firmware reference trials require automatic fan control" in capsys.readouterr().out
    assert run("--amd-auto-uv", PCI) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["calibration"] == {"skipped": "Firmware reference trials require automatic fan control"}


def test_stage2_needs_the_new_daemon_capability(rx6600xt, capsys):
    radeon, calls = rx6600xt
    radeon.daemon = {**radeon.daemon, "capabilities": ["amd-offset-scan-v1"]}
    assert run("--amd-auto-uv", PCI) == 0
    assert "Reinstall the service" in json.loads(capsys.readouterr().out)["calibration"]["skipped"]
    assert calls == []


def test_cancelled_stage2_still_prints_the_verified_global_result(rx6600xt, monkeypatch, capsys):
    radeon, _ = rx6600xt

    def cancel(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(amd, "calibrate_references", cancel)
    assert run("--amd-auto-uv", PCI) == 130
    result = json.loads(capsys.readouterr().out)
    assert result["verified_offset_mv"] == -110
    assert result["calibration"] == {"error": "Five-point calibration was cancelled."}
    radeon.assert_released()


def test_reset_history_forgets_only_the_selected_slot(radeon, config_dir, capsys):
    scans = config_dir / "amd-scans"
    scans.mkdir(parents=True)
    mine = [scans / f"{PCI}-boardhash.json", scans / f"{PCI}-identity-references.json"]
    other = scans / "0000:0a:00.0-boardhash.json"
    for path in (*mine, other):
        path.write_text('{"in_progress_mv": -5, "limit_mv": null}')
    with pytest.raises(ValueError, match="applies to --amd-auto-uv"):
        amd.dispatch_amd(["--amd-plan", PCI, "--amd-reset-history"])
    assert all(path.exists() for path in mine)
    assert run("--amd-auto-uv", PCI, "--amd-reset-history") == 0
    assert not any(path.exists() for path in mine) and other.exists()
    capsys.readouterr()
