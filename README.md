# <img src="docs/assets/penguin-burner-logo.png" alt="PenguinBurner logo" width="38" align="top"> PenguinBurner — Automatic NVIDIA GPU Undervolting & Overclocking for Linux

<p align="center">
  <a href="https://pypi.org/project/penguin-burner/"><img alt="PyPI" src="https://img.shields.io/pypi/v/penguin-burner?style=flat-square&logo=pypi&logoColor=white&color=3775A9"></a>
  <a href="https://pypi.org/project/penguin-burner/"><img alt="Python" src="https://img.shields.io/badge/python-3-3776AB?style=flat-square&logo=python&logoColor=white"></a>
  <img alt="C++17" src="https://img.shields.io/badge/C%2B%2B-17-00599C?style=flat-square&logo=cplusplus&logoColor=white">
  <img alt="Rust" src="https://img.shields.io/badge/Rust-2021-CE412B?style=flat-square&logo=rust&logoColor=white">
  <a href="LICENSE"><img alt="License: GPL v3" src="https://img.shields.io/badge/license-GPL--3.0-blue?style=flat-square"></a>
  <a href="https://github.com/sponsors/jpietek"><img alt="Sponsors" src="https://img.shields.io/badge/sponsors-2-EA4AAA?style=flat-square&logo=githubsponsors&logoColor=white"></a>
  <a href="https://github.com/jpietek/PenguinBurner/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/jpietek/PenguinBurner?style=flat-square&logo=github"></a>
</p>
<p align="center">
  <img alt="Platform" src="https://img.shields.io/badge/platform-Linux-FCC624?style=flat-square&logo=linux&logoColor=black">
  <img alt="GPU" src="https://img.shields.io/badge/GPU-NVIDIA%20RTX%2030%2F40%2F50-76B900?style=flat-square&logo=nvidia&logoColor=white">
  <img alt="Vulkan" src="https://img.shields.io/badge/Vulkan-AC162C?style=flat-square&logo=vulkan&logoColor=white">
  <img alt="Proton" src="https://img.shields.io/badge/Proton-1A9FFF?style=flat-square&logo=steam&logoColor=white">
  <a href="https://pepy.tech/project/penguin-burner"><img alt="PyPI downloads" src="https://img.shields.io/pepy/dt/penguin-burner?style=flat-square&logo=pypi&logoColor=white&label=PyPI%20downloads"></a>
</p>

