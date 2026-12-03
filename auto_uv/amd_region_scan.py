"""Search five Navi 23 reference voltages using paired game telemetry."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import TypeGuard

from auto_uv.amd_boundary_scan import describe_boundary_scan
from auto_uv.amd_sweep import clock_rungs
from auto_uv.scan_mode.efficiency_fps_per_w_policy import EfficiencyPolicyRules
from common.atomic_write import atomic_write_json

_RULES = EfficiencyPolicyRules()
_METRICS = {"efficiency": "fps_per_w", "performance": "avg_fps"}


_STOCK = (0, 0, 0, 0, 0)
_STEP_Q2 = 25  # Table units are quarter-mV.
_MAX_STEPS = 4  # Deepest probe, 25 mV; the daemon enforces the same cap.
_DEPTHS = range(1, _MAX_STEPS + 1)
_MIN_SAMPLES = 3
# SMU11 reports SVI2 VDDGFX in 6.25 mV VID increments, truncated to integer mV.
_MIN_VDDGFX_DROP_MV = 6
_MAX_MATCHED_CLOCK_DELTA = 0.01
# After two depths (12.5 mV of input), a rail that moved less than this is not
# following the reference; deeper probes would only spend time.
_NO_RESPONSE_DEPTH = 2
_NO_RESPONSE_MV = 3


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


def _measure_trial(
    measure: Callable[..., dict],
    original: tuple[int, ...],
    seconds: int,
    *,
    stability: bool = True,
) -> dict:
    # Stock baselines are measurement controls: the starting settings already
    # passed OpenCL (in the global stage or the preflight), so they skip it.
    row = measure(seconds) if stability else measure(seconds, opencl=False)
    if not isinstance(row, dict):
        raise TypeError("Missing workload results")
    opencl_ok = row.get("opencl_passed") is True or not stability
    if (stability and row.get("opencl_passed") is False) or (
        opencl_ok and row.get("q2rtx_passed") is False
    ):
        return {**row, "outcome": "workload failed"}
    if not opencl_ok or row.get("q2rtx_passed") is not True:
        raise RuntimeError("Missing explicit OpenCL and Q2RTX passes")
    _require_measurement(row, original, seconds)
    return {
        **row,
        "fps_per_w": row["avg_fps"] / row["avg_power_w"],
        "outcome": "passed",
    }


def _drift_reason(before: dict, after: dict) -> str | None:
    for key in ("avg_fps", "avg_power_w"):
        if abs(after[key] / before[key] - 1) > 0.03:
            return f"Stock baseline drift exceeds 3% for {key}"
    if (
        abs(after["temperature_c"] - before["temperature_c"])
        > _RULES.max_temperature_delta_c
    ):
        return "Stock baseline temperature drift exceeds the scan tolerance"
    return None


def _drift(before: dict, after: dict) -> None:
    reason = _drift_reason(before, after)
    if reason:
        raise RuntimeError(reason)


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
        if objective == "efficiency" and covered:
            before, after = baseline["avg_clock_mhz"], candidate["avg_clock_mhz"]
            if step:
                if abs(after - before) > before * _MAX_MATCHED_CLOCK_DELTA:
                    return f"{reference:g} mV region mean clocks differ by over 1% ({before:.1f} to {after:.1f} MHz)"
                base_mv, trial_mv = (
                    baseline["avg_voltage_mv"],
                    candidate["avg_voltage_mv"],
                )
                if base_mv - trial_mv < _MIN_VDDGFX_DROP_MV:
                    return (
                        f"{reference:g} mV region mean VDDGFX {base_mv:.2f} to {trial_mv:.2f} mV "
                        f"at {before:.1f} and {after:.1f} MHz needs a {_MIN_VDDGFX_DROP_MV} mV decrease"
                    )
            elif after < before * 0.98:
                return f"{reference:g} mV region clock fell over 2%, {before:.1f} to {after:.1f} MHz"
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


def describe_reference_scan(per_reference: bool = True) -> str:
    depth = _MAX_STEPS * _STEP_Q2 / 4
    if not per_reference:
        return (
            f"Lower the factory voltage references that the stock run measures together in 6.25 mV steps, down to "
            f"{depth:g} mV below their starting values. Stop at the first failure; after two steps, a reference whose "
            "measured rail does not follow returns to its starting value. Keep one step above the deepest pass. "
            "Each change temporarily uploads the board’s power table and reinitializes GPU power management. "
            "Each probe runs 30 s of OpenCL and 60 s of Q2RTX against a 60 s stock Q2RTX baseline; an Efficiency "
            "winner gets a 120 s stock baseline and 120 s of each workload "
            "(about 3–13 minutes of workloads, plus startup and restoration). "
            "Efficiency needs at least 6 mV lower measured mean VDDGFX in each changed region "
            "at mean clocks within 1% of stock. Rank Efficiency by FPS/W and Performance by FPS, "
            "and restore the starting table between trials and on exit."
        )
    return (
        f"Test five factory voltage references individually in 6.25 mV steps down to {depth:g} mV below their starting values, "
        "stopping a reference at its first failure, or after two steps when the measured rail does not follow, "
        "and selecting it at least one step above its deepest pass. "
        "Each change temporarily uploads the board’s power table and reinitializes GPU power management. "
        "Each probe runs 30 s of OpenCL and 60 s of Q2RTX; the best Efficiency probe per reference gets 120 s of each, "
        "and stock baselines measure Q2RTX only "
        "(about 3–65 minutes of workloads, often 15–30, plus startup and restoration). "
        "The report compares the measured GPU rail response at each reference input. "
        "Efficiency needs at least 6 mV lower measured mean VDDGFX in each changed region "
        "at mean clocks within 1% of stock. Confirm combinations, rank Efficiency by FPS/W and Performance by FPS, "
        "and restore the starting table between trials and on exit."
    )


def calibration_clock_range(card: dict, profile: str) -> tuple[int, int] | None:
    if profile == "six-zone":
        start, end = card.get("boundary_core_mhz"), card.get("boundary_core_max_mhz")
    elif card.get("can_test_reference_clocks"):
        start, end = card.get("sclk_max_mhz"), card.get("sclk_limit_max_mhz")
    else:
        return None
    if type(start) is int and type(end) is int and start < end:
        return start, end
    return None


def calibration_plan(
    profile: str, card: dict, clock_target: int | None = None, *, per_reference: bool = True
) -> str:
    if profile == "six-zone":
        data = card["voltage_boundaries"]
        plan = describe_boundary_scan(
            tuple(x["offset_mv"] for x in data),
            tuple((x["min_mv"], x["max_mv"]) for x in data),
        )
    else:
        plan = describe_reference_scan(per_reference)
    if clock_target is not None:
        plan += (
            f" Then test higher core settings through {clock_target} MHz in 25 MHz steps on the verified Efficiency curve. "
            "Each finalist must pass OpenCL and outperform the same curve at the starting clock in Q2RTX."
        )
    return plan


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


def _rail_change(candidate: dict, stock: dict, index: int) -> float | None:
    """Measured mean VDDGFX change in one region at matched clocks, or None."""
    trial, control = candidate["regions"][index], stock["regions"][index]
    if min(trial.get("sample_count", 0), control.get("sample_count", 0)) < _MIN_SAMPLES:
        return None
    clock, base = trial.get("avg_clock_mhz"), control.get("avg_clock_mhz")
    if not clock or not base or abs(clock - base) > base * _MAX_MATCHED_CLOCK_DELTA:
        return None
    return trial["avg_voltage_mv"] - control["avg_voltage_mv"]


def _dose_response(stock: dict, rows: list[dict]) -> list[dict]:
    """Describe reference edits against the equal-duration stock probe.

    Single-reference probes isolate one input; joint probes move every covered
    reference together, so a region's response there includes its neighbours.
    """
    single = {
        r["steps_down"]: r for r in rows if r["stage"] == "Single-reference probe"
    }
    joint = {
        max(r["steps_down"]): r for r in rows if r["stage"] == "Joint reference probe"
    }
    responses = []
    for i, control in enumerate(stock["regions"]):
        observations = []
        for depth in _DEPTHS:
            steps = tuple(depth if n == i else 0 for n in range(5))
            trial = single.get(steps) or joint.get(depth, {})
            if trial.get("steps_down", steps)[i] != depth:
                trial = {}
            region = trial["regions"][i] if trial.get("outcome") == "passed" else {}
            count = region.get("sample_count", 0)
            clock = region.get("avg_clock_mhz")
            voltage = region.get("avg_voltage_mv")
            covered = min(count, control["sample_count"]) >= _MIN_SAMPLES
            matched = (
                covered
                and abs(clock - control["avg_clock_mhz"])
                <= control["avg_clock_mhz"] * _MAX_MATCHED_CLOCK_DELTA
            )
            observations.append(
                {
                    "reference_input_change_mv": -depth * _STEP_Q2 / 4,
                    "sample_count": count,
                    "mean_clock_mhz": clock,
                    "mean_vddgfx_mv": voltage,
                    "matched_vddgfx_change_mv": voltage - control["avg_voltage_mv"]
                    if matched
                    else None,
                }
            )
        matched = [
            (o["reference_input_change_mv"], o["matched_vddgfx_change_mv"])
            for o in observations
            if o["matched_vddgfx_change_mv"] is not None
        ]
        # Least-squares slope through stock: 1.0 means the rail follows the
        # reference input mV for mV, 0 means the firmware ignores the edit.
        tracking = (
            round(sum(x * y for x, y in matched) / sum(x * x for x, _ in matched), 2)
            if len(matched) >= 2
            else None
        )
        responses.append(
            {
                "reference_index": i,
                "original_reference_input_mv": control["reference_mv"],
                "stock_sample_count": control["sample_count"],
                "stock_mean_vddgfx_mv": control["avg_voltage_mv"],
                "stock_mean_clock_mhz": control["avg_clock_mhz"],
                "probes": observations,
                "probe_inputs": "all covered references together" if joint else "this reference alone",
                "status": f"{len(matched)} of {_MAX_STEPS} depths measured at matched clocks"
                if tracking is not None
                else "insufficient matched coverage",
                "rail_mv_per_reference_mv": tracking,
            }
        )
    return responses


def _qualify(
    candidate: dict,
    stock: dict,
    indices: list[int],
    log: Callable[[str], None],
    qualified: dict[tuple[int, str], list[dict]],
) -> None:
    steps = candidate["steps_down"]
    objectives = set()
    for obj in _METRICS:
        reason = _rejection(candidate, stock, obj)
        if reason:
            log(f"Probe {steps} rejected for {obj}: {reason}")
        else:
            objectives.add(obj)
            for i in indices:
                qualified.setdefault((i, obj), []).append(candidate)
    log(f"Probe {steps}: {'/'.join(sorted(objectives)) or 'no ranking gain'}")


def _probe_each(
    trial: Callable[..., dict | None],
    covered: set[int],
    stock: dict,
    seconds: int,
    log: Callable[[str], None],
    qualified: dict[tuple[int, str], list[dict]],
    deepest_pass: dict[int, int],
) -> None:
    """Probe each reference alone, so the dose response isolates it."""
    for depth in _DEPTHS:
        for i in sorted(covered):
            steps = tuple(depth if n == i else 0 for n in range(5))
            candidate = trial(steps, seconds, "Single-reference probe")
            if candidate is None:
                covered.discard(i)
                continue
            deepest_pass[i] = depth
            if candidate["regions"][i]["sample_count"] < _MIN_SAMPLES:
                covered.discard(i)
                log(
                    f"Skipped further tests at reference {i + 1}: fewer than three trial samples"
                )
                continue
            _qualify(candidate, stock, [i], log, qualified)
            change = _rail_change(candidate, stock, i)
            if depth >= _NO_RESPONSE_DEPTH and change is not None and change > -_NO_RESPONSE_MV:
                covered.discard(i)
                log(
                    f"Reference {i + 1}: the rail moved {change:+.1f} mV after "
                    f"{depth * _STEP_Q2 / 4:g} mV of input; stopping, the firmware is not following it"
                )


def _probe_together(
    trial: Callable[..., dict | None],
    covered: set[int],
    stock: dict,
    seconds: int,
    log: Callable[[str], None],
    qualified: dict[tuple[int, str], list[dict]],
    deepest_pass: dict[int, int],
) -> None:
    """Lower every covered reference by the same depth: one probe per depth."""
    indices = sorted(covered)
    for depth in _DEPTHS:
        if not indices:
            return
        steps = tuple(depth if n in covered else 0 for n in range(5))
        candidate = trial(steps, seconds, "Joint reference probe")
        if candidate is None:
            return
        for i in indices:
            deepest_pass[i] = depth
        thin = [i + 1 for i in indices if candidate["regions"][i]["sample_count"] < _MIN_SAMPLES]
        if thin:
            log(f"Stopping joint probes: fewer than three trial samples at references {thin}")
            return
        _qualify(candidate, stock, indices, log, qualified)
        if depth < _NO_RESPONSE_DEPTH:
            continue
        # Like the per-reference rule: a region whose rail ignores the input
        # leaves the vector, so it cannot veto the references that do follow.
        for i in indices:
            change = _rail_change(candidate, stock, i)
            if change is not None and change > -_NO_RESPONSE_MV:
                covered.discard(i)
                log(
                    f"Reference {i + 1}: the rail moved {change:+.1f} mV after "
                    f"{depth * _STEP_Q2 / 4:g} mV of input; leaving it at its starting value"
                )
        indices = sorted(covered)
        if not indices:
            log("No reference region follows its input; stopping the joint probes")
            return


def run_reference_scan(
    original_q2: tuple[int, ...],
    *,
    set_steps: Callable[[tuple[int, ...]], None],
    measure: Callable[[int], dict],
    log: Callable[[str], None],
    journal_path: Path,
    probe_seconds: int = 60,
    final_seconds: int = 120,
    per_reference: bool = True,
) -> dict:
    """Measure under an exclusive daemon lease. Each callback must verify its hardware readbacks.

    ``per_reference`` probes each reference alone for an isolated dose response. Without it, all
    covered references move together: four probes instead of twenty and one confirmation, which
    keeps a chained Auto UV run inside the global scan's time budget.
    """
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

    def trial(
        steps: tuple[int, ...], seconds: int, stage: str, *, stability: bool = True
    ) -> dict | None:
        raw = tuple(v - s * _STEP_Q2 for v, s in zip(original, steps, strict=True))
        if min(raw) <= 0 or any(a >= b for a, b in pairwise(raw)):
            log(
                f"Skipped {steps}: would reorder or invalidate the original reference voltages"
            )
            return None
        if steps != _STOCK and journal.prevents(raw):
            log(
                f"Skipped {steps}: previously failed or interrupted vector, or a more aggressive setting "
                "(--amd-reset-history forgets it)"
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
                row = {
                    **_measure_trial(measure, original, seconds, stability=stability),
                    **row,
                }
                if row["outcome"] == "workload failed":
                    if steps != _STOCK:
                        journal.blocked.add(raw)
                    log(f"Rejected {steps}: {row}")
                else:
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
        row = trial(_STOCK, seconds, stage, stability=False)
        if row is None:
            raise RuntimeError(
                "The original reference voltages failed workload validation"
            )
        return row

    if per_reference:
        full_stock = baseline(final_seconds, "Full stock baseline")
        short_stock = baseline(probe_seconds, "Probe stock baseline")
        _drift(full_stock, short_stock)
    else:
        # One equal-length control for the probes; a full-length one runs only
        # when a probe qualifies, right before its confirmation.
        full_stock = short_stock = baseline(probe_seconds, "Probe stock baseline")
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
    qualified: dict[tuple[int, str], list[dict]] = {}
    deepest_pass = dict.fromkeys(range(5), 0)
    if per_reference:
        _probe_each(trial, covered, short_stock, probe_seconds, log, qualified, deepest_pass)
    else:
        _probe_together(trial, covered, short_stock, probe_seconds, log, qualified, deepest_pass)
    # Like the global scan's back-off, keep one step above the deepest pass:
    # the edge itself passed only a 60 s probe. Confirm only the best remaining
    # probe per reference and objective; all probes still feed the dose response.
    best: dict[tuple[int, str], dict] = {}
    for (i, obj), passing in qualified.items():
        limit = deepest_pass[i] - 1
        backed_off = [r for r in passing if r["steps_down"][i] <= limit]
        if backed_off:
            best[i, obj] = max(backed_off, key=lambda r, m=_METRICS[obj]: r[m])
        elif passing:
            log(
                f"Reference {i + 1} keeps its starting value for {obj}: no gain at least one "
                f"step above the deepest pass of {deepest_pass[i] * _STEP_Q2 / 4:g} mV"
            )
    # This stage is an efficiency micro-tune: only Efficiency winners earn the
    # full-length runs, and Performance is ranked from the same confirmations.
    proposals: list[tuple[int, ...]] = sorted(
        {r["steps_down"] for (_, obj), r in best.items() if obj == "efficiency"},
        key=lambda x: (sum(x), x),
    )
    drift = None
    if proposals:
        confirm_stock = baseline(final_seconds, "Pre-confirmation stock baseline")
        # Drift after the probes voids the ranking but not the recorded trials or
        # the dose response, which are the purpose of this experiment.
        drift = _drift_reason(full_stock, confirm_stock)
        if drift:
            log(f"{drift}; skipping confirmations and keeping the starting table")
            proposals = []
        if not per_reference:
            # The 60 s probe control has served the drift check; rank the
            # 120 s confirmation against the equal-length control.
            full_stock = confirm_stock
    else:
        log("No probe qualified for Efficiency; skipping the confirmation baselines")
        confirm_stock = full_stock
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
        confirm(
            steps,
            "Full single-reference confirmation" if per_reference else "Full joint-reference confirmation",
        )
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
        if per_reference and sum(s != 0 for s in vector) > 1:
            combinations.add(vector)
    for steps in sorted(combinations, key=lambda x: (sum(x), x)):
        confirm(steps, "Full combined-reference confirmation")
    confirmed_any = any(confirmed.values())
    # A joint run confirms one vector right after its own stock control, so a
    # closing baseline would add minutes without a second candidate to rank.
    closing = (
        baseline(final_seconds, "Final stock baseline")
        if per_reference and confirmed_any and not drift
        else confirm_stock
    )
    if per_reference and confirmed_any and not drift:
        drift = _drift_reason(full_stock, closing) or _drift_reason(
            confirm_stock, closing
        )
        if drift:
            log(f"{drift}; no candidate can be ranked against stock")
    profiles = {}
    for obj, metric in _METRICS.items():
        eligible = []
        for candidate in [] if drift else confirmed[obj]:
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
    response = _dose_response(short_stock, rows)
    for region in response:
        log(f"Measured reference dose response {region}")
    return {
        "region_trials": rows,
        "measured_profiles": profiles,
        "reference_dose_response": response,
        "baseline_drift": drift,
    }


def run_reference_clock_scan(
    original_q2: tuple[int, ...],
    efficiency: dict,
    *,
    start_core_mhz: int,
    target_core_mhz: int,
    set_pair: Callable[[tuple[int, ...], int], None],
    measure: Callable[[int], dict],
    log: Callable[[str], None],
    journal_path: Path,
    final_seconds: int = 120,
) -> dict:
    """Benchmark absolute core ceilings on the verified Efficiency curve under its board lease."""
    original = _references(original_q2)
    if not all(
        type(v) is int and v > 0
        for v in (start_core_mhz, target_core_mhz, final_seconds)
    ):
        raise ValueError(
            "Core ceilings and measurement duration must be positive integers"
        )
    clocks = clock_rungs(start_core_mhz, target_core_mhz)
    raw_steps = efficiency.get("steps_down")
    if (
        efficiency.get("outcome") != "passed"
        or efficiency.get("opencl_passed") is not True
        or efficiency.get("q2rtx_passed") is not True
        or not isinstance(efficiency.get("voltage_regions"), list)
        or not isinstance(raw_steps, (list, tuple))
        or len(raw_steps) != 5
        or not all(type(s) is int and 0 <= s <= _MAX_STEPS for s in raw_steps)
    ):
        raise ValueError(
            "Core scan requires a verified five-reference Efficiency result"
        )
    _require_measurement(efficiency, original, final_seconds)
    steps = tuple(raw_steps)
    raw = _references(
        tuple(v - s * _STEP_Q2 for v, s in zip(original, steps, strict=True))
    )
    references_mv = [v / 4 for v in raw]
    if efficiency.get("references_mv") != references_mv:
        raise ValueError(
            "Efficiency references differ from the selected board's starting table"
        )
    # Board identity is in the caller's filename. A different curve has different clock limits.
    curve = "-".join(map(str, raw))
    path = journal_path.with_name(f"{journal_path.stem}-core-{curve}.json")
    try:
        limit = json.loads(path.read_text(encoding="utf-8"))["first_unsafe_mhz"]
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("invalid clock bound")
    except FileNotFoundError:
        limit = None
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"Invalid reference clock trial journal at {path}") from exc

    def save_limit(mhz: int | None) -> None:
        atomic_write_json(
            path, {"first_unsafe_mhz": mhz}, durable=True, claim_ownership=False
        )

    rows = []

    def trial(clock: int, stage: str) -> dict:
        raised = clock != start_core_mhz
        log(
            f"{stage} at {clock} MHz on references {references_mv} mV, {final_seconds}s per workload"
        )
        # A crash, incomplete measurement or failed restore keeps this ceiling and higher ones blocked.
        if raised:
            save_limit(clock)
        try:
            try:
                set_pair(steps, clock)
                row = {
                    **_measure_trial(measure, original, final_seconds),
                    "stage": stage,
                    "steps_down": steps,
                    "references_mv": references_mv,
                    "duration_s": final_seconds,
                    "sclk_max_mhz": clock,
                }
            finally:
                if raised or steps != _STOCK:
                    set_pair(_STOCK, start_core_mhz)
                    log(
                        f"Restored original reference table and {start_core_mhz} MHz ceiling"
                    )
        except BaseException as exc:
            log(
                f"{stage} at {clock} MHz interrupted or unverified: {type(exc).__name__} {exc}"
            )
            raise
        rows.append(row)
        if row["outcome"] == "passed":
            if raised:
                save_limit(limit)
            log(
                f"Verified {clock} MHz: {row['avg_fps']:.2f} FPS, {row['avg_power_w']:.2f} W, "
                f"{row['temperature_c']:.1f} C, regions {row['regions']}"
            )
        else:
            log(f"Rejected {clock} MHz: {row}")
            if not raised:
                raise RuntimeError(
                    "The fixed Efficiency curve failed workload validation at the starting clock"
                )
        return row

    control = trial(start_core_mhz, "Fixed-curve clock control")
    for clock in clocks:
        if limit is not None and clock >= limit:
            log(
                f"Skipping {clock} MHz and above: {limit} MHz failed or was interrupted on this curve"
            )
            break
        if trial(clock, "Full reference and core confirmation")["outcome"] != "passed":
            break
    selected = control
    drift = None
    if len(rows) > 1:
        closing = trial(start_core_mhz, "Closing fixed-curve clock control")
        drift = _drift_reason(control, closing)
        if drift:
            log(f"{drift}; keeping the fixed curve at the starting clock")
        for row in [] if drift else rows[1:-1]:
            if row["outcome"] != "passed":
                continue
            for baseline in (control, closing):
                reason = _rejection(row, baseline, "performance")
                if reason:
                    row["performance_rejection"] = reason
                    log(
                        f"Rejected {row['sclk_max_mhz']} MHz against {baseline['stage']}: {reason}"
                    )
                    break
            else:
                if row["avg_fps"] > selected["avg_fps"]:
                    selected = row
    clock = selected["sclk_max_mhz"]
    log(
        f"Selected {clock} MHz on the fixed Efficiency curve: {selected['avg_fps']:.2f} FPS "
        f"against {control['avg_fps']:.2f} FPS at {start_core_mhz} MHz"
    )
    return {
        **_profile(selected, control),
        "stock_fallback": steps == _STOCK and clock == start_core_mhz,
        "clock_fallback": clock == start_core_mhz,
        "initial_sclk_max_mhz": start_core_mhz,
        "curve_control_fps": control["avg_fps"],
        "region_comparison": "fixed Efficiency curve at the starting core ceiling",
        "clock_trials": rows,
        "baseline_drift": drift,
    }
