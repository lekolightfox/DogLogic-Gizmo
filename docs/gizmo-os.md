# Gizmo OS

Gizmo OS is Alpine Linux (3.24, `linux-lts`) on the eMMC with a small set of services for the
board. It is split in two layers:

- **Base:** watchdog feeder, touch, sensors, screen rotation, drivers, the Home Assistant agent.
  Works without any app.
- **Kiosk:** one full-screen app (a web page, your own Wayland app, or a `.gizapp` package) with an
  on-screen settings menu.

## Installing

You need a computer on the same network as the Gizmo (macOS or Linux, Python 3) and a Gizmo
running our firmware.

### Netboot rescue system

1. Make a folder to serve, e.g. `serve/`, containing:
   - `boot/vmlinuz-lts`, `boot/initramfs-lts`, `boot/modloop-lts` from Alpine's x86_64 netboot
     archive (`alpine-netboot-3.24.*-x86_64.tar.gz`)
   - `boot.ipxe`: a copy of `netboot/boot-rescue.ipxe` with `SERVER_IP` replaced by your
     computer's address (or `boot-local.ipxe` to send units on to their eMMC)
   - `key`: your SSH public key
   - `gizmo`: a link to this repository's `gizmo-os/` folder
   - optional: `h` (`netboot/usb-live-bootstrap.sh`), `gz-check.sh` and `vscan.py` (`tools/`)
2. In that folder start the HTTP server, which also relays and caches Alpine's package mirror
   for networks without internet:

   ```sh
   python3 -I /path/to/repo/netboot/gizmo-netserve.py --ports 80,8000
   ```
3. Start the ProxyDHCP helper (your router keeps handing out addresses). Give Gizmo MACs to
   answer only those units:

   ```sh
   sudo python3 -I netboot/proxydhcp.py <your-computer's-ip> [d8:c4:97:xx:xx:xx ...]
   ```
4. Boot the Gizmo and pick **iPXE** in the ESC menu (or use a `netfirst` firmware image). After
   about a minute the rescue system is up with SSH as root, using your key.

### Provisioning

From the rescue system, `gizmo-os/provision.sh` **erases the eMMC** and installs everything:

```sh
ssh root@<gizmo> 'wget -qO- http://<server>:8000/gizmo/provision.sh | GIZMO_SRC=http://<server>:8000 sh -s -- gizmo-kitchen browser'
```

Arguments: host name, then the app: `browser` (default; set `GIZMO_KIOSK_URL` for the start
page), `customapp` (builds a Qt app from `gizmo/customapp-src.tgz`, bring your own) or `none`.
Without internet on the Gizmo's network add `GIZMO_DLCDN_IP=<server>` so Alpine packages come
through the relay. The unit reboots into Gizmo OS and installs the kiosk on first boot.

### Drivers, audio, agent extras

`provision.sh` doesn't yet install these — copy the folders to the unit and run, as root:

```sh
for d in gizmo-backlight gizmo-leds gizmo-intc gizmo-enables; do sh kmod/$d/install.sh; done
sh audio/gizmo-audio-setup.sh
```

For the Home Assistant agent's ESPHome transport and Bluetooth proxy:

```sh
apk add py3-protobuf py3-zeroconf
mkdir -p /usr/local/lib/gizmo-agent
cp -r gizmo_esphome.py gizmo_ble.py esphome_api /usr/local/lib/gizmo-agent/
rc-service gizmo-agent restart
```

None of these steps reboots the unit.

## Drivers

All are GPL-2.0 modules built per kernel by **akms**, so they survive kernel updates. Each
`install.sh` adds `akms` and `linux-lts-dev`.

| Driver | Gives you |
|---|---|
| `gizmo-backlight` | `/sys/class/backlight/gizmo_backlight` (0–255, type `platform`) — the panel's real backlight. Writable by the `video` group |
| `gizmo-leds` | Multicolour LEDs `gizmo:rgb:left-1…4`, `gizmo:rgb:right-1…4` (`brightness` 0–255, `multi_intensity` "red green blue", kernel triggers work). Zones start **off**; writing a brightness brings back the power-up white. `options gizmo-leds default_off=0` keeps them lit. The lights are white for ~15–20 s from power-on until the driver loads |
| `gizmo-intc` | gpiochip `gizmo-intc` (8 named input lines) + an irqchip on IRQ 7. User space: `gpiomon -c gizmo-intc -e falling touchpanel_intr` (rising **or** falling, not both) |
| `gizmo-enables` | gpiochip `gizmo-enables`, the 8 power enables as named outputs (`gpioset -c gizmo-enables -t 0 nfc_en=0`). Loading changes nothing; `hdmi_en` and `backlight_en` are refused unless `allow_display_lines=1` |
| `gizmo-ts` | Interrupt-driven touch through the kernel's `edt-ft5x06`. Optional: by default touch runs through the polled `ft5x-uinput` service. Switching steps are in its `install.sh` |

