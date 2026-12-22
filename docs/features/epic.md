# Epic Games Launcher in Game Library

[Game Library](game-library.md) lists the Windows games installed with Epic's own
**native Linux launcher** (Preview). Enable **Wrap this game**, select a mode, and
use **Play** or start the game from the Epic launcher as usual.

Epic games installed through Heroic are listed under [Heroic](heroic.md) instead.

## Setup

1. Install a game in the Epic Games Launcher and start it once. The launcher
   downloads its Proton build on the first start.
2. In PenguinBurner, open **Game Library** and press **Rescan** if the game is
   missing.
3. Select the game and enable **Wrap this game**.

See [per-game settings](game-library.md#per-game-settings) for profiles,
Adaptive targets, GPU selection and overlay controls.

## How games are wrapped

The Epic launcher has no setting for a wrapper command. PenguinBurner uses
Proton's own `user_settings.py` instead: it adds that file to the launcher's
Proton builds, and the file starts the games you enabled through
`PENGUIN_BURNER`. Files installed by Epic are not modified, and other games start
as before. If the wrapper is missing, the game starts without it.

The file is added when you enable the first game and removed when you disable the
last one. The **Command** field shows the command used for the selected game;
you can add your own variables or wrappers in front, for example
`DXVK_HUD=fps gamemoderun PENGUIN_BURNER …`.

**After the launcher updates Proton**, open PenguinBurner or use its **Play**
button once. Updates replace the Proton build together with our file, and
PenguinBurner puts it back. Until then, games started from the Epic launcher run
unwrapped.

## Limits

- Only the native launcher is supported. The unofficial Flatpak and setups using
  [egl-umu](https://github.com/Open-Wine-Components/egl-umu) replace the Proton
  script our file depends on.
- The launcher chooses the Proton version; it cannot be changed here.
- Native Linux games cannot be wrapped.
- Games are listed without cover art.
- The overlay and Adaptive need Vulkan, including DXVK and vkd3d-proton. Windows
  games that use OpenGL, such as Brotato, start normally but show no overlay. Use
  a fixed profile for them.

## Troubleshooting

- **"has not downloaded Proton yet":** start any Windows game in the Epic launcher
  once, then enable the game again.
- **"is not PenguinBurner's; it was left alone":** the Proton build already has a
  `user_settings.py` that you or another tool added. Move it away to use
  PenguinBurner.
- **Running**, greyed out: the game was started without the wrapper. Close it,
  then use **Play**.

Per-game preferences are stored in
`~/.config/PenguinBurner/epic-game-settings.json`. The commands are in
`~/.local/share/com.epicgames.eglv2/compat/penguin-burner.json`.
