"""Read-only checks that a Radeon can run the scan's OpenCL and Quake II RTX workloads."""

from __future__ import annotations

from stability.amd_opencl import check_amd_opencl
from stability.q2rtx.radeon import q2rtx_assets_ready, radeon_vulkan_check


def radeon_workload_checks(pci_bdf: str) -> list[tuple[bool, str]]:
    """Report every missing workload prerequisite at once, before any GPU setting changes."""
    checks: list[tuple[bool, str]] = []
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
