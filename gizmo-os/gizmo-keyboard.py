#!/usr/bin/env python3
"""gizmo-keyboard: on-screen keyboard for the kiosk browser.

Started by gizmo-kiosk-session when the compositor is sway (cage has no layer shell or input
method support). It shows itself when a text field gets the focus and hides when it loses it:

  zwp_input_method_v2      tells us a text field is active, and its kind (number, password...)
  zwlr_layer_shell_v1      a strip at the bottom of the panel; sway shrinks the page above it
  zwp_virtual_keyboard_v1  types: real key presses on a US layout, so every web page takes them

A tap on Shift
capitalises the next letter, holding it capitalises while held (two fingers work at once), a
double tap locks caps. Hide leaves a small key in the corner that brings the keyboard back (the browser
says nothing when the same field is tapped again). Sizes are in units of u (1 on the panel's 1920x1200).

Speaks the Wayland wire protocol directly; needs only python3 and py3-cairo.
usage: gizmo-keyboard [output]     (output: connector to show on, default eDP-1)
"""
import array
import collections
import mmap
import os
import select
import signal
import socket
import struct
import sys
import time

import cairo

BG, DIVIDER, KEYCAP, KEYLINE = "#141920", "#262d38", "#2a323d", "#3a4452"
BRAND, OK, WHITE, DARK = "#f5a623", "#22c55e", "#ffffff", "#111111"

LETTERS = ["1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm-."]
SYMBOLS = ["1234567890", "-/:;()&@\",", "_#*+=!?'.$", "%^~`|\\<>[]{}"]
NUMBERS = ["123", "456", "789", ".0-"]
# content_type purposes that get the number pad: digits, number, pin
NUMBER_PURPOSES = (2, 3, 9)

HIDE_DELAY = 0.15     # moving from one field to the next must not make the page jump
CAPS_TAP = 0.4
REPEAT_DELAY, REPEAT_EVERY = 0.5, 0.06

# evdev key codes on a US layout: character -> (code, shifted)
CODES = {}
for first, plain, shifted in ((2, "1234567890-=", "!@#$%^&*()_+"), (16, "qwertyuiop[]", "QWERTYUIOP{}"),
                              (30, "asdfghjkl;'`", 'ASDFGHJKL:"~'), (43, "\\zxcvbnm,./", "|ZXCVBNM<>?")):
    for i, (a, b) in enumerate(zip(plain, shifted)):
        CODES[a], CODES[b] = (first + i, False), (first + i, True)
CODES[" "] = (57, False)
KEY_BACKSPACE, KEY_ENTER = 14, 28
KEYMAP = (b'xkb_keymap { xkb_keycodes { include "evdev+aliases(qwerty)" }; '
          b'xkb_types { include "complete" }; xkb_compat { include "complete" }; '
          b'xkb_symbols { include "pc+us+inet(evdev)" }; };\0')


def log(msg):
    print("gizmo-keyboard: " + msg, file=sys.stderr, flush=True)


# --- Wayland wire protocol -----------------------------------------------------------

class Wayland:
    def __init__(self):
        path = os.environ.get("WAYLAND_DISPLAY", "wayland-0")
        if not path.startswith("/"):
            path = os.path.join(os.environ["XDG_RUNTIME_DIR"], path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.buf = b""
        self.next_id = 2
        self.free = []
        self.handlers = {1: self._display}

    def new(self, handler=None):
        oid = self.free.pop() if self.free else self.next_id
        if oid == self.next_id:
            self.next_id += 1
        self.handlers[oid] = handler
        return oid

    def _display(self, op, body):
        if op == 0:
            oid, code, n = struct.unpack_from("<III", body)
            raise ConnectionError("compositor error %d on object %d: %s"
                                  % (code, oid, body[12:12 + n - 1].decode(errors="replace")))
        oid, = struct.unpack("<I", body)
        self.handlers.pop(oid, None)
        self.free.append(oid)

    def request(self, oid, op, *args, fd=None):
        out = b""
        for a in args:
            if isinstance(a, str):
                a = a.encode() + b"\0"
                out += struct.pack("<I", len(a)) + a + b"\0" * (-len(a) % 4)
            else:
                out += struct.pack("<I", a & 0xffffffff)
        msg = struct.pack("<II", oid, (len(out) + 8) << 16 | op) + out
        if fd is None:
            self.sock.sendall(msg)
        else:
            self.sock.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))])

    def read(self):
        # wl_keyboard is never bound, so no event we receive carries a file descriptor.
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("compositor gone")
        self.buf += data
        while len(self.buf) >= 8:
            oid, word = struct.unpack_from("<II", self.buf)
            size = word >> 16
            if len(self.buf) < size:
                break
            body, self.buf = self.buf[8:size], self.buf[size:]
            handler = self.handlers.get(oid)
            if handler:
                handler(word & 0xffff, body)

    def roundtrip(self):
        done = []
        self.request(1, 0, self.new(lambda op, body: done.append(1)))
        while not done:
            self.read()


