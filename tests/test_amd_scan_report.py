import json

import pytest

from runtime.support.amd_scan_report import render_scan_report, write_scan_report


def _log(calibration=None):
    card = dict(
        calibration_references_mv=[750, 850, 950, 1050, 1200],
        min_offset_mv=-30,
        offset_range_source="navi23-experimental",
    )
    result = dict(
        deepest_passed_mv=-30,
        verified_offset_mv=-10,
        first_unstable_mv=None,
        calibration=calibration,
        kernel="7.3.6",
        restored_offset_mv=0,
        verification="both",
        profile="efficiency",
        card="RX 6600 XT <script>alert(1)</script>",
    )
    sample = "Telemetry PCI: core 2701 MHz, VRAM 96 MHz, VDDGFX 1106 mV, power 95 W, temperature 59 °C, GPU busy "
    lines = [
        f"Detected 1 Radeon device(s); LACT active=False; selected {json.dumps(card)}",
        "Build: PenguinBurner 0.9.0+amd, commit b35c92e78249",
        "Stage 2: hold the verified global offset and test the five firmware references individually",
        "Testing at -10 mV for 60s",
        sample + "88%",
        "Verifying the final offset at -10 mV for 120s",
        sample + "88%",
        "Verifying the final settings with Q2RTX at -10 mV for 120s",
        sample + "1%",
        sample + "99%",
        "Q2RTX PCI test: 5115 rendered frames in 120.06s (42.6 FPS). Log: /home/private/log",
        f"Final result {json.dumps(result)}",
        "Appending 1 daemon journal line(s) to the scan log.",
        "Daemon journal: private board info",
    ]
    return "\n".join(f"2026-12-03T13:03:{i:02}+00:00 {line}" for i, line in enumerate(lines))


def test_old_scan_separates_short_and_full_workloads_and_omits_idle_and_private_data(tmp_path):
    path = tmp_path / "amd-scan-old.log"
    path.write_text(_log())
    html = write_scan_report(path)
    doc = html.read_text()
    assert "b35c92e78249" in doc and "software cutoff" in doc and "added 20 mV" in doc
    assert "42.6 FPS" in doc and "No matched" in doc and "0 / 5" in doc
    assert "OpenCL -10 mV · final" in doc and doc.count("<circle ") == 3 * 3
    assert "private" not in doc and "<script>" not in doc and "&lt;script&gt;" in doc
    with pytest.raises(FileExistsError):
        write_scan_report(path)
    assert html.read_text() == doc


def test_matched_measurements_include_zero_response_but_exclude_unmeasured_bins():
    stage = {
        "reference_dose_response": [
            dict(
                original_reference_input_mv=mv,
                stock_sample_count=5,
                probes=[
                    dict(
                        matched_vddgfx_change_mv=change,
                        reference_input_change_mv=-6.25,
                        sample_count=5,
                        mean_clock_mhz=2400,
                    )
                ]
                if change is not None
                else [],
            )
            for mv, change in zip([750, 850, 950, 1050, 1200], [None, None, 0.0, -6.25, None], strict=True)
        ],
        "region_trials": [
            dict(stage="Single-reference probe", steps_down=v) for v in [(0, 0, 1, 0, 0), (0, 0, 0, 1, 0)]
        ],
        "measured_profiles": {"efficiency": {"stock_fallback": True}},
    }
    doc = render_scan_report(_log(stage))
    assert "2 / 5 with matched readings" in doc and doc.count("1 matched / 1 tried") == 2
    assert "Reference measurements" in doc and "No change to the original references qualified" in doc
    assert "0.0" in doc and "-6.25" in doc
    with pytest.raises(ValueError):
        render_scan_report("incomplete")
