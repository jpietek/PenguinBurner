"""PCI-bound Radeon voltage-offset ladder, adapted from Tux Burner v0.99.

Copyright (C) 2026 Eugene Flanagin and PenguinBurner contributors.
SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeVar

from auto_uv.amd_performance import (
    MAX_FINALISTS,
    PERFORMANCE_GOAL,
    PerformanceMeasurements,
)
from common.atomic_write import atomic_write_json
from common.penguin_burner_paths import default_user_config_dir
from stability.amd_opencl import (
    AmdWorkloadInterrupted,
    check_amd_opencl,
    normalize_pci_bdf,
)

_WorkloadResult = TypeVar("_WorkloadResult")


@dataclass(frozen=True, slots=True)
class AmdScanResult:
    deepest_passed_mv: int
    verified_offset_mv: int
    first_unstable_mv: int | None
    efficiency_ceiling_mhz: int | None = None
    performance_ceiling_mhz: int | None = None
    performance_memory_mhz: int | None = None
    efficiency_sclk_offset_mhz: int | None = None
    performance_sclk_offset_mhz: int | None = None
    voltage_only_q2rtx_fps: float | None = None
    verified_q2rtx_fps: float | None = None
    core_q2rtx_trials: tuple[dict[str, int | float], ...] = ()
    tested_offsets_mv: tuple[int, ...] = ()
    voltage_search_stop: str | None = None
    stock_q2rtx: dict | None = None
    verified_voltage_q2rtx: dict | None = None
    performance_q2rtx: dict | None = None
    performance_trials: tuple[dict, ...] = ()
    performance_skip_reason: str | None = None


def _previous_limit(journal: Path, *, clock: bool = False, signed: bool = False) -> int | None:
    try:
        record = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Unreadable AMD scan record at {journal}") from exc
    unit = "mhz" if clock else "mv"
    progress_key, limit_key = f"in_progress_{unit}", f"limit_{unit}"
    if not isinstance(record, dict) or progress_key not in record or limit_key not in record:
        raise RuntimeError(f"Invalid AMD scan record at {journal}")
    limits = [v for v in (record[progress_key], record[limit_key]) if v is not None]
    if not clock:
        # A run stopped during the stock (0 mV) rung, for example by a closed terminal,
        # says nothing about undervolt stability. Retest stock instead of blocking every run.
        limits = [v for v in limits if v != 0]
    if any(type(v) is not int for v in limits) or (
        (clock and not signed and any(v <= 0 for v in limits)) or (not clock and any(v > 0 for v in limits))
    ):
        raise RuntimeError(f"Invalid AMD scan bound in {journal}")
    return (min if clock else max)(limits, default=None)


RUNG_SECONDS = 60
FINAL_SECONDS = 120
MARGIN_MV = 20
COARSE_STEP_MV = 20
SHALLOW_RANGE_MV = 40
SCAN_FLOOR_MV = -110
STEP_OPTIONS_MV = (1, 5, 10)


def uses_full_voltage_ladder(card: dict) -> bool:
    return (card.get("device_id"), card.get("device_revision")) == ("0x73ff", "0xc1")


def voltage_probe_seconds(offset_mv: int) -> tuple[int, int]:
    """OpenCL and measured Q2RTX seconds for an RX 6600 XT global offset."""
    if offset_mv >= -30:
        return 5, 10
    if offset_mv >= -60:
        return 10, 20
    return 15, 30


def voltage_ladder_summary(report: dict) -> str:
    if not report.get("voltage_search_stop"):
        return ""
    text = (
        f"Voltage search stopped ({report['voltage_search_stop']}). "
        f"Deepest short pass {report['deepest_passed_mv']:+d} mV, fully verified {report['verified_offset_mv']:+d} mV."
    )
    stock = report.get("stock_q2rtx") or {}
    final = report.get("performance_q2rtx") or report.get("verified_voltage_q2rtx") or {}
    if report.get("performance_skip_reason"):
        text += f" Higher clocks skipped ({report['performance_skip_reason']})."
    if not all(row.get("avg_power_w", 0) > 0 for row in (stock, final)):
        return text + " Insufficient telemetry to measure voltage and power savings."
    comparisons = []
    for row in (stock, final):
        fps, watts = row["avg_fps"], row["avg_power_w"]
        comparisons.append(
            f"{row['avg_voltage_mv']:.0f} mV, {row['avg_clock_mhz']:.0f} MHz, "
            f"{watts:.1f} W, {fps:.1f} FPS ({fps / watts:.3f} FPS/W)"
        )
    mv = final["avg_voltage_mv"] - stock["avg_voltage_mv"]
    mhz = final["avg_clock_mhz"] - stock["avg_clock_mhz"]
    watts_delta = final["avg_power_w"] - stock["avg_power_w"]
    return (
        f"{text} Q2RTX at zero offset averaged {comparisons[0]}. "
        f"The verified settings averaged {comparisons[1]} ({mv:+.1f} mV, {mhz:+.1f} MHz, {watts_delta:+.1f} W)."
    )


def default_step_mv(card: dict) -> int:
    return 5 if uses_full_voltage_ladder(card) or card.get("offset_range_source") == "navi23-experimental" else 10


def _scan_journal(pci_bdf: str, board_id: str, journal_dir: Path | None, clock_mhz: int | None = None, *, signed: bool = False) -> Path:
    if not isinstance(board_id, str) or not board_id.strip():
        raise RuntimeError(f"AMD Auto-UV requires a board identity from the daemon for {pci_bdf}")
    directory = journal_dir if journal_dir is not None else default_user_config_dir() / "amd-scans"
    board_key = hashlib.sha256(board_id.encode("utf-8")).hexdigest()
    if signed:
        board_key += "-sclk-offset"
    clock = f"-{clock_mhz}mhz" if clock_mhz is not None else ""
    return directory / f"{normalize_pci_bdf(pci_bdf)}-{board_key}{clock}.json"


def scan_offsets(
    limits: tuple[int, int] | None, step_mv: int, floor_mv: int | None, previous_limit: int | None,
) -> range:
    if limits is None or not (limits[0] < 0 <= limits[1]):
        raise RuntimeError("AMD Auto-UV requires a daemon-validated voltage offset range")
    if step_mv not in STEP_OPTIONS_MV:
        raise ValueError("Choose a voltage step of 1, 5 or 10 mV")
    lowest = max(limits[0], SCAN_FLOOR_MV)
    if floor_mv is not None and not lowest <= floor_mv < 0:
        raise ValueError(f"Choose a scan floor between {lowest} and -1 mV")
    floor = lowest if floor_mv is None else floor_mv
    if previous_limit is not None:
        floor = max(floor, previous_limit + 1)
    if floor > -step_mv:
        raise RuntimeError(
            f"No negative {step_mv} mV rung available above the selected or recorded limit; "
            "rerun with --amd-reset-history if it came from a crash unrelated to the GPU"
        )
    return range(0, floor - 1, -step_mv)


def core_clock_key(card: dict) -> str:
    """Choose the reported clock dialect even if its writable limits are unavailable."""
    if any(card.get(k) is not None for k in ("sclk_offset_mhz", "sclk_offset_min_mhz", "sclk_offset_max_mhz")):
        return "sclk_offset_mhz"
    return "sclk_max_mhz"


def clock_headroom(card: dict, domain: str) -> int:
    if core_clock_key(card) == "sclk_offset_mhz":
        if domain != "sclk" or card.get("sclk_limit_max_mhz") is not None:
            return 0
        low, current, limit = (card.get(k) for k in ("sclk_offset_min_mhz", "sclk_offset_mhz", "sclk_offset_max_mhz"))
        if type(low) is not int or type(current) is not int or type(limit) is not int:
            return 0
        if not low <= current <= limit:
            return 0
        return limit - current
    current, limit = card.get(f"{domain}_max_mhz"), card.get(f"{domain}_limit_max_mhz")
    return max(0, limit - current) if current is not None and limit is not None else 0


def clock_target_mhz(card: dict, boost_mhz: int) -> int | None:
    if boost_mhz == 0:
        return None
    if not 0 < boost_mhz <= clock_headroom(card, "sclk"):
        raise ValueError("Core boost must fit the writable core clock range reported for this card.")
    return card[core_clock_key(card)] + boost_mhz


def clock_rungs(original_mhz: int, maximum_mhz: int, step_mhz: int = 25) -> tuple[int, ...]:
    """Advance a clock setting through the selected bound, including a partial last step."""
    if step_mhz <= 0 or maximum_mhz < original_mhz:
        raise ValueError("Invalid clock scan range or step")
    if maximum_mhz == original_mhz:
        return ()
    return (*range(original_mhz + step_mhz, maximum_mhz, step_mhz), maximum_mhz)


def _voltage_limit(journal: Path, legacy_journal: Path | None) -> int | None:
    limits = [_previous_limit(journal)]
    if legacy_journal is not None and legacy_journal != journal:
        limits.append(_previous_limit(legacy_journal))
    return max((bound for bound in limits if bound is not None), default=None)


def preview_offsets(card: dict, step_mv: int, floor_mv: int | None, boost_mhz: int = 0, *, mode: str | None = None) -> range:
    if not card.get("can_set_offset"):
        raise RuntimeError(card.get("reason") or "Voltage offsets are unavailable on this card.")
    target = clock_target_mhz(card, boost_mhz)
    clock = target if mode is None else card.get(core_clock_key(card))
    bdf, board = card["pci_bus_id"], card.get("board_id", "")
    journal = _scan_journal(bdf, board, None, clock, signed=core_clock_key(card) == "sclk_offset_mhz")
    legacy = _scan_journal(bdf, board, None) if mode else None
    return scan_offsets((card["min_offset_mv"], card["max_offset_mv"]), step_mv, floor_mv, _voltage_limit(journal, legacy))


def search_strides(step_mv: int, floor_mv: int) -> tuple[int, ...]:
    """Coarse-to-fine strides, ending at the chosen step.

    A shallow range such as Navi 23's -30 mV cutoff starts at 10 mV, so the
    first write overshoots an early edge by less; deeper ranges start at 20 mV.
    """
    coarse = COARSE_STEP_MV if floor_mv < -SHALLOW_RANGE_MV else 10
    return (*(s for s in (coarse, 5) if s > step_mv and s % step_mv == 0), step_mv)


def _descend(values: list[int], strides: tuple[int, ...], passes: Callable[[int], bool]) -> tuple[int, int | None]:
    """Search a descending offset grid coarse to fine; return the deepest pass and the shallowest failure.

    The stock setting is not a rung: final verification at 0 mV still catches a card that fails stock.
    """
    deepest, failed = 0, None
    for index, stride in enumerate(strides):
        rungs = [v for v in values if v < deepest and (failed is None or v > failed) and v % stride == 0]
        if index == 0 and values and values[-1] not in rungs:
            rungs.append(values[-1])  # the floor itself need not lie on the coarse stride
        for value in rungs:
            if not passes(value):
                failed = value
                break
            deepest = value
        if failed is None:
            break
    return deepest, failed


def rung_budget(offsets: range) -> tuple[int, int]:
    """Voltage rungs when every rung passes, and the most any failure point can cost."""
    values = [v for v in offsets if v < 0]
    strides = search_strides(abs(offsets.step), min(values, default=0))

    def count(threshold: int | None) -> int:
        tested: list[int] = []

        def passes(value: int) -> bool:
            tested.append(value)
            return threshold is None or value > threshold

        _descend(values, strides, passes)
        return len(tested)

    return count(None), max((count(v) for v in values), default=0)


def describe_offsets(
    offsets: range, verify: str = "both", *, clock_rung_count: int = 0, memory_rung_count: int = 0, signed_core: bool = False,
    full_voltage_ladder: bool = False,
) -> str:
    values = [v for v in offsets if v < 0]
    if full_voltage_ladder:
        seconds = sum(sum(voltage_probe_seconds(v)) for v in values)
        seconds += 3 * FINAL_SECONDS  # stock graphics control and both final workloads
        seconds += (clock_rung_count + memory_rung_count) * RUNG_SECONDS
        seconds += 2 * FINAL_SECONDS * sum(min(count, MAX_FINALISTS) for count in (clock_rung_count, memory_rung_count))
        goal = f" Performance target · {PERFORMANCE_GOAL}" if clock_rung_count else ""
        return (
            f"Test every {abs(offsets.step)} mV step through {offsets[-1]:+d} mV. "
            "OpenCL + Q2RTX run for 5 + 10 s through -30 mV, 10 + 20 s through -60 mV, "
            f"then 15 + 30 s. About {math.ceil(seconds / 60)} min of workload including finalists, before calibration.{goal}"
        )
    strides = " then ".join(f"{s} mV" for s in search_strides(abs(offsets.step), min(values, default=0)))
    steps = f"{strides} steps from 0 down to {values[-1]} mV" if values else "0 mV"
    passing, worst = rung_budget(offsets)
    clocks = clock_rung_count + memory_rung_count
    finals = (1 + int(clock_rung_count > 0) + int(memory_rung_count > 0)) * FINAL_SECONDS * (2 if verify == "both" else 1)
    low, high = (((n + clocks) * RUNG_SECONDS + finals) // 60 for n in (passing, worst))
    span = f"{low}" if low == high else f"{low}–{high}"
    plan = f"{steps}, finer near the first failure. About {span} min of workload{' if all planned clock rungs pass' if clocks else ''}."
    if signed_core and clock_rung_count:
        plan += f" A slower signed-offset finalist triggers lower-clock checks at {2 * FINAL_SECONDS // 60} min each."
    return plan


def _voltage_scan(
    bdf: str, *, journal: Path, limit: int | None, offsets: range, original: int,
    read_offset: Callable[[], int | None], write_offset: Callable[[int], None],
    restore_offset: Callable[[int], None] | None, log: Callable[[str], None],
    graphics_check: Callable[[str, int], bool] | None, stress: Callable[[str, int], bool],
    rung_seconds: int, final_seconds: int,
    measure_voltage: Callable[[str, int], dict] | None,
) -> AmdScanResult:
    def record(current: int | None) -> None:
        atomic_write_json(journal, {"in_progress_mv": current, "limit_mv": limit}, durable=True)

    def verify_offset(expected: int) -> None:
        actual = read_offset()
        if actual != expected:
            raise RuntimeError(f"Offset readback on {bdf} reported {actual!r} mV, expected {expected} mV")

    def apply(offset: int) -> None:
        nonlocal changed
        record(offset)
        if read_offset() != offset:
            changed = True  # a failing write can still have changed live state
            write_offset(offset)
        verify_offset(offset)

    def check(offset: int, seconds: int, workload: Callable[[str, int], _WorkloadResult]) -> _WorkloadResult:
        nonlocal limit
        try:
            result = workload(bdf, seconds)
        except AmdWorkloadInterrupted:
            if offset < 0:
                limit = offset
            raise
        # A reset can let the worker finish against stock after a negative write.
        try:
            verify_offset(offset)
        except (OSError, RuntimeError):
            if offset < 0:
                limit = offset
            raise
        return result

    log(f"Checking OpenCL on PCI {bdf} before the scan")
    if not stress(bdf, 0):
        raise RuntimeError(f"OpenCL preflight produced incorrect results at the initial settings on {bdf}")
    if graphics_check is not None:
        log(f"Checking Q2RTX on PCI {bdf} before the scan")
        if not graphics_check(bdf, 1):
            raise RuntimeError(f"Q2RTX preflight failed on {bdf}")
    changed = False
    try:
        tested: list[int] = []
        prior_limit = limit
        stock = None
        measured = None

        if measure_voltage is not None:
            log(f"Measuring 0 mV stock-offset graphics baseline for {final_seconds}s")
            apply(0)
            stock = check(0, final_seconds, measure_voltage)

        def rung(offset: int) -> bool:
            nonlocal limit
            tested.append(offset)
            compute_s, render_s = voltage_probe_seconds(offset) if measure_voltage else (rung_seconds, 0)
            log(f"Testing at {offset:+d} mV for {compute_s}s OpenCL" + (f" and {render_s}s Q2RTX" if render_s else ""))
            apply(offset)
            if check(offset, compute_s, stress) and (
                not render_s or (graphics_check is not None and check(offset, render_s, graphics_check))
            ):
                return True
            limit = offset
            return False

        values = [v for v in offsets if v < 0]
        strides = (abs(offsets.step),) if measure_voltage else search_strides(abs(offsets.step), min(values, default=0))
        deepest, first_unstable = _descend(values, strides, rung)
        # A clean end of the fully screened ladder has no observed instability
        # boundary. Qualify that exact rung. Retain the margin after a known failure.
        stop = None
        if measure_voltage:
            stop = "workload failure" if first_unstable is not None else "scan floor reached"
            if first_unstable is None and prior_limit is not None:
                stop = "scan floor reached with a recorded failure limit"
            log(f"Voltage descent: {stop}. Deepest passing rung {deepest:+d} mV.")
        verified = min(0, deepest + MARGIN_MV)
        if measure_voltage and first_unstable is None:
            verified = deepest if prior_limit is None else min(
                (v for v in tested if v >= prior_limit + MARGIN_MV), default=0,
            )
        while True:
            log(f"Verifying the final offset at {verified:+d} mV for {final_seconds}s OpenCL")
            apply(verified)
            passed = check(verified, final_seconds, stress)
            if passed and graphics_check is not None:
                log(f"Verifying the final settings with Q2RTX at {verified:+d} mV for {final_seconds}s")
                if measure_voltage:
                    measured = check(verified, final_seconds, measure_voltage)
                elif not check(verified, final_seconds, graphics_check):
                    raise RuntimeError("Q2RTX did not complete final verification.")
            if passed:
                break
            if verified < 0:
                limit = verified
            if not measure_voltage or verified == 0:
                raise RuntimeError(f"Final verification failed at {verified:+d} mV on {bdf}")
            first_unstable = verified
            stop = "final verification failure"
            verified = min((v for v in tested if v >= verified + MARGIN_MV), default=0)
            log(f"Retrying final verification at {verified:+d} mV after the failed check.")
    finally:
        if changed:
            (restore_offset or write_offset)(original)
        verify_offset(original)
        record(None)
    return AmdScanResult(
        deepest, verified, first_unstable, tested_offsets_mv=tuple(tested) if measure_voltage else (),
        voltage_search_stop=stop, stock_q2rtx=stock, verified_voltage_q2rtx=measured,
    )


def _clock_scan(
    label: str, *, journal: Path, clocks: tuple[int, ...], bdf: str, verified_mv: int,
    apply: Callable[[int], None], verify: Callable[[int], None], restore: Callable[[], None],
    stress: Callable[[str, int], bool], graphics_check: Callable[[str, int], bool],
    log: Callable[[str], None], rung_seconds: int, final_seconds: int,
    previous_voltage_limit: Callable[[int], int | None] | None = None,
    signed: bool = False, accept_verified: Callable[[int], bool] | None = None,
    measurements: PerformanceMeasurements | None = None,
) -> int | None:
    limit = _previous_limit(journal, clock=True, signed=signed)
    changed = False

    def record(current: int | None) -> None:
        atomic_write_json(journal, {"in_progress_mhz": current, "limit_mhz": limit}, durable=True)

    def trial(clock: int, *, final: bool) -> bool:
        nonlocal changed, limit
        seconds = final_seconds if final else (max(1, rung_seconds // 2) if measurements else rung_seconds)
        log(f"{'Verifying' if final else 'Testing'} Performance {label} at {clock} MHz, {verified_mv:+d} mV")
        record(clock)
        changed = True
        apply(clock)
        verify(clock)
        for graphics in ((False, True) if final or measurements else (False,)):
            row = None
            try:
                if graphics and measurements:
                    row = measurements.record(bdf, seconds, label, clock, final)
                    passed = True
                else:
                    passed = (graphics_check if graphics else stress)(bdf, seconds)
            except AmdWorkloadInterrupted:
                limit = clock
                raise
            try:
                verify(clock)
            except (OSError, RuntimeError):
                limit = clock
                raise
            if not passed:
                limit = clock
                return False
            if row is not None and measurements is not None:
                log(f"Measured {label} trial {row}")
                if final:
                    # A slower render is a ranking decision, not an instability.
                    if row["rejection"]:
                        return False
                    measurements.selected = row
        return True

    passing: list[int] = []
    try:
        for clock in clocks:
            # Earlier fixed-core scans recorded voltage failures at a particular ceiling.
            previous_mv = previous_voltage_limit(clock) if previous_voltage_limit else None
            if (limit is not None and clock >= limit) or (previous_mv is not None and verified_mv <= previous_mv):
                break
            if not trial(clock, final=False):
                break
            passing.append(clock)
        finalists = measurements.finalists(label) if measurements else reversed(passing)
        for clock in finalists:
            if limit is not None and clock >= limit:
                continue
            if trial(clock, final=True) and (accept_verified is None or accept_verified(clock)):
                return clock
        log(f"No higher {label} clock passed Performance verification.")
        return None
    finally:
        if changed:
            restore()
        record(None)


def run_amd_scan(
    pci_bdf: str,
    *,
    board_id: str,
    voltage_range_mv: tuple[int, int] | None,
    read_offset: Callable[[], int | None],
    write_offset: Callable[[int], None],
    log: Callable[[str], None] = print,
    step_mv: int = 10,
    floor_mv: int | None = None,
    clock_ceiling_mhz: int | None = None,
    signed_core: bool = False,
    clock_offset_target_mhz: int | None = None,
    measure_core_fps: Callable[[str, int], float] | None = None,
    measure_voltage: Callable[[str, int], dict] | None = None,
    restore_offset: Callable[[int], None] | None = None,
    graphics_check: Callable[[str, int], bool] | None = None,
    rung_seconds: int = RUNG_SECONDS,
    final_seconds: int = FINAL_SECONDS,
    stress: Callable[[str, int], bool] = check_amd_opencl,
    journal_dir: Path | None = None,
    mode: str | None = None,
    read_clock: Callable[[], int | None] | None = None,
    write_clocked: Callable[[int, int], None] | None = None,
    memory_ceiling_mhz: int | None = None,
    read_memory: Callable[[], int | None] | None = None,
    write_memory_clocked: Callable[[int, int, int], None] | None = None,
) -> AmdScanResult:
    """Scan on a caller-owned daemon lease. Named profiles require both final workloads."""
    bdf = normalize_pci_bdf(pci_bdf)
    if mode not in (None, "efficiency", "performance"):
        raise ValueError("Choose Efficiency or Performance")
    if (mode or measure_voltage) and graphics_check is None:
        raise ValueError("Named AMD profiles require OpenCL and Q2RTX final verification")
    if rung_seconds < 1 or final_seconds < 1:
        raise ValueError("AMD stress durations must be positive")
    if (signed_core and (clock_ceiling_mhz is not None or memory_ceiling_mhz is not None)) or (
        not signed_core and clock_offset_target_mhz is not None
    ):
        raise ValueError("Signed core offsets and absolute clock ceilings must use separate controls")
    if (measure_core_fps is not None) != (signed_core and mode == "performance"):
        raise ValueError("Signed core Performance requires measured Q2RTX frame rates")
    if mode == "efficiency" and (clock_ceiling_mhz is not None or clock_offset_target_mhz is not None):
        raise ValueError("Efficiency keeps the starting core clock setting")
    target = clock_offset_target_mhz if signed_core else clock_ceiling_mhz
    original_clock = read_clock() if read_clock is not None else None
    original_memory = read_memory() if read_memory is not None else None
    memory_clocks: tuple[int, ...] = ()
    if memory_ceiling_mhz is not None:
        if mode != "performance" or original_memory is None or write_memory_clocked is None or memory_ceiling_mhz <= original_memory:
            raise ValueError("VRAM tuning requires Performance and a writable memory ceiling above its current value")
        memory_clocks = clock_rungs(original_memory, memory_ceiling_mhz)
    clocks: tuple[int, ...] = ()
    if mode == "performance":
        if original_clock is None or write_clocked is None or target is None or target <= original_clock:
            raise ValueError("Performance requires a writable clock and a ceiling above the current value")
        clocks = clock_rungs(original_clock, target)
    journal = _scan_journal(bdf, board_id, journal_dir, original_clock if mode else target, signed=signed_core)
    legacy = _scan_journal(bdf, board_id, journal_dir) if mode else None
    limit = _voltage_limit(journal, legacy)
    offsets = scan_offsets(voltage_range_mv, step_mv, floor_mv, limit)
    original = read_offset()
    if voltage_range_mv is None or type(original) is not int or not voltage_range_mv[0] <= original <= voltage_range_mv[1]:
        raise RuntimeError(f"Cannot read a restorable initial voltage offset on {bdf}")

    def verify_clocks(core: int | None, memory: int | None) -> None:
        if read_clock is not None and read_clock() != core:
            raise RuntimeError(f"The core clock setting on {bdf} differs from {core} MHz")
        if read_memory is not None and read_memory() != memory:
            raise RuntimeError(f"The memory ceiling on {bdf} differs from {memory} MHz")

    def voltage_at_original_clock() -> int | None:
        verify_clocks(original_clock, original_memory)
        return read_offset()

    def verify_settings(mv: int, core: int | None, memory: int | None) -> None:
        verify_clocks(core, memory)
        if read_offset() != mv:
            raise RuntimeError(f"The voltage offset on {bdf} differs from {mv:+d} mV")

    def restore(mv: int) -> None:
        if restore_offset is not None:
            restore_offset(mv)
        elif memory_clocks and write_memory_clocked is not None and original_clock is not None and original_memory is not None:
            write_memory_clocked(mv, original_clock, original_memory)
        elif mode == "performance" and write_clocked is not None and original_clock is not None:
            write_clocked(mv, original_clock)
        else:
            write_offset(mv)
        if mode:
            verify_settings(mv, original_clock, original_memory)

    fps_by_clock: dict[int, float] = {}

    def check_graphics(bdf: str, seconds: int) -> bool:
        if measure_core_fps is None or seconds != final_seconds:
            assert graphics_check is not None
            return graphics_check(bdf, seconds)
        assert read_clock is not None
        clock = read_clock()
        if clock is None:
            raise RuntimeError("Cannot identify the signed core clock for the Q2RTX benchmark")
        fps = measure_core_fps(bdf, seconds)
        if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not math.isfinite(fps) or fps <= 0:
            raise RuntimeError("Q2RTX did not report a positive finite average frame rate")
        if read_clock() != clock:
            raise AmdWorkloadInterrupted("Signed core offset changed during the Q2RTX benchmark")
        fps_by_clock[clock] = fps
        log(f"Measured Q2RTX average {fps:.2f} FPS at signed core offset {clock:+d} MHz")
        return True

    result = _voltage_scan(
        bdf, journal=journal, limit=limit, offsets=offsets, original=original,
        read_offset=voltage_at_original_clock if mode else read_offset, write_offset=write_offset,
        restore_offset=restore, log=log, graphics_check=check_graphics if graphics_check else None, stress=stress,
        rung_seconds=rung_seconds, final_seconds=final_seconds, measure_voltage=measure_voltage,
    )
    if not mode:
        return result
    result = replace(result, efficiency_sclk_offset_mhz=original_clock) if signed_core else replace(result, efficiency_ceiling_mhz=original_clock)
    log(f"Efficiency verified at {result.verified_offset_mv:+d} mV with the original clocks.")
    if mode == "efficiency":
        return result
    assert original_clock is not None and write_clocked is not None and graphics_check is not None
    base = _scan_journal(bdf, board_id, journal_dir, signed=signed_core)
    control_fps = fps_by_clock.get(original_clock)

    def matches_control(clock: int) -> bool:
        assert control_fps is not None
        fps = fps_by_clock[clock]
        if fps < control_fps:
            log(f"Verified signed offset {clock:+d} MHz averaged {fps:.2f} FPS below the voltage-only control {control_fps:.2f} FPS; trying a lower setting.")
            return False
        return True

    guarded = result.verified_offset_mv
    measurements = None
    if measure_voltage is not None:
        measurements = PerformanceMeasurements(result.stock_q2rtx or {}, result.verified_voltage_q2rtx or {}, measure_voltage)
        reason = measurements.control_problem(final_seconds)
        if reason or guarded == 0:
            reason = reason or "no verified undervolt"
            log(f"Keeping the voltage-only result. Higher clocks skipped ({reason}).")
            return replace(result, performance_skip_reason=reason)
    core = _clock_scan(
        "signed core offset" if signed_core else "core", bdf=bdf, verified_mv=guarded, clocks=clocks,
        journal=base.with_name(f"{base.stem}-{guarded}mv-core.json"),
        previous_voltage_limit=lambda mhz: _previous_limit(_scan_journal(bdf, board_id, journal_dir, mhz, signed=signed_core)),
        signed=signed_core, accept_verified=matches_control if signed_core else None,
        measurements=measurements,
        apply=lambda mhz: write_clocked(guarded, mhz),
        verify=lambda mhz: verify_settings(guarded, mhz, original_memory), restore=lambda: restore(original),
        log=log, rung_seconds=rung_seconds, final_seconds=final_seconds, stress=stress, graphics_check=check_graphics,
    )
    if signed_core:
        if core is None:
            log("Keeping the verified original signed core offset at the voltage-only control FPS.")
        return replace(result, performance_sclk_offset_mhz=core, voltage_only_q2rtx_fps=control_fps,
                       verified_q2rtx_fps=fps_by_clock[original_clock if core is None else core],
                       core_q2rtx_trials=tuple({"sclk_offset_mhz": c, "avg_fps": fps} for c, fps in fps_by_clock.items() if c != original_clock))
    result = replace(result, performance_ceiling_mhz=core)
    if core is not None and memory_clocks:
        assert write_memory_clocked is not None
        memory = _clock_scan(
            "memory", bdf=bdf, verified_mv=guarded, clocks=memory_clocks,
            journal=base.with_name(f"{base.stem}-{guarded}mv-{core}mhz-memory.json"),
            apply=lambda mhz: write_memory_clocked(guarded, core, mhz),
            verify=lambda mhz: verify_settings(guarded, core, mhz), restore=lambda: restore(original),
            log=log, rung_seconds=rung_seconds, final_seconds=final_seconds, stress=stress, graphics_check=graphics_check,
            measurements=measurements,
        )
        result = replace(result, performance_memory_mhz=memory)
    if measurements:
        result = replace(result, performance_q2rtx=measurements.selected, performance_trials=tuple(measurements.trials))
    return result
