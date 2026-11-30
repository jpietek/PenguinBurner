# PenguinBurner 0.9.0-amd experimental candidate

This branch adds a temporary Radeon voltage-offset scan to the 0.9.0 UI and game telemetry candidate. The package version is `0.9.0+amd`. The scan adapts the offset ladder from [Eugene Flanagin’s Tux Burner v0.99](https://github.com/eugenesflanagin-spec/tux-burner/releases/tag/v0.99). The author tested that release on one RX 9070 XT. Qualification of this port on the RX 9070 XT and the desktop RX 6600 XT is pending.

## Preparing the experimental build

From this branch on a Linux desktop with the project build dependencies installed, build the native wheel into a dedicated virtual environment. The service install below replaces the machine’s existing PenguinBurner daemon. Use this step on the test machine when ready to switch versions.

```sh
python3 -m venv .venv
PENGUIN_BURNER_REQUIRE_DAEMON=1 PENGUIN_BURNER_REQUIRE_NATIVE_LAYER=1 PENGUIN_BURNER_REQUIRE_NATIVE_LAYER32=1 PENGUIN_BURNER_REQUIRE_NVAPI_SHIM=1 .venv/bin/python -m pip install .
.venv/bin/pburn-cli --install-systemd-service
.venv/bin/pburn-cli --daemon-status
```

Confirm the daemon reports `0.9.0+amd` and `amd-offset-scan-v1`. Run the commands below with the same virtual environment active. Status can run on older kernels. Temporary tuning requires Linux socket peer pidfd support (normally kernel 6.5 or newer), so the daemon can restore settings when a scan process dies.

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

- **Voltage offset.** Zero uses the factory voltage curve. Each negative value shifts that curve. When a desktop Navi 23 board exposes the offset but omits voltage limits, PenguinBurner sets a −30 mV test cutoff. This is a software policy. The default 5 mV step tests 0, −5, −10, −15, −20, −25 and −30 mV on a fresh board history. Choose 1, 5 or 10 mV steps and an optional shallower floor. A previous failure can shorten the list. Other compatible cards default to 10 mV steps within their reported range and the software cap.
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

On an RX 6600 XT with a recognized per-part PowerPlay table, the Radeon dialog and `--amd-status` display its five current firmware voltage references in mV. Each reference belongs to the same calibration table. The values come from the selected board and may differ from factory settings.

### Optional RX 6600 XT five-point scan

The default scan uses the global OverDrive offset. Choose **Five-point calibration · experimental** only for the separate PowerPlay reference experiment, or run:

```sh
pburn-cli --amd-plan --amd-profile five-zone
pburn-cli --amd-auto-uv --amd-profile five-zone
```

The root daemon snapshots the selected board’s active PowerPlay table. A trial reduces one voltage reference by 6.25 or 12.5 mV. Applying or restoring a trial reloads the table in the running driver and reinitializes GPU power management. The scan does not flash the VBIOS. The reported voltage references are calibration inputs. Any resulting change in clock or voltage must be measured on the board.

The scan measures the starting settings, isolated trials, and complete candidates under OpenCL and Quake II RTX. Efficiency ranks measured FPS per watt while preserving frame rate. Performance ranks measured FPS. A point needs actual samples in its voltage region to support a recommendation. When the evidence does not justify a change, the result can retain the starting settings. The two recommendations can coincide. The original table is restored at the end. Use the private timestamped log or **Copy report** to share trial requests, readbacks, sensor readings, score comparisons and restoration results.

The local scan history matches the PCI slot and a hash of the board identity. When two boards report identical device, subsystem and revision values and supply no unique hardware ID, swapping them in the same slot can retain the earlier conservative scan limit. Older records containing only a slot address are ignored.
