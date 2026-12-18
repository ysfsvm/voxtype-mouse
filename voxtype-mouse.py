#!/usr/bin/python3
"""Mouse buttons as push-to-talk for Voxtype, only in chosen windows.

Mice are listened to passively (no grab), so buttons keep their normal
function and pointer feel is untouched. In a window matching config.toml,
a configured button runs `voxtype record start` and, on release (or second
click in toggle mode), `voxtype record stop`. The focused window comes from
the compositor: on KDE over D-Bus from kwin.js (which we load into KWin), on
Hyprland and Sway from their IPC sockets.
"""
import ctypes
import fcntl
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import tomllib

os.environ["GIO_USE_VFS"] = "local"  # we only watch /dev/input; don't start gvfs

import dbus
import dbus.mainloop.glib
import dbus.service
import evdev
from evdev import ecodes
from gi.repository import Gio, GLib, GLibUnix

NAME = "voxtype-mouse"
DATA = "/usr/share/voxtype-mouse"
USER_CONFIG = os.path.join(GLib.get_user_config_dir(), NAME, "config.toml")
INPUT_DIR = "/dev/input"
EVIOCSMASK = 0x40104593  # _IOW('E', 0x93, struct input_mask), linux/input.h

active = ("", "")  # (resourceClass, caption) of the focused window
session = None  # {"key": (device path, code), "mode": "hold"|"toggle"} while recording
pending_stop = None  # GLib source id of a delayed `record stop`
mice = {}  # device path -> InputDevice
grabbed = set()  # paths of mice grabbed to swallow buttons (rules with swallow = true)
virtual = {}  # device path -> UInput clone that forwards a grabbed mouse's other events
swallowed = set()  # (device path, code) whose press was swallowed: its release is too
_grab_failed = set()  # paths already notified about, so a failure is shown once
paused = False  # set from the tray menu: buttons and shortcuts are ignored
learning = None  # GLib timeout id while the tray waits for a button to learn
tray = None  # the tray icon, when enabled
_config_cache = (None, None, None)  # (path, mtime, parsed config)
_config_error = None  # last config error shown, so it is notified once
_notification_id = 0  # reuse one desktop notification instead of stacking them


class ActiveWindow(dbus.service.Object):
    @dbus.service.method("org.voxtype.ActiveWindow", in_signature="ss")
    def Update(self, caption, resource_class):
        set_active(resource_class, caption)

    @dbus.service.method("org.voxtype.ActiveWindow", out_signature="ss")
    def Get(self):
        return active

    @dbus.service.method("org.voxtype.ActiveWindow")
    def Toggle(self):
        """`voxtype-mouse toggle`, e.g. bound to a KDE keyboard shortcut."""
        cfg = load_config()
        if cfg and not paused:
            trigger(("shortcut", "toggle"), {"mode": "toggle", "args": []}, cfg)
        refresh_tray()


def set_active(cls, caption):
    global active
    active = (str(cls), str(caption))
    update_grabs()


def recv_exact(sock, n):
    data = sock.recv(n, socket.MSG_WAITALL) if n else b""
    if len(data) < n:
        raise ConnectionError("compositor closed the IPC socket")
    return data


def follow_hyprland(signature):
    """Track the focused window from Hyprland's event socket ("activewindow>>class,title")."""
    base = f"{GLib.get_user_runtime_dir()}/hypr/{signature}"
    with socket.socket(socket.AF_UNIX) as query:
        query.connect(f"{base}/.socket.sock")
        query.sendall(b"j/activewindow")
        reply = b"".join(iter(lambda: query.recv(65536), b""))
    current = json.loads(reply or b"{}")
    set_active(current.get("class", ""), current.get("title", ""))
    events = socket.socket(socket.AF_UNIX)
    events.connect(f"{base}/.socket2.sock")
    pending = bytearray()

    def on_events(_fd, _condition):
        chunk = events.recv(65536)
        if not chunk:  # compositor gone: exit, systemd restarts us with the session
            loop.quit()
            return False
        pending.extend(chunk)
        *lines, rest = pending.split(b"\n")
        pending[:] = rest
        for line in lines:
            name, _, value = line.decode(errors="replace").partition(">>")
            if name == "activewindow":
                cls, _, title = value.partition(",")  # titles may contain commas, classes don't
                set_active(cls, title)
        return True

    GLib.io_add_watch(events.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, on_events)
    return events


