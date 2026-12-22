# Game Library

Manage **Steam, Lutris, Heroic, Faugus and Epic Launcher** games in one list. Choose a GPU profile, Adaptive
FPS target, and overlay settings for each game, then launch it here or through
its usual launcher.

![Steam, Lutris, Heroic and Faugus games in Game Library](../assets/game-library-faugus.png)

## Setup

1. Open **Game Library** and let it discover installed games.
2. Select a game and enable **Wrap this game**.
3. Under **Saved Auto-UV mode**, choose **Adaptive**, **Efficiency**,
   **Balanced**, **Performance** or **Stock**.
4. Choose **Play**. The button changes to **Stop** once the session starts.

Steam may require a one-time library scan or restart before edits are available.
See [Steam setup](../steam.md), [Lutris setup](lutris.md),
[Heroic setup](heroic.md), [Faugus setup](faugus.md) or [Epic Games setup](epic.md).
Discovery reads the library; wrapping a game changes its launch command.

## Per-game settings

| Setting | Effect |
| --- | --- |
| Wrap this game | Add the PenguinBurner wrapper; disabling it restores the original launch command. |
| Graphics card | Choose the NVIDIA GPU to tune; shown only on multi-GPU systems. |
| Saved Auto-UV mode | Switch tiers with Adaptive, pin one tier, or use stock settings. |
| Per-game target | Override the system-wide Adaptive FPS target; off follows that target. |
| Overlay | Show the in-game HUD. Adaptive keeps required timing markers active when the HUD is hidden. |
| Capture telemetry | Record the game for [Perf Profile](game-perf-profile.md). Changes take effect on the next launch. |
| Command | View or edit the launch command, Lutris prefix, Heroic wrapper row, Faugus launch arguments, or the command PenguinBurner runs for an Epic game. |
| Compatibility tool | Choose the Wine/Proton version for a Windows game in Steam, Heroic, Lutris, or Faugus. Changes take effect on the next launch. |

The compatibility picker uses the launcher's available tools. **Heroic default**
and **Lutris default** remove the per-game override and restore inherited settings.
Install additional builds through the launcher's own version manager, then select
**Rescan** in Game Library. Lutris also offers its managed **GE-Proton (Latest)**
choice, which Lutris may download on launch. Native Linux games do not need a
compatibility tool. The Epic Games Launcher chooses its own Proton build, so its
games have no picker.

Close the launcher's game settings window before changing versions here, so its
cached settings cannot overwrite your choice. For Heroic, use **Play** in Game
Library afterward: it refreshes an idle launcher when the version changes.
Both native and Flatpak Heroic are supported; the Flatpak version lists tools
visible inside its sandbox. A missing tool remains visible as the saved selection
but cannot be newly selected.

Existing launch options, command prefixes and wrapper rows are preserved.
Wrapper and compatibility-tool changes apply on the next launch. Profile mode,
Adaptive FPS target and overlay visibility update live in confirmed wrapped
Steam, Lutris, Heroic, Faugus and Epic sessions. Changing the target GPU requires a
relaunch. Adaptive tier changes still wait for sustained frame-time headroom.

If a live update fails or cannot be confirmed, the preference stays saved for
the next launch and the status reports the problem. The overlay layer must
already be loaded to change its visibility live. Heroic's **Play** refreshes
saved launch settings, restarting an idle launcher when necessary.

## Library controls

The library opens sorted by **Recently played**, with the newest play activity
first and games without recorded play activity last. You can also sort by
launcher, name, most played, or recently installed. **Rescan** refreshes
discovery without clearing settings. Scans and bulk writes run in the background.

Use **Search games…** to find a title. **Filters** narrows the list by
**Launcher**, **Wrapper** and **Recording**. **Clear filters** resets the search
and all three menus.

