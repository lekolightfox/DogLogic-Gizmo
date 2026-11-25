"""ESPHome native API for gizmo-agent: Home Assistant finds the Gizmo on its own (mDNS
_esphomelib._tcp) and adds it with one click, with no broker, add-on or typed settings.

This is a server for the protocol HA's ESPHome integration speaks, built on the message
classes of aioesphomeapi (the client library HA itself uses), vendored in esphome_api/ so
the Gizmo needs only py3-protobuf and py3-zeroconf from Alpine. The plaintext frame
handling follows OHF-Voice/linux-voice-assistant (Apache-2.0), which runs the same
protocol on Linux for voice satellites.

It also makes the Gizmo a Home Assistant Bluetooth proxy (passive/active scanning, raw
advertisements; no active connections yet) using gizmo_ble's raw-HCI scanner.

It is an adapter: the entities, their states and their commands all come from the agent
(Agent.entities / state / light_states / command), so ESPHome and MQTT always expose the
same things. Not encrypted yet (HA accepts plaintext devices); see docs/gizmo-os.md.
"""
import asyncio
import logging
import socket
import threading
import zlib

from esphome_api import MESSAGE_TYPE_TO_PROTO  # vendored from aioesphomeapi (MIT)
from esphome_api import api_pb2 as pb

log = logging.getLogger("gizmo-agent.esphome")
TYPE_OF = {v: k for k, v in MESSAGE_TYPE_TO_PROTO.items()}
API_VERSION = (1, 10)
ESPHOME_VERSION = "2025.9.0"  # the feature level we claim; HA gates some features on it

# sensors whose value is text, not a number
TEXT_CLASSES = {"timestamp"}
CATEGORY = {None: pb.ENTITY_CATEGORY_NONE, "config": pb.ENTITY_CATEGORY_CONFIG,
            "diagnostic": pb.ENTITY_CATEGORY_DIAGNOSTIC}


def entity_key(name):
    """Stable 32-bit key per entity (ESPHome uses a hash of the object id too)."""
    return zlib.crc32(name.encode()) & 0xFFFFFFFF


def varuint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


