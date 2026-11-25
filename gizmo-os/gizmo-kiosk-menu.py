#!/usr/bin/env python3
"""FBG-1701 kiosk settings menu: opens over the running kiosk app on Ctrl+Alt+S or a long
press with 1-5 fingers in one of nine screen zones (3x3 grid), and changes the kiosk app/URL,
rotation, the gesture itself,
restarts/reboots, and shows network info.

Runs as root (service gizmo-kiosk-menu). It reads keyboards and the touchscreen straight
from /dev/input without grabbing them, so the app still gets every key and touch. The menu
is a page served on 127.0.0.1 (per-start token, so a page shown in the kiosk can't drive
it), shown by chromium as the kiosk user on top of the app; cage stacks it and the app
reappears unchanged when it closes.

Settings: /etc/gizmo-kiosk.conf (KIOSK_MENU_GESTURE, KIOSK_MENU_AREA, KIOSK_MENU_FINGERS,
KIOSK_MENU_HOLD).
"""
import fcntl
import glob
import json
import os
import pwd
import re
import secrets
import select
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from urllib.parse import parse_qs, urlparse

KIOSK_CONF = "/etc/gizmo-kiosk.conf"
VERSION_FILE = "/etc/gizmo-kiosk-version"  # gizmo-os/VERSION, installed by provision.sh
ROTATE_CONF = "/etc/conf.d/gizmo-rotate"
ROTATION = "/run/gizmo-rotation"
RUNTIME = "/run/kiosk"
PORT = 8099
TOUCH_NAME = "FocalTech FT5x Gizmo Touchscreen"
PROFILES = "/opt/customapp/src/profiles"

EV_KEY, EV_ABS = 1, 3
KEY_S = 31
ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID = 47, 53, 54, 57
CTRL, ALT = {29, 97}, {56, 100}
EVENT = struct.Struct("qqHHi")  # struct input_event on 64-bit
# Same matrices as gizmo-rotate: raw panel coords -> screen coords for each transform.
MATRIX = {0: (1, 0, 0, 0, 1, 0), 90: (0, -1, 1, 1, 0, 0),
          180: (-1, 0, 1, 0, -1, 1), 270: (0, 1, 0, -1, 0, 1)}
# The screen split 3x3; the fingers' centre point must be in the chosen cell.
AREAS = ("top-left", "top", "top-right", "left", "center", "right",
         "bottom-left", "bottom", "bottom-right")
# The touch controller drops a finger for ~0.1 s every few tenths of a second while
# several are being placed (seen in testing): blips shorter than this don't restart the hold.
GRACE = 0.5

TOKEN = secrets.token_urlsafe(16)
NET_PORT = 8098  # network app install (upload page), paired with a PIN shown on screen


