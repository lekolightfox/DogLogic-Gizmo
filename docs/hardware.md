# FBG-1701 hardware

Everything here was mapped on real units: by reading the chips, probing the buses, and
reading Facebook's own GPL kernel modules. Where something is a guess, it says so.

## Overview

| Part | Details |
|---|---|
| Compute module | Portwell PQ7-M107-FB-A (Qseven form factor), Intel N3710 "Braswell", **4 GB RAM**, **7.2 GB eMMC** |
| Carrier board | Quanta QF7 (`DA0QF7TB6E0`), IO board `DA0QF7PI6E0` |
| Display | AU Optronics 10.1" **1200×1920, natively portrait**, MIPI DSI (B101UAN01, B101UAN07.5 and B101UAN08 seen) behind a Toshiba TC358860 eDP→DSI bridge. No EDID: only the label on the panel says which one it is |
| Touch | FocalTech FT7511 at SMBus 0x38, up to 10 points |
| Ethernet | Two Intel I210: one on the module (MAC `00:90:FB:…`), one on the carrier (`D8:C4:97:…` / `B4:A9:FC:…`). PoE through the carrier |
| Power | **PoE, about 24 W** (label: 57 V 447 mA, 802.3at class) |
| FPGA ("CPLD") | Altera MAX 10 `10M08SAU169C8G` on the carrier: backlight, power enables, interrupt controller, resets, watchdog. LPC I/O 0x280–0x2BF, IRQ 7 |
| Side lights | 8 TI LP55231 LED drivers, 4 RGB zones per long side |
| Audio | Realtek ALC298 HDA codec + speakers; Conexant CX20921 USB voice processor (the microphone) |
| Bluetooth | CSR8510 A10 (Bluetooth 4.0) on internal USB. **No Wi-Fi** |
| NFC | NXP PN547/PN7120 class, **fitted on some units only** |
| Sensors | Bosch BMA255 accelerometer, Intersil ISL29023 ambient light, 3× TI TMP75B temperature, TI INA226 power monitor |
| TPM | Infineon SLB9665 (TPM 2.0) |
| Video out | HDMI |
| USB | 2× USB 3.0 |

### Identifying parts

- **Module ID:** the white barcode sticker on the module is the module I210's MAC (`0090FB……`).
  The green sticker's serial starts with year+week (`1925` = 2019 week 25).
- **The "AMI Aptio" / "BIOS: R1.00.E0" stickers don't tell you what is flashed.** Modules
  came with either Facebook's coreboot or Portwell's AMI firmware.
- **Board revision:** the upper nibble of I/O port 0x283 is the PCB version (read-only).
  coreboot uses it to pick the memory configuration and the bridge timing:

  | PCB version | Memory | Bridge timing coreboot writes |
  |---|---|---|
  | 0–5 | Samsung K4B8G1646D | B101UAN01 |
  | 6 | Micron MT41K512M16HA-125A | B101UAN01 |
  | 7 | Micron MT41K512M16HA-125A | B101UAN08 |
  | 8+ | Kingston B5116ECMDXGGB | B101UAN08 |

  The panel itself isn't detected. If a unit's panel was swapped and doesn't match its PCB
  version, the bridge gets the other panel's timing (expect a dark or flickering panel).

### Connectors (carrier)

CN3 LCD 45-pin · CN4 touch panel 10-pin · CN5 LED boards 28-pin · CN8 to the IO board (61-pin FPC).
There is a 5-pin header at the top right labelled RX / TX / 3V / NC / G — probably a 3.3 V UART;
not tried.

## SMBus (Intel i801, Linux `i2c-0`)

Linux needs `acpi_enforce_resources=lax` and `i2c_i801.disable_features=0x10` on the kernel
command line to use this bus.

