"""The native Epic Games Launcher: library, Proton hook, sessions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from integrations.epic import process
from integrations.epic.config_store import HOOK_FILENAME, HOOK_MARKER, read_commands
from integrations.epic.library import read_epic_games
from integrations.epic.library_source import EpicLibrarySource
from integrations.epic.manager import EpicIntegrationManager
from integrations.epic.paths import commands_path, epic_root
from integrations.launchers import wrapped_sessions

GAME = "e8bbb84b"
APP = f"ns:item:{GAME}"


def _record(tmp_path, *, game=GAME, **changes):
    """One line as launcher 0.139 writes it for a finished install."""
    directory = tmp_path / "Games" / game
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "Game.exe").touch()
    return {
        "installationId": f"install-{game}", "complete": True, "dir": str(directory),
        "platform": "Windows", "namespace": "ns", "itemId": "item",
        "artifactId": game, "launchExecutable": "Game.exe",
        "writtenAt": "2026-12-22T19:28:11Z", **changes,
    }


def _epic(tmp_path, *records, runtimes=("GE-Proton11-14",)):
    root = epic_root(tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    lines = [{"version": 1, "entries": 0}, *(records or (_record(tmp_path),))]
    (root / "installations.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    for name in runtimes:
        runtime = root / "compat/runtime" / name
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "proton").touch()
    return root


def _catalog(root, **item):
    path = root / "cache/prod/catalog-cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": {"item": {"item": item}}}), encoding="utf-8")


def _manager(tmp_path):
    manager = EpicIntegrationManager(home=tmp_path, settings_path=tmp_path / "pb.json")
    manager.refresh()
    return manager


def _hook(root, runtime="GE-Proton11-14"):
    return root / "compat/runtime" / runtime / HOOK_FILENAME


@pytest.fixture(autouse=True)
def no_wrapper_install(monkeypatch):
    monkeypatch.setattr(
        "integrations.launchers.installation.LauncherInstallation.ensure_integration",
        lambda self: None,
    )


# -- library ------------------------------------------------------------------


def test_library_joins_the_launchers_own_files(tmp_path):
    root = _epic(tmp_path)
    _catalog(root, title="Brotato", categories=[{"path": "games"}], mainGameItem=None)
    (root / "last-played.json").write_text(
        json.dumps({"account": {APP: "2026-12-22T19:28:49.583693725+00:00"}})
    )
    playtime = root / "cache/prod/account/account/playtime-cache.json"
    playtime.parent.mkdir(parents=True)
    playtime.write_text(json.dumps({"items": [{"artifactId": GAME, "totalTime": 7200}]}))

    (game,) = read_epic_games(tmp_path)

    assert (game.game_id, game.display_name, game.app_id) == (GAME, "Brotato", APP)
    assert game.playtime_hours == 2
    assert game.last_played == 1797967729
    assert game.installed_at == 1797967691


def test_library_survives_missing_caches_and_a_torn_last_line(tmp_path):
    root = _epic(tmp_path)
    with (root / "installations.jsonl").open("a") as handle:
        handle.write('{"installationId": "tw')

    (game,) = read_epic_games(tmp_path)

    assert game.display_name == GAME  # the install folder's name


def test_unfinished_removed_and_unsafe_records_are_not_games(tmp_path):
    gone = _record(tmp_path, game="gone")
    (tmp_path / "Games/gone/Game.exe").unlink()
    (tmp_path / "Games/gone").rmdir()
    _epic(
        tmp_path,
        _record(tmp_path, game="partial", complete=False),
        gone,
        _record(tmp_path, artifactId="../escape"),
    )
    assert read_epic_games(tmp_path) == ()


def test_a_windows_style_executable_path_is_understood(tmp_path):
    _epic(tmp_path, _record(tmp_path, launchExecutable="\\Bin\\Win64\\Game.exe"))
    (game,) = read_epic_games(tmp_path)
    assert game.executable == str(tmp_path / "Games" / GAME / "Bin/Win64/Game.exe")


def test_an_uninstalled_game_is_gone_even_when_files_remain(tmp_path):
    _epic(tmp_path, _record(tmp_path), {"installationId": f"install-{GAME}", "deleted": True})
    assert read_epic_games(tmp_path) == ()


@pytest.mark.parametrize("item", [
    {"title": "DLC", "mainGameItem": {"id": "base"}},
    {"title": "Unreal Engine", "categories": [{"path": "engines/ue"}]},
])
def test_add_ons_and_tools_are_not_games(tmp_path, item):
    _catalog(_epic(tmp_path), **item)
    assert read_epic_games(tmp_path) == ()


# -- enabling and the hook file -----------------------------------------------


def test_enabling_installs_the_hook_and_disabling_leaves_no_trace(tmp_path):
    root = _epic(tmp_path, runtimes=("GE-Proton10-34", "GE-Proton11-14"))
    before = sorted(root.rglob("*"))
    manager = _manager(tmp_path)

    assert manager.set_game_enabled(GAME, True).ok

    assert read_commands(tmp_path)[GAME].endswith(f"--pb-game-id=epic:{GAME}")
    for runtime in ("GE-Proton10-34", "GE-Proton11-14"):
        assert _hook(root, runtime).read_text().startswith(HOOK_MARKER)
    assert manager.set_game_enabled(GAME, False).ok
    assert sorted(root.rglob("*")) == before


def test_the_hook_stays_while_another_game_uses_it(tmp_path):
    root = _epic(tmp_path, _record(tmp_path), _record(tmp_path, game="other"))
    manager = _manager(tmp_path)
    manager.set_game_enabled(GAME, True)
    manager.set_game_enabled("other", True)

    assert manager.set_game_enabled(GAME, False).ok

    assert set(read_commands(tmp_path)) == {"other"}
    assert _hook(root).is_file()


def test_a_users_own_command_is_kept_through_enable_and_disable(tmp_path):
    _epic(tmp_path)
    manager = _manager(tmp_path)
    assert manager.set_game_command(GAME, "DXVK_HUD=1 gamemoderun").ok

    assert manager.set_game_enabled(GAME, True).ok
    assert read_commands(tmp_path)[GAME].startswith("DXVK_HUD=1 gamemoderun ")
    assert manager.set_game_enabled(GAME, False).ok

    assert read_commands(tmp_path) == {GAME: "DXVK_HUD=1 gamemoderun"}


def test_refresh_restores_the_hook_after_a_proton_update(tmp_path):
    root = _epic(tmp_path)
    manager = _manager(tmp_path)
    manager.set_game_enabled(GAME, True)
    _epic(tmp_path, runtimes=("GE-Proton12-1",))
    assert not _hook(root, "GE-Proton12-1").exists()

    manager.refresh()

    assert _hook(root, "GE-Proton12-1").is_file()


def test_refresh_writes_nothing_when_no_game_is_enabled(tmp_path):
    root = _epic(tmp_path)
    before = sorted(root.rglob("*"))
    _manager(tmp_path)
    assert sorted(root.rglob("*")) == before


@pytest.mark.parametrize("case, words", [
    ("no-proton", "has not downloaded Proton"),
    ("egl-umu", "egl-umu"),
    ("foreign", "left alone"),
    ("corrupt", "cannot read"),
])
def test_an_unusable_setup_is_refused_and_not_saved(tmp_path, case, words):
    root = _epic(tmp_path, runtimes=() if case == "no-proton" else ("GE-Proton11-14",))
    if case == "egl-umu":
        (root / "compat/runtime/GE-Proton11-14/.egl-umu-stub").touch()
    if case == "foreign":
        _hook(root).write_text("user_settings = {'DXVK_HUD': '1'}\n")
    if case == "corrupt":
        commands_path(tmp_path).write_text("{")
    manager = _manager(tmp_path)

    result = manager.set_game_enabled(GAME, True)

    assert not result.ok and words in result.message
    assert not (tmp_path / "pb.json").exists()
    if case == "foreign":
        assert "DXVK_HUD" in _hook(root).read_text()
    if case == "corrupt":
        assert commands_path(tmp_path).read_text() == "{"


def test_a_native_game_cannot_be_wrapped(tmp_path):
    _epic(tmp_path, _record(tmp_path, platform="Linux"))
    result = _manager(tmp_path).set_game_enabled(GAME, True)
    assert not result.ok and "Proton" in result.message


# -- the hook, run as Proton runs it ------------------------------------------


@pytest.fixture
def run_proton(tmp_path):
    """A stand-in for Proton that imports the installed hook as Proton does."""
    root = _epic(tmp_path)
    proton = root / "compat/runtime/GE-Proton11-14/proton"
    proton.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "try:\n    import user_settings\n    print('settings', user_settings.user_settings)\n"
        "except Exception as error:\n    print('error', error)\n"
        "print('proton', os.getpid(), os.environ.get('SEEN', ''), *sys.argv[1:])\n"
    )
    proton.chmod(0o755)
    binaries = tmp_path / "bin"
    binaries.mkdir()
    wrapper = binaries / "PENGUIN_BURNER"
    wrapper.write_text(
        '#!/bin/sh\necho "wrapper $$ $1 $2"\nshift 2\nSEEN="$EXTRA" exec "$@"\n'
    )
    wrapper.chmod(0o755)
    _manager(tmp_path).set_game_enabled(GAME, True)

    # Only what `env` and the scripts need: a real install must not be found.
    system = tmp_path / "system"
    system.mkdir()
    for name in ("env", "sh"):
        (system / name).symlink_to(f"/usr/bin/{name}")

    def run(verb="waitforexitandrun", *, game=GAME, path=f"{binaries}:{system}"):
        env = {"PATH": path.format(system=system), "HOME": str(tmp_path), "STEAM_COMPAT_DATA_PATH": str(root / "compat/compatdata" / game)}
        child = subprocess.Popen(
            [str(proton), verb, "/games/Game.exe", "-arg=a b"],
            env=env, stdout=subprocess.PIPE, text=True,
        )
        output, _ = child.communicate(timeout=20)
        return child.pid, output.splitlines()

    return run


def test_the_hook_wraps_an_enabled_game_once_in_the_same_process(run_proton, tmp_path):
    commands = read_commands(tmp_path)
    commands[GAME] = "EXTRA=on " + commands[GAME]
    commands_path(tmp_path).write_text(json.dumps({"commands": commands}))

    pid, lines = run_proton()

    assert lines == [
        f"wrapper {pid} --pb-overlay=0 --pb-game-id=epic:{GAME}",
        "settings {}",
        f"proton {pid} on waitforexitandrun /games/Game.exe -arg=a b",
    ]


@pytest.mark.parametrize("change", [
    {"game": "other"}, {"verb": "run"}, {"path": "{system}"},
])
def test_the_hook_lets_everything_else_start_unchanged(run_proton, change):
    pid, lines = run_proton(**change)
    verb = change.get("verb", "waitforexitandrun")
    assert lines == ["settings {}", f"proton {pid}  {verb} /games/Game.exe -arg=a b"]


def test_the_hook_finds_a_user_install_outside_the_launchers_path(run_proton, tmp_path):
    user_bin = tmp_path / ".local/bin"
    user_bin.mkdir(parents=True)
    (tmp_path / "bin/PENGUIN_BURNER").rename(user_bin / "PENGUIN_BURNER")
    pid, lines = run_proton(path="{system}")
    assert lines[0].startswith(f"wrapper {pid} ")


def test_the_overlay_layer_survives_ge_protons_layer_path(run_proton, tmp_path):
    commands_path(tmp_path).write_text(json.dumps({"commands": {
        GAME: "VK_ADD_IMPLICIT_LAYER_PATH=/pb DXVK_NVAPI_VKREFLEX=1"
    }}))
    assert run_proton()[1][0] == "settings {'VK_IMPLICIT_LAYER_PATH': '/pb'}"


def test_a_damaged_command_file_does_not_stop_the_game(run_proton, tmp_path):
    commands_path(tmp_path).write_text("{")
    pid, lines = run_proton()
    assert lines[-1].startswith(f"proton {pid} ")


# -- running games ------------------------------------------------------------


def test_play_uses_epics_own_link(tmp_path, monkeypatch):
    from integrations.launchers import installation

    _epic(tmp_path)
    monkeypatch.setattr(installation, "native_command", lambda name: f"/usr/bin/{name}")
    started = []
    monkeypatch.setattr(process, "start_on_host", lambda argv: started.append(argv) or True)

    assert process.launch_epic_game(read_epic_games(tmp_path)[0], home=tmp_path)

    assert started == [[
        "/usr/bin/EpicGamesLauncher",
        f"com.epicgames.launcher://apps/ns%3Aitem%3A{GAME}?action=launch&silent=true",
    ]]


def test_an_unwrapped_game_is_seen_through_its_proton_process(tmp_path, monkeypatch):
    prefix = epic_root(tmp_path) / "compat/compatdata" / GAME
    script = tmp_path / "proton"
    script.write_text("import sys; print('ready', flush=True); sys.stdin.read()\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PENGUIN_BURNER")}
    children = [
        subprocess.Popen(
            [sys.executable, str(script), verb, "Game.exe"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, env={**env, "STEAM_COMPAT_DATA_PATH": str(prefix)},
        )
        for verb in ("waitforexitandrun", "run")
    ]
    monkeypatch.setattr(wrapped_sessions, "running_in_flatpak", lambda: False)
    try:
        for child in children:
            assert child.stdout is not None
            child.stdout.readline()
        sessions = process.probe_epic_sessions()
        assert sessions is not None
        assert sessions.external.get(GAME) == (children[0].pid,)
    finally:
        for child in children:
            child.communicate()


@pytest.mark.parametrize("wrapped", [True, False])
def test_stop_closes_the_prefix_only_for_our_own_sessions(tmp_path, monkeypatch, wrapped):
    root = _epic(tmp_path)
    server = root / "compat/runtime/GE-Proton11-14/files/bin/wineserver"
    server.parent.mkdir(parents=True)
    server.touch()
    source = EpicLibrarySource(home=tmp_path, settings_path=tmp_path / "pb.json")
    sessions = wrapped_sessions.LauncherSessions(
        **{"wrapped" if wrapped else "external": {GAME: (42,)}}
    )
    monkeypatch.setattr(source, "probe_sessions", lambda **kwargs: sessions)
    calls = []
    monkeypatch.setattr(
        process, "run_on_host",
        lambda argv, **kwargs: calls.append(argv) or SimpleNamespace(returncode=0),
    )

    ok, _message = source.stop(GAME)

    assert ok is wrapped
    prefix = root / "compat/compatdata" / GAME / "pfx"
    assert calls == ([["env", f"WINEPREFIX={prefix}", str(server), "-k"]] if wrapped else [])
