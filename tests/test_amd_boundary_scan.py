import json
import random
from pathlib import Path

import pytest

from auto_uv.amd_boundary_scan import describe_boundary_scan, run_boundary_scan

START = (5, -12, 0, 17, -10, 4)
LIMITS = ((-26, 30), (-26, 20), (0, 5), (17, 25), (-10, 2), (4, 20))
A = (-5, *START[1:])
A2 = (-15, *START[1:])
A3 = (-25, *START[1:])
B = (START[0], -22, *START[2:])
B2 = (START[0], -26, *START[2:])
AB = (A2[0], B2[1], *START[2:])


class Board:
    def __init__(self, path):
        self.path = Path(path) / "boundary.json"
        self.actual = (START, -25)
        self.calls = []
        self.log = []
        self.measurements = []
        self.adjust = lambda pair, row: row
        self.metrics = {
            A: (100, 92, 989),
            A2: (100, 89, 984),
            A3: (100, 89, 984),
            B: (103, 95, 993),
            B2: (106, 92, 990),
            AB: (109, 84, 982),
        }

    def set(self, values, core):
        self.calls.append((values, core))
        self.actual = (values, self.actual[1] if core is None else core)

    def measure(self, seconds):
        pair = self.actual
        self.measurements.append((pair, seconds))
        fps, watts, mv = self.metrics.get(pair[0], (100, 100, 1000))
        return self.adjust(
            pair,
            {
                "measured_s": seconds,
                "avg_fps": fps,
                "avg_power_w": watts,
                "avg_voltage_mv": mv,
                "avg_clock_mhz": 2600,
                "temperature_c": 60,
                "opencl_passed": True,
                "q2rtx_passed": True,
            },
        )

    def run(self, **kw):
        return run_boundary_scan(
            START,
            LIMITS,
            set_pair=self.set,
            measure=self.measure,
            log=self.log.append,
            journal_path=self.path,
            probe_seconds=4,
            final_seconds=10,
            **kw,
        )


def test_nonuniform_signed_editable_offsets_individual_brackets_combined_and_restore(
    tmp_path,
):
    board = Board(tmp_path)
    result = board.run()
    eff = result["measured_profiles"]["efficiency"]
    assert eff["offsets_mv"] == AB
    assert eff["changes_mv"] == (-20, -14, 0, 0, 0, 0)
    assert eff["voltage_drop_mv"] == 18
    assert eff["duration_s"] == 10
    assert eff["control_fps"] == 100
    assert eff["fps_per_w"] == 109 / 84
    assert result["measured_profiles"]["performance"]["offsets_mv"] == AB
    assert board.actual == (START, -25)
    assert all(clock is None for _, clock in board.calls)
    assert all(pair[0][2:] == START[2:] for pair, _ in board.measurements)
    rows = result["boundary_trials"]
    for i, row in enumerate(rows):
        if "control_trials" in row:
            a, b = row["control_trials"]
            assert a < i < b
            assert all(
                rows[n]["offsets_mv"] == START
                and rows[n]["duration_s"] == row["duration_s"]
                for n in (a, b)
            )
    tested = [p for (p, clock), secs in board.measurements]
    assert (
        tested.count(A3) == 1
    )  # The equally good, less aggressive A2 got full confirmation.
    assert any(v[0] == -26 for v in tested)
    assert result["boundary_stop_reasons"][0] == {
        "index": 0,
        "stop": "driver lower bound",
        "probe_count": 4,
    }
    assert json.loads(board.path.read_text())["unsafe"] == []
    assert "Index 1: +5 mV, first trials -5, -15" in describe_boundary_scan(
        START, LIMITS
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"avg_voltage_mv": 994},
        {"avg_clock_mhz": 2540},
        {"temperature_c": 74},
        {"avg_fps": 98},
    ],
)
def test_real_voltage_evidence_and_other_efficiency_controls_required(tmp_path, bad):
    board = Board(tmp_path)
    board.adjust = lambda pair, row: {**row, **bad} if pair[0] != START else row
    result = board.run()["measured_profiles"]
    assert result["efficiency"]["stock_fallback"]
    assert result["efficiency"]["offsets_mv"] == START
    assert board.actual == (START, -25)


