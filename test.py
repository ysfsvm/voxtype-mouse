# Usage: dbus-run-session python3 test.py voxtype-mouse.py
# Runs the daemon unmodified on a private session bus, with a fake mouse, a
# scratch config and voxtype calls recorded instead of executed. The Hyprland
# and Sway backends run against fake compositor sockets in their own processes.
import json, os, signal, socket, struct, subprocess, sys, tempfile, threading
import evdev, fcntl
from evdev import ecodes as e
from gi.repository import Gio, GLib


class FakeMouse:  # pipe-backed: real event nodes can't be injected into
    def __init__(self, path, name="Fake Mouse"):
        self.path, self.name, self.phys = path, name, "usb-fake/input0"
        self.fd, self.w = os.pipe(); self.q = []; self.gone = False; self.held = set()
        self.info = evdev.DeviceInfo(3, 1, 2, 3)
    def close(self): pass
    def active_keys(self): return sorted(self.held)
    def grab(self): calls.append("grab")
    def ungrab(self): calls.append("ungrab")
    def fileno(self): return self.fd
    def capabilities(self): return {e.EV_KEY: [e.BTN_LEFT, e.BTN_MIDDLE, e.BTN_SIDE, e.BTN_EXTRA]}
    def read(self):
        os.read(self.fd, 64)
        if self.gone: raise OSError(19, "No such device")
        q, self.q = self.q, []
        for ev in q:
            (self.held.add if ev.value else self.held.discard)(ev.code)
        return q

input_dir = tempfile.mkdtemp()
fake = FakeMouse(f"{input_dir}/event0")
plugged = FakeMouse(f"{input_dir}/event9", "Fake Hotplug Mouse")
devices = {fake.path: fake, plugged.path: plugged}
evdev.list_devices = lambda: [fake.path]
def open_device(path):
    if path not in devices: raise PermissionError(13, "Permission denied")
    return devices[path]
evdev.InputDevice = open_device
forwarded = []
class FakeUInput:
    def write_event(self, ev): forwarded.append((ev.code, ev.value))
    def close(self): pass
evdev.UInput.from_device = staticmethod(lambda dev, **identity: FakeUInput())
fcntl.ioctl = lambda *a: 0  # a pipe has no EVIOCSMASK
calls = []
popen = subprocess.Popen
voxtype_broken = [False]
real_run = subprocess.run  # for the test's own child processes
def fake_run(cmd, **kw):
    assert cmd[:2] == ["voxtype", "record"], cmd
    calls.append(" ".join(cmd[2:]))
    if voxtype_broken[0]: raise subprocess.CalledProcessError(1, cmd)
    return subprocess.CompletedProcess(cmd, 0)
subprocess.run = fake_run

# Main run is KDE wherever we build: leftover variables of a gone session must not matter.
os.environ.update(HYPRLAND_INSTANCE_SIGNATURE="gone", SWAYSOCK="/nonexistent/sway.sock")
config_home = tempfile.mkdtemp()
os.environ["XDG_CONFIG_HOME"] = config_home
os.makedirs(f"{config_home}/voxtype-mouse")
SWALLOW = '''
[[rule]]
class_regex = "firefox"
caption_regex = ""
swallow = true
'''
BASE = '''
mouse = "{mouse}"
release_delay_ms = {delay}
[[button]]
button = "BTN_SIDE"
args = ["--auto-submit"]
[[button]]
button = "BTN_EXTRA"
[[button]]
button = "BTN_MIDDLE"
mode = "toggle"
[[rule]]
class_regex = "konsole"
caption_regex = "claude|opencode"
args = ["--profile", "code"]
'''
def config(text=None, mouse="fake", delay=0, extra=""):
    path = f"{config_home}/voxtype-mouse/config.toml"
    with open(path, "w") as f:
        f.write(text if text is not None else BASE.format(mouse=mouse, delay=delay) + extra)
    os.utime(path, ns=(0, GLib.get_real_time() * 1000))  # distinct mtime even within one tick

def update(caption, cls):
    popen(["busctl", "--user", "call", "org.voxtype.ActiveWindow", "/ActiveWindow", "org.voxtype.ActiveWindow", "Update", "ss", caption, cls])
def key(code, v, dev=fake):
    dev.q.append(evdev.InputEvent(0, 0, e.EV_KEY, code, v)); os.write(dev.w, b"x")
def plug():
    open(plugged.path, "w").close()
    open(f"{input_dir}/mouse9", "w").close()  # non-event nodes are ignored
def unplug():
    plugged.gone = True; os.write(plugged.w, b"x")
