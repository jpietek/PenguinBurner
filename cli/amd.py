"""Experimental Radeon status, scan preview and foreground Auto-UV commands."""

from __future__ import annotations

import argparse
import json
import platform
import signal
from contextlib import nullcontext
from dataclasses import asdict

from auto_uv import amd_sweep
from cli.amd_references import (
    calibrate_references,
    references_available,
    run_reference_command,
)
from common.penguin_burner_paths import default_user_config_dir
from runtime.daemon_client import (
    DaemonCompatibilityError,
    amd_release_offset,
    amd_set_offset,
    amd_status,
    daemon_status,
    require_daemon_capabilities,
)
from runtime.support.amd_scan_diagnostics import (
    amd_scan_diagnostics,
    environment_lines,
    radeon_region_meter,
)
from runtime.support.amd_scan_report import write_scan_report
from stability.amd_opencl import check_amd_opencl
from stability.amd_preflight import radeon_workload_checks
from stability.q2rtx.radeon import (
    benchmark_amd_q2rtx,
    check_amd_q2rtx,
    radeon_vulkan_driver,
)


def add_amd_arguments(parser):
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--amd-status",
        action="store_true",
        help="List Radeon cards and driver controls as JSON.",
    )
    for flag, help_text in [
        (
            "--amd-plan",
            "Preview the offset sequence and final checks without changing any settings.",
        ),
        (
            "--amd-auto-uv",
            (
                "Test one Radeon with OpenCL and Q2RTX and restore its starting settings. "
                "RX 6600 XT global scans also save an offline HTML report beside the diagnostic log."
            ),
        ),
    ]:
        actions.add_argument(
            flag,
            nargs="?",
            const="",
            metavar="PCI-ADDRESS",
            help=f"{help_text} PCI address is optional for a single Radeon.",
        )
    parser.add_argument(
        "--amd-step-mv",
        choices=amd_sweep.STEP_OPTIONS_MV,
        type=int,
        help="Voltage step in mV (5 on RX 6600 XT and range-less desktop Navi 23, otherwise 10).",
    )
    parser.add_argument(
        "--amd-floor-mv",
        type=int,
        metavar="NEGATIVE-MV",
        help="Lowest offset to try, within the card's experimental scan limits.",
    )
    parser.add_argument(
        "--amd-core-boost-mhz",
        type=int,
        metavar="MHZ",
        help="Additional MHz above the starting core setting: a Navi 23 ceiling or a supported RDNA4 signed offset.",
    )
    parser.add_argument(
        "--amd-profile",
        choices=("efficiency", "performance", "five-zone", "six-zone"),
        help="Efficiency tests each global step on RX 6600 XT, then calibrates its five references. Performance also scans higher clocks. Five-zone tests the references alone. Six-zone tests signed boundaries on supported Navi31/Navi48 drivers.",
    )
    memory = parser.add_mutually_exclusive_group()
    memory.add_argument(
        "--amd-vram-boost-mhz",
        type=int,
        metavar="MHZ",
        help="Performance VRAM sweep upper bound in driver MCLK MHz.",
    )
    memory.add_argument(
        "--amd-vram-max",
        action="store_true",
        help="Sweep VRAM up to the board's reported limit after testing the core.",
    )
    parser.add_argument(
        "--amd-verify",
        choices=("both",),
        help="Final verification requires both OpenCL and Q2RTX.",
    )
    parser.add_argument(
        "--amd-reset-history",
        action="store_true",
        help="Before an --amd-auto-uv scan, forget this card's earlier failed or interrupted settings "
        "(use after a crash unrelated to the GPU).",
    )
    parser.add_argument(
        "--amd-skip-calibration",
        action="store_true",
        help="On a supported RX 6600 XT, skip the five-point calibration that follows the global scan.",
    )


def _selected_card(status, pci_bus_id):
    cards = status["cards"]
    if not pci_bus_id:
        if len(cards) == 1:
            return cards[0]
        # An integrated Radeon next to the tuned card exposes no offset control.
        tunable = [card for card in cards if card.get("can_set_offset")]
        if len(tunable) == 1:
            return tunable[0]
        raise RuntimeError(
            "Specify a full PCI address from --amd-status."
            if cards
            else "No Radeon cards found."
        )
    for card in cards:
        if card["pci_bus_id"] == pci_bus_id:
            return card
    raise RuntimeError(
        f"Card {pci_bus_id!r} not present. Check pburn-cli --amd-status."
    )


