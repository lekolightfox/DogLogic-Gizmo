"""BLE advertisement scanner for gizmo-agent's Bluetooth proxy, over a raw HCI socket.

Talks to the controller (the Gizmo's CSR8510, hci0) directly with standard HCI LE
commands, so no BlueZ daemon, D-Bus or extra Python packages are needed - only the
kernel's btusb driver. Passive or active scanning, duplicates not filtered (HA wants every
advertisement for RSSI and presence). Each report is handed on as
(address as int, address type, rssi, raw advertising data); gizmo_esphome forwards them to
Home Assistant as raw advertisements.

Note: this owns LE scanning on the adapter. If bluetoothd is ever installed it would
fight over the scan settings.
"""
import errno
import fcntl
import logging
import os
import select
import socket
import struct
import threading
import time

log = logging.getLogger("gizmo-agent.ble")

SOL_HCI, HCI_FILTER = 0, 2
HCI_COMMAND_PKT, HCI_EVENT_PKT = 0x01, 0x04
EVT_CMD_COMPLETE, EVT_CMD_STATUS, EVT_LE_META = 0x0E, 0x0F, 0x3E
LE_ADVERTISING_REPORT = 0x02
HCIDEVUP = 0x400448C9  # _IOW('H', 201, int)


def opcode(ogf, ocf):
    return (ogf << 10) | ocf


OP_READ_BD_ADDR = opcode(0x04, 0x0009)
OP_LE_SET_SCAN_PARAMS = opcode(0x08, 0x000B)
OP_LE_SET_SCAN_ENABLE = opcode(0x08, 0x000C)


def parse_le_advertising_report(params):
    """LE Advertising Report (subevent 0x02) parameters -> [(addr, addr_type, rssi, data, evt_type)].
    Reports are laid out one after another, as Linux's own HCI code reads them."""
    out = []
    if not params:
        return out
    n, pos = params[0], 1
    for _ in range(n):
        if pos + 9 > len(params):
            break
        evt_type, addr_type = params[pos], params[pos + 1]
        addr = int.from_bytes(params[pos + 2:pos + 8], "little")
        length = params[pos + 8]
        data = bytes(params[pos + 9:pos + 9 + length])
        rssi_pos = pos + 9 + length
        if rssi_pos >= len(params):
            break
        rssi = struct.unpack("b", params[rssi_pos:rssi_pos + 1])[0]
        out.append((addr, addr_type, rssi, data, evt_type))
        pos = rssi_pos + 1
    return out


def format_mac(addr):
    return ":".join("%02X" % ((addr >> (8 * i)) & 0xFF) for i in range(5, -1, -1))


