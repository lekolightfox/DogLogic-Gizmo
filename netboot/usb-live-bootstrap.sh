#!/bin/sh
# Gizmo live-USB bootstrap: watchdog feeder + SSH with your key. Serve as "h" from serve/ (with
# your public key as "key"); on the Gizmo: setup-interfaces -ar; wget <server>/h && sh h <server>.
# Uses the stick's packages first.
S=${1:?usage: sh h <server-ip>}
# Keep the FPGA watchdog fed (port 0x29c, reload 0xCF) - the live system has no gizmo-wdt.
( while :; do printf '\317' | dd of=/dev/port bs=1 seek=668 count=1 conv=notrunc 2>/dev/null; sleep 60; done ) >/dev/null 2>&1 &
echo ">> watchdog feeder started"
# The network may have no internet: fetch Alpine packages through the relay
# (gizmo-netserve.py), which provision.sh's dl-cdn URLs then reach too.
grep -q "dl-cdn.alpinelinux.org" /etc/hosts || echo "$S dl-cdn.alpinelinux.org" >> /etc/hosts
echo ">> openssh (from the stick first)"
if ! apk add -q openssh 2>/dev/null; then
	echo ">> not on the stick, trying dl-cdn.alpinelinux.org"
	printf 'http://dl-cdn.alpinelinux.org/alpine/v3.24/main\n' >> /etc/apk/repositories
	apk update -q && apk add -q openssh || { echo "!! no openssh: no internet from the Gizmo"; exit 1; }
fi
mkdir -p /root/.ssh && chmod 700 /root/.ssh
wget -q -O /root/.ssh/authorized_keys http://$S:8000/key && chmod 600 /root/.ssh/authorized_keys
rc-service sshd start
hostname gizmo-live
echo
echo "READY  ip: $(ip -4 -o addr show | awk '!/ lo /{print $4}' | tr '\n' ' ')"
