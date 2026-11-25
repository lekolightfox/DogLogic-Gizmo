#!/bin/sh
# Read-only hardware probe for the FBG-1701 (Gizmo). Run as root on the unit:
#   sudo sh gizmo-probe.sh > gizmo-probe.txt 2>&1
# Nothing here writes to hardware. SMBus scan uses read mode (-r) only.

section() { echo; echo "===== $1"; }

section "dmi"
for f in sys_vendor product_name board_vendor board_name bios_version; do
	printf '%s: ' "$f"; cat /sys/class/dmi/id/$f 2>/dev/null
done

section "kernel"
uname -a
cat /proc/cmdline

section "lspci"
lspci -nnk 2>/dev/null || echo "lspci missing (apt install pciutils)"

section "lsusb tree"
lsusb -t 2>/dev/null || echo "lsusb missing (apt install usbutils)"
section "lsusb ids"
lsusb 2>/dev/null

section "input devices"
cat /proc/bus/input/devices

section "hid devices"
ls -l /sys/bus/hid/devices/ 2>/dev/null
for d in /sys/bus/hid/devices/*; do
	[ -e "$d/uevent" ] && { echo "-- $d"; cat "$d/uevent"; }
done

section "leds / backlight"
ls -l /sys/class/leds/ /sys/class/backlight/ 2>/dev/null

section "drm connectors"
for c in /sys/class/drm/card*-*; do
	[ -e "$c/status" ] && echo "$(basename "$c"): $(cat "$c/status") $(head -1 "$c/modes" 2>/dev/null)"
done

section "i2c adapters"
modprobe i2c-dev 2>/dev/null
i2cdetect -l 2>/dev/null || echo "i2cdetect missing (apt install i2c-tools)"

section "smbus scan (read mode)"
for bus in $(i2cdetect -l 2>/dev/null | awk '/SMBus/ {sub("i2c-","",$1); print $1}'); do
	echo "-- i2c-$bus"
	i2cdetect -y -r "$bus" 2>&1
done

section "CPLD / EC I/O ports 0x280-0x2BF and 0x62/0x66"
python3 - <<'EOF' 2>&1
import os
fd = os.open("/dev/port", os.O_RDONLY)
def rd(p):
    os.lseek(fd, p, 0)
    return os.read(fd, 1)[0]
for base in range(0x280, 0x2C0, 16):
    print(hex(base), " ".join("%02x" % rd(base + i) for i in range(16)))
print("0x62", "%02x" % rd(0x62), "0x66", "%02x" % rd(0x66))
EOF

section "dmesg: touch / hid / i2c / usb"
dmesg 2>/dev/null | grep -iE 'touch|hid|i2c|input:|usb [0-9-.]+: (new|Product|Manufacturer)|cpld|ite|led' | tail -120
