import json
from collections.abc import Callable

import pytest

from auto_uv.amd_region_scan import run_reference_clock_scan, run_reference_scan

ORIGINAL = (3000, 3400, 3800, 4200, 4800)
STOCK = (0,) * 5
A = (1, 0, 0, 0, 0)
B = (0, 1, 0, 0, 0)
AB = (1, 1, 0, 0, 0)


class Scan:
    def __init__(self, path):
        self.journal = path / "board.json"
        self.steps = STOCK
        self.applied = []
        self.measured = []
        self.log = []
        self.adjust: Callable[[tuple[int, ...], int, dict], dict] = (
            lambda steps, seconds, result: result
        )

    def write(self, steps):
        record = json.loads(self.journal.read_text())
        if steps != STOCK:
            assert self.steps == STOCK
            assert record["pending_q2"] == [
                a - n * 25 for a, n in zip(ORIGINAL, steps, strict=True)
            ]
        self.steps = steps
        self.applied.append(steps)

    def measure(self, seconds, opencl=True):
        self.measured.append((self.steps, seconds))
        watts, fps = {A: (85, 100), B: (98, 105), AB: (78, 109)}.get(
            self.steps, (100, 100)
        )
        groups = [
            {
                "reference_mv": ref / 4,
                "sample_count": 5 if i < 2 else 0,
                "avg_clock_mhz": 2300 if i < 2 else None,
                "avg_voltage_mv": ref / 4 - 8 * self.steps[i] if i < 2 else None,
                "avg_power_w": watts if i < 2 else None,
            }
            for i, ref in enumerate(ORIGINAL)
        ]
        return self.adjust(
            self.steps,
            seconds,
            {
                "avg_fps": fps,
                "measured_s": seconds,
                "avg_power_w": watts,
                "temperature_c": 62,
                "regions": groups,
                "opencl_passed": True,
                "q2rtx_passed": True,
            },
        )

    def run(self, **options):
        return run_reference_scan(
            ORIGINAL,
            set_steps=self.write,
            measure=self.measure,
            log=self.log.append,
            journal_path=self.journal,
            probe_seconds=4,
            final_seconds=10,
            **options,
        )


def _joint(depth):
    return (depth, depth, 0, 0, 0)  # only references 1 and 2 have stock samples


def _cooler_with_depth(steps, _seconds, row):
    # Joint depth 1 equals AB; replace the fixture's FPS bonus with a plain power drop.
    return {**row, "avg_fps": 100, "avg_power_w": 100 - 3 * max(steps)} if "regions" in row else row


def test_joint_probes_move_covered_references_together_and_confirm_one_vector(tmp_path):
    scan = Scan(tmp_path)
    scan.adjust = _cooler_with_depth
    report = scan.run(per_reference=False)
    # One probe per depth, one full-length stock control, one confirmation, no
    # per-reference probes, combinations or closing baseline.
    assert scan.measured == [
        (STOCK, 4),
        *((_joint(d), 4) for d in range(1, 5)),
        (STOCK, 10),
        (_joint(3), 10),
    ]
    efficiency = report["measured_profiles"]["efficiency"]
    # Depth 4 is the deepest pass, so the winner keeps one step above it.
    assert efficiency["steps_down"] == _joint(3)
    assert efficiency["voltage_regions"][0]["voltage_change_mv"] == -24
    assert scan.steps == STOCK
    response = report["reference_dose_response"]
    assert response[0]["probe_inputs"] == "all covered references together"
    assert response[0]["rail_mv_per_reference_mv"] == pytest.approx(8 / 6.25)