class HCIScanner(threading.Thread):
    """Runs LE scanning on hci<dev> and calls on_reports(list) every flush interval
    with the reports gathered since. set_mode(active) changes the scan type live."""

    def __init__(self, on_reports, on_state=None, dev=0, active=False, flush=0.1):
        super().__init__(daemon=True, name="ble-scanner")
        self.on_reports, self.on_state = on_reports, on_state or (lambda state, active: None)
        self.dev, self.active, self.flush = dev, active, flush
        self.sock = None
        self.address = None          # adapter MAC as "AA:BB:...", once known
        self.lock = threading.Lock()
        self.want_mode = None        # set_mode() request for the scanner thread
        self.stopping = threading.Event()
        self.state = "idle"

    @staticmethod
    def present(dev=0):
        return os.path.isdir("/sys/class/bluetooth/hci%d" % dev)

    # ------------------------------------------------------------- HCI plumbing

    def _open(self):
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
        s.bind((self.dev,))
        ev0 = (1 << EVT_CMD_COMPLETE) | (1 << EVT_CMD_STATUS)
        ev1 = 1 << (EVT_LE_META - 32)
        s.setsockopt(SOL_HCI, HCI_FILTER, struct.pack("<IIIHxx", 1 << HCI_EVENT_PKT, ev0, ev1, 0))  # struct hci_ufilter, padded to 16
        try:  # bring the adapter up if nothing else did (harmless when already up)
            fcntl.ioctl(s.fileno(), HCIDEVUP, self.dev)
        except OSError as e:
            if e.errno != errno.EALREADY:
                log.warning("hci%d up: %s", self.dev, e)
        self.sock = s

    def _command(self, op, params=b"", timeout=2.0):
        """Send an HCI command and wait for its Command Complete; returns the return
        parameters (status first). LE reports arriving meanwhile are kept."""
        self.sock.send(struct.pack("<BHB", HCI_COMMAND_PKT, op, len(params)) + params)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r, _, _ = select.select([self.sock], [], [], max(0, end - time.monotonic()))
            if not r:
                break
            pkt = self.sock.recv(300)
            if len(pkt) < 3 or pkt[0] != HCI_EVENT_PKT:
                continue
            evt, plen, body = pkt[1], pkt[2], pkt[3:]
            if evt == EVT_CMD_COMPLETE and len(body) >= 3 and struct.unpack("<H", body[1:3])[0] == op:
                return body[3:]
            if evt == EVT_CMD_STATUS and len(body) >= 4 and struct.unpack("<H", body[2:4])[0] == op:
                if body[0]:
                    raise OSError("HCI command 0x%04x failed, status 0x%02x" % (op, body[0]))
            if evt == EVT_LE_META:
                self._le_event(body)
        raise OSError("HCI command 0x%04x timed out" % op)

    def _scan(self, enable):
        ret = self._command(OP_LE_SET_SCAN_ENABLE, bytes([1 if enable else 0, 0]))  # no duplicate filter
        if ret and ret[0] not in (0x00, 0x0C):  # 0x0C: already in that state
            raise OSError("LE scan enable -> status 0x%02x" % ret[0])

    def _configure(self, active):
        self._scan(False)
        # interval = window = 100 ms: continuous scanning (the radio has nothing else to do)
        params = struct.pack("<BHHBB", 1 if active else 0, 0x00A0, 0x00A0, 0, 0)
        ret = self._command(OP_LE_SET_SCAN_PARAMS, params)
        if ret and ret[0]:
            raise OSError("LE scan parameters -> status 0x%02x" % ret[0])
        self._scan(True)
        self.active = active

    # ------------------------------------------------------------- reports

    def _le_event(self, body):
        if body and body[0] == LE_ADVERTISING_REPORT:
            reports = parse_le_advertising_report(body[1:])
            with self.lock:
                self.pending.extend(reports)

    def _set_state(self, state):
        self.state = state
        try:
            self.on_state(state, self.active)
        except Exception:
            log.exception("scanner state callback")

    def set_mode(self, active):
        self.want_mode = bool(active)

    def stop(self):
        self.stopping.set()

    def run(self):
        self.pending = []
        backoff = 5
        while not self.stopping.is_set():
            try:
                self._set_state("starting")
                self._open()
                ret = self._command(OP_READ_BD_ADDR)
                if ret and ret[0] == 0 and len(ret) >= 7:
                    self.address = format_mac(int.from_bytes(ret[1:7], "little"))
                self._configure(self.active)
                log.info("BLE scanning on hci%d (%s), %s", self.dev, self.address,
                         "active" if self.active else "passive")
                self._set_state("running")
                backoff = 5
                self._loop()
            except OSError as e:
                log.warning("BLE scanner: %s (retrying in %d s)", e, backoff)
                self._set_state("failed")
            finally:
                if self.sock:
                    try:
                        self._scan(False)
                    except OSError:
                        pass
                    self.sock.close()
                    self.sock = None
            if self.stopping.wait(backoff):
                break
            backoff = min(backoff * 2, 300)
        self._set_state("stopped")

    def _loop(self):
        next_flush = time.monotonic() + self.flush
        while not self.stopping.is_set():
            if self.want_mode is not None and self.want_mode != self.active:
                self._configure(self.want_mode)
                log.info("BLE scanning now %s", "active" if self.active else "passive")
                self._set_state("running")
            self.want_mode = None
            r, _, _ = select.select([self.sock], [], [], max(0, next_flush - time.monotonic()))
            if r:
                pkt = self.sock.recv(300)
                if len(pkt) >= 3 and pkt[0] == HCI_EVENT_PKT and pkt[1] == EVT_LE_META:
                    self._le_event(pkt[3:])
            if time.monotonic() >= next_flush:
                with self.lock:
                    batch, self.pending = self.pending, []
                if batch:
                    try:
                        self.on_reports(batch)
                    except Exception:
                        log.exception("BLE report callback")
                next_flush = time.monotonic() + self.flush
