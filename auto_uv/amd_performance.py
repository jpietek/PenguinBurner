"""Compare RX 6600 XT clock trials against measured graphics controls."""

import math
from collections.abc import Callable
from dataclasses import dataclass, field

from auto_uv.scan_mode.efficiency_fps_per_w_policy import EfficiencyPolicyRules

MIN_DROP_MV = 25
MIN_CLOCK_GAIN_PCT = 0.5
MAX_FINALISTS = 2
PERFORMANCE_GOAL = (
    f"At least {MIN_DROP_MV} mV lower mean VDDGFX and {MIN_CLOCK_GAIN_PCT:g}% higher sustained core clock "
    "than at zero offset, with no FPS loss against zero offset or voltage only."
)


def _complete(row: dict) -> bool:
    for key in ("avg_voltage_mv", "avg_clock_mhz", "avg_power_w", "avg_fps", "power_cap_w", "measured_s"):
        value = row.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            return False
    temp = row.get("temperature_c")
    return not isinstance(temp, bool) and isinstance(temp, (float, int)) and math.isfinite(temp)


def _mismatch(stock: dict, row: dict, seconds: int) -> str | None:
    if not _complete(row) or row["measured_s"] + 0.001 < seconds:
        return "missing or incomplete graphics telemetry"
    if row["power_cap_w"] != stock["power_cap_w"]:
        return "power cap changed"
    if abs(row["temperature_c"] - stock["temperature_c"]) > EfficiencyPolicyRules().max_temperature_delta_c:
        return "temperature differs too much from the zero-offset control"
    return None


@dataclass
class PerformanceMeasurements:
    """Keep short screens separate from verified results, including optional VRAM trials."""

    stock: dict
    voltage_only: dict
    measure: Callable[[str, int], dict]
    trials: list[dict] = field(default_factory=list)
    selected: dict | None = None

    def control_problem(self, seconds: int) -> str | None:
        if not _complete(self.stock) or self.stock["measured_s"] + 0.001 < seconds:
            return "incomplete zero-offset telemetry"
        return _mismatch(self.stock, self.voltage_only, seconds)

    def record(self, bdf: str, seconds: int, label: str, clock: int, final: bool) -> dict:
        row = self.measure(bdf, seconds)
        problem = _mismatch(self.stock, row, seconds)
        if not problem:
            if self.stock["avg_voltage_mv"] - row["avg_voltage_mv"] < MIN_DROP_MV:
                problem = f"voltage drop below {MIN_DROP_MV} mV"
            elif row["avg_clock_mhz"] < self.stock["avg_clock_mhz"] * (1 + MIN_CLOCK_GAIN_PCT / 100):
                problem = f"sustained clock gain below {MIN_CLOCK_GAIN_PCT:g}%"
            elif row["avg_fps"] < max(
                self.stock["avg_fps"], self.voltage_only["avg_fps"], (self.selected or {}).get("avg_fps", 0)
            ):
                problem = "lower FPS than a control"
        trial = dict(row, domain=label, ceiling_mhz=clock, final=final, rejection=problem)
        self.trials.append(trial)
        return trial

    def finalists(self, label: str) -> list[int]:
        # A short run can be noisy. Prefer screens meeting the goal, but let a
        # near miss earn full measurement. Only the long run can qualify.
        screens = [r for r in self.trials if r["domain"] == label and not r["final"] and _complete(r)]
        screens.sort(key=lambda r: (bool(r["rejection"]), -r["avg_fps"], r["avg_voltage_mv"], r["ceiling_mhz"]))
        return [r["ceiling_mhz"] for r in screens[:MAX_FINALISTS]]