def test_joint_probes_drop_a_reference_whose_rail_ignores_its_input(tmp_path):
    scan = Scan(tmp_path)

    def second_flat(steps, seconds, row):
        row = _cooler_with_depth(steps, seconds, row)
        if "regions" in row:
            flat = {**row["regions"][1], "avg_voltage_mv": ORIGINAL[1] / 4}
            row["regions"] = [row["regions"][0], flat, *row["regions"][2:]]
        return row

    scan.adjust = second_flat
    report = scan.run(per_reference=False)
    assert [s for s, d in scan.measured if d == 4] == [
        STOCK, _joint(1), _joint(2), (3, 0, 0, 0, 0), (4, 0, 0, 0, 0)
    ]
    assert report["measured_profiles"]["efficiency"]["steps_down"] == (3, 0, 0, 0, 0)


def test_joint_probes_stop_at_the_first_failure_and_back_off_one_step(tmp_path):
    scan = Scan(tmp_path)

    def fail_deep(steps, seconds, row):
        if max(steps) >= 3:
            return {"opencl_passed": False}
        return _cooler_with_depth(steps, seconds, row)

    scan.adjust = fail_deep
    report = scan.run(per_reference=False)
    assert [s for s, d in scan.measured if d == 4] == [STOCK, _joint(1), _joint(2), _joint(3)]
    assert report["measured_profiles"]["efficiency"]["steps_down"] == _joint(1)
    assert scan.steps == STOCK


def test_joint_probes_stop_when_the_rail_ignores_the_references(tmp_path):
    scan = Scan(tmp_path)

    def flat_rail(steps, seconds, row):
        row = _cooler_with_depth(steps, seconds, row)
        if "regions" in row:
            row["regions"] = [
                {**g, "avg_voltage_mv": ref / 4} if g["sample_count"] else g
                for g, ref in zip(row["regions"], ORIGINAL, strict=True)
            ]
        return row

    scan.adjust = flat_rail
    report = scan.run(per_reference=False)
    # Two probes show no rail movement; nothing qualifies, so no full-length runs.
    assert scan.measured == [(STOCK, 4), (_joint(1), 4), (_joint(2), 4)]
    assert report["measured_profiles"]["efficiency"]["stock_fallback"]


def test_combination_measured_in_full_and_unvisited_points_remain_at_stock(tmp_path):
    scan = Scan(tmp_path)
    report = scan.run()
    efficiency, performance = (
        report["measured_profiles"][k] for k in ("efficiency", "performance")
    )
    assert efficiency["steps_down"] == AB
    assert (AB, 10) in scan.measured
    assert efficiency["references_mv"] == [743.75, 843.75, 950, 1050, 1200]
    assert efficiency["fps_per_w"] == 109 / 78
    assert efficiency["voltage_regions"][0]["power_change_w"] == -22
    assert efficiency["voltage_regions"][0]["voltage_change_mv"] == -8
    assert efficiency["voltage_regions"][2]["clock_change_mhz"] is None
    assert not efficiency["stock_fallback"]
    # A combination nominated for efficiency also competes on its measured FPS.
    assert performance["steps_down"] == AB
    assert all(not any(steps[2:]) for steps in scan.applied)
    assert scan.steps == STOCK
    # Covered references descend to the 25 mV cap; only the best probe per
    # reference is confirmed at full length.
    assert [s for s, d in scan.measured if d == 4 and any(s)] == [
        tuple(depth if n == i else 0 for n in range(5))
        for depth in range(1, 5)
        for i in range(2)
    ]
    assert scan.measured[0] == scan.measured[-1] == (STOCK, 10)
    assert json.loads(scan.journal.read_text())["pending_q2"] is None


def test_rejected_combo_falls_back_to_full_individual_and_is_never_retried(tmp_path):
    scan = Scan(tmp_path)
    scan.adjust = lambda s, d, row: (
        {"opencl_passed": True, "q2rtx_passed": False} if s == AB else row
    )
    profiles = scan.run()["measured_profiles"]
    assert profiles["efficiency"]["steps_down"] == A
    assert profiles["performance"]["steps_down"] == B
    assert scan.applied.count(AB) == 1
    assert (A, 10) in scan.measured and (B, 10) in scan.measured
    assert scan.steps == STOCK
    resumed = Scan(tmp_path)
    resumed.run()
    assert AB not in resumed.applied


