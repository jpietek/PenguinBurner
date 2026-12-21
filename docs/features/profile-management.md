# Profile Management

Use **Profiles** to apply, verify, edit, export, and organize saved curves.
Assign tiers here, then choose **Adaptive** and its target FPS for each game
in [Game Library](game-library.md).

![Stored undervolt profiles](../assets/profiles-management.png)

## The table

Select one profile to preview its saved voltage/frequency and fan curves.
The dashed line shows the stock curve. The marker shows the saved target.
Selecting a row leaves the GPU unchanged. Click **Hide curves** to make more
room for the table or **Show curves** to bring the preview back.

Click a measurement heading to sort, drag a column edge to resize it, or
right-click a heading to choose columns such as **Source**. On a single GPU,
the toolbar names the card when all rows belong to it. Profiles keep their GPU
UUID even if the driver changes the card's index.

**Power** shows measured watts and the percentage above or below the GPU’s
factory power limit. Green values are below that limit. The percentage uses
the power cap as its reference, so it cannot tell you how much power you saved
against a stock benchmark. If the limit is unavailable, only watts appear.
Hover over a measurement to compare it with its own scan baseline.

## Apply a profile

Select a row and click **Apply**. The button reads **Re-apply** for a running
profile. If an edit needs verification, click **Verify** first.

- **Apply on startup** saves the selected profile for boot the next time you
  click **Apply**. Hover over the checkbox to see the current startup profile.
  Unchecking it immediately clears that GPU's boot entry. With the box clear,
  **Apply** changes only the current session.
- **Silent fan curve** includes the saved fan curve when applying or exporting.
- **Restore defaults** returns the selected GPU to stock now and at boot.
- **Target GPU** selects a card and filters profiles on multi-GPU systems.
- **Main GPU** chooses which saved startup GPU owns monitoring after boot.

See [multi-GPU profiles](profile-multi-gpu.md) for legacy profiles, missing
cards, and which GPU receives active monitoring.

## Other actions

Select a row and use the toolbar or **More actions**. You can also right-click
the row.

| Action | Purpose |
| --- | --- |
| Edit V/F curve or Edit fan curve | Open the [curve editors](curve-editor.md). |
| Edit memory offset | Save a copy with a different memory clock offset. |
| Verify | Run stability verification again. |
| Export LACT | Export the curve as a LACT configuration. |
| Assign tier | Set Efficiency, Balanced, Performance, or None. |
| Delete | Remove the profile after confirmation. |

To delete several profiles together, **Ctrl-click** individual rows or
**Shift-click** to select a range. Click **Delete**, press the Delete key, or
right-click a selected row and choose **Delete N selected profiles**. One
confirmation covers the whole selection. Right-clicking an unselected row
selects only that profile.

The root daemon handles hardware writes. Verification runs as your regular user.

## LACT export

Click **Export LACT** next to **Import Afterburner** and choose one verified
NVIDIA profile and a writable folder. You can also right-click a row in
**Profiles** and choose **Export LACT** to preselect that profile. Enable
**Silent fan curve** first to include the saved fan settings.

<img src="../assets/export-lact.png" width="619" alt="Export LACT with a verified 925 mV Performance curve and an example folder">

The file contains the selected curve. Adaptive switching between tiers
stays in PenguinBurner.

PenguinBurner reads the first GPU ID from the folder's `config.yaml`
or, if needed, from `/etc/lact/config.yaml`. The export replaces the folder's
`config.yaml`, so back up any existing file first.

The export uses LACT's version 7 format. Each point in `nvidia_gpu_vf_curve`
stores a signed `clockspeed_offset` in MHz and a voltage in mV. Check the GPU
ID and make sure your account belongs to `daemon.admin_group`. PenguinBurner
selects `wheel` first, then `sudo`. If neither exists, set the group manually
before installing the file.

To switch GPU control to LACT, first stop PenguinBurner from managing that GPU.
Back up the system LACT configuration, then run these commands from the export
folder.

```bash
sudo install -m 0644 config.yaml /etc/lact/config.yaml
sudo systemctl restart lactd
```

## Suspend/resume

An active runtime detects resume, waits for the driver to settle, and restores
its profile, power limit, clock ceiling, and fan settings. The daemon logs
`event=resume-reverify-complete` on success, or `event=resume-reverify-gave-up`
if initial recovery fails; normal drift checks continue afterward.

A deliberately stopped runtime cannot restore settings after sleep. Reapply the
profile in that case. Laptop runtime power management is covered separately in
[deep sleep](deep-sleep.md).

## Where profiles live

Profiles are stored in `auto-uv-profiles/` under PenguinBurner's user config
directory. This includes verified results and user-edited curves.
