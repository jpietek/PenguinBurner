import ctypes
import hashlib
import json

import pytest

from auto_uv.amd_sweep import AmdScanResult, run_amd_scan, rung_budget, scan_offsets
from stability import amd_opencl

CARD = "0001:2b:00.0"
BOARD = "1002:73ff/1043:05ab/c1/unique1234"


def journal_name(bdf=CARD, board=BOARD):
    return f"{bdf}-{hashlib.sha256(board.encode()).hexdigest()}.json"


def test_voltage_ladder_bound_restore_and_separate_final_verification(tmp_path):
    offset = [-5]
    workloads = []

    def stress(bdf, seconds):
        assert bdf == CARD
        workloads.append((offset[-1], seconds))
        return offset[-1] > -50

    def run():
        return run_amd_scan(
            CARD, board_id=BOARD, voltage_range_mv=(-350, 0), read_offset=lambda: offset[-1],
            write_offset=offset.append, stress=stress, journal_dir=tmp_path,
        )

    assert run() == AmdScanResult(-40, -20, -50)
    # 20 mV strides until -60 fails, then the chosen 10 mV step between -40 and -60.
    assert workloads == [(-5, 0), (-20, 60), (-40, 60), (-60, 60), (-50, 60), (-20, 120)]
    assert offset[-1] == -5
    workloads.clear()
    assert run() == AmdScanResult(-40, -20, None)
    assert (-50, 60) not in workloads


@pytest.mark.parametrize(
    "driver_range,step,budget",
    [((-350, 0), 10, (6, 6)), ((-350, 0), 5, (6, 8)), ((-350, 0), 1, (6, 12)), ((-30, 0), 5, (3, 4))],
)
def test_coarse_to_fine_search_bounds_the_rung_count(driver_range, step, budget):
    # A linear walk took 12 rungs at 10 mV and 23 at 5 mV to -110 mV, and 7 on Navi 23's -30 mV range,
    # where a 10 mV first stride keeps an early edge's first overshoot small.
    assert rung_budget(scan_offsets(driver_range, step, None, None)) == budget


def test_interrupted_rung_record_is_bound_to_the_selected_card(tmp_path):
    other_card = "0000:2b:00.0"
    (tmp_path / journal_name()).write_text('{"in_progress_mv": -30, "limit_mv": null}')
    (tmp_path / journal_name(other_card)).write_text('{"in_progress_mv": 0, "limit_mv": null}')
    writes = [0]
    result = run_amd_scan(
        CARD, board_id=BOARD, voltage_range_mv=(-200, 0), read_offset=lambda: writes[-1], write_offset=writes.append,
        stress=lambda *_: True, journal_dir=tmp_path,
    )
    assert result == AmdScanResult(-20, 0, None)
    assert min(writes) == -20
    assert json.loads((tmp_path / journal_name()).read_text())["limit_mv"] == -30
    assert json.loads((tmp_path / journal_name(other_card)).read_text())["in_progress_mv"] == 0


@pytest.mark.parametrize("boundary", ["no_range", "no_readback", "no_icd", "cancel", "partial_write", "drift", "final"])
def test_unavailable_or_interrupted_scan_never_recommends_an_offset(boundary, tmp_path):
    writes = [-5]

    def stress(bdf, seconds):
        if seconds == 0 and boundary == "no_icd":
            raise RuntimeError("no matching ICD")
        if seconds == 60 and boundary == "cancel":
            raise KeyboardInterrupt
        if seconds == 60 and boundary == "drift":
            writes.append(-2)
        return not (seconds == 120 and boundary == "final")

    def apply(value):
        writes.append(value)
        if boundary == "partial_write" and value == 0:
            raise RuntimeError("write failed after commit")

    with pytest.raises((RuntimeError, KeyboardInterrupt)):
        run_amd_scan(
            CARD, board_id=BOARD, voltage_range_mv=None if boundary == "no_range" else (-20, 0),
            read_offset=lambda: None if boundary == "no_readback" else writes[-1],
            write_offset=apply, stress=stress, journal_dir=tmp_path,
        )
    assert writes[-1] == -5
    if boundary in ("no_range", "no_readback", "no_icd"):
        assert writes == [-5]


