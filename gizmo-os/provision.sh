#!/bin/sh
# Turn a netbooted FBG-1701 (rescue Alpine in RAM) into a Gizmo OS kiosk on its eMMC.
#
# Run on the Gizmo as root, e.g. from your computer:
#   ssh root@<gizmo> 'wget -qO- http://<server>:8000/gizmo/provision.sh | GIZMO_SRC=http://<server>:8000 sh -s -- gizmo-kitchen [app]'
#
# Base layer (every unit): watchdog, touch, sensors, MQTT agent, rotation, kiosk (seatd + cage
# as the unprivileged "kiosk" user). App layer, chosen by [app] and kept in /etc/gizmo-kiosk.conf:
#   browser  (default) a full-screen chromium on $GIZMO_KIOSK_URL (e.g. a Home Assistant dashboard)
#   customapp  a Qt app built on first boot from gizmo/customapp-src.tgz (bring your own source)
#   none     base layer only; the kiosk stays off until /etc/gizmo-kiosk.conf is set
#
# ERASES the eMMC. Everything else comes from your HTTP server ($GIZMO_SRC, e.g. gizmo-netserve.py):
#   gizmo/ft5x-uinput.c, gizmo-touch.initd, gizmo-wdt.initd, 99-gizmo-touch.rules
#   gizmo/gizmo-sensors.initd, gizmo-sensors.confd, gizmo-agent.py, gizmo-agent.initd, gizmo-agent.conf.example
#   gizmo/gizmo-rotate.py, gizmo-rotate.initd, gizmo-rotate.confd
#   gizmo/gizmo-kiosk.initd, gizmo-kiosk.confd, gizmo-kiosk-session, gizmo-kiosk.conf.example, gizmo-kiosk-setup.sh
#   gizmo/gizmo-keyboard.py, gizmo-kiosk-menu.py, gizmo-kiosk-menu.initd, gizmo-app.py, gizmo-sysconf.py
#   gizmo/customapp-src.tgz   Custom App source (CMakeLists.txt src qml tests tools profiles), app customapp only
#   key                     SSH public key for root
#
# No internet on the network? Point dl-cdn at a package relay (netboot/gizmo-netserve.py on the
# server relays and caches Alpine): GIZMO_DLCDN_IP=<server-ip>. The line goes into /etc/hosts in
# the rescue system and on the target (first boot needs it for the kiosk packages); the
# first-boot script removes it again once the kiosk is installed.
set -eu

HOST="${1:?usage: provision.sh <hostname> [browser|customapp|none]}"
APP="${2:-browser}"
SRC="${GIZMO_SRC:?set GIZMO_SRC=http://<server>:8000}"
KIOSK_URL="${GIZMO_KIOSK_URL:-http://homeassistant.local:8123/}"
DISK=/dev/mmcblk0
KERNELOPTS="quiet i2c_i801.disable_features=0x10 acpi_enforce_resources=lax rootfstype=ext4 net.ifnames=0 consoleblank=0 fbcon=rotate:3"
DLCDN_IP="${GIZMO_DLCDN_IP:-}"
RELAY_TAG="# gizmo-provision: package relay"
case "$APP" in customapp|browser|none) ;; *) echo "unknown app '$APP' (customapp, browser or none)"; exit 1 ;; esac
WORK=/tmp/gizmo-provision

say() { printf '\n== %s\n' "$*"; }
die() { echo "ERROR: $*. Stopping before reboot."; exit 1; }

# --- 0. Keep the FPGA watchdog fed: it power-cycles the board ~15 min after boot otherwise.
say "starting watchdog feeder (FPGA port 0x29c)"
( while :; do printf '\317' | dd of=/dev/port bs=1 seek=668 count=1 conv=notrunc 2>/dev/null; sleep 60; done ) &
FEEDER=$!
trap 'kill $FEEDER 2>/dev/null || true' EXIT

# --- 1. Sanity checks: right board, right disk.
say "checking hardware"
sig=$(dd if=/dev/port bs=1 skip=640 count=2 2>/dev/null | od -An -tx1 | tr -d ' \n')
[ "$sig" = "face" ] || { echo "FPGA signature is '$sig', not 'face' - is this an FBG-1701? Stopping."; exit 1; }
[ -b "$DISK" ] || { echo "$DISK not found. Stopping."; exit 1; }
size=$(cat /sys/block/mmcblk0/size)
[ "$size" -gt 10000000 ] && [ "$size" -lt 20000000 ] || { echo "$DISK is $size sectors, expected ~7.2 GB eMMC. Stopping."; exit 1; }
grep -q "^/dev/mmcblk0" /proc/mounts && { echo "$DISK is mounted - unmount it first. Stopping."; exit 1; }
echo "FBG-1701 FPGA ok, eMMC $((size / 2048)) MiB, PCB version $(( $(dd if=/dev/port bs=1 skip=643 count=1 2>/dev/null | od -An -tu1) >> 4 ))"

