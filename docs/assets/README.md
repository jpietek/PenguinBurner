# Documentation captures for 0.9.0

Run these commands from the repository root with PySide6, pyqtgraph, Noto Sans
and ffmpeg available. The capture scripts use offscreen Qt and the app's dark
theme. Review each image before sharing it.

## Rebuild the tour

```bash
python scripts/render-doc-dialogs.py
python scripts/render-overlay-settings.py
python scripts/render-auto-uv-setup.py --gif
```

The [tour](auto-uv-full-scan-demo.gif) replays 49 probes from a completed
RTX 5080 scan in the production Auto UV window, then shows Profiles, a saved
Dinkum session and In-Game Overlay. The last three frames use the checked-in
window captures. Rebuild the game capture first if you want to change it.

`auto-uv-demo.jsonl` contains the stock voltage grid, candidate clocks, selected
load samples and rounded probe results. It omits device identifiers, system
paths, timestamps and raw logs. The renderer expands the shared voltage grid
and feeds the events into the scan session. It skips waiting and candidate
prompts. Omit `--gif` to refresh only the scan and setup stills.

The Profiles table uses the three final results with example dates and fan
settings. The setup dialog, editors and import and export dialogs use example
inputs. The overlay uses its built-in illustrative preview with a temporary
configuration. These captures do not run a scan, apply profiles or export files
to LACT.

## Game Library and saved sessions

The library renderer reads installed titles. The telemetry views need a
completed recording for the selected game. Choose local titles as needed.
The captures below use real sessions. The renderer omits launcher account
details from the status line. Check game names, profile labels, artwork and
launch commands for private information before publishing. Keep the original
recordings out of the repository.

```bash
capture_game() {
    QT_SCALE_FACTOR=2 python scripts/render-game-library.py \
        --select "$1" --view "$2" --output "docs/assets/$3.png"
}

capture_game "Shelter" library game-library
capture_game "The First Tree" library game-library-heroic
capture_game "Diablo III" library game-library-faugus
capture_game "Dinkum" recorded game-library-recorded
capture_game "Dinkum" profile perf-efficiency
capture_game "MOUSE: P.I. For Hire" peek perf-peek
capture_game "MOUSE: P.I. For Hire" profile perf-profile
capture_game "MOUSE: P.I. For Hire" frames perf-frames
capture_game "007 First Light" profile perf-007-detail
capture_game "Persona 4 Golden" profile perf-warming
```

The `frames` view opens the final 60 seconds of a recording. Use a session
shorter than five minutes for the warming-up example. Check captions and
measured values in the [Perf Profile guide](../features/game-perf-profile.md)
when replacing a recording.

The offline [Auto UV cookbook](../pages/auto-uv-cookbook/README.md) and
[curve comparison](../pages/pr72-curve-comparison/README.md) embed the scan
and Profiles stills. Regenerate those reports when their captures change.
