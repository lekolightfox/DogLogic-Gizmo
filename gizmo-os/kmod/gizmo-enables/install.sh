#!/bin/sh
# Install gizmo-enables on a Gizmo OS unit (as root, in this directory): builds it for every
# installed kernel with akms and loads it at boot (/etc/modules). Loading changes no line.
set -eu
cd "$(dirname "$0")"
. ./AKMBUILD
apk add -q akms linux-lts-dev libgpiod
dst=/usr/src/$modname-$modver
rm -rf "$dst" && mkdir -p "$dst"
cp AKMBUILD Makefile gizmo-enables.c "$dst"/
akms install "$dst"
grep -qx gizmo-enables /etc/modules || echo gizmo-enables >> /etc/modules
modprobe gizmo-enables
chip=$(gpiodetect | awk '/\[gizmo-enables\]/ {print $1}')
gpioinfo -c "$chip"