def test_failed_combination_falls_back_to_confirmed_individual_and_is_not_retried(
    tmp_path,
):
    board = Board(tmp_path)
    board.adjust = lambda pair, row: (
        {**row, "q2rtx_passed": False} if pair[0] == AB else row
    )
    result = board.run()["measured_profiles"]
    assert result["efficiency"]["offsets_mv"] == B2
    assert result["performance"]["offsets_mv"] == B2
    resumed = Board(tmp_path)
    assert resumed.run()["measured_profiles"]["efficiency"]["offsets_mv"] == B2
    assert all(pair[0] != AB for pair, _ in resumed.measurements)


@pytest.mark.parametrize("failure", ["interrupt", "partial write", "missing telemetry"])
def test_uncertain_or_unusable_trial_stays_blocked_and_original_is_restored(
    tmp_path, failure
):
    board = Board(tmp_path)
    apply = board.set

    def write(values, core):
        apply(values, core)
        if values == A and failure == "partial write":
            raise OSError("partial write")

    def adjust(pair, row):
        if pair[0] == A:
            if failure == "interrupt":
                raise KeyboardInterrupt
            if failure == "missing telemetry":
                return {**row, "avg_voltage_mv": None}
        return row

    board.set, board.adjust = write, adjust
    with pytest.raises((KeyboardInterrupt, RuntimeError, OSError)):
        board.run()
    assert board.actual == (START, -25)
    assert [list(A), None] in json.loads(board.path.read_text())["unsafe"]
    resumed = Board(tmp_path)
    resumed.run()
    assert all(pair[0][0] == START[0] for pair, _ in resumed.measurements)


def test_opt_in_core_uses_efficiency_vector_brackets_and_best_fps_not_highest_clock(
    tmp_path,
):
    board = Board(tmp_path)

    def adjust(pair, row):
        if pair[1] != -25:
            assert pair[0] == AB
            return {**row, "avg_fps": {0: 115, 25: 112, 31: 107}[pair[1]]}
        return row

    board.adjust = adjust
    result = board.run(start_core_mhz=-25, target_core_mhz=31)
    winner = result["measured_profiles"]["performance"]
    assert (winner["core_mhz"], winner["avg_fps"], winner["control_fps"]) == (
        0,
        115,
        109,
    )
    assert not winner["clock_fallback"]
    assert winner["offsets_mv"] == AB
    assert board.actual == (START, -25)
    rows = result["boundary_trials"]
    assert all(
        rows[i]["offsets_mv"] == AB and rows[i]["core_mhz"] is None
        for i in winner["control_trials"]
    )
    assert board.calls.count((START, -25)) == 3


def test_failed_clock_blocks_only_at_that_curve_and_clock_and_preserves_voltage_only_search(
    tmp_path,
):
    board = Board(tmp_path)
    first = True

    def adjust(pair, row):
        nonlocal first
        if pair[1] == 0 and first:
            first = False
            raise KeyboardInterrupt
        return row

    board.adjust = adjust
    with pytest.raises(KeyboardInterrupt):
        board.run(start_core_mhz=-25, target_core_mhz=25)
    assert board.actual == (START, -25)
    resumed = Board(tmp_path)
    result = resumed.run(start_core_mhz=-25, target_core_mhz=25)["measured_profiles"]
    assert result["performance"]["clock_fallback"]
    assert result["performance"]["core_mhz"] == -25
    assert result["efficiency"]["offsets_mv"] == AB
    assert all(clock == -25 for ((_, clock), _) in resumed.measurements)