class Entity:
    """One agent entity seen through ESPHome: its list message, its state message, and how
    an ESPHome command becomes an agent command."""

    def __init__(self, comp, key, cfg, base, state):
        self.comp, self.id, self.cfg = comp, key, cfg
        self.key = entity_key(key)
        cmd = cfg.get("command_topic", "")
        self.command = cmd[len(base) + 1:] if cmd.startswith(base + "/") else None
        self.kind = comp
        if comp == "sensor":
            v = state.get(key)
            text = isinstance(v, str) if v is not None else not cfg.get("unit_of_measurement")
            if text or cfg.get("device_class") in TEXT_CLASSES:
                self.kind = "text_sensor"
        self.effects = {}
        if comp == "light" and cfg.get("effect_list"):
            self.effects = {e.capitalize(): e for e in cfg["effect_list"]}  # "None", "Blink", ...

    def common(self):
        c = {"object_id": self.id, "key": self.key, "name": self.cfg["name"],
             "disabled_by_default": not self.cfg.get("enabled_by_default", True),
             "entity_category": CATEGORY.get(self.cfg.get("entity_category"), 0)}
        return c

    def list_message(self):
        c, cfg = self.common(), self.cfg
        if self.kind == "sensor":
            return pb.ListEntitiesSensorResponse(
                **c, unit_of_measurement=cfg.get("unit_of_measurement", ""),
                accuracy_decimals=1 if cfg.get("unit_of_measurement") not in ("V",) else 3,
                device_class=cfg.get("device_class", "") or "",
                state_class=pb.STATE_CLASS_MEASUREMENT if cfg.get("state_class") == "measurement" else pb.STATE_CLASS_NONE)
        if self.kind == "text_sensor":
            return pb.ListEntitiesTextSensorResponse(**c, device_class=cfg.get("device_class", "") or "")
        if self.kind == "binary_sensor":
            return pb.ListEntitiesBinarySensorResponse(**c, device_class=cfg.get("device_class", "") or "")
        if self.kind == "light":
            rgb = "rgb" in cfg.get("supported_color_modes", [])
            return pb.ListEntitiesLightResponse(
                **c, supported_color_modes=[pb.COLOR_MODE_RGB if rgb else pb.COLOR_MODE_BRIGHTNESS],
                effects=list(self.effects))
        if self.kind == "switch":
            return pb.ListEntitiesSwitchResponse(**c)
        if self.kind == "select":
            return pb.ListEntitiesSelectResponse(**c, options=cfg["options"])
        if self.kind == "text":
            return pb.ListEntitiesTextResponse(**c, min_length=0, max_length=cfg.get("max", 255),
                                               pattern=cfg.get("pattern", ""), mode=pb.TEXT_MODE_TEXT)
        if self.kind == "button":
            return pb.ListEntitiesButtonResponse(**c, device_class=cfg.get("device_class", "") or "")
        return None

    def state_message(self, state, lights):
        k = self.key
        if self.kind == "sensor":
            v = state.get(self.id)
            if isinstance(v, (int, float)):
                return pb.SensorStateResponse(key=k, state=float(v))
            return pb.SensorStateResponse(key=k, missing_state=True)
        if self.kind == "text_sensor":
            v = state.get(self.id)
            if v is None:
                return pb.TextSensorStateResponse(key=k, missing_state=True)
            return pb.TextSensorStateResponse(key=k, state=str(v))
        if self.kind == "binary_sensor":
            return pb.BinarySensorStateResponse(key=k, state=state.get(self.id) == "ON")
        if self.kind == "switch":
            return pb.SwitchStateResponse(key=k, state=state.get(self.id) == "ON")
        if self.kind == "select":
            return pb.SelectStateResponse(key=k, state=str(state.get(self.id, "")))
        if self.kind == "text":
            return pb.TextStateResponse(key=k, state=str(state.get(self.id, "")))
        if self.kind == "light":
            st = lights.get(self.id)
            if st is None:
                return None
            msg = pb.LightStateResponse(key=k, state=st["state"] == "ON",
                                        brightness=st.get("brightness", 255) / 255.0)
            if "color" in st:
                c = st["color"]
                peak = max(c["r"], c["g"], c["b"], 1)
                msg.color_mode = pb.COLOR_MODE_RGB
                msg.color_brightness = 1.0
                msg.red, msg.green, msg.blue = c["r"] / peak, c["g"] / peak, c["b"] / peak
            else:
                msg.color_mode = pb.COLOR_MODE_BRIGHTNESS
            if self.effects:
                eff = st.get("effect", "none")
                msg.effect = next((n for n, e in self.effects.items() if e == eff), "None")
            return msg
        return None

    def command_payload(self, msg):
        """ESPHome command message -> agent payload (as MQTT would carry it)."""
        if self.kind == "light":
            cmd = {}
            if msg.has_state:
                cmd["state"] = "ON" if msg.state else "OFF"
            if msg.has_brightness:
                cmd["brightness"] = max(1, round(msg.brightness * 255))
            if msg.has_rgb:
                peak = max(msg.red, msg.green, msg.blue) or 1.0
                cmd["color"] = {"r": round(msg.red / peak * 255), "g": round(msg.green / peak * 255),
                                "b": round(msg.blue / peak * 255)}
            if msg.has_effect:
                cmd["effect"] = self.effects.get(msg.effect, msg.effect.lower())
            import json
            return json.dumps(cmd)
        if self.kind == "switch":
            return "ON" if msg.state else "OFF"
        if self.kind in ("select", "text"):
            return msg.state
        if self.kind == "button":
            return "PRESS"
        return None


BLE_FEATURES = 1 | 32 | 64  # PASSIVE_SCAN | RAW_ADVERTISEMENTS | FEATURE_STATE_AND_MODE
BLE_STATE = {"idle": 0, "starting": 1, "running": 2, "failed": 3, "stopping": 4, "stopped": 5}


class BLEProxy:
    """Forwards the scanner's advertisements to API clients that subscribed to them."""

    def __init__(self, server, active=False):
        import gizmo_ble
        self.server = server
        self.configured_active = active
        self.scanner = gizmo_ble.HCIScanner(self._reports, self._state, active=active)

    def start(self):
        self.scanner.start()

    @property
    def address(self):
        return self.scanner.address or ""

    def state_message(self):
        mode = 1 if self.scanner.active else 0
        return pb.BluetoothScannerStateResponse(
            state=BLE_STATE.get(self.scanner.state, 0), mode=mode,
            configured_mode=1 if self.configured_active else 0)

    def set_mode(self, active):
        self.scanner.set_mode(active)

    # called from the scanner thread
    def _reports(self, batch):
        loop = self.server.loop
        if loop and any(c.ble for c in list(self.server.conns)):
            loop.call_soon_threadsafe(self._send, batch)

    def _state(self, state, active):
        loop = self.server.loop
        if loop:
            loop.call_soon_threadsafe(self._send_state)

    # on the server's event loop
    def _send(self, batch):
        advs = [pb.BluetoothLERawAdvertisement(address=a, rssi=r, address_type=t, data=d)
                for a, t, r, d, _ in batch]
        msgs = [pb.BluetoothLERawAdvertisementsResponse(advertisements=advs[i:i + 16])
                for i in range(0, len(advs), 16)]
        for c in list(self.server.conns):
            if c.ble:
                c.send(msgs)

    def _send_state(self):
        msg = self.state_message()
        for c in list(self.server.conns):
            if c.ble:
                c.send([msg])