@pytest.mark.parametrize(
    "error",
    [
        KeyboardInterrupt(),
        RuntimeError("device reset"),
        OSError("readback unavailable"),
    ],
)
def test_interrupted_vector_aborts_restores_and_blocks_descendants_on_resume(
    tmp_path, error
):
    scan = Scan(tmp_path)

    def stop(steps, seconds, row):
        if steps == A:
            raise error
        return row

    scan.adjust = stop
    with pytest.raises(type(error)):
        scan.run()
    assert scan.applied[-2:] == [A, STOCK]
    assert json.loads(scan.journal.read_text())["pending_q2"] == [2975, *ORIGINAL[1:]]
    resumed = Scan(tmp_path)
    resumed.run()
    assert all(v[0] == 0 for v in resumed.applied)


def test_full_confirmation_and_paired_target_coverage_are_required(tmp_path):
    scan = Scan(tmp_path)

    def poor_coverage(steps, seconds, row):
        if steps == A and seconds == 10:
            row["regions"][0]["sample_count"] = 2
        if steps == B and seconds == 4:
            row["regions"][1]["sample_count"] = 1
        return row

    scan.adjust = poor_coverage
    result = scan.run()["measured_profiles"]
    assert all(r["stock_fallback"] for r in result.values())
    assert (B, 10) not in scan.measured
    assert (0, 2, 0, 0, 0) not in scan.applied
    assert AB not in scan.applied
    assert any(
        "target" in line or "needs three paired samples" in line for line in scan.log
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"q2rtx_passed": None},
        {"opencl_passed": 1},
        {"temperature_c": float("nan")},
        {"avg_power_w": 0},
        {"measured_s": 0.5},
        {"regions": []},
    ],
)
def test_missing_measurement_or_workload_confirmation_is_not_a_pass(tmp_path, bad):
    scan = Scan(tmp_path)
    scan.adjust = lambda steps, seconds, row: {**row, **bad} if steps == A else row
    with pytest.raises(RuntimeError):
        scan.run()
    assert scan.applied[-2:] == [A, STOCK]
    assert json.loads(scan.journal.read_text())["pending_q2"]


def test_final_stock_drift_invalidates_whole_ranking_but_keeps_measurements(tmp_path):
    scan = Scan(tmp_path)

    def drift(steps, seconds, row):
        if steps == STOCK and scan.measured.count((STOCK, 10)) == 3:
            row["avg_power_w"] = 120
        return row

    scan.adjust = drift
    report = scan.run()
    assert scan.measured[-1] == (STOCK, 10)
    assert "baseline drift" in report["baseline_drift"]
    for profile in report["measured_profiles"].values():
        assert profile["stock_fallback"]
    assert any(r["steps_down"] == AB for r in report["region_trials"])
    assert len(report["reference_dose_response"]) == 5
    assert scan.steps == STOCK


def test_pre_confirmation_drift_skips_confirmations_and_keeps_probe_data(tmp_path):
    scan = Scan(tmp_path)

    def drift(steps, seconds, row):
        if steps == STOCK and scan.measured.count((STOCK, 10)) == 2:
            row["avg_fps"] = 90
        return row

    scan.adjust = drift
    report = scan.run()
    assert "baseline drift" in report["baseline_drift"]
    assert scan.measured.count((STOCK, 10)) == 2
    assert all(seconds == 4 for steps, seconds in scan.measured if steps != STOCK)
    assert {r["stage"] for r in report["region_trials"]} == {
        "Full stock baseline",
        "Probe stock baseline",
        "Single-reference probe",
        "Pre-confirmation stock baseline",
    }
    for profile in report["measured_profiles"].values():
        assert profile["stock_fallback"]
    assert scan.steps == STOCK