@pytest.mark.parametrize("driver_range,lowest", [((-350, 0), -110), ((-25, 0), -20)])
def test_respects_driver_and_experimental_floor(tmp_path, driver_range, lowest):
    writes = [0]
    result = run_amd_scan(
        CARD, board_id=BOARD, voltage_range_mv=driver_range, read_offset=lambda: writes[-1], write_offset=writes.append,
        stress=lambda *_: True, journal_dir=tmp_path,
    )
    assert min(writes) == result.deepest_passed_mv == lowest
    assert writes[-1] == 0


def test_khr_full_bdf_and_amd_extension_without_domain(tmp_path):
    class ICD:
        khr = True

        def clGetDeviceInfo(self, device, field, _size, data, _):
            if field == 0x410F:
                if not self.khr:
                    return -30
                data[:] = (1, 43, 0, 0)
            else:
                data[0], data[21] = 1, 43
            return 0

    icd = ICD()
    assert amd_opencl._pci_bdf(icd, 1, tmp_path) == CARD
    icd.khr = False
    assert amd_opencl._pci_bdf(icd, 1, tmp_path) is None
    (tmp_path / CARD).mkdir()
    assert amd_opencl._pci_bdf(icd, 1, tmp_path) == CARD
    (tmp_path / "0000:2b:00.0").mkdir()
    assert amd_opencl._pci_bdf(icd, 1, tmp_path) is None


def test_device_selection_requires_both_vendor_and_exact_full_bdf(monkeypatch):
    class ICD:
        def clGetPlatformIDs(self):
            pass

        def clGetDeviceIDs(self):
            pass

        def clGetDeviceInfo(self, device, field, _size, data, _):
            ctypes.cast(data, ctypes.POINTER(ctypes.c_uint))[0] = 0x10DE if device == 1 else 0x1002
            return 0

    def ids(_call, *args):
        return [0] if not args else [1, 2, 3]

    monkeypatch.setattr(amd_opencl, "_ids", ids)
    monkeypatch.setattr(amd_opencl, "_pci_bdf", lambda _lib, dev, _sysfs: "0000:2b:00.0" if dev == 2 else CARD)
    assert amd_opencl._select_device(ICD(), CARD) == 3
    with pytest.raises(RuntimeError, match="No AMD OpenCL GPU matches"):
        amd_opencl._select_device(ICD(), "0002:2b:00.0")


@pytest.mark.parametrize("failure,limit", [(amd_opencl.AmdWorkloadInterrupted, -40), (RuntimeError, None), (KeyboardInterrupt, None)])
def test_negative_worker_loss_bounds_retries_while_setup_and_cancel_restore(tmp_path, failure, limit):
    writes = [-5]

    def stress(bdf, seconds):
        if writes[-1] == -40:
            raise failure("worker stopped")
        return True

    with pytest.raises(failure):
        run_amd_scan(
            CARD, board_id=BOARD, voltage_range_mv=(-100, 0), read_offset=lambda: writes[-1], write_offset=writes.append,
            stress=stress, journal_dir=tmp_path,
        )
    assert writes[-1] == -5
    assert json.loads((tmp_path / journal_name()).read_text()) == {"in_progress_mv": None, "limit_mv": limit}


def test_worker_rejects_negative_duration_and_orphaned_launch():
    import subprocess
    import sys

    for args, detail in ((["-1"], "negative"), (["0", "--parent-pid", "0"], "parent scan")):
        result = subprocess.run(
            [sys.executable, "-m", "stability.amd_opencl", CARD, *args], capture_output=True, text=True,
        )
        assert result.returncode != 0 and detail in result.stderr


def test_driver_reset_that_drops_the_tested_offset_bounds_future_retries(tmp_path):
    writes = [-5]
    def stress(bdf, seconds):
        if writes[-1] == -40:
            writes.append(0)
        return True
    with pytest.raises(RuntimeError, match="Offset readback"):
        run_amd_scan(
            CARD, board_id=BOARD, voltage_range_mv=(-100, 0), read_offset=lambda: writes[-1], write_offset=writes.append,
            stress=stress, journal_dir=tmp_path,
        )
    assert writes[-1] == -5
    assert json.loads((tmp_path / journal_name()).read_text())["limit_mv"] == -40


