# Firmware

DogLogic Gizmo firmware is upstream coreboot (the `facebook/fbg1701` board) with SeaBIOS and
iPXE, plus a small patch:

- **FPGA watchdog** fed during boot (romstage and before FSP silicon init), so a slow boot isn't
  cut short.
- **Boot screen:** FSP GOP with the DogLogic logo (FSP only lights the panel when it has a logo),
  and a fix so SeaBIOS text and the **boot menu draw on the panel** (FSP 1.1 reported its
  framebuffer at the pre-enumeration aperture address).
- **SMBIOS** reads Facebook / FBG-1701.
- **iPXE** for the I210 without the POST-time Ctrl-B prompt (booting from that shell hangs Linux).
- **Boot order:** any USB port → eMMC → network port 1 → port 2. ESC opens the boot menu
  (4 s window). The `netfirst` variant puts network port 1 before the eMMC, for units you want
  to netboot hands-free.

No pre-built images are published; build your own.

## What you need

- A Linux build machine (tested: Ubuntu 24.04 arm64; coreboot cross-compiles).
- coreboot (tested at commit `cec041be0b`) with `3rdparty/fsp` and `3rdparty/intel-microcode`
  and the i386 toolchain: `make crossgcc-i386`. iPXE (tested at `35bd9a8fd3`).
- **Two blobs from your own board:** the flash descriptor and the TXE region from a
  **Facebook coreboot** image. Every carrier's U30 chip holds one, and so do modules that
  shipped with Facebook firmware. Read it (see Flashing), then:

  ```sh
  util/ifdtool/ifdtool -x backup.bin        # in the coreboot tree, after building ifdtool
  mkdir -p 3rdparty/blobs/mainboard/facebook/fbg1701
  cp flashregion_0_flashdescriptor.bin 3rdparty/blobs/mainboard/facebook/fbg1701/descriptor.bin
  cp flashregion_2_intel_me.bin        3rdparty/blobs/mainboard/facebook/fbg1701/me.bin
  ```

  Don't take them from an AMI image — its TXE region is a different size (see
  [hardware](hardware.md#firmware-layouts)).

## Build

```sh
coreboot/build.sh ~/coreboot ~/ipxe            # -> coreboot/out/doglogic-gizmo.rom
coreboot/build.sh ~/coreboot ~/ipxe netfirst   # -> coreboot/out/doglogic-gizmo-netfirst.rom
```

The script applies `coreboot/gizmo.diff`, builds iPXE with `coreboot/ipxe/general.h`, writes
`.config` from `coreboot/gizmo.config` and sets the 4-second boot-menu window. If your host
compiler is too new for coreboot's host tools, pass e.g. `MAKEARGS="HOSTCC=gcc-14 HOSTCXX=g++-14"`.

## Flashing

### First install (clip programmer)

The module's chip can only be reached with the **module out of the carrier**, and it runs at
**1.8 V**: a CH341A with a 1.8 V adapter and a SOIC-8 clip (red wire to pin 1 at the dimple).
Unit unpowered.

```sh
coreboot/flash_module.sh coreboot/out/doglogic-gizmo.rom 0090FB123456   # tag = module MAC sticker
```

It checks the chip name, reads it twice (the reads must match), keeps the backup in
`~/gizmo-backups/` (or `$GIZMO_BACKUPS`), writes the full chip and verifies with a fresh read.
**Keep the backups.**

The carrier's U30 is 3.3 V: **remove the 1.8 V adapter**, clip U30, then

```sh
coreboot/flash_carrier_u30.sh coreboot/out/doglogic-gizmo.rom D8C497123456
```

Flashing U30 is optional; it keeps a known image on the second boot chip.

**Both chips at once (macOS):** with two CH341As and two clips, one **with** the 1.8 V adapter on
the module chip and one **without** it on U30:

```sh
coreboot/flash_both.sh 0090FB123456 D8C497123456 coreboot/out/doglogic-gizmo.rom           # backups only
coreboot/flash_both.sh --write 0090FB123456 D8C497123456 coreboot/out/doglogic-gizmo.rom   # backups, then flash
```

It works out which programmer has which chip, and writes only if two backup reads of each match.
Check which clip is which first: probing the module chip without the adapter puts 3.3 V on it.
Needs the Xcode command line tools, and `flashrom` and `libusb` from Homebrew.

**The first boot after a full flash shows about a minute of black screen** while memory training
reruns. Judge the result on the second boot.

### Updates (from Linux, no clip)

coreboot leaves the flash writable, so a running Gizmo can update its own module chip. Write
only the `COREBOOT` region to keep the memory-training cache:

```sh
apk add flashrom
flashrom -p internal --fmap-file new.rom -i COREBOOT -w new.rom
```

Ignore the `Error accessing …` / `/dev/mem mmap failed` probe messages. A broken image flashed
this way can only be fixed with the clip, so test a new build on one unit first.

## Boot order notes

SeaBIOS treats the **device** path as the glob and the bootorder line as the string, so every
line must be a full device path: `/pci@i0cf8/usb@14` matches nothing, while
`/pci@i0cf8/usb@14/storage@1/*@0/*@0,0` matches a stick in port 1. That's why
`coreboot/bootorder.txt` lists every XHCI port.

## Network boot

The netboot rescue system is described in [gizmo-os.md](gizmo-os.md#netboot-rescue-system).
Pick `iPXE` in the ESC menu (or use a `netfirst` image). Never press Ctrl-B while SeaBIOS is
still starting — only at iPXE's own prompt once it is booting.