def load_tool(name):
    """A gizmo tool (installed without .py) as a library: gizmo-app for the Apps section and
    uploads, gizmo-sysconf for network/hostname/time."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in ("/usr/local/bin/" + name, os.path.join(here, name + ".py")):
        if os.path.exists(path):
            mod_name = name.replace("-", "_")
            loader = SourceFileLoader(mod_name, path)
            mod = module_from_spec(spec_from_loader(mod_name, loader))
            loader.exec_module(mod)
            return mod
    return None


GA = load_tool("gizmo-app")
SC = load_tool("gizmo-sysconf")
APP_ERRORS = (ValueError, TypeError, OSError, KeyError) + ((GA.AppError,) if GA else ())


def log(msg):
    print("gizmo-kiosk-menu: " + msg, file=sys.stderr, flush=True)


# --- config files (shell KEY=value) --------------------------------------------------

def read_conf(path):
    out = {}
    try:
        for line in open(path):
            m = re.match(r"\s*([A-Z_]+)=(.*)", line)
            if m:
                v = m.group(2).strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                out[m.group(1)] = v
    except OSError:
        pass
    return out


def shell_quote(v):
    return '"' + re.sub(r'([\\"$`])', r"\\\1", v) + '"'


def write_conf(path, values):
    """Replace KEY=... lines (or append them), keeping comments and everything else."""
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    done = set()
    for i, line in enumerate(lines):
        m = re.match(r"\s*#?\s*([A-Z_]+)=", line)
        if m and m.group(1) in values and m.group(1) not in done:
            lines[i] = "%s=%s" % (m.group(1), shell_quote(values[m.group(1)]))
            done.add(m.group(1))
    lines += ["%s=%s" % (k, shell_quote(v)) for k, v in values.items() if k not in done]
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.rename(tmp, path)


def gesture_conf():
    c = read_conf(KIOSK_CONF)
    area = c.get("KIOSK_MENU_AREA", c.get("KIOSK_MENU_CORNER", "top-left"))
    try:
        hold = min(max(float(c.get("KIOSK_MENU_HOLD", "3")), 1), 10)
    except ValueError:
        hold = 3.0
    try:
        fingers = min(max(int(c.get("KIOSK_MENU_FINGERS", "1")), 1), 5)
    except ValueError:
        fingers = 1
    return {"enabled": c.get("KIOSK_MENU_GESTURE", "on") != "off",
            "area": area if area in AREAS else "top-left", "fingers": fingers, "hold": hold}


# --- the menu window -----------------------------------------------------------------

class Menu:
    def __init__(self):
        self.proc = None
        self.path = "/"
        self.lock = threading.Lock()

    def is_open(self):
        return self.proc is not None and self.proc.poll() is None

    def toggle(self):
        if self.is_open():
            self.close()
        else:
            self.open()

    def open(self, path="/"):
        with self.lock:
            if self.is_open():
                return
            self.path = path
            socks = [s for s in glob.glob(RUNTIME + "/wayland-*") if not s.endswith(".lock")]
            if not socks:
                log("no compositor running - menu not opened")
                return
            pw = pwd.getpwnam("kiosk")

            def drop():
                os.setgid(pw.pw_gid)
                os.initgroups("kiosk", pw.pw_gid)
                os.setuid(pw.pw_uid)

            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": pw.pw_dir, "USER": "kiosk",
                   "XDG_RUNTIME_DIR": RUNTIME, "WAYLAND_DISPLAY": os.path.basename(socks[0]),
                   "LANG": "C.UTF-8"}
            url = "http://127.0.0.1:%d%s?t=%s" % (PORT, path, TOKEN)
            self.proc = subprocess.Popen(
                ["chromium", "--kiosk", "--app=" + url, "--ozone-platform=wayland",
                 "--user-data-dir=" + pw.pw_dir + "/menu-chromium", "--no-first-run",
                 "--noerrdialogs", "--disable-infobars", "--disable-session-crashed-bubble",
                 "--disable-features=Translate", "--overscroll-history-navigation=0",
                 "--check-for-update-interval=31536000"],
                env=env, preexec_fn=drop, start_new_session=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log("menu opened")

    def close(self):
        with self.lock:
            if not self.is_open():
                return
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except OSError:
                    pass
            self.proc = None
            log("menu closed")


MENU = Menu()


# --- input: Ctrl+Alt+S on any keyboard, long press in a corner of the touchscreen ----

def key_caps(dev):
    try:
        words = open("/sys/class/input/%s/device/capabilities/key" % dev).read().split()
    except OSError:
        return 0
    bits = 0
    for w in words:
        bits = (bits << 64) | int(w, 16)
    return bits


def abs_max(fd, code):
    buf = bytearray(24)  # struct input_absinfo: value, min, max, fuzz, flat, resolution
    fcntl.ioctl(fd, (2 << 30) | (24 << 16) | (ord("E") << 8) | (0x40 + code), buf)
    return struct.unpack("6i", buf)[2] or 1


def screen_pos(nx, ny):
    try:
        m = MATRIX.get(int(open(ROTATION).read()), MATRIX[90])
    except (OSError, ValueError):
        m = MATRIX[90]
    return m[0] * nx + m[1] * ny + m[2], m[3] * nx + m[4] * ny + m[5]


def in_area(sx, sy, area):
    col = min(max(int(sx * 3), 0), 2)
    row = min(max(int(sy * 3), 0), 2)
    return AREAS[row * 3 + col] == area


class Inputs:
    def __init__(self):
        self.devs = {}       # fd -> ("key", set of held modifiers) | ("touch", state dict)
        self.paths = {}      # event name -> fd
        self.gesture = gesture_conf()

    def scan(self):
        for path in glob.glob("/dev/input/event*"):
            name = os.path.basename(path)
            if name in self.paths:
                continue
            try:
                dname = open("/sys/class/input/%s/device/name" % name).read().strip()
            except OSError:
                continue
            caps = key_caps(name)
            if dname == TOUCH_NAME:
                kind = "touch"
            elif caps >> KEY_S & 1 and caps >> 29 & 1:
                kind = "key"
            else:
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            if kind == "touch":
                # slots: slot -> [x, y] for fingers currently down
                state = {"xmax": abs_max(fd, ABS_MT_POSITION_X), "ymax": abs_max(fd, ABS_MT_POSITION_Y),
                         "slot": 0, "slots": {}, "since": None, "ok": 0, "fired": False}
            else:
                state = set()
            self.devs[fd] = (kind, state)
            self.paths[name] = fd
            log("watching %s (%s, %s)" % (name, dname, kind))

    def drop(self, fd):
        self.devs.pop(fd, None)
        for k, v in list(self.paths.items()):
            if v == fd:
                del self.paths[k]
        try:
            os.close(fd)
        except OSError:
            pass

    def handle(self, fd):
        try:
            data = os.read(fd, EVENT.size * 64)
        except BlockingIOError:
            return
        except OSError:  # device gone (the touch device is recreated on rotation)
            self.drop(fd)
            return
        kind, st = self.devs[fd]
        for i in range(0, len(data) - EVENT.size + 1, EVENT.size):
            _, _, typ, code, val = EVENT.unpack_from(data, i)
            if kind == "key" and typ == EV_KEY:
                if code in CTRL | ALT:
                    (st.add if val else st.discard)(code)
                elif code == KEY_S and val == 1 and st & CTRL and st & ALT:
                    log("Ctrl+Alt+S")
                    threading.Thread(target=MENU.toggle, daemon=True).start()
            elif kind == "touch" and typ == EV_ABS:
                if code == ABS_MT_SLOT:
                    st["slot"] = val
                elif code == ABS_MT_TRACKING_ID:
                    if val < 0:
                        st["slots"].pop(st["slot"], None)
                    else:
                        st["slots"].setdefault(st["slot"], [0, 0])
                elif code in (ABS_MT_POSITION_X, ABS_MT_POSITION_Y) and st["slot"] in st["slots"]:
                    st["slots"][st["slot"]][code - ABS_MT_POSITION_X] = val

    def check_gesture(self):
        g = self.gesture
        for kind, st in self.devs.values():
            if kind != "touch" or not g["enabled"]:
                continue
            now = time.monotonic()
            pts = list(st["slots"].values())
            match = len(pts) == g["fingers"] and in_area(*screen_pos(
                sum(p[0] for p in pts) / len(pts) / st["xmax"],
                sum(p[1] for p in pts) / len(pts) / st["ymax"]), g["area"])
            if match:
                st["ok"] = now
                if st["since"] is None:
                    st["since"] = now
            elif now - st["ok"] > GRACE:
                # Wrong for longer than a blip: restart; re-arm once all fingers are up.
                st["since"] = None
                if not pts:
                    st["fired"] = False
                continue
            if st["fired"] or st["since"] is None:
                continue
            if now - st["since"] >= g["hold"] and not MENU.is_open():
                st["fired"] = True
                log("hold: %d finger(s), %s, %g s" % (g["fingers"], g["area"], g["hold"]))
                threading.Thread(target=MENU.open, daemon=True).start()

    def run(self):
        last_scan = 0
        while True:
            if time.monotonic() - last_scan > 3:
                self.scan()
                last_scan = time.monotonic()
            r, _, _ = select.select(list(self.devs), [], [], 0.1)
            for fd in r:
                if fd in self.devs:
                    self.handle(fd)
            self.check_gesture()


INPUTS = Inputs()


# --- actions -------------------------------------------------------------------------

def network():
    out = []
    for path in sorted(glob.glob("/sys/class/net/*")):
        name = os.path.basename(path)
        if name == "lo":
            continue
        addrs = []
        try:
            for line in subprocess.run(["ip", "-o", "addr", "show", "dev", name],
                                       capture_output=True, text=True).stdout.splitlines():
                parts = line.split()
                if len(parts) > 3:
                    addrs.append(parts[3])
        except OSError:
            pass

        def rd(f):
            try:
                return open(path + "/" + f).read().strip()
            except OSError:
                return ""
        out.append({"name": name, "mac": rd("address"), "state": rd("operstate"), "addrs": addrs})
    return out


def state():
    c = read_conf(KIOSK_CONF)
    r = read_conf(ROTATE_CONF)
    try:
        current = int(open(ROTATION).read())
    except (OSError, ValueError):
        current = None
    profiles = sorted(glob.glob(PROFILES + "/*.json"))
    return {
        "hostname": os.uname().nodename,
        "app": c.get("KIOSK_APP", "browser"), "url": c.get("KIOSK_URL", ""),
        "browser": c.get("KIOSK_BROWSER", "chromium"),
        "profile": c.get("CUSTOMAPP_PROFILE", ""), "profiles": profiles,
        "customapp": os.path.exists(c.get("CUSTOMAPP_BIN", "/opt/customapp/build/customapp")),
        "command": c.get("KIOSK_COMMAND", ""),
        "rotate": r.get("ROTATE", "90"), "rotation": current, "scale": r.get("SCALE", "1"),
        "gesture": gesture_conf(), "net": network(),
        "gizmo_app": GA is not None,
        "browser_mode": c.get("KIOSK_BROWSER_MODE", "fullscreen"),
        "version": kiosk_version(),
        "screen": dict(screen_conf(), blank=SCREEN.blank),
        "sys": SC.show() if SC else None,
        "zones": SC.zones() if SC else [],
    }


def later(fn, delay=0.5):
    threading.Timer(delay, fn).start()


def run(*cmd):
    subprocess.run(list(cmd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def kiosk_version():
    try:
        return open(VERSION_FILE).read().strip() or "unknown"
    except OSError:
        return "unknown"


def need_sc():
    if not SC:
        raise ValueError("gizmo-sysconf is not installed")
    return SC


def do_browsermode(d):
    mode = d.get("mode")
    if mode not in ("fullscreen", "windowed"):
        raise ValueError("mode must be fullscreen or windowed")
    write_conf(KIOSK_CONF, {"KIOSK_BROWSER_MODE": mode})
    log("browser mode: %s" % mode)
    app = read_conf(KIOSK_CONF).get("KIOSK_APP", "")
    if app == "browser" or app.startswith("app:"):
        later(restart_app)


def do_hostname(d):
    need_sc().set_hostname(d.get("name", "").strip())
    log("hostname: %s" % os.uname().nodename)


def do_net(d):
    sc = need_sc()
    iface, mode = d.get("iface", ""), d.get("mode", "")
    dns = d.get("dns", "")
    sc.set_net(iface, mode, d.get("address", "").strip() or None, d.get("gateway", "").strip() or None,
               dns.replace(",", " ").split() if isinstance(dns, str) else dns, apply=False)
    log("network: %s %s" % (iface, mode))
    # Apply after the reply: changing the port this page came through may cut the connection.
    later(lambda: sc.apply_net(iface, mode), 1)


def do_date(d):
    need_sc().set_date(d.get("value", ""))
    log("date set: %s" % time.strftime("%F %T"))


def do_timezone(d):
    need_sc().set_timezone(d.get("zone", ""))
    log("time zone: %s" % d.get("zone"))
    later(restart_app)  # apps read the zone when they start


def do_ntp(d):
    servers = d.get("servers", "")
    need_sc().set_ntp(servers.replace(",", " ").split() if isinstance(servers, str) else servers)
    log("time servers: %s" % servers)


def do_screen(d):
    def hm(v):
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v or ""):
            raise ValueError("times must look like 22:00")
        return v
    days = [x for x in d.get("days", []) if x in DAYS]
    wake = int(d.get("wake", 5))
    if not 1 <= wake <= 60:
        raise ValueError("wake time must be 1-60 minutes")
    write_conf(KIOSK_CONF, {"KIOSK_SCREEN_SCHEDULE": "on" if d.get("enabled") else "off",
                            "KIOSK_SCREEN_OFF": hm(d.get("off")), "KIOSK_SCREEN_ON": hm(d.get("on")),
                            "KIOSK_SCREEN_DAYS": " ".join(days), "KIOSK_SCREEN_WAKE": str(wake)})
    log("screen schedule: %s" % screen_conf())


def do_screen_off(d):
    later(lambda: SCREEN.off("manual"), 0.3)


def do_wake(d):
    later(lambda: SCREEN.on(woke=True), 0.1)


def restart_app():
    """Kill the app; gizmo-kiosk-session starts it again (re-reading the config)."""
    for p in glob.glob("/proc/[0-9]*"):
        try:
            if "gizmo-kiosk-session" in open(p + "/cmdline").read():
                run("pkill", "-TERM", "-P", os.path.basename(p))
        except OSError:
            pass


def do_app(d):
    app = d.get("app")
    if app not in ("browser", "customapp", "command"):
        raise ValueError("unknown app")
    vals = {"KIOSK_APP": app}
    if app == "browser":
        url = d.get("url", "").strip()
        if not re.match(r"https?://[^\s\"'`$\\]+$", url):
            raise ValueError("URL must start with http:// or https://")
        vals["KIOSK_URL"] = url
    elif app == "customapp":
        prof = d.get("profile", "")
        if prof and prof not in glob.glob(PROFILES + "/*.json"):
            raise ValueError("unknown profile")
        vals["CUSTOMAPP_PROFILE"] = prof
    else:
        cmd = d.get("command", "").strip()
        if not cmd or "\n" in cmd:
            raise ValueError("command required (one line)")
        vals["KIOSK_COMMAND"] = cmd
    write_conf(KIOSK_CONF, vals)
    log("app set: %s" % vals)
    later(lambda: (MENU.close(), restart_app()))


SCALES = ("1", "1.25", "1.5", "1.75", "2")


def do_scale(d):
    sc = str(d.get("scale"))
    if sc not in SCALES:
        raise ValueError("bad display size")
    write_conf(ROTATE_CONF, {"SCALE": sc})
    log("display size set: %s" % sc)
    # gizmo-rotate applies transform + scale to the running compositor when it (re)starts.
    later(lambda: run("rc-service", "gizmo-rotate", "restart"), 0.2)


def do_rotate(d):
    rot = str(d.get("rotate"))
    if rot not in ("auto", "0", "90", "180", "270"):
        raise ValueError("bad rotation")
    write_conf(ROTATE_CONF, {"ROTATE": rot})
    log("rotation set: %s" % rot)
    later(lambda: run("rc-service", "gizmo-rotate", "restart"), 0.2)


def do_gesture(d):
    area = d.get("area")
    if area not in AREAS:
        raise ValueError("bad area")
    hold = float(d.get("hold", 3))
    if not 1 <= hold <= 10:
        raise ValueError("hold must be 1-10 s")
    fingers = int(d.get("fingers", 1))
    if not 1 <= fingers <= 5:
        raise ValueError("fingers must be 1-5")
    write_conf(KIOSK_CONF, {"KIOSK_MENU_GESTURE": "on" if d.get("enabled") else "off",
                            "KIOSK_MENU_AREA": area, "KIOSK_MENU_FINGERS": str(fingers),
                            "KIOSK_MENU_HOLD": "%g" % hold})
    INPUTS.gesture = gesture_conf()
    log("gesture set: %s" % INPUTS.gesture)


def do_action(d):
    a = d.get("action")
    if a == "back":
        later(MENU.close, 0.1)
    elif a == "restart-app":
        later(lambda: (MENU.close(), restart_app()))
    elif a == "restart-kiosk":
        later(lambda: run("rc-service", "gizmo-kiosk", "restart"))
    elif a == "reboot":
        later(lambda: run("reboot"), 1)
    elif a == "poweroff":
        later(lambda: run("poweroff"), 1)
    else:
        raise ValueError("unknown action")
    log("action: %s" % a)


# --- screen schedule -----------------------------------------------------------------
# cage 0.3 has no output power management, so "off" is a black layer over the app (the menu
# window showing /blank) - a touch or key on it wakes the screen - plus the backlight at 0:
# gizmo_backlight (the FPGA's, gizmo-backlight driver) really switches the panel's backlight;
# intel_backlight does nothing on this board but is harmless.

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def screen_conf():
    c = read_conf(KIOSK_CONF)

    def hm(v, default):
        return v if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v or "") else default
    try:
        wake = min(max(int(c.get("KIOSK_SCREEN_WAKE", "5")), 1), 60)
    except ValueError:
        wake = 5
    return {"enabled": c.get("KIOSK_SCREEN_SCHEDULE", "off") == "on",
            "off": hm(c.get("KIOSK_SCREEN_OFF"), "22:00"), "on": hm(c.get("KIOSK_SCREEN_ON"), "07:00"),
            "days": [x for x in c.get("KIOSK_SCREEN_DAYS", " ".join(DAYS)).split() if x in DAYS],
            "wake": wake}


def in_off_window(sc, now=None):
    """True while the schedule wants the screen off. An overnight window (off 22:00, on 07:00)
    belongs to the day it starts on."""
    now = now or time.localtime()
    t = now.tm_hour * 60 + now.tm_min
    off = int(sc["off"][:2]) * 60 + int(sc["off"][3:])
    on = int(sc["on"][:2]) * 60 + int(sc["on"][3:])
    today, yday = DAYS[now.tm_wday], DAYS[(now.tm_wday - 1) % 7]
    if off == on:
        return False
    if off < on:
        return today in sc["days"] and off <= t < on
    return (t >= off and today in sc["days"]) or (t < on and yday in sc["days"])


class Screen:
    def __init__(self):
        self.blank, self.reason, self.wake_until, self.saved = False, None, 0.0, {}
        self.lock = threading.Lock()

    def _backlight(self, off):
        """Every backlight to 0 and back, each to its own previous level."""
        for d in glob.glob("/sys/class/backlight/*"):
            try:
                if off:
                    level = open(d + "/brightness").read().strip()
                    if level != "0":
                        self.saved[d] = level
                    open(d + "/brightness", "w").write("0")
                elif d in self.saved:
                    open(d + "/brightness", "w").write(self.saved.pop(d))
            except OSError:
                pass

    def off(self, reason):
        with self.lock:
            if self.blank:
                return
            if MENU.is_open() and MENU.path != "/blank":
                return  # someone is using the settings menu: try again later
            MENU.close()
            MENU.open("/blank")
            self.blank, self.reason = True, reason
            self._backlight(True)
        log("screen off (%s)" % reason)

    def on(self, woke=False):
        with self.lock:
            if not self.blank:
                return
            if MENU.path == "/blank":
                MENU.close()
            self.blank = False
            self._backlight(False)
            if woke and self.reason == "schedule":
                self.wake_until = time.time() + screen_conf()["wake"] * 60
        log("screen on" + (" (touch)" if woke else ""))

    def tick(self):
        if self.blank and not (MENU.is_open() and MENU.path == "/blank"):
            self.on(woke=True)  # the black layer was closed some other way (e.g. Ctrl+Alt+S)
        sc = screen_conf()
        want = sc["enabled"] and in_off_window(sc) and time.time() >= self.wake_until
        if want and not self.blank:
            self.off("schedule")
        elif not want and self.blank and self.reason == "schedule":
            self.on()

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:  # never let the schedule thread die
                log("screen schedule: %s" % e)
            time.sleep(15)


SCREEN = Screen()


# --- apps (gizmo-app) ----------------------------------------------------------------

def net_urls():
    urls = []
    for n in network():
        for a in n["addrs"]:
            ip = a.split("/")[0]
            if "." in ip:
                urls.append("http://%s:%d/" % (ip, NET_PORT))
    return urls


def apps_state():
    if not GA:
        return {"apps": [], "usb": [], "netinstall": {"enabled": False, "urls": []}, "error": "gizmo-app missing"}
    return {"apps": GA.list_apps(), "usb": GA.usb_partitions(),
            "netinstall": {"enabled": NET.running(), "urls": net_urls()}}


def do_apps(d):
    if not GA:
        raise ValueError("gizmo-app is not installed")
    a, name = d.get("action"), d.get("name", "")
    if a == "use":
        GA.set_active(name)
        later(MENU.close)
    elif a == "rollback":
        return {"version": GA.rollback(name)}
    elif a == "remove":
        GA.remove(name, data=bool(d.get("data")))
    elif a == "export":
        return {"files": GA.export_to_usb(name, d.get("dev", ""), data=bool(d.get("data")))}
    elif a == "scan":
        out = []
        for part in GA.usb_partitions():
            try:
                part["packages"] = GA.usb_packages(part["dev"])
            except APP_ERRORS as e:
                part["error"] = str(e)
            out.append(part)
        return {"usb": out}
    elif a == "install-usb":
        m = GA.install_from_usb(d.get("dev", ""), d.get("file", ""), use=bool(d.get("use")))
        if d.get("use"):
            later(MENU.close)
        return {"installed": m["name"], "version": m["version"]}
    else:
        raise ValueError("unknown action")
    log("apps: %s %s" % (a, name))


def do_netinstall(d):
    on = bool(d.get("enabled"))
    write_conf(KIOSK_CONF, {"KIOSK_NET_INSTALL": "on" if on else "off"})
    NET.start() if on else NET.stop()


class Pairing:
    """One-time PIN shown on the panel; entering it on the upload page gives a 30 min session."""
    PIN_LIFE, SESSION_LIFE, TRIES, GAP = 120, 1800, 5, 10

    def __init__(self):
        self.pin, self.expires, self.tries, self.last = None, 0, 0, 0
        self.sessions = {}
        self.lock = threading.Lock()

    def request(self):
        with self.lock:
            now = time.time()
            if now - self.last < self.GAP:
                raise ValueError("wait a few seconds before asking for a new PIN")
            self.last = now
            self.pin = "%06d" % secrets.randbelow(10 ** 6)
            self.expires, self.tries = now + self.PIN_LIFE, 0
        log("pairing: PIN shown on screen")
        MENU.close()
        MENU.open("/pin")
        t = threading.Timer(self.PIN_LIFE + 1, self.expire)
        t.daemon = True
        t.start()

    def expire(self):
        with self.lock:
            if self.pin and time.time() >= self.expires:
                self.pin = None
        if MENU.path == "/pin" and not self.pin:
            MENU.close()

    def confirm(self, pin):
        with self.lock:
            if not self.pin or time.time() > self.expires:
                raise ValueError("no PIN active - ask for a new one")
            self.tries += 1
            if not secrets.compare_digest(str(pin), self.pin):
                if self.tries >= self.TRIES:
                    self.pin = None
                    later(MENU.close, 0.1)
                    raise ValueError("wrong PIN too often - ask for a new one")
                raise ValueError("wrong PIN")
            self.pin = None
            tok = secrets.token_urlsafe(24)
            self.sessions = {t: e for t, e in self.sessions.items() if e > time.time()}
            self.sessions[tok] = time.time() + self.SESSION_LIFE
        log("pairing: paired")
        later(MENU.close, 0.1)
        return tok

    def valid(self, tok):
        return bool(tok) and self.sessions.get(tok, 0) > time.time()

    def shown(self):
        with self.lock:
            return self.pin, max(0, int(self.expires - time.time()))


PAIR = Pairing()


class UploadHandler(BaseHTTPRequestHandler):
    """LAN-facing upload page (only while network install is on)."""
    def log_message(self, *args):
        pass

    def reply(self, code, body, ctype="application/json", cookie=None):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        if cookie:
            self.send_header("Set-Cookie", "gizmo_session=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d"
                             % (cookie, Pairing.SESSION_LIFE))
        self.end_headers()
        self.wfile.write(data)

    def session(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return PAIR.valid(c["gizmo_session"].value) if "gizmo_session" in c else False

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.reply(200, UPLOAD_PAGE, "text/html; charset=utf-8")
        elif path == "/api/status":
            st = {"paired": self.session(), "host": os.uname().nodename}
            if st["paired"] and GA:
                st["apps"] = GA.list_apps()
            self.reply(200, json.dumps(st))
        else:
            self.send_error(404)

    def do_POST(self):
        # A custom header can't be sent cross-site without CORS, which we never allow.
        if self.headers.get("X-Gizmo") != "1":
            self.send_error(403)
            return
        path = urlparse(self.path).path
        try:
            if path == "/api/pair":
                PAIR.request()
                return self.reply(200, '{"ok":true}')
            if path == "/api/confirm":
                n = min(int(self.headers.get("Content-Length", 0)), 1024)
                tok = PAIR.confirm(json.loads(self.rfile.read(n) or b"{}").get("pin", ""))
                return self.reply(200, '{"ok":true}', cookie=tok)
            if not self.session():
                return self.reply(401, '{"error":"not paired"}')
            if not GA:
                raise ValueError("gizmo-app is not installed")
            if path == "/api/upload":
                return self.upload()
            if path == "/api/use":
                n = min(int(self.headers.get("Content-Length", 0)), 1024)
                GA.set_active(json.loads(self.rfile.read(n) or b"{}").get("name", ""))
                return self.reply(200, '{"ok":true}')
            self.send_error(404)
        except APP_ERRORS as e:
            self.reply(400, json.dumps({"error": str(e)}))

    def upload(self):
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= GA.MAX_PACKAGE:
            raise ValueError("package must be 1 byte - 1 GiB")
        os.makedirs(GA.APPS, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".upload-", dir=GA.APPS)
        try:
            with os.fdopen(fd, "wb") as f:
                left = size
                while left:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        raise ValueError("upload cut short")
                    f.write(chunk)
                    left -= len(chunk)
            use = parse_qs(urlparse(self.path).query).get("use", ["0"])[0] == "1"
            log("upload: %s (%d bytes)" % (self.headers.get("X-Filename", "?")[:80], size))
            lines = []
            m = GA.install(tmp, use=use, log=lines.append)
            self.reply(200, json.dumps({"installed": m["name"], "version": m["version"], "log": lines}))
        finally:
            os.remove(tmp)


class NetInstall:
    def __init__(self):
        self.srv = None

    def running(self):
        return self.srv is not None

    def start(self):
        if self.srv:
            return
        try:
            self.srv = ThreadingHTTPServer(("0.0.0.0", NET_PORT), UploadHandler)
        except OSError as e:
            log("network install: cannot listen on %d: %s" % (NET_PORT, e))
            return
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        log("network install: upload page on port %d" % NET_PORT)

    def stop(self):
        if self.srv:
            srv, self.srv = self.srv, None
            srv.shutdown()
            srv.server_close()
            log("network install: off")


NET = NetInstall()


# --- HTTP (127.0.0.1 only) -----------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def ok_request(self):
        host_ok = self.headers.get("Host", "") in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT)
        q = parse_qs(urlparse(self.path).query)
        tok = self.headers.get("X-Gizmo-Token") or (q.get("t") or [""])[0]
        if not (host_ok and secrets.compare_digest(tok, TOKEN)):
            self.send_error(403)
            return False
        return True

    def reply(self, code, body, ctype="application/json"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.ok_request():
            return
        path = urlparse(self.path).path
        if path == "/":
            self.reply(200, PAGE, "text/html; charset=utf-8")
        elif path == "/api/state":
            self.reply(200, json.dumps(state()))
        elif path == "/api/apps":
            self.reply(200, json.dumps(apps_state()))
        elif path == "/blank":
            self.reply(200, BLANK_PAGE, "text/html; charset=utf-8")
        elif path == "/pin":
            self.reply(200, PIN_PAGE, "text/html; charset=utf-8")
        elif path == "/api/pin":
            pin, left = PAIR.shown()
            self.reply(200, json.dumps({"pin": pin, "left": left}))
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.ok_request():
            return
        fn = {"/api/app": do_app, "/api/rotate": do_rotate, "/api/scale": do_scale, "/api/gesture": do_gesture,
              "/api/action": do_action, "/api/apps": do_apps,
              "/api/netinstall": do_netinstall, "/api/browsermode": do_browsermode,
              "/api/hostname": do_hostname, "/api/net": do_net, "/api/date": do_date,
              "/api/timezone": do_timezone, "/api/ntp": do_ntp, "/api/screen": do_screen,
              "/api/screen-off": do_screen_off, "/api/wake": do_wake}.get(urlparse(self.path).path)
        if not fn:
            self.send_error(404)
            return
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 65536)
            result = fn(json.loads(self.rfile.read(n) or b"{}"))
            self.reply(200, json.dumps(result or {"ok": True}))
        except APP_ERRORS as e:
            self.reply(400, json.dumps({"error": str(e)}))


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>Kiosk settings</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0f141a;--panel:#18202a;--line:#2a3442;--text:#e7edf3;--dim:#8da0b3;--accent:#e9b949;--ok:#3fb27f;--bad:#d9534f}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:18px/1.35 system-ui,sans-serif;user-select:none}
header{display:flex;align-items:center;gap:16px;padding:14px 20px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:2}
header h1{font-size:22px;margin:0;flex:1}header .host{color:var(--dim);font-size:16px}
main{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:16px;padding:16px 20px}
body.osk main{padding-bottom:340px}
section{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
h2{font-size:14px;letter-spacing:.08em;text-transform:uppercase;color:var(--dim);margin:0 0 12px}
button{font:inherit;color:var(--text);background:#243041;border:1px solid var(--line);border-radius:10px;padding:12px 16px;min-height:52px;cursor:pointer}
button.on{background:var(--accent);color:#1a1300;border-color:var(--accent);font-weight:600}
button.primary{background:var(--ok);border-color:var(--ok);font-weight:600}
button.danger{border-color:var(--bad);color:#ffb3b0}
.row{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}.row>button{flex:1}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;aspect-ratio:16/10;max-width:420px;margin-bottom:12px;padding:6px;border:2px solid var(--line);border-radius:12px}
.grid3 button{min-height:0;padding:4px;font-size:15px}
input,select{width:100%;font:inherit;color:var(--text);background:#0b1016;border:1px solid var(--line);border-radius:10px;padding:12px;min-height:52px;margin-bottom:12px}
input:focus{outline:2px solid var(--accent)}
label{display:block;color:var(--dim);font-size:15px;margin-bottom:6px}
.net div{margin-bottom:10px}.net b{display:inline-block;min-width:60px}.mono{font-family:ui-monospace,monospace;font-size:15px;color:var(--dim)}
#msg{position:fixed;left:50%;top:80px;transform:translateX(-50%);background:#243041;border:1px solid var(--accent);border-radius:10px;padding:10px 18px;display:none;z-index:5}
#osk{position:fixed;left:0;right:0;bottom:0;background:#0b1016;border-top:1px solid var(--line);padding:8px;display:none;z-index:4}
#osk .r{display:flex;gap:6px;margin-bottom:6px;justify-content:center}#osk button{min-width:64px;min-height:56px;padding:0 8px;font-size:20px}
.hidden{display:none}
.app{border-top:1px solid var(--line);padding:10px 0}.app:first-child{border-top:0}.app .row{margin:8px 0 0}
.port{border:1px solid var(--line);border-radius:10px;padding:10px;margin:10px 0}
.usbdev{border:1px solid var(--line);border-radius:10px;padding:10px;margin-bottom:10px}
</style></head><body>
<header><h1>Kiosk settings</h1><span class="host" id="host"></span><button class="primary" onclick="act('back')">Back to app</button></header>
<div id="msg"></div>
<main>
<section><h2>App</h2>
 <div class="mono" id="appnote" style="color:var(--ok);margin-bottom:8px"></div>
 <div class="row" id="apps"><button data-app="browser">Web page</button><button data-app="customapp">Custom App</button><button data-app="command">Command</button></div>
 <div id="f-browser"><label>URL</label><input id="url" class="kb" inputmode="url" autocomplete="off" spellcheck="false">
  <label>Browser</label><div class="row" id="bmode"><button data-m="fullscreen">Fullscreen</button><button data-m="windowed">Windowed (address bar, tabs)</button></div></div>
 <div id="f-customapp"><label>Custom App profile</label><select id="profile"></select></div>
 <div id="f-command"><label>Command (runs as the kiosk user)</label><input id="command" class="kb" autocomplete="off" spellcheck="false"></div>
 <button class="primary" style="width:100%" onclick="saveApp()">Save and restart app</button>
</section>
<section><h2>Display <span class="mono" id="rotnow"></span></h2>
 <label>Rotation</label>
 <div class="row" id="rots"><button data-r="auto">Auto</button><button data-r="0">0°</button><button data-r="90">90°</button><button data-r="180">180°</button><button data-r="270">270°</button></div>
 <div class="mono">Auto follows the accelerometer (table-top and landscape 90°, other way up 270°, on end 0°/180°).</div>
 <label style="margin-top:14px">Size</label>
 <div class="row" id="scales"><button data-s="1">100%</button><button data-s="1.25">125%</button><button data-s="1.5">150%</button><button data-s="1.75">175%</button><button data-s="2">200%</button></div>
 <div class="mono">Makes apps lay out larger (dashboard tiles, text, buttons); still drawn at the panel's full resolution.</div>
</section>
<section><h2>Menu gesture</h2>
 <div class="row" id="gon"><button data-g="1">Touch gesture on</button><button data-g="0">Off</button></div>
 <label>Fingers</label>
 <div class="row" id="fingers"><button data-f="1">1</button><button data-f="2">2</button><button data-f="3">3</button><button data-f="4">4</button><button data-f="5">5</button></div>
 <label>Where on the screen</label>
 <div class="grid3" id="areas"><button data-a="top-left">Top left</button><button data-a="top">Top</button><button data-a="top-right">Top right</button><button data-a="left">Left</button><button data-a="center">Centre</button><button data-a="right">Right</button><button data-a="bottom-left">Bottom left</button><button data-a="bottom">Bottom</button><button data-a="bottom-right">Bottom right</button></div>
 <div class="mono" id="gwarn" style="color:var(--accent)"></div>
 <label>for</label>
 <div class="row" id="holds"><button data-h="2">2 s</button><button data-h="3">3 s</button><button data-h="5">5 s</button><button data-h="8">8 s</button></div>
 <div class="mono">Ctrl+Alt+S on a keyboard always opens and closes this menu.</div>
</section>
<section><h2>Apps</h2>
 <div id="applist"></div>
 <div class="row"><button onclick="scanUsb()">Install from USB</button></div>
 <div id="usb"></div>
 <label>Install over the network</label>
 <div class="row" id="netin"><button data-n="1">On</button><button data-n="0">Off</button></div>
 <div class="mono" id="netinurl"></div>
</section>
<section><h2>System <span class="mono" id="kver"></span></h2>
 <div class="row"><button onclick="act('restart-app')">Restart app</button><button onclick="act('restart-kiosk')">Restart kiosk</button></div>
 <div class="row"><button class="danger" onclick="confirmAct('reboot','Reboot the unit?')">Reboot</button><button class="danger" onclick="confirmAct('poweroff','Shut down? The FPGA watchdog may power it back on within 15 min.')">Shut down</button></div>
</section>
<section><h2>Network</h2>
 <label>Name of this unit</label>
 <div class="row"><input id="hostname" class="kb" style="flex:3;margin:0" autocomplete="off" spellcheck="false"><button onclick="saveHost()">Save</button></div>
 <div id="ports"></div>
 <div class="mono">Changing the port you reach this unit through can disconnect you.</div>
</section>
<section><h2>Date and time</h2>
 <div style="font:600 30px ui-monospace,monospace;margin-bottom:6px" id="clock"></div>
 <div class="mono" id="tsync"></div>
 <label style="margin-top:12px">Set by hand</label>
 <div class="row"><input id="d-date" type="date" style="flex:2;margin:0"><input id="d-time" type="time" style="flex:1.4;margin:0"><button onclick="setDate()">Set</button></div>
 <label>Time zone</label>
 <div class="row"><select id="tz" style="flex:3;margin:0"></select><button onclick="setTz()">Save</button></div>
 <label>Time servers (NTP), separated by spaces</label>
 <div class="row"><input id="ntp" class="kb" style="flex:3;margin:0" autocomplete="off" spellcheck="false" placeholder="e.g. 192.168.0.1 pool.ntp.org"><button onclick="setNtp()">Save</button></div>
</section>
<section><h2>Screen schedule</h2>
 <div class="row" id="son"><button data-s="1">Schedule on</button><button data-s="0">Off</button></div>
 <div class="row"><label style="flex:1;align-self:center;margin:0">Screen off at</label><input id="s-off" type="time" style="flex:1;margin:0"><label style="flex:1;align-self:center;margin:0;text-align:right">on at</label><input id="s-on" type="time" style="flex:1;margin:0"></div>
 <label>On these days (the night that starts on them)</label>
 <div class="row" id="sdays"><button data-d="mon">Mon</button><button data-d="tue">Tue</button><button data-d="wed">Wed</button><button data-d="thu">Thu</button><button data-d="fri">Fri</button><button data-d="sat">Sat</button><button data-d="sun">Sun</button></div>
 <label>A touch wakes it for</label>
 <div class="row" id="swake"><button data-w="1">1 min</button><button data-w="5">5 min</button><button data-w="15">15 min</button><button data-w="60">60 min</button></div>
 <div class="row"><button class="primary" style="flex:2" onclick="saveScreen()">Save schedule</button><button onclick="screenOff()">Turn screen off now</button></div>
 <div class="mono">"Off" turns the backlight off and shows black over the app; a touch or key wakes it.</div>
</section>
</main>
<div id="osk"></div>
<script>
const T=new URLSearchParams(location.search).get('t');let S={};
const $=id=>document.getElementById(id);
function msg(t,ms){const m=$('msg');m.textContent=t;m.style.display='block';clearTimeout(m._t);m._t=setTimeout(()=>m.style.display='none',ms||2500)}
async function api(p,body){const r=await fetch(p,{method:body?'POST':'GET',headers:{'X-Gizmo-Token':T,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||r.status);return j}
function pick(group,attr,val){document.querySelectorAll('#'+group+' button').forEach(b=>b.classList.toggle('on',b.dataset[attr]==String(val)))}
let app='browser',gesture={};
function showApp(a){app=a;pick('apps','app',a);$('appnote').textContent=a.startsWith('app:')?'Running the installed app '+a.slice(4)+' (see Apps). Pick one here to switch.':'';['browser','customapp','command'].forEach(k=>$('f-'+k).classList.toggle('hidden',k!=a))}
async function load(){S=await api('/api/state');$('host').textContent=S.hostname;$('url').value=S.url;$('command').value=S.command;
 const sel=$('profile');sel.innerHTML='<option value="">Last used</option>'+S.profiles.map(p=>`<option value="${p}">${p.split('/').pop().replace('.json','')}</option>`).join('');sel.value=S.profile;
 showApp(S.app);pick('rots','r',S.rotate);pick('scales','s',S.scale);$('rotnow').textContent=S.rotation==null?'':'(now '+S.rotation+'°)';
 gesture=S.gesture;pickG();
 pick('bmode','m',S.browser_mode);$('kver').textContent='· Gizmo OS kiosk '+S.version;
 if(S.sys){$('hostname').value=S.sys.hostname;renderPorts(S.sys.net);renderTime(S.sys.time,S.zones)}
 sc=S.screen;pickScreen();$('s-off').value=sc.off;$('s-on').value=sc.on}
function renderPorts(n){$('ports').innerHTML=n.ifaces.map(p=>`<div class="port" data-i="${p.name}"><b>${p.name}</b> <span class="mono">${p.link}${p.carrier?'':' (no cable)'} · ${p.mac}</span><div class="mono">${(p.addrs.join('  ')||'no address')}${p.gateway?' · gateway '+p.gateway:''}</div>
 <div class="row" style="margin-top:8px">${['dhcp','static','off'].map(m=>`<button data-m="${m}" class="${p.mode==m?'on':''}">${{dhcp:'DHCP',static:'Static',off:'Off'}[m]}</button>`).join('')}</div>
 <div class="st ${p.mode=='static'?'':'hidden'}"><input class="kb a" placeholder="address/prefix, e.g. 192.168.0.50/24" value="${esc(p.mode=='static'&&p.address?p.address:'')}"><input class="kb g" placeholder="gateway (optional)" value="${esc(p.mode=='static'&&p.gateway?p.gateway:'')}"><input class="kb n" placeholder="DNS servers (optional)" value="${esc(p.mode=='static'?n.dns.join(' '):'')}"></div>
 <button class="primary" style="width:100%">Apply ${p.name}</button></div>`).join('');
 $('ports').querySelectorAll('.port').forEach(el=>{let mode=(n.ifaces.find(x=>x.name==el.dataset.i)||{}).mode;
  el.querySelectorAll('button[data-m]').forEach(b=>b.onclick=()=>{mode=b.dataset.m;el.querySelectorAll('button[data-m]').forEach(x=>x.classList.toggle('on',x==b));el.querySelector('.st').classList.toggle('hidden',mode!='static')});
  el.querySelector('button.primary').onclick=async()=>{if(!confirm('Apply '+mode+' to '+el.dataset.i+'? This unit may get a new address.'))return;
   try{await api('/api/net',{iface:el.dataset.i,mode,address:el.querySelector('.a').value,gateway:el.querySelector('.g').value,dns:el.querySelector('.n').value});msg('Applying '+el.dataset.i+'...',4000);setTimeout(load,6000)}catch(e){msg(e.message,5000)}}});
 hookKb()}
function renderTime(t,zones){$('tsync').textContent=(t.synced?'Synchronised':'Not synchronised')+(t.ntp.length?' · servers: '+t.ntp.join(' '):' · no time servers')+(t.offset?' · '+t.offset:'');
 $('ntp').value=t.ntp.join(' ');const sel=$('tz');if(!sel.options.length){sel.innerHTML=zones.map(z=>`<option>${z}</option>`).join('')}sel.value=t.timezone;
 const d=new Date(t.now);clockBase=d.getTime()-Date.now();if(!$('d-date').value){$('d-date').value=t.now.slice(0,10);$('d-time').value=t.now.slice(11,16)}}
let clockBase=0;setInterval(()=>{const d=new Date(Date.now()+clockBase);$('clock').textContent=d.toLocaleDateString(undefined,{weekday:'short',year:'numeric',month:'short',day:'numeric'})+'  '+d.toLocaleTimeString()},500);
async function saveHost(){try{await api('/api/hostname',{name:$('hostname').value});msg('Name saved');load()}catch(e){msg(e.message,5000)}}
async function setDate(){try{await api('/api/date',{value:$('d-date').value+' '+$('d-time').value});msg('Clock set');load()}catch(e){msg(e.message,5000)}}
async function setTz(){try{await api('/api/timezone',{zone:$('tz').value});msg('Time zone saved - restarting the app',4000);setTimeout(load,1500)}catch(e){msg(e.message,5000)}}
async function setNtp(){try{await api('/api/ntp',{servers:$('ntp').value});msg('Time servers saved',3000);setTimeout(load,4000)}catch(e){msg(e.message,5000)}}
let sc={};function pickScreen(){pick('son','s',sc.enabled?1:0);document.querySelectorAll('#sdays button').forEach(b=>b.classList.toggle('on',sc.days.includes(b.dataset.d)));pick('swake','w',sc.wake)}
document.querySelectorAll('#son button').forEach(b=>b.onclick=()=>{sc.enabled=b.dataset.s=='1';pickScreen()});
document.querySelectorAll('#sdays button').forEach(b=>b.onclick=()=>{const d=b.dataset.d;sc.days=sc.days.includes(d)?sc.days.filter(x=>x!=d):sc.days.concat([d]);pickScreen()});
document.querySelectorAll('#swake button').forEach(b=>b.onclick=()=>{sc.wake=+b.dataset.w;pickScreen()});
async function saveScreen(){try{await api('/api/screen',{enabled:sc.enabled,off:$('s-off').value,on:$('s-on').value,days:sc.days,wake:sc.wake});msg('Schedule saved')}catch(e){msg(e.message,5000)}}
async function screenOff(){try{await api('/api/screen-off',{})}catch(e){msg(e.message)}}
document.querySelectorAll('#bmode button').forEach(b=>b.onclick=async()=>{try{await api('/api/browsermode',{mode:b.dataset.m});pick('bmode','m',b.dataset.m);msg('Browser: '+b.textContent,3000)}catch(e){msg(e.message)}});
function pickG(){pick('gon','g',gesture.enabled?1:0);pick('fingers','f',gesture.fingers);pick('areas','a',gesture.area);pick('holds','h',gesture.hold);
 $('gwarn').textContent=gesture.area=='center'&&gesture.fingers==1?'One finger held in the centre is easy to trigger by accident - consider 2 or more.':''}
document.querySelectorAll('#apps button').forEach(b=>b.onclick=()=>showApp(b.dataset.app));
document.querySelectorAll('#scales button').forEach(b=>b.onclick=async()=>{try{await api('/api/scale',{scale:b.dataset.s});pick('scales','s',b.dataset.s);msg('Size: '+b.textContent)}catch(e){msg(e.message)}});
document.querySelectorAll('#rots button').forEach(b=>b.onclick=async()=>{try{await api('/api/rotate',{rotate:b.dataset.r});pick('rots','r',b.dataset.r);msg('Rotation: '+b.textContent);setTimeout(load,2500)}catch(e){msg(e.message)}});
async function saveG(){try{await api('/api/gesture',gesture);pickG();msg('Gesture saved')}catch(e){msg(e.message)}}
document.querySelectorAll('#gon button').forEach(b=>b.onclick=()=>{gesture.enabled=b.dataset.g=='1';saveG()});
document.querySelectorAll('#fingers button').forEach(b=>b.onclick=()=>{gesture.fingers=+b.dataset.f;saveG()});
document.querySelectorAll('#areas button').forEach(b=>b.onclick=()=>{gesture.area=b.dataset.a;saveG()});
document.querySelectorAll('#holds button').forEach(b=>b.onclick=()=>{gesture.hold=+b.dataset.h;saveG()});
async function saveApp(){try{await api('/api/app',{app,url:$('url').value,profile:$('profile').value,command:$('command').value});msg('Saved - restarting the app',5000)}catch(e){msg(e.message,4000)}}
async function act(a){try{await api('/api/action',{action:a});if(a!='back')msg('OK',4000)}catch(e){msg(e.message)}}
function confirmAct(a,q){if(confirm(q))act(a)}
const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let A={apps:[],usb:[]};
async function loadApps(){A=await api('/api/apps');
 $('applist').innerHTML=A.apps.length?A.apps.map(a=>`<div class="app"><div><b>${esc(a.title)}</b> <span class="mono">${esc(a.version)} · ${a.type}${a.active?' · <span style="color:var(--ok)">running</span>':''}</span></div><div class="row">`+
  (a.active?'':`<button onclick="appAct('use','${a.name}')">Use</button>`)+
  (a.previous?`<button onclick="appAct('rollback','${a.name}')">Switch to ${esc(a.previous[0])}</button>`:'')+
  `<button onclick="exportApp('${a.name}')">Export to USB</button>`+
  (a.active?'':`<button class="danger" onclick="removeApp('${a.name}')">Remove</button>`)+'</div></div>').join(''):'<div class="mono">No apps installed yet.</div>';
 pick('netin','n',A.netinstall.enabled?1:0);$('netinurl').textContent=A.netinstall.enabled?('Upload page: '+(A.netinstall.urls.join('  ')||'(no IPv4 address)')):''}
async function appAct(action,name,extra){try{const r=await api('/api/apps',Object.assign({action,name},extra||{}));msg(action=='use'?'Starting '+name:'Done',3000);await loadApps();return r}catch(e){msg(e.message,5000)}}
async function removeApp(n){if(!confirm('Remove '+n+'?'))return;await appAct('remove',n,{data:confirm('Also delete its saved data?')})}
function sticks(){return A.usb.filter(u=>u.size>0)}
async function exportApp(n){await loadApps();const s=sticks();if(!s.length)return msg('Insert a USB stick first',4000);
 const go=async dev=>{const data=confirm('Include its saved data?');msg('Writing to '+dev+'...',20000);const r=await appAct('export',n,{dev,data});if(r)msg('Wrote '+r.files.join(', ')+' to '+dev,6000);$('usb').innerHTML=''};
 if(s.length==1)return go(s[0].dev);
 $('usb').innerHTML='<label>Export '+esc(n)+' to:</label><div class="row">'+s.map(u=>`<button data-d="${u.dev}">${u.dev} (${(u.size/1e9).toFixed(1)} GB)</button>`).join('')+'</div>';
 $('usb').querySelectorAll('button').forEach(b=>b.onclick=()=>go(b.dataset.d))}
async function scanUsb(){$('usb').innerHTML='<div class="mono">Looking for .gizapp files on USB sticks...</div>';
 try{const r=await api('/api/apps',{action:'scan'});
  if(!r.usb.length){$('usb').innerHTML='<div class="mono">No USB stick found.</div>';return}
  $('usb').innerHTML=r.usb.map(u=>`<div class="usbdev"><b>${u.dev}</b> <span class="mono">${(u.size/1e9).toFixed(1)} GB</span>`+
   (u.error?`<div class="mono">${esc(u.error)}</div>`:(u.packages.length?u.packages.map(p=>`<div class="row"><span style="flex:2;align-self:center">${esc(p.file)}</span><button data-d="${u.dev}" data-f="${esc(p.file)}">Install</button><button data-d="${u.dev}" data-f="${esc(p.file)}" data-u="1">Install and use</button></div>`).join(''):'<div class="mono">No .gizapp files (put them in the top folder or gizmo-apps/).</div>'))+'</div>').join('');
  $('usb').querySelectorAll('button[data-f]').forEach(b=>b.onclick=async()=>{msg('Installing '+b.dataset.f+'...',60000);
   try{const r=await api('/api/apps',{action:'install-usb',dev:b.dataset.d,file:b.dataset.f,use:!!b.dataset.u});msg('Installed '+r.installed+' '+r.version,5000);$('usb').innerHTML='';loadApps()}catch(e){msg(e.message,8000)}})
 }catch(e){$('usb').innerHTML='';msg(e.message,5000)}}
document.querySelectorAll('#netin button').forEach(b=>b.onclick=async()=>{try{await api('/api/netinstall',{enabled:b.dataset.n=='1'});await loadApps()}catch(e){msg(e.message)}});
// On-screen keyboard for text fields (touch-only units have no keyboard).
const K=[['1','2','3','4','5','6','7','8','9','0','-','⌫'],['q','w','e','r','t','y','u','i','o','p','/',':'],['a','s','d','f','g','h','j','k','l','.','?','='],['⇧','z','x','c','v','b','n','m','_','&','#','%'],['http://','https://','.local',':8123','space','Done']];
let field=null,shift=false;
function drawK(){$('osk').innerHTML=K.map(r=>'<div class="r">'+r.map(k=>`<button data-k="${k}">${shift&&k.length==1?k.toUpperCase():k}</button>`).join('')+'</div>').join('');
 $('osk').querySelectorAll('button').forEach(b=>b.onpointerdown=e=>{e.preventDefault();key(b.dataset.k)})}
function key(k){if(!field)return;if(k=='Done'){field.blur();return}if(k=='⇧'){shift=!shift;drawK();return}
 const s=field.selectionStart??field.value.length,e=field.selectionEnd??s;let ins=k=='space'?' ':(shift&&k.length==1?k.toUpperCase():k);
 if(k=='⌫'){if(s==e&&s>0)field.setRangeText('',s-1,s,'end');else field.setRangeText('',s,e,'end')}else field.setRangeText(ins,s,e,'end');
 if(shift&&k.length==1){shift=false;drawK()}}
function hookKb(){document.querySelectorAll('input.kb:not([data-kb])').forEach(el=>{el.dataset.kb=1;
 el.addEventListener('focus',e=>{field=e.target;drawK();$('osk').style.display='block';document.body.classList.add('osk');field.scrollIntoView({block:'center'})});
 el.addEventListener('blur',()=>{setTimeout(()=>{if(document.activeElement!==field){$('osk').style.display='none';document.body.classList.remove('osk')}},50)})})}
hookKb();
document.addEventListener('keydown',e=>{if(e.key=='Escape')act('back')});
load().catch(e=>msg('Could not load: '+e.message,5000));
loadApps().catch(e=>msg('Apps: '+e.message,5000));
</script></body></html>
"""

