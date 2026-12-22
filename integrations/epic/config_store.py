"""Keep one launch command per Epic game, and the Proton hook that runs it.

The Epic launcher has no wrapper setting. The commands live in a file of our
own, and ``proton_hook`` -- copied into each of the launcher's Proton builds as
``user_settings.py`` -- applies them. Nothing Epic wrote is modified, and both
files are removed with the last command.
"""

from __future__ import annotations

import json
from pathlib import Path

from common.atomic_write import atomic_write_json, atomic_write_text
from integrations.launchers.wrapper_manager import CommandWrite

from .paths import commands_path, runtime_dirs

HOOK_FILENAME = "user_settings.py"
HOOK_MARKER = "# Managed by PenguinBurner"
_HOOK_SOURCE = Path(__file__).with_name("proton_hook.py")
#: What egl-umu leaves in a runtime whose ``proton`` it replaced.
_EGL_UMU_FILES = (".egl-umu-stub", "proton.ge-orig")


class EpicConfigError(RuntimeError):
    """The command file or a Proton build cannot be used as it stands."""


def read_commands(home: Path | None = None) -> dict[str, str]:
    path = commands_path(home)
    try:
        commands = json.loads(path.read_text(encoding="utf-8"))["commands"]
        return {str(game): str(command) for game, command in commands.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise EpicConfigError(f"cannot read {path}: {error}") from error


def write_command(
    game_id: str, command: str | None, home: Path | None = None
) -> CommandWrite:
    """Save one game's command; empty or None starts the game as Epic would."""
    try:
        commands = read_commands(home)
        if command:
            commands[game_id] = command
            # Hook first: a saved command that nothing runs would be a lie.
            install_hook(home)
        else:
            commands.pop(game_id, None)
        path = commands_path(home)
        if commands:
            atomic_write_json(path, {"commands": commands}, durable=True)
        else:
            path.unlink(missing_ok=True)
            remove_hook(home)
    except (EpicConfigError, OSError) as error:
        return CommandWrite(False, "", str(error))
    return CommandWrite(True, command or "")


def install_hook(home: Path | None = None) -> None:
    """Put the current hook in every Proton build; unchanged files are left."""
    runtimes = runtime_dirs(home)
    if not runtimes:
        raise EpicConfigError(
            "The Epic launcher has not downloaded Proton yet. Start any Windows "
            "game in it once, then try again."
        )
    source = _HOOK_SOURCE.read_text(encoding="utf-8")
    pending = []
    for runtime in runtimes:
        if any((runtime / name).exists() for name in _EGL_UMU_FILES):
            raise EpicConfigError(
                f"egl-umu replaces {runtime.name} in the Epic launcher; "
                "PenguinBurner cannot wrap games started through it."
            )
        hook = runtime / HOOK_FILENAME
        current = _read_hook(hook)
        if current is not None and not current.startswith(HOOK_MARKER):
            raise EpicConfigError(f"{hook} is not PenguinBurner's; it was left alone.")
        if current != source:
            pending.append(hook)
    for hook in pending:
        atomic_write_text(hook, source, durable=True)


def restore_hook(home: Path | None = None) -> None:
    """Re-add the hook a launcher Proton update dropped, for games the user
    already switched on. With none switched on, nothing is written."""
    try:
        if read_commands(home):
            install_hook(home)
    except (EpicConfigError, OSError):
        pass  # reported when the user next changes a game


def remove_hook(home: Path | None = None) -> None:
    for runtime in runtime_dirs(home):
        hook = runtime / HOOK_FILENAME
        if (_read_hook(hook) or "").startswith(HOOK_MARKER):
            hook.unlink(missing_ok=True)


def _read_hook(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