| Address | Device | Notes |
|---|---|---|
| 0x10 | Bosch BMA255 (BMC150 accel) | Chip ID 0xFA. Kernel driver `bmc150-accel` (as `bma255`) |
| 0x12 | BMC150 magnetometer half | Asleep, unused |
| 0x38 | FocalTech FT7511 touch | Chip ID 0x54. Standard FT5x register layout |
| 0x40 | TI INA226 power monitor | 5 V rail. No driver in Alpine's kernel; shunt value unknown |
| 0x44 | Intersil ISL29023 ambient light | On the small board behind the bezel window, bottom edge. Interrupt on FPGA line 3 |
| 0x48, 0x4A, 0x4B | TI **TMP75B** temperature | Driver `lm75` as `tmp75b` (not `tmp75`: the config bits differ). Locations unknown |
| 0x57 | Probably an ID EEPROM | |
| 0x68 | TC358860 eDP→DSI bridge | Programmed by coreboot. Don't write to it from Linux |
| 0x72 | TI PCA9543A I²C switch | Channel 0 = left LED board, 1 = right |
| 0x32–0x35 (behind 0x72) | TI LP55231 ×4 per channel | The side lights |
| 0x28 (behind 0x72, left) | NFC controller | Only on units that have it |

The whole bus can occasionally go silent (every address NACKs). A **cold power cycle** (PoE
out for ~10 s) brings it back; a reboot doesn't. See [troubleshooting](troubleshooting.md).

## The FPGA (I/O 0x280–0x2BF)

Ports are `0x280 + register`. Ports 0x280/0x281 read `FA CE` (the signature our drivers check).

| Register | Port | Function |
|---|---|---|
| 3 | 0x283 | Upper nibble: PCB version |
| 6 | 0x286 | Power enables, one bit each (below). Reads 0xFF after power-up |
| 9 | 0x289 | **Screen backlight, 0–255.** The only working backlight control — `intel_backlight` drives nothing on this board |
| 0x0A | 0x28A | Interrupt line levels |
| 0x0B | 0x28B | Interrupt type: 1 = edge, 0 = level |
| 0x0C | 0x28C | Polarity: 1 = rising/high, 0 = falling/low (no both-edges mode) |
| 0x0D | 0x28D | Acknowledge: **write 1 to the line's bit only.** Reads back the *inverted line levels*, so read-modify-write acks other lines too |
| 0x0E | 0x28E | Interrupt enable |
| 0x0F | 0x28F | Pending (enabled lines only). Edge: latched until acked. Level: pending while asserted |
| 0x1C | 0x29C | **Watchdog** (below) |

**Enables (register 6), bit 0–7:** `hdmi_en`, `nfc_en`, `backlight_en`, `bt_ant_hi_pwr_en`,
`usb_a_en`, `usb_b_en`, `usb_b_hi_power_en`, `usb_a_hi_power_en`. Which physical USB connector
each `usb_*` line powers is not mapped yet — the microphone and Bluetooth are USB devices
too, so test with care.

**Interrupt lines (parent: LPC IRQ 7), 0–7:** touch panel, NFC, current sense, ambient light,
audio codec, I²C, eDP, accelerometer. At rest lines 0, 2, 3, 5 idle high (active-low), 1, 4,
6, 7 idle low. The touch line pulses low ~10 ms per report.

**Resets** (Facebook's naming, not used by our drivers): `lanc_rst`, `tpm_rst`, `voice_rst`,
`touchpanel_rst`, `i2c_switch_rst`, `dsi_bridge_rst`, `bluetooth_rst`.

### Watchdog

Port 0x29C, bits 3–0 = minutes left (max 15), counting down once a minute. At zero the FPGA
holds the power button: the board powers off and back on. **Writing 0xCF reloads it.** Our
coreboot feeds it during boot and Gizmo OS's `gizmo-wdt` service every 60 s. Any other OS (a
live USB stick, for example) must feed it or the panel restarts after ~15 minutes:

```sh
while :; do printf '\317' | dd of=/dev/port bs=1 seek=668 count=1 conv=notrunc 2>/dev/null; sleep 60; done &
```

## Side lights