def follow_sway(path):
    """Track the focused window over Sway's i3-compatible IPC."""
    def send(msg_type, payload=b""):
        sock.sendall(b"i3-ipc" + struct.pack("=II", len(payload), msg_type) + payload)

    def receive():
        size, msg_type = struct.unpack("=II", recv_exact(sock, 14)[6:])
        return msg_type, json.loads(recv_exact(sock, size))

    def use(node):
        props = node.get("window_properties") or {}
        set_active(node.get("app_id") or props.get("class", ""), node.get("name") or "")

    def focused(node):
        if node.get("focused"):
            return node
        return next(filter(None, map(focused, node.get("nodes", []) + node.get("floating_nodes", []))), None)

    sock = socket.socket(socket.AF_UNIX)
    sock.connect(path)
    send(4)  # GET_TREE
    use(focused(receive()[1]) or {})
    send(2, b'["window"]')  # SUBSCRIBE
    receive()

    def on_event(_fd, _condition):
        try:
            msg_type, event = receive()
        except (ConnectionError, OSError):  # compositor gone: exit, systemd restarts us
            loop.quit()
            return False
        if msg_type == 0x80000003 and event.get("change") in ("focus", "title") and event["container"].get("focused"):
            use(event["container"])
        return True

    GLib.io_add_watch(sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, on_event)
    return sock


def kwin_scripting():
    return dbus.Interface(bus.get_object("org.kde.KWin", "/Scripting"), "org.kde.kwin.Scripting")


def load_kwin_script(owner):
    """Runs now and whenever KWin (re)starts; the script reports the current window on load."""
    if owner:
        kwin = kwin_scripting()
        kwin.unloadScript(NAME)  # left over from a previous run of ours
        kwin.loadScript(f"{DATA}/kwin.js", NAME, signature="ss")  # overloaded method
        kwin.start()


def notify(summary, body):
    """Log, and show a desktop notification when running as the daemon."""
    print(f"{summary}: {body}")
    if "bus" not in globals():  # learn/window print only
        return

    def remember(nid):
        global _notification_id
        _notification_id = nid

    notifications = bus.get_object("org.freedesktop.Notifications", "/org/freedesktop/Notifications")
    notifications.Notify(
        NAME, dbus.UInt32(_notification_id), "audio-input-microphone", summary, body, [], {}, -1,
        dbus_interface="org.freedesktop.Notifications",
        reply_handler=remember, error_handler=lambda exc: print(f"notification failed: {exc}"),
    )  # async: never block button handling on the notification server


def parse_config(data):
    """Validate config.toml contents; raises ValueError/KeyError/TypeError/re.error."""
    def str_list(v):
        if not (isinstance(v, list) and all(isinstance(a, str) for a in v)):
            raise TypeError(f"args must be a list of strings, got {v!r}")
        return v

    buttons = {}
    for b in data["button"]:
        code = ecodes.ecodes.get(b["button"])
        if code is None:
            raise ValueError(f"unknown button {b['button']!r}")
        mode = b.get("mode", "hold")
        if mode not in ("hold", "toggle"):
            raise ValueError(f"mode must be hold or toggle, got {mode!r}")
        buttons[code] = {"mode": mode, "args": str_list(b.get("args", []))}
    rules = [
        {
            "class": re.compile(r["class_regex"], re.I),
            "caption": re.compile(r["caption_regex"], re.I),
            "args": str_list(r.get("args", [])),
            "swallow": r.get("swallow", False) is True,
        }
        for r in data["rule"]
    ]
    delay = data.get("release_delay_ms", 0)
    if not isinstance(delay, int) or delay < 0:
        raise ValueError(f"release_delay_ms must be a whole number >= 0, got {delay!r}")
    mouse = re.compile(data.get("mouse", ""), re.I)
    show_tray = data.get("tray", True)
    if not isinstance(show_tray, bool):
        raise TypeError(f"tray must be true or false, got {show_tray!r}")
    return {"buttons": buttons, "rules": rules, "delay": delay, "mouse": mouse, "tray": show_tray}