def test_invalid_bounds_or_journal_stop_without_writes_and_failed_stock_can_be_retested(
    tmp_path,
):
    board = Board(tmp_path)
    with pytest.raises(ValueError, match="bounds"):
        run_boundary_scan(
            START,
            ((0, 0),) * 6,
            set_pair=board.set,
            measure=board.measure,
            log=board.log.append,
            journal_path=board.path,
        )
    board.path.write_text("{")
    with pytest.raises(RuntimeError, match="journal"):
        board.run()
    assert not board.calls
    board.path.unlink()
    board.adjust = lambda pair, row: {**row, "opencl_passed": False}
    with pytest.raises(RuntimeError, match="control failed"):
        board.run()
    assert not board.path.exists()
    assert Board(tmp_path).run()["measured_profiles"]["efficiency"]["offsets_mv"] == AB


@pytest.mark.parametrize("pair_watts", [76, 87.6, 88])
def test_refinement_readds_to_an_individual_after_four_coupled_offsets_disappoint(
    tmp_path, pair_watts
):
    board = Board(tmp_path)
    limits = tuple(
        (start - (10 if i < 4 else 0), start) for i, start in enumerate(START)
    )

    def adjusted(pair, row):
        active = tuple(
            i for i, (v, s) in enumerate(zip(pair[0], START, strict=True)) if v != s
        )
        watts = {
            (): 100,
            (0,): 88,
            (1,): 92,
            (2,): 93,
            (3,): 94,
            (0, 3): pair_watts,
        }.get(active, 99)
        return {
            **row,
            "avg_voltage_mv": 980 if active else 1000,
            "avg_fps": 100,
            "avg_power_w": watts,
        }

    board.adjust = adjusted
    result = run_boundary_scan(
        START,
        limits,
        set_pair=board.set,
        measure=board.measure,
        log=board.log.append,
        journal_path=board.path,
        probe_seconds=4,
        final_seconds=10,
    )
    rows = result["boundary_trials"]
    subset = (START[0] - 10, START[1], START[2], START[3] - 10, *START[4:])
    refinements = [r for r in rows if r["stage"] == "Full efficiency subset refinement"]
    vectors = [r["offsets_mv"] for r in refinements]
    assert 0 < len(set(vectors)) == len(vectors) <= 12
    assert (
        subset in vectors
    )  # Starting at four and removing one alone cannot reach this pair.
    assert all(
        r["duration_s"] == 10
        and all(rows[n]["offsets_mv"] == START for n in r["control_trials"])
        for r in refinements
    )
    best = result["measured_profiles"]["efficiency"]
    assert best["offsets_mv"] == (A if pair_watts == 88 else subset)
    assert best["energy_per_frame_j"] == pair_watts / 100
    assert best["control_energy_per_frame_j"] == 1
    assert best["energy_per_frame_change_pct"] == pytest.approx(pair_watts - 100)
    if pair_watts == 87.6:
        assert rows[best["repeat_trial"]]["stage"] == "Full close-finalist repeat"
        assert rows[best["repeat_trial"]]["offsets_mv"] == subset
    assert board.actual == (START, -25)


@pytest.mark.parametrize("repeat", [False, True])
def test_control_noise_retries_without_blacklisting_restored_candidate(
    tmp_path, repeat
):
    board = Board(tmp_path)

    def drift(pair, row):
        if pair[0] == START and (
            len(board.measurements) == 4 or repeat and len(board.measurements) == 7
        ):
            return {**row, "avg_fps": 104}
        return row

    board.adjust = drift
    if repeat:
        with pytest.raises(RuntimeError, match="Bracketing controls drifted"):
            board.run()
    else:
        results = board.run()
        assert results["measured_profiles"]["efficiency"]["offsets_mv"] == AB
        assert any("comparison_error" in r for r in results["boundary_trials"])
    assert board.measurements.count(((A, -25), 4)) == 2
    assert board.actual == (START, -25)
    assert json.loads(board.path.read_text())["unsafe"] == []


def _model_scan(tmp_path, count, floor, metrics):
    original = (0,) * 6
    board = Board(tmp_path)
    board.metrics = {}
    board.adjust = lambda pair, row: {**row, **metrics(pair[0][:count])}
    result = run_boundary_scan(
        original,
        ((floor, 0),) * count + ((0, 0),) * (6 - count),
        set_pair=board.set,
        measure=board.measure,
        journal_path=board.path,
        log=board.log.append,
        probe_seconds=4,
        final_seconds=10,
    )
    assert board.actual == (original, -25)
    return result