def _log_environment(diag, pci):
    """Make one shared scan log enough to debug a tester's run without follow-up questions."""
    for line in environment_lines(pci):
        diag.log(line)
    try:
        daemon = daemon_status()
        diag.log(
            f"Daemon: version {daemon.get('version')}, build {daemon.get('build')}, "
            f"capabilities {', '.join(daemon.get('capabilities') or ())}"
        )
    except (OSError, RuntimeError, ValueError) as exc:
        diag.log(f"Daemon status unavailable: {exc}")
    diag.log(f"Vulkan {pci}: {radeon_vulkan_driver(pci)}")


def _reset_history(pci, diag):
    """Forget every stored limit for this slot: global, five-point and six-point records."""
    directory = default_user_config_dir() / "amd-scans"
    removed = 0
    for path in directory.glob(f"{pci.lower()}-*.json"):
        path.unlink(missing_ok=True)
        removed += 1
    diag.log(f"Forgot {removed} earlier scan record(s) for {pci}")


def _workload_checks(pci, diag):
    """Report every missing workload prerequisite at once, before any GPU write."""
    checks = radeon_workload_checks(pci)
    for passed, line in checks:
        message = f"{'Ready' if passed else 'Problem'}: {line}"
        if diag is None:
            print(message, flush=True)
        else:
            diag.log(message)
    problems = [line for passed, line in checks if not passed]
    if problems and diag is not None:
        raise RuntimeError(
            "Fix these before scanning (no GPU setting was changed):\n" + "\n".join(problems)
        )


def _measure_voltage(pci, seconds, *, log):
    with radeon_region_meter(pci, None, log=log) as meter:
        summary = benchmark_amd_q2rtx(pci, seconds, log=log, progress=meter.progress)
    try:
        return meter.result(summary.fps_avg, summary.measured_s)
    except RuntimeError as exc:
        # Rendering completed. Keep its FPS and explain missing rail/power evidence.
        log(f"Q2RTX power/voltage comparison unavailable: {exc}")
        return {"avg_fps": summary.fps_avg, "measured_s": summary.measured_s}


def _calibration_stage(pci, card, diag, offset_mv):
    """Stage 2 of a chained RX 6600 XT run: five-point calibration on the global result.

    Returns the stage report and whether the user interrupted it.
    """
    try:
        capabilities = daemon_status().get("capabilities") or ()
        if "amd-reference-offset-v1" not in capabilities:
            reason = (
                "The running daemon predates five-point calibration on the global offset. "
                "Reinstall the service: pburn-cli --install-systemd-service"
            )
            diag.log(f"Skipping five-point calibration: {reason}")
            return {"skipped": reason}, False
        status = amd_status()
        current = _selected_card(status, pci)
        lact = bool(status.get("lact_active"))
        if current.get("board_id") != card["board_id"]:
            raise RuntimeError(f"The Radeon board at {pci} changed during the scan.")
        if not references_available(current, lact_active=lact):
            reason = current.get("reference_reason") or "Five-point calibration is unavailable."
            diag.log(f"Skipping five-point calibration: {reason}")
            return {"skipped": reason}, False
        diag.log(
            f"Stage 2: five-point calibration at the verified global offset {offset_mv:+d} mV. "
            "Ctrl+C keeps the stage 1 result; --amd-skip-calibration skips this stage next time."
        )
        stage = calibrate_references(
            current, diag, lact_active=lact, global_offset_mv=offset_mv
        )
        return stage, False
    except KeyboardInterrupt:
        # The reference lease has been released; report stage 1 before exiting.
        diag.log("Five-point calibration cancelled; the verified global result stands.")
        return {"error": "Five-point calibration was cancelled."}, True
    except (RuntimeError, OSError, ValueError) as exc:
        # The daemon restores the table and offset; the verified global result stands.
        diag.log(f"Five-point calibration stopped: {exc}")
        return {"error": str(exc)}, False


def dispatch_amd(argv):
    parser = argparse.ArgumentParser(prog="pburn-cli", allow_abbrev=False)
    add_amd_arguments(parser)
    args = parser.parse_args(argv)
    if args.amd_plan is None and args.amd_auto_uv is None:
        if (
            not args.amd_status
            or args.amd_vram_max
            or args.amd_skip_calibration
            or args.amd_reset_history
            or any(
                v is not None
                for v in (
                    args.amd_step_mv,
                    args.amd_floor_mv,
                    args.amd_core_boost_mhz,
                    args.amd_verify,
                    args.amd_profile,
                    args.amd_vram_boost_mhz,
                )
            )
        ):
            parser.error("scan options require --amd-plan or --amd-auto-uv")
        status = amd_status()
        cards = [
            {k: v for k, v in card.items() if k != "board_id"}
            for card in status["cards"]
        ]
        print(json.dumps({**status, "cards": cards}, indent=2), flush=True)
        return 0

    with (
        nullcontext(None) if args.amd_plan is not None else amd_scan_diagnostics()
    ) as diag:
        return _run(args, diag)


