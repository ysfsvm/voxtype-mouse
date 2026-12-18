# Usage: dbus-run-session python3 test.py voxtype-mouse.py
# Runs the daemon unmodified on a private session bus, with a fake mouse and
# with voxtype calls recorded instead of executed.
import os, signal, subprocess, sys
import evdev, fcntl
from evdev import ecodes as e
from gi.repository import GLib


class FakeMouse:  # pipe-backed: real event nodes can't be injected into
    name = path = "fake"
    def __init__(self): self.fd, self.w = os.pipe(); self.q = []
    def capabilities(self): return {e.EV_KEY: [e.BTN_LEFT, e.BTN_SIDE, e.BTN_EXTRA]}
    def read(self):
        os.read(self.fd, 64); q, self.q = self.q, []; return q

fake = FakeMouse()
evdev.list_devices = lambda: ["fake"]
evdev.InputDevice = lambda _path: fake
fcntl.ioctl = lambda *a: 0  # a pipe has no EVIOCSMASK
calls = []
popen = subprocess.Popen
def fake_run(cmd, **kw):
    if "record" in cmd: calls.append(cmd[-1])
    return subprocess.CompletedProcess(cmd, 0, stdout="0")  # "0" = no voxtype service pid
subprocess.run = fake_run

def update(caption, cls):
    popen(["busctl", "--user", "call", "org.voxtype.ActiveWindow", "/ActiveWindow", "org.voxtype.ActiveWindow", "Update", "ss", caption, cls])
def key(code, v):
    fake.q.append(evdev.InputEvent(0, 0, e.EV_KEY, code, v)); os.write(fake.w, b"x")
def at(ms, fn, *a):
    GLib.timeout_add(ms, lambda: fn(*a) and False)

at(200, update, "proj : claude — Konsole", "org.kde.konsole")
at(500, key, e.BTN_SIDE, 1); at(600, key, e.BTN_EXTRA, 1)      # both held: one start
at(700, key, e.BTN_SIDE, 0); at(800, key, e.BTN_EXTRA, 0)      # stop only on last release
at(900, lambda: calls.append("|"))
at(1000, update, "Mozilla Firefox", "firefox")
at(1300, key, e.BTN_SIDE, 1); at(1400, key, e.BTN_SIDE, 0)     # non-target: nothing
at(1450, key, e.BTN_LEFT, 1); at(1470, key, e.BTN_LEFT, 0)     # other button: nothing
at(1500, lambda: calls.append("|"))
at(1600, update, "proj : claude — Konsole", "org.kde.konsole")
at(1900, key, e.BTN_EXTRA, 1)
at(2000, update, "Mozilla Firefox", "firefox")                 # focus leaves mid-hold
at(2300, key, e.BTN_EXTRA, 0)                                  # still must stop
at(2400, lambda: calls.append("|"))
at(2500, update, "proj : opencode — Konsole", "org.kde.konsole")
at(2800, key, e.BTN_SIDE, 1)
at(3000, os.kill, os.getpid(), signal.SIGTERM)                 # exit mid-hold: cleanup stop

with open(sys.argv[1]) as f:
    src = f.read().replace("/usr/share/voxtype-mouse", os.path.dirname(os.path.abspath(sys.argv[1])))
os.environ["XDG_CONFIG_HOME"] = "/nonexistent"  # use the packaged rules.toml, not the user's
exec(compile(src, sys.argv[1], "exec"), {"__name__": "__main__"})
got = " ".join(calls)
want = "start stop | | start stop | start stop"
print("got: ", got); print("want:", want)
sys.exit(got != want)
