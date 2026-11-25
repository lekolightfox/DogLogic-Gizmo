#!/usr/bin/env python3
"""FBG-1701 screen rotation: one transform for the compositor, the touchscreen and the console.

The panel is natively portrait (1200x1920). A rotation is a wlroots output transform
(0/90/180/270); from it follow the libinput touch calibration matrix (written to
/run/gizmo-rotation.env, which the udev rule 99-gizmo-touch.rules imports) and the fbcon
rotation. The current transform is kept in /run/gizmo-rotation for anyone who wants it.

Settings: /etc/conf.d/gizmo-rotate (ROTATE = 0/90/180/270 or auto; SCALE = display size,
e.g. 1.5 makes everything half as big again - set together with the transform).

  gizmo-rotate apply [N]   (root) set rotation N, or the configured one / the sensor's
  gizmo-rotate output      set the current transform on the compositor we run inside
                           (called by gizmo-kiosk-session)
  gizmo-rotate watch       (root) auto-rotation daemon: follow the accelerometer
  gizmo-rotate read        print the accelerometer and its dominant gravity axis
  gizmo-rotate learn N     (root) record the current dominant axis as transform N in
                           ROTATE_MAP (hold the unit so N is right way up first)

Accelerometer: Bosch BMA255 at SMBus 0x10, through the bmc150-accel IIO device that
gizmo-sensors binds, or read directly over i2c-dev if no driver is bound.
"""
import ctypes
import fcntl
import glob
import math
import os
import re
import struct
import subprocess
import sys
import time

CONF = "/etc/conf.d/gizmo-rotate"
STATE = "/run/gizmo-rotation"
TOUCH_ENV = "/run/gizmo-rotation.env"
LAST = "/var/lib/gizmo-rotate/last"

# libinput matrix for each transform (normalised coords). 90 verified.
MATRIX = {
    0: "1 0 0 0 1 0",
    90: "0 -1 1 1 0 0",
    180: "-1 0 1 0 -1 1",
    270: "0 1 0 -1 0 1",
}
# fbcon rotate value showing the console the same way up (90 <-> fbcon=rotate:3 verified).
FBCON = {0: 0, 90: 3, 180: 2, 270: 1}


def log(msg):
    print("gizmo-rotate: " + msg, file=sys.stderr, flush=True)


def load_conf():
    cfg = {
        "ROTATE": "90",
        "ROTATE_DEFAULT": "90",
        "ROTATE_MAP": "",
        "ROTATE_SETTLE": "1.5",
        "ROTATE_MIN_TILT": "15",
        "ROTATE_OUTPUT": "eDP-1",
        "SCALE": "1",
        "KIOSK_RUNTIME_DIR": "/run/kiosk",
    }
    try:
        with open(CONF) as f:
            for line in f:
                m = re.match(r"\s*([A-Z_]+)=(.*)", line)
                if m:
                    cfg[m.group(1)] = m.group(2).strip().strip("\"'")
    except OSError:
        pass
    return cfg


def parse_map(text):
    """'x+:90 x-:270' -> {'x+': 90, 'x-': 270}"""
    out = {}
    for item in text.split():
        key, _, val = item.partition(":")
        if re.fullmatch(r"[xyz][+-]", key) and val.isdigit() and int(val) in MATRIX:
            out[key] = int(val)
    return out


def transform_arg(text):
    n = int(text)
    if n not in MATRIX:
        raise SystemExit("rotation must be 0, 90, 180 or 270")
    return n


# --- accelerometer -------------------------------------------------------------------

class Accel:
    I2C_SLAVE_FORCE, I2C_SMBUS = 0x0706, 0x0720

    def __init__(self):
        self.iio = None
        for d in glob.glob("/sys/bus/iio/devices/iio:device*"):
            try:
                name = open(d + "/name").read().strip()
            except OSError:
                continue
            if name.startswith(("bma2", "bmc150")) and os.path.exists(d + "/in_accel_x_raw"):
                self.iio = d
                break
        self.fd = None
        if not self.iio:
            bus = None
            for a in glob.glob("/sys/bus/i2c/devices/i2c-*/name"):
                if "SMBus I801" in open(a).read():
                    bus = a.split("/")[-2]
            if bus is None:
                raise OSError("no accelerometer: no IIO device and no i801 SMBus")
            self.fd = os.open("/dev/" + bus, os.O_RDWR)
            fcntl.ioctl(self.fd, self.I2C_SLAVE_FORCE, 0x10)
            self.buf = bytearray(34)
            self.bufp = ctypes.addressof((ctypes.c_char * len(self.buf)).from_buffer(self.buf))
            if self._byte(0x00) != 0xFA:
                raise OSError("0x10 is not a BMA255 (chip ID mismatch)")

    def _byte(self, reg):
        fcntl.ioctl(self.fd, self.I2C_SMBUS, struct.pack("BBIP", 1, reg, 2, self.bufp))
        return self.buf[0]

    def read(self):
        """(x, y, z) in raw counts; only direction matters here."""
        if self.iio:
            return tuple(int(open("%s/in_accel_%s_raw" % (self.iio, a)).read()) for a in "xyz")
        out = []
        for reg in (0x02, 0x04, 0x06):  # LSB first: reading it latches the MSB
            lsb, msb = self._byte(reg), self._byte(reg + 1)
            v = (msb << 8) | lsb
            out.append((v - 0x10000 if v & 0x8000 else v) >> 4)  # 12-bit, left-justified
        return tuple(out)

    def source(self):
        return self.iio or "i2c-dev 0x10"


