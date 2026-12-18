# voxtype-mouse

Hold a mouse button → speak → release: dictation with
[Voxtype](https://voxtype.io). It only triggers in the windows you choose (by
default Claude Code / OpenCode terminals); everywhere else the buttons keep
their normal function. Made for KDE Plasma 6 (Wayland).

## Install

```bash
makepkg -si
systemctl --user enable --now voxtype-mouse
```

Nothing else to set up: mice are found automatically and the service loads
its KWin script itself. By default the two side buttons (back/forward)
dictate.

## Settings

The default settings are in `/usr/share/voxtype-mouse/config.toml`, where
every option is explained. To change them, copy it to
`~/.config/voxtype-mouse/config.toml`. The file is re-read on every button
press; no restart needed.

- **`[[button]]`:** which buttons dictate (`BTN_SIDE`, `BTN_MIDDLE`…),
  `mode = "hold"` (hold down) or `"toggle"` (click to start, click to stop),
  and extra arguments for voxtype (`args = ["--auto-submit"]`).
- **`[[rule]]`:** in which windows: `class_regex` (KWin resourceClass) AND
  `caption_regex` (title) must match; optional `args`
  (e.g. `["--profile", "code"]`).
- **`mouse`:** only read mice whose name matches.
- **`release_delay_ms`:** keep recording this long after the release (if the
  last words get cut off).
- **Cancel:** pressing another configured button while recording throws the
  recording away.

If the settings file is broken or a voxtype command fails, a desktop
notification appears (the same settings error is shown once).

## Commands

```bash
voxtype-mouse learn    # press a button; it is added to the settings as [[button]]
voxtype-mouse window   # switch to a window within 3 s; class/title and whether it dictates
```

## How it works

```
kwin.js ──D-Bus──▶ voxtype-mouse ◀──evdev (read-only)── mouse
                        │
                        └─▶ voxtype record start / stop
```

- **The mouse is not grabbed.** The service only listens; mouse events always
  go straight to the desktop, so the mouse feels the same. It asks the kernel
  for button events only (`EVIOCSMASK`), so moving the mouse doesn't wake it.
- **The cost:** the side button is not swallowed, so the target window gets
  the back/forward click too. Konsole ignores these buttons; if you add a rule
  for something like a browser, the page goes back while you dictate.
- **Active window:** Wayland doesn't let other programs ask for it, so on
  startup the service loads `kwin.js` into KWin; the script reports focus and
  title changes over D-Bus. The script is unloaded when the service stops.
- **Permissions:** the package installs a udev rule that lets the seat user
  read mouse (not keyboard) event devices.

## Troubleshooting

```bash
journalctl --user -u voxtype-mouse -f     # which mice are read, errors
dbus-run-session python3 test.py voxtype-mouse.py
```

Mice plugged in or removed later are picked up without a restart.
