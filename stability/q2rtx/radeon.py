"""Run the managed Vulkan RT benchmark on the exact AMD device being tuned."""

import re
import subprocess
import sys
from collections.abc import Callable
from uuid import UUID

from common.subprocess_locale import stable_subprocess_env
from stability.amd_opencl import AmdWorkloadInterrupted, normalize_pci_bdf
from stability.q2rtx.assets import resolve_q2rtx_executable
from stability.q2rtx.constants import (
    DEFAULT_LOG_DIR,
    DEFAULT_SINGLE_PASS_TIMEOUT_S,
    Q2RTX_REQUIRED_DATA_FILES,
)
from stability.q2rtx.gpu_binding import radeon_vulkan_env
from stability.q2rtx.install import install_latest_q2rtx
from stability.q2rtx.models import (
    Q2RTXBenchmarkSummary,
    Q2RTXStabilityConfig,
    StabilityTestError,
)
from stability.q2rtx.runtime import run_q2rtx_stability_test


def _devices(report: str) -> list[str]:
    return re.split(r"^GPU\d+:\s*$", report, flags=re.MULTILINE)[1:]


def _pci_address(device: str) -> str | None:
    pci_section = device.partition("VkPhysicalDevicePCIBusInfoPropertiesEXT:\n")[2].split("\n\n", 1)[0]
    pci = dict(re.findall(r"^\s*(pciDomain|pciBus|pciDevice|pciFunction)\s*=\s*(\d+)\s*$", pci_section, re.MULTILINE))
    if len(pci) != 4:
        return None
    domain, bus, slot, function = (int(pci[key]) for key in ("pciDomain", "pciBus", "pciDevice", "pciFunction"))
    return f"{domain:04x}:{bus:02x}:{slot:02x}.{function:x}"


def vulkan_driver(report: str, target_bdf: str) -> str | None:
    """Summarize the Vulkan driver of the device at one PCI address in `vulkaninfo --text` output."""
    keys = ("deviceName", "driverName", "driverInfo", "apiVersion", "driverVersion")
    for device in _devices(report):
        if _pci_address(device) != target_bdf:
            continue
        values = dict(re.findall(rf"^\s*({'|'.join(keys)})\s*=\s*(.+?)\s*$", device, re.MULTILINE))
        return ", ".join(f"{key} {values[key]}" for key in keys if key in values) or None
    return None


def _vulkaninfo() -> str:
    return subprocess.run(
        ["vulkaninfo", "--text"], check=True, capture_output=True, text=True, errors="replace",
        env=radeon_vulkan_env(stable_subprocess_env()), timeout=30,
    ).stdout


def radeon_vulkan_driver(pci_bdf: str) -> str:
    """Best-effort driver summary for scan diagnostics; never raises."""
    try:
        report = _vulkaninfo()
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unavailable ({exc})"
    return vulkan_driver(report, normalize_pci_bdf(pci_bdf)) or "no Vulkan device at this PCI address"


def radeon_vulkan_check(pci_bdf: str) -> tuple[bool, str]:
    """Read-only: the Q2RTX check needs vulkaninfo, a unique device UUID and ray tracing."""
    bdf = normalize_pci_bdf(pci_bdf)
    try:
        report = _vulkaninfo()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Vulkan: vulkaninfo failed ({exc}). Install vulkan-tools and the Mesa Vulkan driver."
    try:
        _vulkan_uuid(report, bdf)
    except StabilityTestError as exc:
        return False, f"Vulkan: {exc}"
    device = next((d for d in _devices(report) if _pci_address(d) == bdf), "")
    if not re.search(r"\bVK_KHR_ray_(?:query|tracing_pipeline)\b", device):
        return False, "Vulkan: the driver exposes no ray tracing for this card. Update Mesa (RADV)."
    return True, f"Vulkan: {vulkan_driver(report, bdf) or 'device found'}, ray tracing available"


def q2rtx_assets_ready() -> bool:
    return _managed_assets_ready()


