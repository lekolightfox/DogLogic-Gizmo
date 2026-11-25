#!/usr/bin/env python3
"""FBG-1701 MQTT agent: publishes the Gizmo's sensors to Home Assistant (MQTT discovery)
and accepts a few controls. Independent of whatever kiosk app runs on the screen.

Reads only standard kernel interfaces (set up by the gizmo-sensors service):
  hwmon     temperatures (0x48/0x4a/0x4b), INA226 (0x40), coretemp
  IIO       accelerometer (0x10)
  backlight /sys/class/backlight/gizmo_backlight (the FPGA's; intel_backlight does nothing here)
  LEDs      /sys/class/leds/gizmo:rgb:* (gizmo-leds: 8 RGB zones of the light ring)
  light     ISL29023 ambient light sensor at SMBus 0x44, via i2c-dev (no driver in Alpine's
            kernel); the agent starts its measurements and can drive auto-brightness
  evdev     the gizmo-touch uinput device, for touch activity
  kiosk     /etc/gizmo-kiosk.conf, /etc/conf.d/gizmo-rotate and /run/gizmo-rotation
            (gizmo-kiosk / gizmo-rotate, owned by the kiosk layer)

Transports (both carry the same entities and commands):
  ESPHome native API (default) - Home Assistant discovers the Gizmo by itself (mDNS
            _esphomelib._tcp) and adds it with one click; see gizmo_esphome.py
  MQTT with HA discovery (advanced, off unless [mqtt] has a host) - needs py3-paho-mqtt
Config: /etc/gizmo-agent.conf (optional; see gizmo-agent.conf.example).
GIZMO_AGENT_ROOT (tests only) prefixes every /sys and /proc path.
"""
import configparser
import ctypes
import fcntl
import glob
import json
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time

try:
    import paho.mqtt.client as mqtt  # only needed for the (advanced) MQTT transport
except ImportError:
    mqtt = None

VERSION = "0.5"
ROOT = os.environ.get("GIZMO_AGENT_ROOT", "")
# The touchscreen's input device: our polled uinput driver (gizmo-touch / ft5x-uinput) or
# the kernel's interrupt-driven edt-ft5x06 bound by gizmo-ts.
TOUCH_NAMES = ("FocalTech FT5x Gizmo Touchscreen", "generic ft5x06 (88)")
TEMP_ADDRS = ("0048", "004a", "004b")
# Dominant gravity axis (raw BMA255 axes; IIO axes match) -> name, measured
# with the kiosk layer's gizmo-rotate. [orientation] in the config overrides these.
ORIENTATION_NAMES = {"z+": "table-top", "x+": "landscape", "x-": "landscape (flipped)",
                     "y-": "portrait", "y+": "portrait (flipped)"}
KIOSK_CONF = "/etc/gizmo-kiosk.conf"
ROTATE_CONF = "/etc/conf.d/gizmo-rotate"
ROTATION_NOW = "/run/gizmo-rotation"
ROTATE_MODES = ["auto", "0", "90", "180", "270"]
# Values go into shell-sourced files inside double quotes: allow no quote, $, ` or \.
URL_RE = re.compile(r"^https?://[A-Za-z0-9._~:/?#\[\]@!&()*+,;=%-]{1,240}$")
log = logging.getLogger("gizmo-agent")


def p(path):
    return ROOT + path


def read(path, default=None):
    try:
        with open(p(path)) as f:
            return f.read().strip()
    except OSError:
        return default


def read_num(path, scale=1.0):
    v = read(path)
    try:
        return float(v) * scale
    except (TypeError, ValueError):
        return None


def write(path, value):
    with open(p(path), "w") as f:
        f.write(str(value))


# ---------------------------------------------------------------- hardware

def hwmon_by_i2c(addr):
    """hwmon dir for the i2c device at <bus>-<addr>, whatever its hwmonN number."""
    for d in glob.glob(p("/sys/class/hwmon/hwmon*")):
        target = os.path.basename(os.path.realpath(os.path.join(d, "device")))
        if target.endswith("-" + addr):
            return d[len(ROOT):]
    return None


def hwmon_by_name(name):
    for d in glob.glob(p("/sys/class/hwmon/hwmon*")):
        if read(d[len(ROOT):] + "/name") == name:
            return d[len(ROOT):]
    return None


def iio_by_i2c(addr):
    for d in glob.glob(p("/sys/bus/iio/devices/iio:device*")):
        # no "device" link here: the IIO device sits directly under its i2c client
        target = os.path.basename(os.path.dirname(os.path.realpath(d)))
        if target.endswith("-" + addr):
            return d[len(ROOT):]
    return None


def module_mac():
    """MAC of the compute module's I210 (Portwell 00:90:fb) - the unit's stable ID."""
    macs = []
    for d in sorted(glob.glob(p("/sys/class/net/*"))):
        mac = read(d[len(ROOT):] + "/address", "")
        if mac and mac != "00:00:00:00:00:00" and os.path.basename(d) != "lo":
            macs.append(mac)
    for mac in macs:
        if mac.startswith("00:90:fb"):
            return mac
    return macs[0] if macs else None


def ip_address():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # no packet is sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def i801_bus():
    for f in glob.glob(p("/sys/bus/i2c/devices/i2c-*/name")):
        if read(f[len(ROOT):], "").startswith("SMBus I801"):
            return int(f.split("/i2c-")[-1].split("/")[0])
    return None