def load_config():
    """Current config, re-parsed only when the file changes; None if it is invalid."""
    global _config_cache, _config_error
    path = USER_CONFIG if os.path.exists(USER_CONFIG) else f"{DATA}/config.toml"
    try:
        mtime = os.stat(path).st_mtime_ns
        if _config_cache[:2] != (path, mtime):
            with open(path, "rb") as f:
                _config_cache = (path, mtime, parse_config(tomllib.load(f)))
        _config_error = None
        return _config_cache[2]
    except (OSError, KeyError, TypeError, ValueError, re.error) as exc:
        if repr(exc) != _config_error:
            _config_error = repr(exc)
            notify("Config error, dictation is off", f"{path}: {exc!r}")
        _config_cache = (None, None, None)
        return None


def voxtype(action, args=()):
    try:
        # Use the exact binary the running daemon was started from: /usr/bin/voxtype
        # may point at a different build variant (voxtype-bin ships several).
        pid = subprocess.run(
            ["systemctl", "--user", "show", "voxtype.service", "-p", "MainPID", "--value"],
            capture_output=True, text=True, timeout=3,
        ).stdout.strip()
        exe = os.readlink(f"/proc/{pid}/exe") if pid not in ("", "0") else "voxtype"
        subprocess.run([exe, "record", action, *args], timeout=3, check=True)
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        notify("Voxtype command failed", f"voxtype record {action}: {exc}")
        return False


def stop_now():
    global pending_stop
    if pending_stop is not None:
        GLib.source_remove(pending_stop)
        pending_stop = None
    voxtype("stop")
    refresh_tray()
    return False  # also used as a one-shot GLib timeout callback


def on_press(dev, code):
    global learning
    if learning is not None and code not in (ecodes.BTN_LEFT, ecodes.BTN_RIGHT):
        GLib.source_remove(learning)
        learning = None
        try:
            notify("Learn a button", add_button(code))
        except ValueError as exc:
            notify("Learn a button", str(exc))
        return
    cfg = load_config()
    if cfg and not paused and code in cfg["buttons"] and cfg["mouse"].search(dev.name):
        trigger((dev.path, code), cfg["buttons"][code], cfg)


def trigger(key, button, cfg):
    """A dictation trigger was pressed: start, stop (toggle) or cancel."""
    global session
    if pending_stop is not None:  # finish the previous dictation before anything else
        stop_now()
    if session:
        if key == session["key"]:  # toggle mode: second click
            stop_now()
        else:  # another dictation button while recording: discard
            voxtype("cancel")
        session = None
        return
    cls, caption = active
    rule = next((r for r in cfg["rules"] if r["class"].search(cls) and r["caption"].search(caption)), None)
    if rule:
        if voxtype("start", button["args"] + rule["args"]):
            session = {"key": key, "mode": button["mode"]}


def on_release(dev, code):
    global session, pending_stop
    if session and session["key"] == (dev.path, code) and session["mode"] == "hold":
        session = None
        cfg = load_config()
        delay = cfg["delay"] if cfg else 0
        if delay:
            pending_stop = GLib.timeout_add(delay, stop_now)
        else:
            stop_now()


def set_mask(dev, everything):
    """Let this reader see all events (to forward them) or only buttons (to save wakeups)."""
    codes = ctypes.create_string_buffer(b"\xff" * 8 if everything else b"\0" * 8, 8)
    for ev_type in (ecodes.EV_REL, ecodes.EV_ABS, ecodes.EV_MSC):
        mask = struct.pack("IIQ", ev_type, len(codes), ctypes.addressof(codes))
        fcntl.ioctl(dev.fd, EVIOCSMASK, mask)


