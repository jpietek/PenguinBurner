"""Epic's library adapter; settings writes belong to EpicIntegrationManager."""

from __future__ import annotations

from pathlib import Path

from integrations.launchers.library_source import WrapperLibrarySource
from integrations.launchers.wrapper_manager import LauncherGameRow

from .config_store import restore_hook
from .manager import EpicIntegrationManager
from .paths import epic_root, installations_path
from .process import (
    epic_available,
    launch_epic_game,
    probe_epic_sessions,
    stop_epic_game,
)


class EpicLibrarySource(WrapperLibrarySource):
    launcher_id = "epic"
    display_name = "Epic Games"
    icon_asset = "tab-epic.png"
    desktop_icon_names = ("EpicGamesLauncher",)

    command_field_key = "command"
    command_field_subtitle = "Command PenguinBurner puts in front of the game's Proton"

    def watch_paths(self) -> tuple[Path, ...]:
        root = epic_root(self._home)
        return (installations_path(self._home), root / "last-played.json",
                root / "compat" / "runtime")

    def build_manager(self, *, home, settings_path) -> EpicIntegrationManager:
        return EpicIntegrationManager(home=home, settings_path=settings_path)

    def probe_can_launch(self) -> bool:
        return epic_available(self._home)

    def _launch_game(self, row: LauncherGameRow) -> bool:
        # The launcher may have updated Proton since the last scan.
        restore_hook(self._home)
        return launch_epic_game(row.game, home=self._home)

    def stop(self, game_id: str) -> tuple[bool, str]:
        running = self._running_sessions()
        # Same authority as every launcher: only games our wrapper started.
        wrapped = running is not None and running.wrapped.get(game_id)
        if wrapped and stop_epic_game(game_id, home=self._home):
            return True, "stopping…"
        return super().stop(game_id)

    def probe_sessions(self, *, known_pids=()):
        return probe_epic_sessions(known_pids=known_pids)
