#!/bin/sh
# Install gizmo-leds on a Gizmo OS unit (as root, in this directory): builds the module for
# every installed kernel with akms, starts the light zones at boot, video group may write.
set -eu
cd "$(dirname "$0")"
. ./AKMBUILD
apk add -q akms linux-lts-dev
dst=/usr/src/$modname-$modver
rm -rf "$dst" && mkdir -p "$dst"
cp AKMBUILD Makefile gizmo-leds.c "$dst"/
akms install "$dst"
install -Dm644 99-gizmo-leds.rules /etc/udev/rules.d/99-gizmo-leds.rules
install -m755 gizmo-leds.initd /etc/init.d/gizmo-leds
udevadm control --reload
rc-update add gizmo-leds default >/dev/null
rc-update -u >/dev/null 2>&1 || true
# An update: the service does not unload the running driver, so the old version would stay.
if [ -d /sys/module/gizmo_leds ]; then modprobe -r gizmo-leds; fi
rc-service gizmo-leds restart
udevadm settle
for l in /sys/class/leds/gizmo:rgb:*; do
	echo "${l##*/}: brightness $(cat $l/brightness) rgb $(cat $l/multi_intensity) $(ls -l $l/brightness | tr -s ' ' | cut -d' ' -f1,4)"
done