@pytest.mark.parametrize(
    ("active", "noise_seed"), [(1, 0), (1, 1), (2, None), (3, None)]
)
def test_fractional_response_descends_past_weak_gains_then_leaves_stability_margin(
    tmp_path, active, noise_seed
):
    rng = random.Random(noise_seed)

    def metrics(values):
        voltage = 1100 + sum(values) / len(values)
        watts = 100 * (0.25 + 0.75 * (voltage / 1100) ** 2)
        return {
            "avg_voltage_mv": voltage,
            "avg_power_w": watts
            * (1 + rng.uniform(-0.004, 0.004) if noise_seed is not None else 1),
            "avg_fps": 100
            * (1 + rng.uniform(-0.004, 0.004) if noise_seed is not None else 1),
            "q2rtx_passed": min(values) >= -100,
        }

    result = _model_scan(tmp_path, active, -200, metrics)
    row = result["measured_profiles"]["efficiency"]
    # First failure is -110 mV. Do not select the edge (-100), or stop at
    # -20/-30 because each 10 mV change contributed less than 1% in isolation.
    assert all(-90 <= v <= -70 for v in row["offsets_mv"][:active])
    assert row["energy_per_frame_change_pct"] < -9
    assert len(result["journal_unsafe"]) == active
    assert all(
        "workload failure" in stop["stop"]
        for stop in result["boundary_stop_reasons"][:active]
    )


def test_relax_pair_after_joint_failure_instead_of_dropping_an_index(tmp_path):
    def metrics(values):
        drop = -sum(values) / 2
        return {
            "avg_voltage_mv": 1000 - drop,
            "avg_power_w": 100 - drop,
            "q2rtx_passed": min(values) >= -30 and sum(values) >= -40,
        }

    result = _model_scan(tmp_path, 2, -30, metrics)
    best = result["measured_profiles"]["efficiency"]
    assert sorted(best["offsets_mv"][:2]) == [-30, -10]
    assert best["duration_s"] == 10
    assert best["offsets_mv"] in {
        r["offsets_mv"]
        for r in result["boundary_trials"]
        if r["stage"] == "Full efficiency subset refinement"
    }


def test_joint_response_can_qualify_when_no_single_index_measures_a_gain(tmp_path):
    def metrics(values):
        drop = -max(values)
        return {"avg_voltage_mv": 1000 - drop, "avg_power_w": 100 - drop}

    result = _model_scan(tmp_path, 3, -20, metrics)
    assert result["measured_profiles"]["efficiency"]["offsets_mv"] == (
        -20,
        -20,
        -20,
        0,
        0,
        0,
    )


@pytest.mark.parametrize(
    ("cap", "residency", "accepted"),
    [
        (300, 1, True),
        (300, 0.79, False),
        (285, 1, False),
        (None, 0, False),
    ],
)
def test_power_limited_efficiency_at_higher_achieved_clock_requires_matching_cap_evidence(
    tmp_path, cap, residency, accepted
):
    def metrics(values):
        test = values[0] != 0
        return {
            "avg_voltage_mv": 1000,
            "avg_clock_mhz": 3016 if test else 2900,
            "avg_power_w": 300,
            "avg_fps": 104 if test else 100,
            "power_cap_w": cap if test else 300,
            "cap_residency_fraction": residency if test else 1,
        }

    result = _model_scan(tmp_path, 1, -10, metrics)
    efficiency = result["measured_profiles"]["efficiency"]
    assert efficiency["stock_fallback"] is not accepted
    assert efficiency["voltage_drop_mv"] == 0
    if accepted:
        assert efficiency["efficiency_evidence"] == "power-limited efficiency gain"
        assert efficiency["scores"]["efficiency"] == pytest.approx(1.04)