def _run(args, diag):
    address = args.amd_plan if args.amd_plan is not None else args.amd_auto_uv
    if diag:
        diag.log(
            f"Linux {platform.release()}; selecting Radeon {address or '(automatic)'}"
        )
    if args.amd_reset_history and diag is None:
        raise ValueError("--amd-reset-history applies to --amd-auto-uv.")
    status = amd_status()
    card = _selected_card(status, address.lower())
    pci = card["pci_bus_id"]
    if diag is None:
        # A pasted plan should carry the same system facts as a scan log.
        for line in environment_lines(pci):
            print(line, flush=True)
    if diag:
        public = {key: value for key, value in card.items() if key != "board_id"}
        diag.log(
            f"Detected {len(status['cards'])} Radeon device(s); LACT active={status.get('lact_active')}; selected {json.dumps(public)}"
        )
        _log_environment(diag, pci)
        try:
            require_daemon_capabilities("amd-offset-scan-v1")
        except DaemonCompatibilityError as exc:
            raise RuntimeError(
                f"{exc}. Reinstall the service from this build: pburn-cli --install-systemd-service"
            ) from exc
        if args.amd_reset_history:
            _reset_history(pci, diag)
    _workload_checks(pci, diag)
    if args.amd_profile in ("five-zone", "six-zone"):
        if any(value is not None for value in (args.amd_step_mv, args.amd_floor_mv, args.amd_vram_boost_mhz)) or args.amd_vram_max:
            raise ValueError("Calibration uses its own voltage trials. Remove global offset and VRAM options.")
        if args.amd_skip_calibration:
            raise ValueError("--amd-skip-calibration applies to the Efficiency and Performance scans.")
        return run_reference_command(card, diag, lact_active=status.get("lact_active", False), profile=args.amd_profile, boost_mhz=args.amd_core_boost_mhz)
    profile = args.amd_profile or (
        "performance"
        if args.amd_core_boost_mhz or args.amd_vram_boost_mhz or args.amd_vram_max
        else "efficiency"
    )
    performance = profile == "performance"
    step = args.amd_step_mv or amd_sweep.default_step_mv(card)
    clock_key = amd_sweep.core_clock_key(card)
    signed_core = clock_key == "sclk_offset_mhz"
    baseline_clock = card.get(clock_key)
    baseline_memory = card.get("mclk_max_mhz")

    core_room = amd_sweep.clock_headroom(card, "sclk")
    memory_room = amd_sweep.clock_headroom(card, "mclk")
    boost = args.amd_core_boost_mhz
    if boost is None:
        boost = core_room if performance else 0
    memory_boost = memory_room if args.amd_vram_max else (args.amd_vram_boost_mhz or 0)
    if signed_core and (args.amd_vram_boost_mhz is not None or args.amd_vram_max):
        raise ValueError("VRAM tuning is unavailable for the signed RDNA4 core control.")
    if args.amd_profile == "efficiency" and (
        args.amd_core_boost_mhz is not None or args.amd_vram_boost_mhz is not None or args.amd_vram_max
    ):
        raise ValueError("Choose Performance to raise core or VRAM clocks.")
    if performance and (boost <= 0 or boost > core_room):
        raise ValueError(
            f"Performance requires positive core headroom; available increase is 0 to +{core_room} MHz."
        )
    if (
        memory_boost < 0
        or memory_boost > memory_room
        or (args.amd_vram_max and not memory_room)
    ):
        raise ValueError(f"Available VRAM increase is 0 to +{memory_room} driver MHz.")
    target = amd_sweep.clock_target_mhz(card, boost)
    memory_target = baseline_memory + memory_boost if memory_boost else None
    offsets = amd_sweep.preview_offsets(card, step, args.amd_floor_mv, mode=profile)
    original = card["offset_mv"]
    limits = (card["min_offset_mv"], card["max_offset_mv"])
    if original is None or not limits[0] <= original <= limits[1]:
        raise RuntimeError("The driver did not report a restorable starting offset.")
    cores = amd_sweep.clock_rungs(baseline_clock, target) if target is not None else ()
    memories = (
        amd_sweep.clock_rungs(baseline_memory, memory_target)
        if memory_target is not None
        else ()
    )
    full_ladder = amd_sweep.uses_full_voltage_ladder(card)
    plan = [
        f"{profile.title()} · {card.get('name') or 'Radeon'} ({pci}), starting offset {original:+d} mV.",
        amd_sweep.describe_offsets(
            offsets, clock_rung_count=len(cores), memory_rung_count=len(memories), signed_core=signed_core,
            full_voltage_ladder=full_ladder,
        ),
        f"Voltage bounds omitted by the driver; the daemon test cutoff is {limits[0]} mV."
        if card.get("offset_range_source") == "navi23-experimental"
        else "Scan limited by driver and software bounds.",
        (f"Signed core offset {baseline_clock:+d} → {target:+d} MHz (+{boost} MHz)." if signed_core
         else f"Core ceiling {baseline_clock} → {target} MHz (+{boost} MHz).")
        if target is not None
        else ("Signed core offset unchanged." if signed_core else "Core ceiling unchanged."),
        f"Driver core headroom +{core_room} MHz; VRAM headroom +{memory_room} driver MHz.",
        f"VRAM ceiling {baseline_memory} → {memory_target} MHz."
        if memories
        else "VRAM ceiling unchanged.",
        "Final verification requires OpenCL and Q2RTX on the selected Radeon.",
    ]
    # On a supported RX 6600 XT the global result is fine-tuned per voltage region.
    calibrate = not args.amd_skip_calibration and references_available(
        card, lact_active=bool(status.get("lact_active"))
    )
    stage2_reason = None
    if full_ladder:
        plan.append("An offline HTML report will accompany the scan log.")
    if calibrate:
        plan.append(
            "Stage 2: hold the verified global offset and test the five firmware references individually "
            "where the workload has coverage. Broad coverage can take over an hour."
        )
    elif args.amd_skip_calibration and (full_ladder or card.get("calibration_references_mv")):
        stage2_reason = "Disabled by the scan option --amd-skip-calibration."
    elif full_ladder or card.get("calibration_references_mv"):
        stage2_reason = (
            "LACT is managing GPU tuning."
            if status.get("lact_active")
            else card.get("reference_reason") or "Five-point calibration is unavailable."
        )
    if stage2_reason:
        plan.append(f"Stage 2 (five-point calibration) will be skipped: {stage2_reason}")
    if diag is None:
        print("\n".join(plan), flush=True)
        if calibrate:
            calibrate_references(card, None, lact_active=False)
        return 0
    for line in plan:
        diag.log(line)
    expected = {"offset_mv": original}
    if performance:
        expected[clock_key] = baseline_clock
    if memory_target is not None:
        expected["mclk_max_mhz"] = baseline_memory
    starting = expected.copy()

    def live_card():
        current = _selected_card(amd_status(), pci)
        if current.get("board_id") != card["board_id"]:
            raise RuntimeError(f"The Radeon board at {pci} changed during the scan.")
        return current

    def read_offset():
        current = live_card()
        values = {k: current.get(k) for k in expected}
        diag.log(f"Daemon readback {values}")
        for key in (clock_key, "mclk_max_mhz"):
            if key in expected and values[key] != expected[key]:
                raise RuntimeError(
                    f"{key} on {pci} changed during the scan; expected {expected[key]}, read {values[key]}."
                )
        return current["offset_mv"]

    write_failed = False
    released = False
    restored = {}

    def release():
        nonlocal released, restored
        diag.log(f"Releasing the daemon lease; expected restoration {starting}")
        reply = amd_release_offset(pci)
        released = True
        restored = {k: reply.get(k) for k in starting}
        diag.log(f"Daemon release readback {restored}")
        if starting != restored:
            raise RuntimeError(
                f"Could not confirm restoration of the original Radeon settings on {pci}."
            )
        expected.update(starting)

    def set_settings(offset, core, memory):
        nonlocal write_failed
        settings = {"offset_mv": offset}
        kwargs = {"expected_offset_mv": expected["offset_mv"]}
        for key, value in ((clock_key, core), ("mclk_max_mhz", memory)):
            if key in expected:
                kwargs["target_" + key] = settings[key] = value
                kwargs["expected_" + key] = expected[key]
        diag.log(f"Daemon request {settings}; expected current {expected}")
        # Until the reply has been checked, a failed or interrupted write may
        # have staged only part of the tuple. The daemon owns that rollback.
        write_failed = True
        reply = amd_set_offset(pci, offset, **kwargs)
        actual = {k: reply.get(k) for k in settings}
        diag.log(f"Daemon applied {actual}")
        if settings != actual:
            raise RuntimeError(
                f"Radeon readback differs from requested settings on {pci}."
            )
        expected.update(settings)
        write_failed = False

    def restore(offset):
        if write_failed:
            release()
            return
        current = live_card()
        if all(current.get(k) == v for k, v in starting.items()):
            expected.update(starting)
            diag.log(f"Starting settings already restored {starting}")
        else:
            set_settings(offset, baseline_clock, baseline_memory)

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    with diag.monitor(pci):
        old_handler = signal.signal(signal.SIGTERM, interrupt)
        try:
            try:
                set_settings(original, baseline_clock, baseline_memory)
            except BaseException:
                # The daemon may have acquired a lease before its reply was lost.
                try:
                    release()
                except (OSError, RuntimeError) as exc:
                    diag.log(f"Lease cleanup after unconfirmed acquisition on {pci}: {exc}")
                raise
            try:
                result = amd_sweep.run_amd_scan(
                    pci,
                    board_id=card["board_id"],
                    voltage_range_mv=limits,
                    mode=profile,
                    step_mv=step,
                    floor_mv=args.amd_floor_mv,
                    clock_ceiling_mhz=None if signed_core else target,
                    signed_core=signed_core,
                    clock_offset_target_mhz=target if signed_core else None,
                    measure_voltage=(lambda bdf, seconds: _measure_voltage(bdf, seconds, log=diag.log)) if full_ladder else None,
                    measure_core_fps=(lambda bdf, seconds: benchmark_amd_q2rtx(bdf, seconds, log=diag.log).fps_avg)
                    if signed_core and performance else None,
                    memory_ceiling_mhz=memory_target,
                    read_offset=read_offset,
                    read_clock=lambda: live_card().get(clock_key),
                    read_memory=lambda: live_card().get("mclk_max_mhz"),
                    write_offset=lambda mv: set_settings(
                        mv, baseline_clock, baseline_memory
                    ),
                    write_clocked=lambda mv, core: set_settings(
                        mv, core, baseline_memory
                    ),
                    write_memory_clocked=set_settings,
                    restore_offset=restore,
                    log=diag.log,
                    stress=lambda bdf, seconds: check_amd_opencl(
                        bdf, seconds, log=diag.log
                    ),
                    graphics_check=lambda bdf, seconds: check_amd_q2rtx(
                        bdf, seconds, log=diag.log
                    ),
                )
            finally:
                if not released:
                    release()
        finally:
            signal.signal(signal.SIGTERM, old_handler)
    core = (
        result.performance_ceiling_mhz if performance else result.efficiency_ceiling_mhz
    )
    if signed_core:
        core = result.performance_sclk_offset_mhz
        if core is None:
            core = result.efficiency_sclk_offset_mhz
    memory = result.performance_memory_mhz
    report = {
        **asdict(result),
        "profile": profile,
        "card": card.get("name"),
        "pci_bus_id": pci,
        "kernel": platform.release(),
        "verification": "both",
        "requested_core_boost_mhz": boost,
        "verified_core_boost_mhz": core - baseline_clock
        if core is not None and baseline_clock is not None
        else None,
        "final_sclk_max_mhz": None if signed_core else core,
        "initial_sclk_offset_mhz": baseline_clock if signed_core else None,
        "requested_sclk_offset_mhz": target if signed_core else None,
        "final_sclk_offset_mhz": core if signed_core else None,
        "requested_vram_boost_mhz": memory_boost,
        "verified_vram_boost_mhz": memory - baseline_memory
        if memory is not None
        else None,
        "final_mclk_max_mhz": memory,
        "restored_offset_mv": original,
        "restored_settings": restored,
        "step_mv": step,
        "planned_offsets_mv": list(offsets),
        "calibration": {"skipped": stage2_reason} if stage2_reason else None,
    }
    if result.voltage_search_stop:
        diag.log(amd_sweep.voltage_ladder_summary(report))
    interrupted = False
    if calibrate:
        # Keep the verified global result even if stage 2 is stopped or the machine hangs.
        diag.log("Stage 1 result " + json.dumps(report))
        report["calibration"], interrupted = _calibration_stage(
            pci, card, diag, result.verified_offset_mv
        )
    diag.log("Final result " + json.dumps(report))
    if full_ladder and diag.path is not None:
        try:
            path = write_scan_report(diag.path)
        except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
            diag.log(f"HTML report unavailable: {exc}")
        else:
            report["html_report"] = path.name
            diag.log(f"HTML report: {path}")
    print(json.dumps(report, indent=2), flush=True)
    if interrupted:
        raise KeyboardInterrupt
    return 0
