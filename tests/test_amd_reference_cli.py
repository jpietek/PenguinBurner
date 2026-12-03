"""Drive the optional reference path through the same CLI and daemon clients as the tester."""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from cli import amd, amd_references
from runtime import daemon_client
from stability.amd_opencl import AmdWorkloadInterrupted
from stability.q2rtx.models import StabilityTestError

BDF = "0000:03:00.0"
BASE = (3000, 3400, 3800, 4200, 4800)
OFFSETS = (-5, -12, 0, -10, -1, -6)


@pytest.fixture
def scan(monkeypatch, tmp_path):
    state = {"values": BASE, "offsets": OFFSETS, "leased": False, "release_count": 0}
    card = {
        "pci_bus_id": BDF,
        "board_id": "test",
        "can_test_references": True,
        "calibration_references_mv": [v / 4 for v in BASE],
    }
    requests = []

    def rpc(req, **_kwargs):
        if req["method"] == "status":
            return {"version": "0.9.0+amd", "build": "test", "protocol_major": 2, "capabilities": ["amd-offset-scan-v1", "amd-reference-offset-v1"]}
        requests.append(req.copy())
        six = "voltage_boundaries" in card
        core_key = "sclk_offset_mhz" if six else "sclk_max_mhz"
        reply_clock = "core_mhz" if six else core_key
        if req["method"] == "amd_status":
            if six:
                card["voltage_boundaries"] = [
                    {"offset_mv": v, "min_mv": -100 + i, "max_mv": 0}
                    for i, v in enumerate(state["offsets"])
                ]
                card["offset_mv"] = state["offsets"][0]
            else:
                card["calibration_references_mv"] = [v / 4 for v in state["values"]]
            return {"cards": [card.copy()]}
        assert req["pci_bus_id"] == BDF
        if req["method"] == "amd_release_offset":
            assert state["leased"]
            state.update(values=BASE, offsets=OFFSETS, leased=False, release_count=state["release_count"] + 1)
            if "original_core" in state:
                card[core_key] = state["original_core"]
            if "original_offset" in state:
                card["offset_mv"] = state["original_offset"]
        else:
            assert req["temporary"] is True
            if not state["leased"]:
                state["original_core"] = card.get(core_key)
                state["original_offset"] = card.get("offset_mv")
            if "target_offset_mv" in req:
                assert not six and req["expected_offset_mv"] == card["offset_mv"]
                # Acquisition captures the starting offset before any change.
                assert state["leased"] or req["target_offset_mv"] == req["expected_offset_mv"]
                card["offset_mv"] = req["target_offset_mv"]
            if "target_" + reply_clock in req:
                assert req["expected_" + reply_clock] == card[core_key]
                card[core_key] = req["target_" + reply_clock]
            if six:
                assert req["method"] == "amd_set_boundaries"
                assert tuple(req["expected_offsets_mv"]) == state["offsets"]
                state["offsets"] = tuple(req["offsets_mv"])
            else:
                assert req["method"] == "amd_set_references"
                assert tuple(req["expected_references_q2"]) == state["values"]
                state["values"] = tuple(
                    v - 25 * n for v, n in zip(BASE, req["steps_down"], strict=True)
                )
            state["leased"] = True
        data = {"offsets_mv": list(state["offsets"])} if six else {"references_q2": list(state["values"])}
        if not six:
            data["offset_mv"] = card.get("offset_mv")
        return {"pci_bus_id": BDF, reply_clock: card.get(core_key), **data}

    @contextmanager
    def meter(pci, refs, **_kwargs):
        assert pci == BDF and state["leased"]
        assert refs == (None if "voltage_boundaries" in card else tuple(v / 4 for v in BASE))
        yield SimpleNamespace(
            progress=lambda *_: None, result=lambda *_: {"measured": True}
        )

    monkeypatch.setattr(daemon_client, "daemon_payload_request", rpc)
    monkeypatch.setattr(amd, "radeon_workload_checks", lambda _pci: [(True, "OpenCL: ok")])
    monkeypatch.setattr(amd_references, "radeon_region_meter", meter)
    monkeypatch.setattr(amd_references, "check_amd_opencl", lambda *_, **_kw: True)
    monkeypatch.setattr(amd_references, "check_amd_q2rtx", lambda *_, **_kw: True)
    monkeypatch.setattr(
        amd_references,
        "benchmark_amd_q2rtx",
        lambda *_a, **_k: SimpleNamespace(fps_avg=60.0, measured_s=60.0, fps_min=None, fps_max=None),
    )
    monkeypatch.setenv("PENGUIN_BURNER_HOME", str(tmp_path))
    return state, card, requests


