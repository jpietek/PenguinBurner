"""Read the native Epic Games Launcher's installed games.

``installations.jsonl`` is a log: later records replace earlier ones, and a
download in progress is logged with ``complete: false``. Names, play time and
last-played dates come from separate files the launcher keeps for itself, so
each of them may be missing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from integrations.launchers.host_paths import safe_config_name

from .paths import epic_root, installations_path

_SECONDS_PER_HOUR = 3600.0


@dataclass(frozen=True)
class InstalledEpicGame:
    game_id: str  # Epic's artifactId; also names the game's Proton prefix
    name: str
    namespace: str
    item_id: str
    platform: str
    install_path: str
    executable: str
    installed_at: int = 0
    last_played: int = 0
    playtime_seconds: int = 0
    art_path: Path | None = None

    @property
    def app_id(self) -> str:
        """The three-part id Epic's own launch links and logs use."""
        return f"{self.namespace}:{self.item_id}:{self.game_id}"

    @property
    def is_native(self) -> bool:
        return self.platform != "Windows"

    @property
    def ready(self) -> bool:
        """Only Windows games start through Proton, where our hook is."""
        return not self.is_native

    @property
    def display_name(self) -> str:
        return self.name or self.game_id

    @property
    def runner_label(self) -> str:
        return self.platform if self.is_native else "Proton"

    @property
    def playtime_hours(self) -> float:
        return self.playtime_seconds / _SECONDS_PER_HOUR


def read_epic_games(home: Path | None = None) -> tuple[InstalledEpicGame, ...]:
    records = _installations(installations_path(home))
    if not records:
        return ()
    root = epic_root(home)
    cache = root / "cache" / "prod"
    catalog = _mapping(_read_json(cache / "catalog-cache.json").get("items"))
    last_played = _last_played(root / "last-played.json")
    playtime = _playtime(cache / "account")
    games = []
    for game_id, record in records.items():
        directory = Path(str(record.get("dir") or ""))
        executable = str(record.get("launchExecutable") or "").replace("\\", "/")
        # Files deleted outside the launcher leave their record behind.
        if not directory.is_absolute() or not directory.is_dir():
            continue
        item_id = str(record.get("itemId") or "")
        item = _mapping(_mapping(catalog.get(item_id)).get("item"))
        if not _is_game(item):
            continue
        app_id = f"{record.get('namespace')}:{item_id}:{game_id}"
        games.append(
            InstalledEpicGame(
                game_id=game_id,
                name=str(item.get("title") or directory.name),
                namespace=str(record.get("namespace") or ""),
                item_id=item_id,
                platform=str(record.get("platform") or ""),
                install_path=str(directory),
                executable=str(directory / executable.lstrip("/")),
                installed_at=_timestamp(record.get("writtenAt")),
                last_played=last_played.get(app_id, 0),
                playtime_seconds=playtime.get(game_id, 0),
            )
        )
    return tuple(games)


def _installations(path: Path) -> dict[str, dict]:
    """The newest finished record of each installed game, by artifact id."""
    installed: dict[str, dict] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue  # the launcher may be appending this line right now
        if not isinstance(record, dict):
            continue
        key = str(record.get("installationId") or "")
        if record.get("deleted"):
            installed.pop(key, None)
        elif record.get("complete") is True:
            installed[key] = record
    return {
        game_id: record
        for record in installed.values()
        if (game_id := safe_config_name(str(record.get("artifactId") or "")))
    }


def _is_game(item: dict) -> bool:
    """Drop add-ons and Unreal tools; an item the cache lacks is kept."""
    if item.get("mainGameItem"):
        return False
    paths = [
        str(category.get("path") or "")
        for category in item.get("categories") or ()
        if isinstance(category, dict)
    ]
    return not paths or any(path.split("/")[0] == "games" for path in paths)


def _last_played(path: Path) -> dict[str, int]:
    """Newest start of each game across the accounts used on this machine."""
    newest: dict[str, int] = {}
    for games in _read_json(path).values():
        for app_id, value in _mapping(games).items():
            newest[app_id] = max(newest.get(app_id, 0), _timestamp(value))
    return newest


def _playtime(accounts: Path) -> dict[str, int]:
    seconds: dict[str, int] = {}
    for path in accounts.glob("*/playtime-cache.json"):
        items = _read_json(path).get("items")
        for item in items if isinstance(items, list) else ():
            total = _mapping(item).get("totalTime")
            if isinstance(total, int):
                game_id = str(item.get("artifactId") or "")
                seconds[game_id] = seconds.get(game_id, 0) + total
    return seconds


def _read_json(path: Path) -> dict:
    try:
        return _mapping(json.loads(path.read_text(encoding="utf-8", errors="replace")))
    except (OSError, ValueError):
        return {}


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _timestamp(value: object) -> int:
    try:
        return max(int(datetime.fromisoformat(str(value)).timestamp()), 0)
    except (ValueError, OverflowError, OSError):
        return 0
