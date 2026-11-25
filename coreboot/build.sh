#!/bin/sh
# Build the DogLogic Gizmo coreboot image for the Facebook FBG-1701.
#
# Usage: coreboot/build.sh <coreboot-tree> <ipxe-tree> [netfirst]
#
#   <coreboot-tree>  upstream coreboot (tested at commit cec041be0b) with the crossgcc i386
#                    toolchain built (make crossgcc-i386), submodules 3rdparty/fsp and
#                    3rdparty/intel-microcode, and the two blobs from your own board in
#                    3rdparty/blobs/mainboard/facebook/fbg1701/ (descriptor.bin, me.bin; see
#                    docs/firmware.md).
#   <ipxe-tree>      upstream iPXE (tested at 35bd9a8fd3).
#   netfirst         network before eMMC in the boot order (rescue/dev units).
#
# Extra make arguments go in $MAKEARGS, e.g. MAKEARGS="HOSTCC=gcc-14 HOSTCXX=g++-14" on
# Ubuntu 24.04. Writes coreboot/out/doglogic-gizmo[-netfirst].rom in this repository.
set -e
REPO=$(cd "$(dirname "$0")/.." && pwd)
CB=$(cd "${1:?usage: build.sh <coreboot-tree> <ipxe-tree> [netfirst]}" && pwd)
IPXE=$(cd "${2:?usage: build.sh <coreboot-tree> <ipxe-tree> [netfirst]}" && pwd)
ORDER=bootorder.txt SUFFIX=
[ "${3:-}" = netfirst ] && ORDER=bootorder-netfirst.txt SUFFIX=-netfirst
XGCC=$CB/util/crossgcc/xgcc/bin/i386-elf-
BLOBS=$CB/3rdparty/blobs/mainboard/facebook/fbg1701
JOBS=$(nproc 2>/dev/null || sysctl -n hw.ncpu)

for f in descriptor.bin me.bin; do
	[ -f "$BLOBS/$f" ] || { echo "!! missing $BLOBS/$f (see docs/firmware.md)"; exit 1; }
done
[ -x "${XGCC}gcc" ] || { echo "!! no i386 cross compiler - run 'make crossgcc-i386' in $CB"; exit 1; }

echo "== coreboot patch"
cd "$CB"
if git apply --check "$REPO/coreboot/gizmo.diff" 2>/dev/null; then
	git apply "$REPO/coreboot/gizmo.diff"
elif git apply -R --check "$REPO/coreboot/gizmo.diff" 2>/dev/null; then
	echo "already applied"
else
	echo "!! coreboot/gizmo.diff doesn't apply to this tree"; exit 1
fi

echo "== iPXE for the Intel I210 (no POST-time Ctrl-B prompt)"
cp "$REPO/coreboot/ipxe/general.h" "$IPXE/src/config/local/general.h"
make -C "$IPXE/src" -j"$JOBS" CROSS="$XGCC" bin/80861533.rom

echo "== coreboot"
mkdir -p "$CB/gizmo"
cp "$IPXE/src/bin/80861533.rom" "$CB/gizmo/80861533.rom"
cp "$REPO/coreboot/$ORDER" "$CB/gizmo/bootorder.txt"
cp "$REPO/assets/doglogic-boot-logo-rot90.bmp" "$CB/gizmo/logo.bmp"
sed -e "s|^CONFIG_SEABIOS_BOOTORDER_FILE=.*|CONFIG_SEABIOS_BOOTORDER_FILE=\"$CB/gizmo/bootorder.txt\"|" \
    -e "s|^CONFIG_PXE_ROM_FILE=.*|CONFIG_PXE_ROM_FILE=\"$CB/gizmo/80861533.rom\"|" \
    -e "s|^CONFIG_BMP_LOGO_FILE_NAME=.*|CONFIG_BMP_LOGO_FILE_NAME=\"$CB/gizmo/logo.bmp\"|" \
    "$REPO/coreboot/gizmo.config" > .config
make olddefconfig $MAKEARGS
make -j"$JOBS" $MAKEARGS

mkdir -p "$REPO/coreboot/out"
OUT=$REPO/coreboot/out/doglogic-gizmo$SUFFIX.rom
cp build/coreboot.rom "$OUT"
build/cbfstool "$OUT" add-int -i 4000 -n etc/boot-menu-wait   # 4 s ESC window
echo "== $OUT"
(md5sum "$OUT" 2>/dev/null || md5 "$OUT")