Four RGB zones per long side, **numbered top to bottom with the unit in its table-top stand**
(LP55231 0x32 → 0x35). Each chip's nine outputs are wired D1–D3 blue, D4–D6 green, D7–D9 red,
driven together, so each chip is one colour zone of about 5–6 LEDs; finer control isn't
possible. At power-up the chips light white (red 240, green 190, blue 160) before any firmware
runs. Slight pink corners are normal LED variance.

## Display and orientation

The panel is portrait (1200×1920). For landscape the compositor uses transform 90 and the
console `fbcon=rotate:3`. The accelerometer sits in the **body**, not the screen, so the
table-top stand reads as lying flat:

| Pose | Dominant axis | Transform |
|---|---|---|
| Table-top stand | z+ | 90 |
| Wall/landscape, same edge down as in the stand | x+ | 90 |
| Landscape, other way up | x− | 270 |
| Standing on end | y− | 0 |
| Standing on the other end | y+ | 180 |

Touch calibration matrices (libinput) per transform: 0 `1 0 0 0 1 0`, 90 `0 -1 1 1 0 0`,
180 `-1 0 1 0 -1 1`, 270 `0 1 0 -1 0 1`.

## Audio, radios

- **Speaker:** ALC298, ALSA card `PCH` device 0, stereo. Master starts **muted at 0 %**.
- **Microphone:** CX20921, ALSA card `CX20921`, 16 kHz mono — good enough for voice assistants.
  The ALC298 "internal mic" records silence; don't use it.
- **Bluetooth:** CSR8510 on the left LED board, antenna along the bottom edge. Works with btusb (`hci0`).
- **NFC:** on the units we probed nothing answers at 0x28–0x2B, even with `nfc_en` on, but a
  board photographed with an NXP "71201" (PN7120) chip and an antenna in the bezel shows it is
  fitted on some units. Alpine's kernel lacks `nxp-nci`. Reports from NFC-equipped units welcome.

## Flash chips

| Chip | Where | Voltage | Contents |
|---|---|---|---|
| Winbond W25Q64FW, 8 MiB (flashrom: `W25Q64.W`) | Back of the compute module, between SoC and the Qseven edge | **1.8 V** | The firmware the board boots |
| Winbond W25Q64FV, 8 MiB (U30; flashrom: `W25Q64BV/W25Q64CV/W25Q64FV`) | Carrier, between the CX20921 and the TPM | 3.3 V | A full Facebook coreboot image; a second boot flash (selection mechanism unknown, probably the FPGA) |
| Winbond 25Q32JV, 4 MiB (U2) | Carrier, next to the CX20921 | 3.3 V | Probably the voice processor's firmware |
| MXIC MX25L8006E / MX25L1606E | Module front | 3.3 V | I210 NVM and unknown |

**Paint dots on chips are QC marks, not pin 1.** Pin 1 is the moulded dimple.

### Firmware layouts

| Region | Facebook coreboot | Portwell AMI |
|---|---|---|
| Descriptor | 0x000000–0x000FFF | 0x000000–0x000FFF |
| TXE | 0x001000–0x1FFFFF (2 MiB) | 0x001000–0x2FFFFF (**3 MiB**) |
| BIOS | 0x200000–0x7FFFFF (6 MiB) | 0x300000–0x7FFFFF (**5 MiB**) |

Our images carry Facebook's descriptor and TXE, so a **full-chip write** works on both kinds of
module. Don't use `flashrom --ifd -i bios` on an AMI module: it takes the layout from the chip,
writes only from 0x300000 and keeps the AMI TXE, and the board won't boot.

## How the original units worked

Facebook's firmware (coreboot with a Linux network-bootloader payload) fetched the product OS
from Facebook's servers and cached it on the eMMC; AMI units ran iPXE against Facebook's
servers. With those servers gone, the units boot-loop. Facebook's OS drove the FPGA, touch and
LEDs from user space with its own GPL kernel modules, which is where most of the register map
above was confirmed.

## Photos

`photos/` has board, chip and connector photos of the module, carrier and LED boards.
