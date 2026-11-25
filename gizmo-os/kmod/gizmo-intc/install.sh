#!/bin/sh
# Install gizmo-intc on a Gizmo OS unit (as root, in this directory): builds it for every
# installed kernel with akms and loads it at boot (/etc/modules).
set -eu
cd "$(dirname "$0")"
. ./AKMBUILD
apk add -q akms linux-lts-dev libgpiod
dst=/usr/src/$modname-$modver
rm -rf "$dst" && mkdir -p "$dst"
cp AKMBUILD Makefile gizmo-intc.c "$dst"/
akms install "$dst"
grep -qx gizmo-intc /etc/modules || echo gizmo-intc >> /etc/modules
modprobe gizmo-intc
gpiodetect 2>/dev/null | grep gizmo-intc || echo "gizmo-intc gpiochip not found"
