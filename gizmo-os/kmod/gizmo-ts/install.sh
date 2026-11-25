#!/bin/sh
# Build gizmo-ts on a Gizmo OS unit (as root, in this directory). Needs gizmo-intc.
# Does NOT switch touch over — ft5x-uinput keeps running. To switch to the kernel driver:
#   rc-update del gizmo-touch default; rc-service gizmo-touch stop
#   echo gizmo-ts >> /etc/modules            (after gizmo-intc)
#   modprobe gizmo-ts
# and match the libinput calibration udev rule to the new device name "generic ft5x06 (88)".
set -eu
cd "$(dirname "$0")"
. ./AKMBUILD
apk add -q akms linux-lts-dev
dst=/usr/src/$modname-$modver
rm -rf "$dst" && mkdir -p "$dst"
cp AKMBUILD Makefile gizmo-ts.c "$dst"/
akms install "$dst"
echo "gizmo-ts built; not loaded (see the comment in install.sh to switch touch over)"