def update_grabs():
    """Grab mice while a swallow rule's window is focused, release them otherwise.

    A mouse is only switched while none of its buttons is down, so no press or
    release is ever split between the real and the virtual device.
    """
    cfg = load_config()
    cls, caption = active
    want = not paused and bool(cfg) and any(
        r["swallow"] and r["class"].search(cls) and r["caption"].search(caption) for r in cfg["rules"]
    )
    for path, dev in list(mice.items()):
        if (path in grabbed) == want or dev.active_keys():
            continue  # already right, or a button is down: retried after its release
        try:
            if want:
                if path not in virtual:  # same identity, so KDE applies this mouse's settings
                    i = dev.info
                    virtual[path] = evdev.UInput.from_device(
                        dev, name=dev.name, vendor=i.vendor, product=i.product, version=i.version,
                        bustype=i.bustype, phys=NAME,  # phys marks it as ours, see find_mice
                    )
                dev.grab()
                set_mask(dev, True)
                grabbed.add(path)
            else:
                dev.ungrab()
                set_mask(dev, False)
                grabbed.discard(path)
        except OSError as exc:
            if path not in _grab_failed:
                _grab_failed.add(path)
                notify("Cannot swallow mouse buttons", f"{dev.name}: {exc}")


def tray_state():
    if paused:
        return "paused"
    return "recording" if session or pending_stop is not None else "listening"


def tray_summary():
    state = tray_state()
    if state == "listening":
        return f"Listening to {len(mice)} " + ("mouse" if len(mice) == 1 else "mice")
    return state.capitalize()


def refresh_tray():
    if tray:
        tray.refresh()


def menu_clicked(item):
    global paused, learning
    if item == 3:
        paused = not paused
        update_grabs()  # paused: release swallow grabs
    elif item == 4:
        if learning is not None:
            GLib.source_remove(learning)

        def give_up():
            global learning
            learning = None
            notify("Learn a button", "No button pressed")
            return False

        learning = GLib.timeout_add_seconds(15, give_up)
        notify("Learn a button", "Press the mouse button to use for dictation (not left/right) within 15 s")
    elif item == 5:
        ensure_user_config()
        app = Gio.AppInfo.get_default_for_type("application/toml", False) or Gio.AppInfo.get_default_for_type(
            "text/plain", False
        )
        try:
            app.launch([Gio.File.new_for_path(USER_CONFIG)], None)
        except (AttributeError, GLib.Error) as exc:  # AttributeError: no text editor registered
            notify("Cannot open settings", f"{USER_CONFIG}: {exc}")
    refresh_tray()


