# voxtype-mouse

Hold a mouse button → speak → release: dictation with
[Voxtype](https://voxtype.io). It only triggers in the windows you choose (by
default Claude Code / OpenCode terminals); everywhere else the buttons keep
their normal function. Works on KDE Plasma 6, Hyprland and Sway (GNOME is not
supported: finding the active window needs a Shell extension).

## Install

```bash
makepkg -si
systemctl --user enable --now voxtype-mouse
```

Nothing else to set up: mice are found automatically and on KDE the service
loads its KWin script itself. On Hyprland/Sway the service must see the
compositor's environment variable (`HYPRLAND_INSTANCE_SIGNATURE` /
`SWAYSOCK`); uwsm does this itself, otherwise run
`systemctl --user import-environment HYPRLAND_INSTANCE_SIGNATURE SWAYSOCK`
and then `systemctl --user start voxtype-mouse` at compositor startup
(without uwsm `graphical-session.target` is never reached, so the service
doesn't start by itself). By default the two side buttons (back/forward)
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
- **`swallow = true` (on a rule):** in that window the dictation button never
  reaches the application (e.g. a browser doesn't go back while you dictate).
  See "Swallowing the button" below.
- **`mouse`:** only read mice whose name matches.
- **`release_delay_ms`:** keep recording this long after the release (if the
  last words get cut off).
- **Cancel:** pressing another configured button while recording throws the
  recording away.

If the settings file is broken or a voxtype command fails, a desktop
notification appears (the same settings error is shown once).

## Tray icon

The icon stays in the tray's hidden section (voxtype's own icon shows
recording); it only shows up in the panel while paused. From its menu:
pause/resume (middle click does it too) and **edit settings**. If you don't
want it, set `tray = false` and restart the service.

## Commands

```bash
voxtype-mouse learn    # press a button; it is added to the settings as [[button]]
voxtype-mouse window   # switch to a window within 3 s; class/title and whether it dictates
voxtype-mouse toggle   # start/stop dictation in the focused window (if a rule matches)
```

**Keyboard shortcut:** System Settings → Keyboard → Shortcuts → Add New →
Command or Script → `voxtype-mouse toggle`, then assign a key. Press once to
start, again to stop; it only works in the windows of your rules.
voxtype-mouse doesn't read the keyboard, KDE runs the shortcut.

## How it works

```
kwin.js ──D-Bus──▶ voxtype-mouse ◀──evdev (read-only)── mouse
                        │
                        └─▶ voxtype record start / stop
```

- **The mouse is not grabbed.** The service only listens; mouse events always
  go straight to the desktop, so the mouse feels the same. It asks the kernel
  for button events only (`EVIOCSMASK`), so moving the mouse doesn't wake it.
- **The cost:** by default the button is not swallowed, so the target window
  gets the click too. Konsole ignores the side buttons, so in a terminal there
  is no side effect.
- **Swallowing the button (`swallow = true`):** while such a window is
  focused the mouse is grabbed; every event except the dictation buttons is
  passed on through a virtual mouse with the real one's name and
  vendor/product IDs, so KDE's settings for that mouse (acceleration etc.)
  still apply. It is released when the focus leaves. The switch only happens
  while no button is down, so no button gets stuck. It needs access to
  `/dev/uinput` (present if KDE Connect or Steam is installed); without it a
  notification appears and the button is not swallowed.
- **Active window:** KDE doesn't let other programs ask for it, so on
  startup the service loads `kwin.js` into KWin; the script reports focus and
  title changes over D-Bus and is unloaded when the service stops. On
  Hyprland it is read from the event socket (`activewindow`), on Sway from
  i3 IPC (`window` events).
- **Permissions:** the package installs a udev rule that lets the seat user
  read mouse (not keyboard) event devices.
- **Rules are not a security boundary:** a web page or a remote shell can
  change a window title too, and any program in the session can trigger
  dictation over D-Bus. Rules are only a convenience.

## Troubleshooting

```bash
journalctl --user -u voxtype-mouse -f     # which mice are read, errors
dbus-run-session python3 test.py voxtype-mouse.py
```

Mice plugged in or removed later are picked up without a restart.
