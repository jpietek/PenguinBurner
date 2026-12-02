"""Measure six independent signed Radeon boundary offsets using bracketing game controls."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from pathlib import Path

from auto_uv.amd_sweep import MARGIN_MV, SCAN_FLOOR_MV, clock_rungs
from auto_uv.scan_mode.efficiency_fps_per_w_policy import EfficiencyPolicyRules
from common.atomic_write import atomic_write_json

_RULES = EfficiencyPolicyRules()
_STEP_MV = 10
_MAX_REFINEMENTS = 12
_FAILURE_MARGIN_MV = 20
_MIN_DROP_MV = (
    7  # Conservative minimum observable whole-render change for this experiment.
)
_OBJECTIVES = ("efficiency", "performance")


def _vector(values: Sequence[int]) -> tuple[int, ...]:
    if (
        not isinstance(values, (tuple, list))
        or len(values) != 6
        or any(type(v) is not int for v in values)
    ):
        raise ValueError("Expected six signed integer boundary offsets in mV")
    return tuple(values)


def _lower_bounds(
    original: tuple[int, ...], limits: Sequence[Sequence[int]]
) -> tuple[int, ...]:
    if not isinstance(limits, (tuple, list)) or len(limits) != 6:
        raise ValueError("Expected six boundary offset ranges")
    lower = []
    for value, bounds in zip(original, limits, strict=True):
        if (
            not isinstance(bounds, (tuple, list))
            or len(bounds) != 2
            or any(type(v) is not int for v in bounds)
            or not bounds[0] <= value <= bounds[1]
        ):
            raise ValueError(
                "Each original signed offset must be within its own reported bounds"
            )
        # Share the global scan's software floor; never above a deeper start.
        lower.append(max(bounds[0], min(value, SCAN_FLOOR_MV)))
    return tuple(lower)


def _ladder(start: int, low: int):
    while start > low:
        start = max(start - _STEP_MV, low)
        yield start


def describe_boundary_scan(
    original_offsets_mv: Sequence[int] | None = None,
    limits_mv: Sequence[Sequence[int]] | None = None,
) -> str:
    plan = (
        "Test six signed voltage offsets individually in 10 mV downward steps, including a partial final step. "
        f"Continue to the driver floor (at most {SCAN_FLOOR_MV} mV), a failed workload, or two consecutive probes losing over 3% in FPS/W without a performance gain. "
        "Bracket each change with unchanged settings and run OpenCL and Q2RTX for 60 s each per probe, "
        "120 s each for full confirmation. Recheck combined changes and restore the starting tuple after each trial. "
        "Combine individually weak changes and relax interacting offsets in up to 12 extra refinement settings "
        "(up to three workload pairs per full comparison). Before adding unproven edits to a useful curve, compare them against that same curve without them. Retry a noisy comparison once. "
        "After a failed voltage trial, restore an affected index or back it off by at least 20 mV from failure before selecting a setting. "
        f"An index that reaches the {SCAN_FLOOR_MV} mV scan floor without a failure is selected at least {MARGIN_MV} mV above it. "
        "Report the best measured settings among those tested. "
        "Efficiency needs 7 mV lower mean VDDGFX at clocks within 1%, or higher achieved clocks and FPS at the same measured power cap. Repeat close finalists when the simpler setting scores lower."
    )
    if original_offsets_mv is not None or limits_mv is not None:
        if original_offsets_mv is None or limits_mv is None:
            raise ValueError("Both original offsets and their ranges are required")
        original = _vector(original_offsets_mv)
        lows = _lower_bounds(original, limits_mv)
        probe_count = sum(
            math.ceil((start - low) / _STEP_MV)
            for start, low in zip(original, lows, strict=True)
        )
        plan += f" The reported ranges allow up to {probe_count} individual probe settings before confirmation."
        for index, (start, low) in enumerate(zip(original, lows, strict=True), 1):
            first = max(low, start - _STEP_MV)
            second = max(low, first - _STEP_MV)
            values = ", ".join(
                f"{v:+d}" for v in dict.fromkeys((first, second)) if v < start
            )
            plan += f" Index {index}: {start:+d} mV, first trials {values or 'none'} (lower bound {low:+d} mV)."
    return plan


Pair = tuple[tuple[int, ...], int | None]


class _Journal:
    """Keep failed or interrupted settings until a workload pass and verified restoration."""

    def __init__(self, path: Path):
        self.path = path
        self.unsafe: set[Pair] = set()
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["version"] != 1 or not isinstance(record["unsafe"], list):
                raise ValueError("invalid schema")
            for values, clock in record["unsafe"]:
                if clock is not None and type(clock) is not int:
                    raise ValueError("invalid clock")
                self.unsafe.add((_vector(values), clock))
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"Invalid six-boundary scan journal at {path}") from exc

    def prevents(self, pair: Pair) -> bool:
        values, clock = pair
        return any(
            (bad_clock is None or (clock is not None and clock >= bad_clock))
            and all(x <= y for x, y in zip(values, bad_values, strict=True))
            for bad_values, bad_clock in self.unsafe
        )

    def has_voltage_margin(
        self, values: tuple[int, ...], original: tuple[int, ...]
    ) -> bool:
        # A combination can regain margin on any of the indices involved in its
        # failure. Do not penalize a successful voltage-only trial for a clock failure.
        for bad, clock in self.unsafe:
            if clock is not None:
                continue
            if not any(
                value == start or value - failed >= _FAILURE_MARGIN_MV
                for value, failed, start in zip(values, bad, original, strict=True)
                if failed < start
            ):
                return False
        return True

    def records(self) -> list[Pair]:
        return sorted(self.unsafe, key=lambda x: (x[0], x[1] is not None, x[1] or 0))

    def mark(self, pair: Pair, *, unsafe: bool) -> None:
        if unsafe:
            self.unsafe.add(pair)
        else:
            self.unsafe.remove(pair)
        atomic_write_json(
            self.path,
            {
                "version": 1,
                "unsafe": self.records(),
            },
            durable=True,
            claim_ownership=False,
        )


def _validated(row: dict, seconds: int) -> dict:
    if not isinstance(row, dict):
        raise TypeError("Missing six-boundary workload result")
    if row.get("opencl_passed") is False or (
        row.get("opencl_passed") is True and row.get("q2rtx_passed") is False
    ):
        return {**row, "outcome": "workload failed"}
    if row.get("opencl_passed") is not True or row.get("q2rtx_passed") is not True:
        raise RuntimeError("Both OpenCL and Q2RTX must explicitly pass")
    for key in (
        "avg_fps",
        "avg_power_w",
        "avg_clock_mhz",
        "avg_voltage_mv",
        "temperature_c",
        "measured_s",
    ):
        value = row.get(key)
        if (
            not isinstance(value, (float, int))
            or isinstance(value, bool)
            or not math.isfinite(value)
            or (key != "temperature_c" and value <= 0)
        ):
            raise RuntimeError(f"Missing or invalid whole-render {key}")
    if row["measured_s"] + 0.001 < seconds:
        raise RuntimeError(f"Whole-render measurement did not cover {seconds} seconds")
    return {
        **row,
        "outcome": "passed",
        "fps_per_w": row["avg_fps"] / row["avg_power_w"],
        "energy_per_frame_j": row["avg_power_w"] / row["avg_fps"],
    }


class _ControlDrift(RuntimeError):
    """Unchanged settings did not yield comparable measurements."""


def _compare(row: dict, controls: tuple[dict, dict]) -> None:
    before, after = controls
    for key in ("avg_fps", "avg_power_w", "avg_clock_mhz", "avg_voltage_mv"):
        if abs(after[key] / before[key] - 1) > 0.03:
            raise _ControlDrift(f"Bracketing controls drifted over 3% in {key}")
    if (
        abs(after["temperature_c"] - before["temperature_c"])
        > _RULES.max_temperature_delta_c
    ):
        raise _ControlDrift(
            "Bracketing control temperatures drifted beyond scan tolerance"
        )
    fps = row["avg_fps"] / max(c["avg_fps"] for c in controls)
    efficiency = row["fps_per_w"] / max(c["fps_per_w"] for c in controls)
    voltage_drop = min(c["avg_voltage_mv"] for c in controls) - row["avg_voltage_mv"]
    clock_delta = max(
        abs(row["avg_clock_mhz"] / c["avg_clock_mhz"] - 1) for c in controls
    )
    temperature_delta = max(
        abs(row["temperature_c"] - c["temperature_c"]) for c in controls
    )
    reasons = {k: [] for k in _OBJECTIVES}
    if temperature_delta > _RULES.max_temperature_delta_c:
        for objective in _OBJECTIVES:
            reasons[objective].append(
                f"temperature differs by {temperature_delta:.1f} C"
            )
    if fps < 1.01:
        reasons["performance"].append(f"FPS gain {(fps - 1) * 100:+.2f}% is below 1%")
    if fps < 0.99:
        reasons["efficiency"].append(f"FPS loss {(1 - fps) * 100:.2f}% exceeds 1%")
    if efficiency < 1 + _RULES.min_fps_per_w_gain_pct / 100:
        reasons["efficiency"].append(
            f"FPS/W gain {(efficiency - 1) * 100:+.2f}% is below {_RULES.min_fps_per_w_gain_pct:g}%"
        )
    cap = row.get("power_cap_w")
    samples = (before, row, after)
    at_cap = (
        isinstance(cap, (int, float))
        and cap > 0
        and all(
            r.get("power_cap_w") == cap
            and 0.8 <= r.get("cap_residency_fraction", 0) <= 1
            and abs(r["avg_power_w"] / cap - 1) <= 0.03
            and r["core_mhz"] == row["core_mhz"]
            for r in samples
        )
    )
    if clock_delta <= 0.01 + 1e-12 and voltage_drop >= _MIN_DROP_MV:
        evidence = "matched-clock voltage drop"
    elif (
        at_cap
        and fps >= 1.01
        and row["avg_clock_mhz"] >= 1.01 * max(c["avg_clock_mhz"] for c in controls)
    ):
        evidence = "power-limited efficiency gain"
    else:
        evidence = None
        reasons["efficiency"].append(
            f"mean clock difference {clock_delta * 100:.2f}%, VDDGFX drop {voltage_drop:.2f} mV; "
            f"need clocks within 1% and {_MIN_DROP_MV} mV drop, or higher clocks and FPS at the same measured cap"
        )
    row.update(
        efficiency_evidence=evidence,
        control_fps=max(c["avg_fps"] for c in controls),
        voltage_drop_mv=voltage_drop,
        scores={"efficiency": efficiency, "performance": fps},
        rejections=reasons,
    )
    control_energy = min(c["energy_per_frame_j"] for c in controls)
    row.update(
        control_energy_per_frame_j=control_energy,
        energy_per_frame_change_pct=100
        * (row["energy_per_frame_j"] / control_energy - 1),
    )


def _best_measured(rows: list[dict], objective: str) -> dict | None:
    if not rows:
        return None
    best = max(r["scores"][objective] for r in rows)
    # Compare to the absolute best each time to avoid compounding small losses at successive edits.
    within_noise = (r for r in rows if r["scores"][objective] * 1.01 >= best)
    return min(
        within_noise,
        key=lambda r: (
            sum(v != 0 for v in r["changes_mv"]),
            -r["scores"][objective],
            sum(abs(v) for v in r["changes_mv"]),
        ),
    )


def run_boundary_scan(
    original_offsets_mv: tuple[int, ...],
    limits_mv: tuple[tuple[int, int], ...],
    *,
    set_pair: Callable[[tuple[int, ...], int | None], None],
    measure: Callable[[int], dict],
    log: Callable[[str], None],
    journal_path: Path,
    start_core_mhz: int | None = None,
    target_core_mhz: int | None = None,
    probe_seconds: int = 60,
    final_seconds: int = 120,
) -> dict:
    """Test a qualified board under a single exclusive lease; set_pair verifies readback, measure enforces render coverage."""
    original = _vector(original_offsets_mv)
    lower = _lower_bounds(original, limits_mv)
    if (
        type(probe_seconds) is not int
        or type(final_seconds) is not int
        or not 0 < probe_seconds <= final_seconds
    ):
        raise ValueError(
            "Expected positive durations with the final at least as long as a probe"
        )
    if start_core_mhz is not None and type(start_core_mhz) is not int:
        raise ValueError("Expected integer starting core MHz")
    clocks = ()
    if target_core_mhz is not None:
        if type(target_core_mhz) is not int or start_core_mhz is None:
            raise ValueError("Clock scanning needs a starting and target clock setting")
        clocks = clock_rungs(start_core_mhz, target_core_mhz)
    journal = _Journal(journal_path)
    rows: list[dict] = []
    stock: Pair = (original, None)
    cached: tuple[Pair, int, dict] | None = None

    def measurement(pair: Pair, seconds: int, stage: str) -> dict:
        values, clock = pair
        log(
            f"{stage}: offsets {values} mV, core {clock if clock is not None else 'unchanged'}, {seconds}s per workload"
        )
        try:
            set_pair(values, clock)
            row = _validated(measure(seconds), seconds)
        finally:
            if pair != stock:
                set_pair(original, start_core_mhz if clock is not None else None)
                log("Restored and verified original offsets and core setting")
        row.update(
            stage=stage,
            offsets_mv=values,
            changes_mv=tuple(v - s for v, s in zip(values, original, strict=True)),
            core_mhz=clock,
            duration_s=seconds,
            trial_index=len(rows),
        )
        rows.append(row)
        log(f"{stage} {row}")
        return row

    def control(pair: Pair, seconds: int) -> dict:
        nonlocal cached
        if cached is not None and cached[:2] == (pair, seconds):
            return cached[2]
        if pair != stock:
            if journal.prevents(pair):
                raise RuntimeError(
                    "Fixed curve control previously failed or was interrupted; rerun with --amd-reset-history if it came from a crash unrelated to the GPU"
                )
            journal.mark(pair, unsafe=True)
        row = measurement(pair, seconds, "Control")
        if row["outcome"] != "passed":
            raise RuntimeError("The control failed workload validation")
        if pair != stock:
            journal.mark(pair, unsafe=False)
        cached = pair, seconds, row
        return row

    def bracket(
        pair: Pair, seconds: int, stage: str, *, against: Pair = stock
    ) -> dict | None:
        nonlocal cached
        if journal.prevents(pair):
            log(
                f"Skipping {pair}: previously failed or interrupted setting, or a more aggressive setting "
                "(--amd-reset-history forgets it)"
            )
            return None
        for attempt in range(2):
            before = control(against, seconds)
            cached = None
            journal.mark(pair, unsafe=True)
            row = measurement(pair, seconds, stage)
            if row["outcome"] != "passed":
                return None
            # At this point both workloads passed and the original tuple was
            # restored. A noisy or failed stock control is not a GPU crash.
            journal.mark(pair, unsafe=False)
            after = control(against, seconds)
            row["control_trials"] = (before["trial_index"], after["trial_index"])
            try:
                _compare(row, (before, after))
            except _ControlDrift as exc:
                cached = None
                row["comparison_error"] = str(exc)
                log(
                    f"{stage} {pair}: {exc}; comparison discarded (attempt {attempt + 1}/2)"
                )
                if attempt:
                    raise
                continue
            log(
                f"Compared {pair}: voltage drop {row['voltage_drop_mv']:.2f} mV, scores {row['scores']}, rejections {row['rejections']}"
            )
            return row
        raise AssertionError("Bracket finished without a comparison")

    baseline = control(stock, final_seconds)
    confirmed: list[dict] = []
    tested = {original}
    index_stops = []
    proposals: dict[str, list[int]] = {
        k: list(original) for k in (*_OBJECTIVES, "joint")
    }

    # Shallowest allowed change per index that passed all the way to the
    # software scan floor: its headroom below that floor was never tested.
    floor_margins: list[int | None] = [None] * 6

    def safe(values: tuple[int, ...]) -> bool:
        return (
            not journal.prevents((values, None))
            and journal.has_voltage_margin(values, original)
            and all(
                limit is None or value == start or value >= limit
                for value, start, limit in zip(
                    values, original, floor_margins, strict=True
                )
            )
        )

    def full(values: tuple[int, ...], stage: str) -> dict | None:
        if values in tested:
            return next((r for r in confirmed if r["offsets_mv"] == values), None)
        tested.add(values)
        if not safe(values):
            log(f"{stage} {values}: skipped at the recorded failure margin")
            return None
        # A combined result against stock alone cannot attribute a gain to
        # extra indices that never helped individually. Test their marginal
        # contribution on the same underlying curve; cache its confirmation.
        established = tuple(
            v
            if any(proposals[obj][i] != original[i] for obj in _OBJECTIVES)
            else original[i]
            for i, v in enumerate(values)
        )
        marginal = None
        if established not in (original, values):
            if full(established, "Full established-index control") is None:
                return None
            marginal = bracket(
                (values, None),
                final_seconds,
                "Full marginal confirmation of unproven edits",
                against=(established, None),
            )
            if marginal is None or all(marginal["rejections"].values()):
                return None
        row = bracket((values, None), final_seconds, stage)
        if row is not None:
            if marginal is not None:
                row["marginal_trial"] = marginal["trial_index"]
                for obj in _OBJECTIVES:
                    if marginal["rejections"][obj]:
                        row["rejections"][obj].append(
                            "extra edits did not qualify against their established-index control"
                        )
            confirmed.append(row)
        return row

    def eligible(objective: str) -> list[dict]:
        return [
            r
            for r in confirmed
            if not r["rejections"][objective] and safe(r["offsets_mv"])
        ]

    for index, low in enumerate(lower):
        probes = []
        peak_efficiency, losses = 1.0, 0
        floor_stop = f"scan floor {low:+d} mV"
        stop = "driver lower bound" if low == limits_mv[index][0] else floor_stop
        for value in _ladder(original[index], low):
            vector = (*original[:index], value, *original[index + 1 :])
            probe = bracket((vector, None), probe_seconds, f"Index {index + 1} probe")
            if probe is None:
                stop = f"workload failure or journal limit at {value:+d} mV"
                break
            probes.append(probe)
            efficiency, fps = (probe["scores"][k] for k in _OBJECTIVES)
            losses = (
                losses + 1 if efficiency < 0.97 * peak_efficiency and fps < 1.01 else 0
            )
            peak_efficiency = max(peak_efficiency, efficiency)
            if losses >= 2:
                stop = f"two FPS/W losses over 3% without an FPS gain at {value:+d} mV"
                break
        if stop == floor_stop and probes:
            # A driver bound or a failure already limits the depth; the
            # software floor alone says nothing about the remaining headroom.
            floor_margins[index] = low + MARGIN_MV
        # A partial response at a single boundary can be below the detection
        # threshold even when the combination gives a clear improvement.
        for obj in _OBJECTIVES:
            ranked = sorted(
                (r for r in probes if not r["rejections"][obj]),
                key=lambda r: r["scores"][obj],
                reverse=True,
            )
            for probe in ranked:
                candidate = probe["offsets_mv"]
                if not safe(candidate):
                    continue
                row = full(candidate, f"Index {index + 1} full confirmation")
                if row is not None and not row["rejections"][obj]:
                    proposals[obj][index] = candidate[index]
                    break
        safe_probes = [r for r in probes if safe(r["offsets_mv"])]
        if proposals["efficiency"][index] != original[index]:
            proposals["joint"][index] = proposals["efficiency"][index]
        elif safe_probes:
            # Ties go deeper for the exploratory joint trial only. It must
            # earn its own full result before any of these edits can be selected.
            joint = max(
                safe_probes,
                key=lambda r: (r["scores"]["efficiency"], -r["offsets_mv"][index]),
            )
            proposals["joint"][index] = joint["offsets_mv"][index]
        index_stops.append({"index": index, "stop": stop, "probe_count": len(probes)})
        log(f"Stopping index {index + 1}: {stop}, {len(probes)} comparable probes")

    combined = list(
        dict.fromkeys(
            tuple(v)
            for v in proposals.values()
            if sum(a != b for a, b in zip(v, original, strict=True)) >= 2
        )
    )
    for vector in combined:
        full(vector, "Full combined-vector confirmation")

    def refined_neighbors(center: tuple[int, ...], seed: tuple[int, ...]):
        changed = [i for i in range(6) if seed[i] != original[i]]
        if not safe(center):
            # Preserve both indices on a coupled pair: relax either side, or
            # both together for a broad failure, before dropping a whole edit.
            relaxed = list(center)
            for i in changed:
                if center[i] == original[i]:
                    continue
                relaxed[i] = min(original[i], center[i] + _FAILURE_MARGIN_MV)
                yield (*center[:i], relaxed[i], *center[i + 1 :])
            yield tuple(relaxed)
        for i in changed:
            toggle = original[i] if center[i] != original[i] else seed[i]
            yield (*center[:i], toggle, *center[i + 1 :])

    # Inspect missing subsets and partial rollbacks; only fully confirmed
    # vectors may win. Start with the most inclusive proposal, then walk to
    # the best measured setting. Failed centers can continue toward stock.
    if combined:
        seed = max(
            combined,
            key=lambda v: sum(x != y for x, y in zip(v, original, strict=True)),
        )
        center = seed
        tried_centers = set()
        budget = _MAX_REFINEMENTS
        pending = []
        while budget and center not in tried_centers:
            tried_centers.add(center)
            for neighbor in refined_neighbors(center, seed):
                if neighbor in tested or not safe(neighbor):
                    continue
                row = full(neighbor, "Full efficiency subset refinement")
                budget -= 1
                if row is None:
                    pending.append(neighbor)
                if not budget:
                    break
            best = _best_measured(eligible("efficiency"), "efficiency")
            if pending:
                center = pending.pop()
            elif best is not None:
                center = best["offsets_mv"]
            else:
                break

    # When a simpler finalist is within 1% of the highest score, repeat both.
    # Trust a small lead only when it holds in two independent full brackets.
    repeats: dict[tuple[int, ...], dict] = {}
    for objective in _OBJECTIVES:
        candidates = eligible(objective)
        simple = _best_measured(candidates, objective)
        if simple is None:
            continue
        top = max(candidates, key=lambda row: row["scores"][objective])
        if simple["scores"][objective] == top["scores"][objective]:
            continue
        for finalist in (simple, top):
            vector = finalist["offsets_mv"]
            if vector not in repeats:
                repeat = bracket(
                    (vector, None), final_seconds, "Full close-finalist repeat"
                )
                if repeat is not None:
                    repeats[vector] = repeat
                    finalist["repeat_trial"] = repeat["trial_index"]

    profiles = {}
    for objective in _OBJECTIVES:
        candidates = [
            r
            for r in eligible(objective)
            if r["offsets_mv"] not in repeats
            or not repeats[r["offsets_mv"]]["rejections"][objective]
        ]
        selected = _best_measured(candidates, objective) or baseline
        if candidates:
            top = max(candidates, key=lambda row: row["scores"][objective])
            top_repeat = repeats.get(top["offsets_mv"])
            simpler_repeat = repeats.get(selected["offsets_mv"])
            if (
                top_repeat
                and simpler_repeat
                and top["scores"][objective] > selected["scores"][objective]
                and top_repeat["scores"][objective]
                > simpler_repeat["scores"][objective]
            ):
                selected = top
        profiles[objective] = {
            "control_fps": baseline["avg_fps"],
            "control_energy_per_frame_j": baseline["energy_per_frame_j"],
            "energy_per_frame_change_pct": 0.0,
            "voltage_drop_mv": 0.0,
            **selected,
            "stock_fallback": selected is baseline,
            "clock_fallback": False,
        }
    if clocks:
        efficiency = profiles["efficiency"]
        fixed: Pair = (efficiency["offsets_mv"], None)
        base = control(fixed, final_seconds)
        winner = base
        for clock in clocks:
            row = bracket(
                (fixed[0], clock),
                final_seconds,
                "Full fixed-curve clock confirmation",
                against=fixed,
            )
            if row is None:
                break
            if not row["rejections"]["performance"] and (
                winner is base
                or row["scores"]["performance"] > winner["scores"]["performance"]
            ):
                winner = row
        prior = profiles["performance"]
        curve_gain = efficiency.get("scores", {}).get("performance", 1.0)
        clock_gain = winner.get("scores", {}).get("performance", 1.0)
        # Clock trials use the fixed efficient vector as the control. Convert
        # back to the original-control scale before replacing a voltage finalist.
        if (
            not prior["stock_fallback"]
            and prior["scores"]["performance"] >= curve_gain * clock_gain
        ):
            prior.update(core_mhz=start_core_mhz, clock_fallback=True)
            log(
                "Keeping the faster confirmed voltage-only Performance setting at the original clock"
            )
        else:
            profiles["performance"] = {
                "control_fps": base["avg_fps"],
                "control_energy_per_frame_j": base["energy_per_frame_j"],
                "energy_per_frame_change_pct": 0.0,
                "voltage_drop_mv": 0.0,
                **winner,
                "core_mhz": start_core_mhz if winner is base else winner["core_mhz"],
                "stock_fallback": winner is base and fixed == stock,
                "clock_fallback": winner is base,
            }
    for obj, row in profiles.items():
        log(
            f"Selected {obj} among measured settings: offsets {row['offsets_mv']} mV, core {row['core_mhz']}, "
            f"{row['avg_fps']:.2f} FPS, {row['fps_per_w']:.3f} FPS/W, {row['energy_per_frame_j']:.4f} J/frame "
            f"({row['energy_per_frame_change_pct']:+.2f}% against bracketing control)"
        )
    return {
        "boundary_trials": rows,
        "boundary_stop_reasons": index_stops,
        "journal_unsafe": journal.records(),
        "measured_profiles": profiles,
    }