class INA226:
    """Read-only INA226 access through i2c-dev, for kernels without ina2xx (Alpine's lts).
    Bus voltage (reg 0x02, 1.25 mV/LSB) and shunt voltage (reg 0x01, 2.5 uV/LSB);
    nothing is written, so the chip keeps its power-on configuration."""
    I2C_SLAVE, I2C_SMBUS = 0x0703, 0x0720
    ADDR = 0x40

    def __init__(self):
        self.fd = None
        self.buf = bytearray(34)
        self.retry_at = 0

    def _word(self, reg):
        addr = ctypes.addressof((ctypes.c_char * len(self.buf)).from_buffer(self.buf))
        # i2c_smbus_ioctl_data: read_write=1, command, size=3 (word data), data*
        fcntl.ioctl(self.fd, self.I2C_SMBUS, struct.pack("BBIP", 1, reg, 3, addr))
        return self.buf[0] << 8 | self.buf[1]  # INA226 sends MSB first

    def read(self):
        if self.fd is None and time.monotonic() < self.retry_at:
            return None
        try:
            if self.fd is None:
                bus = i801_bus()
                if bus is None:
                    return None
                self.fd = os.open("/dev/i2c-%d" % bus, os.O_RDWR)
                fcntl.ioctl(self.fd, self.I2C_SLAVE, self.ADDR)  # EBUSY if a driver owns it
                if self._word(0xFE) != 0x5449 or self._word(0xFF) != 0x2260:
                    raise OSError("0x40 is not an INA226")
            shunt = self._word(0x01)
            if shunt & 0x8000:
                shunt -= 0x10000
            return self._word(0x02) * 1.25e-3, shunt * 2.5e-6
        except OSError as e:
            log.warning("INA226: %s (retrying in 10 min)", e)
            if self.fd is not None:
                os.close(self.fd)
            self.fd = None
            self.retry_at = time.monotonic() + 600
            return None


class ISL29023:
    """Ambient light sensor at SMBus 0x44 through i2c-dev (Alpine's kernel has no isl29018
    driver). Command-I 0x00 = 0xA0 starts continuous ALS measurement; Command-II 0x01 bits
    1:0 = range (1k/4k/16k/64k lux), bits 3:2 = 00 for 16-bit; data at 0x02 (LSB), 0x03.
    Power-on state is all-zero (powered down); a power cycle of the chip resets it, so the
    configuration is re-checked on every read. The range follows the light automatically."""
    I2C_SLAVE, I2C_SMBUS = 0x0703, 0x0720
    ADDR = 0x44
    RANGES = (1000, 4000, 16000, 64000)

    def __init__(self):
        self.fd = None
        self.buf = bytearray(34)
        self.retry_at = 0
        self.range = 1

    def _xfer(self, rw, reg, size, value=0):
        self.buf[0], self.buf[1] = value & 0xFF, value >> 8
        addr = ctypes.addressof((ctypes.c_char * len(self.buf)).from_buffer(self.buf))
        fcntl.ioctl(self.fd, self.I2C_SMBUS, struct.pack("BBIP", rw, reg, size, addr))

    def _byte(self, reg):
        self._xfer(1, reg, 2)
        return self.buf[0]

    def _set(self, reg, value):
        self._xfer(0, reg, 2, value)

    def _configure(self):
        self._set(0x01, self.range)  # 16-bit ADC, current range
        self._set(0x00, 0xA0)        # ALS, continuous
        time.sleep(0.1)              # one 16-bit conversion is ~90 ms

    def read(self):
        """Illuminance in lux, or None."""
        if self.fd is None and time.monotonic() < self.retry_at:
            return None
        try:
            if self.fd is None:
                bus = i801_bus()
                if bus is None:
                    return None
                self.fd = os.open("/dev/i2c-%d" % bus, os.O_RDWR)
                fcntl.ioctl(self.fd, self.I2C_SLAVE, self.ADDR)
                self._configure()
            if self._byte(0x00) != 0xA0 or self._byte(0x01) != self.range:
                self._configure()  # chip was reset (power cycle / bus fault)
            self._xfer(1, 0x02, 3)
            raw = self.buf[0] | self.buf[1] << 8
            lux = raw * self.RANGES[self.range] / 65536.0
            if raw > 60000 and self.range < 3:
                self.range += 1
                self._configure()
            elif raw < 6000 and self.range > 0:
                self.range -= 1
                self._configure()
            return lux
        except OSError as e:
            log.warning("ISL29023: %s (retrying in 10 min)", e)
            if self.fd is not None:
                os.close(self.fd)
            self.fd = None
            self.retry_at = time.monotonic() + 600
            return None


def shell_conf_get(path, key):
    """Value of KEY=... / KEY="..." in a shell-style config file, or None."""
    for line in (read(path, "") or "").splitlines():
        m = re.match(r"\s*%s=(.*)$" % re.escape(key), line)
        if m:
            v = m.group(1).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            return v
    return None


def shell_conf_set(path, key, value):
    """Rewrite only KEY in a shell-style config file (append it if absent), atomically."""
    assert re.match(r'^[^"$`\\\n]*$', value), "unsafe value"
    lines = (read(path, "") or "").splitlines()
    new, done = '%s="%s"' % (key, value), False
    for i, line in enumerate(lines):
        if re.match(r"\s*%s=" % re.escape(key), line):
            lines[i], done = new, True
            break
    if not done:
        lines.append(new)
    real = p(path)
    tmp = real + ".gizmo-agent.tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    try:
        st = os.stat(real)
        os.chmod(tmp, st.st_mode & 0o7777)
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass
    os.replace(tmp, real)


