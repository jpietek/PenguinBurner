# Automatic Tuning (Auto-UV)

On the `0.9.0-amd` experimental branch, `pburn-cli --amd-status` reports Radeon capabilities, `--amd-plan [PCI-ADDRESS]` previews the trial settings, and `--amd-auto-uv [PCI-ADDRESS]` runs Efficiency. Use `--amd-profile performance` to scan higher core settings. On an RX 9070 XT, the scan raises the signed core clock offset. On supported desktop Navi 23 cards it raises the absolute clock ceiling and can also test memory with `--amd-vram-max` or `--amd-vram-boost-mhz N`. Both profiles require OpenCL and Q2RTX final checks. On a supported RX 6600 XT both profiles then fine-tune five calibration references on the verified global offset; add `--amd-skip-calibration` to skip that stage, or use `--amd-profile five-zone` to test the references alone. On qualified Navi 31 and Navi 48 cards, `--amd-profile six-zone` tests six independent voltage offsets with the optional AMDGPU kernel patch. Both experiments can test higher core clocks after calibrating voltage with `--amd-core-boost-mhz N`. See the [Linux Radeon testing guide](../release-notes-0.9.0+amd.md).

RX 6600 XT global scans test every selected voltage step with OpenCL and Q2RTX, starting with 5 and 10 seconds and extending to 15 and 30 seconds at deeper offsets. At the default 5 mV step the range-less desktop XT can try up to 22 offsets through −110 mV. The report compares a 0 mV graphics baseline with the fully verified result. The subsequent calibration tests each firmware reference individually wherever the workload supplies voltage measurements.

For a modest RX 6600 XT clock increase, use **Performance** with a maximum core ceiling increase of 75 MHz or run `pburn-cli --amd-auto-uv --amd-profile performance --amd-core-boost-mhz 75` if the card has that much headroom. The scan aims for at least 25 mV lower measured voltage and 0.5% higher sustained core frequency than the zero-offset run. FPS must match or beat both the zero-offset and voltage-only runs. The scan keeps the voltage-only result when no higher ceiling qualifies. The offline HTML report beside `amd-scan-*.log` shows the measurements, clock trials and five-point coverage. The calibration stage uses the original core ceiling.

Auto-UV tests your GPU with Q2RTX and CUDA, finds stable voltage/frequency
settings, and saves verified profiles. **Full scan** tests Efficiency,
Balanced and Performance in order. **Selected profile** tests one tier.

![Auto-UV candidate sweep](../assets/auto-uv-scan.png)

Select a row to inspect its curve. Efficiency stays green, Balanced blue and
Performance orange. Verified curves stay solid as you compare runs.

> GPU tuning can crash the driver or freeze the system. Auto-UV records
> interrupted probes so later scans avoid the same voltage/clock region.

## Run a scan

1. Close games and other demanding GPU workloads.
2. Click **Setup Auto Undervolt**, select the NVIDIA GPU and scan scope,
   then start. For **Selected profile**, choose the tier to test.
3. Watch the measurements and log. When prompted, review the passing
   candidates, choose a verification duration and confirm your choice.
   The scan estimate excludes this final verification time.
4. The GUI applies the verified result when the scan finishes.

The GUI offers to install the root hardware service once. Scans then run as
your regular user, with GPU writes handled by `penguin-burnerd`.

From the CLI:

```bash
pburn-cli --auto-uv-voltage-scan --auto-uv-mode adaptive  # Full scan
pburn-cli --auto-uv-voltage-scan --auto-uv-mode efficiency
```

