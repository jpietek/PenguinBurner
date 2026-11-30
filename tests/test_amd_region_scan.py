import json
from collections.abc import Callable

import pytest

from auto_uv.amd_region_scan import run_reference_scan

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

    def measure(self, seconds):
        self.measured.append((self.steps, seconds))
        watts, fps = {A: (85, 100), B: (98, 105), AB: (78, 109)}.get(
            self.steps, (100, 100)
        )
        groups = [
            {
                "reference_mv": ref / 4,
                "sample_count": 5 if i < 2 else 0,
                "avg_clock_mhz": 2300 if i < 2 else None,
                "avg_voltage_mv": ref / 4 if i < 2 else None,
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

    def run(self):
        return run_reference_scan(
            ORIGINAL,
            set_steps=self.write,
            measure=self.measure,
            log=self.log.append,
            journal_path=self.journal,
            probe_seconds=4,
            final_seconds=10,
        )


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
    assert efficiency["voltage_regions"][2]["clock_change_mhz"] is None
    assert not efficiency["stock_fallback"]
    # A combination nominated for efficiency also competes on its measured FPS.
    assert performance["steps_down"] == AB
    assert all(not any(steps[2:]) for steps in scan.applied)
    assert scan.steps == STOCK
    assert [s for s, d in scan.measured if d == 4 and any(s)] == [
        A,
        B,
        (2, 0, 0, 0, 0),
        (0, 2, 0, 0, 0),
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


def test_final_stock_drift_invalidates_whole_ranking(tmp_path):
    scan = Scan(tmp_path)

    def drift(steps, seconds, row):
        if steps == STOCK and scan.measured.count((STOCK, 10)) == 3:
            row["avg_power_w"] = 120
        return row

    scan.adjust = drift
    with pytest.raises(RuntimeError, match="baseline drift"):
        scan.run()
    assert scan.measured[-1] == (STOCK, 10)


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
