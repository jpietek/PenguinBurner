# PenguinBurner 0.9.0-amd experimental candidate

This branch adds a temporary Radeon voltage-offset scan to the 0.9.0 UI and game telemetry candidate. The package version is `0.9.0+amd`. The scan adapts the offset ladder from [Eugene Flanagin’s Tux Burner v0.99](https://github.com/eugenesflanagin-spec/tux-burner/releases/tag/v0.99). The author tested that release on one RX 9070 XT. Physical qualification of this port is pending on RDNA 2, 3 and 4.

## Preparing the experimental build

From this branch on a Linux desktop with Rust 1.82 or newer (use rustup on Ubuntu LTS), build the native wheel into a dedicated virtual environment. The service install below replaces the machine’s existing PenguinBurner daemon. Use this step on the test machine when ready to switch versions.

```sh
python3 -m venv .venv
PENGUIN_BURNER_REQUIRE_DAEMON=1 .venv/bin/python -m pip install .
.venv/bin/pburn-cli --install-systemd-service
.venv/bin/pburn-cli --daemon-status
```

Confirm the daemon reports `0.9.0+amd` and `amd-offset-scan-v1`. Run the commands below with the same virtual environment active. Status can run on older kernels. Temporary tuning requires Linux socket peer pidfd support (normally kernel 6.5 or newer), so the daemon can restore settings when a scan process dies. Before a temporary write the daemon records the board identity, original settings and intended change in a private runtime directory. If the daemon itself restarts during the same boot, it checks that the board and settings still match before restoring them. A separate tuning tool’s subsequent settings take precedence. If a cap changes during a failed clock commit and the driver supplies no default cap to identify a firmware reset, the daemon preserves the observed cap and logs the ambiguity.

## Testing RX 9070 XT Performance

Select the RX 9070 XT in **Auto UV → Setup Auto Undervolt → Performance**. PenguinBurner reads the current signed core clock offset and its permitted range from the card. The default upper bound is the board’s reported maximum. You can lower the target in the dialog or use `--amd-core-boost-mhz` to specify the **additional** MHz to try above the current offset.

For example, one RX 9070 XT reported a starting offset of +300 MHz and an upper bound of +1,000 MHz. A +100 MHz search on that board tries +325, +350, +375 and +400 MHz with the verified undervolt. Actual GPU clocks and game FPS depend on the workload. Use the PCI address from `--amd-status` when more than one Radeon is present.

```sh
pburn-cli --amd-plan --amd-profile performance --amd-core-boost-mhz 100
pburn-cli --amd-auto-uv --amd-profile performance --amd-core-boost-mhz 100
```

The default **Efficiency** profile and `pburn-cli --amd-auto-uv` lower voltage with the original clocks. **Performance** requires a current core offset and explicit driver bounds. It compares Q2RTX FPS at the verified undervolt against its verified higher-clock candidates. It records the measurements in the report and restores the original voltage and clock offsets on exit. The RX 9070 XT path leaves VRAM at its starting setting. Physical qualification of this port is pending.

## Testing a desktop RX 6600 XT

In the GUI, open **Auto UV → Setup Auto Undervolt** and choose the Radeon by its PCI address. The preview shows the voltage steps, starting clock ceiling and selected final checks. Start with the existing clock ceiling so you have a comparison for a later run with a higher one.

In a terminal with the experimental environment active:

```sh
pburn-cli --amd-status
pburn-cli --amd-plan
pburn-cli --amd-auto-uv 2>&1 | tee radeon-stock-clock-test.txt
```

With a single Radeon, the CLI selects it automatically. With several, pass the exact PCI address from status after `--amd-plan` or `--amd-auto-uv`. The plan reads capabilities and previous failures without applying settings or downloading workloads. An explicit scan needs the matching Radeon OpenCL device. The default final check also needs `vulkaninfo` from Vulkan Tools and the managed ray-traced Q2RTX benchmark. An unstable setting can reset the desktop. Close other GPU tuning programs and save your work before starting.

- **Voltage offset.** Zero uses the factory voltage curve. Each negative value shifts that curve. When a desktop Navi 23 board exposes the offset but omits voltage limits, PenguinBurner sets a −30 mV test cutoff. This is a software policy. The scan descends in coarse strides first, then fills in the chosen step only between the deepest pass and the first failure. On a fresh board history with the default 5 mV step it tests −10, −20 and −30 mV, or one 5 mV trial after a failure. The stock setting is not a trial; the final check runs at 0 mV when nothing deeper passes, so a board that fails at stock still fails the scan. Choose 1, 5 or 10 mV steps and an optional shallower floor. A previous failure can shorten the list. Other compatible cards default to 10 mV steps within their reported range and the software cap of −110 mV, in 20 mV strides: six one-minute trials instead of twelve. If the GPU resets during a trial, run the scan again: the recorded failure bounds the retry and it continues above that setting.
- **Efficiency.** The scan lowers the global voltage offset at the original clocks. Each trial runs 60 seconds of OpenCL and checks the computed output. The scan backs off 20 mV from the deepest passing offset and qualifies that candidate with 120 seconds of OpenCL and 120 seconds of Quake II RTX. For example, a deepest pass of −30 mV yields a candidate of −10 mV.
- **Performance.** On a supported desktop Navi 23, the scan first qualifies Efficiency. It holds that verified voltage and raises the maximum core clock in 25 MHz steps. The editable upper bound defaults to all the headroom the driver reports. For example, 2,500 to 3,000 MHz gives a +500 MHz search range. A failing trial can stop the climb earlier. Each reported higher-clock candidate must pass both final workloads at its actual settings. The configured clock ceiling and the clock sustained under load are shown separately in diagnostics.
- **Optional VRAM.** Enable the VRAM sweep in Performance to test memory after the core. The editable upper bound initially uses the full reported memory headroom. Steps use 25 MHz of driver MCLK and include the exact endpoint. Enter the driver clock in MHz, without converting to effective GDDR6 data rate. Both final workloads run on the combined memory, core and voltage settings. These workloads do not test every VRAM address.
- **Outcome.** The results are temporary test recommendations. On exit, the daemon restores the original voltage and any core or VRAM clocks owned by the scan. Use **Copy report** or share the timestamped `amd-scan-*.log` named at startup under `~/.config/PenguinBurner/debug-logs/`. The log includes requests, readbacks, workload outcomes, restoration, and five-second sensor samples when available. `--amd-plan` and `--amd-status` are read-only.

To preview Performance at the driver’s full core ceiling, or select smaller upper bounds for the actual test:

```sh
pburn-cli --amd-plan --amd-profile performance
pburn-cli --amd-plan --amd-profile performance --amd-vram-max
pburn-cli --amd-auto-uv --amd-profile performance --amd-core-boost-mhz 100 --amd-vram-boost-mhz 50
```

On desktop Navi 23, device `1002:73ff` revisions `c1` (RX 6600 XT) and `c7` (RX 6600) qualify for the range-less fallback. Mobile and unknown revisions require a driver-reported voltage range. A card with OverDrive unavailable remains read-only. The RX 9070 XT uses the driver-reported voltage range with a −150 mV software floor. Physical qualification is pending on both cards.

On an RX 6600 XT with a recognized per-part PowerPlay table, the Radeon dialog and `--amd-status` display its five current firmware voltage references in mV. These five numbers are inputs to the board’s per-part DFLL droop model. The scan requires that the table selects DFLL as the graphics clock source. The values come from the selected board and may differ from factory settings.

### RX 6600 XT five-point calibration

On an RX 6600 XT with a recognized per-part PowerPlay table, Efficiency and Performance continue with a second stage after the global scan. The daemon holds the verified global offset and the scan fine-tunes the five calibration references on top of it at the original core ceiling. It restores the original table and offset afterwards and adds the measurements to the same report under `calibration`. A calibration failure leaves the verified global result intact. Uncheck **Then fine-tune five calibration points** or add `--amd-skip-calibration` to skip the stage. To fit the Auto UV time budget, this stage lowers the references that the stock run measures together in 6.25 mV steps, down to 25 mV below their starting values: one probe per depth with 30 s of OpenCL and 60 s of Quake II RTX, against one 60 s stock run. It stops at the first failure and keeps one step above the deepest pass; after two steps, a reference whose measured voltage does not follow returns to its starting value while the others continue. Only an Efficiency winner gets a 120 s stock run and 120 s of each workload. That is 3–13 minutes of workloads, usually 5–10 more minutes in total and at most about 20. Combining the calibrated points with a raised core ceiling is not verified yet.

To run the calibration alone at the starting offset, choose **Five-point calibration · experimental** or run:

```sh
pburn-cli --amd-plan --amd-profile five-zone
pburn-cli --amd-auto-uv --amd-profile five-zone
```

The standalone experiment tests each reference separately, so its `reference_dose_response` isolates every input; it can take an hour. The root daemon snapshots the selected board’s active PowerPlay table. A trial reduces one voltage reference in 6.25 mV steps, down to 25 mV below its starting value, and stops that reference at its first failure. Like the global scan's back-off, a reference is selected at least one 6.25 mV step above its deepest passing probe, and only the best such depth gets a full-length confirmation. Applying or restoring a trial reloads the table in the running driver and reinitializes GPU power management. The scan does not flash the VBIOS. The reported voltage references are calibration inputs. Any resulting change in clock or voltage must be measured on the board.

The scan measures the starting settings, isolated trials, and complete candidates under OpenCL and Quake II RTX. Efficiency requires at least a 6 mV reduction in measured mean VDDGFX in each changed voltage region (one nominal 6.25 mV VID increment at integer sensor precision) at mean clocks within 1% of the starting run. It ranks the qualifying candidates by measured FPS per watt while preserving frame rate. Performance ranks measured FPS. The report’s `reference_dose_response` shows the observed rail change and clock coverage at each tested depth. Its `rail_mv_per_reference_mv` summarizes the trend: near 1 means the measured VDDGFX follows the reference input, near 0 means the firmware ignores the edit. A point needs actual samples in its voltage region to support a recommendation. When the evidence does not justify a change, the result can retain the starting settings. The two recommendations can coincide. The original table is restored at the end. Use the private timestamped log or **Copy report** to share trial requests, readbacks, sensor readings, score comparisons and restoration results.

The local scan history matches the PCI slot and a hash of the board identity. When two boards report identical device, subsystem and revision values and supply no unique hardware ID, swapping them in the same slot can retain the earlier conservative scan limit. Older records containing only a slot address are ignored.

To raise the core ceiling after the five-point Efficiency scan, enable **Test higher core clocks after calibration** or add `--amd-core-boost-mhz N`. The scan holds the measured Efficiency curve and tests up to N additional MHz in 25 MHz steps, including the requested endpoint. It compares Q2RTX performance with the same curve at the starting clock and retains a faster verified voltage-only result when appropriate. Omitting the option keeps the starting clock.

## Testing six voltage offsets on RDNA 4 and RDNA 3

Use **Six-point voltage curve · experimental** on a qualified Navi 48 (including RX 9070 XT, PCI device `1002:7550`) or Navi 31 (including RX 7900 XTX, `1002:744c`). The mode requires the [optional AMDGPU patch and build instructions](../packaging/kernel/README.md), enabled OverDrive, and six driver-reported writable ranges. Installing the PenguinBurner wheel alone supplies the global scan on supported stock kernels. Check the selected card’s capabilities with `pburn-cli --amd-status`.

```sh
pburn-cli --amd-plan --amd-profile six-zone
pburn-cli --amd-auto-uv --amd-profile six-zone
pburn-cli --amd-auto-uv --amd-profile six-zone --amd-core-boost-mhz 100
```

Each of the six controls is a signed voltage offset at a firmware curve boundary. The daemon reads the starting offsets individually, including any existing nonuniform settings. The scan explores lower offsets within each reported range, down to a −110 mV scan floor shared with the global scan; the daemon refuses any boundary below −150 mV unless the starting offset was already lower. A boundary that passes all the way to −110 mV without a failure is selected at least 20 mV above it, like the global scan's margin, because its headroom below the floor was never tested. It measures candidates against the unchanged settings, and retests combined changes. The driver reports index and mV range for each boundary. PenguinBurner measures the effect on the entire Q2RTX workload. A firmware readback confirms the programmed tuple. Determining which clock ranges respond to a given boundary requires measurements on the physical card across more than one operating point. A scan can take hours when a board offers wide offset ranges.

Efficiency ranks verified candidates by FPS per watt and reports joules per frame. A matched-clock undervolt needs at least 7 mV lower mean VDDGFX and allows at most 1% FPS loss against its controls. A power-limited result can also qualify when achieved clocks and FPS rise at least 1% at the same measured power cap and the same requested clock. The report identifies which evidence qualified the result. Performance can test a higher core setting on the selected Efficiency curve. On Navi 48 this raises the signed core clock offset. On Navi 31 it raises the absolute clock ceiling. The clock search is optional in the GUI and CLI. Each finalist runs 120 seconds of OpenCL and 120 seconds of Q2RTX on the selected PCI device.

After the scan the daemon restores the original curve and any core setting it owned. If the driver reports a nonuniform starting curve, use six-point mode to preserve it. The timestamped AMD debug log includes offsets, clock settings, sensor readings, sampled render seconds in 100 MHz clock bands, control runs, scores and restoration. Power savings and stability depend on the individual board and workload.