def test_boards_swapped_in_one_slot_have_independent_limits_and_ignore_legacy_records(tmp_path):
    legacy = tmp_path / f"{CARD}.json"
    legacy.write_text('{"in_progress_mv": 0, "limit_mv": null}')
    writes = [0]

    def scan(board, failure):
        return run_amd_scan(
            CARD, board_id=board, voltage_range_mv=(-60, 0),
            read_offset=lambda: writes[-1], write_offset=writes.append,
            stress=lambda *_: writes[-1] != failure, journal_dir=tmp_path,
        )

    first = scan(BOARD, -40)
    assert (first.deepest_passed_mv, first.first_unstable_mv) == (-30, -40)
    replacement = "1002:7550/1da2:0001/c0/unique5678"
    assert scan(replacement, -60).deepest_passed_mv == -50
    assert scan(BOARD, None).deepest_passed_mv == -30
    assert json.loads(legacy.read_text())["in_progress_mv"] == 0
    assert {p.name for p in tmp_path.iterdir()} == {legacy.name, journal_name(), journal_name(CARD, replacement)}
    assert all("unique" not in p.name + p.read_text() for p in tmp_path.iterdir())


def test_missing_board_identity_refuses_scan_before_read_or_write(tmp_path):
    with pytest.raises(RuntimeError, match="board identity"):
        run_amd_scan(
            CARD, board_id="", voltage_range_mv=(-60, 0),
            read_offset=lambda: pytest.fail("read before board identity"),
            write_offset=lambda _: pytest.fail("write before board identity"),
            journal_dir=tmp_path,
        )
    assert not list(tmp_path.iterdir())


def test_unavailable_graphics_final_does_not_blacklist_passing_opencl_offset(tmp_path):
    settings = [-5]

    def graphics(_pci, seconds):
        if seconds > 1:
            raise OSError("vulkaninfo disappeared")
        return True

    with pytest.raises(OSError, match="vulkaninfo"):
        run_amd_scan(CARD, board_id=BOARD, voltage_range_mv=(-30, 0), read_offset=lambda: settings[-1],
                     write_offset=settings.append, stress=lambda *args: True, graphics_check=graphics,
                     journal_dir=tmp_path)
    assert settings[-1] == -5
    assert json.loads((tmp_path / journal_name()).read_text()) == {"in_progress_mv": None, "limit_mv": None}


class ScanCard:
    def __init__(self, path):
        self.path = path
        self.original = (-5, 2450, 1000)
        self.settings = self.original
        self.workloads = []
        self.moves = []

    def apply(self, voltage, core, memory):
        self.moves.append((voltage, core, memory))
        self.settings = (voltage, core, memory)

    def scan(self, *, verdict=None, mode="performance", memory_ceiling: int | None = 1033, **options):
        def check(kind, bdf, seconds):
            assert bdf == CARD
            entry = (kind, seconds, *self.settings)
            self.workloads.append(entry)
            return True if verdict is None else verdict(*entry)

        args = {
            "voltage_range_mv": (-45, 0), "step_mv": 10, "mode": mode,
            "read_offset": lambda: self.settings[0], "read_clock": lambda: self.settings[1],
            "read_memory": lambda: self.settings[2],
            "write_offset": lambda v: self.apply(v, self.original[1], self.original[2]),
            "write_clocked": lambda v, c: self.apply(v, c, self.original[2]),
            "write_memory_clocked": self.apply, "clock_ceiling_mhz": 2509,
            "memory_ceiling_mhz": memory_ceiling, "rung_seconds": 2, "final_seconds": 4,
            "stress": lambda b, sec: check("opencl", b, sec),
            "graphics_check": lambda b, sec: check("q2rtx", b, sec),
        }
        args.update(options)
        return run_amd_scan(CARD, board_id=BOARD, journal_dir=self.path, **args)


def test_modes_verify_actual_voltage_core_and_memory_on_each_final(tmp_path):
    card = ScanCard(tmp_path)
    result = card.scan()
    assert result == AmdScanResult(-40, -20, None, 2450, 2509, 1033)
    finals = [entry for entry in card.workloads if entry[1] == 4]
    assert finals == [
        (load, 4, -20, core, memory)
        for core, memory in ((2450, 1000), (2509, 1000), (2509, 1033))
        for load in ("opencl", "q2rtx")
    ]
    screen = [entry[2:] for entry in card.workloads if entry[:2] == ("opencl", 2)]
    assert screen == [
        *((v, 2450, 1000) for v in range(-10, -41, -10)),  # a shallow range starts at 10 mV strides
        (-20, 2475, 1000), (-20, 2500, 1000), (-20, 2509, 1000),
        (-20, 2509, 1025), (-20, 2509, 1033),
    ]
    assert card.settings == card.original
    card.workloads.clear()
    result = card.scan(mode="efficiency", memory_ceiling=None, clock_ceiling_mhz=None, read_clock=None)
    assert result.verified_offset_mv == -20 and result.performance_ceiling_mhz is None
    assert {e[3:] for e in card.workloads} == {(2450, 1000)}