COMMANDS = (pb.LightCommandRequest, pb.SwitchCommandRequest, pb.SelectCommandRequest,
            pb.TextCommandRequest, pb.ButtonCommandRequest)


class Connection(asyncio.Protocol):
    """One API client (normally Home Assistant). Plaintext frames: 0x00, varuint length,
    varuint message type, protobuf payload."""

    def __init__(self, server):
        self.server = server
        self.transport = None
        self.buf = b""
        self.subscribed = False
        self.ble = False  # subscribed to Bluetooth advertisements
        self.sent = {}  # entity key -> last serialized state, to send only changes

    def connection_made(self, transport):
        self.transport = transport
        log.info("API client connected from %s", transport.get_extra_info("peername"))

    def connection_lost(self, exc):
        self.server.conns.discard(self)
        log.info("API client disconnected")

    def send(self, msgs):
        if self.transport is None:
            return
        out = bytearray()
        for m in msgs:
            if m is None:
                continue
            data = m.SerializeToString()
            out += b"\x00" + varuint(len(data)) + varuint(TYPE_OF[type(m)]) + data
        if out:
            self.transport.write(bytes(out))

    def data_received(self, data):
        self.buf += data
        while True:
            frame = self._frame()
            if frame is None:
                return
            mtype, payload = frame
            cls = MESSAGE_TYPE_TO_PROTO.get(mtype)
            if cls is None:
                log.debug("ignoring unknown message type %d", mtype)
                continue
            try:
                self.handle(cls.FromString(payload))
            except Exception:
                log.exception("handling %s", cls.__name__)

    def _frame(self):
        pos = 0

        def uv():
            nonlocal pos
            result = shift = 0
            while pos < len(self.buf):
                b = self.buf[pos]
                pos += 1
                result |= (b & 0x7F) << shift
                if not b & 0x80:
                    return result
                shift += 7
            return None

        if not self.buf:
            return None
        if self.buf[0] != 0:
            log.error("bad preamble (encrypted client?) - closing")
            self.transport.close()
            self.buf = b""
            return None
        pos = 1
        length, mtype = uv(), None
        if length is not None:
            mtype = uv()
        if mtype is None or len(self.buf) < pos + length:
            return None
        payload = self.buf[pos:pos + length]
        self.buf = self.buf[pos + length:]
        return mtype, payload

    def handle(self, msg):
        s = self.server
        if isinstance(msg, pb.HelloRequest):
            self.send([pb.HelloResponse(api_version_major=API_VERSION[0], api_version_minor=API_VERSION[1],
                                        server_info="gizmo-agent", name=s.name)])
        elif isinstance(msg, pb.AuthenticationRequest):  # legacy password step: none needed
            self.send([pb.AuthenticationResponse()])
        elif isinstance(msg, pb.DeviceInfoRequest):
            self.send([s.device_info()])
        elif isinstance(msg, pb.ListEntitiesRequest):
            self.send([e.list_message() for e in s.entity_list()] + [pb.ListEntitiesDoneResponse()])
        elif isinstance(msg, pb.SubscribeStatesRequest):
            self.subscribed = True
            self.sent = {}
            s.push(self)
        elif isinstance(msg, pb.PingRequest):
            self.send([pb.PingResponse()])
        elif isinstance(msg, pb.DisconnectRequest):
            self.send([pb.DisconnectResponse()])
            self.transport.close()
        elif isinstance(msg, pb.SubscribeBluetoothLEAdvertisementsRequest) and s.ble:
            self.ble = True
            log.info("Bluetooth proxy: client subscribed (flags %d)", msg.flags)
            self.send([s.ble.state_message()])
        elif isinstance(msg, pb.UnsubscribeBluetoothLEAdvertisementsRequest):
            self.ble = False
        elif isinstance(msg, pb.BluetoothScannerSetModeRequest) and s.ble:
            log.info("Bluetooth proxy: %s scanning requested", "active" if msg.mode else "passive")
            s.ble.set_mode(msg.mode == 1)
        elif isinstance(msg, pb.SubscribeBluetoothConnectionsFreeRequest):
            self.send([pb.BluetoothConnectionsFreeResponse(free=0, limit=0)])  # no active connections
        elif isinstance(msg, COMMANDS):
            ent = s.by_key.get(msg.key)
            if ent is None or ent.command is None:
                log.warning("command for unknown entity key %s", msg.key)
                return
            payload = ent.command_payload(msg)
            log.info("ESPHome command %s: %s", ent.command, payload)
            s.loop.run_in_executor(None, s.agent.command, ent.command, payload)
        # Subscribe{HomeassistantServices,HomeAssistantStates,Logs}Request, GetTimeRequest ...:
        # nothing to send back for those; HA works without.