def test_clock_closing_drift_keeps_the_starting_clock_without_aborting(tmp_path):
    scan = ClockScan(tmp_path)
    measure = scan.measure

    def replay(seconds):
        row = measure(seconds)
        if scan.pair == (AB, 2500) and scan.writes.count(scan.pair) == 2:
            row["avg_power_w"] = 90
        return row

    scan.measure = replay
    report = scan.run()
    assert report["clock_fallback"] and report["sclk_max_mhz"] == 2500
    assert "baseline drift" in report["baseline_drift"]
    assert scan.pair == (STOCK, 2500)


def test_partial_write_failure_still_restores_and_retains_uncertain_vector(tmp_path):
    scan = Scan(tmp_path)
    write = scan.write

    def broken(steps):
        write(steps)
        if steps == A:
            raise RuntimeError("could not verify upload")

    scan.write = broken
    with pytest.raises(RuntimeError, match="verify upload"):
        scan.run()
    assert scan.applied[-2:] == [A, STOCK]
    assert json.loads(scan.journal.read_text())["pending_q2"]


def test_unreadable_journal_and_invalid_anchors_block_before_mutation(tmp_path):
    scan = Scan(tmp_path)
    scan.journal.write_text("invalid")
    with pytest.raises(RuntimeError, match="Invalid reference trial journal"):
        scan.run()
    with pytest.raises(ValueError, match="increase"):
        run_reference_scan(
            (3, 5, 6, 6, 7),
            set_steps=scan.write,
            measure=scan.measure,
            log=scan.log.append,
            journal_path=scan.journal,
        )
    assert not scan.applied


@pytest.mark.parametrize("failure", ["workload", "cancellation", "missing telemetry"])
def test_failed_stock_ends_only_this_run_and_next_run_remeasures_it(tmp_path, failure):
    scan = Scan(tmp_path)

    def fail(_steps, _seconds, row):
        if failure == "cancellation":
            raise KeyboardInterrupt
        if failure == "missing telemetry":
            return {**row, "regions": []}
        return {"opencl_passed": False}

    scan.adjust = fail
    with pytest.raises(
        KeyboardInterrupt if failure == "cancellation" else RuntimeError
    ):
        scan.run()
    assert scan.measured == [(STOCK, 10)]
    assert json.loads(scan.journal.read_text()) == {
        "version": 1,
        "blocked_q2": [],
        "pending_q2": None,
    }
    resumed = Scan(tmp_path)
    assert resumed.run()["measured_profiles"]["efficiency"]["steps_down"] == AB
    assert resumed.measured[0] == (STOCK, 10)


@pytest.mark.parametrize("pending_stock", [True, False])
def test_old_stock_block_migrates_without_forgetting_candidate_failures(
    tmp_path, pending_stock
):
    scan = Scan(tmp_path)
    bad_a = [2975, *ORIGINAL[1:]]
    initial = (
        {"blocked_q2": [bad_a], "pending_q2": ORIGINAL}
        if pending_stock
        else {
            "blocked_q2": [ORIGINAL],
            "pending_q2": bad_a,
        }
    )
    scan.journal.write_text(json.dumps({"version": 1, **initial}))
    report = scan.run()
    assert scan.measured[0] == (STOCK, 10)
    assert report["measured_profiles"]["performance"]["steps_down"] == B
    assert all(steps[0] == 0 for steps in scan.applied)
    assert json.loads(scan.journal.read_text()) == {
        "version": 1,
        "blocked_q2": [bad_a],
        "pending_q2": None,
    }


def test_restore_failure_prevents_completion_and_preserves_pending_vector(tmp_path):
    scan = Scan(tmp_path)
    write = scan.write

    def broken_restore(steps):
        if steps == STOCK and scan.steps == A:
            raise OSError("could not restore table")
        write(steps)

    scan.write = broken_restore
    with pytest.raises(OSError, match="restore table"):
        scan.run()
    assert json.loads(scan.journal.read_text())["pending_q2"] == [2975, *ORIGINAL[1:]]
    resumed = Scan(tmp_path)
    resumed.run()
    assert all(v[0] == 0 for v in resumed.applied)


