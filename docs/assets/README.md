# Documentation captures for 0.9.0

Run these commands from the repository root with PySide6, pyqtgraph, Noto Sans,
Breeze icons and ffmpeg available. The capture scripts use offscreen Qt and
the app's dark theme. Review each image before sharing it.

## Rebuild the tour

The [tour](auto-uv-full-scan-demo.gif) replays 49 probes from a completed
RTX 5080 scan, then shows Profiles, the full Game Library, Dinkum's saved
Perf Profile and the HUD preview over its Steam artwork. Rebuild the GIF
from the checked-in window captures with `python scripts/render-auto-uv-setup.py --gif`.

All five views in the tour use 2× Qt captures at 2640 × 1864 pixels. The renderers
scale plot strokes and load the preset icons at that pixel density.
All scan frames share one GIF palette to keep the colors steady. Each
following page gets its own palette for its charts and artwork.

`auto-uv-demo.jsonl` contains the stock voltage grid, candidate clocks, selected
load samples and rounded probe results. It omits device identifiers, system
paths, timestamps and raw logs. The renderer expands the shared voltage grid
and feeds the events into the scan session. It skips waiting and candidate
prompts. Omit `--gif` to refresh only the scan and setup stills.

Run `python scripts/render-doc-dialogs.py` to refresh Profiles, the editors
and the import and export dialogs before rebuilding the tour. Profiles and
the Afterburner example use the three final curves with example dates and
settings. The editor captures show unsaved changes so you can compare the
draft with the original. These commands do not run a scan, apply profiles
or export files to LACT.

## Game Library and saved sessions

The renderers read installed titles and scan with a temporary copy of
PenguinBurner's Steam settings. The telemetry views need a
completed recording for the selected game. Choose local titles as needed.
The captures below use real sessions. The renderer omits launcher account
details from the status line. Check game names, profile labels, artwork and
launch commands for private information before publishing. Keep the original
recordings out of the repository.

To refresh the three game views in the tour, choose one Steam game with a
saved recording and cached library artwork. The overlay renderer uses a
temporary configuration and the app's sample readings. It stops if the
selected game has no artwork.

```bash
game="Dinkum"
QT_SCALE_FACTOR=2 python scripts/render-game-library.py --select "$game" \
    --height 932 --output docs/assets/game-library-steam.png
QT_SCALE_FACTOR=2 python scripts/render-game-library.py --select "$game" \
    --view profile --output docs/assets/perf-efficiency.png
python scripts/render-overlay-settings.py --select "$game" --width 1320 --height 932
python scripts/render-auto-uv-setup.py --gif
```

The `frames` view opens the final 60 seconds of a recording. Use a session
shorter than five minutes for the warming-up example. Check captions and
measured values in the [Perf Profile guide](../features/game-perf-profile.md)
when replacing a recording.

```bash
capture_game() {
    QT_SCALE_FACTOR=2 python scripts/render-game-library.py \
        --select "$1" --view "$2" --output "docs/assets/$3.png"
}

capture_game "Shelter" library game-library
capture_game "The First Tree" library game-library-heroic
capture_game "Diablo III" library game-library-faugus
capture_game "Dinkum" recorded game-library-recorded
capture_game "MOUSE: P.I. For Hire" peek perf-peek
capture_game "MOUSE: P.I. For Hire" profile perf-profile
capture_game "MOUSE: P.I. For Hire" frames perf-frames
capture_game "007 First Light" profile perf-007-detail
capture_game "Persona 4 Golden" profile perf-warming
```

The offline [Auto UV cookbook](../pages/auto-uv-cookbook/README.md) and
[curve comparison](../pages/pr72-curve-comparison/README.md) embed the scan
and Profiles stills. Regenerate those reports when their captures change.