# --- 2. Base system settings in the rescue environment (setup-disk copies them).
say "hostname, network, repositories, time"
setup-hostname "$HOST" && hostname "$HOST"
cat > /etc/network/interfaces <<EOF
auto lo
iface lo inet loopback

auto eth0
iface eth0 inet dhcp

auto eth1
iface eth1 inet dhcp
EOF
if [ -n "$DLCDN_IP" ]; then
	sed -i "/$RELAY_TAG\$/d" /etc/hosts
	echo "$DLCDN_IP dl-cdn.alpinelinux.org $RELAY_TAG" >> /etc/hosts
	echo "packages via relay $DLCDN_IP"
fi
cat > /etc/apk/repositories <<EOF
http://dl-cdn.alpinelinux.org/alpine/v3.24/main
http://dl-cdn.alpinelinux.org/alpine/v3.24/community
EOF
apk update -q
setup-timezone -z America/Los_Angeles >/dev/null 2>&1 || true
apk add -q openssh chrony e2fsprogs syslinux sfdisk dosfstools eudev udev-init-scripts udev-init-scripts-openrc \
	i2c-tools python3 py3-paho-mqtt build-base linux-headers
rc-update add sshd default >/dev/null
rc-update add chronyd default >/dev/null
rc-update add networking boot >/dev/null
# Device manager: udev (Qt needs it to recognise the touchscreen). Do the runlevel links
# by hand - never leave the system without mdev *and* without udev.
rc-update del mdev sysinit >/dev/null 2>&1 || true
for s in udev udev-trigger udev-settle; do rc-update add $s sysinit >/dev/null; done
rc-update add udev-postmount default >/dev/null
printf 'i2c-dev\nuinput\n' >> /etc/modules
mkdir -p /root/.ssh && chmod 700 /root/.ssh
wget -qO /root/.ssh/authorized_keys "$SRC/key" && chmod 600 /root/.ssh/authorized_keys

# --- 3. Gizmo services (built here so the binary matches this Alpine).
say "gizmo services"
mkdir -p $WORK && cd $WORK
for f in ft5x-uinput.c gizmo-touch.initd gizmo-wdt.initd 99-gizmo-touch.rules \
	gizmo-sensors.initd gizmo-sensors.confd gizmo-agent.py gizmo-agent.initd gizmo-agent.conf.example \
	gizmo-rotate.py gizmo-rotate.initd gizmo-rotate.confd \
	gizmo-kiosk.initd gizmo-kiosk.confd gizmo-kiosk-session gizmo-kiosk.conf.example gizmo-kiosk-setup.sh \
	gizmo-keyboard.py \
	gizmo-kiosk-menu.py gizmo-kiosk-menu.initd gizmo-app.py gizmo-sysconf.py VERSION; do
	wget -q "$SRC/gizmo/$f"