@pytest.fixture
def six_zone(scan):
    _, card, _ = scan
    card.pop("calibration_references_mv")
    card.update(voltage_boundaries=[], can_test_boundaries=True, can_set_offset=False,
                sclk_offset_mhz=-25, boundary_core_key="sclk_offset_mhz",
                boundary_core_mhz=-25, boundary_core_max_mhz=50)
    return scan


def test_plan_and_conflicting_flags_do_not_acquire_a_lease(scan, capsys):
    state, card, requests = scan
    assert amd.dispatch_amd(["--amd-plan", "--amd-profile", "five-zone"]) == 0
    assert "1050" in capsys.readouterr().out
    for extra in ("--amd-vram-max", "--amd-step-mv"):
        flags = [extra, "5"] if extra.endswith("-mv") else [extra]
        with pytest.raises(ValueError):
            amd.dispatch_amd(["--amd-auto-uv", "--amd-profile", "five-zone", *flags])
    card["can_test_references"] = False
    with pytest.raises(ValueError, match="unavailable"):
        amd.dispatch_amd(["--amd-auto-uv", "--amd-profile", "five-zone"])
    assert all(r["method"] == "amd_status" for r in requests)
    assert not state["leased"]


@pytest.mark.parametrize("fail", [False, True])
def test_reference_cli_verifies_the_pinned_table_and_always_releases(
    scan, monkeypatch, capsys, fail
):
    state, _, requests = scan

    def algorithm(original_q2, *, set_steps, measure, log, journal_path, per_reference):
        # The standalone five-zone experiment keeps the isolated per-reference probes.
        assert original_q2 == BASE and state["leased"] and per_reference
        assert journal_path.name.startswith(BDF) and "test" not in journal_path.name
        set_steps((0, 0, 0, 1, 0))
        assert state["values"][3] == 4175
        row = measure(60)
        assert row["opencl_passed"] and row["q2rtx_passed"] and row["measured"]
        stock = measure(60, opencl=False)
        assert stock["opencl_passed"] is None and stock["q2rtx_passed"]
        if fail:
            raise RuntimeError("device lost")
        return {"measured_profiles": {}, "region_trials": []}

    monkeypatch.setattr(amd_references, "run_reference_scan", algorithm)
    args = ["--amd-auto-uv", BDF, "--amd-profile", "five-zone"]
    if fail:
        with pytest.raises(RuntimeError, match="device lost"):
            amd.dispatch_amd(args)
    else:
        assert amd.dispatch_amd(args) == 0
        assert '"restored_references_mv"' in capsys.readouterr().out
    assert (
        state["values"] == BASE and state["release_count"] == 1 and not state["leased"]
    )
    assert {r["method"] for r in requests} == {
        "amd_status",
        "amd_set_references",
        "amd_release_offset",
    }


def test_unconfirmed_lease_reply_releases_the_card(scan, monkeypatch):
    state, _, _ = scan
    claim = amd_references.amd_set_references

    def lost_reply(pci, expected, steps):
        claim(pci, expected, steps)
        raise RuntimeError("reply lost")

    monkeypatch.setattr(amd_references, "amd_set_references", lost_reply)
    with pytest.raises(RuntimeError, match="reply lost"):
        amd.dispatch_amd(["--amd-auto-uv", BDF, "--amd-profile", "five-zone"])
    assert not state["leased"] and state["release_count"] == 1


def test_six_zone_preview_and_unsupported_ranges_are_read_only(six_zone, capsys):
    _, card, requests = six_zone
    flags = ["--amd-profile", "six-zone"]
    assert amd.dispatch_amd(["--amd-plan", BDF, *flags, "--amd-core-boost-mhz", "25"]) == 0
    plan = capsys.readouterr().out
    assert str(list(OFFSETS)) in plan and "through 0 MHz" in plan
    with pytest.raises(ValueError, match="writable calibration clock range"):
        amd.dispatch_amd(["--amd-auto-uv", BDF, *flags, "--amd-core-boost-mhz", "76"])
    card.update(can_test_boundaries=False, boundary_reason="Boundary interface is read-only")
    with pytest.raises(ValueError, match="read-only"):
        amd.dispatch_amd(["--amd-auto-uv", BDF, *flags])
    assert {r["method"] for r in requests} == {"amd_status"}


