# Curve Editors

> Feature guide — see the [README](../../README.md) for the project overview.

Select a row in [Profiles](profile-management.md). Use **Edit V/F curve** or
**Edit fan curve** in the toolbar or the row's right-click menu. Both editors
support keyboard control.

## VF curve editor

![VF curve editor](../assets/vf-curve-editor.png)

Tune the GPU clock at each voltage bin. Three traces are drawn:

- **Reference** — the stock/default curve.
- **Edited draft** — your in-progress changes.
- **Before edit** — the curve as it was when you opened the editor.

Pick a bin (e.g. `885 mV / 2895 MHz`), drag or use arrow keys to move it.
Edits must be **verified before they can be applied** — the status bar shows the
selected bin and verification state.

## Fan curve editor

![Fan curve editor](../assets/fan-curve-editor.png)

Tune fan % against temperature with the same draft / before-edit / measured
traces. Measured points show your card's real behavior so you can shape a curve
around it.

## Editor keys

Use **+** beside **Keys** to open the shortcut list on the plot. Click
**−** to collapse it again.

| Key | Action |
| --- | --- |
| Click | Select point |
| Ctrl+Click | Add point |
| Drag / Arrows | Move point |
| Left / Right | Adjust temperature or voltage |
| Up / Down | Adjust fan speed / clock |
| Shift+Right | Select the V/F range to the right |
| Ctrl+L | Flatten the V/F curve from the selected point |
| Tab / Shift+Tab | Next / previous point |
| Ctrl+Z / Ctrl+Y | Undo / redo |

Use **Undo**, **Redo** or **Revert** to revise an edit. Choose **Save** to
keep the changes or **Cancel** to close the editor.