class TrayMenu(dbus.service.Object):
    """The tray icon's menu, over the com.canonical.dbusmenu protocol."""

    def __init__(self, bus_name):
        super().__init__(bus_name, "/MenuBar")
        self.revision = 1

    @staticmethod
    def items():
        return [
            (1, {"label": tray_summary(), "enabled": False}),
            (2, {"type": "separator"}),
            (3, {"label": "Resume" if paused else "Pause"}),
            (4, {"label": "Learn a button…"}),
            (5, {"label": "Edit settings"}),
        ]

    @staticmethod
    def node(item, props, children=()):
        return dbus.Struct(
            (dbus.Int32(item), dbus.Dictionary(props, signature="sv"), dbus.Array(children, signature="v")),
            signature="ia{sv}av",
        )

    def changed(self):
        self.revision += 1
        self.LayoutUpdated(dbus.UInt32(self.revision), dbus.Int32(0))

    @dbus.service.method("com.canonical.dbusmenu", in_signature="iias", out_signature="u(ia{sv}av)")
    def GetLayout(self, parent, depth, names):
        children = [self.node(i, p) for i, p in self.items()]
        return dbus.UInt32(self.revision), self.node(0, {"children-display": "submenu"}, children)

    @dbus.service.method("com.canonical.dbusmenu", in_signature="aias", out_signature="a(ia{sv})")
    def GetGroupProperties(self, ids, names):
        return [
            dbus.Struct((dbus.Int32(i), dbus.Dictionary(p, signature="sv")), signature="ia{sv}")
            for i, p in self.items()
            if not ids or i in ids
        ]

    @dbus.service.method("com.canonical.dbusmenu", in_signature="is", out_signature="v")
    def GetProperty(self, item, name):
        return dict(self.items())[item][name]

    @dbus.service.method("com.canonical.dbusmenu", in_signature="isvu")
    def Event(self, item, event, data, timestamp):
        if event == "clicked":
            GLib.idle_add(lambda: menu_clicked(int(item)) and False)  # reply first, then act

    @dbus.service.method("com.canonical.dbusmenu", in_signature="a(isvu)", out_signature="ai")
    def EventGroup(self, events):
        for event in events:
            self.Event(*event)
        return dbus.Array([], signature="i")

    @dbus.service.method("com.canonical.dbusmenu", in_signature="i", out_signature="b")
    def AboutToShow(self, item):
        return False

    @dbus.service.method("com.canonical.dbusmenu", in_signature="ai", out_signature="aiai")
    def AboutToShowGroup(self, ids):
        return dbus.Array([], signature="i"), dbus.Array([], signature="i")

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface, prop):
        return self.GetAll(interface)[prop]

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return {"Version": dbus.UInt32(3), "TextDirection": "ltr", "Status": "normal",
                "IconThemePath": dbus.Array([], signature="s")}

    @dbus.service.signal("com.canonical.dbusmenu", signature="ui")
    def LayoutUpdated(self, revision, parent):
        pass


class Tray(dbus.service.Object):
    """System tray icon over the StatusNotifierItem protocol (KDE, waybar, ...)."""

    # Voxtype's own tray icon already shows recording, so ours stays in the tray's
    # hidden section (Passive) and only shows itself when paused, which voxtype can't tell.
    ICONS = {"listening": "audio-input-microphone", "recording": "audio-input-microphone", "paused": "microphone-sensitivity-muted"}

    def __init__(self, bus_name):
        super().__init__(bus_name, "/StatusNotifierItem")
        self.menu = TrayMenu(bus_name)
        self.shown = None

    def props(self):
        state = tray_state()
        icon = self.ICONS[state]
        return {
            "Category": "ApplicationStatus", "Id": NAME, "Title": NAME,
            "Status": "Active" if state == "paused" else "Passive",
            "IconName": icon, "AttentionIconName": icon, "OverlayIconName": "",
            "ToolTip": dbus.Struct(("", dbus.Array([], signature="(iiay)"), NAME, tray_summary()), signature="sa(iiay)ss"),
            "ItemIsMenu": True, "Menu": dbus.ObjectPath("/MenuBar"), "WindowId": dbus.Int32(0),
        }

    def refresh(self):
        shown = (tray_state(), len(mice))
        if shown != self.shown:
            self.shown = shown
            self.NewIcon()
            self.NewAttentionIcon()
            self.NewToolTip()
            self.NewStatus(self.props()["Status"])
            self.menu.changed()

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface, prop):
        return self.props()[prop]

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return self.props()

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii")
    def Activate(self, x, y):
        pass  # ItemIsMenu: a click opens the menu

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii")
    def ContextMenu(self, x, y):
        pass

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii")
    def SecondaryActivate(self, x, y):
        GLib.idle_add(lambda: menu_clicked(3) and False)  # middle click: pause/resume

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="is")
    def Scroll(self, delta, orientation):
        pass

    @dbus.service.signal("org.kde.StatusNotifierItem")
    def NewIcon(self):
        pass

    @dbus.service.signal("org.kde.StatusNotifierItem")
    def NewAttentionIcon(self):
        pass

    @dbus.service.signal("org.kde.StatusNotifierItem")
    def NewToolTip(self):
        pass

    @dbus.service.signal("org.kde.StatusNotifierItem", signature="s")
    def NewStatus(self, status):
        pass


