"""Read-only checks that a Radeon can run the scan's OpenCL and Quake II RTX workloads."""

from __future__ import annotations

from pathlib import Path

from stability.amd_opencl import check_amd_opencl
from stability.q2rtx.radeon import q2rtx_assets_ready, radeon_vulkan_check


_PROC = Path("/proc")
_TUNING_TOOLS = {"corectrl", "corectrl_helper"}


def _running_tuning_tools() -> set[str]:
    found: set[str] = set()
    try:
        entries = list(_PROC.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            name = (entry / "comm").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if name in _TUNING_TOOLS:
            found.add(name)
    return found


def radeon_workload_checks(pci_bdf: str) -> list[tuple[bool, str]]:
    """Report every missing workload prerequisite at once, before any GPU setting changes."""
    checks: list[tuple[bool, str]] = []
    if _running_tuning_tools():
        checks.append(
            (False, "CoreCtrl is running and can rewrite GPU settings during the scan; quit it first.")
        )
    try:
        passed = check_amd_opencl(pci_bdf, 0)
        checks.append(
            (passed, "OpenCL: device found and computed correctly" if passed
             else "OpenCL: the device returned wrong results at stock settings")
        )
    except (RuntimeError, OSError, ValueError) as exc:
        checks.append((False, f"OpenCL: {exc}"))
    checks.append(radeon_vulkan_check(pci_bdf))
    checks.append(
        (True, "Quake II RTX: installed" if q2rtx_assets_ready()
         else "Quake II RTX: downloads on first use (needs network access)")
    )
    return checks