The **All games** menu enables or disables wrapping, or shows or hides overlays
for enabled games across all five integrations, including native and Flatpak
launcher installations. Bulk enable preserves saved modes and overlay choices; new games default to overlay off.
Show skips games whose renderer cannot display the overlay. Other per-game
settings stay intact, and failures are reported while remaining games update.
Each action shows the affected count before confirmation. Overlay changes reach
already wrapped sessions live through the same handler.
The overlay layer must already be loaded; unconfirmed sessions require a relaunch.
The visibility override is shared by concurrently running overlays.

## Find a saved session

For a wrapped game using **Adaptive** or a fixed tier, leave **Capture telemetry**
on under **In game**. After you play, set **Filters → Recording** to **Recorded**
and select the game. Hover over **Perf Profile** beside **Play** for a summary
or click it to [inspect the frametime graph](game-perf-profile.md).

![Recording filter showing four games with saved sessions and the Perf Profile button next to Play](../assets/game-library-recorded.png)

## Games that start another launcher

With Battle.net (Blizzard), Ubisoft Connect, EA app or a similar client,
**the wrapper and overlay environment attach to the launcher first**. Its
games can inherit that environment. After quitting the game, **fully exit the
launcher too, including its tray process**, to end the session, return to
stopped/**Play**, and restore the standing profile. While the wrapped launcher
remains alive, PenguinBurner can still show **Stop** or **Running**.

An already-running client may bypass the new wrapper environment; exit it
before relaunching if the game's overlay or profile is missing. **Stop** can
terminate wrapped launcher processes as well as the game. A running process
alone does not prove that the game inherited the overlay. See
[Faugus game entries](faugus.md#battlenet-ubisoft-connect-ea-app-and-other-launchers).

## Runtime behavior

The wrapper asks `penguin-burnerd` to apply the game profile, then restores your
standing profile when the wrapped session ends. If the daemon is unavailable,
the game still launches. Only one game can own the daemon's active monitoring and
Adaptive engine at a time; concurrent games do not replace that owner.

Adaptive and fixed-tier game profiles preserve the target GPU's active fan
policy, including its silent fan curve. Changing the Adaptive FPS target during
a game also preserves that policy. **Stock** restores automatic fan control for
the game. Switching back from Stock restores the target GPU's standing fan
policy; exiting restores the standing profile and its fan settings.

Game status follows wrapper registration and kernel process-exit events for
Steam, Lutris, Heroic, Faugus and Epic. Opening Game Library during a game reconnects
to the current session snapshot. Launchers without complete notifications also receive
periodic recovery scans; a missed scan never proves that a game failed or that
PenguinBurner was absent.

The launch button changes from **Play** to **Starting…** while the launch is
pending, then to **Stop** once the game session is confirmed. **Starting…** stays until the
outcome holds for a few seconds, so a launcher client handing the launch
between processes does not flip the button. If nothing confirms the launch for
two minutes, or its status becomes unknown, the button returns to **Play** and
asks before attempting a possible second instance. A game running outside the
wrapper shows **Running** with the button disabled because PenguinBurner
cannot stop it. The button's tooltip reports any missing wrapper or
GPU-profile information. Wrapper registration confirms that the wrapper
started. Check the game window to confirm the HUD is visible.

If launch preparation fails before a request is sent, **Play** becomes available
again and other games remain launchable. A refused retry does not clear an earlier
launch whose status is still unknown. Errors after possible dispatch make
**Play** ask for confirmation before launching again.

If the daemon disconnects, the last known session is retained until recovery.
Reconnection only restores observation: it does not apply a skipped GPU profile
later. File-change notifications refresh library entries and saved settings;
background worker completion uses Qt signals. Bounded transport waits, reconnect
backoff, and periodic recovery scans remain; none is used to classify a launch
as failed or unwrapped.

For a diagnostic snapshot, run:

```bash
python -m runtime.daemon_client launcher-sessions
```

Fixed profiles work independently of the game's graphics API. Overlay and
Adaptive frame telemetry require Vulkan, including DXVK and vkd3d-proton.
Known native OpenGL games have those controls disabled; fixed profiles and
launching remain available.

See [Adaptive](adaptive-uv.md), [overlay controls](overlay.md), and
[latency and frame-generation FPS](latency-fg.md) for measurement details.