@pytest.mark.parametrize("boosted_fps", [100, 110])
def test_optional_clock_scan_preserves_a_faster_confirmed_voltage_only_profile(
    tmp_path, boosted_fps
):
    board = Board(tmp_path)
    board.metrics = {A: (100, 75, 980), B2: (118, 100, 999)}
    board.adjust = lambda pair, row: (
        {**row, "avg_fps": boosted_fps} if pair[1] != -25 else row
    )
    profiles = board.run(start_core_mhz=-25, target_core_mhz=0)["measured_profiles"]
    assert profiles["efficiency"]["offsets_mv"] == A
    assert profiles["performance"]["offsets_mv"] == B2
    assert profiles["performance"]["clock_fallback"]
    assert profiles["performance"]["core_mhz"] == -25
    assert profiles["performance"]["avg_fps"] == 118


def test_unproven_extra_edits_need_a_marginal_gain_over_an_established_curve(tmp_path):
    rng = random.Random(1)

    def metrics(values):
        voltage = 1100 + values[0]
        return {
            "avg_voltage_mv": voltage,
            "avg_power_w": 100
            * (0.25 + 0.75 * (voltage / 1100) ** 2)
            * (1 + rng.uniform(-0.004, 0.004)),
            "avg_fps": 100 * (1 + rng.uniform(-0.004, 0.004)),
            "q2rtx_passed": min(values) >= -100,
        }

    result = _model_scan(tmp_path, 6, -110, metrics)
    assert result["measured_profiles"]["efficiency"]["offsets_mv"] == (
        -90,
        0,
        0,
        0,
        0,
        0,
    )
    assert any(
        r["stage"] == "Full marginal confirmation of unproven edits"
        for r in result["boundary_trials"]
    )


def test_added_weak_indices_can_qualify_together_against_the_established_curve(
    tmp_path,
):
    def metrics(values):
        drop = -values[0] - (max(values[1:]) if values[0] < 0 else 0)
        return {"avg_voltage_mv": 1000 - drop, "avg_power_w": 100 - drop}

    result = _model_scan(tmp_path, 3, -20, metrics)
    best = result["measured_profiles"]["efficiency"]
    assert best["offsets_mv"] == (-20, -20, -20, 0, 0, 0)
    marginal = result["boundary_trials"][best["marginal_trial"]]
    assert marginal["voltage_drop_mv"] == 20
    assert {
        result["boundary_trials"][i]["offsets_mv"] for i in marginal["control_trials"]
    } == {(-20, 0, 0, 0, 0, 0)}


def test_ladder_stops_at_the_shared_scan_floor_without_a_failure(tmp_path):
    def metrics(values):
        drop = -sum(values) / len(values)
        return {"avg_voltage_mv": 1100 - drop, "avg_power_w": 100 - drop / 4}

    result = _model_scan(tmp_path, 1, -200, metrics)
    probed = [
        r["offsets_mv"][0]
        for r in result["boundary_trials"]
        if r["stage"] == "Index 1 probe"
    ]
    assert min(probed) == -110
    assert result["boundary_stop_reasons"][0]["stop"] == "scan floor -110 mV"
    # Untested headroom below the software floor: back off like the global scan.
    efficiency = result["measured_profiles"]["efficiency"]
    assert efficiency["offsets_mv"][0] == -90
    assert all(
        r["offsets_mv"][0] >= -90
        for r in result["boundary_trials"]
        if r["stage"].startswith("Full")
    )
    assert "(lower bound -110 mV)" in describe_boundary_scan(
        (0,) * 6, ((-200, 0),) * 6
    )


def test_start_below_the_scan_floor_is_kept_without_probes(tmp_path):
    original = (-130, 0, 0, 0, 0, 0)
    board = Board(tmp_path)
    board.actual = (original, -25)
    result = run_boundary_scan(
        original,
        ((-200, 0),) + ((0, 0),) * 5,
        set_pair=board.set,
        measure=board.measure,
        journal_path=board.path,
        log=board.log.append,
        probe_seconds=4,
        final_seconds=10,
    )
    assert result["boundary_stop_reasons"][0]["probe_count"] == 0
    assert all(pair[0] == original for pair, _ in board.measurements)
    assert result["measured_profiles"]["efficiency"]["offsets_mv"] == original
