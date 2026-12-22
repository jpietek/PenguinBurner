"""Epic's per-game store uses the shared record and JSON format."""

from __future__ import annotations

from integrations.launchers.game_settings import GameSettingsStore

EPIC_GAME_SETTINGS_STORE = GameSettingsStore("epic-game-settings.json")
