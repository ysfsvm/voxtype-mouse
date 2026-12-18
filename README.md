# voxtype-mouse

Hold a mouse side button → speak → release: dictation with
[Voxtype](https://voxtype.io). It only triggers in the windows you choose (by
default Claude Code / OpenCode terminals); everywhere else the side buttons
stay plain back/forward. Made for KDE Plasma 6 (Wayland).

## Install

```bash
makepkg -si
systemctl --user enable --now voxtype-mouse
```

Nothing else to set up: mice with side buttons are found automatically and
the service loads its KWin script itself.

## Target windows

The default rules are in `/usr/share/voxtype-mouse/rules.toml`. To change
them, copy it to `~/.config/voxtype-mouse/rules.toml`. In each rule both
`class_regex` (KWin resourceClass) AND `caption_regex` (window title) must
match. The file is re-read on every button press; no restart needed.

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

A mouse plugged in later is picked up when the service restarts
(`systemctl --user restart voxtype-mouse`).
