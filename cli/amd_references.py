"""Run temporary Radeon calibration trials under a device-scoped daemon lease."""

from __future__ import annotations

import hashlib
import json
import platform
import signal
from typing import Any

from auto_uv.amd_boundary_scan import run_boundary_scan
from auto_uv.amd_region_scan import (
    calibration_clock_range,
    calibration_plan,
    run_reference_clock_scan,
    run_reference_scan,
)
from common.penguin_burner_paths import default_user_config_dir
from runtime.daemon_client import (
    amd_release_offset,
    amd_set_boundaries,
    amd_set_references,
    amd_status,
)
from runtime.support.amd_scan_diagnostics import AmdScanDiagnostics, radeon_region_meter
from stability.amd_opencl import AmdWorkloadInterrupted, check_amd_opencl
from stability.q2rtx.radeon import benchmark_amd_q2rtx, check_amd_q2rtx

_FULL_CHECK_S = 120
_PROBE_OPENCL_S = 30


def run_reference_command(
    card: dict[str, Any],
    diag: AmdScanDiagnostics | None,
    *,
    lact_active: bool,
    profile: str = "five-zone",
    boost_mhz: int | None = None,
) -> int:
    report = calibrate_references(
        card, diag, lact_active=lact_active, profile=profile, boost_mhz=boost_mhz
    )
    if report is not None:
        print(json.dumps(report, indent=2), flush=True)
    return 0


def references_available(card: dict[str, Any], *, lact_active: bool) -> bool:
    """Whether a five-point calibration stage can run on this card right now."""
    return (
        len(card.get("calibration_references_mv") or ()) == 5
        and bool(card.get("can_test_references"))
        and not lact_active
    )