BLANK_PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Screen off</title>
<style>html,body{margin:0;height:100%;background:#000;cursor:none}</style></head><body>
<script>const T=new URLSearchParams(location.search).get('t');let sent=false;
function wake(e){if(e)e.preventDefault();if(sent)return;sent=true;fetch('/api/wake?t='+T,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})}
addEventListener('pointerdown',wake);addEventListener('touchstart',wake,{passive:false});addEventListener('keydown',wake);</script></body></html>
"""

PIN_PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Pairing</title>
<style>body{margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;background:#0f141a;color:#e7edf3;font:22px system-ui,sans-serif}
#pin{font:700 160px ui-monospace,monospace;letter-spacing:.12em;color:#e9b949;margin:20px 0}button{font:inherit;color:#e7edf3;background:#243041;border:1px solid #2a3442;border-radius:10px;padding:14px 28px}</style></head>
<body><div>Someone wants to install apps on this unit over the network.</div><div id="pin">------</div>
<div id="left">Enter this PIN on the upload page.</div><p><button onclick="back()">Cancel</button></p>
<script>const T=new URLSearchParams(location.search).get('t');
async function tick(){try{const r=await (await fetch('/api/pin?t='+T)).json();document.getElementById('pin').textContent=r.pin||'------';
 document.getElementById('left').textContent=r.pin?('Enter this PIN on the upload page ('+r.left+' s left).'):'PIN expired.'}catch(e){}}
function back(){fetch('/api/action?t='+T,{method:'POST',headers:{'Content-Type':'application/json'},body:'{"action":"back"}'})}
tick();setInterval(tick,1000);document.addEventListener('keydown',e=>{if(e.key=='Escape')back()});</script></body></html>
"""