@pytest.mark.parametrize("fail_at,expected_core", [(2500, 2475), (2475, None)])
def test_screened_clock_requires_its_own_final_and_retry_stays_below_failed_clock(tmp_path, fail_at, expected_core):
    card = ScanCard(tmp_path)

    def verdict(load, seconds, _voltage, core, _memory):
        return not (load == "q2rtx" and seconds == 4 and core >= fail_at)

    first = card.scan(memory_ceiling=None, verdict=verdict)
    assert (first.verified_offset_mv, first.performance_ceiling_mhz) == (-20, expected_core)
    assert card.settings == card.original
    if expected_core is not None:
        assert card.workloads[-2:] == [(load, 4, -20, expected_core, 1000) for load in ("opencl", "q2rtx")]
    card.workloads.clear()
    retry = card.scan(memory_ceiling=None)
    assert retry == first
    assert all(core < fail_at for _, _, _, core, _ in card.workloads)


def test_vram_failure_keeps_verified_core_candidate_without_promoting_failed_memory(tmp_path):
    card = ScanCard(tmp_path)
    result = card.scan(verdict=lambda _load, _s, _v, _c, m: m <= 1000)
    assert result.performance_ceiling_mhz == 2509 and result.performance_memory_mhz is None
    assert card.settings == card.original
    assert max(m for _, _, _, _, m in card.workloads) == 1025


@pytest.mark.parametrize("failure,expected_limit", [(KeyboardInterrupt, None), (OSError, None), (amd_opencl.AmdWorkloadInterrupted, 1033)])
def test_cancel_setup_failure_and_inconclusive_gpu_loss_in_memory_final(tmp_path, failure, expected_limit):
    card = ScanCard(tmp_path)
    def verdict(load, seconds, _v, _c, mem):
        if mem == 1033 and load == "q2rtx" and seconds == 4:
            raise failure("workload stopped")
        return True
    with pytest.raises(failure):
        card.scan(verdict=verdict)
    assert card.settings == card.original
    journal, = tmp_path.glob("*-memory.json")
    assert json.loads(journal.read_text()) == {"in_progress_mhz": None, "limit_mhz": expected_limit}


def test_clock_interruption_marker_is_scoped_to_board_voltage_and_for_vram_to_core(tmp_path):
    card = ScanCard(tmp_path)
    card.scan()
    core_journal, = tmp_path.glob("*-core.json")
    memory_journal, = tmp_path.glob("*-memory.json")
    interrupted = '{"limit_mhz": null, "in_progress_mhz": %d}'
    core_journal.write_text(interrupted % 2509)
    memory_journal.write_text(interrupted % 1025)
    result = card.scan()
    assert result.performance_ceiling_mhz == 2500
    assert result.performance_memory_mhz == 1033  # independent at the lower core ceiling
    result = card.scan(floor_mv=-30)
    assert result.verified_offset_mv == -10 and result.performance_ceiling_mhz == 2509
    assert result.performance_memory_mhz == 1033
    assert card.settings == card.original


def test_partial_pair_write_restores_baseline_and_clears_software_failure(tmp_path):
    card = ScanCard(tmp_path)
    def partial_write(voltage, core, memory):
        if memory > 1000:
            card.apply(voltage, core, memory)
            raise RuntimeError("joint write failed after setting voltage")
        card.apply(voltage, core, memory)
    with pytest.raises(RuntimeError, match="joint write"):
        card.scan(write_memory_clocked=partial_write)
    assert card.settings == card.original
    journal, = tmp_path.glob("*-memory.json")
    assert json.loads(journal.read_text()) == {"in_progress_mhz": None, "limit_mhz": None}


def test_explicit_mode_rejects_missing_graphics_workload_before_probe_or_write(tmp_path):
    card = ScanCard(tmp_path)
    with pytest.raises(ValueError, match="OpenCL and Q2RTX"):
        card.scan(graphics_check=None)
    assert card.moves == [] and card.workloads == []


def signed_scan(card, initial, target, fps, *, verdict=None):
    card.settings = card.original = (-5, initial, 1000)
    return card.scan(
        verdict=verdict, memory_ceiling=None, clock_ceiling_mhz=None, signed_core=True,
        clock_offset_target_mhz=target, read_memory=None,
        measure_core_fps=lambda _pci, seconds: fps(card.settings[1], seconds),
    )