See the [CLI reference](../../readme-cli.md#auto-uv-scan) for per-tier overrides.

### CLI-only boost and freeze recovery

GUI scans use **Standard Boost** and normal freeze recovery. The CLI exposes
two independent controls:

- `--auto-uv-boost standard` (default): a 2-bin rising tail, +30 MHz nominal.
- `--auto-uv-boost aggressive`: **Aggressive Boost**, a 4-bin rising tail,
  up to +60 MHz nominal above the selected anchor (30 MHz more than Standard).
  Applies to every tier of a full scan and is tested and saved
  with the curve. Extra headroom can increase power use and instability;
  actual boost depends on the GPU and workload.
- `--auto-uv-retry-after-freeze` (off by default): on an explicit resume after
  reboot, allow the interrupted clock climb to retry at higher voltage.
  Further freezes may require further reboots.

Boost does not enable freeze retries. Both recovery settings preserve the
failed-point blacklist, predicted stability margins, floor caution, and the
six-bin Performance voltage headroom above Balanced. Neither option adds a
profile tier: Efficiency, Balanced, and Performance keep their usual roles.

For a custom tail, use `--auto-uv-tail-rise-bins N` instead of `--auto-uv-boost`.
Resume with the same options so the checkpoint matches.

The tail count describes requested headroom, not a guaranteed measured clock
increase. See [the exact curve shape and monitoring evidence](auto-uv-search.md#monitoring-the-requested-and-observed-boost)
for driver-applied limits, workload telemetry, and what a passing scan proves.

## What happens

1. Apply and read back the tier's power limit and measure its baseline.
2. Lower voltage in steps, testing each candidate with Q2RTX and CUDA.
3. Adjust clocks for the selected tier or custom target.
4. Run final verification on the exact selected curve, then save it.

The final CUDA pass is not steady: it alternates a full grid with a fractional
one, stepping current up and down while the compute engine stays loaded. The
steps force the transient load changes a sustained soak never produces, and the
scan fails if they never moved the load. Q2RTX still runs first, so its frame
rate and power remain the profile's measured reference.

Failures fall back to safer settings where possible. Final verification can
retry another tested curve; a failed later tier preserves completed profiles.
Stopping the scan remains a user-controlled action.

By default, all tiers use a smooth ramp and **two rising tail bins** (+30 MHz nominal).
The CLI Aggressive Boost option uses four bins (+60 MHz nominal).
The voltage target is a curve anchor: GPU boost can use higher voltage bins.
Power limits can also reduce the loaded clock below the requested target.
There is no fixed percentage cutoff for measured clock loss; workload stability,
load, and FPS checks still apply.

See [search and verification details](auto-uv-search.md),
[stop and recovery behavior](auto-uv-recovery.md), or the
[illustrated algorithm and RTX 5080 report](https://jpietek.github.io/PenguinBurner/auto-uv-cookbook/).
The [RTX 5070 Ti report](https://jpietek.github.io/PenguinBurner/pr72-curve-comparison/)
compares curve shapes before and after smoothing.

## Presets / tiers

| Tier | Goal |
| --- | --- |
| Efficiency | Best measured FPS per watt, with a lower default power budget. |
| Balanced | Balance measured performance and power savings. |
| Performance | Undervolt, then raise voltage and clock toward the Auto-OC targets. |

Two tiers can legitimately select the same point. A full scan reuses scan work
only when power, memory, curve shape, and measurement evidence are compatible.

## Custom tier targets

![Auto-UV setup with the Performance controls selected](../assets/auto-uv-setup.png)

Select a preset to see its **voltage target (mV), core clock target (MHz),
memory offset (MHz), and power limit (W)**. On smaller screens, scroll
through the settings. **Start Auto Undervolt** and **Cancel** stay in view.

**Defaults suit most GPUs. Change them only if you understand voltage/frequency
tuning and the risk of instability.** Allowed clock ranges use the GPU table's
defaults, independently of edits to other tiers:

| Tier | Minimum clock | Maximum clock |
| --- | --- | --- |
| Efficiency | Default Efficiency minus 15% | Default Balanced |
| Balanced | Default Efficiency | Default Performance |
| Performance | Default Balanced | Default Performance plus 5%, rounded to the nearest MHz |

For an RTX 5080 these ranges are 2380–2800, 2800–2950, and 2800–3098 MHz.
They are input limits, not guaranteed stable settings. Voltage inputs use the
editable live curve's range.

A lower custom clock is tested **after voltage descent**, at the stable voltage
already found. There is no second voltage-down sweep. If descent stopped above
the requested voltage, Auto-UV reports the retained stable voltage. Higher
clock targets use the tested clock climb toward the configured targets.

GPUs without table entries show **Auto**. Custom ranges use driver-reported
clocks and editable voltage bins where available; missing ranges remain Auto.
A box left at its table default is also automatic: the scan receives only
edited targets, so the defaults never act as hard bounds on the search.
No other GPU's preset is substituted. The power control is disabled when the
driver reports power management off or a fixed limit; opening the dialog never
writes the limit. The scan applies the chosen limit when it starts and stops
with an error if the driver rejects it.

## GPU selection and telemetry

Select the card in the setup dialog or pass `--gpu-index N`. The same card is
used for tuning, telemetry, Q2RTX, CUDA, and verification. The picker lists
NVIDIA GPUs only; with none detected, Start is disabled.

The scan table shows requested and measured clocks separately, alongside
voltage, FPS, power, temperature, fan speed, and FPS/W.

## Stop, choose, or resume

During an interactive single-tier voltage sweep, stopping can offer passing
candidates for final verification. Stopping a full scan, a clock search, or final
verification ends that operation. See [recovery details](auto-uv-recovery.md)
for crash recovery, saved checkpoints, and deliberate resets.

## After the scan

The native Auto UV page uses the saved profile ID and the scanned GPU's UUID
when it opens Profiles or applies the result. If the card has disappeared or
the saved profile belongs to another GPU, the page skips automatic apply.

Use **Profiles → Apply** to select a saved curve. Enable **Apply on startup**
before applying to save it for boot; enable **Silent fan curve** for quieter
cooling. See [profile management](profile-management.md) for verification,
export, and multi-GPU behavior.

Apply the latest profile from the CLI:

```bash
pburn-cli --daemonize --auto-uv-profile latest
pburn-cli --daemonize --auto-uv-profile latest --silent-fan-curve
```

## State and logs

Under the PenguinBurner user config directory:

- `debug-logs/` — scan logs.
- `uv-result/` — checkpoints and results.
- `auto-uv-unsafe-voltages.json` — unsafe-point history; kept across scans.
- `auto-uv-profiles/` — saved profiles shown in the GUI.

If a scan cannot finish, read its latest log and follow the
[troubleshooting guide](troubleshooting.md#the-scan-stops-early).