class ESPHomeServer(threading.Thread):
    def __init__(self, agent, name, friendly_name, mac, port=6053, advertise=True,
                 ble_proxy=False, ble_active=False):
        super().__init__(daemon=True, name="esphome-api")
        self.agent, self.name, self.friendly_name = agent, name, friendly_name
        self.mac, self.port, self.advertise = mac.lower(), port, advertise
        self.loop = None
        self.conns = set()
        self.entities, self.by_key = [], {}
        self.state, self.lights = {}, {}
        self.lock = threading.Lock()
        self.ble = None
        if ble_proxy:
            try:
                self.ble = BLEProxy(self, active=ble_active)
            except (ImportError, AttributeError) as e:  # AttributeError: no AF_BLUETOOTH
                log.error("Bluetooth proxy unavailable: %s", e)

    # ------------------------------------------------------------ model from the agent

    def entity_list(self):
        with self.lock:
            return list(self.entities)

    def update(self, state, lights):
        """Called from the agent's loop with fresh readings; rebuilds the entity list if it
        changed (a sensor appeared) and pushes changed states to subscribed clients."""
        ents = [Entity(c, k, cfg, self.agent.base, state) for c, k, cfg in self.agent.entities(state)]
        with self.lock:
            changed = [e.id for e in ents] != [e.id for e in self.entities]
            self.entities = ents
            self.by_key = {e.key: e for e in ents}
            self.state, self.lights = state, lights
        if self.loop:
            if changed:  # HA re-reads the entity list on reconnect
                self.loop.call_soon_threadsafe(self._reconnect_clients)
            self.loop.call_soon_threadsafe(self._push_all)

    def _reconnect_clients(self):
        for c in list(self.conns):
            if c.subscribed and c.transport:
                log.info("entity list changed - asking %s to reconnect", c.transport.get_extra_info("peername"))
                c.send([pb.DisconnectRequest()])

    def _push_all(self):
        for c in list(self.conns):
            if c.subscribed:
                self.push(c)

    def push(self, conn):
        with self.lock:
            msgs = [(e.key, e.state_message(self.state, self.lights)) for e in self.entities]
        out = []
        for key, m in msgs:
            if m is None:
                continue
            raw = m.SerializeToString()
            if conn.sent.get(key) != raw:
                conn.sent[key] = raw
                out.append(m)
        conn.send(out)

    def device_info(self):
        mac = ":".join(self.mac.replace(":", "")[i:i + 2] for i in range(0, 12, 2)) if self.mac else ""
        info = pb.DeviceInfoResponse(
            uses_password=False, name=self.name, friendly_name=self.friendly_name,
            mac_address=mac.upper(), esphome_version=ESPHOME_VERSION,
            manufacturer="Facebook", model="FBG-1701 (Gizmo)",
            project_name="gizmo.gizmo-agent", project_version=self.agent_version())
        if self.ble and self.ble.address:
            info.bluetooth_proxy_feature_flags = BLE_FEATURES
            info.bluetooth_mac_address = self.ble.address
        return info

    def agent_version(self):
        import sys
        return getattr(sys.modules.get("__main__"), "VERSION", "") or "0"

    # ------------------------------------------------------------ server

    def run(self):
        if self.ble:
            self.ble.start()
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._serve())

    async def _serve(self):
        def factory():
            c = Connection(self)
            self.conns.add(c)
            return c
        server = await self.loop.create_server(factory, host="0.0.0.0", port=self.port, reuse_address=True)
        log.info("ESPHome API listening on port %d as %r", self.port, self.name)
        if self.advertise:
            await self._advertise()
        async with server:
            await server.serve_forever()

    async def _advertise(self):
        """mDNS: this is what makes HA show 'New device discovered'."""
        try:
            from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf
        except ImportError:
            log.error("zeroconf not installed - HA won't discover the Gizmo (add it by IP instead)")
            return
        ip = local_ip()
        self.zc = AsyncZeroconf()
        info = AsyncServiceInfo(
            "_esphomelib._tcp.local.", "%s._esphomelib._tcp.local." % self.name,
            addresses=[socket.inet_aton(ip)], port=self.port, server="%s.local." % self.name,
            properties={"version": ESPHOME_VERSION, "mac": self.mac.replace(":", ""),
                        "board": "fbg1701", "platform": "HOST", "network": "ethernet",
                        "friendly_name": self.friendly_name})
        await self.zc.async_register_service(info)
        log.info("advertised %s._esphomelib._tcp at %s:%d", self.name, ip, self.port)


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # no packet is sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"