done
gcc -O2 -Wall -o ft5x-uinput ft5x-uinput.c
install -Dm755 ft5x-uinput /usr/local/bin/ft5x-uinput
install -m755 gizmo-touch.initd /etc/init.d/gizmo-touch
install -m755 gizmo-wdt.initd /etc/init.d/gizmo-wdt
install -Dm644 99-gizmo-touch.rules /etc/udev/rules.d/99-gizmo-touch.rules
install -m755 gizmo-sensors.initd /etc/init.d/gizmo-sensors
install -m644 gizmo-sensors.confd /etc/conf.d/gizmo-sensors
install -m755 gizmo-agent.py /usr/local/bin/gizmo-agent
install -m755 gizmo-agent.initd /etc/init.d/gizmo-agent
[ -e /etc/gizmo-agent.conf ] || install -m600 gizmo-agent.conf.example /etc/gizmo-agent.conf
install -m755 gizmo-rotate.py /usr/local/bin/gizmo-rotate
install -m755 gizmo-rotate.initd /etc/init.d/gizmo-rotate
install -m644 gizmo-rotate.confd /etc/conf.d/gizmo-rotate
install -m755 gizmo-kiosk.initd /etc/init.d/gizmo-kiosk
install -m644 gizmo-kiosk.confd /etc/conf.d/gizmo-kiosk
install -m755 gizmo-kiosk-session /usr/local/bin/gizmo-kiosk-session
install -m755 gizmo-keyboard.py /usr/local/bin/gizmo-keyboard
install -Dm755 gizmo-kiosk-setup.sh /usr/local/sbin/gizmo-kiosk-setup
install -m755 gizmo-kiosk-menu.py /usr/local/bin/gizmo-kiosk-menu
install -m755 gizmo-kiosk-menu.initd /etc/init.d/gizmo-kiosk-menu
install -m755 gizmo-app.py /usr/local/bin/gizmo-app
install -m755 gizmo-sysconf.py /usr/local/bin/gizmo-sysconf
install -m644 VERSION /etc/gizmo-kiosk-version
install -m644 gizmo-kiosk.conf.example /etc/gizmo-kiosk.conf
sed -i "s|^KIOSK_URL=.*|KIOSK_URL=\"$KIOSK_URL\"|" /etc/gizmo-kiosk.conf
rc-update add gizmo-wdt boot >/dev/null
rc-update add gizmo-touch default >/dev/null
rc-update add gizmo-sensors default >/dev/null
rc-update add gizmo-agent default >/dev/null  # edit /etc/gizmo-agent.conf for the broker
rc-update add gizmo-rotate default >/dev/null
# gizmo-kiosk, gizmo-kiosk-menu (and seatd) are enabled by the first-boot script once the
# graphics stack is in.

# --- 4. Install to the eMMC.
say "installing Alpine to $DISK (erases it)"
export ERASE_DISKS="$DISK" BOOTLOADER=syslinux DISKLABEL=dos KERNELOPTS
# alpine-conf 3.22 (Alpine 3.24.3) fails part-way through its bootloader step ("bad option in
# substitution expression"), so don't stop here: step 5 checks and repairs the install.
setup-disk -m sys -s 0 "$DISK" || echo "WARNING: setup-disk reported an error - checking and repairing below"

# --- 5. Fix-ups setup-disk doesn't carry over, plus the first-boot kiosk install.
say "post-install configuration"
T=/mnt/gizmo-target
mkdir -p $T
mount -t ext4 ${DISK}p2 $T
mount -t ext4 ${DISK}p1 $T/boot
mkdir -p $T/root/.ssh && cp /root/.ssh/authorized_keys $T/root/.ssh/ && chmod 700 $T/root/.ssh && chmod 600 $T/root/.ssh/authorized_keys

# setup-disk no longer carries all of /etc (init scripts, conf.d, udev rules went missing: the
# runlevel links pointed at nothing, so no watchdog feeder) and never /usr/local. Copy the
# Gizmo files and the settings made above ourselves.
mkdir -p $T/usr/local/bin $T/usr/local/sbin $T/etc/init.d $T/etc/conf.d $T/etc/udev/rules.d $T/etc/apk $T/etc/network
cp -p /usr/local/bin/* $T/usr/local/bin/ && cp -p /usr/local/sbin/* $T/usr/local/sbin/
cp -p /etc/init.d/gizmo-* $T/etc/init.d/
cp -p /etc/conf.d/gizmo-* $T/etc/conf.d/
cp -p /etc/udev/rules.d/*.rules $T/etc/udev/rules.d/
cp -p /etc/gizmo-kiosk.conf /etc/gizmo-agent.conf /etc/gizmo-kiosk-version /etc/hostname /etc/hosts /etc/modules $T/etc/
cp -p /etc/apk/repositories $T/etc/apk/
cp -p /etc/network/interfaces $T/etc/network/
for s in udev udev-trigger udev-settle; do [ -e $T/etc/runlevels/sysinit/$s ] || ln -s /etc/init.d/$s $T/etc/runlevels/sysinit/$s; done
ls $T/etc/runlevels/sysinit | grep -q udev || die "udev not in sysinit on target"
for l in $T/etc/runlevels/*/*; do
	[ -e "$T/etc/init.d/${l##*/}" ] || die "runlevel ${l#$T} has no /etc/init.d/${l##*/} on the target"
done