def restart_service(name):
    """Restart an OpenRC service without blocking the MQTT thread."""
    def run():
        try:
            subprocess.run(["rc-service", name, "restart"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log.warning("restarting %s: %s", name, e)
    threading.Thread(target=run, daemon=True).start()


def pick_backlight():
    """The backlight that really drives the panel: a platform/firmware one (gizmo_backlight,
    via the FPGA) before raw ones (intel_backlight has no effect on the Gizmo)."""
    names = sorted(os.path.basename(d) for d in glob.glob(p("/sys/class/backlight/*")))
    rank = {"platform": 0, "firmware": 1, "raw": 2}
    names.sort(key=lambda n: rank.get(read("/sys/class/backlight/%s/type" % n, "raw"), 3))
    return names[0] if names else "gizmo_backlight"


class Backlight:
    def __init__(self, name=None):
        self.base = "/sys/class/backlight/" + (name or pick_backlight())
        self.max = int(read_num(self.base + "/max_brightness") or 0)
        self.saved = None  # brightness to restore on "on"

    def present(self):
        return self.max > 0

    def is_on(self):
        return read(self.base + "/bl_power", "0") == "0" and (read_num(self.base + "/brightness") or 0) > 0

    def brightness255(self):
        v = read_num(self.base + "/brightness") or 0
        if not self.is_on() and self.saved:
            v = self.saved
        return max(1, round(v * 255 / self.max)) if self.max else 0

    def set(self, on, brightness255=None):
        if on:
            if brightness255 is not None:
                v = max(1, round(brightness255 * self.max / 255))
            else:
                v = self.saved or int(read_num(self.base + "/brightness") or 0) or self.max
            write(self.base + "/bl_power", 0)
            write(self.base + "/brightness", v)
            self.saved = None
        else:
            if self.is_on():
                self.saved = int(read_num(self.base + "/brightness") or 0)
            write(self.base + "/brightness", 0)
            try:
                write(self.base + "/bl_power", 4)  # FB_BLANK_POWERDOWN
            except OSError:
                pass


class LedRing:
    """The light ring's RGB zones as kernel multicolour LEDs (multi_intensity "r g b" scaled
    by brightness). Zones are named by their suffix: left-1..4, right-1..4 (top to bottom
    in the table-top orientation)."""
    PREFIX = "gizmo:rgb:"

    def __init__(self):
        self.zones = sorted(os.path.basename(d)[len(self.PREFIX):]
                            for d in glob.glob(p("/sys/class/leds/" + self.PREFIX + "*")))
        self.saved = {}  # zone -> brightness to restore on a plain "on"

    def path(self, zone):
        return "/sys/class/leds/" + self.PREFIX + zone

    def get(self, zone):
        b = int(read_num(self.path(zone) + "/brightness") or 0)
        rgb = [int(v) for v in (read(self.path(zone) + "/multi_intensity", "0 0 0") or "0 0 0").split()]
        return b, rgb

    def set(self, zones, on, brightness=None, rgb=None):
        for z in zones:
            b, _ = self.get(z)
            if rgb is not None:
                write(self.path(z) + "/multi_intensity", "%d %d %d" % tuple(max(0, min(255, int(c))) for c in rgb))
            if not on:
                if b:
                    self.saved[z] = b
                write(self.path(z) + "/brightness", 0)
            else:
                nb = brightness if brightness is not None else (b or self.saved.get(z) or 255)
                write(self.path(z) + "/brightness", max(1, min(255, int(nb))))

    EFFECTS = ("none", "blink", "pulse", "chase")

    def set_brightness(self, zone, b):
        write(self.path(zone) + "/brightness", max(0, min(255, int(b))))

    def run_effect(self, name, level, stop):
        """Animate every zone until `stop` is set. Rates are kept low: each change is an
        SMBus write through the PCA9543, on the bus the touchscreen polls at 60 Hz."""
        zones = self.zones
        if not zones:
            return
        level = level or 255
        n = 0
        while not stop.is_set():
            if name == "blink":       # 1 Hz, 50 %
                for z in zones:
                    self.set_brightness(z, level if n % 2 == 0 else 0)
                dt = 0.5
            elif name == "pulse":     # ~2 s breathing cycle, 5 steps/s
                import math
                b = level * (0.15 + 0.85 * (0.5 - 0.5 * math.cos(2 * math.pi * (n % 10) / 10)))
                for z in zones:
                    self.set_brightness(z, b)
                dt = 0.2
            elif name == "chase":     # one bright zone runs down the left side and up the right
                order = [z for z in zones if z.startswith("left")] + \
                        [z for z in reversed(zones) if z.startswith("right")]
                if n == 0:
                    for z in zones:
                        self.set_brightness(z, level // 8)
                prev, cur = order[(n - 1) % len(order)], order[n % len(order)]
                if n:
                    self.set_brightness(prev, level // 8)
                self.set_brightness(cur, level)
                dt = 0.25
            else:
                return
            n += 1
            stop.wait(dt)

    def state(self, zones):
        """JSON-schema light state for a group of zones (the first lit zone's colour)."""
        vals = [self.get(z) for z in zones]
        lit = [(b, rgb) for b, rgb in vals if b > 0]
        b, rgb = (max(v[0] for v in lit), lit[0][1]) if lit else (self.saved.get(zones[0], 255), vals[0][1])
        return {"state": "ON" if lit else "OFF", "brightness": b, "color_mode": "rgb",
                "color": {"r": rgb[0], "g": rgb[1], "b": rgb[2]}}


class TouchWatcher(threading.Thread):
    """Follows the gizmo-touch evdev device and records the time of the last touch."""
    EVENT = struct.Struct("llHHi")
    EV_KEY, BTN_TOUCH = 0x01, 0x14a

    def __init__(self, on_touch):
        super().__init__(daemon=True)
        self.on_touch = on_touch
        self.last = None

    def find(self):
        text = read("/proc/bus/input/devices", "")
        for block in text.split("\n\n"):
            if any('Name="%s"' % n in block for n in TOUCH_NAMES):
                for line in block.splitlines():
                    if line.startswith("H: Handlers="):
                        for h in line.split("=", 1)[1].split():
                            if h.startswith("event"):
                                return "/dev/input/" + h
        return None

    def run(self):
        while True:
            dev = self.find()
            if not dev:
                time.sleep(10)
                continue
            try:
                with open(ROOT + dev if ROOT else dev, "rb") as f:
                    log.info("touch: watching %s", dev)
                    while True:
                        data = f.read(self.EVENT.size)
                        if len(data) < self.EVENT.size:
                            break
                        _, _, typ, code, value = self.EVENT.unpack(data)
                        if typ == self.EV_KEY and code == self.BTN_TOUCH and value == 1:
                            self.last = time.time()
                            self.on_touch()
            except OSError as e:
                log.warning("touch: %s: %s", dev, e)
            time.sleep(5)


# ---------------------------------------------------------------- agent

class Agent:
    def __init__(self, cfg):
        self.cfg = cfg
        g = cfg["agent"]
        self.interval = g.getfloat("interval", 30)
        self.touch_hold = g.getfloat("touch_hold", 60)
        self.prefix = g.get("discovery_prefix", "homeassistant")
        self.shunt_uohm = g.getfloat("shunt_uohm", 0)
        self.ina = INA226()
        self.allow_reboot = g.getboolean("allow_reboot", True)
        self.allow_kiosk = g.getboolean("allow_kiosk_control", True)
        self.announced = set()
        self.hostname = socket.gethostname().split(".")[0]
        mac = module_mac() or self.hostname
        self.uid = "gizmo_" + mac.replace(":", "").lower()
        self.base = "%s/%s" % (g.get("topic_base", "gizmo"), self.hostname)
        self.avail = self.base + "/availability"
        self.state_topic = self.base + "/state"
        self.mac = mac if ":" in mac else None
        self.names = cfg["names"] if cfg.has_section("names") else {}

        self.backlight = Backlight(g.get("backlight"))
        self.leds = LedRing()
        self.als = ISL29023()
        self.effect, self.effect_level = "none", 255
        self.effect_stop, self.effect_thread = threading.Event(), None
        self.lux = None
        self.auto_file = "/var/lib/gizmo-agent/auto_brightness"
        saved = read(self.auto_file)
        self.auto_bright = (saved == "ON") if saved in ("ON", "OFF") else g.getboolean("auto_brightness", False)
        self.auto_min = g.getint("auto_brightness_min", 20)      # backlight level in the dark
        self.auto_max = g.getint("auto_brightness_max", 255)     # ... at auto_brightness_lux and above
        self.auto_lux = g.getfloat("auto_brightness_lux", 500)
        self.touch = TouchWatcher(self.touched)
        self.touch_active = False
        self.lock = threading.Lock()
        self.cmd_lock = threading.Lock()
        self.wake = threading.Event()

        m = cfg["mqtt"]
        self.mqtt_enabled = m.getboolean("enabled", bool(m.get("host")))
        self.client = None
        if self.mqtt_enabled and mqtt is None:
            log.error("MQTT is configured but paho-mqtt is not installed; MQTT is off")
            self.mqtt_enabled = False
        if self.mqtt_enabled:
            self.setup_mqtt(m)

        e = cfg["esphome"] if cfg.has_section("esphome") else {}
        if not cfg.has_section("bluetooth"):
            cfg.add_section("bluetooth")
        b = cfg["bluetooth"]
        self.esphome = None
        if str(e.get("enabled", "yes")).lower() in ("yes", "true", "on", "1"):
            try:
                sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
                sys.path.insert(1, "/usr/local/lib/gizmo-agent")
                import gizmo_esphome
                self.esphome = gizmo_esphome.ESPHomeServer(
                    self, name=self.hostname, friendly_name=e.get("friendly_name") or self.hostname,
                    mac=self.mac or "", port=int(e.get("port", 6053)),
                    advertise=str(e.get("advertise", "yes")).lower() in ("yes", "true", "on", "1"),
                    ble_proxy=b.getboolean("proxy", True) and os.path.isdir(p("/sys/class/bluetooth/hci0")),
                    ble_active=b.getboolean("active", False))
            except ImportError as err:
                log.error("ESPHome API unavailable (%s); needs py3-protobuf and py3-zeroconf", err)

    def setup_mqtt(self, m):
        try:
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.uid)
        except AttributeError:  # paho-mqtt 1.x
            self.client = mqtt.Client(client_id=self.uid)
        if m.get("username"):
            self.client.username_pw_set(m.get("username"), m.get("password"))
        if m.getboolean("tls", False):
            self.client.tls_set()
        self.client.will_set(self.avail, "offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(1, 60)
        self.broker = (m.get("host", "homeassistant.local"), m.getint("port", 1883))

    # -------------------------------------------------------- readings

    def temps(self):
        out = {}
        for a in TEMP_ADDRS:
            d = hwmon_by_i2c(a)
            if d:
                v = read_num(d + "/temp1_input", 0.001)
                if v is not None:
                    out["temp_" + a[2:]] = round(v, 1)
        d = hwmon_by_name("coretemp")
        if d:
            vals = [read_num(f[len(ROOT):], 0.001) for f in glob.glob(p(d + "/temp*_input"))]
            vals = [v for v in vals if v is not None]
            if vals:
                out["cpu_temp"] = round(max(vals), 1)
        return out

    def power(self):
        out = {}
        d = hwmon_by_i2c("0040")
        if d:
            v = read_num(d + "/in1_input", 0.001)
            if v is not None:
                out["voltage_5v"] = round(v, 3)
            if self.shunt_uohm:  # the driver computes current from the shunt gizmo-sensors set
                c = read_num(d + "/curr1_input", 0.001)
                if c is not None:
                    out["current_5v"] = round(c, 3)
        else:
            r = self.ina.read()
            if r is None:
                return {}
            v, shunt_v = r
            out["voltage_5v"] = round(v, 3)
            out["shunt_mv"] = round(shunt_v * 1000, 3)
            if self.shunt_uohm:
                out["current_5v"] = round(shunt_v / (self.shunt_uohm * 1e-6), 3)
        if "current_5v" in out:
            out["power_5v"] = round(out["voltage_5v"] * out["current_5v"], 2)
        return out

    def accel(self):
        d = iio_by_i2c("0010")
        if not d:
            return {}
        scale = read_num(d + "/in_accel_scale")
        xyz = [read_num(d + "/in_accel_%s_raw" % a) for a in "xyz"]
        if scale is None or None in xyz:
            return {}
        x, y, z = (round(v * scale, 2) for v in xyz)
        # Dominant gravity axis -> physical orientation (ORIENTATION_NAMES, [orientation]).
        axis, val = max(zip("xyz", (x, y, z)), key=lambda t: abs(t[1]))
        key = axis + ("+" if val >= 0 else "-")
        names = dict(ORIENTATION_NAMES)
        if self.cfg.has_section("orientation"):
            names.update(self.cfg["orientation"])
        return {"accel_x": x, "accel_y": y, "accel_z": z, "orientation": names.get(key, key)}

    def light(self):
        out = {}
        if self.lux is not None:
            out["illuminance"] = round(self.lux, 1)
        if self.backlight.present():
            out["auto_brightness"] = "ON" if self.auto_bright else "OFF"
        return out

    def set_auto_brightness(self, on):
        self.auto_bright = on
        try:
            os.makedirs(os.path.dirname(p(self.auto_file)), exist_ok=True)
            with open(p(self.auto_file), "w") as f:
                f.write("ON" if on else "OFF")
        except OSError as e:
            log.warning("saving auto-brightness: %s", e)
        log.info("auto brightness %s", "on" if on else "off")

    def auto_brightness_step(self):
        """Move the backlight towards a log-of-lux target, at most ~10 % of the range per step."""
        if not (self.auto_bright and self.lux is not None and self.backlight.present() and self.backlight.is_on()):
            return
        import math
        frac = min(1.0, math.log10(self.lux + 1) / math.log10(self.auto_lux + 1))
        target = self.auto_min + (self.auto_max - self.auto_min) * frac
        cur = self.backlight.brightness255()
        step = max(1, round(0.1 * (self.auto_max - self.auto_min)))
        if abs(target - cur) < 3:
            return
        new = cur + max(-step, min(step, round(target - cur)))
        self.backlight.set(True, new)

    def kiosk(self):
        """Kiosk layer state: screen transform now, and the settings the agent can change."""
        out = {}
        rot = read(ROTATION_NOW)
        if rot and rot.isdigit():
            out["rotation"] = int(rot)
        if self.allow_kiosk:
            app = shell_conf_get(KIOSK_CONF, "KIOSK_APP")
            if app is not None:
                out["kiosk_app"] = app
                out["kiosk_url"] = shell_conf_get(KIOSK_CONF, "KIOSK_URL") or ""
            mode = shell_conf_get(ROTATE_CONF, "ROTATE")
            if mode is not None:
                out["rotation_mode"] = mode
        return out

    def kiosk_apps(self):
        apps = ["browser", "customapp"]
        if shell_conf_get(KIOSK_CONF, "KIOSK_COMMAND"):  # only a command set up on the unit
            apps.append("command")
        return apps

    def system(self):
        out = {}
        up = float(read("/proc/uptime", "0").split()[0])
        boot = time.time() - up
        out["boot_time"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(boot // 60 * 60))
        la = read("/proc/loadavg")
        if la:
            out["load_1m"] = float(la.split()[0])
        mem = {}
        for line in (read("/proc/meminfo", "") or "").splitlines():
            k, _, v = line.partition(":")
            mem[k] = float(v.split()[0]) if v.split() else 0
        if mem.get("MemTotal"):
            out["memory_used"] = round(100 * (1 - mem.get("MemAvailable", 0) / mem["MemTotal"]), 1)
        try:
            st = os.statvfs(ROOT or "/")
            out["disk_used"] = round(100 * (1 - st.f_bavail / st.f_blocks), 1)
        except OSError:
            pass
        out["ip"] = ip_address()
        return out

    def state(self):
        s = {}
        for f in (self.temps, self.power, self.accel, self.light, self.kiosk, self.system):
            try:
                s.update(f())
            except Exception:  # one broken sensor must not stop the rest
                log.exception("reading %s", f.__name__)
        s["touch"] = "ON" if self.touch_active else "OFF"
        if self.touch.last:
            s["last_touch"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(self.touch.last))
        return s

    # -------------------------------------------------------- discovery

    def device(self):
        dev = {
            "identifiers": [self.uid],
            "name": self.hostname,
            "manufacturer": "Facebook",
            "model": "FBG-1701 (Gizmo)",
            "sw_version": read("/sys/class/dmi/id/bios_version"),
        }
        if self.mac:
            dev["connections"] = [["mac", self.mac]]
        return dev

    def entities(self, state):
        """(component, key, config) for everything currently readable."""
        sensors = {
            "cpu_temp": ("CPU temperature", "temperature", "°C", None),
            "voltage_5v": ("5 V rail voltage", "voltage", "V", "diagnostic"),
            "shunt_mv": ("5 V rail shunt voltage", "voltage", "mV", "diagnostic"),
            "current_5v": ("5 V rail current", "current", "A", None),
            "power_5v": ("5 V rail power", "power", "W", None),
            "accel_x": ("Acceleration X", None, "m/s²", "diagnostic"),
            "accel_y": ("Acceleration Y", None, "m/s²", "diagnostic"),
            "accel_z": ("Acceleration Z", None, "m/s²", "diagnostic"),
            "orientation": ("Orientation", None, None, None),
            "rotation": ("Screen rotation", None, "°", None),
            "illuminance": ("Illuminance", "illuminance", "lx", None),
            "boot_time": ("Last boot", "timestamp", None, "diagnostic"),
            "load_1m": ("Load (1 min)", None, None, "diagnostic"),
            "memory_used": ("Memory used", None, "%", "diagnostic"),
            "disk_used": ("Disk used", None, "%", "diagnostic"),
            "ip": ("IP address", None, None, "diagnostic"),
            "last_touch": ("Last touch", "timestamp", None, None),
        }
        for a in TEMP_ADDRS:
            key = "temp_" + a[2:]
            sensors[key] = (self.names.get("0x" + a[2:], "Temperature 0x" + a[2:]), "temperature", "°C", None)

        out = []
        for key, (name, dclass, unit, cat) in sensors.items():
            if key not in state and key not in self.announced and key != "last_touch":
                continue
            # default(None): a sensor that drops off the bus shows "unknown", not a template error
            c = {"name": name, "value_template": "{{ value_json.%s | default(None) }}" % key}
            if dclass:
                c["device_class"] = dclass
            if unit:
                c["unit_of_measurement"] = unit
                if key != "rotation":
                    c["state_class"] = "measurement"
            if cat:
                c["entity_category"] = cat
            if key.startswith("accel_"):
                c["enabled_by_default"] = False
            out.append(("sensor", key, c))

        out.append(("binary_sensor", "touch", {
            "name": "Touch activity", "device_class": "occupancy",
            "value_template": "{{ value_json.touch }}",
        }))
        if self.backlight.present():
            out.append(("light", "screen", {
                "name": "Screen", "schema": "json", "brightness": True,
                "supported_color_modes": ["brightness"],
                "command_topic": self.base + "/screen/set",
                "state_topic": self.base + "/screen",
            }))
        if "kiosk_app" in state:
            apps = self.kiosk_apps()
            if state["kiosk_app"] not in apps:
                apps.append(state["kiosk_app"])
            out.append(("select", "kiosk_app", {
                "name": "Kiosk app", "options": apps, "entity_category": "config",
                "value_template": "{{ value_json.kiosk_app }}",
                "command_topic": self.base + "/kiosk_app/set",
            }))
            out.append(("text", "kiosk_url", {
                "name": "Kiosk URL", "max": 240, "pattern": URL_RE.pattern,
                "entity_category": "config",
                "value_template": "{{ value_json.kiosk_url }}",
                "command_topic": self.base + "/kiosk_url/set",
            }))
        if "rotation_mode" in state:
            modes = list(ROTATE_MODES)
            if state["rotation_mode"] not in modes:
                modes.append(state["rotation_mode"])
            out.append(("select", "rotation_mode", {
                "name": "Rotation mode", "options": modes, "entity_category": "config",
                "value_template": "{{ value_json.rotation_mode }}",
                "command_topic": self.base + "/rotation_mode/set",
            }))
        if "auto_brightness" in state:
            out.append(("switch", "auto_brightness", {
                "name": "Auto brightness", "entity_category": "config",
                "value_template": "{{ value_json.auto_brightness }}",
                "command_topic": self.base + "/auto_brightness/set",
            }))
        if self.leds.zones:
            out.append(("light", "led_ring", {
                "name": "LED ring", "schema": "json", "brightness": True,
                "supported_color_modes": ["rgb"],
                "effect": True, "effect_list": list(LedRing.EFFECTS),
                "command_topic": self.base + "/led_ring/set",
                "state_topic": self.base + "/led_ring",
            }))
            for z in self.leds.zones:  # per zone, off by default to keep HA tidy
                out.append(("light", "led_" + z.replace("-", "_"), {
                    "name": "LED " + z.replace("-", " "), "schema": "json", "brightness": True,
                    "supported_color_modes": ["rgb"], "enabled_by_default": False,
                    "command_topic": "%s/led/%s/set" % (self.base, z),
                    "state_topic": "%s/led/%s" % (self.base, z),
                }))
        if self.allow_reboot:
            out.append(("button", "reboot", {
                "name": "Reboot", "device_class": "restart", "entity_category": "config",
                "command_topic": self.base + "/reboot",
            }))
        return out

    def publish_discovery(self, state=None):
        state = state if state is not None else self.state()
        entities = self.entities(state)
        self.announced |= {key for _, key, _ in entities}
        dev = self.device()
        for comp, key, c in entities:
            c = dict(c)
            c["unique_id"] = "%s_%s" % (self.uid, key)
            c.setdefault("state_topic", self.state_topic)
            c["availability_topic"] = self.avail
            c["device"] = dev
            c["origin"] = {"name": "gizmo-agent", "sw_version": VERSION}
            topic = "%s/%s/%s/%s/config" % (self.prefix, comp, self.uid, key)
            self.client.publish(topic, json.dumps(c), qos=1, retain=True)
        log.info("published discovery for %d entities", len(entities))

    # -------------------------------------------------------- MQTT

    def on_connect(self, client, userdata, flags, rc, properties=None):
        if getattr(rc, "is_failure", rc != 0):
            log.error("MQTT connect failed: %s", rc)
            return
        log.info("connected to %s:%d", *self.broker)
        client.subscribe([(self.prefix + "/status", 1), (self.base + "/screen/set", 1),
                          (self.base + "/reboot", 1), (self.base + "/kiosk_app/set", 1),
                          (self.base + "/led_ring/set", 1), (self.base + "/led/+/set", 1),
                          (self.base + "/auto_brightness/set", 1),
                          (self.base + "/kiosk_url/set", 1), (self.base + "/rotation_mode/set", 1)])
        self.publish_discovery()
        client.publish(self.avail, "online", qos=1, retain=True)
        self.wake.set()

    def on_message(self, client, userdata, msg):
        payload = msg.payload.decode(errors="replace").strip()
        if msg.topic == self.prefix + "/status":
            if payload == "online":  # HA restarted: re-announce
                self.publish_discovery()
                client.publish(self.avail, "online", qos=1, retain=True)
                self.wake.set()
            return
        if msg.topic.startswith(self.base + "/"):
            self.command(msg.topic[len(self.base) + 1:], payload)

    def command(self, name, payload):
        """Run a command from any transport and log rejections. `name` is the command
        topic below gizmo/<host>/ (e.g. "led_ring/set"), payload as MQTT would carry it."""
        try:
            with self.cmd_lock:  # transports may deliver commands concurrently
                self.handle_command(name, payload)
        except ValueError as e:  # rejected command (includes bad JSON)
            log.warning("%s: %s", name, e)
        except Exception:
            log.exception("handling %s", name)
        self.wake.set()  # publish the new state everywhere

    def handle_command(self, name, payload):
        if name == "led_ring/set" or (name.startswith("led/") and name.endswith("/set")):
            zone = name[len("led/"):-len("/set")] if name.startswith("led/") else None
            if zone is not None and zone not in self.leds.zones:
                raise ValueError("no LED zone %r" % zone)
            cmd = json.loads(payload)
            if not isinstance(cmd, dict):
                raise ValueError("expected a JSON object")
            color = cmd.get("color")
            rgb = (color.get("r", 0), color.get("g", 0), color.get("b", 0)) if isinstance(color, dict) else None
            on = cmd.get("state", "ON") == "ON"
            effect = cmd.get("effect")
            if effect is not None and effect not in LedRing.EFFECTS:
                raise ValueError("unknown effect %r" % effect)
            if zone or not on or effect == "none":
                self.stop_effect()  # a zone command, "off" or "none" ends the ring effect
            elif self.effect != "none" and effect is None:
                self.stop_effect(keep=True)  # new colour/brightness: restart it with them
                effect = self.effect
            self.leds.set([zone] if zone else self.leds.zones, on, cmd.get("brightness"), rgb)
            if not zone and on and effect not in (None, "none"):
                self.start_effect(effect, cmd.get("brightness") or self.leds.state(self.leds.zones)["brightness"])
        elif name == "auto_brightness/set":
            if payload not in ("ON", "OFF"):
                raise ValueError("expected ON or OFF")
            self.set_auto_brightness(payload == "ON")
        elif name == "screen/set":
            cmd = json.loads(payload)
            if not isinstance(cmd, dict):
                raise ValueError("expected a JSON object")
            if self.auto_bright and "brightness" in cmd:  # a manual level wins over auto
                self.set_auto_brightness(False)
            self.backlight.set(cmd.get("state", "ON") == "ON", cmd.get("brightness"))
        elif name == "kiosk_app/set" and self.allow_kiosk:
            if payload not in self.kiosk_apps():
                raise ValueError("kiosk app %r not allowed" % payload)
            self.set_kiosk("KIOSK_APP", payload)
        elif name == "kiosk_url/set" and self.allow_kiosk:
            if not URL_RE.match(payload):
                raise ValueError("kiosk URL rejected (http/https, no quotes or spaces)")
            self.set_kiosk("KIOSK_URL", payload)
        elif name == "rotation_mode/set" and self.allow_kiosk:
            if payload not in ROTATE_MODES:
                raise ValueError("rotation mode %r not allowed" % payload)
            log.info("rotation mode -> %s", payload)
            shell_conf_set(ROTATE_CONF, "ROTATE", payload)
            restart_service("gizmo-rotate")
        elif name == "reboot" and payload == "PRESS" and self.allow_reboot:
            log.warning("reboot requested")
            if self.mqtt_enabled:
                self.client.publish(self.avail, "offline", qos=1, retain=True)
            threading.Timer(1, subprocess.Popen, [["/sbin/reboot"]]).start()
        else:
            raise ValueError("unknown or disabled command")

    def set_kiosk(self, key, value):
        if shell_conf_get(KIOSK_CONF, key) == value:
            return
        log.info("kiosk %s -> %s", key, value)
        shell_conf_set(KIOSK_CONF, key, value)
        restart_service("gizmo-kiosk")  # the session re-reads the file on every launch
        self.wake.set()

    def start_effect(self, name, level):
        self.stop_effect()
        self.effect, self.effect_level = name, level
        self.effect_stop = threading.Event()
        self.effect_thread = threading.Thread(target=self._effect, args=(name, level, self.effect_stop), daemon=True)
        self.effect_thread.start()
        log.info("LED effect %s", name)

    def _effect(self, name, level, stop):
        try:
            self.leds.run_effect(name, level, stop)
        except OSError as e:
            log.warning("LED effect %s: %s", name, e)

    def stop_effect(self, keep=False):
        """End a running effect and put every zone back at its level."""
        if self.effect_thread:
            self.effect_stop.set()
            self.effect_thread.join(2)
            self.effect_thread = None
            for z in self.leds.zones:
                self.leds.set_brightness(z, self.effect_level)
        if not keep:
            self.effect = "none"

    def light_states(self):
        """{entity key: JSON-schema light state} for the screen and the LED ring/zones."""
        out = {}
        if self.backlight.present():
            out["screen"] = {"state": "ON" if self.backlight.is_on() else "OFF",
                             "brightness": self.backlight.brightness255()}
        if self.leds.zones:
            ring = self.leds.state(self.leds.zones)
            if self.effect != "none":  # mid-animation readings flicker; report the effect's level
                ring.update(state="ON", brightness=self.effect_level)
            ring["effect"] = self.effect
            out["led_ring"] = ring
            for z in self.leds.zones:
                out["led_" + z.replace("-", "_")] = self.leds.state([z])
        return out

    def publish_lights(self, lights):
        for key, st in lights.items():
            if key == "screen":
                topic = self.base + "/screen"
            elif key == "led_ring":
                topic = self.base + "/led_ring"
            else:
                topic = "%s/led/%s" % (self.base, key[len("led_"):].replace("_", "-"))
            self.client.publish(topic, json.dumps(st), qos=1, retain=True)

    def touched(self):
        with self.lock:
            if not self.touch_active:
                self.touch_active = True
                self.wake.set()

    def run(self):
        self.touch.start()
        if self.mqtt_enabled:
            self.client.connect_async(*self.broker, keepalive=60)
            self.client.loop_start()
        if self.esphome:
            self.esphome.start()
        last_pub, last_rot = 0, read(ROTATION_NOW)
        while True:
            with self.lock:
                if self.touch_active and (self.touch.last or 0) < time.time() - self.touch_hold:
                    self.touch_active = False
                    self.wake.set()
            rot = read(ROTATION_NOW)
            self.lux = self.als.read()
            try:
                self.auto_brightness_step()
            except OSError as e:
                log.warning("auto brightness: %s", e)
            due = self.wake.is_set() or rot != last_rot or time.time() - last_pub >= self.interval
            self.wake.clear()
            last_rot = rot
            mqtt_up = self.mqtt_enabled and self.client.is_connected()
            if due and (mqtt_up or self.esphome):
                state, lights = self.state(), self.light_states()
                if mqtt_up:
                    if set(state) - self.announced:  # a sensor came (back) onto the bus
                        self.publish_discovery(state)
                    self.client.publish(self.state_topic, json.dumps(state), qos=0, retain=True)
                    self.publish_lights(lights)
                if self.esphome:
                    self.esphome.update(state, lights)
                last_pub = time.time()
            timeout = 2  # rotation changes show up within 2 s
            if self.touch_active:  # wake in time to clear the binary sensor
                timeout = min(timeout, max(0.5, (self.touch.last or 0) + self.touch_hold - time.time() + 0.5))
            self.wake.wait(timeout)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    path = sys.argv[1] if len(sys.argv) > 1 else "/etc/gizmo-agent.conf"
    cfg = configparser.ConfigParser(interpolation=None)  # passwords may contain %
    if not cfg.read(path):
        log.info("no %s - using defaults (ESPHome API on, MQTT off)", path)
    for s in ("agent", "mqtt", "esphome", "bluetooth"):
        if not cfg.has_section(s):
            cfg.add_section(s)
    Agent(cfg).run()


if __name__ == "__main__":
    main()