@pytest.mark.parametrize("boost", [None, 25])
def test_six_zone_preserves_nonuniform_offsets_and_optional_signed_clock(
    six_zone, monkeypatch, capsys, boost
):
    state, card, requests = six_zone
    changed = (-15, *OFFSETS[1:])
    checks = []

    def opencl(pci, seconds, **_kw):
        assert pci == BDF and state["leased"]
        checks.append(("opencl", seconds))
        return True

    def bench(pci, seconds, **_kw):
        assert pci == BDF and state["leased"]
        checks.append(("q2rtx", seconds))
        return SimpleNamespace(fps_avg=60.0, measured_s=seconds, fps_min=40.0, fps_max=70.0)

    def run(original, limits, *, set_pair, measure, start_core_mhz, target_core_mhz, **_kw):
        assert original == OFFSETS and limits == tuple((-100 + i, 0) for i in range(6))
        assert (start_core_mhz, target_core_mhz) == ((-25, 0) if boost else (None, None))
        set_pair(changed, target_core_mhz)
        assert state["offsets"] == changed and card["sclk_offset_mhz"] == (0 if boost else -25)
        assert measure(60) == {"measured": True, "opencl_passed": True, "q2rtx_passed": True,
                               "q2rtx_fps_min": 40.0, "q2rtx_fps_max": 70.0}
        return {"measured_profiles": {}}

    monkeypatch.setattr(amd_references, "check_amd_opencl", opencl)
    monkeypatch.setattr(amd_references, "benchmark_amd_q2rtx", bench)
    monkeypatch.setattr(amd_references, "run_boundary_scan", run)
    opts = ["--amd-core-boost-mhz", str(boost)] if boost else []
    assert amd.dispatch_amd(["--amd-auto-uv", BDF, "--amd-profile", "six-zone", *opts]) == 0
    result = json.loads(capsys.readouterr().out)
    # A 60 s probe screens with 30 s of OpenCL; full-length checks keep both at 120 s.
    assert checks == [("opencl", 0), ("opencl", 30), ("q2rtx", 60)]
    assert result["restored_offsets_mv"] == list(OFFSETS)
    assert result["restored_curve_core_mhz"] == (-25 if boost else None)
    assert not state["leased"] and card["sclk_offset_mhz"] == -25 and state["offsets"] == OFFSETS
    writes = [r for r in requests if r["method"] != "amd_status"]
    assert [r["method"] for r in writes] == ["amd_set_boundaries"] * 2 + ["amd_release_offset"]
    assert all(("expected_core_mhz" in r) == bool(boost) for r in writes[:2])


def test_foreign_change_during_six_zone_compute_stops_before_render_and_releases(
    six_zone, monkeypatch
):
    state, _, _ = six_zone

    def lose_readback(_pci, seconds, **_kw):
        if seconds:
            state["offsets"] = (0,) * 6
        return True

    def run(_base, _limits, *, measure, **_kw):
        measure(60)

    monkeypatch.setattr(amd_references, "check_amd_opencl", lose_readback)
    monkeypatch.setattr(amd_references, "benchmark_amd_q2rtx", lambda *_, **_kw: pytest.fail("unverified board state"))
    monkeypatch.setattr(amd_references, "run_boundary_scan", run)
    with pytest.raises(RuntimeError, match="Voltage readback changed"):
        amd.dispatch_amd(["--amd-auto-uv", BDF, "--amd-profile", "six-zone"])
    assert not state["leased"] and state["release_count"] == 1


