"""Select an installed game in the Qt window for documentation captures."""

import shutil
import time
from pathlib import Path
from unittest.mock import patch

from integrations.launchers.library import SORT_RECENT, LibraryGame
from integrations.launchers.registry import build_sources
from integrations.steam.settings import steam_game_settings_path
from ui.components import game_library_panel
from ui.components.game_library_panel import game_key
from ui.shell_window import LIBRARY_TAB, ShellWindow


def capture_window(temporary: str) -> ShellWindow:
    # Scanning can restore missing entries for games already wrapped in Steam.
    # Give the worker its own file for the lifetime of the capture.
    original = steam_game_settings_path()
    local = Path(temporary) / original.name
    if original.is_file():
        shutil.copyfile(original, local)
    sources = build_sources(steam_settings_path=local)
    with patch.object(game_library_panel, "build_sources", return_value=sources):
        return ShellWindow()


def select_game(app, window, title: str) -> LibraryGame:
    window.tabs.setCurrentIndex(LIBRARY_TAB)
    window.show()
    library = window.library_tab.library
    panel = library.panel
    panel.ensure_scanned()
    deadline = time.monotonic() + 30
    while panel._scan_active and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    if panel._scan_active or not panel._games:
        raise SystemExit("The installed game library did not finish loading.")
    panel.sort_combo.setCurrentIndex(panel.sort_combo.findData(SORT_RECENT))
    if title:
        game = next((g for g in panel._games if title.casefold() in g.name.casefold()), None)
        if game is None:
            raise SystemExit(f"Game not found: {title}")
    else:
        game = next((g for g in panel._games if g.launcher == "lutris"), panel._games[0])
    key = game_key(game)
    library.select_game(key)
    if library.selected_key() != key:
        raise SystemExit(f"Could not select {game.name}.")
    return game