def register_tray(owner):
    """Runs now and whenever the panel's tray host (re)starts."""
    if owner:
        watcher = bus.get_object("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher")
        watcher.RegisterStatusNotifierItem(
            "org.voxtype.ActiveWindow", dbus_interface="org.kde.StatusNotifierWatcher",
            reply_handler=lambda: None, error_handler=lambda exc: print(f"tray registration failed: {exc}"),
        )


def find_mice(paths=None):
    """Readable mice, masked so reads return button events only."""
    for path in evdev.list_devices() if paths is None else paths:
        try:
            dev = evdev.InputDevice(path)
        except OSError:  # not ours to read (keyboards etc.)
            continue
        if dev.phys == NAME or ecodes.BTN_LEFT not in dev.capabilities().get(ecodes.EV_KEY, []):
            dev.close()  # only real mice: never our own clones, never a keyboard's keystrokes
            continue
        # Have the kernel drop motion/wheel/scancode events for this reader only,
        # so we wake on button clicks instead of ~1000x/s while the mouse moves.
        set_mask(dev, False)
        yield dev


def add_mouse(dev):
    GLib.io_add_watch(dev.fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, on_input, dev)
    mice[dev.path] = dev
    print(f"listening to {dev.name} ({dev.path})")
    update_grabs()
    refresh_tray()


def on_device_node(_monitor, file, _other, event):
    """A node in /dev/input appeared or got its permissions (udev sets the ACL after creation)."""
    path = file.get_path()
    if (
        event in (Gio.FileMonitorEvent.CREATED, Gio.FileMonitorEvent.ATTRIBUTE_CHANGED)
        and os.path.basename(path).startswith("event")
        and path not in mice
    ):
        for dev in find_mice([path]):
            add_mouse(dev)


def on_input(_fd, _condition, dev):
    global session
    try:
        events = list(dev.read())
    except OSError:  # unplugged
        print(f"lost {dev.name} ({dev.path})")
        mice.pop(dev.path, None)
        grabbed.discard(dev.path)
        if dev.path in virtual:
            virtual.pop(dev.path).close()
        dev.close()
        if session and session["key"][0] == dev.path:  # don't leave its recording running
            session = None
            stop_now()
        refresh_tray()
        return False
    out = virtual[dev.path] if dev.path in grabbed else None
    for ev in events:
        key = (dev.path, ev.code)
        if ev.type == ecodes.EV_KEY and ev.value == 1:
            cfg = load_config()  # before on_press: learning a button may change it
            if out and cfg and ev.code in cfg["buttons"]:
                swallowed.add(key)
            on_press(dev, ev.code)
        elif ev.type == ecodes.EV_KEY and ev.value == 0:
            on_release(dev, ev.code)
        if out and key not in swallowed:
            out.write_event(ev)  # everything but the dictation buttons reaches the desktop
        if ev.type == ecodes.EV_KEY and ev.value == 0:
            swallowed.discard(key)  # decided at press time, so a config edit can't split the pair
    update_grabs()  # finish a switch that waited for buttons to be released
    refresh_tray()
    return True


def daemon():
    global bus, loop, tray
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    bus_name = dbus.service.BusName("org.voxtype.ActiveWindow", bus)
    ActiveWindow(bus_name, "/ActiveWindow")
    loop = GLib.MainLoop()
    if (load_config() or {}).get("tray", True):  # read at startup only
        tray = Tray(bus_name)
        bus.watch_name_owner("org.kde.StatusNotifierWatcher", register_tray)
    monitor = Gio.File.new_for_path(INPUT_DIR).monitor_directory(Gio.FileMonitorFlags.NONE, None)
    monitor.connect("changed", on_device_node)
    for dev in find_mice():
        add_mouse(dev)
    if not mice:
        print("no readable mouse yet; waiting for one to be plugged in")
    kde = False
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        compositor = follow_hyprland(os.environ["HYPRLAND_INSTANCE_SIGNATURE"])
    elif os.environ.get("SWAYSOCK"):
        compositor = follow_sway(os.environ["SWAYSOCK"])
    else:
        kde = True
        compositor = bus.watch_name_owner("org.kde.KWin", load_kwin_script)
    GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, loop.quit)
    loop.run()
    if session or pending_stop is not None:  # don't leave a recording running
        stop_now()
    for v in virtual.values():  # grabs end with the process; the clones go with them
        v.close()
    if kde:
        try:
            kwin_scripting().unloadScript(NAME)
        except dbus.DBusException:  # KWin already gone at logout
            pass


