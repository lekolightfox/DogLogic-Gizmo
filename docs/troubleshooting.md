# Troubleshooting and traps

## Power

**The panel switches off by itself under load** — the PoE source can't deliver ~24 W. A plain
802.3af port (15.4 W) or a switch with an undersized power supply trips when CPU and GPU burst
(for example when an app starts); there is no log message, the board just goes dark. Use a
PoE+ (802.3at) port or a 48 V injector rated for at least 24 W. Passive 48 V injectors are
always on: plug them only into a Gizmo.

If you're stuck with a weak port, capping the clocks helps:

```sh
echo 300 > /sys/class/drm/card0/gt_max_freq_mhz
echo 300 > /sys/class/drm/card0/gt_boost_freq_mhz
echo 1 > /sys/devices/system/cpu/intel_pstate/no_turbo
```

**The panel restarts every ~15 minutes** — nothing is feeding the FPGA watchdog (a live USB
stick or another OS). See [hardware](hardware.md#watchdog).

**The clock is wrong after every power cut** — the RTC battery is flat on most units. Gizmo OS
sets the time over NTP (chrony); set NTP servers in the menu if your network has its own.

## Boot

**Black screen for about a minute on the first boot after a flash** — memory training. Normal;
wait for the second boot before judging anything.

**Hangs at `Booting from Hard Disk...`** — check the eMMC for a boot-sector virus (below)
before anything else.

**Netbooted Linux hangs seconds after starting** — it was started from iPXE's shell while SeaBIOS
was still in POST. Use the ESC menu's iPXE entry, a `netfirst` image, or Ctrl-B only at iPXE's
prompt once it is booting.

## Boot-sector virus on refurbished units

Several surplus units came with an old boot-sector virus in the eMMC's MBR. It chain-loads with
the wrong disk geometry, so the unit hangs at `Booting from Hard Disk...`, and if such a unit
boots its old disk with a **USB stick plugged in**, the stick gets infected too (and infects
the next unit you boot from it).

- Signs: the MBR starts `fa 33 c0 8e d0 bc 00 7c 16 07 bb 78 06 8d 87 8a` instead of syslinux's
  `33 c0 fa 8e d8`; an emptied partition table; a hidden stage 2 a few sectors long.
- Check read-only from the netboot rescue system: `tools/gz-check.sh` (uses `tools/vscan.py`),
  or `python3 tools/vscan.py /dev/mmcblk0`.
- Fix: provisioning (fresh partitions + mkfs) removes it. For an existing install, restore the
  MBR with `dd if=/usr/share/syslinux/mbr.bin of=/dev/mmcblk0 bs=440 count=1 conv=notrunc`
  and check whether stage 2 overwrote a file (`gz-check.sh` names the owner; `apk audit --system`).
- **Netboot new units instead of using a USB stick until their eMMC has been checked.** Clean an
  infected stick by zeroing it completely before writing an image again.

## SMBus goes silent

Symptoms: touch and sensors stop, the screen may flicker (`eDP-1: Bad link detected`), or stays
dark from boot with `Writing eDP bridge failed!` in `cbmem -1`. `i2cdetect -y -r 0` shows no
devices. A reboot doesn't help; **a cold power cycle (PoE out ~10 s) does.** Short sub-second
dropouts also happen occasionally. The cause isn't known yet (not the 5 V rail, load steps or
connectors in our tests); reports welcome.

## Linux

- **Don't remove mdev without enabling udev's runlevel services** — the board comes up with no
  network and no display. Gizmo OS uses udev.
- **New services don't start on the first boot** with a flat RTC: run `rc-update -u` (provisioning
  does this).
- **busybox `pkill -x name` never matches** (it compares the full path) — use `kill $(pidof name)`.
- **`pkill -f` over ssh kills your own session** (it matches the remote shell's command line) —
  use a pattern like `"nam[e]"`.
- **cage keeps running after SIGTERM** while its child (a relaunch loop) lives, and the next start
  fails with `seat is VT-bound and has an active client`. `gizmo-kiosk` stops every kiosk-user
  process for that reason.
- **Chromium `--kiosk` under cage still shows tabs and the address bar** — use `--app=<URL>`.
- **No DHCP on the network:** reach a unit over IPv6 link-local — the address is the EUI-64 of the
  carrier MAC (`ssh root@fe80::…%<interface>`).
- **Catching a crash's last words:** netconsole, e.g.
  `modprobe netconsole netconsole=6665@<gizmo-ip>/eth0,6666@<your-ip>/<your-mac>` and a UDP
  listener on port 6666.
- **Reading the firmware log of a hung boot without a serial cable:** the watchdog restart keeps
  RAM, so `cbmem -c` on the next boot still has the hung boot's log (power-cycle first so the
  buffer is empty).

## Not done yet

- NFC (needs a unit with the chip, and `nxp-nci` built with akms)
- Which USB connector each `usb_*` enable powers
- Accelerometer motion via interrupt line 7
- Assist voice satellite and media player in the agent; encryption for the ESPHome API
- `provision.sh` installing the drivers, audio setup and the agent's ESPHome files
- Switching the white side lights off before Linux loads (would need coreboot)
