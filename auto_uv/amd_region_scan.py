"""Search five Navi 23 reference voltages using paired game telemetry."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import TypeGuard

from auto_uv.scan_mode.efficiency_fps_per_w_policy import EfficiencyPolicyRules
from common.atomic_write import atomic_write_json

_RULES = EfficiencyPolicyRules()
_METRICS = {"efficiency": "fps_per_w", "performance": "avg_fps"}


_STOCK = (0, 0, 0, 0, 0)
_STEP_Q2 = 25  # Table units are quarter-mV.
_MIN_SAMPLES = 3


def _references(values: object) -> tuple[int, ...]:
    if not isinstance(values, (tuple, list)) or len(values) != 5:
        raise ValueError("Expected five ordered reference voltages in quarter-mV")
    if any(type(x) is not int or not 0 < x <= 65535 for x in values):
        raise ValueError("Invalid reference voltage in quarter-mV")
    if any(a >= b for a, b in pairwise(values)):
        raise ValueError("Reference voltages must increase")
    return tuple(values)


class _ReferenceJournal:
    """One local board lease serializes all access to its write-ahead record."""

    def __init__(self, path: Path, original: tuple[int, ...]):
        self.path = path
        self.blocked: set[tuple[int, ...]] = set()
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["version"] != 1 or not isinstance(record["blocked_q2"], list):
                raise ValueError("invalid format")
            self.blocked = {_references(raw) for raw in record["blocked_q2"]}
            if record["pending_q2"] is not None:
                self.blocked.add(_references(record["pending_q2"]))
            # Older records marked stock as an unstable vector, suppressing every candidate.
            self.blocked.discard(original)
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"Invalid reference trial journal at {path}") from exc

    def prevents(self, candidate: tuple[int, ...]) -> bool:
        # A failed point also rules out lowering it further, alone or in combination.
        return any(
            all(a <= b for a, b in zip(candidate, bad, strict=True))
            for bad in self.blocked
        )

    def save(self, pending: tuple[int, ...] | None) -> None:
        atomic_write_json(
            self.path,
            {
                "version": 1,
                "blocked_q2": sorted(self.blocked),
                "pending_q2": pending,
            },
            durable=True,
            claim_ownership=False,
        )


def _number(value: object, *, positive: bool = False) -> TypeGuard[float | int]:
    return (
        isinstance(value, (float, int))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and (not positive or value > 0)
    )


def _require_measurement(row: dict, references: tuple[int, ...], seconds: int) -> None:
    measured_s = row.get("measured_s")
    if not _number(measured_s, positive=True) or measured_s + 0.001 < seconds:
        raise RuntimeError(
            f"Q2RTX measurement did not cover the requested {seconds} seconds"
        )
    if not all(_number(row.get(k), positive=True) for k in ("avg_fps", "avg_power_w")):
        raise RuntimeError(
            "Reference trial requires positive measured FPS and GPU power"
        )
    if not _number(row.get("temperature_c")):
        raise RuntimeError("Missing or invalid measured GPU temperature")
    groups = row.get("regions")
    if not isinstance(groups, (tuple, list)) or len(groups) != 5:
        raise RuntimeError(
            "Reference trial requires all five original telemetry regions"
        )
    for raw, group in zip(references, groups, strict=True):
        if not isinstance(group, dict) or group.get("reference_mv") != raw / 4:
            raise RuntimeError("Reference telemetry bands changed during the scan")
        count = group.get("sample_count")
        if type(count) is not int or count < 0:
            raise RuntimeError("Missing or invalid region sample count")
        if count and not all(
            _number(group.get(k), positive=True)
            for k in (
                "avg_voltage_mv",
                "avg_clock_mhz",
                "avg_power_w",
            )
        ):
            raise RuntimeError("Incomplete paired voltage, clock and power telemetry")
    if not any(group["sample_count"] >= _MIN_SAMPLES for group in groups):
        raise RuntimeError("No reference region has three paired telemetry samples")


def _drift(before: dict, after: dict) -> None:
    for key in ("avg_fps", "avg_power_w"):
        if abs(after[key] / before[key] - 1) > 0.03:
            raise RuntimeError(f"Stock baseline drift exceeds 3% for {key}")
    if (
        abs(after["temperature_c"] - before["temperature_c"])
        > _RULES.max_temperature_delta_c
    ):
        raise RuntimeError(
            "Stock baseline temperature drift exceeds the scan tolerance"
        )


def _rejection(row: dict, stock: dict, objective: str) -> str | None:
    temperature_delta = row["temperature_c"] - stock["temperature_c"]
    if abs(temperature_delta) > _RULES.max_temperature_delta_c:
        return f"temperature delta {temperature_delta:+.1f} C exceeds {_RULES.max_temperature_delta_c:g} C"
    for step, candidate, baseline in zip(
        row["steps_down"], row["regions"], stock["regions"], strict=True
    ):
        count, initial = candidate["sample_count"], baseline["sample_count"]
        covered = min(count, initial) >= _MIN_SAMPLES
        reference = baseline["reference_mv"]
        if step and not covered:
            return f"{reference:g} mV region needs three paired samples, got {initial} stock and {count} trial"
        if (
            objective == "efficiency"
            and covered
            and candidate["avg_clock_mhz"] < baseline["avg_clock_mhz"] * 0.98
        ):
            return (
                f"{reference:g} mV region clock fell over 2%, "
                f"{baseline['avg_clock_mhz']:.1f} to {candidate['avg_clock_mhz']:.1f} MHz"
            )
    fps_ratio = row["avg_fps"] / stock["avg_fps"]
    if objective == "performance":
        if fps_ratio < 1.01:
            return f"FPS gain {(fps_ratio - 1) * 100:+.2f}% below 1%"
    else:
        if fps_ratio < 0.99:
            return f"FPS loss {(1 - fps_ratio) * 100:.2f}% exceeds 1%"
        gain = (row["fps_per_w"] / stock["fps_per_w"] - 1) * 100
        if gain + 1e-10 < _RULES.min_fps_per_w_gain_pct:
            return f"FPS/W gain {gain:+.2f}% below {_RULES.min_fps_per_w_gain_pct:g}%"
    return None


def describe_reference_scan() -> str:
    return (
        "Test five factory voltage references individually at 6.25 and 12.5 mV below their starting values. "
        "Each change temporarily uploads the board’s power table and reinitializes GPU power management. "
        "OpenCL and Q2RTX run for 60 s each per probe and 120 s each for full confirmation "
        "(about 14–82 minutes of workloads, plus startup and restoration). "
        "Confirm promising combinations, rank Efficiency by FPS/W and Performance by FPS, "
        "and restore the starting table between trials and on exit."
    )


def _profile(row: dict, stock: dict) -> dict:
    comparisons = []
    for before, after in zip(stock["regions"], row["regions"], strict=True):
        paired = min(before["sample_count"], after["sample_count"]) >= _MIN_SAMPLES
        comparisons.append(
            {
                **after,
                "baseline_samples": before["sample_count"],
                "final_samples": after["sample_count"],
                "baseline_clock_mhz": before["avg_clock_mhz"],
                "baseline_power_w": before["avg_power_w"],
                "baseline_voltage_mv": before["avg_voltage_mv"],
                "voltage_change_mv": after["avg_voltage_mv"] - before["avg_voltage_mv"]
                if paired
                else None,
                "clock_change_mhz": after["avg_clock_mhz"] - before["avg_clock_mhz"]
                if paired
                else None,
                "power_change_w": after["avg_power_w"] - before["avg_power_w"]
                if paired
                else None,
            }
        )
    return {
        **row,
        "voltage_regions": comparisons,
        "stock_fallback": row["steps_down"] == _STOCK,
    }


def run_reference_scan(
    original_q2: tuple[int, ...],
    *,
    set_steps: Callable[[tuple[int, ...]], None],
    measure: Callable[[int], dict],
    log: Callable[[str], None],
    journal_path: Path,
    probe_seconds: int = 60,
    final_seconds: int = 120,
) -> dict:
    """Measure under an exclusive daemon lease. Each callback must verify its hardware readbacks."""
    original = _references(original_q2)
    if (
        type(probe_seconds) is not int
        or type(final_seconds) is not int
        or not 0 < probe_seconds <= final_seconds
    ):
        raise ValueError(
            "Expected positive probe and full durations with full at least as long as probe"
        )
    journal = _ReferenceJournal(journal_path, original)
    rows: list[dict] = []

    def trial(steps: tuple[int, ...], seconds: int, stage: str) -> dict | None:
        raw = tuple(v - s * _STEP_Q2 for v, s in zip(original, steps, strict=True))
        if min(raw) <= 0 or any(a >= b for a, b in pairwise(raw)):
            log(
                f"Skipped {steps}: would reorder or invalidate the original reference voltages"
            )
            return None
        if steps != _STOCK and journal.prevents(raw):
            log(
                f"Skipped {steps}: previously failed or interrupted vector, or a more aggressive setting"
            )
            return None
        row = {
            "stage": stage,
            "steps_down": steps,
            "references_mv": [v / 4 for v in raw],
            "duration_s": seconds,
        }
        log(
            f"{stage} {steps}, references {row['references_mv']} mV, {seconds}s per workload"
        )
        journal.save(None if steps == _STOCK else raw)
        try:
            try:
                set_steps(steps)
                measurement = measure(seconds)
                if not isinstance(measurement, dict):
                    raise TypeError("Missing workload results")
                if measurement.get("opencl_passed") is False or (
                    measurement.get("opencl_passed") is True
                    and measurement.get("q2rtx_passed") is False
                ):
                    if steps != _STOCK:
                        journal.blocked.add(raw)
                    row["outcome"] = "workload failed"
                    log(f"Rejected {steps}: {measurement}")
                else:
                    if (
                        measurement.get("opencl_passed") is not True
                        or measurement.get("q2rtx_passed") is not True
                    ):
                        raise RuntimeError("Missing explicit OpenCL and Q2RTX passes")
                    _require_measurement(measurement, original, seconds)
                    row = {**measurement, **row, "outcome": "passed"}
                    row["fps_per_w"] = row["avg_fps"] / row["avg_power_w"]
                    log(
                        f"Passed {steps}: {row['avg_fps']:.2f} FPS, {row['avg_power_w']:.2f} W, "
                        f"{row['fps_per_w']:.3f} FPS/W, {row['temperature_c']:.1f} C, regions {row['regions']}"
                    )
            finally:
                if steps != _STOCK:
                    log(f"Restoring original reference voltages after {steps}")
                    set_steps(_STOCK)
                    log("Original reference voltages restored")
        except BaseException as exc:
            log(
                f"{stage} {steps} interrupted or unverified: {type(exc).__name__} {exc}"
            )
            raise
        journal.save(None)
        rows.append(row)
        return row if row["outcome"] == "passed" else None

    def baseline(seconds: int, stage: str) -> dict:
        row = trial(_STOCK, seconds, stage)
        if row is None:
            raise RuntimeError(
                "The original reference voltages failed workload validation"
            )
        return row

    full_stock = baseline(final_seconds, "Full stock baseline")
    short_stock = baseline(probe_seconds, "Probe stock baseline")
    _drift(full_stock, short_stock)
    proposals: list[tuple[int, ...]] = []
    covered = {
        i
        for i in range(5)
        if min(
            full_stock["regions"][i]["sample_count"],
            short_stock["regions"][i]["sample_count"],
        )
        >= _MIN_SAMPLES
    }
    for i in sorted(set(range(5)) - covered):
        log(f"Reference {i + 1} stays at baseline: fewer than three stock samples")
    for depth in (1, 2):
        for i in sorted(covered):
            steps = tuple(depth if n == i else 0 for n in range(5))
            candidate = trial(steps, probe_seconds, "Single-reference probe")
            if candidate is None:
                covered.discard(i)
                continue
            if candidate["regions"][i]["sample_count"] < _MIN_SAMPLES:
                covered.discard(i)
                log(
                    f"Skipped further tests at reference {i + 1}: fewer than three trial samples"
                )
                continue
            objectives = set()
            for obj in _METRICS:
                reason = _rejection(candidate, short_stock, obj)
                if reason:
                    log(f"Probe {steps} rejected for {obj}: {reason}")
                else:
                    objectives.add(obj)
            if objectives:
                proposals.append(steps)
            log(f"Probe {steps}: {'/'.join(sorted(objectives)) or 'no ranking gain'}")

    confirm_stock = baseline(final_seconds, "Pre-confirmation stock baseline")
    _drift(full_stock, confirm_stock)
    confirmed: dict[str, list[dict]] = {obj: [] for obj in _METRICS}

    def confirm(steps: tuple[int, ...], stage: str) -> None:
        row = trial(steps, final_seconds, stage)
        if row is None:
            return
        for obj in _METRICS:
            reasons = [
                _rejection(row, control, obj) for control in (full_stock, confirm_stock)
            ]
            reason = next(filter(None, reasons), None)
            if reason:
                log(f"Full measurements reject {steps} for {obj}: {reason}")
            else:
                confirmed[obj].append(row)
                log(f"Full measurements qualify {steps} for {obj}")

    for steps in proposals:
        confirm(steps, "Full single-reference confirmation")
    combinations: set[tuple[int, ...]] = set()
    for obj, metric in _METRICS.items():
        vector = tuple(
            max(
                (r for r in confirmed[obj] if r["steps_down"][i]),
                key=lambda r: r[metric],
                default={"steps_down": _STOCK},
            )["steps_down"][i]
            for i in range(5)
        )
        if sum(s != 0 for s in vector) > 1:
            combinations.add(vector)
    for steps in sorted(combinations, key=lambda x: (sum(x), x)):
        confirm(steps, "Full combined-reference confirmation")
    closing = baseline(final_seconds, "Final stock baseline")
    _drift(full_stock, closing)
    _drift(confirm_stock, closing)
    profiles = {}
    for obj, metric in _METRICS.items():
        eligible = []
        for candidate in confirmed[obj]:
            reason = _rejection(candidate, closing, obj)
            if reason:
                log(
                    f"Final stock comparison rejects {candidate['steps_down']} for {obj}: {reason}"
                )
            else:
                eligible.append(candidate)
        winner = max(eligible, key=lambda r: r[metric], default=closing)
        profiles[obj] = _profile(winner, full_stock)
        log(
            f"Selected {obj} {winner['steps_down']} at {winner[metric]:.3f} {metric} after full confirmation"
        )
    return {"region_trials": rows, "measured_profiles": profiles}