@pytest.mark.parametrize("failed,expected", [(-25, None), (0, -25)])
def test_signed_limit_prevents_resuming_at_failed_negative_or_zero_offset(tmp_path, failed, expected):
    card = ScanCard(tmp_path)
    # Earlier absolute-clock journals cannot collide with signed zero or negative clock fields.
    base = tmp_path / journal_name()
    base.with_name(f"{base.stem}--20mv-core.json").write_text('{"limit_mhz":5,"in_progress_mhz":null}')
    result = signed_scan(card, -50, 25, lambda c, _s: 100 + c,
                         verdict=lambda kind, _s, _v, c, _m: not (kind == "opencl" and c == failed))
    assert result.performance_sclk_offset_mhz == expected
    assert card.settings == card.original
    journal, = tmp_path.glob("*-sclk-offset-*-core.json")
    assert json.loads(journal.read_text()) == {"in_progress_mhz": None, "limit_mhz": failed}
    card.moves.clear()
    retry = signed_scan(card, -50, 25, lambda c, _s: 100 + c)
    assert retry == result
    assert all(core < failed for _, core, _ in card.moves)


def test_all_slower_signed_finalists_keep_baseline_without_blacklisting(tmp_path):
    card = ScanCard(tmp_path)
    result = signed_scan(card, -25, 30, lambda clock, _s: 120 if clock == -25 else 110 - clock / 10)
    assert result.performance_sclk_offset_mhz is None and result.efficiency_sclk_offset_mhz == -25
    assert result.verified_q2rtx_fps == result.voltage_only_q2rtx_fps == 120
    assert [row["sclk_offset_mhz"] for row in result.core_q2rtx_trials] == [30, 25, 0]
    journal, = tmp_path.glob("*-sclk-offset-*-core.json")
    assert json.loads(journal.read_text()) == {"in_progress_mhz": None, "limit_mhz": None}
    assert card.settings == card.original


@pytest.mark.parametrize("failure", [float("nan"), 0, KeyboardInterrupt(), amd_opencl.AmdWorkloadInterrupted("reset")])
def test_unmeasured_lost_or_cancelled_signed_finalist_restores_original(tmp_path, failure):
    card = ScanCard(tmp_path)

    def fps(core, _seconds):
        if core == -25:
            return 100
        if isinstance(failure, BaseException):
            raise failure
        return failure

    with pytest.raises(type(failure) if isinstance(failure, BaseException) else RuntimeError):
        signed_scan(card, -25, 0, fps)
    assert card.settings == card.original
    journal, = tmp_path.glob("*-sclk-offset-*-core.json")
    blocked = 0 if isinstance(failure, amd_opencl.AmdWorkloadInterrupted) else None
    assert json.loads(journal.read_text())["limit_mhz"] == blocked


def test_run_stopped_on_the_stock_rung_does_not_block_the_next_scan(tmp_path):
    from auto_uv.amd_sweep import _previous_limit

    journal = tmp_path / "record.json"
    journal.write_text('{"in_progress_mv": 0, "limit_mv": null}')
    assert _previous_limit(journal) is None
    journal.write_text('{"in_progress_mv": 0, "limit_mv": -30}')
    assert _previous_limit(journal) == -30
    journal.write_text('{"in_progress_mv": -15, "limit_mv": -30}')
    assert _previous_limit(journal) == -15


@pytest.mark.parametrize("final_failure", [False, True])
def test_full_voltage_ladder_retreats_from_failures_and_remembers_them(tmp_path, final_failure):
    offset = [-5]
    renders = []

    def stress(_bdf, seconds):
        return not (final_failure and offset[-1] == -70 and seconds == 120)

    def graphics(_bdf, _seconds):
        renders.append(offset[-1])
        return final_failure or offset[-1] != -55

    def scan():
        return run_amd_scan(
            CARD, board_id=BOARD, voltage_range_mv=(-70, 0), step_mv=5,
            read_offset=lambda: offset[-1], write_offset=offset.append,
            stress=stress, graphics_check=graphics, measure_voltage=lambda *_: {"offset": offset[-1]},
            journal_dir=tmp_path,
        )

    result = scan()
    failed = -70 if final_failure else -55
    assert result.first_unstable_mv == failed
    assert result.tested_offsets_mv == tuple(range(-5, failed - 1, -5))
    assert renders == [-5, *result.tested_offsets_mv]
    assert result.verified_offset_mv == (-50 if final_failure else -30)
    assert result.stock_q2rtx == {"offset": 0}
    assert result.verified_voltage_q2rtx == {"offset": result.verified_offset_mv}
    assert offset[-1] == -5
    retry = scan()
    assert min(retry.tested_offsets_mv) > failed
    assert retry.verified_offset_mv >= failed + 20
    assert retry.first_unstable_mv is None and offset[-1] == -5


