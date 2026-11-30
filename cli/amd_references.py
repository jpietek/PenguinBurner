"""Route explicit RX 6600 XT reference trials through the daemon and the two workloads."""

from __future__ import annotations

import hashlib
import json
import platform
import signal
from typing import Any

from auto_uv.amd_region_scan import describe_reference_scan, run_reference_scan
from common.penguin_burner_paths import default_user_config_dir
from runtime.daemon_client import amd_release_offset, amd_set_references, amd_status
from runtime.support.amd_scan_diagnostics import AmdScanDiagnostics, radeon_region_meter
from stability.amd_opencl import check_amd_opencl
from stability.q2rtx.radeon import benchmark_amd_q2rtx, check_amd_q2rtx


def run_reference_command(
    card: dict[str, Any], diag: AmdScanDiagnostics | None, *, lact_active: bool
) -> int:
    pci = card["pci_bus_id"]
    references: tuple[float, ...] = tuple(card.get("calibration_references_mv") or ())
    if len(references) != 5:
        raise ValueError(
            "Five-zone requires a supported RX 6600 XT per-part PowerPlay table."
        )
    if lact_active or not card.get("can_test_references"):
        raise ValueError(
            card.get("reference_reason")
            or "Reference trials are unavailable on this card."
        )
    original = tuple(int(mv * 4) for mv in references)
    plan = f"RX 6600 XT {pci} · Current references {list(references)} mV.\n{describe_reference_scan()}"
    if diag is None:
        print(plan, flush=True)
        return 0
    diag.log(plan)
    board = card["board_id"]
    identity = hashlib.sha256(
        json.dumps([board, original, card.get("vbios_version")]).encode()
    ).hexdigest()
    journal = (
        default_user_config_dir() / "amd-scans" / f"{pci}-{identity}-references.json"
    )
    diag.log(
        f"Kernel {platform.release()}; initial driver settings {card.get('offset_mv')} mV global, "
        f"{card.get('sclk_max_mhz')} MHz core, {card.get('mclk_max_mhz')} MHz memory"
    )
    controls = {
        key: card.get(key)
        for key in (
            "offset_mv",
            "sclk_min_mhz",
            "sclk_max_mhz",
            "mclk_max_mhz",
            "vbios_version",
        )
    }
    expected = original
    zero = (0,) * 5

    def verify():
        live = next(
            (c for c in amd_status()["cards"] if c.get("pci_bus_id") == pci), {}
        )
        raw = tuple(mv * 4 for mv in (live.get("calibration_references_mv") or ()))
        if live.get("board_id") != board or raw != expected:
            raise RuntimeError(
                f"Reference readback changed at {pci}. Expected {expected} Q2, received {raw}."
            )
        if any(live.get(key) != value for key, value in controls.items()):
            raise RuntimeError(f"GPU controls changed during reference scan on {pci}.")
        diag.log(f"Readback {pci} references_q2={raw}; mV={[v / 4 for v in raw]}")

    def set_steps(steps):
        nonlocal expected
        target = tuple(v - 25 * n for v, n in zip(original, steps, strict=True))
        diag.log(
            f"Daemon request {pci} steps_down={steps}; expected_q2={expected}; target_q2={target}"
        )
        reply = amd_set_references(pci, expected, steps)
        if (
            reply.get("pci_bus_id") != pci
            or tuple(reply.get("references_q2", ())) != target
        ):
            raise RuntimeError(f"Unexpected reference apply response on {pci}: {reply}")
        expected = target
        verify()

    def measure(seconds):
        verify()
        diag.log(f"OpenCL {pci} starting {seconds}s at references_q2={expected}")
        if not check_amd_opencl(pci, seconds, log=diag.log):
            verify()
            diag.log("OpenCL reported a compute mismatch.")
            return {"opencl_passed": False}
        verify()
        diag.log(
            f"OpenCL passed. Q2RTX {pci} starting {seconds}s at references_q2={expected}"
        )
        with radeon_region_meter(pci, references, log=diag.log) as meter:
            summary = benchmark_amd_q2rtx(
                pci, seconds, log=diag.log, progress=meter.progress
            )
        verify()
        return {
            **meter.result(summary.fps_avg, summary.measured_s),
            "opencl_passed": True,
            "q2rtx_passed": True,
        }

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    old_handler = signal.signal(signal.SIGTERM, interrupt)
    try:
        # Acquire without a table upload. The daemon owns rollback even if the client disappears.
        diag.log(f"Acquiring temporary reference lease on {pci}")
        try:
            reply = amd_set_references(pci, expected, zero)
        except (RuntimeError, KeyboardInterrupt):
            # A request can reach the daemon before its reply reaches the client.
            try:
                restored = amd_release_offset(pci)
                diag.log(f"Release after unconfirmed acquisition on {pci}: {restored}")
            except RuntimeError as err:
                diag.log(f"Release after unconfirmed acquisition on {pci}: {err}")
            raise
        try:
            if (
                tuple(reply.get("references_q2", ())) != original
                or reply.get("pci_bus_id") != pci
            ):
                raise RuntimeError(
                    "The reference baseline changed while acquiring the lease."
                )
            verify()
            if not check_amd_opencl(pci, 0, log=diag.log) or not check_amd_q2rtx(
                pci, 1, log=diag.log
            ):
                raise RuntimeError(
                    "Workload preflight failed at the original settings."
                )
            with diag.monitor(pci):
                result = run_reference_scan(
                    original,
                    set_steps=set_steps,
                    measure=measure,
                    log=diag.log,
                    journal_path=journal,
                )
        finally:
            diag.log(f"Releasing reference lease on {pci}; restoring original table")
            reply = amd_release_offset(pci)
            if (
                tuple(reply.get("references_q2", ())) != original
                or reply.get("pci_bus_id") != pci
            ):
                raise RuntimeError(
                    f"Could not confirm reference table restoration on {pci}: {reply}"
                )
            expected = original
            verify()
    finally:
        signal.signal(signal.SIGTERM, old_handler)
    report = {
        **result,
        "profile": "five-zone",
        "verification": "both",
        "pci_bus_id": pci,
        "restored_references_mv": references,
        "kernel": platform.release(),
    }
    diag.log("Final result " + json.dumps(report))
    print(json.dumps(report, indent=2), flush=True)
    return 0