# --- keys and drawing ----------------------------------------------------------------

def rgb(c):
    return tuple(int(c[i:i + 2], 16) / 255 for i in (1, 3, 5))


def mix(c, a, under=BG):
    return tuple(x * a + y * (1 - a) for x, y in zip(rgb(c), rgb(under)))


class Key:
    def __init__(self, name, x, y, w, h, size=36):
        self.name, self.x, self.y, self.w, self.h, self.size = name, x, y, w, h, size
        self.held = 0


class Keyboard:
    def __init__(self, output):
        self.wl = Wayland()
        self.want_output = output
        self.globals = {}
        self.outputs = {}           # wl_output id -> {name, w, h, transform, scale}
        self.surface = self.layer = 0
        self.canvas = None
        self.buffers = []           # [wl_buffer id, busy, mmap]
        self.dirty = []
        self.contacts = {}          # touch id (or "pointer") -> Key
        self.pointer = self.touch = 0
        self.pointer_pos = (0, 0)
        self.active = self.pending_active = self.activated = False
        self.purpose = self.pending_purpose = 0
        self.hide_at = self.repeat_at = None
        self.width = 0
        self.mini = False           # hidden by the user: only the corner key
        self.keys = []
        self.reset_layers()
        self.bind()

    def reset_layers(self):
        self.shifted = self.caps = self.shift_down = self.typed_while_shift = self.symbols = False
        self.last_shift = 0

    def bind(self):
        wl = self.wl
        reg = wl.new(self.on_registry)
        self.registry = reg
        wl.request(1, 1, reg)
        wl.roundtrip()
        need = {"wl_compositor": 4, "wl_shm": 1, "wl_seat": 5, "zwlr_layer_shell_v1": 1,
                "zwp_input_method_manager_v2": 1, "zwp_virtual_keyboard_manager_v1": 1}
        missing = [n for n in need if n not in self.globals]
        if missing:
            sys.exit("gizmo-keyboard: the compositor lacks " + ", ".join(missing))
        ids = {}
        for n, version in need.items():
            ids[n] = wl.new(self.on_seat if n == "wl_seat" else None)
            wl.request(reg, 0, self.globals[n], n, version, ids[n])
        self.compositor, self.shm, self.seat = ids["wl_compositor"], ids["wl_shm"], ids["wl_seat"]
        self.shell = ids["zwlr_layer_shell_v1"]
        self.im = wl.new(self.on_input_method)
        wl.request(ids["zwp_input_method_manager_v2"], 0, self.seat, self.im)
        self.vk = wl.new()
        wl.request(ids["zwp_virtual_keyboard_manager_v1"], 0, self.seat, self.vk)
        fd = os.memfd_create("keymap")
        os.write(fd, KEYMAP)
        wl.request(self.vk, 0, 1, len(KEYMAP), fd=fd)
        os.close(fd)
        wl.roundtrip()

    # --- events

    def on_registry(self, op, body):
        name, = struct.unpack_from("<I", body)
        if op == 1:
            for oid, o in list(self.outputs.items()):
                if o["global"] == name:
                    del self.outputs[oid]
            return
        n, = struct.unpack_from("<I", body, 4)
        iface = body[8:8 + n - 1].decode()
        if iface == "wl_output":
            oid = self.wl.new()
            o = self.outputs[oid] = {"global": name, "name": "", "w": 1200, "h": 1920, "t": 0, "scale": 1}
            self.wl.handlers[oid] = lambda op, b: self.on_output(o, op, b)
            self.wl.request(self.registry, 0, name, iface, 4, oid)
        else:
            self.globals[iface] = name

    def on_output(self, o, op, body):
        if op == 0:
            o["t"], = struct.unpack("<i", body[-4:])
        elif op == 1:
            flags, w, h = struct.unpack_from("<Iii", body)
            if flags & 1:
                o["w"], o["h"] = w, h
        elif op == 3:
            o["scale"], = struct.unpack("<i", body)
        elif op == 4:
            n, = struct.unpack_from("<I", body)
            o["name"] = body[4:4 + n - 1].decode()
        elif op == 2 and self.layer and self.width:
            self.resize(self.width)     # turned or rescaled while shown

    def on_seat(self, op, body):
        if op != 0:
            return
        caps, = struct.unpack("<I", body)
        # Devices come and go (gizmo-rotate restarts gizmo-touch).
        for bit, attr, create, release, handler in ((1, "pointer", 0, 1, self.on_pointer),
                                                    (4, "touch", 2, 0, self.on_touch)):
            have = getattr(self, attr)
            if caps & bit and not have:
                have = self.wl.new(handler)
                self.wl.request(self.seat, create, have)
                setattr(self, attr, have)
            elif have and not caps & bit:
                self.wl.request(have, release)
                self.wl.handlers[have] = None
                setattr(self, attr, 0)
                self.drop_contacts()

    def on_input_method(self, op, body):
        if op == 0:
            self.pending_active, self.pending_purpose, self.activated = True, 0, True
        elif op == 1:
            self.pending_active = False
        elif op == 4:
            self.pending_purpose = struct.unpack("<II", body)[1]
        elif op == 5:
            if self.pending_active:
                self.hide_at = None
                was = self.purpose in NUMBER_PURPOSES
                fresh = not self.active or not self.layer
                self.purpose = self.pending_purpose
                if self.mini and self.activated:
                    self.hide()             # another field: the whole keyboard again
                if not self.layer:
                    self.reset_layers()
                    self.show()
                elif fresh or was != (self.purpose in NUMBER_PURPOSES):
                    self.reset_layers()
                    if self.width:
                        self.resize(self.width)
            elif self.active:
                self.hide_at = time.monotonic() + HIDE_DELAY
            self.active, self.activated = self.pending_active, False
        elif op == 6:
            sys.exit("gizmo-keyboard: another input method is running")

    def on_touch(self, op, body):
        if op == 0:
            _, _, surface, tid, x, y = struct.unpack("<IIIiii", body)
            if surface == self.surface:
                self.press(tid, x / 256, y / 256)
        elif op == 1:
            self.release(struct.unpack("<IIi", body)[2])
        elif op == 2:
            _, tid, x, y = struct.unpack("<Iiii", body)
            self.move(tid, x / 256, y / 256)
        elif op == 4:
            self.drop_contacts()

    def on_pointer(self, op, body):
        if op == 0:
            self.pointer_pos = tuple(v / 256 for v in struct.unpack("<IIii", body)[2:])
        elif op == 2:
            self.pointer_pos = tuple(v / 256 for v in struct.unpack("<Iii", body)[1:])
            self.move("pointer", *self.pointer_pos)
        elif op == 3:
            _, _, button, state = struct.unpack("<IIII", body)
            if button == 0x110:
                self.press("pointer", *self.pointer_pos) if state else self.release("pointer")

    # --- the strip

    def output(self):
        for oid, o in self.outputs.items():
            if o["name"] == self.want_output:
                return oid, o
        return 0, next(iter(self.outputs.values()), {"w": 1920, "h": 1200, "t": 0, "scale": 1})

    def show(self, mini=False):
        wl = self.wl
        self.mini = mini
        oid, _ = self.output()
        self.surface, self.layer = wl.new(), wl.new(self.on_layer)
        wl.request(self.compositor, 0, self.surface)
        wl.request(self.shell, 0, self.layer, self.surface, oid, 2, "gizmo-keyboard")
        if mini:
            wl.request(self.layer, 1, 2 | 8)    # bottom, right
            wl.request(self.layer, 0, round(130 * self.u), round(100 * self.u))
        else:
            wl.request(self.layer, 1, 2 | 4 | 8)    # bottom, left, right
            wl.request(self.layer, 0, 0, 10)        # width: the output's; height follows
        wl.request(self.surface, 6)

    def on_layer(self, op, body):
        if op == 1:
            self.hide()
            return
        serial, w, _ = struct.unpack("<III", body)
        self.wl.request(self.layer, 6, serial)
        if w and w != self.width:
            self.resize(w)

    def hide(self):
        self.hide_at = None
        if not self.layer:
            return
        self.drop_contacts()
        self.wl.request(self.layer, 7)
        self.wl.request(self.surface, 0)
        for oid in (self.layer, self.surface):
            self.wl.handlers[oid] = None
        self.drop_buffers()
        self.surface = self.layer = self.width = 0
        self.canvas = None
        self.mini = False

    def drop_buffers(self):
        for b in self.buffers:
            self.wl.request(b[0], 0)
            self.wl.handlers[b[0]] = None
        self.buffers = []

    def resize(self, width):
        """Lay the keys out for this width and make canvas and buffers to match."""
        self.drop_contacts()
        self.width = width
        _, o = self.output()
        w, h = (o["h"], o["w"]) if o["t"] & 1 else (o["w"], o["h"])
        height = width * h / w
        if not self.mini:
            self.u = min(max(width, height) / 1920, min(width, height) / 1200)
        self.height = self.layout()
        self.scale = max(1, o["scale"])
        pw, ph = self.width * self.scale, self.height * self.scale
        self.drop_buffers()
        self.canvas = cairo.ImageSurface(cairo.FORMAT_RGB24, pw, ph)
        self.cr = cairo.Context(self.canvas)
        self.cr.scale(self.scale, self.scale)
        self.cr.select_font_face("DejaVu Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        stride = pw * 4
        size = stride * ph
        fd = os.memfd_create("gizmo-keyboard")
        os.ftruncate(fd, size * 2)
        pool = self.wl.new()
        self.wl.request(self.shm, 0, pool, size * 2, fd=fd)
        mem = mmap.mmap(fd, size * 2)
        os.close(fd)
        for i in (0, 1):
            b = [0, False, memoryview(mem)[i * size:(i + 1) * size]]
            b[0] = self.wl.new(lambda op, body, b=b: b.__setitem__(1, False))
            self.wl.request(pool, 0, b[0], i * size, pw, ph, stride, 1)
            self.buffers.append(b)
        self.wl.request(pool, 1)
        self.wl.handlers[pool] = None
        self.wl.request(self.layer, 0, self.width if self.mini else 0, self.height)
        self.wl.request(self.layer, 2, 0 if self.mini else self.height)
        self.wl.request(self.surface, 8, self.scale)
        self.redraw()

    def layout(self):
        u, gap, pad = self.u, 10 * self.u, 20 * self.u
        self.keys = keys = []
        if self.mini:
            m = 8 * u
            keys.append(Key("⌨", m, m, self.width - 2 * m, round(100 * u) - 2 * m, 44))
            return round(100 * u)
        y = pad
        number = self.purpose in NUMBER_PURPOSES
        sheet = 640 * u if number else min(self.width - 40 * u, 1500 * u)
        sheet = min(sheet, self.width - 40 * u)
        left = (self.width - sheet) / 2
        high = (76 if number else 84) * u

        def row(names, widths, sizes=None):
            nonlocal y
            x = left + (sheet - sum(widths) - gap * (len(names) - 1)) / 2
            for i, (n, w) in enumerate(zip(names, widths)):
                keys.append(Key(n, x, y, w, high, sizes[i] if sizes else 36))
                x += w + gap
            y += high + gap

        if number:
            k = (sheet - 2 * gap) / 3
            for r in NUMBERS:
                row(r, [k] * 3)
            row(["Hide", "⌫", "Enter"], [k] * 3, [26, 36, 26])
        else:
            k = (sheet - 9 * gap) / 10
            for r in SYMBOLS if self.symbols else LETTERS:
                row(r, [min(k, (sheet - gap * (len(r) - 1)) / len(r))] * len(r))
            row(["⇧", "?123", "Space", "⌫", "Hide", "Enter"],
                [k * 1.5, k * 1.5, k * 2.5 + 4 * gap, k * 1.5, k * 1.5, k * 1.5],
                [36, 26, 26, 36, 26, 26])
        return round(y - gap + pad)

    def label(self, key):
        if key.name == "?123" and self.symbols:
            return "ABC"
        if self.upper() and len(key.name) == 1 and "a" <= key.name <= "z":
            return key.name.upper()
        return key.name

    def draw(self, key):
        cr, u = self.cr, self.u
        fill, line, text, border = rgb(KEYCAP), rgb(KEYLINE), rgb(WHITE), max(1, u)
        if key.name == "Enter":
            fill, line, border = mix(OK, 0.5 if key.held else 0.25), rgb(OK), 2 * u
        elif key.name == "⇧" and self.symbols:
            fill, line, text = mix(KEYCAP, 0.35), mix(KEYLINE, 0.35), mix(WHITE, 0.35)
        elif key.name == "⇧" and self.caps or key.held:
            fill, text = rgb(BRAND), rgb(DARK)
        elif key.name == "⇧" and self.shifted:
            fill = mix(BRAND, 0.35)
        x, y, w, h, r = key.x, key.y, key.w, key.h, 10 * u
        cr.set_source_rgb(*rgb(BG))
        cr.rectangle(x - 1, y - 1, w + 2, h + 2)
        cr.fill()
        b = border / 2
        cr.new_sub_path()
        cr.arc(x + w - r - b, y + r + b, r, -1.5708, 0)
        cr.arc(x + w - r - b, y + h - r - b, r, 0, 1.5708)
        cr.arc(x + r + b, y + h - r - b, r, 1.5708, 3.14159)
        cr.arc(x + r + b, y + r + b, r, 3.14159, 4.71239)
        cr.close_path()
        cr.set_source_rgb(*fill)
        cr.fill_preserve()
        cr.set_source_rgb(*line)
        cr.set_line_width(border)
        cr.stroke()
        label = self.label(key)
        cr.set_font_size(key.size * u)
        cr.set_source_rgb(*text)
        ascent, descent = cr.font_extents()[:2]
        cr.move_to(x + (w - cr.text_extents(label).x_advance) / 2, y + (h + ascent - descent) / 2)
        cr.show_text(label)

    def redraw(self, keys=None):
        """Draw these keys, or everything; flush() puts it on the screen."""
        if not self.canvas:
            return
        if keys is None:
            self.cr.set_source_rgb(*rgb(BG))
            self.cr.paint()
            self.cr.set_source_rgb(*rgb(DIVIDER))
            self.cr.rectangle(0, 0, self.width, 2 * self.u)
            self.cr.fill()
            self.dirty.append((0, 0, self.width, self.height))
        for key in self.keys if keys is None else keys:
            self.draw(key)
            if keys is not None:
                self.dirty.append((int(key.x) - 1, int(key.y) - 1, int(key.w) + 3, int(key.h) + 3))

    def flush(self):
        if not self.dirty or not self.canvas:
            self.dirty = []
            return
        b = next((b for b in self.buffers if not b[1]), None)
        if not b:
            return                      # both on their way to the screen: after the next release
        self.canvas.flush()
        b[2][:] = self.canvas.get_data()
        b[1] = True
        self.wl.request(self.surface, 1, b[0], 0, 0)
        for x, y, w, h in self.dirty:
            self.wl.request(self.surface, 9, *(v * self.scale for v in (x, y, w, h)))
        self.wl.request(self.surface, 6)
        self.dirty = []

    # --- touches

    def key_at(self, x, y):
        g = 5 * self.u if self.keys else 0      # the gaps belong to the nearest key
        for k in self.keys:
            if k.x - g <= x < k.x + k.w + g and k.y - g <= y < k.y + k.h + g:
                return k
        return None

    def press(self, contact, x, y):
        key = self.key_at(x, y)
        if not key or key.name == "⇧" and self.symbols:
            return
        self.contacts[contact] = key
        key.held += 1
        self.redraw([key])
        if key.name == "⇧":
            self.shift_down, self.typed_while_shift = True, False
            self.redraw(self.letters())
        elif key.name == "⌫":
            self.tap(KEY_BACKSPACE)
            self.repeat_at = time.monotonic() + REPEAT_DELAY

    def move(self, contact, x, y):
        key = self.contacts.get(contact)
        if key and key.name != "⇧" and self.key_at(x, y) is not key:
            self.let_go(contact)                # slid off: no letter

    def let_go(self, contact):
        key = self.contacts.pop(contact)
        key.held -= 1
        if key.name == "⌫":
            self.repeat_at = None
        self.redraw([key])
        return key

    def drop_contacts(self):
        for c in list(self.contacts):
            self.let_go(c)
        self.shift_down = False
        self.repeat_at = None

    def release(self, contact):
        if contact not in self.contacts:
            return
        name = self.let_go(contact).name
        if name == "⇧":
            self.shift_released()
        elif name == "?123":
            self.symbols = not self.symbols
            self.drop_contacts()
            self.layout()
            self.redraw()
        elif name == "Hide":
            self.hide()
            if self.active:
                self.show(mini=True)
        elif name == "⌨":
            self.hide()
            self.reset_layers()
            self.show()
        elif name == "Enter":
            self.tap(KEY_ENTER)
        elif name != "⌫":
            self.type(" " if name == "Space" else name)

    # --- typing

    def upper(self):
        return self.shifted or self.caps or self.shift_down

    def letters(self):
        return [k for k in self.keys if k.name == "⇧" or len(k.name) == 1 and "a" <= k.name <= "z"]

    def shift_released(self):
        self.shift_down = False
        now = time.monotonic()
        if self.typed_while_shift:              # held for capitals: back to lower case
            self.shifted = False
        else:
            if self.caps:
                self.caps = self.shifted = False
            elif self.shifted and now - self.last_shift < CAPS_TAP:
                self.caps, self.shifted = True, False
            else:
                self.shifted = not self.shifted
            self.last_shift = now
        self.redraw(self.letters())

    def type(self, ch):
        if self.upper() and "a" <= ch <= "z":
            ch = ch.upper()
        self.tap(*CODES[ch])
        if self.shift_down:
            self.typed_while_shift = True
        elif self.shifted:
            self.shifted = False
            self.redraw(self.letters())

    def tap(self, code, shift=False):
        now = int(time.monotonic() * 1000)
        if shift:
            self.wl.request(self.vk, 2, 1, 0, 0, 0)
        self.wl.request(self.vk, 1, now, code, 1)
        self.wl.request(self.vk, 1, now, code, 0)
        if shift:
            self.wl.request(self.vk, 2, 0, 0, 0, 0)

    # --- main loop

    def run(self):
        while True:
            self.flush()
            due = [t for t in (self.hide_at, self.repeat_at) if t is not None]
            wait = max(0, min(due) - time.monotonic()) if due else None
            if select.select([self.wl.sock], [], [], wait)[0]:
                self.wl.read()
            now = time.monotonic()
            if self.hide_at is not None and now >= self.hide_at:
                self.hide()
            if self.repeat_at is not None and now >= self.repeat_at:
                self.tap(KEY_BACKSPACE)
                self.repeat_at = now + REPEAT_EVERY


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        Keyboard(sys.argv[1] if len(sys.argv) > 1 else "eDP-1").run()
    except (ConnectionError, OSError) as e:
        log(str(e))
        sys.exit(1)