def _vulkan_uuid(report: str, target_bdf: str) -> str:
    matches: set[str] = set()
    addresses: dict[str, set[str | None]] = {}
    for device in _devices(report):
        values = dict(re.findall(r"^\s*(vendorID|deviceUUID)\s*=\s*([\w-]+)", device, re.MULTILINE))
        try:
            uuid = UUID(values["deviceUUID"])
            vendor = int(values["vendorID"], 0)
        except (ValueError, KeyError):
            continue
        if not uuid.int:
            continue
        address = _pci_address(device)
        addresses.setdefault(uuid.hex, set()).add(address)
        if vendor == 0x1002 and address == target_bdf:
            matches.add(uuid.hex)
    if len(matches) == 1:
        uuid_hex = matches.pop()
        if addresses[uuid_hex] == {target_bdf}:
            return uuid_hex
    raise StabilityTestError(f"Q2RTX cannot identify one Vulkan UUID for Radeon PCI {target_bdf} (VK_EXT_pci_bus_info)")


def _managed_assets_ready() -> bool:
    try:
        executable, workdir = resolve_q2rtx_executable()
    except StabilityTestError:
        return False
    return (
        all((workdir / file).is_file() for file in Q2RTX_REQUIRED_DATA_FILES)
        and b"Q2RTX_TARGET_UUID %s pinned physical device %d" in executable.read_bytes()
    )


def benchmark_amd_q2rtx(
    pci_bdf: str, seconds: int, *, log: Callable[[str], None] | None = None,
    progress: Callable[[dict], None] | None = None,
) -> Q2RTXBenchmarkSummary:
    """Require PCI/UUID identity, a ray-traced measured interval and rendered frames."""
    bdf = normalize_pci_bdf(pci_bdf)
    if seconds < 1:
        raise ValueError("Q2RTX verification requires at least one measured second")
    try:
        report = subprocess.run(
            ["vulkaninfo", "--text"], check=True, capture_output=True, text=True, errors="replace",
            env=radeon_vulkan_env(stable_subprocess_env()), timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise StabilityTestError(f"Q2RTX PCI identification requires working vulkaninfo (vulkan-tools): {exc}") from exc
    uuid_hex = _vulkan_uuid(report.stdout, bdf)
    if not _managed_assets_ready():
        message = "Downloading the managed Quake II RTX benchmark (first use; needs network access)"
        (log or (lambda text: print(text, file=sys.stderr, flush=True)))(message)
        install_latest_q2rtx(show_progress=False, clear_logs=False)
        if not _managed_assets_ready():
            raise StabilityTestError("Managed Q2RTX lacks the UUID-capable renderer or required game data")
    result = run_q2rtx_stability_test(Q2RTXStabilityConfig(
        vulkan_device_uuid=uuid_hex, duration_s=seconds, width=1920, height=1080,
        log_dir=DEFAULT_LOG_DIR / f"radeon-{bdf}", progress_callback=progress,
        # The clock runs from the first measured frame; leave time for shutdown.
        single_pass_timeout_s=max(DEFAULT_SINGLE_PASS_TIMEOUT_S, seconds + 60.0),
    ))
    if result.pinned_device_lost_during_measurement:
        raise AmdWorkloadInterrupted(f"Q2RTX lost the selected Radeon {bdf} during measured rendering. See {result.log_path}")
    if not result.success or result.benchmark_summary is None:
        reason = result.reason
        for line in result.output_tail:
            if "does not support a ray tracing API" in line:
                reason = "the selected Vulkan device exposes no usable ray-tracing API"
                break
        tail = " | ".join(line.strip() for line in result.output_tail[-3:] if line.strip())
        detail = f" Last output: {tail}." if tail else ""
        raise StabilityTestError(f"Q2RTX verification on {bdf} failed ({reason}).{detail} See {result.log_path}")
    summary = result.benchmark_summary
    if summary.measured_s + 0.001 < seconds:
        raise StabilityTestError(f"Q2RTX rendered only {summary.measured_s:.2f} of {seconds}s on {bdf}")
    message = (
        f"Q2RTX PCI {bdf}: {summary.render_frames} rendered frames in {summary.measured_s:.2f}s "
        f"({summary.fps_avg:.1f} FPS). Log: {result.log_path}"
    )
    if log is None:
        print(message, file=sys.stderr, flush=True)
    else:
        log(message)
    return summary


def check_amd_q2rtx(pci_bdf: str, seconds: int, *, log: Callable[[str], None] | None = None) -> bool:
    benchmark_amd_q2rtx(pci_bdf, seconds, log=log)
    return True
