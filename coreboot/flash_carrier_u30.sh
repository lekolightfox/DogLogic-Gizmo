#!/bin/sh
# Flash a ROM to a carrier's U30 (Winbond W25Q64FV, 3.3 V) with a CH341A.
# CH341A WITHOUT the 1.8 V adapter, carrier UNPOWERED (PoE out), clip on U30 by the dimple.
# Two backup reads must match before anything is written; ends with an independent read-back.
# On macOS no sudo is needed (ignore the libusb "Cannot detach" warning); on Linux run as root.
# Usage: flash_carrier_u30.sh <rom> [tag]
set -e
CHIP="W25Q64BV/W25Q64CV/W25Q64FV"
ROM=${1:?usage: $0 <rom> [tag]}
TAG=${2:-$(date +%Y%m%d-%H%M%S)}
B=${GIZMO_BACKUPS:-$HOME/gizmo-backups}
mkdir -p "$B"
sum5() { if command -v md5 >/dev/null 2>&1; then md5 -q "$1"; else md5sum "$1" | cut -d" " -f1; fi; }
[ -f "$ROM" ] || { echo "!! $ROM not found"; exit 1; }
echo "== Checking for the 3.3 V U30 chip"
flashrom -p ch341a_spi -c "$CHIP" 2>&1 | grep -q "Found .*\"$CHIP\"" || {
	echo "!! $CHIP not found - is the 1.8 V adapter OFF and the clip seated on U30?"; exit 1; }
for i in 1 2; do
	echo "== Backup read $i"
	flashrom -p ch341a_spi -c "$CHIP" -r "$B/carrier_U30_${TAG}_read$i.bin"
done
m1=$(sum5 "$B/carrier_U30_${TAG}_read1.bin"); m2=$(sum5 "$B/carrier_U30_${TAG}_read2.bin")
echo "read1 $m1"; echo "read2 $m2"
[ "$m1" = "$m2" ] || { echo "!! Backup reads differ - bad clip contact. Not writing."; exit 1; }
echo "== Writing $ROM ($(sum5 "$ROM"))"
flashrom -p ch341a_spi -c "$CHIP" -w "$ROM"
flashrom -p ch341a_spi -c "$CHIP" -r "/tmp/U30_readback_$TAG.bin"
[ "$(sum5 "/tmp/U30_readback_$TAG.bin")" = "$(sum5 "$ROM")" ] && echo "== Read-back matches. Backup: $B/carrier_U30_${TAG}_read1.bin" || { echo "!! Read-back differs"; exit 1; }