def _rx_measurement(seconds, *, mv=1040, mhz=2460, fps=61):
    return dict(avg_fps=fps, avg_clock_mhz=mhz, avg_voltage_mv=mv, avg_power_w=140, power_cap_w=145,
                temperature_c=71, measured_s=seconds)


def test_rx6600_xt_ranks_screens_and_rechecks_clock_and_vram_under_the_same_cap(tmp_path):
    card = ScanCard(tmp_path)

    def measure(_bdf, seconds):
        offset, core, memory = card.settings
        if offset == 0:
            return _rx_measurement(seconds, mv=1100, mhz=2400, fps=60)
        if core == 2450:
            return _rx_measurement(seconds, mv=1030, mhz=2420)
        if memory > 1000:
            return _rx_measurement(seconds, fps=65 if seconds == 30 else 60)
        if core == 2509:
            return _rx_measurement(seconds, fps=61)
        if core == 2500:
            return _rx_measurement(seconds, mv=1040 if seconds == 30 else 1090, fps=64)
        return _rx_measurement(seconds, fps=62)

    result = card.scan(measure_voltage=measure, rung_seconds=60, final_seconds=120)
    assert result.performance_ceiling_mhz == 2475 and result.performance_memory_mhz is None
    assert result.performance_q2rtx is not None and result.performance_q2rtx["avg_fps"] == 62
    trials = result.performance_trials
    assert [r["ceiling_mhz"] for r in trials if r["final"]] == [2500, 2475, 1025, 1033]
    assert "voltage" in trials[3]["rejection"] and "FPS" in trials[-1]["rejection"]
    assert card.settings == card.original
    assert all(json.loads(p.read_text())["limit_mhz"] is None for p in tmp_path.glob("*-core.json"))


@pytest.mark.parametrize("change", [
    {"avg_clock_mhz": 2411}, {"avg_voltage_mv": 1076}, {"avg_fps": 60.5},
    {"avg_power_w": None}, {"power_cap_w": 160}, {"temperature_c": 90},
    {"avg_voltage_mv": float("nan")}, {"measured_s": 90},
])
def test_rx6600_xt_rejects_unproven_gains(tmp_path, change):
    card = ScanCard(tmp_path)

    def measure(_bdf, seconds):
        offset, core, _ = card.settings
        if offset == 0:
            return _rx_measurement(seconds, mv=1100, mhz=2400, fps=60)
        return _rx_measurement(seconds) | (change if core > 2450 else {})

    result = card.scan(measure_voltage=measure, rung_seconds=60, final_seconds=120)
    assert result.verified_offset_mv == -40
    assert result.performance_ceiling_mhz is result.performance_q2rtx is None
    assert all(row["domain"] == "core" for row in result.performance_trials)
    assert card.settings == card.original


def test_rx6600_xt_unavailable_telemetry_skips_clock_writes(tmp_path):
    card = ScanCard(tmp_path)
    result = card.scan(measure_voltage=lambda *_: {"avg_fps": 59})
    assert result.verified_offset_mv == -40
    assert "telemetry" in (result.performance_skip_reason or "")
    assert all(core == 2450 for _, core, _ in card.moves)


def test_rx6600_xt_final_failure_blocks_higher_ranked_clock_retry(tmp_path):
    card = ScanCard(tmp_path)

    def measure(_bdf, seconds):
        if card.settings[0] == 0:
            return _rx_measurement(seconds, mv=1100, mhz=2400, fps=60)
        return _rx_measurement(seconds, fps=63 if card.settings[1] == 2475 else 62)

    result = card.scan(measure_voltage=measure, rung_seconds=60, final_seconds=120,
                       verdict=lambda _, seconds, mv, core, mem: not (seconds == 120 and core == 2475))
    assert result.performance_ceiling_mhz is None
    assert [c for _, s, _, c, _ in card.workloads if s == 120] == [2450, 2475]
    assert json.loads(next(tmp_path.glob("*-core.json")).read_text())["limit_mhz"] == 2475
    assert card.settings == card.original
