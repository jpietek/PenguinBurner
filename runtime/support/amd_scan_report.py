"""Offline RX 6600 XT report from a timestamped amd-scan log, including older scans."""

from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime
from html import escape
from pathlib import Path
from statistics import fmean

from auto_uv.amd_performance import PERFORMANCE_GOAL

_STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f2f5f7;color:#152637;font:16px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main{width:min(1040px,94%);margin:32px auto}
header,section{padding:24px 32px;border-radius:16px;margin-bottom:16px;background:white;border:1px solid #dfe6eb}
header{background:#102638;color:#fff;border:0}
nav,.hero,.row{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
nav{padding-bottom:18px;border-bottom:1px solid #385366;color:#b9d1df}
nav b{color:#7de3ca;letter-spacing:1.6px;text-transform:uppercase;font-size:13px}
h1,h2,p{margin:0}
h1{font-size:clamp(24px,4vw,36px);letter-spacing:-.04em}
.hero{padding:20px 0}
.hero strong{font-size:40px;color:#7de3ca;line-height:1.2}
.hero div:last-child{display:grid;text-align:right}
header p,.hero small{color:#c1d5e0}
header aside{background:#19384e;border-radius:8px;padding:12px 16px}
h2{font-size:21px;letter-spacing:-.02em}
em{display:inline-block;font:600 13px system-ui;color:#006852;background:#e1f6ef;border-radius:6px;padding:5px 10px}
p,footer{color:#455c6e;font-size:14px}
section>p{margin-top:10px}
.wrap{overflow:auto}
table{width:100%;border-collapse:collapse;white-space:nowrap;font-size:14px;margin:12px 0}
td,th{padding:9px 10px;border-bottom:1px solid #e4ebee;text-align:right}
th{font-size:12px;color:#4e6476;background:#f1f5f7}
td:first-child,th:first-child{text-align:left}
tbody tr:hover{background:#edf8f7}
.bins{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:14px 0}
.bins div{padding:12px;background:#f1f5f7;border-radius:8px;display:grid;gap:4px}
.bins .seen{background:#dbf6ed}
small{font-size:13px;color:#476174}
.tabs{margin:14px 0 0}
.tabs input{position:absolute;opacity:0}
.tabs label{display:inline-block;font-size:14px;padding:6px 12px;border-radius:7px;cursor:pointer;margin-right:4px}
.tabs input:checked+label{background:#116c64;color:#fff}
.tabs input:focus-visible+label{outline:2px solid #153f8a}
svg{display:none;width:100%;min-width:540px}
#v:checked~.wrap .v,#c:checked~.wrap .c,#w:checked~.wrap .w{display:block}
text{font-size:14px;fill:#415e72}
circle:hover{stroke:#13293c;stroke-width:3}
summary{cursor:pointer;color:#116c64;font-weight:600;margin-top:12px}
footer{text-align:center;overflow-wrap:anywhere}
@media(max-width:680px){
header,section{padding:18px}
main{margin:12px auto}
.hero div:last-child{text-align:left}
.bins{grid-template-columns:repeat(2,1fr)}
}
@media print{body{background:white}main{margin:0;width:100%}section{break-inside:avoid}*{print-color-adjust:exact}}
"""


def _number(value, digits=1):
    if isinstance(value, (int, float)) and math.isfinite(value):
        return f"{value:.{digits}f}"
    return "—"


def _table(headers, rows):
    head = "".join(f"<th>{escape(title)}</th>" for title in headers)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>" for row in rows)
    return f'<div class="wrap"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _trace(samples, index, key):
    """Show periodic busy readings, leaving gaps between distinct workloads."""
    values = [s[index] for s in samples]
    low, high = min(values), max(values)
    span = max(4, high - low)
    parts = [f'<svg class="{key}" viewBox="0 0 932 204" role="img" aria-label="Busy readings over time">']
    for i in range(5):
        y = 22 + i * 36
        parts.append(
            f'<path d="M66 {y}H912" stroke="#dfe6eb"/><text x="54" y="{y + 5}" text-anchor="end">{high - i * span / 4:.0f}</text>'
        )
    duration = max(1, samples[-1][0])
    for i in range(6):
        seconds = round(duration * i / 5)
        parts.append(
            f'<text x="{66 + 167 * i}" y="193" text-anchor="middle">{seconds // 60}:{seconds % 60:02}</text>'
        )
    previous = None
    for sample in samples:
        t, phase = sample[:2]
        x, y = 66 + t * 846 / duration, 22 + (high - sample[index]) * 144 / span
        color = "#de6936" if phase.startswith("Q2RTX") else "#008778"
        if previous and previous[1] == phase and t - previous[0] < 8:
            parts.append(
                f'<path d="M{previous[2]:.1f} {previous[3]:.1f}L{x:.1f} {y:.1f}" stroke="{color}" stroke-width="2"/>'
            )
        title = (
            f"{int(t) // 60}:{int(t) % 60:02} · {phase} · {sample[2]:g} mV · {sample[3]:g} MHz · {sample[4]:g} W"
        )
        parts.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="{color}"><title>{escape(title)}</title></circle>'
        )
        previous = t, phase, x, y
    return "".join(parts) + "</svg>"


def _timeline(lines, start):
    samples = []
    phase = ""
    for stamp, message in lines:
        if message.startswith(("Stage 1 result ", "Final result ")):
            break
        if message.startswith(("Testing at ", "Verifying the final offset at ")):
            phase = "OpenCL " + message.split(" at ")[1].split(" for ")[0]
            if message.startswith("Verifying"):
                phase += " · final"
        elif message.startswith("Verifying the final settings with Q2RTX at "):
            phase = "Q2RTX " + message.split(" at ")[1].split(" for ")[0] + " · final"
        elif message.startswith("Measuring 0 mV"):
            phase = "Q2RTX 0 mV"
        elif message.startswith(("Verifying Performance", "Testing Performance")):
            phase = message.split("Performance ")[1].split(",")[0].capitalize()
            if message.startswith("Verifying"):
                phase += " · final"
        elif message.startswith(("Q2RTX PCI ", "Releasing the daemon lease")):
            phase = ""
        elif "CPU-verified dispatches" in message and phase:
            phase = "Q2RTX " + phase.removeprefix("OpenCL ")
        elif phase and message.startswith("Telemetry "):
            match = re.search(
                r"core ([\d.]+) MHz, .*?VDDGFX (\d+) mV, power ([\d.]+) W, .*?GPU busy (\d+)%", message
            )
            if match and int(match[4]) >= 85:
                elapsed = (datetime.fromisoformat(stamp) - start).total_seconds()
                samples.append((elapsed, phase, float(match[2]), float(match[1]), float(match[3])))
    if not samples:
        return ""
    tabs = "".join(
        f'<input type="radio" name="metric" id="{key}" {"checked" if key == "v" else ""}><label for="{key}">{text}</label>'
        for key, text in (("v", "Voltage · mV"), ("c", "Core · MHz"), ("w", "Power · W"))
    )
    plots = "".join(_trace(samples, i, key) for i, key in enumerate("vcw", 2))
    rows = []
    for label in dict.fromkeys(s[1] for s in samples):
        group = [s for s in samples if s[1] == label]
        rows.append([label, len(group), *(_number(fmean(s[i] for s in group)) for i in range(2, 5))])
    table = _table(["Phase", "Samples", "Mean mV", "Mean MHz", "Mean W"], rows)
    return f"""<section><div class="row"><h2>Under load</h2><small>Elapsed time · min / sec</small></div>
    <div class="tabs">{tabs}<div class="wrap">{plots}</div></div>
    <p><b style="color:#007467">● Compute or clock trial</b>　<b style="color:#b24a1f">● Q2RTX</b>　
    Five-second samples at ≥85% GPU load. Hover over a point for details.</p>
    {table if len(rows) <= 6 else f"<details><summary>Show {len(rows)} phase averages</summary>{table}</details>"}
    <p>These periodic readings describe the global scan. The benchmark uses its own render interval for comparisons.</p></section>"""


def _comparison(result, lines):
    stock = result.get("stock_q2rtx") or {}
    voltage = result.get("verified_voltage_q2rtx") or {}
    performance = result.get("performance_q2rtx") or {}
    fields = ("avg_voltage_mv", "avg_clock_mhz", "avg_power_w", "avg_fps")
    rows = []
    for name, row in (("Zero offset", stock), ("Voltage only", voltage), ("Performance", performance)):
        if row:
            rows.append([name, *(_number(row.get(k)) for k in fields)])
    final = performance or voltage
    note = "No matched zero-offset benchmark. The size of any voltage, clock or FPS gain remains unknown."
    if all(isinstance(row.get(k), (int, float)) for row in (stock, final) for k in fields):
        rows.append(["Change vs zero", *(f"{final[k] - stock[k]:+.1f}" for k in fields)])
        note = "Mean readings during Q2RTX rendering. The clock column shows sustained frequency."
        if stock.get("power_cap_w") and stock["power_cap_w"] == final.get("power_cap_w"):
            note += f" Both runs used a {_number(stock['power_cap_w'])} W cap."
    elif not rows:
        rendered = [msg for _, msg in lines if msg.startswith("Q2RTX PCI ") and "rendered frames" in msg]
        if rendered:
            match = re.search(r"(\d+) rendered frames in ([\d.]+)s \(([\d.]+) FPS\)", rendered[-1])
            if match:
                note = f"{int(match[1]):,} frames in {float(match[2]):.2f} s at {float(match[3]):.1f} FPS. " + note
    table = _table(["Q2RTX", "VDDGFX · mV", "Core · MHz", "Power · W", "FPS"], rows) if rows else ""
    trials = result.get("performance_trials") or []
    if trials:
        checks = [
            [
                r["domain"].title(),
                r["ceiling_mhz"],
                "Final" if r["final"] else "Screen",
                *(_number(r.get(k)) for k in fields),
                r["rejection"] or "Met target",
            ]
            for r in trials
        ]
        table += (
            "<details><summary>Clock trials</summary>"
            + _table(["Control", "Limit · MHz", "Stage", "mV", "MHz", "W", "FPS", "Result"], checks)
            + "</details>"
        )
    if result.get("profile") == "performance" and result.get("voltage_search_stop"):
        note += " Performance target · " + PERFORMANCE_GOAL
        if performance:
            note += f" Selected core ceiling · {int(result['final_sclk_max_mhz'])} MHz."
            if result.get("final_mclk_max_mhz") is not None:
                note += f" Selected memory ceiling · {int(result['final_mclk_max_mhz'])} MHz."
        elif result.get("performance_skip_reason"):
            note += f" Skipped higher clocks ({result['performance_skip_reason']})."
        else:
            note += " Kept the voltage-only result."
    return f"<section><h2>Quake II RTX</h2>{table}<p>{escape(note)}</p></section>"


def _coverage(refs, result):
    if len(refs) != 5:
        return ""
    stage = result.get("calibration") or {}
    responses = stage.get("reference_dose_response") or []
    trials = stage.get("region_trials") or []
    bins = ""
    count = 0
    for i, ref in enumerate(refs):
        probes = responses[i]["probes"] if len(responses) == 5 else []
        matched = [p for p in probes if p.get("matched_vddgfx_change_mv") is not None]
        attempts = sum(
            1
            for r in trials
            if r["stage"] in ("Single-reference probe", "Joint reference probe") and r["steps_down"][i]
        )
        count += bool(matched)
        status = f"{len(matched)} matched / {attempts} tried" if attempts else "No probe logged"
        bins += f'<div class="{"seen" if matched else ""}"><b>{float(ref):g} mV</b><small>{status}</small></div>'
    details = ""
    if stage.get("error"):
        note = "Calibration stopped. Check the log for restoration details. Incomplete trials are excluded."
    elif stage.get("skipped") or not stage:
        note = "The card exposed five firmware inputs. This run recorded no calibration trials."
        if stage.get("skipped"):
            note += " " + escape(str(stage["skipped"]))
    else:
        note = "A match needs at least three readings in both runs and mean clocks within 1%. A reference is a firmware input."
        if result.get("profile") == "performance":
            note += " Calibration used the original core ceiling. It was tested separately from higher clocks."
        checks = [
            [
                _number(r["original_reference_input_mv"]),
                r["stock_sample_count"],
                _number(p["reference_input_change_mv"], 2),
                p["sample_count"],
                _number(p["mean_clock_mhz"]),
                _number(p["matched_vddgfx_change_mv"]),
            ]
            for r in responses
            for p in r["probes"]
            if p["sample_count"]
        ]
        if checks:
            details = (
                "<details><summary>Reference measurements</summary>"
                + _table(
                    ["Input · mV", "Baseline samples", "Edit · mV", "Trial samples", "MHz", "Matched Δ mV"], checks
                )
                + "</details>"
            )
        winner = (stage.get("measured_profiles") or {}).get("efficiency") or {}
        if winner.get("stock_fallback"):
            note += " No change to the original references qualified."
        elif winner.get("references_mv"):
            note += " Verified Efficiency inputs in mV · " + ", ".join(
                f"{float(v):g}" for v in winner["references_mv"]
            )
    return f"""<section><div class="row"><h2>Five-point calibration</h2><em>{count} / 5 with matched readings</em></div>
    <div class="bins">{bins}</div><p>{note}</p>{details}</section>"""


def render_scan_report(log: str) -> str:
    """Only copy selected measurements. Omit PCI identifiers, file paths and journal text."""
    lines = []
    card = {}
    build = ""
    result = {}
    for line in log.splitlines():
        stamp, _, message = line.partition(" ")
        if message.startswith("Appending ") and "daemon journal" in message:
            break
        lines.append((stamp, message))
        if message.startswith("Detected ") and "; selected {" in message:
            card = json.loads(message.partition("; selected ")[2])
        if message.startswith("Build: "):
            match = re.search(r"commit ([a-f0-9]{7,40})", message)
            build = match[1][:12] if match else ""
        if message.startswith("Final result "):
            result = json.loads(message.removeprefix("Final result "))
            if "verified_offset_mv" in result:
                break
    if not result or result.get("verification") != "both" or "verified_offset_mv" not in result:
        raise ValueError("A completed global Radeon scan is required")
    start = datetime.fromisoformat(lines[0][0])
    duration = round((datetime.fromisoformat(lines[-1][0]) - start).total_seconds())
    deepest, verified = int(result["deepest_passed_mv"]), int(result["verified_offset_mv"])
    restored = f"Restored to {int(result['restored_offset_mv'])} mV offset"
    if (result.get("calibration") or {}).get("error"):
        restored = "Global stage restored · Calibration stopped"
    title = escape(str(result["card"]))
    profile = escape(str(result["profile"]).title())
    stop = result.get("voltage_search_stop")
    if stop:
        reason = escape(str(stop).capitalize()) + "."
    elif result.get("first_unstable_mv") is None:
        reason = "No unstable step was recorded."
        if card.get("offset_range_source") == "navi23-experimental" and card.get("min_offset_mv") == deepest:
            reason += " The scan reached its software cutoff."
    else:
        reason = f"First unstable step at {int(result['first_unstable_mv']):+d} mV."
    if verified > deepest:
        reason += f" The scanner added {verified - deepest} mV back before the successful final checks."
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
    <title>{title} · Auto UV</title><style>{_STYLE}</style><main>
    <header><nav><b>PenguinBurner / Radeon Auto UV</b><span>{start:%d %b %Y}　·　{duration // 60}m {duration % 60:02}s</span></nav>
    <div class="hero"><div><h1>{title}</h1><p>{profile}　·　OpenCL + Q2RTX　·　{restored}</p></div>
    <div><strong>{verified:+d} mV</strong><small>Verified offset</small></div></div>
    <aside>Deepest short pass <b>{deepest:+d} mV</b>. {reason}</aside></header>
    {_comparison(result, lines)}{_timeline(lines, start)}{_coverage(card.get("calibration_references_mv") or [], result)}
    <footer>PenguinBurner {build}　·　Linux {escape(str(result.get("kernel", "unknown")))}　·　Temporary scan</footer></main></html>"""


def write_scan_report(path: Path) -> Path:
    html = render_scan_report(path.read_text(encoding="utf-8"))
    output = path.with_suffix(".html")
    with os.fdopen(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
        file.write(html)
    return output