MIN_TILT = 15.0  # degrees from flat; ROTATE_MIN_TILT


def dominant(xyz):
    """Orientation key: the dominant in-plane gravity axis ('x+', 'y-', ...), 'z+'/'z-'
    when the sensor lies (nearly) flat, or None when ambiguous (between two orientations).
    The sensor sits in the body, not the tilting screen: in the table-top stand it reads
    flat (z+), so z+ can be mapped to the stand's rotation."""
    x, y, z = xyz
    ax, ay = abs(x), abs(y)
    big, small = max(ax, ay), min(ax, ay)
    tilt = math.degrees(math.atan2(math.hypot(x, y), abs(z)))
    if tilt < MIN_TILT:
        return "z+" if z > 0 else "z-"
    if big < 2 * small:
        return None
    if ax > ay:
        return "x+" if x > 0 else "x-"
    return "y+" if y > 0 else "y-"


def dominant_any(xyz):
    """Dominant axis including z (for `read`)."""
    i = max(range(3), key=lambda k: abs(xyz[k]))
    return "xyz"[i] + ("+" if xyz[i] > 0 else "-")


# --- applying a rotation -------------------------------------------------------------

def write_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.rename(tmp, path)


def read_file(path):
    try:
        return open(path).read().strip()
    except OSError:
        return None


def compositor_sockets(cfg):
    return [s for s in glob.glob(os.path.join(cfg["KIOSK_RUNTIME_DIR"], "wayland-*"))
            if not s.endswith(".lock")]


def scale_of(cfg):
    """Output scale from SCALE (1-3; anything else -> 1)."""
    try:
        s = float(cfg.get("SCALE", "1"))
    except ValueError:
        return "1"
    return "%g" % s if 1 <= s <= 3 else "1"