@pytest.mark.parametrize(
    ("drop_mv", "clock_mhz", "reason"),
    [
        (-3, 2300, "needs a 6 mV decrease"),
        (0, 2300, "needs a 6 mV decrease"),
        (5.99, 2300, "needs a 6 mV decrease"),
        (10, 2276, "clocks differ by over 1%"),
        (10, 2324, "clocks differ by over 1%"),
    ],
)
def test_efficiency_requires_lower_measured_voltage_at_comparable_clocks_in_each_changed_region(
    tmp_path, drop_mv, clock_mhz, reason
):
    scan = Scan(tmp_path)

    def adjust(steps, seconds, row):
        if steps in (AB, B):
            row["regions"][1].update(
                avg_voltage_mv=850 - drop_mv, avg_clock_mhz=clock_mhz
            )
        return row

    scan.adjust = adjust
    profiles = scan.run()["measured_profiles"]
    assert profiles["efficiency"]["steps_down"] == A
    # Only Efficiency winners get full confirmations; B gained FPS without the
    # voltage proof, so Performance has no confirmed gain over stock.
    assert profiles["performance"]["steps_down"] == STOCK
    assert any(reason in message for message in scan.log)


def test_efficiency_voltage_proof_rechecks_closing_stock_and_accepts_resolution_floor(
    tmp_path,
):
    scan = Scan(tmp_path)

    def adjust(steps, seconds, row):
        if steps == STOCK and scan.measured.count((STOCK, 10)) == 3:
            row["regions"][0]["avg_voltage_mv"] -= (
                3  # Eight mV in the probe, only five now.
            )
            row["regions"][1]["avg_voltage_mv"] -= 2  # Exactly six still qualifies.
        return row

    scan.adjust = adjust
    profiles = scan.run()["measured_profiles"]
    assert profiles["efficiency"]["steps_down"] == B
    assert any(
        "Final stock comparison rejects" in line and "needs a 6 mV decrease" in line
        for line in scan.log
    )


class ClockScan:
    def __init__(self, path):
        self.scan = Scan(path)
        self.path = path / "board-clock.json"
        self.efficiency = self.scan.run()["measured_profiles"]["efficiency"]
        self.pair = (STOCK, 2500)
        self.writes = []
        self.log = []
        self.fps = {2500: 100.0, 2525: 103.0, 2550: 101.0, 2560: 99.0}

    def write(self, steps, clock):
        if steps != STOCK or clock != 2500:
            assert self.pair == (STOCK, 2500)
        self.pair = (steps, clock)
        self.scan.steps = steps
        self.writes.append(self.pair)

    def measure(self, seconds):
        row = self.scan.measure(seconds)
        return {**row, "avg_fps": self.fps[self.pair[1]]}

    def run(self):
        return run_reference_clock_scan(
            ORIGINAL,
            self.efficiency,
            start_core_mhz=2500,
            target_core_mhz=2560,
            set_pair=self.write,
            measure=self.measure,
            log=self.log.append,
            journal_path=self.path,
            final_seconds=10,
        )


def test_fixed_efficiency_curve_core_ladder_confirms_fps_and_restores_every_pair(
    tmp_path,
):
    scan = ClockScan(tmp_path)
    result = scan.run()
    assert result["steps_down"] == AB
    assert result["sclk_max_mhz"] == 2525
    assert result["initial_sclk_max_mhz"] == 2500
    assert result["curve_control_fps"] == 100
    assert result["avg_fps"] == 103
    assert result["fps_per_w"] == 103 / 78
    assert not result["clock_fallback"]
    assert [r["sclk_max_mhz"] for r in result["clock_trials"]] == [
        2500,
        2525,
        2550,
        2560,
        2500,
    ]
    assert all(r["opencl_passed"] and r["q2rtx_passed"] for r in result["clock_trials"])
    assert scan.writes[1::2] == [(STOCK, 2500)] * 5
    assert all(steps == AB for steps, _ in scan.writes[::2])
    assert "below 1%" in result["clock_trials"][3]["performance_rejection"]