Example — left top zone blue at half brightness:

```sh
echo "0 0 255" > "/sys/class/leds/gizmo:rgb:left-1/multi_intensity"
echo 128 > "/sys/class/leds/gizmo:rgb:left-1/brightness"
```

Apps should use the `platform` backlight (`gizmo_backlight`), not `intel_backlight`.

**Audio:** `audio/asound.conf` names the devices `gizmo-speaker` and `gizmo-mic` (and makes them the
default), so apps don't depend on card numbers. `gizmo-audio-setup.sh` unmutes the speaker at 60 %
and saves it.

## Services

| Service | What it does |
|---|---|
| `gizmo-wdt` | Feeds the FPGA watchdog every 60 s |
| `gizmo-touch` | `ft5x-uinput`: polls the touch controller, presents a multitouch device |
| `gizmo-sensors` | Binds kernel drivers for the accelerometer (`bma255`) and the temperature sensors (`tmp75b`), retrying for 15 min if a chip is missing at boot |
| `gizmo-rotate` | One rotation for compositor, touch matrix and console. `ROTATE=auto` (accelerometer) or `0/90/180/270`; `SCALE=1…2` for larger content. `/etc/conf.d/gizmo-rotate`; `gizmo-rotate read` / `learn N` to re-map poses |
| `gizmo-kiosk` | cage or sway (Wayland compositors) as the unprivileged `kiosk` user, relaunching the app. `/etc/gizmo-kiosk.conf` |
| `gizmo-kiosk-menu` | The on-screen settings menu |
| `gizmo-agent` | Home Assistant agent |

## Kiosk

`/etc/gizmo-kiosk.conf` picks the app: `KIOSK_APP=browser` with `KIOSK_URL` (chromium in app mode,
`KIOSK_BROWSER_MODE=fullscreen|windowed`), `command` with `KIOSK_COMMAND`, `customapp`, or
`app:<name>` for an installed `.gizapp`. It's re-read before every app launch.

**On-screen keyboard:** pops up when a text field in the chromium kiosk is tapped, and shrinks the
page above it. Number fields get a number pad. It needs the sway compositor, which
`gizmo-kiosk-setup browser` selects unless `/etc/conf.d/gizmo-kiosk` has `KIOSK_KEYBOARD=off`.

**Second display:** with `KIOSK_COMPOSITOR=sway` in `/etc/conf.d/gizmo-kiosk`, a window titled
`Gizmo HDMI` goes full-screen on the HDMI output and everything else stays on the panel. After a
change run `gizmo-kiosk-setup <app>` and `rc-service gizmo-kiosk restart`.

**Settings menu:** **hold one finger in the top-left corner for 3 s** (configurable: 1–5 fingers,
any zone of a 3×3 grid, hold time) or press **Ctrl+Alt+S**. It covers the app, rotation and display
size, network (DHCP/static per port), host name, time, time zone, NTP, a screen schedule
(backlight off overnight, touch wakes it), apps, restart/reboot/shut down, and shows the Gizmo OS
version.

Alpine has no mDNS resolver: `homeassistant.local` won't resolve in the kiosk browser — use an IP
address or a DNS name.

### `.gizapp` packages

A `.gizapp` is a tar.gz with a `gizapp.conf` (`name`, `version`, `title`, `type`):

- `wayland` — a folder with an `exec`, run as the kiosk user
- `web` — local files served on 127.0.0.1 and shown in chromium
- `apk` — Alpine packages inside, installed with Alpine's signature check
- `url` — a bookmark

`gizmo-app pack <dir>` builds one; install from a USB stick in the menu, or over the network at
`http://<gizmo>:8098/` after confirming a PIN shown on the panel. The two newest versions are kept
for rollback. Example: `gizmo-os/apps/hello-web`.

## Home Assistant

`gizmo-agent` speaks the **ESPHome native API**, so Home Assistant shows the Gizmo under
*Settings → Devices & services → Discovered* — click *Add*; no broker, add-on or YAML. MQTT with
discovery is available as an advanced option in `/etc/gizmo-agent.conf` (don't enable both).

Entities: screen (light, via `gizmo_backlight`), LED ring and per-zone lights (with blink / pulse /
chase effects), illuminance and an auto-brightness switch, temperatures, 5 V rail voltage,
orientation and screen rotation, touch activity, kiosk app / URL / rotation mode, uptime, load,
memory, disk, reboot. With `[bluetooth] proxy = yes` (default) it is also a **Bluetooth proxy**
(passive and active scanning; no active connections yet).

Not encrypted yet — keep it on a trusted network.