PenguinBurner is an open-source NVIDIA GPU tuning app for Linux with
automatic undervolting, overclocking and adaptive per-game profiles for
**Steam, Lutris, Heroic, Faugus and Epic** in one [Game Library](#game-library).

![PenguinBurner 0.9.0 shows Auto UV, Profiles, Game Library, Dinkum’s saved Perf Profile and the HUD over Dinkum’s Steam artwork](docs/assets/auto-uv-full-scan-demo.gif)

*The 0.9.0 tour replays an RTX 5080 scan, then follows Dinkum from
[Game Library](#game-library) to a saved session and the overlay preview.
[Still image](docs/assets/auto-uv-scan.png) · [Release notes](docs/release-notes-0.9.0.md)*

**One scan. Three verified GPU profiles.** A separate RTX 5080 run shows
the trade-off between power and clock speed.

- **Efficiency** — deepest savings. 850 mV · 2800 MHz target /
  2625 MHz loaded · 254 W.
- **Balanced** — maintain more loaded clock. 860 mV · 2775 MHz
  target / 2745 MHz loaded · 272 W.
- **Performance** — undervolt and overclock. 925 mV · 2950 MHz
  target / 2977 MHz loaded · 313 W.

At stock, the same RTX 5080 used about **341 W** under the same load.
Balanced held roughly the same loaded clock at 272 W — about 69 W less.

Results vary by GPU. Loaded clocks can fall below
the requested target under power or thermal limits.
Pre-optimized targets are included for RTX 30, 40, and 50 series cards.

## Install

```bash
python -m pip install --user --upgrade penguin-burner
```

If pip reports `externally-managed-environment`, use `pipx install penguin-burner`.
Native packages are also available for [Fedora (COPR)](https://copr.fedorainfracloud.org/coprs/jpietek/penguin-burner/),
[Arch / CachyOS (AUR)](https://aur.archlinux.org/packages/penguin-burner), and
[Ubuntu (PPA)](https://launchpad.net/~jpietek/+archive/ubuntu/penguin-burner).
See the [Install guide](docs/install.md) for prerequisites and commands.

[Flatpak](docs/flatpak.md) is available too. Native packages are recommended
because the GPU daemon, game wrappers, and Vulkan overlay run on the host.

PyPI, Flatpak with wrappers, COPR, AUR, and PPA installs run the GUI
as `penguin-burner` or `pburn`.

PenguinBurner installs its root hardware service once, with an admin prompt.
The GUI, CLI, and scans then use that service without further password prompts.

## Quick start

1. Install (above) with the NVIDIA driver and CUDA already set up.
2. Launch PenguinBurner (`penguin-burner` or `pburn`). Flatpak users without
   wrappers should use the [Flatpak guide](docs/flatpak.md).
3. In **Auto UV**, click **Setup Auto Undervolt**. Choose **Full scan** for all
   three tiers or **Selected profile** for one. When prompted, choose a
   candidate and a duration for final verification.
4. In **Profiles**, select a saved curve. Choose **Apply on startup** to use
   it at boot or **Silent fan curve** for quieter cooling, then click **Apply**.
   **Restore defaults** returns the GPU to stock. See [profile management](docs/features/profile-management.md)
   for multi-GPU settings and other actions.
5. For per-game tuning — including **Adaptive**, which switches tiers as your
   frame rate changes — use **Game Library** to configure Steam, Lutris,
   Heroic, Faugus and Epic games.
6. Leave **Capture telemetry** on for a wrapped game. After playing, open
   [**Perf Profile**](#per-game-telemetry-history) beside **Play** to review the session.

## Automatic Undervolting & Overclocking

Auto-UV tests your GPU with a managed headless **Q2RTX** benchmark and **CUDA**
load. It finds stable settings, builds smooth V/F curves, and preserves the
exact tested curves through final verification and saving. Failed probes retry
safer settings; completed tiers remain available if a later tier fails.

Leave the GPU free of other demanding work during a scan so its stability and
FPS-per-watt measurements remain meaningful.

**Full scan** tests **Efficiency**, **Balanced** and **Performance** in order
for adaptive switching. It reuses compatible measurements across tiers.

Every tier exposes voltage, clock, memory offset, and power limit in the same
order. **The defaults suit most GPUs; change them only if you understand GPU
tuning.** Fixed-power laptop GPUs use their stock limit automatically.

<img src="docs/assets/auto-uv-setup.png" width="800" alt="Full Auto UV scan with the Performance targets selected on an RTX 5080">

[Read the guide](docs/features/auto-uv.md)

[Algorithm and RTX 5080 verification](https://jpietek.github.io/PenguinBurner/auto-uv-cookbook/)
· [RTX 5070 Ti curve comparisons](https://jpietek.github.io/PenguinBurner/pr72-curve-comparison/)

## Adaptive Undervolting

PenguinBurner switches between saved tiers to meet your game's FPS target:
lower power when there is headroom, more performance when needed. It also
recognizes frame caps and idle periods so it can reduce power use.

![Stored undervolt profiles: one per tier with effective clocks, FPS/W, and measured power](docs/assets/profiles-management.png)

[Read the guide](docs/features/adaptive-uv.md) — including
[advanced tuning](docs/features/adaptive-tuning.md).

## Game Library

Bring your **Steam, Lutris, Heroic, Faugus and Epic games together in one library**, with background
discovery, launcher badges, and sorting by launcher, name, recently played or
most played. Pick **Adaptive**, a fixed tier or **Stock** for each game;
PenguinBurner applies it at launch and restores your standing profile when the wrapped session ends.

![Game Library with Adaptive, overlay and telemetry capture enabled for Diablo III in Faugus](docs/assets/game-library-faugus.png)

Enable **Wrap this game**, then choose its GPU profile, Adaptive FPS target,
and overlay settings. Existing launch options, Lutris command prefixes and
Heroic wrapper rows and Faugus launch arguments are preserved. Use **Play / Stop** to control a game or
**All games** for bulk edits. Games that start Battle.net, Ubisoft Connect, EA
app or another store client can keep the session active after the game exits:
[fully exit the launcher too](docs/features/game-library.md#games-that-start-another-launcher).

[Game Library guide](docs/features/game-library.md) · [Perf Profile](docs/features/game-perf-profile.md)
· [Steam setup](docs/steam.md)
· [Lutris setup](docs/features/lutris.md) · [Heroic setup](docs/features/heroic.md)
· [Faugus setup](docs/features/faugus.md)

Thanks to [@Ernold11](https://github.com/Ernold11) for the shared Game Library,
[per-game telemetry history](https://github.com/jpietek/PenguinBurner/pull/137),
the Heroic integration and adaptive tuning improvements. **Which launcher
should come next?** [Tell us in Discussions](https://github.com/jpietek/PenguinBurner/discussions).

## Per-game telemetry history

In **Game Library**, open **Filters** and set **Recording** to **Recorded**.
Hover over **Perf Profile** for a quick summary or click it to see the last
30 minutes of captured play, even after the game closes. Each game keeps its
latest recording.

![Dinkum on Efficiency with a 30-minute frametime history, FPS, 1% low, power and GPU readings](docs/assets/perf-efficiency.png)

*This Dinkum session ran at a median 112 FPS with a 98 FPS 1% low and 128 W
median board power. Red dots mark hitches. [See how to read the graph](docs/features/game-perf-profile.md).*

## PenguinBurner vs LACT (NVIDIA)

[LACT](https://github.com/ilya-zlobintsev/LACT#features) charts GPU power,
temperatures and clocks over time and exports sensor data to CSV. PenguinBurner
focuses on automatic undervolting & overclocking, adaptive switching and
per-game performance. Its saved timeline plots frametimes, with hardware
readings summarized for the same recording.

| Capability (NVIDIA) | PenguinBurner | LACT |
| --- | :---: | :---: |
| **Automatic** undervolt search (stability + perf verified) | ✅ Q2RTX + CUDA sweep | ❌ manual only |
| Rust hardware daemon | ✅ | ✅ |
| **Adaptive** undervolt (switches tiers by frame rate) | ✅ | ❌ |
| **In-game performance overlay** | ✅ | ❌ |
| **Frame latency estimate** | ✅ | ❌ |
| **Pre-frame-generation FPS counter** (base vs FG FPS) | ✅ | ❌ |
| Manual V/F curve editor | ✅ | ✅ |
| Fan curve control | ✅ auto silent curve + editor | ✅ custom curves |
| Power limit | ✅ Auto-UV + saved profiles | ✅ |
| Steam, Lutris, Heroic, Faugus & Epic game libraries | ✅ shared library with background discovery | ❌ |
| Per-game tuning profiles | ✅ mode and FPS target per game | ✅ process-based profile rules |
| Runtime profile switching | ✅ by present-frame FPS pacing | ✅ by running process / gamemode |
| MSI Afterburner import | ✅ | ❌ |
| Telemetry history | ✅ [Perf Profile](docs/features/game-perf-profile.md) per game, up to 30 minutes | ✅ [GPU sensor charts and CSV export](https://github.com/ilya-zlobintsev/LACT#features) |
| Detailed GPU info (VBIOS / VRAM / Vulkan / throttling) | ❌ tuning-focused | ✅ |
| Other GPU brands | NVIDIA in 0.9.0 · [separate AMD beta](https://github.com/jpietek/PenguinBurner/issues/88#issuecomment-7344209314) | ✅ AMD · Intel · NVIDIA |
| systemd daemon · CLI / headless | ✅ · ✅ | ✅ · ✅ |

Use [Export LACT](#lact-export) to take a verified NVIDIA curve into LACT.

## Performance Overlay

Show **base FPS**, **frame-generation FPS**, **frame latency estimates**, GPU clocks,
power, temperatures, and the active tier while playing. Enable **Overlay** for
a game in Game Library and select fields in **In-Game Overlay**. Latency requires
usable timing endpoints from the game. Estimates are marked with `~` and do not
measure full mouse-to-screen delay.

Customize the HUD or table layout, font, scale, position, background opacity,
and metric presets. Show NVIDIA hotspot temperature and separate graphs for
Present calls and displayed frames where supported.

Use desktop keyboard shortcuts while playing: **Alt+X** toggles visibility,
**Alt+C** cycles presets, **Alt+G** cycles graphs, **Alt+O** cycles opacity,
**Alt+[ / Alt+]** changes scale, and **Alt+< / Alt+>** changes position.
Configure KDE or GNOME bindings through **In-Game Overlay → Keyboard shortcuts…**.

**DLSS 5 through OptiScaler works alongside the PenguinBurner overlay.** For an
optional NR GPU-time readout, enable the overlay and its neural-rendering timing
field before launching the game. See the [supported capture interfaces and
requirements](docs/features/overlay.md#dlss-5-neural-rendering-gpu-time).

![In-Game Overlay preview with sample readings over Dinkum’s Steam artwork](docs/assets/overlay.png)

[Overlay guide](docs/features/overlay.md) · [Latency and FPS details](docs/features/latency-fg.md)

## More features

- **[Profile management](docs/features/profile-management.md)** — apply, verify,
  tier, export, and clean up saved curves.
- **[Curve editors](docs/features/curve-editor.md)** — Afterburner-style manual
  V/F and fan curve editors with full keyboard control.
- **[Silent fan curve](docs/features/silent-fan-curve.md)** — auto-generated
  quiet fan curve once the undervolt brings temperatures down.

## MSI Afterburner Import

Bring your Windows [MSI Afterburner](https://www.msi.com/Landing/afterburner/graphics-cards)
profile over and import its V/F curve.

![MSI Afterburner import with three example profiles and a preview of the selected curve](docs/assets/afterburner-import.png)

Point PenguinBurner at the real MSI Afterburner directory (no Afterburner
binaries or profiles are bundled in this repo). Default Windows path:

```text
C:\Program Files (x86)\MSI Afterburner
```

## LACT Export

Choose **Export LACT** beside **Import Afterburner** to export one verified
NVIDIA profile as a version 7 `config.yaml`. Back up any existing file in the
destination folder before exporting. See [profile management](docs/features/profile-management.md#lact-export)
for fan settings and how to use the file with LACT.

<img src="docs/assets/export-lact.png" width="619" alt="Export LACT dialog with the Performance profile and destination folder selected">

## Run At Your Own Risk

GPU tuning can crash the driver or freeze the system, even during verification.
Auto-UV records interrupted probes so later scans avoid the same unsafe region.
Performance adds overclocking and is optional.

Read about [recovery and crash history](docs/features/auto-uv-recovery.md)
before changing targets or clearing scan state.

## Acknowledgements

PenguinBurner was built through agentic AI development, guided by human ideas and
direction. The implementation, research, and reverse engineering were driven
primarily by **GPT 5.5** (OpenAI) and **Claude Opus** (Anthropic), recently
most of the codebase (new Rust daemon!) was rewritten with **Fable** (Anthropic).

- **NVIDIA** — for the graphics technology that, unfortunately, lacks some
  features and polish on Linux.
- **[Qt Project](https://www.qt.io/)** — for the excellent Qt6 UI.

Special thanks to the [LACT project](https://github.com/ilya-zlobintsev/LACT)
and Ilya Zlobintsev for pushing Linux NVIDIA tuning forward — in particular
[LACT #957 (Nvidia VF curve editor)](https://github.com/ilya-zlobintsev/LACT/pull/957),
merged April 18, 2026.

## Support

- [Sponsor the project](https://github.com/sponsors/jpietek)
- [Report a bug](https://github.com/jpietek/PenguinBurner/issues)

## CLI Documentation

See the command reference in [readme-cli.md](readme-cli.md).

## Start clean

See [resetting user data](docs/features/troubleshooting.md#resetting-user-data)
for a complete reset, or [scan recovery](docs/features/auto-uv-recovery.md) to
retry Auto-UV while preserving profiles and crash history.

Installing from a local checkout? See the [Install guide](docs/install.md#local-wheel-from-a-checkout).