def test_fixed_curve_slower_and_noise_rungs_keep_the_verified_control(tmp_path):
    scan = ClockScan(tmp_path)
    scan.fps.update({2525: 100.9, 2550: 99, 2560: 97})
    result = scan.run()
    assert result["clock_fallback"] and result["sclk_max_mhz"] == 2500
    assert result["avg_fps"] == 100
    assert not result[
        "stock_fallback"
    ]  # Efficiency curve remains part of the verified setting.
    assert scan.pair == (STOCK, 2500)


@pytest.mark.parametrize(
    "failure", ["q2rtx failure", "cancel", "partial write", "missing telemetry"]
)
def test_failed_or_interrupted_curve_clock_pair_blocks_its_higher_rungs_only(
    tmp_path, failure
):
    scan = ClockScan(tmp_path)
    measure, write = scan.measure, scan.write

    def fail_measure(seconds):
        row = measure(seconds)
        if scan.pair[1] == 2550:
            if failure == "q2rtx failure":
                return {**row, "q2rtx_passed": False}
            if failure == "cancel":
                raise KeyboardInterrupt
            row["avg_power_w"] = 0
        return row

    def fail_write(steps, clock):
        write(steps, clock)
        if clock == 2550 and failure == "partial write":
            raise RuntimeError("readback failed")

    scan.measure, scan.write = fail_measure, fail_write
    if failure == "q2rtx failure":
        assert scan.run()["sclk_max_mhz"] == 2525
    else:
        with pytest.raises(KeyboardInterrupt if failure == "cancel" else RuntimeError):
            scan.run()
    assert scan.pair == (STOCK, 2500)
    assert (AB, 2560) not in scan.writes
    resumed = ClockScan(tmp_path)
    assert resumed.run()["sclk_max_mhz"] == 2525
    assert (AB, 2550) not in resumed.writes and (AB, 2560) not in resumed.writes
    # A different measured reference vector owns an independent clock limit.
    resumed.scan.adjust = lambda steps, seconds, row: (
        {**row, "q2rtx_passed": False} if steps == AB else row
    )
    resumed.efficiency = resumed.scan.run()["measured_profiles"]["efficiency"]
    assert resumed.efficiency["steps_down"] == A
    assert resumed.run()["sclk_max_mhz"] == 2525
    assert (A, 2550) in resumed.writes


def test_unverified_curve_or_failed_fixed_clock_controls_do_not_yield_profile(tmp_path):
    scan = ClockScan(tmp_path)
    scan.efficiency["q2rtx_passed"] = False
    with pytest.raises(ValueError, match="verified"):
        scan.run()
    assert not scan.writes
    scan.efficiency["q2rtx_passed"] = True
    scan.measure = lambda seconds, **_kw: {"opencl_passed": False}
    with pytest.raises(RuntimeError, match="starting clock"):
        scan.run()
    assert scan.pair == (STOCK, 2500)


def test_clock_closing_control_revokes_apparent_gain(tmp_path):
    scan = ClockScan(tmp_path)
    measure = scan.measure

    def replay(seconds):
        row = measure(seconds)
        if scan.pair == (AB, 2500) and scan.writes.count(scan.pair) == 2:
            row["avg_fps"] = 102.5
        return row

    scan.measure = replay
    report = scan.run()
    assert report["clock_fallback"]
    assert any(
        "Closing fixed-curve clock control" in line and "below 1%" in line
        for line in scan.log
    )