def mark(): calls.append("|")
notified = []
def serve_notifications():  # stand-in desktop notification server on the private bus
    import dbus.service
    class Server(dbus.service.Object):
        @dbus.service.method("org.freedesktop.Notifications", in_signature="susssasa{sv}i", out_signature="u")
        def Notify(self, app, replaces, icon, summary, body, actions, hints, timeout):
            notified.append(f"{summary} (replaces {int(replaces)})"); return 7
    class Watcher(dbus.service.Object):  # stand-in panel tray host
        @dbus.service.method("org.kde.StatusNotifierWatcher", in_signature="s")
        def RegisterStatusNotifierItem(self, service): registered.append(str(service))
    bus = dbus.SessionBus()
    serve_notifications.keep = (dbus.service.BusName("org.freedesktop.Notifications", bus), Server(bus, "/org/freedesktop/Notifications"),
                                dbus.service.BusName("org.kde.StatusNotifierWatcher", bus), Watcher(bus, "/StatusNotifierWatcher"))
registered, tray_reads, launched = [], [], []
def tray_get(prop):  # what the panel would read
    tray_reads.append(popen(["busctl", "--user", "get-property", "org.voxtype.ActiveWindow", "/StatusNotifierItem",
                             "org.kde.StatusNotifierItem", prop], stdout=subprocess.PIPE, text=True))
def menu_click(item):  # what the panel sends when a menu entry is clicked
    popen(["busctl", "--user", "call", "org.voxtype.ActiveWindow", "/MenuBar", "com.canonical.dbusmenu", "Event", "isvu", str(item), "clicked", "s", "", "0"])
class FakeApp:  # "Edit settings" must not open a real editor
    def launch(self, files, context): launched.append(files[0].get_path()); return True
