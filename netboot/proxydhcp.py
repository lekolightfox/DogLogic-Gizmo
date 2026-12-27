#!/usr/bin/env python3
"""Minimal ProxyDHCP for netbooting Gizmos with iPXE.

Leaves address assignment to the router. Answers only PXE requests from Gizmo
MAC prefixes with a boot filename pointing at this computer's HTTP server (gizmo-netserve.py).
Run as root:  sudo python3 -I proxydhcp.py <this-computer's-ip> [mac ...]
With MACs given, only those units are answered (others on the network keep booting normally).
"""
import re
import select
import socket
import struct
import subprocess
import sys
import time

if len(sys.argv) < 2:
    sys.exit("usage: proxydhcp.py <this-computer's-ip> [gizmo-mac ...]")
SERVER_IP = sys.argv[1]
BOOT_URL = f"http://{SERVER_IP}:8000/boot.ipxe"
GIZMO_PREFIXES = ("d8:c4:97", "b4:a9:fc", "a8:1e:84", "00:90:fb")
ONLY_MACS = {m.lower() for m in sys.argv[2:]}
MAGIC = b"\x63\x82\x53\x63"


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def parse_options(data):
    opts = {}
    i = 240
    while i < len(data):
        code = data[i]
        if code == 255:
            break
        if code == 0:
            i += 1
            continue
        length = data[i + 1]
        opts[code] = data[i + 2:i + 2 + length]
        i += 2 + length
    return opts


def build_reply(req, msg_type):
    xid, secs, flags = req[4:8], req[8:10], req[10:12]
    giaddr, chaddr = req[24:28], req[28:44]
    header = struct.pack("!BBBB", 2, 1, 6, 0) + xid + secs + flags
    header += b"\x00" * 4  # ciaddr
    header += b"\x00" * 4  # yiaddr: proxy never assigns an address
    header += socket.inet_aton(SERVER_IP)  # siaddr
    header += giaddr + chaddr
    header += b"\x00" * 64  # sname
    header += BOOT_URL.encode().ljust(128, b"\x00")  # file
    opts = bytes([53, 1, msg_type])
    opts += bytes([54, 4]) + socket.inet_aton(SERVER_IP)
    opts += bytes([60, 9]) + b"PXEClient"
    # PXE vendor options: discovery control = 8 (boot straight from the filename)
    opts += bytes([43, 3, 6, 1, 8])
    url = BOOT_URL.encode()
    opts += bytes([67, len(url)]) + url
    opts += b"\xff"
    return header + MAGIC + opts


def lan_interfaces():
    """(name, address) of the interfaces with an IPv4 broadcast address (macOS)."""
    out = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True).stdout
    found = []
    for block in re.split(r"\n(?=\S)", out):
        m = re.search(r"\binet (\S+) .* broadcast ", block)
        if m:
            found.append((block.split(":")[0], m.group(1)))
    return found


def broadcast(sock, data, port):
    """Broadcast on every network this computer is on, return where it went.

    macOS sends 255.255.255.255 out of the default route's interface only, so a unit on the
    computer's other network would never see the offer (iPXE: "Nothing to boot"). One socket per
    interface: a shared one keeps the first interface's route and source address.
    """
    if sys.platform != "darwin":
        sock.sendto(data, ("255.255.255.255", port))
        return ["default"]
    sent = []
    for name, addr in lan_interfaces():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.setsockopt(socket.IPPROTO_IP, 25, socket.if_nametoindex(name))  # IP_BOUND_IF
                s.bind((addr, sock.getsockname()[1]))
                s.sendto(data, ("255.255.255.255", port))
            sent.append(name)
        except OSError as e:
            log(f"could not send on {name}: {e}")
    return sent


def main():
    s67 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s67.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s67.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s67.bind(("0.0.0.0", 67))
    s4011 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s4011.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s4011.bind(("0.0.0.0", 4011))
    log(f"ProxyDHCP listening on 67 and 4011, boot URL {BOOT_URL}, answering "
        + (", ".join(sorted(ONLY_MACS)) if ONLY_MACS else "all Gizmo MAC prefixes"))

    while True:
        ready, _, _ = select.select([s67, s4011], [], [])
        for sock in ready:
            data, addr = sock.recvfrom(2048)
            if len(data) < 244 or data[0] != 1 or data[236:240] != MAGIC:
                continue
            mac = ":".join(f"{b:02x}" for b in data[28:34])
            opts = parse_options(data)
            vendor = opts.get(60, b"")
            msg = opts.get(53, b"\x00")[0]
            if not vendor.startswith(b"PXEClient") or not mac.startswith(GIZMO_PREFIXES):
                continue
            if ONLY_MACS and mac not in ONLY_MACS:
                continue
            if sock is s67 and msg == 1:  # DISCOVER -> OFFER
                sent = broadcast(s67, build_reply(data, 2), 68)
                log(f"OFFER  -> {mac} on {', '.join(sent)} ({vendor.decode(errors='replace')})")
            elif sock is s4011 and msg == 3:  # ProxyDHCP REQUEST -> ACK
                s4011.sendto(build_reply(data, 5), addr)
                log(f"ACK    -> {mac} via port 4011")
            # REQUESTs on port 67 belong to the router; ignore them.


if __name__ == "__main__":
    main()