def learn():
    """Wait for a mouse button press and add it to the user's config.toml."""
    devs = list(find_mice())
    if not devs:
        sys.exit("no readable mouse found")
    print("Press the mouse button to use for dictation (not left/right), within 15 s...")
    code = None
    while code is None:
        ready, _, _ = select.select(devs, [], [], 15)
        if not ready:
            sys.exit("no button pressed")
        for dev in ready:
            for ev in dev.read():
                if ev.type == ecodes.EV_KEY and ev.value == 1 and ev.code not in (ecodes.BTN_LEFT, ecodes.BTN_RIGHT):
                    code, mouse = ev.code, dev.name
    print(f"pressed on {mouse}")
    try:
        print(add_button(code))
    except ValueError as exc:
        sys.exit(str(exc))


def ensure_user_config():
    if not os.path.exists(USER_CONFIG):
        os.makedirs(os.path.dirname(USER_CONFIG), exist_ok=True)
        shutil.copyfile(f"{DATA}/config.toml", USER_CONFIG)


def add_button(code):
    """Append a [[button]] for this evdev code to the user's config; returns a message."""
    name = ecodes.BTN.get(code) or ecodes.KEY.get(code)
    name = name[0] if isinstance(name, (list, tuple)) else name  # aliases, e.g. BTN_0 / BTN_MISC
    ensure_user_config()
    cfg = load_config()
    if cfg is None:
        raise ValueError(f"fix {USER_CONFIG} first")
    if code in cfg["buttons"]:
        return f"{name} is already in {USER_CONFIG}"
    with open(USER_CONFIG, "rb") as f:
        before = f.read()
    with open(USER_CONFIG, "ab") as f:
        f.write(f'\n[[button]]\nbutton = "{name}"\n'.encode())
    if load_config() is None:  # never leave a broken config behind
        with open(USER_CONFIG, "wb") as f:
            f.write(before)
        raise ValueError(f"could not add {name}; config restored")
    return f"{name} added to {USER_CONFIG}"


def toggle():
    """Start or stop dictation in the focused window, if a rule matches it."""
    try:
        proxy = dbus.SessionBus().get_object("org.voxtype.ActiveWindow", "/ActiveWindow")
        proxy.Toggle(dbus_interface="org.voxtype.ActiveWindow")
    except dbus.DBusException as exc:
        sys.exit(f"voxtype-mouse is not running ({exc.get_dbus_name()}): systemctl --user start voxtype-mouse")


def window():
    """Show the focused window's class and caption, and whether a rule matches."""
    if sys.stdout.isatty():
        print("Switch to the window within 3 s...")
        time.sleep(3)
    try:
        proxy = dbus.SessionBus().get_object("org.voxtype.ActiveWindow", "/ActiveWindow")
        cls, caption = proxy.Get(dbus_interface="org.voxtype.ActiveWindow")
    except dbus.DBusException:
        sys.exit("voxtype-mouse is not running: systemctl --user start voxtype-mouse")
    cfg = load_config()
    match = cfg and any(r["class"].search(cls) and r["caption"].search(caption) for r in cfg["rules"])
    print(f"class_regex   matches against: {cls}")
    print(f"caption_regex matches against: {caption}")
    print("dictation: " + ("on" if match else "off") + " in this window")


COMMANDS = {"": daemon, "learn": learn, "window": window, "toggle": toggle}
if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command not in COMMANDS or len(sys.argv) > 2:
        sys.exit("usage: voxtype-mouse [learn | window | toggle]")
    COMMANDS[command]()
