#!/usr/bin/python3
"""Hold a mouse side button to dictate with Voxtype, only in chosen windows.

Mice are listened to passively (no grab), so the buttons keep their normal
back/forward function and pointer feel is untouched. In a window matching
rules.toml: press -> `voxtype record start`, release -> `voxtype record stop`.
The focused window is reported over D-Bus by kwin.js, which we load into KWin.
"""
import ctypes
import fcntl
import os
import re
import signal
import struct
import subprocess
import sys
import tomllib

import dbus
import dbus.mainloop.glib
import dbus.service
import evdev
from evdev import ecodes
from gi.repository import GLib, GLibUnix

NAME = "voxtype-mouse"
DATA = "/usr/share/voxtype-mouse"
USER_RULES = os.path.join(GLib.get_user_config_dir(), NAME, "rules.toml")
SIDE_BUTTONS = {ecodes.BTN_SIDE, ecodes.BTN_EXTRA}
EVIOCSMASK = 0x40104593  # _IOW('E', 0x93, struct input_mask), linux/input.h

active = ("", "")  # (resourceClass, caption) of the focused window
held = set()  # (device path, button) currently held for dictation
mice = []


class ActiveWindow(dbus.service.Object):
    @dbus.service.method("org.voxtype.ActiveWindow", in_signature="ss")
    def Update(self, caption, resource_class):
        global active
        active = (str(resource_class), str(caption))


def kwin_scripting():
    return dbus.Interface(bus.get_object("org.kde.KWin", "/Scripting"), "org.kde.kwin.Scripting")


def load_kwin_script(owner):
    """Runs now and whenever KWin (re)starts; the script reports the current window on load."""
    if owner:
        kwin = kwin_scripting()
        kwin.unloadScript(NAME)  # left over from a previous run of ours
        kwin.loadScript(f"{DATA}/kwin.js", NAME, signature="ss")  # overloaded method
        kwin.start()


def is_target():
    cls, caption = active
    path = USER_RULES if os.path.exists(USER_RULES) else f"{DATA}/rules.toml"
    try:
        with open(path, "rb") as f:  # re-read each press: edits apply live
            rules = tomllib.load(f)["rule"]
        return any(
            re.search(r["class_regex"], cls, re.I) and re.search(r["caption_regex"], caption, re.I)
            for r in rules
        )
    except (OSError, KeyError, TypeError, ValueError, re.error) as exc:
        print(f"{path}: {exc!r}")
        return False


def voxtype(action):
    try:
        # Use the exact binary the running daemon was started from: /usr/bin/voxtype
        # may point at a different build variant (voxtype-bin ships several).
        pid = subprocess.run(
            ["systemctl", "--user", "show", "voxtype.service", "-p", "MainPID", "--value"],
            capture_output=True, text=True, timeout=3,
        ).stdout.strip()
        exe = os.readlink(f"/proc/{pid}/exe") if pid not in ("", "0") else "voxtype"
        subprocess.run([exe, "record", action], timeout=3, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"voxtype record {action}: {exc}")


def open_mice():
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:  # not ours to read (keyboards etc.)
            continue
        if not SIDE_BUTTONS & set(dev.capabilities().get(ecodes.EV_KEY, [])):
            dev.close()
            continue
        # Have the kernel drop motion/wheel/scancode events for this reader only,
        # so we wake on button clicks instead of ~1000x/s while the mouse moves.
        no_codes = ctypes.create_string_buffer(8)
        for ev_type in (ecodes.EV_REL, ecodes.EV_MSC):
            mask = struct.pack("IIQ", ev_type, len(no_codes), ctypes.addressof(no_codes))
            fcntl.ioctl(dev.fd, EVIOCSMASK, mask)
        GLib.io_add_watch(dev.fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN, on_input, dev)
        mice.append(dev)
        print(f"listening to {dev.name} ({dev.path})")


def on_input(_fd, _condition, dev):
    try:
        events = list(dev.read())
    except OSError:  # unplugged; exit and let systemd restart us to rescan
        loop.quit()
        return False
    for ev in events:
        if ev.type != ecodes.EV_KEY or ev.code not in SIDE_BUTTONS:
            continue
        key = (dev.path, ev.code)
        if ev.value == 1 and is_target():
            if not held:
                voxtype("start")
            held.add(key)
        elif ev.value == 0 and key in held:
            held.discard(key)
            if not held:
                voxtype("stop")
    return True


dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
bus = dbus.SessionBus()
bus_name = dbus.service.BusName("org.voxtype.ActiveWindow", bus)
window = ActiveWindow(bus_name, "/ActiveWindow")
loop = GLib.MainLoop()
open_mice()
if not mice:
    # shortcut: mice plugged in later are only found by a restart (systemd retries
    # every 5 s while there is none); add udev monitoring if hotplug ever matters.
    sys.exit("no readable mouse with side buttons found")
bus.watch_name_owner("org.kde.KWin", load_kwin_script)
GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, loop.quit)
loop.run()
if held:  # don't leave a recording running if we exit mid-hold
    voxtype("stop")
try:
    kwin_scripting().unloadScript(NAME)
except dbus.DBusException:  # KWin already gone at logout
    pass
