# DogLogic Gizmo

Open firmware and software that turn the **Facebook FBG-1701 "Gizmo"** — the 10" PoE
room-booking panel that is turning up in surplus by the thousands — into a general-purpose
touchscreen Linux device: a Home Assistant dashboard, a kiosk for any web page, or a
display for your own app.

> Not affiliated with, endorsed by, or supported by Meta Platforms, Inc. "Facebook" is
> used only to identify the hardware.

## What works

- **Firmware:** coreboot + SeaBIOS for the Gizmo's compute module (Intel Braswell),
  with a boot logo, boot menu, USB and network boot, and the FPGA watchdog handled so
  the panel doesn't power itself off every 15 minutes.
- **Gizmo OS:** an Alpine Linux base installed by `provision.sh`, with the board's
  quirks handled: touchscreen, screen rotation from the accelerometer, watchdog feeder.
- **Kernel drivers** (GPL, rebuilt automatically on kernel updates with akms):
  - `gizmo-backlight` — screen brightness (the panel's real backlight, via the FPGA)
  - `gizmo-leds` — the 8 RGB side-light zones as standard Linux LEDs
  - `gizmo-intc` — the FPGA's interrupt lines (touch, light sensor, accelerometer…)
  - `gizmo-enables` — the FPGA's power switches (USB power, Bluetooth antenna…)
  - `gizmo-ts` — interrupt-driven touch through the kernel's `edt-ft5x06` driver
- **Kiosk:** full-screen browser with an on-screen keyboard, or your own app; optional second
  display over HDMI, an on-screen settings menu (network,
  time, rotation, display size, screen schedule), app packages installable from USB or
  the network.
- **Home Assistant:** an agent that shows up over the ESPHome API with the screen, the
  LED ring and zones, ambient light / auto-brightness, temperatures, power, orientation,
  touch activity, kiosk controls — and a **Bluetooth proxy**.
- **Audio:** speaker and the CX20921 voice-processor microphone set up with stable names
  (`gizmo-speaker`, `gizmo-mic`).

Not done yet: NFC (the reader is only fitted on some units), Assist voice satellite,
media player. See [troubleshooting](docs/troubleshooting.md#not-done-yet).

## Before you start

- **Power:** a Gizmo needs about **24 W** — a PoE+ (802.3at) port or a 48 V injector
  rated for at least 24 W. On a plain 802.3af port it powers off under load.
- **First flash needs a clip programmer:** a CH341A with a **1.8 V adapter** and a SOIC-8
  clip for the compute module's flash chip (later updates run from Linux). The carrier's
  backup chip (U30) is 3.3 V — no adapter.
- **Back up first.** The flash scripts read the chip twice and keep the original image;
  keep those backups.
- **Refurbished units may carry an old boot-sector virus** on their eMMC. It is harmless
  once the eMMC is reinstalled, but it can infect a USB stick if the unit boots its old
  disk with the stick inserted. See [troubleshooting](docs/troubleshooting.md#boot-sector-virus-on-refurbished-units);
  `tools/gz-check.sh` and `tools/vscan.py` check a disk read-only.
- Flashing firmware can brick a board. You do this at your own risk (see the license:
  no warranty).

## Getting started

1. **Build the firmware** — `coreboot/build.sh <coreboot-tree> <ipxe-tree>`: upstream coreboot
   plus our patch and config, and two blobs read from your own board. Pre-built images are not
   published. → [docs/firmware.md](docs/firmware.md)
2. **Flash** — `coreboot/flash_module.sh <rom> <tag>` with the clip (1.8 V adapter on), or
   both chips at once with `coreboot/flash_both.sh` (macOS, two programmers); later updates run from Linux with `flashrom -p internal`.
3. **Netboot a rescue system** — `netboot/gizmo-netserve.py` and `netboot/proxydhcp.py` on a
   computer on the same network, then pick iPXE in the Gizmo's boot menu (ESC).
   → [docs/gizmo-os.md](docs/gizmo-os.md#installing)
4. **Install Gizmo OS** — `gizmo-os/provision.sh <hostname> [browser|customapp|none]` from the
   rescue system. It erases the eMMC.
5. **Drivers and Home Assistant** — the `install.sh` in each `gizmo-os/kmod/` folder, the audio
   setup, then add the Gizmo in Home Assistant (*Discovered → ESPHome*).

## Documentation

| | |
|---|---|
| [docs/hardware.md](docs/hardware.md) | Board map: chips, SMBus, FPGA registers, LEDs, display, flash chips and layouts |
| [docs/firmware.md](docs/firmware.md) | What the firmware changes, building, flashing, updating |
| [docs/gizmo-os.md](docs/gizmo-os.md) | Netboot, provisioning, drivers, kiosk, settings menu, apps, Home Assistant agent |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Power, boot problems, the boot-sector virus, known issues, what's not done |

## Layout

| Path | What |
|---|---|
| `coreboot/` | Patch, config, boot order, build and flash scripts, iPXE settings |
| `gizmo-os/` | Everything installed on a Gizmo: `provision.sh`, services, kiosk, settings menu, HA agent |
| `gizmo-os/kmod/` | Kernel drivers (akms) |
| `gizmo-os/audio/` | ALSA names and defaults |
| `netboot/` | ProxyDHCP, HTTP server with package relay, iPXE scripts, live-USB bootstrap |
| `tools/` | Read-only probes: hardware probe, touch test, boot-virus scanner |
| `assets/` | Boot logo |
| `photos/` | Board and chip photos |

## Support the project

This is a spare-time project. If it saved a panel from e-waste or saved you an evening,
you can support it:

- **[Ko-fi](https://ko-fi.com/lekolightfox)** — one-off or monthly
- **[GitHub Sponsors](https://github.com/sponsors/lekolightfox)**

Issues and pull requests are welcome — especially from people with other Gizmo variants
(board versions, panels, NFC-equipped units).

**Contact:** [info@doglogictech.com](mailto:info@doglogictech.com)

## License

[GPL-2.0](LICENSE) — the coreboot patches and kernel drivers have to be GPL-2.0, and the
rest of the repository uses the same license.