def set_output(cfg, n, env=None):
    # wlr-randr calls transform 0 "normal" and rejects "0". The scale makes apps lay out larger
    # (they still render at the panel's native resolution, so text stays sharp).
    r = subprocess.run(["wlr-randr", "--output", cfg["ROTATE_OUTPUT"], "--transform", str(n) if n else "normal",
                        "--scale", scale_of(cfg)],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if r.returncode:
        log("wlr-randr: " + r.stderr.strip())
    return r.returncode == 0


def apply(cfg, n):
    """Make transform n current everywhere. Root only."""
    old_env = read_file(TOUCH_ENV)
    write_atomic(STATE, "%d\n" % n)
    new_env = 'LIBINPUT_CALIBRATION_MATRIX="%s"' % MATRIX[n]
    write_atomic(TOUCH_ENV, new_env + "\n")
    try:
        write_atomic(LAST, "%d\n" % n)
    except OSError:
        pass
    try:
        with open("/sys/class/graphics/fbcon/rotate_all", "w") as f:
            f.write(str(FBCON[n]))
    except OSError:
        pass
    # Running compositor (cage of gizmo-kiosk): turn its output.
    for sock in compositor_sockets(cfg):
        env = dict(os.environ, XDG_RUNTIME_DIR=os.path.dirname(sock),
                   WAYLAND_DISPLAY=os.path.basename(sock))
        set_output(cfg, n, env)
    # Touch: libinput reads the matrix when the device appears, so recreate the uinput
    # device. --nodeps: don't restart the kiosk along with it.
    if old_env != new_env and os.path.exists("/run/openrc/started/gizmo-touch"):
        subprocess.run(["/etc/init.d/gizmo-touch", "--nodeps", "--quiet", "restart"])
    log("rotation %d (touch matrix %s, fbcon %d)" % (n, MATRIX[n], FBCON[n]))


def initial_rotation(cfg):
    """Fixed rotation, or for auto: a sensor reading, else the last one used, else default."""
    if cfg["ROTATE"] != "auto":
        return transform_arg(cfg["ROTATE"])
    rmap = parse_map(cfg["ROTATE_MAP"])
    if rmap:
        try:
            acc = Accel()
            for _ in range(10):
                key = dominant(acc.read())
                if key in rmap:
                    return rmap[key]
                time.sleep(0.1)
        except OSError as e:
            log("accelerometer: %s" % e)
    else:
        log("ROTATE=auto but ROTATE_MAP is empty - run `gizmo-rotate learn` first")
    last = read_file(LAST)
    if last and last.isdigit() and int(last) in MATRIX:
        return int(last)
    return transform_arg(cfg["ROTATE_DEFAULT"])


def watch(cfg):
    rmap = parse_map(cfg["ROTATE_MAP"])
    settle = float(cfg["ROTATE_SETTLE"])
    current = read_file(STATE)
    current = int(current) if current and current.isdigit() else None
    if not rmap:
        log("ROTATE_MAP is empty: nothing to follow. Holding rotation %s." % current)
        while True:
            time.sleep(3600)
    log("following map %s, settle %.1f s" % (rmap, settle))
    acc, candidate, since = None, None, 0.0
    while True:
        try:
            if acc is None:
                # (Re)find the sensor: restarting gizmo-sensors removes the IIO device, and it
                # may come back under another iio:deviceN.
                acc = Accel()
                log("reading %s" % acc.source())
            want = rmap.get(dominant(acc.read()))
        except (OSError, ValueError) as e:
            log("read failed: %s" % e)
            acc = None
            time.sleep(2)
            continue
        now = time.monotonic()
        if want is None or want == current:
            candidate = None
        elif want != candidate:
            candidate, since = want, now
        elif now - since >= settle:
            apply(cfg, want)
            current, candidate = want, None
        time.sleep(0.25)


def learn(cfg, n):
    acc = Accel()
    samples = []
    for _ in range(8):
        samples.append(dominant(acc.read()))
        time.sleep(0.1)
    key = samples[-1]
    if key is None or samples.count(key) < 6:
        raise SystemExit("no steady reading (unit moving or between orientations): %s" % samples)
    rmap = parse_map(cfg["ROTATE_MAP"])  # several poses may share a rotation
    rmap[key] = n
    # In-plane: the opposite direction of the same axis is the opposite rotation.
    if key[0] != "z":
        opposite = key[0] + ("-" if key[1] == "+" else "+")
        rmap[opposite] = (n + 180) % 360
    line = 'ROTATE_MAP="%s"' % " ".join("%s:%d" % kv for kv in sorted(rmap.items()))
    text = open(CONF).read() if os.path.exists(CONF) else ""
    if re.search(r"^#?\s*ROTATE_MAP=.*$", text, re.M):
        text = re.sub(r"^#?\s*ROTATE_MAP=.*$", line, text, count=1, flags=re.M)
    else:
        text += line + "\n"
    with open(CONF, "w") as f:
        f.write(text)
    print("%s -> %d. %s written to %s" % (key, n, line, CONF))


def main(argv):
    global MIN_TILT
    cmd = argv[1] if len(argv) > 1 else "read"
    cfg = load_conf()
    MIN_TILT = float(cfg["ROTATE_MIN_TILT"])
    if cmd == "apply":
        apply(cfg, transform_arg(argv[2]) if len(argv) > 2 else initial_rotation(cfg))
    elif cmd == "output":
        n = read_file(STATE)
        n = int(n) if n and n.isdigit() else transform_arg(cfg["ROTATE_DEFAULT"])
        return 0 if set_output(cfg, n) else 1
    elif cmd == "watch":
        watch(cfg)
    elif cmd == "read":
        acc = Accel()
        print("source: %s, map: %s" % (acc.source(), parse_map(cfg["ROTATE_MAP"]) or "(none)"))
        try:
            while True:
                xyz = acc.read()
                d = dominant(xyz)
                tilt = math.degrees(math.atan2(math.hypot(xyz[0], xyz[1]), abs(xyz[2])))
                print("x %6d  y %6d  z %6d   tilt %4.1f°  dominant %s   in-plane %s"
                      % (xyz + (tilt, dominant_any(xyz), d)), flush=True)
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    elif cmd == "learn" and len(argv) > 2:
        learn(cfg, transform_arg(argv[2]))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
