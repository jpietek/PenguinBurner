"""Private per-scan reports and read-only Linux Radeon hwmon sampling."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from importlib import metadata
from itertools import pairwise
from pathlib import Path
from statistics import fmean
from time import monotonic
from typing import NamedTuple, TextIO
from urllib.parse import unquote, urlparse

from common.penguin_burner_paths import default_user_config_dir
from stability.amd_opencl import normalize_pci_bdf

_PCI_DEVICES = Path("/sys/bus/pci/devices")
_AMDGPU_PARAMETERS = Path("/sys/module/amdgpu/parameters")
_OS_RELEASE = Path("/etc/os-release")
_SAMPLE_INTERVAL_S = 5.0
_JOURNAL_LINES = 400


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _number(path: Path) -> int | None:
    try:
        return int(_text(path))
    except ValueError:
        return None


def _hwmon(device: Path) -> Path | None:
    try:
        return next(
            (p for p in (device / "hwmon").iterdir() if _text(p / "name") == "amdgpu"),
            None,
        )
    except OSError:
        return None


class _RegionSample(NamedTuple):
    voltage_mv: float
    clock_mhz: float
    power_w: float
    temperature_c: float
    power_cap_w: float | None = None


def _region_sample(
    device: Path, hwmon: Path | None
) -> tuple[_RegionSample | None, str]:
    def read(name: str, divisor: int = 1) -> float | None:
        raw = _number(hwmon / name) if hwmon is not None else None
        return None if raw is None else raw / divisor

    mv = read("in0_input")
    mhz = read("freq1_input", 1_000_000)
    power_source = "power1_average"
    watts = read(power_source, 1_000_000)
    if watts is None:
        power_source = "power1_input"
        watts = read(power_source, 1_000_000)
    temp = read("temp1_input", 1000)
    load = _number(device / "gpu_busy_percent")
    fields = f"voltage_mv={mv} clock_mhz={mhz} power_w={watts} temperature_c={temp} load_pct={load}"
    if watts is not None:
        fields += f" power_source={power_source}"
    cap = read("power1_cap", 1_000_000)
    if cap is not None and cap > 0:
        fields += f" power_cap_w={cap:g}"
    fan = read("fan1_input")
    if fan is not None:
        fields += f" fan_rpm={fan:g}"
    # Reject missing channels, idle zeroes and impossible unit/sentinel values on a desktop Radeon.
    if (
        mv is None
        or not 100 <= mv <= 2000
        or mhz is None
        or not 0 < mhz <= 6000
        or watts is None
        or not 0 < watts <= 1000
        or temp is None
        or not -40 <= temp <= 150
    ):
        return None, fields
    return _RegionSample(mv, mhz, watts, temp, cap), fields


class RadeonRegionMeter:
    """One read per measured render heartbeat, coalescing requests if sysfs stalls."""

    def __init__(self, references: tuple[float, ...] | None, log: Callable[[str], None]):
        if references is not None and (
            len(references) != 5
            or any(not math.isfinite(v) or v <= 0 for v in references)
            or any(a >= b for a, b in pairwise(references))
        ):
            raise ValueError(
                "Five increasing voltage references are required for a Radeon region scan."
            )
        self.references = references or ()
        self.log = log
        self._changed = threading.Condition()
        self._pending: tuple[float, float] | None = None
        self._closed = False
        self._phase_id = 0
        self._unconfirmed: tuple[float, _RegionSample] | None = None
        self._samples: list[tuple[float, _RegionSample]] = []

    def progress(self, state: dict) -> None:
        with self._changed:
            if self._closed:
                return
            if state.get("benchmark_phase") == "measure":
                # A second render heartbeat confirms the preceding read finished in-phase.
                if self._unconfirmed is not None:
                    self._samples.append(self._unconfirmed)
                self._pending = monotonic(), float(state["net_elapsed_s"])
                self._changed.notify()
            else:
                self._phase_id += 1
                self._pending = None
            self._unconfirmed = None

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._pending = None
            self._changed.notify()

    def collect(self, fd: int, bdf: str) -> None:
        try:
            device = Path(f"/proc/self/fd/{fd}")
            hwmon = _hwmon(device)
            if hwmon is not None and _text(hwmon / "in0_label").casefold() not in (
                "",
                "vddgfx",
            ):
                hwmon = None
            while True:
                with self._changed:
                    self._changed.wait_for(
                        lambda: self._closed or self._pending is not None
                    )
                    if self._closed:
                        return
                    assert self._pending is not None
                    requested, elapsed = self._pending
                    phase = self._phase_id
                    self._pending = None
                timestamp = datetime.now(UTC).isoformat(timespec="milliseconds")
                sample, fields = _region_sample(device, hwmon)
                end = monotonic()
                # A long read can mix different GPU operating points between channels.
                fresh = end - requested <= 1.0
                with self._changed:
                    if self._closed:
                        return
                    in_phase = phase == self._phase_id
                    if sample is not None and fresh and in_phase:
                        self._unconfirmed = elapsed, sample
                self.log(
                    f"Measured telemetry {bdf} at {timestamp} render_s={elapsed:.3f} {fields} "
                    f"paired={sample is not None and fresh and in_phase}"
                )
        finally:
            # This thread owns the descriptor even if a blocked sysfs read outlives close().
            os.close(fd)

    def result(self, fps: float, measured_seconds: float) -> dict:
        if (
            not math.isfinite(fps)
            or fps <= 0
            or not math.isfinite(measured_seconds)
            or measured_seconds < 5
        ):
            raise RuntimeError(
                "Radeon calibration requires positive measured FPS and at least five seconds of rendering."
            )
        with self._changed:
            # Bucket by render seconds so a burst cannot replace missing time after a stall.
            bins = {
                int(elapsed): row
                for elapsed, row in self._samples
                if 0 <= elapsed < measured_seconds
            }
        if len(bins) < math.ceil(measured_seconds * 0.8):
            raise RuntimeError(
                f"Radeon telemetry covered {len(bins)} of {measured_seconds:.1f} render seconds; "
                "80% require paired Radeon voltage, clock, power and temperature."
            )
        rows = list(bins.values())
        avg_clock = fmean(row.clock_mhz for row in rows)
        report = {
            "avg_fps": fps,
            "avg_power_w": fmean(row.power_w for row in rows),
            "avg_voltage_mv": fmean(row.voltage_mv for row in rows),
            "temperature_c": fmean(row.temperature_c for row in rows),
            "sample_count": len(rows),
            "measured_s": measured_seconds,
        }
        if not self.references:
            cap = rows[0].power_cap_w
            if cap is not None and cap > 0 and all(row.power_cap_w == cap for row in rows):
                report["power_cap_w"] = cap
                report["cap_residency_fraction"] = fmean(
                    0.97 * cap <= row.power_w <= 1.03 * cap for row in rows
                )
            # The kernel supplies six voltage offsets without their clock coordinates.
            # Report actual render seconds by frequency so different operating points can be compared.
            residency = Counter(100 * int(row.clock_mhz // 100) for row in rows)
            return {
                **report,
                "avg_clock_mhz": avg_clock,
                "clock_residency_100mhz_bins_s": dict(sorted(residency.items())),
            }
        groups: list[list[_RegionSample]] = [[] for _ in self.references]
        for row in rows:
            region = min(
                range(len(groups)),
                key=lambda i: abs(self.references[i] - row.voltage_mv),
            )
            groups[region].append(row)
        return {
            **report,
            "avg_core_clock_mhz": avg_clock,
            "regions": [
                {
                    "reference_mv": ref,
                    "sample_count": len(group),
                    "avg_voltage_mv": fmean(row.voltage_mv for row in group)
                    if group
                    else None,
                    "avg_clock_mhz": fmean(row.clock_mhz for row in group)
                    if group
                    else None,
                    "avg_power_w": fmean(row.power_w for row in group)
                    if group
                    else None,
                }
                for ref, group in zip(self.references, groups, strict=True)
            ],
        }


@contextmanager
def radeon_region_meter(
    pci: str, references_mv: tuple[float, ...] | None, *, log: Callable[[str], None]
) -> Iterator[RadeonRegionMeter]:
    bdf = normalize_pci_bdf(pci)
    meter = RadeonRegionMeter(references_mv, log)
    fd = os.open(_PCI_DEVICES / bdf, os.O_DIRECTORY | os.O_PATH | os.O_CLOEXEC)
    try:
        if _text(Path(f"/proc/self/fd/{fd}/vendor")) != "0x1002":
            raise RuntimeError(f"Selected Radeon at {bdf} is no longer present")
        worker = threading.Thread(
            target=meter.collect,
            args=(fd, bdf),
            name="pburn-radeon-regions",
            daemon=True,
        )
        worker.start()
    except BaseException:
        os.close(fd)
        raise
    try:
        yield meter
    finally:
        meter.close()
        worker.join(timeout=0.25)


def _sensor_sample(device: Path) -> str:
    if _text(device / "vendor") != "0x1002":
        return "Radeon sensor data unavailable"
    hwmon = _hwmon(device)
    fields = []
    frequency = _number(hwmon / "freq1_input") if hwmon else None
    if frequency is not None:
        fields.append(f"core {frequency / 1e6:g} MHz")
    else:
        active = re.search(
            r"^\s*\w+:\s*(\d+)\s*MHz\s*\*\s*$",
            _text(device / "pp_dpm_sclk"),
            re.I | re.M,
        )
        if active:
            fields.append(f"active DPM clock {active[1]} MHz")
    if hwmon:
        memory = _number(hwmon / "freq2_input")
        if memory is not None:
            fields.append(f"VRAM {memory / 1e6:g} MHz")
        voltage = _number(hwmon / "in0_input")
        if voltage is not None:
            fields.append(f"VDDGFX {voltage} mV")
        power = _number(hwmon / "power1_average")
        if power is None:
            power = _number(hwmon / "power1_input")
        if power is not None:
            fields.append(f"power {power / 1e6:g} W")
        temp = _number(hwmon / "temp1_input")
        if temp is not None:
            fields.append(f"temperature {temp / 1000:g} °C")
    busy = _number(device / "gpu_busy_percent")
    if busy is not None:
        fields.append(f"GPU busy {busy}%")
    return ", ".join(fields) or "Radeon sensor data unavailable"


def _git(source: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(source), *args],
            capture_output=True, text=True, timeout=5, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip()


def _package_build() -> str:
    """Installed version, plus the commit when pip installed from a local checkout."""
    try:
        dist = metadata.distribution("penguin-burner")
    except metadata.PackageNotFoundError:
        return "PenguinBurner (not installed as a package)"
    build = f"PenguinBurner {dist.version}"
    try:
        url = json.loads(dist.read_text("direct_url.json") or "{}").get("url", "")
    except (ValueError, OSError, AttributeError):
        url = ""
    parsed = urlparse(url)
    if parsed.scheme == "file":
        # Report only the commit: the checkout path can contain the user's name.
        source = Path(unquote(parsed.path))
        commit = _git(source, "rev-parse", "--short=12", "HEAD")
        if commit:
            changed = _git(source, "status", "--porcelain", "--untracked-files=no")
            build += f", commit {commit}{' with local changes' if changed else ''}"
    return build


def _os_name() -> str:
    try:
        text = _OS_RELEASE.read_text(encoding="utf-8")
    except OSError:
        return "unknown distribution"
    match = re.search(r'^PRETTY_NAME="?([^"\n]+)"?$', text, re.MULTILINE)
    return match[1] if match else "unknown distribution"


def environment_lines(pci_bdf: str) -> list[str]:
    """Read-only facts a tester's single log needs: build, system and the card's controls."""
    bdf = normalize_pci_bdf(pci_bdf)
    device = _PCI_DEVICES / bdf
    lines = [
        f"Build: {_package_build()}",
        f"System: {_os_name()}; Linux {platform.release()}; Python {platform.python_version()}",
        "amdgpu ppfeaturemask: "
        + (_text(_AMDGPU_PARAMETERS / "ppfeaturemask") or "unavailable"),
    ]
    ids = [
        _text(device / name) or "?"
        for name in ("vendor", "device", "revision", "subsystem_vendor", "subsystem_device")
    ]
    lines.append(
        f"Card {bdf}: PCI {ids[0]}:{ids[1]} rev {ids[2]}, subsystem {ids[3]}:{ids[4]}, "
        f"VBIOS {_text(device / 'vbios_version') or 'unavailable'}"
    )
    hwmon = _hwmon(device)
    controls = [
        f"performance level {_text(device / 'power_dpm_force_performance_level') or '?'}",
    ]
    active = re.search(r"^.*\*.*$", _text(device / "pp_power_profile_mode"), re.MULTILINE)
    if active:
        controls.append(f"power profile {' '.join(active[0].split())}")
    if hwmon:
        for label, name, divisor in (
            ("power cap", "power1_cap", 1e6),
            ("default cap", "power1_cap_default", 1e6),
        ):
            value = _number(hwmon / name)
            if value is not None:
                controls.append(f"{label} {value / divisor:g} W")
        fan = _text(hwmon / "pwm1_enable")
        if fan:
            controls.append(f"fan mode {fan}")
    lines.append("Controls: " + ", ".join(controls))
    features = _text(device / "pp_features").splitlines()
    if features:
        lines.append(f"SMU features: {features[0]}")
    for name in ("pp_dpm_sclk", "pp_dpm_mclk"):
        levels = " | ".join(_text(device / name).splitlines())
        if levels:
            lines.append(f"{name}: {levels}")
    for name in ("pp_od_clk_voltage", "pp_od_vddgfx_boundaries"):
        for row in _text(device / name).splitlines():
            lines.append(f"{name}: {row}")
    return lines


def _daemon_journal(since: float) -> list[str]:
    command = [
        "journalctl", "-u", "penguin-burnerd.service", "--since", f"@{int(since)}",
        "--no-pager", "-q", "-o", "short-iso", "--no-hostname",
    ]
    hint = "attach `journalctl -u penguin-burnerd.service -b` by hand"
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"Daemon journal unavailable ({exc}); {hint}"]
    rows = result.stdout.splitlines()
    if result.returncode or not rows:
        reason = (result.stderr.strip().splitlines() or ["no entries for this scan"])[0]
        return [f"Daemon journal unavailable ({reason}); {hint}"]
    skipped = len(rows) - _JOURNAL_LINES
    note = [f"Daemon journal: {skipped} earlier lines omitted"] if skipped > 0 else []
    return note + [f"Daemon journal: {row}" for row in rows[-_JOURNAL_LINES:]]


class AmdScanDiagnostics:
    def __init__(self) -> None:
        self.path: Path | None = None
        self._file: TextIO | None = None
        self._lock = threading.Lock()

    def log(self, message: str, *, terminal: bool = True) -> None:
        stamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        # Testers post these logs publicly; workload log paths carry the home directory.
        text = str(message).replace(str(Path.home()), "~")
        entries = "".join(f"{stamp} {part}\n" for part in text.splitlines())
        with self._lock:
            if self._file is not None:
                try:
                    self._file.write(entries)
                    self._file.flush()
                    os.fsync(self._file.fileno())
                except OSError as exc:
                    self._file = None
                    print(
                        f"Radeon diagnostic file unavailable: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
            if terminal:
                print(entries, file=sys.stderr, end="", flush=True)

    @contextmanager
    def monitor(self, pci_bdf: str) -> Iterator[None]:
        bdf = normalize_pci_bdf(pci_bdf)
        device = _PCI_DEVICES / bdf
        stop = threading.Event()

        def sample() -> None:
            # Keep reads attached to this device even if hotplug reuses its BDF.
            try:
                fd = os.open(device, os.O_DIRECTORY | os.O_PATH | os.O_CLOEXEC)
            except OSError:
                self.log(f"Telemetry {bdf}: Radeon sensor data unavailable")
                return
            try:
                pinned = Path(f"/proc/self/fd/{fd}")
                while not stop.is_set():
                    reading = _sensor_sample(pinned)
                    if stop.is_set():
                        return
                    self.log(f"Telemetry {bdf}: {reading}")
                    stop.wait(_SAMPLE_INTERVAL_S)
            finally:
                os.close(fd)

        worker = threading.Thread(
            target=sample, name="pburn-radeon-sensors", daemon=True
        )
        worker.start()
        try:
            yield
        finally:
            stop.set()
            # A DRM reset can stall a sysfs read. Cleanup must still return to the daemon.
            worker.join(timeout=0.25)


@contextmanager
def amd_scan_diagnostics() -> Iterator[AmdScanDiagnostics]:
    report = AmdScanDiagnostics()
    started = datetime.now(UTC).timestamp()
    directory = default_user_config_dir() / "debug-logs"
    with ExitStack() as files:
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            fd, filename = tempfile.mkstemp(
                dir=directory, prefix=f"amd-scan-{stamp}-", suffix=".log"
            )
            report._file = files.enter_context(os.fdopen(fd, "w", encoding="utf-8"))
            report.path = Path(filename)
        except OSError as exc:
            report.log(f"Could not open a Radeon diagnostic file: {exc}")
        try:
            if report.path is not None:
                report.log(f"Radeon scan log: {report.path}")
            yield report
        except KeyboardInterrupt:
            report.log("Radeon scan cancelled.")
            raise
        except Exception as exc:
            report.log(f"Radeon scan failed ({type(exc).__name__}): {exc}")
            raise
        else:
            report.log("Radeon scan completed.")
        finally:
            if report.path is not None:
                journal = _daemon_journal(started)
                if journal:
                    # The terminal mirrors the log except for this appended journal.
                    report.log(f"Appending {len(journal)} daemon journal line(s) to the scan log.")
                for line in journal:
                    report.log(line, terminal=False)
            with report._lock:
                report._file = None
                try:
                    files.close()
                except OSError as exc:
                    print(
                        f"Could not close the Radeon diagnostic file: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