Gio.AppInfo.get_default_for_type = staticmethod(lambda mime, local: FakeApp() if mime == "text/plain" else None)
wait = [(lambda: None,)] * 3
def broken(flag): voxtype_broken[0] = flag
second = []
def spawn_second():  # a second daemon next to the running one must refuse to start
    second.append(popen([sys.executable, sys.argv[0]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
window_out = []
def run_toggle():  # the real CLI, as a KDE shortcut would run it
    popen([sys.executable, sys.argv[0], "toggle"])
def spawn_window():  # the real CLI in its own process, asking the running daemon
    window_out.append(popen([sys.executable, sys.argv[0], "window"], stdout=subprocess.PIPE, text=True))

def run_steps(steps):
    for i, (fn, *args) in enumerate(steps):
        GLib.timeout_add(300 + i * 100, lambda fn=fn, args=args: fn(*args) and False)

def daemon_source(path):
    with open(path) as f:
        return f.read().replace("/usr/share/voxtype-mouse", os.path.dirname(os.path.abspath(path))).replace('"/dev/input"', repr(input_dir))

def serve(path, handler):  # one-connection unix socket server in a thread
    server = socket.socket(socket.AF_UNIX); server.bind(path); server.listen()
    threading.Thread(target=lambda: handler(server.accept()[0]), daemon=True).start()

def hyprland():
    runtime = tempfile.mkdtemp(); os.makedirs(f"{runtime}/hypr/sig")
    os.environ.update(XDG_RUNTIME_DIR=runtime, HYPRLAND_INSTANCE_SIGNATURE="sig")
    def query(conn):
        assert conn.recv(100) == b"j/activewindow"
        conn.sendall(json.dumps({"class": "org.kde.konsole", "title": "a : claude — Konsole"}).encode()); conn.close()
    events = []
    serve(f"{runtime}/hypr/sig/.socket.sock", query)
    serve(f"{runtime}/hypr/sig/.socket2.sock", events.append)
    send = lambda data: events[0].sendall(data)
    return [
        (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),                    # initial window from the query
        (send, b"workspace>>2\nactivewindow>>firefox,Mozilla Firefox, with, commas\n"),
        (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),                    # firefox: nothing
        (send, b"activewindow>>org.kde.konsole,b : open"), (send, b"code \xe2\x80\x94 Konsole\n"),  # split line
        (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),
        (lambda: events[0].close(),),                                           # compositor gone: daemon exits
    ]

def sway():
    runtime = tempfile.mkdtemp(); os.environ["SWAYSOCK"] = f"{runtime}/sway.sock"
    conns = []
    def msg(conn, msg_type, payload):
        data = json.dumps(payload).encode()
        conn.sendall(b"i3-ipc" + struct.pack("=II", len(data), msg_type) + data)
    def handle(conn):
        conns.append(conn)
        for reply in ({"nodes": [{"nodes": [{"focused": True, "app_id": "org.kde.konsole", "name": "a : claude — Konsole"}]}]},
                      {"success": True}):
            header = conn.recv(14, socket.MSG_WAITALL); conn.recv(struct.unpack("=I", header[6:10])[0], socket.MSG_WAITALL)
            msg(conn, struct.unpack("=I", header[10:])[0], reply)
    serve(os.environ["SWAYSOCK"], handle)
    event = lambda change, focused, c: msg(conns[0], 0x80000003, {"change": change, "container": {"focused": focused, **c}})
    return [
        (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),                    # initial window from GET_TREE
        (event, "focus", True, {"app_id": None, "name": "Firefox", "window_properties": {"class": "firefox"}}),  # XWayland
        (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),
        (event, "focus", True, {"app_id": "org.kde.konsole", "name": "b : opencode — Konsole"}),
        (event, "title", False, {"app_id": "firefox", "name": "background tab"}),       # unfocused: ignored
        (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),
        (event, "close", True, {"app_id": "org.kde.konsole", "name": "b : opencode — Konsole"}),
        (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),                    # focused window closed
        (event, "focus", True, {"app_id": "org.kde.konsole", "name": "a : claude — Konsole"}),
        (lambda: msg(conns[0], 0x80000000, {"change": "focus", "current": {"name": "9"}}),),
        (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),                    # empty workspace
        (lambda: conns[0].close(),),                                            # compositor gone: daemon exits
    ]

if len(sys.argv) > 2:  # child run: one compositor backend
    config()
    backend = sys.argv[2]
    run_steps({"hyprland": hyprland, "sway": sway}[backend]())
    GLib.timeout_add(8000, lambda: os.kill(os.getpid(), signal.SIGTERM) and False)  # safety net
    sys.argv = [sys.argv[1]]
    exec(compile(daemon_source(sys.argv[0]), sys.argv[0], "exec"), {"__name__": "__main__"})
    got, want = " ".join(calls), "start --auto-submit --profile code stop | | start --auto-submit --profile code stop |"
    want += " | |" * (backend == "sway")
    print("got: ", got); print("want:", want)
    sys.exit(got != want)

steps = [
    (serve_notifications,),
    (config,),
    (update, "proj : claude — Konsole", "org.kde.konsole"),
    (spawn_window,), (spawn_second,),
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),            # hold: button + rule args
    (run_toggle,), *[(lambda: None,)] * 9, (run_toggle,), *[(lambda: None,)] * 9, (mark,),  # shortcut on/off
    (key, e.BTN_LEFT, 1), (key, e.BTN_LEFT, 0), (mark,),            # unconfigured button: nothing
    (key, e.BTN_MIDDLE, 1), (key, e.BTN_MIDDLE, 0),                 # toggle: release does nothing
    (key, e.BTN_MIDDLE, 1), (key, e.BTN_MIDDLE, 0), (mark,),        # second click stops
    (key, e.BTN_SIDE, 1), (key, e.BTN_EXTRA, 1),                    # other button mid-hold: cancel
    (key, e.BTN_EXTRA, 0), (key, e.BTN_SIDE, 0), (mark,),           # releases afterwards: nothing
    (key, e.BTN_EXTRA, 1),
    (update, "Mozilla Firefox", "firefox"),                         # focus leaves mid-hold
    (key, e.BTN_EXTRA, 0), (mark,),                                 # still must stop
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),            # non-target window: nothing
    (update, "proj : opencode — Konsole", "org.kde.konsole"),
    (tray_get, "IconName"), (lambda: None,),
    (key, e.BTN_SIDE, 1), (tray_get, "Status"), (lambda: None,), (key, e.BTN_SIDE, 0), (mark,),  # recording: stays hidden
    (key, e.BTN_MIDDLE, 1), (key, e.BTN_MIDDLE, 0),                 # toggle recording running...
    (menu_click, 3), *wait, (tray_get, "IconName"), (tray_get, "Status"), (lambda: None,),  # ...Pause stops it, shows icon
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),                     # paused: nothing
    (menu_click, 3), *wait,                                                  # Resume
    (menu_click, 4), *wait,                                                  # Edit settings
    (config, None, "logitech"),
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),            # other mouse only: nothing
    (config, "[[button]]\nbutton = 'REL_X'\n[[rule]]\n"),          # a code, but not a button
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0),                     # invalid config: nothing,
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),            # notified once
    (config, None, "fake", 400),
    (key, e.BTN_EXTRA, 1), (key, e.BTN_EXTRA, 0), (mark,),          # delayed: no stop yet...
    (lambda: None,), (lambda: None,), (lambda: None,), (lambda: None,), (mark,),  # ...stop after 400 ms
    (key, e.BTN_EXTRA, 1), (key, e.BTN_EXTRA, 0),
    (key, e.BTN_EXTRA, 1), (mark,),                                 # press during delay: stop first
    (key, e.BTN_EXTRA, 0), (lambda: None,), (lambda: None,), (lambda: None,), (lambda: None,), (lambda: None,),
    (config,), (mark,),
    (config, None, "other mouse", 0, SWALLOW),
    (update, "Mozilla Firefox", "firefox"), (mark,),                # this mouse doesn't dictate: no grab
    (config, None, "fake", 0, SWALLOW),
    (update, "Mozilla Firefox", "firefox"),                         # swallow rule focused: grab
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0),                     # dictates, not forwarded
    (key, e.BTN_SIDE, 1),
    (config, '[[button]]\nbutton = "BTN_EXTRA"\n[[rule]]\nclass_regex = "firefox"\ncaption_regex = ""\nswallow = true\n'),
    (key, e.BTN_SIDE, 0),                                           # removed mid-press: release still swallowed
    (config, None, "fake", 0, SWALLOW),
    (key, e.BTN_LEFT, 1), (key, e.BTN_LEFT, 0), (mark,),            # other buttons forwarded
    (key, e.BTN_LEFT, 1), (update, "x : claude — Konsole", "org.kde.konsole"),  # held: wait...
    (key, e.BTN_LEFT, 0), (mark,),                                  # ...release it first, then ungrab
    (config,),
    (broken, True), (key, e.BTN_SIDE, 1), (broken, False), (key, e.BTN_SIDE, 0), (mark,),  # voxtype fails: notified
    (plug,), (lambda: None,), (lambda: None,), (lambda: None,),     # hotplugged mouse is picked up
    (key, e.BTN_SIDE, 1, plugged), (unplug,), (mark,),              # unplugged mid-hold: stop
    (key, e.BTN_SIDE, 1),
    (os.kill, os.getpid(), signal.SIGTERM),                         # exit mid-hold: cleanup stop
]
run_steps(steps)

