#!/usr/bin/env python3
"""Read-only scan of block devices for the boot-sector virus found 2026-10-18."""
import sys
PATTERNS = {
    "mbr-stub": bytes.fromhex("bb78068d878afbba80fe"),     # stub: mov bx,678; lea ax,[bx-476]; sti; mov dx,fe80
    "stage2-head": bytes.fromhex("160e8d774e8db8c26e1f57e8"),  # first bytes of the encrypted stage 2
    "stage2-decrypt": bytes.fromhex("b91000bd056efcadd3c533c5ab"),  # its decrypt loop (key 0x6e05)
}
CHUNK = 64 << 20
for dev in sys.argv[1:]:
    hits, off, tail = [], 0, b""
    with open(dev, "rb", buffering=0) as f:
        while True:
            buf = f.read(CHUNK)
            if not buf:
                break
            data = tail + buf
            base = off - len(tail)
            for name, pat in PATTERNS.items():
                i = data.find(pat)
                while i != -1:
                    hits.append((name, (base + i) // 512, (base + i) % 512))
                    i = data.find(pat, i + 1)
            tail = data[-32:]
            off += len(buf)
    hits = sorted(set(hits), key=lambda h: (h[1], h[2]))
    print(f"{dev}: {off // (1 << 20)} MiB scanned, {len(hits)} hit(s)")
    for name, sector, byte in hits:
        print(f"  {name} at sector {sector} +{byte}")
