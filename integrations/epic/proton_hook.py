# Managed by PenguinBurner: starts selected Epic games through its wrapper.
# Removed when the last Epic game is switched off in PenguinBurner.
"""Installed as ``user_settings.py`` in the Epic launcher's Proton builds.

Epic has no wrapper field, but Proton imports this file before starting a game.
For a game with a command in ``compat/penguin-burner.json`` it replaces the
process with ``<command> proton waitforexitandrun <game>``; the PID stays the
one Epic watches. Every other game continues unchanged, as does this one when
the wrapper is missing. Runs in Proton's interpreter: standard library only.
"""

import json
import os
import re
import shlex
import shutil
import sys

# Proton adds these to the game's environment.
user_settings: dict[str, str] = {}

_STARTED_ENV = "PENGUIN_BURNER_EPIC_HOOK"
# The launcher's PATH may lack the folder user installs put PENGUIN_BURNER in.
_PATH = os.pathsep.join(
    [os.environ.get("PATH", os.defpath), os.path.expanduser("~/.local/bin")]
)


def _command() -> list[str]:
    if sys.argv[1:2] != ["waitforexitandrun"]:  # Epic's own prefix work
        return []
    game_id = os.path.basename(os.environ["STEAM_COMPAT_DATA_PATH"].rstrip("/"))
    runtime = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(runtime, "..", "..", "penguin-burner.json")
    try:
        with open(path, encoding="utf-8") as handle:
            words = shlex.split(json.load(handle)["commands"].get(game_id, ""))
    except FileNotFoundError:
        return []
    # exec cannot be undone, so check the programs while Proton can still go on.
    program = [w for w in words if not re.match(r"[A-Za-z_]\w*=", w)][:1]
    wrappers = [w for w in words if os.path.basename(w) == "PENGUIN_BURNER"]
    for name in program + wrappers:
        if not shutil.which(name, path=_PATH):
            print(f"penguin-burner: {name!r} not found; starting without it", file=sys.stderr)
            return []
    return words


def _start() -> None:
    if os.environ.get(_STARTED_ENV):
        # GE-Proton 11 answers DXVK_NVAPI_VKREFLEX, which our wrapper sets, with
        # VK_IMPLICIT_LAYER_PATH; Vulkan then ignores VK_ADD_IMPLICIT_LAYER_PATH
        # and our overlay layer in it. Proton appends to a value set here.
        layers = os.environ.get("VK_ADD_IMPLICIT_LAYER_PATH", "")
        if layers and os.environ.get("DXVK_NVAPI_VKREFLEX", "0") != "0":
            user_settings["VK_IMPLICIT_LAYER_PATH"] = layers
        return
    words = _command()
    if words:
        # `env` applies any leading NAME=value words of the command.
        env = {**os.environ, "PATH": _PATH, _STARTED_ENV: "1"}
        os.execvpe("env", ["env", *words, *sys.argv], env)


_start()