@pytest.mark.parametrize("infrastructure_error", [False, True])
def test_measured_device_loss_rejects_candidate_and_setup_errors_propagate(six_zone, monkeypatch, infrastructure_error):
    state, _, _ = six_zone
    error = StabilityTestError("renderer missing") if infrastructure_error else AmdWorkloadInterrupted("measured device loss")

    def benchmark(*_a, **_kw):
        raise error

    def algorithm(original, _limits, *, measure, set_pair, **_kw):
        set_pair((-15, *original[1:]))
        assert measure(60) == {"opencl_passed": True, "q2rtx_passed": False, "reason": str(error)}
        return {"measured_profiles": {}}

    monkeypatch.setattr(amd_references, "benchmark_amd_q2rtx", benchmark)
    monkeypatch.setattr(amd_references, "run_boundary_scan", algorithm)
    command = ["--amd-auto-uv", BDF, "--amd-profile", "six-zone"]
    if infrastructure_error:
        with pytest.raises(StabilityTestError, match="renderer missing"):
            amd.dispatch_amd(command)
    else:
        assert amd.dispatch_amd(command) == 0
    assert not state["leased"] and state["release_count"] == 1 and state["offsets"] == OFFSETS


@pytest.mark.parametrize(("clock_fps", "winner"), [(61, "clock"), (58, "voltage")])
def test_five_zone_optional_core_uses_verified_efficiency_references(scan, monkeypatch, capsys, clock_fps, winner):
    state, card, _ = scan
    card.update(sclk_max_mhz=2491, sclk_limit_max_mhz=2600, can_test_reference_clocks=True)
    steps = (0, 0, 1, 0, 0)
    efficiency = {"steps_down": steps}

    def curve(_base, *, set_steps, **_kw):
        set_steps(steps)
        assert card["sclk_max_mhz"] == 2491
        return {"measured_profiles": {"efficiency": efficiency, "performance": {"avg_fps": 60, "winner": "voltage"}}}

    def clock(original, verified, *, start_core_mhz, target_core_mhz, set_pair, **_kw):
        assert original == BASE and verified is efficiency
        assert (start_core_mhz, target_core_mhz) == (2491, 2516)
        set_pair(verified["steps_down"], target_core_mhz)
        assert card["sclk_max_mhz"] == 2516 and state["values"][2] == 3775
        return {"sclk_max_mhz": target_core_mhz, "avg_fps": clock_fps, "clock_fallback": False,
                "clock_trials": [{"sclk_max_mhz": target_core_mhz}], "winner": "clock",
                "baseline_drift": None}

    monkeypatch.setattr(amd_references, "run_reference_scan", curve)
    monkeypatch.setattr(amd_references, "run_reference_clock_scan", clock)
    assert amd.dispatch_amd(["--amd-auto-uv", BDF, "--amd-profile", "five-zone", "--amd-core-boost-mhz", "25"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["measured_profiles"]["performance"]["winner"] == winner
    assert result["fixed_curve_clock"]["sclk_max_mhz"] == 2516 and result["clock_trials"]
    assert result["restored_curve_core_mhz"] == card["sclk_max_mhz"] == 2491
    assert state["values"] == BASE and state["release_count"] == 1


def test_chained_calibration_holds_the_global_offset_and_restores_it(scan, monkeypatch):
    from runtime.support.amd_scan_diagnostics import amd_scan_diagnostics

    state, card, requests = scan
    card["offset_mv"] = 0
    seen = []

    def algorithm(original_q2, *, set_steps, measure, log, journal_path, per_reference):
        assert not per_reference  # the chained stage moves the references together
        seen.append(card["offset_mv"])
        set_steps((0, 1, 0, 0, 0))
        seen.append(card["offset_mv"])
        return {"measured_profiles": {}, "region_trials": []}

    monkeypatch.setattr(amd_references, "run_reference_scan", algorithm)
    with amd_scan_diagnostics() as diag:
        report = amd_references.calibrate_references(
            card.copy(), diag, lact_active=False, global_offset_mv=-10, per_reference=False
        )
    assert report is not None and report["held_global_offset_mv"] == -10
    assert report["reference_probes"] == "joint"
    assert seen == [-10, -10]
    assert card["offset_mv"] == 0 and not state["leased"]
    held = [
        (r["expected_offset_mv"], r["target_offset_mv"])
        for r in requests
        if r["method"] == "amd_set_references"
    ]
    assert held[:2] == [(0, 0), (0, -10)]
    assert all(pair == (-10, -10) for pair in held[2:])
    with pytest.raises(ValueError, match="boundary"):
        amd_references.calibrate_references(
            card, None, lact_active=False, profile="six-zone", global_offset_mv=-10
        )
