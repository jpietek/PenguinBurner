"""Where the native Epic Games Launcher keeps its library and Proton runtimes."""

from __future__ import annotations

from pathlib import Path

from integrations.launchers.host_paths import host_data_home
from integrations.launchers.installation import LauncherInstallation

EPIC_DIRNAME = "com.epicgames.eglv2"
EPIC_COMMAND = "EpicGamesLauncher"


def epic_installation(home: Path | None = None) -> LauncherInstallation:
    """Native only: the unofficial Flatpak starts games through egl-umu, which
    replaces the Proton script our launch hook depends on."""
    return LauncherInstallation(
        EPIC_COMMAND, "", host_data_home(home) / EPIC_DIRNAME, home=home
    )


def epic_root(home: Path | None = None) -> Path:
    return epic_installation(home).root


def installations_path(home: Path | None = None) -> Path:
    return epic_root(home) / "installations.jsonl"


def commands_path(home: Path | None = None) -> Path:
    """Our per-game commands. Beside the runtimes, not in one: the launcher
    replaces runtimes when it updates Proton."""
    return epic_root(home) / "compat" / "penguin-burner.json"


def runtime_dirs(home: Path | None = None) -> tuple[Path, ...]:
    """Every Proton build the launcher has downloaded."""
    root = epic_root(home) / "compat" / "runtime"
    return tuple(sorted(script.parent for script in root.glob("*/proton")))