def calibrate_references(
    card: dict[str, Any],
    diag: AmdScanDiagnostics | None,
    *,
    lact_active: bool,
    profile: str = "five-zone",
    boost_mhz: int | None = None,
    global_offset_mv: int | None = None,
    per_reference: bool = True,
) -> dict[str, Any] | None:
    """Run the calibration trials and return the report; print only the plan without diagnostics.

    ``global_offset_mv`` holds a verified global undervolt under five-point trials, as the
    second stage of a chained Auto UV run. The daemon restores the original offset on release.
    The chained stage passes ``per_reference=False`` to move the references together and fit the
    Auto UV time budget; the standalone five-zone experiment keeps the isolated probes.
    """
    pci = card["pci_bus_id"]
    six = profile == "six-zone"
    if six and global_offset_mv is not None:
        raise ValueError("Six-point tuning sets its own boundary offsets.")
    references: tuple[float, ...] = tuple(card.get("calibration_references_mv") or ())
    boundaries = card.get("voltage_boundaries") or []
    if six:
        if len(boundaries) != 6 or not card.get("can_test_boundaries") or lact_active:
            raise ValueError(
                card.get("boundary_reason")
                or "Six-point tuning requires a supported Radeon and the AMDGPU voltage-boundary interface."
            )
        original = tuple(int(row["offset_mv"]) for row in boundaries)
        initial_request = original
        units = "mV"
        data_field, reply_clock = "offsets_mv", "core_mhz"
    else:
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
        initial_request = (0,) * 5
        units = "quarter-mV"
        data_field, reply_clock = "references_q2", "sclk_max_mhz"
    start_core = clock_target = None
    if boost_mhz is not None:
        bounds = calibration_clock_range(card, profile)
        if bounds is None or not 0 < boost_mhz <= bounds[1] - bounds[0]:
            raise ValueError(
                "Core boost must be positive and within the writable calibration clock range."
            )
        start_core = bounds[0]
        clock_target = start_core + boost_mhz
    plan = (
        f"{card.get('name') or 'Radeon'} {pci} · Starting "
        f"{'signed boundary offsets' if six else 'calibration references'} {list(original if six else references)} mV.\n"
        f"{calibration_plan(profile, card, clock_target, per_reference=per_reference)}"
    )
    if global_offset_mv is not None:
        plan += f"\nHold the verified global offset {global_offset_mv:+d} mV under every trial; release restores the original."
    if diag is None:
        print(plan, flush=True)
        return None
    diag.log(plan)
    board = card["board_id"]
    core_key = card.get("boundary_core_key") if six else "sclk_max_mhz"
    controls = {
        key: card.get(key)
        for key in (
            "sclk_min_mhz",
            "sclk_max_mhz",
            "sclk_offset_mhz",
            "mclk_max_mhz",
            "vbios_version",
        )
    }
    if not six:
        controls["offset_mv"] = card.get("offset_mv")
    if start_core is not None and (not core_key or controls.get(core_key) != start_core):
        raise RuntimeError(f"Could not confirm the starting calibration clock on {pci}.")
    identity = hashlib.sha256(
        json.dumps([board, original, card.get("vbios_version")]).encode()
    ).hexdigest()
    journal = (
        default_user_config_dir()
        / "amd-scans"
        / f"{pci}-{identity}-{'boundaries' if six else 'references'}.json"
    )
    diag.log(
        f"Kernel {platform.release()}; original settings {controls}; confirmed clock upper bound {clock_target}"
    )
    expected = original

    def verify():
        status = amd_status()
        live = next((c for c in status["cards"] if c.get("pci_bus_id") == pci), {})
        if six:
            vector = tuple(
                row["offset_mv"] for row in live.get("voltage_boundaries") or ()
            )
        else:
            vector = tuple(
                mv * 4 for mv in (live.get("calibration_references_mv") or ())
            )
        if live.get("board_id") != board or vector != expected:
            raise RuntimeError(
                f"Voltage readback changed at {pci}. Expected {expected} {units}, received {vector}."
            )
        if any(live.get(key) != value for key, value in controls.items()):
            raise RuntimeError(f"GPU controls changed during calibration on {pci}.")
        if status.get("lact_active"):
            raise RuntimeError("LACT took control during calibration.")
        diag.log(f"Readback {pci} {vector} {units}; core {live.get(core_key)} MHz")

    # Acquire at the starting offset, then hold the global result for every trial.
    offset_target = controls.get("offset_mv")

    def set_pair(values, core=None):
        nonlocal expected
        if start_core is not None and core is None:
            core = start_core
        current = controls.get(core_key) if core_key else None
        target = (
            values
            if six
            else tuple(v - 25 * n for v, n in zip(original, values, strict=True))
        )
        diag.log(
            f"Daemon request {pci}: {expected} → {target} {units}; core {current} → {core} MHz"
        )
        if six:
            reply = amd_set_boundaries(
                pci,
                expected,
                values,
                expected_core_mhz=current if core is not None else None,
                target_core_mhz=core,
            )
        else:
            held = {}
            if global_offset_mv is not None:
                held = {
                    "expected_offset_mv": controls["offset_mv"],
                    "target_offset_mv": offset_target,
                }
            clock = {}
            if core is not None:
                clock = {"expected_sclk_max_mhz": current, "target_sclk_max_mhz": core}
            reply = amd_set_references(pci, expected, values, **clock, **held)
        if reply.get("pci_bus_id") != pci or tuple(reply.get(data_field, ())) != target:
            raise RuntimeError(f"Unexpected calibration response on {pci}: {reply}")
        if global_offset_mv is not None:
            if reply.get("offset_mv") != offset_target:
                raise RuntimeError(f"Unexpected held voltage offset on {pci}: {reply}")
            controls["offset_mv"] = offset_target
        if core is not None:
            if reply.get(reply_clock) != core or not core_key:
                raise RuntimeError(f"Unexpected core clock response on {pci}: {reply}")
            controls[core_key] = core
        expected = target
        verify()

    def measure(seconds, opencl=True):
        verify()
        if opencl:
            # Probes are screens; the 120 s confirmations keep full-length OpenCL.
            opencl_seconds = seconds if seconds >= _FULL_CHECK_S else min(seconds, _PROBE_OPENCL_S)
            diag.log(f"OpenCL {pci} starting {opencl_seconds}s at {expected} {units}")
            if not check_amd_opencl(pci, opencl_seconds, log=diag.log):
                verify()
                diag.log("OpenCL reported a compute mismatch.")
                return {"opencl_passed": False}
            verify()
        diag.log(f"Q2RTX {pci} starting {seconds}s at {expected} {units}")
        with radeon_region_meter(pci, None if six else references, log=diag.log) as meter:
            try:
                summary = benchmark_amd_q2rtx(pci, seconds, log=diag.log, progress=meter.progress)
            except AmdWorkloadInterrupted as err:
                # The renderer reported device loss after UUID pinning and measured frames.
                diag.log(str(err))
                verify()
                return {"opencl_passed": opencl or None, "q2rtx_passed": False, "reason": str(err)}
        verify()
        return {
            **meter.result(summary.fps_avg, summary.measured_s),
            "q2rtx_fps_min": summary.fps_min,
            "q2rtx_fps_max": summary.fps_max,
            # None marks a measurement-only stock baseline without OpenCL.
            "opencl_passed": opencl or None,
            "q2rtx_passed": True,
        }

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    old_handler = signal.signal(signal.SIGTERM, interrupt)
    try:
        try:
            set_pair(initial_request, start_core)
            if global_offset_mv is not None:
                offset_target = global_offset_mv
                diag.log(f"Holding global offset {global_offset_mv:+d} mV on {pci}")
                set_pair(initial_request, start_core)
        except (RuntimeError, OSError, ValueError, KeyboardInterrupt):
            # The daemon may have acquired a lease before the reply was interrupted.
            try:
                restored = amd_release_offset(pci)
                diag.log(f"Release after unconfirmed acquisition on {pci}: {restored}")
            except (RuntimeError, OSError, ValueError) as err:
                diag.log(f"Release after unconfirmed acquisition on {pci}: {err}")
            raise
        try:
            if not check_amd_opencl(pci, 0, log=diag.log) or not check_amd_q2rtx(
                pci, 1, log=diag.log
            ):
                raise RuntimeError(
                    "Workload preflight failed at the original settings."
                )
            with diag.monitor(pci):
                if six:
                    limits = tuple((v["min_mv"], v["max_mv"]) for v in boundaries)
                    result = run_boundary_scan(
                        original,
                        limits,
                        set_pair=set_pair,
                        measure=measure,
                        log=diag.log,
                        journal_path=journal,
                        start_core_mhz=start_core,
                        target_core_mhz=clock_target,
                    )
                else:
                    result = run_reference_scan(
                        original,
                        set_steps=set_pair,
                        measure=measure,
                        log=diag.log,
                        journal_path=journal,
                        per_reference=per_reference,
                    )
                    if clock_target is not None and start_core is not None:
                        perf = run_reference_clock_scan(
                            original,
                            result["measured_profiles"]["efficiency"],
                            start_core_mhz=start_core,
                            target_core_mhz=clock_target,
                            set_pair=set_pair,
                            measure=measure,
                            log=diag.log,
                            journal_path=journal.with_suffix(".clock.json"),
                        )
                        result["clock_trials"] = perf.pop("clock_trials")
                        result["fixed_curve_clock"] = {
                            key: perf[key]
                            for key in ("sclk_max_mhz", "avg_fps", "clock_fallback", "baseline_drift")
                        }
                        voltage_only = result["measured_profiles"]["performance"]
                        if not perf["clock_fallback"] and perf["avg_fps"] > voltage_only["avg_fps"]:
                            result["measured_profiles"]["performance"] = perf
                        else:
                            diag.log(
                                f"Keeping the voltage-only Performance curve at {voltage_only['avg_fps']:.2f} FPS. "
                                f"Fixed Efficiency curve measured {perf['avg_fps']:.2f} FPS at {perf['sclk_max_mhz']} MHz."
                            )
        finally:
            diag.log(
                f"Releasing {'boundary' if six else 'reference'} lease on {pci}; restoring original settings"
            )
            reply = amd_release_offset(pci)
            if (
                tuple(reply.get(data_field, ())) != original
                or reply.get("pci_bus_id") != pci
            ):
                raise RuntimeError(
                    f"Could not confirm calibration restoration on {pci}: {reply}"
                )
            if start_core is not None:
                if reply.get(reply_clock) != start_core or not core_key:
                    raise RuntimeError(
                        f"Could not confirm original core clock on {pci}: {reply}"
                    )
                controls[core_key] = start_core
            if global_offset_mv is not None:
                if reply.get("offset_mv") != card.get("offset_mv"):
                    raise RuntimeError(
                        f"Could not confirm the original voltage offset on {pci}: {reply}"
                    )
                controls["offset_mv"] = offset_target = card.get("offset_mv")
            expected = original
            verify()
    finally:
        signal.signal(signal.SIGTERM, old_handler)
    report = {
        **result,
        "profile": profile,
        "verification": "both",
        "pci_bus_id": pci,
        ("restored_offsets_mv" if six else "restored_references_mv"): original
        if six
        else references,
        "restored_curve_core_mhz": start_core,
        "curve_core_key": core_key if start_core is not None else None,
        "held_global_offset_mv": global_offset_mv,
        "reference_probes": "per reference" if per_reference else "joint",
        "kernel": platform.release(),
    }
    diag.log("Final result " + json.dumps(report))
    return report
