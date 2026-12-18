# Usage: dbus-run-session python3 test.py voxtype-mouse.py
# Runs the daemon unmodified on a private session bus, with a fake mouse, a
# scratch config and voxtype calls recorded instead of executed.
import os, signal, subprocess, sys, tempfile
import evdev, fcntl
from evdev import ecodes as e
from gi.repository import GLib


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
def fake_run(cmd, **kw):
    if "record" in cmd: calls.append(" ".join(cmd[cmd.index("record") + 1:]))
    if "record" in cmd and voxtype_broken[0]: raise subprocess.CalledProcessError(1, cmd)
    return subprocess.CompletedProcess(cmd, 0, stdout="0")  # "0" = no voxtype service pid
subprocess.run = fake_run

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
    bus = dbus.SessionBus()
    serve_notifications.keep = (dbus.service.BusName("org.freedesktop.Notifications", bus), Server(bus, "/org/freedesktop/Notifications"))
def broken(flag): voxtype_broken[0] = flag
window_out = []
def run_toggle():  # the real CLI, as a KDE shortcut would run it
    popen([sys.executable, sys.argv[0], "toggle"])
def spawn_window():  # the real CLI in its own process, asking the running daemon
    window_out.append(popen([sys.executable, sys.argv[0], "window"], stdout=subprocess.PIPE, text=True))

steps = [
    (serve_notifications,),
    (config,),
    (update, "proj : claude — Konsole", "org.kde.konsole"),
    (spawn_window,),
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
    (config, None, "logitech"),
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),            # other mouse only: nothing
    (config, "[[button]]\nbutton = 'BTN_NOPE'\n[[rule]]\n"),
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0),                     # invalid config: nothing,
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0), (mark,),            # notified once
    (config, None, "fake", 400),
    (key, e.BTN_EXTRA, 1), (key, e.BTN_EXTRA, 0), (mark,),          # delayed: no stop yet...
    (lambda: None,), (lambda: None,), (lambda: None,), (lambda: None,), (mark,),  # ...stop after 400 ms
    (key, e.BTN_EXTRA, 1), (key, e.BTN_EXTRA, 0),
    (key, e.BTN_EXTRA, 1), (mark,),                                 # press during delay: stop first
    (key, e.BTN_EXTRA, 0), (lambda: None,), (lambda: None,), (lambda: None,), (lambda: None,), (lambda: None,),
    (config,), (mark,),
    (config, None, "fake", 0, SWALLOW),
    (update, "Mozilla Firefox", "firefox"),                         # swallow rule focused: grab
    (key, e.BTN_SIDE, 1), (key, e.BTN_SIDE, 0),                     # dictates, not forwarded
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
for i, (fn, *args) in enumerate(steps):
    GLib.timeout_add(300 + i * 100, lambda fn=fn, args=args: fn(*args) and False)

sys.argv = [sys.argv[1]]
with open(sys.argv[0]) as f:
    src = f.read().replace("/usr/share/voxtype-mouse", os.path.dirname(os.path.abspath(sys.argv[0]))).replace('"/dev/input"', repr(input_dir))
exec(compile(src, sys.argv[0], "exec"), {"__name__": "__main__"})
got = " ".join(calls)
want = ("start --auto-submit --profile code stop | start --profile code stop | | start --profile code stop | start --auto-submit --profile code cancel | "
        "start --profile code stop | | | | start --profile code | stop | start --profile code stop start --profile code | stop | "
        "grab start --auto-submit stop | ungrab | start --auto-submit --profile code | "
        "start --auto-submit --profile code stop | start --auto-submit --profile code stop")
print("got: ", got); print("want:", want)
ok = got == want
print("notified:", notified)
print("forwarded:", forwarded)
ok &= forwarded == [(e.BTN_LEFT, 1), (e.BTN_LEFT, 0)] * 2
ok &= notified == ["Config error, dictation is off (replaces 0)", "Voxtype command failed (replaces 7)"]

out = window_out[0].communicate(timeout=10)[0]
print(out.strip())
ok &= "proj : claude — Konsole" in out and "dictation: on" in out

# learn: no user config yet -> copies the shipped one, ignores the left button, adds BTN_TASK
os.remove(f"{config_home}/voxtype-mouse/config.toml")
for code in (e.BTN_LEFT, e.BTN_TASK):
    key(code, 1)
sys.argv = [sys.argv[0], "learn"]
exec(compile(src, sys.argv[0], "exec"), {"__name__": "__main__"})
with open(f"{config_home}/voxtype-mouse/config.toml") as f:
    learned = f.read()
ok &= learned.rstrip().endswith('[[button]]\nbutton = "BTN_TASK"') and "BTN_SIDE" in learned
print("all checks:", "ok" if ok else "FAILED")
sys.exit(not ok)