# Clock: the RTC battery is flat (date resets to 2026-08-26 on every power cut) and there may
# be no NTP. With a clock that jumps back, OpenRC's dependency cache looks newer than the
# scripts and services get skipped. swclock instead of hwclock: boot never sets the clock
# earlier than the last saved time, saved at shutdown and every 15 minutes. chrony still
# corrects it when a time server is reachable.
rm -f $T/etc/runlevels/boot/hwclock
ln -sf /etc/init.d/swclock $T/etc/runlevels/boot/swclock
ln -sf /etc/init.d/crond $T/etc/runlevels/default/crond
mkdir -p $T/etc/periodic/15min
cat > $T/etc/periodic/15min/gizmo-swclock <<'EOF'
#!/bin/sh
# Save the time now and then, so a power cut doesn't send the clock back far (see swclock).
for b in /lib/rc/sbin/swclock /lib/rc/bin/swclock /sbin/swclock; do [ -x "$b" ] && exec "$b" --save; done
EOF
chmod 755 $T/etc/periodic/15min/gizmo-swclock

# Bootloader: write update-extlinux.conf ourselves (setup-disk's sed left it empty -> no
# extlinux.conf -> no boot), regenerate extlinux.conf, and make sure syslinux is installed,
# the MBR has syslinux's boot code (also replaces any old MBR code, e.g. the boot-sector
# virus some units had) and partition 1 is active.
uuid=$(blkid -s UUID -o value ${DISK}p2)
[ -n "$uuid" ] || die "no filesystem UUID on ${DISK}p2"
cat > $T/etc/update-extlinux.conf <<EOF
overwrite=1
vesa_menu=0
default_kernel_opts="$KERNELOPTS"
modules=sd-mod,usb-storage,ext4
root=UUID=$uuid
verbose=0
hidden=1
timeout=1
default=lts
serial_port=
serial_baud=115200
xen_opts=dom0_mem=384M
password=''
EOF
[ -x $T/sbin/update-extlinux ] || die "syslinux is not installed on the target"
for d in dev proc sys; do mount --bind /$d $T/$d; done
rc=0
chroot $T update-extlinux || rc=$?
[ -f $T/boot/ldlinux.sys ] || chroot $T extlinux --install /boot || rc=$?
chroot $T rc-update -u >/dev/null 2>&1 || true
for d in sys proc dev; do umount $T/$d; done
[ $rc -eq 0 ] || die "update-extlinux / extlinux failed ($rc)"
dd bs=440 count=1 conv=notrunc if=/usr/share/syslinux/mbr.bin of=$DISK 2>/dev/null || die "could not write the MBR boot code"
sfdisk --activate $DISK 1 >/dev/null 2>&1 || die "could not mark ${DISK}p1 active"
grep -q "root=UUID=$uuid" $T/boot/extlinux.conf && grep -q "net.ifnames=0" $T/boot/extlinux.conf ||
	die "extlinux.conf is missing the root UUID or the kernel options"
[ -f $T/boot/vmlinuz-lts ] && [ -f $T/boot/initramfs-lts ] || die "kernel or initramfs missing in /boot"
echo "bootloader ok: root=UUID=$uuid"

say "first-boot script (kiosk: $APP)"
# The graphics stack and the app are installed on first boot: the target has the right
# packages and room for them, the RAM system may not.
case "$APP" in
customapp)
	mkdir -p $T/opt/customapp/src
	if wget -qO $WORK/customapp-src.tgz "$SRC/gizmo/customapp-src.tgz"; then
		tar -xzf $WORK/customapp-src.tgz -C $T/opt/customapp/src
		echo "Custom App source installed; it builds itself on first boot"
	else
		echo "No $SRC/gizmo/customapp-src.tgz - the kiosk will stay off (install Custom App later with tools/fbg_build.sh)"
		APP=none
	fi
	;;
esac
mkdir -p $T/etc/local.d
cat > $T/etc/local.d/gizmo-firstboot.start <<EOF
#!/bin/sh
# One-time: install the kiosk layer with app "$APP", then drop the package-relay hosts line (if
# provisioning added one) and remove this script.
/usr/local/sbin/gizmo-kiosk-setup $APP >> /var/log/gizmo-firstboot.log 2>&1 &&
	sed -i '/$RELAY_TAG\$/d' /etc/hosts &&
	rm -f /etc/local.d/gizmo-firstboot.start
EOF
chmod 755 $T/etc/local.d/gizmo-firstboot.start
ln -sf /etc/init.d/local $T/etc/runlevels/default/local
echo "first boot installs the kiosk (log: /var/log/gizmo-firstboot.log)"

sync
umount $T/boot $T
say "done: $HOST is installed. Reboot it (netboot helper in local mode) to start from the eMMC."
