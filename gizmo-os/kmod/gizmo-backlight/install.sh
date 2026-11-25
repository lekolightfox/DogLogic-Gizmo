#!/bin/sh
# Install gizmo-backlight on a Gizmo OS unit (as root, in this directory):
# builds it for every installed kernel with akms, loads it at boot, video group may write.
set -eu
cd "$(dirname "$0")"
. ./AKMBUILD
apk add -q akms linux-lts-dev
dst=/usr/src/$modname-$modver
rm -rf "$dst" && mkdir -p "$dst"
cp AKMBUILD Makefile gizmo-backlight.c "$dst"/
akms install "$dst"
install -Dm644 99-gizmo-backlight.rules /etc/udev/rules.d/99-gizmo-backlight.rules
grep -qx gizmo-backlight /etc/modules || echo gizmo-backlight >> /etc/modules
modprobe gizmo-backlight
udevadm control --reload
udevadm trigger --subsystem-match=backlight --action=add
udevadm settle
b=/sys/class/backlight/gizmo_backlight
echo "gizmo_backlight: $(cat $b/brightness)/$(cat $b/max_brightness), $(ls -l $b/brightness | tr -s ' ' | cut -d' ' -f1,4)"