UPLOAD_PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Gizmo apps</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{margin:0;background:#0f141a;color:#e7edf3;font:17px/1.4 system-ui,sans-serif}main{max-width:640px;margin:0 auto;padding:24px 16px}
h1{font-size:24px}section{background:#18202a;border:1px solid #2a3442;border-radius:12px;padding:16px;margin:16px 0}
button,input{font:inherit;color:#e7edf3;background:#243041;border:1px solid #2a3442;border-radius:8px;padding:10px 14px}
button.primary{background:#3fb27f;border-color:#3fb27f}input[type=text]{width:9em;letter-spacing:.2em;font-family:ui-monospace,monospace}
.mono{font-family:ui-monospace,monospace;font-size:14px;color:#8da0b3}#msg{min-height:1.4em;color:#e9b949}.app{padding:8px 0;border-top:1px solid #2a3442}progress{width:100%}</style></head>
<body><main><h1>Gizmo apps <span class="mono" id="host"></span></h1><div id="msg"></div>
<section id="pair"><p>Pair with the unit first: a PIN appears on its screen.</p>
 <p><button onclick="askPin()">Show PIN on the unit</button></p>
 <p><input id="pin" type="text" inputmode="numeric" maxlength="6" placeholder="PIN" autocomplete="off"> <button class="primary" onclick="confirmPin()">Pair</button></p></section>
<section id="up" hidden><h2>Install or update an app</h2>
 <p><input id="file" type="file" accept=".gizapp"></p>
 <p><label><input id="use" type="checkbox"> Make it the kiosk app</label></p>
 <p><button class="primary" onclick="upload()">Upload and install</button></p><progress id="prog" value="0" max="1" hidden></progress>
 <h2>Installed</h2><div id="apps"></div></section>
<p class="mono">Packages: a .gizapp is a tar.gz with a gizapp.conf manifest - build one with <code>gizmo-app pack &lt;folder&gt;</code>.</p></main>
<script>
const $=id=>document.getElementById(id),H={'X-Gizmo':'1','Content-Type':'application/json'};
const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function msg(t){$('msg').textContent=t}
async function post(p,b){const r=await fetch(p,{method:'POST',headers:H,body:JSON.stringify(b||{})});const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||r.status);return j}
async function status(){const s=await (await fetch('/api/status')).json();$('host').textContent=s.host;$('pair').hidden=s.paired;$('up').hidden=!s.paired;
 if(s.paired)$('apps').innerHTML=s.apps.length?s.apps.map(a=>`<div class="app"><b>${esc(a.title)}</b> <span class="mono">${esc(a.version)} · ${a.type}</span> ${a.active?'<span class="mono">(running)</span>':`<button onclick="useApp('${a.name}')">Use</button>`}</div>`).join(''):'<p class="mono">None yet.</p>'}
async function askPin(){try{await post('/api/pair');msg('Look at the unit and type the PIN shown there.');$('pin').focus()}catch(e){msg(e.message)}}
async function confirmPin(){try{await post('/api/confirm',{pin:$('pin').value.trim()});msg('Paired for 30 minutes.');status()}catch(e){msg(e.message)}}
async function useApp(n){try{await post('/api/use',{name:n});msg('Starting '+n);setTimeout(status,1500)}catch(e){msg(e.message)}}
function upload(){const f=$('file').files[0];if(!f)return msg('Choose a .gizapp file first');
 const x=new XMLHttpRequest();x.open('POST','/api/upload?use='+($('use').checked?1:0));x.setRequestHeader('X-Gizmo','1');x.setRequestHeader('X-Filename',f.name);
 $('prog').hidden=false;x.upload.onprogress=e=>{if(e.lengthComputable)$('prog').value=e.loaded/e.total};
 x.onload=()=>{$('prog').hidden=true;let j={};try{j=JSON.parse(x.responseText)}catch(e){}
  if(x.status==200)msg('Installed '+j.installed+' '+j.version);else if(x.status==401){msg('Pairing expired - pair again');}else msg('Failed: '+(j.error||x.status));status()};
 x.onerror=()=>{$('prog').hidden=true;msg('Upload failed')};msg('Uploading '+f.name+'...');x.send(f)}
status();
</script></body></html>
"""


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *a: (MENU.close(), NET.stop(), os._exit(0)))
    log("listening on 127.0.0.1:%d; gesture %s" % (PORT, INPUTS.gesture))
    if read_conf(KIOSK_CONF).get("KIOSK_NET_INSTALL", "on") != "off":
        NET.start()
    threading.Thread(target=SCREEN.run, daemon=True).start()
    INPUTS.run()


if __name__ == "__main__":
    main()
