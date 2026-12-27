#!/bin/sh
# Flash a ROM to a compute module's own flash chip with a CH341A.
# Winbond W25Q64FW, 1.8 V: CH341A WITH the 1.8 V adapter, unit UNPOWERED (PoE out),
# clip on the back of the module, red stripe to the chip's red dot.
# Full-chip write: our images carry Facebook's descriptor + TXE, so this is safe on
# Facebook and AMI modules alike. Two backup reads must match before anything is written;
# ends with an independent read-back. On macOS no sudo is needed (ignore the libusb warning); on Linux run as root.
# Usage: flash_module.sh <rom> [tag]   (tag = module MAC sticker, names the backups)
set -e
CHIP="W25Q64.W"
ROM=${1:?usage: $0 <rom> [tag]}
TAG=${2:-$(date +%Y%m%d-%H%M%S)}
B=${GIZMO_BACKUPS:-$HOME/gizmo-backups}
mkdir -p "$B"
sum5() { if command -v md5 >/dev/null 2>&1; then md5 -q "$1"; else md5sum "$1" | cut -d" " -f1; fi; }
[ -f "$ROM" ] || { echo "!! $ROM not found"; exit 1; }
echo "== Checking for the 1.8 V module chip ($CHIP)"
flashrom -p ch341a_spi -c "$CHIP" 2>&1 | grep -q "Found .*\"$CHIP\"" || {
	echo "!! $CHIP not found - is the 1.8 V adapter on and the clip seated on the module chip?"; exit 1; }
for i in 1 2; do
	echo "== Backup read $i"
	flashrom -p ch341a_spi -c "$CHIP" -r "$B/module_${TAG}_read$i.bin"
done
m1=$(sum5 "$B/module_${TAG}_read1.bin"); m2=$(sum5 "$B/module_${TAG}_read2.bin")
echo "read1 $m1"; echo "read2 $m2"
[ "$m1" = "$m2" ] || { echo "!! Backup reads differ - bad clip contact. Not writing."; exit 1; }
echo "== Writing $ROM ($(sum5 "$ROM"))"
flashrom -p ch341a_spi -c "$CHIP" -w "$ROM"
flashrom -p ch341a_spi -c "$CHIP" -r "/tmp/module_readback_$TAG.bin"
[ "$(sum5 "/tmp/module_readback_$TAG.bin")" = "$(sum5 "$ROM")" ] && echo "== Read-back matches. Backup: $B/module_${TAG}_read1.bin" || { echo "!! Read-back differs"; exit 1; }
