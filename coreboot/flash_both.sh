#!/bin/sh
# Back up and flash a compute module's chip and a carrier's U30 at the same time (macOS),
# with two CH341A programmers. Unit UNPOWERED (PoE out), module OUT of the carrier.
#
#   module chip  W25Q64FW  1.8 V  CH341A WITH the 1.8 V adapter
#   carrier U30  W25Q64FV  3.3 V  CH341A WITHOUT the adapter
#
# !! Check which clip is which before running: merely probing the module chip without the
# !! adapter puts 3.3 V on it, and the script can't prevent that.
#
# Usage: flash_both.sh [--write] <module-mac> <carrier-mac> <rom>     (MACs from the stickers, they name the backups)
# Without --write it only identifies the chips and saves the backups. With --write it does that
# again, and writes only if both chips were read twice with matching results.
# An existing backup is never overwritten.
set -eu

FW="W25Q64.W"
FV="W25Q64BV/W25Q64CV/W25Q64FV"
SIZE=8388608
B=${GIZMO_BACKUPS:-$HOME/gizmo-backups}
HERE=$(cd "$(dirname "$0")" && pwd)

die() { echo "!! $*" >&2; exit 1; }
usage() { die "usage: flash_both.sh [--write] <module-mac> <carrier-mac> <rom>"; }
mac() { echo "$1" | tr -d ':-' | tr a-f A-F | grep -Ex '[0-9A-F]{12}' || die "not a MAC address: $1"; }

WRITE=
[ "${1:-}" = --write ] && { WRITE=1; shift; }
[ $# -eq 3 ] || usage
MODULE=$(mac "$1")
CARRIER=$(mac "$2")
ROM=$3
case "$MODULE" in 0090FB*) ;; *) die "module MACs start with 0090FB, got $MODULE" ;; esac
case "$CARRIER" in 0090FB*) die "$CARRIER is a module MAC, not a carrier's" ;; esac
[ -f "$ROM" ] || die "$ROM not found"
[ "$(stat -f %z "$ROM")" = $SIZE ] || die "$ROM is not a full 8 MiB image"
[ "$(uname)" = Darwin ] || die "macOS only - elsewhere use flash_module.sh and flash_carrier_u30.sh"
mkdir -p "$B"

T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
USB=${LIBUSB_PREFIX:-/opt/homebrew/opt/libusb}
clang -O2 -Wall -I"$USB/include/libusb-1.0" -L"$USB/lib" -lusb-1.0 -DLIST -o "$T/list" "$HERE/ch341a-pick.c"
clang -O2 -Wall -I"$USB/include/libusb-1.0" -L"$USB/lib" -lusb-1.0 -dynamiclib -o "$T/pick.dylib" "$HERE/ch341a-pick.c"

# fr <location> <flashrom arguments...>
fr() {
	loc=$1; shift
	CH341A_LOC=$loc DYLD_INSERT_LIBRARIES="$T/pick.dylib" flashrom -p ch341a_spi "$@"
}
# both <function>: run it for the two chips at once, fail if either fails
both() {
	"$1" module "$MLOC" "$FW" & p1=$!
	"$1" U30 "$ULOC" "$FV" & p2=$!
	rc=0
	wait $p1 || rc=1
	wait $p2 || rc=1
	return $rc
}

echo "== Looking for two CH341A programmers"
"$T/list" > "$T/locs"
n=$(grep -c . "$T/locs" || true)
[ "$n" = 2 ] || die "found $n CH341A programmer(s), need exactly 2"

MLOC= ULOC=
for loc in $(cat "$T/locs"); do
	fr "$loc" > "$T/probe" 2>&1 || true
	grep -q "ch341a-pick: $loc opened" "$T/probe" || { cat "$T/probe"; die "could not open the programmer at $loc"; }
	if grep -qF "\"$FW\"" "$T/probe"; then
		echo "$loc: module chip ($FW)"
		[ -z "$MLOC" ] || die "both clips are on a 1.8 V module chip"
		MLOC=$loc
	elif grep -qF "\"$FV\"" "$T/probe"; then
		echo "$loc: carrier U30 ($FV)"
		[ -z "$ULOC" ] || die "both clips are on a 3.3 V chip"
		ULOC=$loc
	else
		echo "$loc: no known chip"
		grep -E '^Found|No EEPROM' "$T/probe" || true
	fi
done
[ -n "$MLOC" ] || die "module chip not found - is the 1.8 V adapter on, in the 25xx socket, and the clip seated?"
[ -n "$ULOC" ] || die "U30 not found - is the adapter OFF, the cable in the 25xx socket, and the clip seated?"

backup() {
	for i in 1 2; do
		fr "$2" -c "$3" -r "$T/$1.$i" > "$T/$1.log" 2>&1 || { tail -5 "$T/$1.log"; echo "!! $1: read $i failed"; return 1; }
	done
	sum=$(md5 -q "$T/$1.1")
	[ "$sum" = "$(md5 -q "$T/$1.2")" ] || { echo "!! $1: the two reads differ - bad clip contact"; return 1; }
	# Every full image (Facebook, AMI, ours) has the flash descriptor signature at 0x10
	[ "$(xxd -s 16 -l 4 -p "$T/$1.1")" = 5aa5f00f ] || { echo "!! $1: no flash descriptor in the image read"; return 1; }
	if [ "$1" = module ]; then name=module_$MODULE; else name=carrier_U30_$CARRIER; fi
	if [ "$sum" = "$ROMSUM" ]; then
		echo "$1: already holds this ROM, no backup needed"
		return 0
	fi
	for old in "$B/$name"_*read1.bin; do
		[ -f "$old" ] && [ "$(md5 -q "$old")" = "$sum" ] && { echo "$1: $sum, same as the existing $old"; return 0; }
	done
	[ ! -e "$B/${name}_read1.bin" ] && [ ! -e "$B/${name}_read2.bin" ] || name=${name}_$(date +%Y%m%d-%H%M%S)
	cp "$T/$1.1" "$B/${name}_read1.bin" && cp "$T/$1.2" "$B/${name}_read2.bin" || { echo "!! $1: could not save the backup"; return 1; }
	echo "$1: $sum, saved as $B/${name}_read1.bin"
}

flash() {
	ok=1
	fr "$2" -c "$3" -w "$ROM" > "$T/$1.log" 2>&1 || ok=
	fr "$2" -c "$3" -r "$T/$1.back" > "$T/$1.log2" 2>&1 || ok=
	if [ -n "$ok" ] && [ "$(md5 -q "$T/$1.back")" = "$ROMSUM" ]; then
		echo "$1: written, read-back matches"
	else
		tail -8 "$T/$1.log"
		echo "!! $1: FAILED - leave the clip on and flash it again before powering the unit"
		return 1
	fi
}

ROMSUM=$(md5 -q "$ROM")
echo "== Two backup reads of each chip"
both backup || die "backup failed, nothing was written"
if [ -z "$WRITE" ]; then
	echo "== Backups done, nothing written. Run again with --write to flash $ROM"
	exit 0
fi
echo "== Writing $ROM ($ROMSUM) to both chips"
both flash || die "not every chip was flashed, see above"
echo "== Both chips done"