def test_dose_response_keeps_input_and_observed_rail_changes_separate(
    tmp_path,
):
    scan = Scan(tmp_path)

    def change(steps, seconds, row):
        if steps[0]:
            # A larger model-input edit can have a smaller effect on the rail.
            row["regions"][0]["avg_voltage_mv"] = 750 - (6 if steps[0] == 1 else 2)
        if steps == (0, 2, 0, 0, 0):
            row["regions"][1]["avg_clock_mhz"] = 2350
        return row

    scan.adjust = change
    result = scan.run()
    assert result["measured_profiles"]["efficiency"]["steps_down"] == AB
    first, second, uncovered, *_ = result["reference_dose_response"]
    assert first["original_reference_input_mv"] == 750
    # The rail moved only 2 mV after 12.5 mV of input, so the point stops early.
    assert first["status"] == "2 of 4 depths measured at matched clocks"
    assert [r["reference_input_change_mv"] for r in first["probes"]] == [
        -6.25,
        -12.5,
        -18.75,
        -25,
    ]
    assert [r["matched_vddgfx_change_mv"] for r in first["probes"]] == [-6, -2, None, None]
    assert first["rail_mv_per_reference_mv"] == 0.32
    assert any("Reference 1: the rail moved -2.0 mV" in line for line in scan.log)
    assert (3, 0, 0, 0, 0) not in scan.applied
    # A depth at a different mean clock is left out of the fit.
    assert second["status"] == "3 of 4 depths measured at matched clocks"
    assert [r["matched_vddgfx_change_mv"] for r in second["probes"]] == [
        -8,
        None,
        -24,
        -32,
    ]
    assert second["rail_mv_per_reference_mv"] == 1.28
    assert uncovered["status"] == "insufficient matched coverage"
    assert uncovered["rail_mv_per_reference_mv"] is None
    assert uncovered["stock_sample_count"] == 0
    assert all(r["matched_vddgfx_change_mv"] is None for r in uncovered["probes"])
    assert all(max(steps) <= 4 for steps in scan.applied)


def test_only_the_best_qualifying_depth_per_reference_is_confirmed(tmp_path):
    scan = Scan(tmp_path)
    deeper = (2, 0, 0, 0, 0)

    def better_when_deeper(steps, seconds, row):
        return {**row, "avg_power_w": 80} if steps == deeper else row

    scan.adjust = better_when_deeper
    scan.run()
    confirmed = [s for s, d in scan.measured if d == 10 and any(s)]
    assert deeper in confirmed
    assert A not in confirmed


def test_calibration_keeps_one_step_above_the_deepest_pass(tmp_path):
    scan = Scan(tmp_path)
    deeper = (2, 0, 0, 0, 0)

    def edge(steps, seconds, row):
        if steps[0] >= 3 or steps[1] >= 2:
            return {**row, "q2rtx_passed": False}
        return {**row, "avg_power_w": 80} if steps == deeper else row

    scan.adjust = edge
    report = scan.run()
    confirmed = [s for s, d in scan.measured if d == 10 and any(s)]
    # Reference 1 passed through step 2, so its better edge gives way to step 1.
    assert A in confirmed and deeper not in confirmed
    # Reference 2 passed only step 1, which leaves no backed-off depth to select.
    assert B not in confirmed
    assert report["measured_profiles"]["efficiency"]["steps_down"] == A
    assert any("Reference 2 keeps its starting value" in line for line in scan.log)


def test_stock_baselines_measure_without_repeating_opencl(tmp_path):
    scan = Scan(tmp_path)
    calls = []
    measure = scan.measure

    def record(seconds, opencl=True):
        calls.append((scan.steps, opencl))
        return measure(seconds, opencl)

    scan.measure = record
    scan.run()
    assert [opencl for steps, opencl in calls if steps == STOCK] == [False] * 4
    assert all(opencl for steps, opencl in calls if steps != STOCK)