sys.argv = [sys.argv[1]]
src = daemon_source(sys.argv[0])
exec(compile(src, sys.argv[0], "exec"), {"__name__": "__main__"})
got = " ".join(calls)
want = ("start --auto-submit --profile code stop | start --profile code stop | | start --profile code stop | start --auto-submit --profile code cancel | "
        "start --profile code stop | | start --auto-submit --profile code stop | start --profile code stop | | | start --profile code | stop | start --profile code stop start --profile code | stop | "
        "| grab start --auto-submit stop start --auto-submit stop | ungrab | start --auto-submit --profile code | "
        "start --auto-submit --profile code stop | start --auto-submit --profile code stop")
print("got: ", got); print("want:", want)
ok = got == want
print("notified:", notified)
icons = [p.communicate(timeout=5)[0].strip() for p in tray_reads]
print("tray:", registered, icons, launched)
ok &= registered == ["org.voxtype.ActiveWindow"]
ok &= icons == ['s "audio-input-microphone"', 's "Passive"', 's "microphone-sensitivity-muted"', 's "Active"']
ok &= launched == [f"{config_home}/voxtype-mouse/config.toml"]
print("forwarded:", forwarded)
ok &= forwarded == [(e.BTN_LEFT, 1), (e.BTN_LEFT, 0)] * 2
ok &= notified == ["Config error, dictation is off (replaces 0)", "Voxtype command failed (replaces 7)"]

try:
    second_out = second[0].communicate(timeout=10)[0]
except subprocess.TimeoutExpired:
    second[0].kill(); second_out = "still running"
print("second instance:", second_out.strip())
ok &= second[0].returncode not in (0, None) and "already running" in second_out
out = window_out[0].communicate(timeout=10)[0]
print(out.strip())
ok &= "proj : claude — Konsole" in out and "dictation: on" in out

# learn: no user config yet -> copies the shipped one, ignores the left button, adds BTN_TASK
os.remove(f"{config_home}/voxtype-mouse/config.toml")
for code in (e.BTN_LEFT, e.BTN_0):  # BTN_0 has an alias, BTN_MISC
    key(code, 1)
sys.argv = [sys.argv[0], "learn"]
exec(compile(src, sys.argv[0], "exec"), {"__name__": "__main__"})
with open(f"{config_home}/voxtype-mouse/config.toml") as f:
    learned = f.read()
ok &= learned.rstrip().endswith('[[button]]\nbutton = "BTN_0"') and "BTN_SIDE" in learned
for name in ("hyprland", "sway"):
    child = real_run(["dbus-run-session", "--", sys.executable, __file__, sys.argv[0], name], capture_output=True, text=True)
    print(name, "backend:", "ok" if child.returncode == 0 else "FAILED\n" + child.stdout + child.stderr)
    ok &= child.returncode == 0
print("all checks:", "ok" if ok else "FAILED")
sys.exit(not ok)
