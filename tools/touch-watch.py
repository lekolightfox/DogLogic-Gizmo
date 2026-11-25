#!/usr/bin/env python3
# Read-only touch test for the FBG-1701. Polls the FocalTech controller at
# SMBus 0x38 and reports which SoC GPIO pins / CPLD registers change while
# the screen is touched, to find the touch interrupt line.
import glob, os, re, subprocess, time

DURATION = 25

def i2c_block(addr, reg, n):
    out = []
    for r in range(reg, reg + n):
        v = subprocess.run(["i2cget", "-y", "0", hex(addr), hex(r)],
                           capture_output=True, text=True).stdout.strip()
        out.append(int(v, 16) if v.startswith("0x") else -1)
    return out

def pins():
    state = {}
    for f in glob.glob("/sys/kernel/debug/pinctrl/INT33FF:0*/pins"):
        chip = f.split("/")[-2]
        for line in open(f):
            m = re.match(r"pin (\d+) \((\S*)\)\s+(.*)", line.strip())
            if m:
                state[(chip, int(m.group(1)), m.group(2))] = m.group(3)
    return state

fd = os.open("/dev/port", os.O_RDONLY)
def cpld():
    vals = []
    for p in range(0x280, 0x2C0):
        os.lseek(fd, p, 0)
        vals.append(os.read(fd, 1)[0])
    return vals

base_pins, base_cpld = pins(), cpld()
print("Baseline captured (%d pins). TOUCH THE SCREEN NOW - tap and drag for %ds"
      % (len(base_pins), DURATION))
changed_pins, changed_cpld, touches = {}, {}, 0
end = time.time() + DURATION
while time.time() < end:
    td = i2c_block(0x38, 0x02, 5)  # TD_STATUS, P1 XH, XL, YH, YL
    if td[0] not in (0, 0xFF, -1) and (td[0] & 0x0F):
        touches += 1
        x = ((td[1] & 0x0F) << 8) | td[2]
        y = ((td[3] & 0x0F) << 8) | td[4]
        print("touch: points=%d x=%d y=%d" % (td[0] & 0x0F, x, y))
    for k, v in pins().items():
        if base_pins.get(k) != v:
            changed_pins.setdefault(k, set()).add(v)
    for i, v in enumerate(cpld()):
        if v != base_cpld[i]:
            changed_cpld.setdefault(0x280 + i, set()).add(v)
    time.sleep(0.05)

print("\n=== touch reports seen: %d" % touches)
print("=== GPIO pins that changed:")
for (chip, n, name), vals in sorted(changed_pins.items()):
    print("  %s pin %d (%s): base=[%s]" % (chip, n, name, base_pins[(chip, n, name)]))
    for v in vals:
        print("      now=[%s]" % v)
print("=== CPLD registers that changed:")
for port, vals in sorted(changed_cpld.items()):
    print("  %#x: base=%02x seen=%s" % (port, base_cpld[port - 0x280],
                                       " ".join("%02x" % v for v in sorted(vals))))
