"""Epic process control: start a game, see what runs.

The launcher's own link starts a game exactly as its Play button does. A game
running without our wrapper is recognised by the Proton process Epic started
for it, which lives until the game exits.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from integrations.launchers.host_process import run_on_host, start_on_host
from integrations.launchers.wrapped_sessions import (
    LauncherSessions,
    running_wrapped_sessions,
)

from .library import InstalledEpicGame
from .paths import epic_installation, epic_root, runtime_dirs

# Only the Proton script itself: Wine's helpers inherit its environment and may
# outlive the game.
_EXTERNAL_PROBE = """
def external_game_id(proc, env, stat):
    prefix = Path(os.fsdecode(env.get(b'STEAM_COMPAT_DATA_PATH', b'')))
    if prefix.parts[-4:-1] != ('com.epicgames.eglv2', 'compat', 'compatdata'):
        return ''
    args = (proc / 'cmdline').read_bytes().split(b'\\0')
    if b'waitforexitandrun' in args and args[args.index(b'waitforexitandrun') - 1].endswith(b'/proton'):
        return prefix.name
    return ''
"""


def epic_available(home: Path | None = None) -> bool:
    return epic_installation(home).command() is not None


def launch_command(game: InstalledEpicGame, *, home: Path | None = None) -> list[str] | None:
    link = f"com.epicgames.launcher://apps/{quote(game.app_id, safe='')}?action=launch&silent=true"
    return epic_installation(home).command(link)


def launch_epic_game(game: InstalledEpicGame, *, home: Path | None = None) -> bool:
    """Ask the Epic launcher to start a game (detached)."""
    command = launch_command(game, home=home)
    return bool(command) and start_on_host(command)


def stop_epic_game(game_id: str, *, home: Path | None = None) -> bool:
    """End every Wine process of one game's prefix.

    Epic runs Proton without a container, so signalling the processes one by
    one can kill the Wine server first and strand the ones still waiting on it.
    """
    prefix = epic_root(home) / "compat" / "compatdata" / game_id / "pfx"
    for runtime in reversed(runtime_dirs(home)):
        server = runtime / "files" / "bin" / "wineserver"
        if server.is_file():
            result = run_on_host(
                ["env", f"WINEPREFIX={prefix}", str(server), "-k"], timeout=15.0
            )
            return result is not None and result.returncode == 0
    return False


def probe_epic_sessions(*, known_pids: tuple[int, ...] = ()) -> LauncherSessions | None:
    return running_wrapped_sessions(
        "epic", known_pids=known_pids, external_probe=_EXTERNAL_PROBE
    )
