"""Adapt the Epic library and our Proton hook to the shared wrapper manager.

Commands have one level, the game's own, and apply on the next launch."""

from __future__ import annotations

from pathlib import Path

from integrations.launchers.wrapper_manager import (
    SOURCE_GAME,
    CommandWrite,
    EffectiveCommand,
    WrapperManager,
)

from .config_store import (
    EpicConfigError,
    read_commands,
    restore_hook,
    write_command,
)
from .library import InstalledEpicGame, read_epic_games
from .paths import epic_installation, installations_path
from .settings import EPIC_GAME_SETTINGS_STORE


class EpicIntegrationManager(WrapperManager):
    launcher_id = "epic"
    display_name = "Epic Games"

    def __init__(
        self,
        *,
        home: Path | None = None,
        settings_path: str | Path | None = None,
    ):
        super().__init__(EPIC_GAME_SETTINGS_STORE, settings_path=settings_path)
        self._home = home

    @property
    def installation(self):
        return epic_installation(self._home)

    @property
    def available(self) -> bool:
        return installations_path(self._home).is_file()

    def read_games(self) -> tuple[InstalledEpicGame, ...]:
        restore_hook(self._home)
        return read_epic_games(self._home)

    def read_effective(self, game: InstalledEpicGame) -> EffectiveCommand:
        try:
            command = read_commands(self._home).get(game.game_id, "")
        except EpicConfigError:
            command = ""
        return EffectiveCommand(command, SOURCE_GAME if command else "")

    def write_block(self, game: InstalledEpicGame) -> str:
        if not game.ready:
            return f"{game.display_name} does not run through Proton, so it cannot be wrapped."
        return ""

    def write_command(
        self, game: InstalledEpicGame, command: str | None
    ) -> CommandWrite:
        return write_command(game.game_id, command, self._home)
