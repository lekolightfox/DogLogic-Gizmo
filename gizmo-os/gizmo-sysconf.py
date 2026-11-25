#!/usr/bin/env python3
"""gizmo-sysconf: system settings for the kiosk menu (and anything else running as root):
hostname, network ports, date/time, time zone and time servers.

Every value is checked before it is written, and files are rewritten in place, keeping
everything that isn't ours (other ports, comments, Custom App's settings for other ports).

  gizmo-sysconf show                      everything as JSON
  gizmo-sysconf hostname <name>
  gizmo-sysconf net <iface> dhcp|off
  gizmo-sysconf net <iface> static <a.b.c.d/nn> [gateway|-] [dns...]
  gizmo-sysconf date "YYYY-MM-DD HH:MM[:SS]"
  gizmo-sysconf timezone <Region/City>
  gizmo-sysconf ntp [server...]           none = no time servers
"""
import glob
import json
import os
import re
import subprocess
import sys

INTERFACES = "/etc/network/interfaces"
RESOLV = "/etc/resolv.conf"
CHRONY = "/etc/chrony/chrony.conf"
ZONEINFO = "/usr/share/zoneinfo"
HOSTNAME_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
IFACE_RE = re.compile(r"[A-Za-z0-9]{1,15}$")
STANZA_START = ("iface", "auto", "mapping", "source", "source-directory")


class ConfError(ValueError):
    pass


def _run(*cmd, check=False):
    try:
        r = subprocess.run(list(cmd), capture_output=True, text=True)
    except OSError as e:  # tool not installed
        if check:
            raise ConfError("%s: %s" % (cmd[0], e))
        return subprocess.CompletedProcess(cmd, 127, "", str(e))
    if check and r.returncode:
        raise ConfError("%s failed: %s" % (cmd[0], (r.stderr or r.stdout).strip()[-200:]))
    return r


def _write(path, text, mode=0o644):
    tmp = path + ".gizmo-new"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.rename(tmp, path)


def ipv4_ok(s):
    parts = s.split(".")
    return len(parts) == 4 and all(p.isdigit() and len(p) <= 3 and int(p) <= 255 for p in parts)


def netmask(prefix):
    bits = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF if prefix else 0
    return ".".join(str((bits >> s) & 255) for s in (24, 16, 8, 0))


def prefix_of(mask):
    try:
        return sum(bin(int(o)).count("1") for o in mask.split("."))
    except ValueError:
        return None


# --- hostname --------------------------------------------------------------------------

def get_hostname():
    return os.uname().nodename


def set_hostname(name):
    if not HOSTNAME_RE.match(name or ""):
        raise ConfError("hostname: letters, digits and - only (max 63)")
    old = get_hostname()
    _write("/etc/hostname", name + "\n")
    _run("hostname", name, check=True)
    lines = open("/etc/hosts").read().splitlines() if os.path.exists("/etc/hosts") else []
    done = False
    for i, line in enumerate(lines):
        f = line.split()
        if f and not f[0].startswith("#") and old in f[1:] and old != "localhost":
            lines[i] = " ".join(name if w == old else w for w in f)
            done = True
    if not done:
        lines = [l for l in lines if not l.startswith("127.0.1.1")] + ["127.0.1.1\t%s" % name]
    _write("/etc/hosts", "\n".join(lines) + "\n")


# --- network -----------------------------------------------------------------------------

def ifaces():
    return sorted(os.path.basename(p) for p in glob.glob("/sys/class/net/*")
                  if os.path.basename(p) != "lo" and os.path.exists(p + "/device"))


def _parse_interfaces():
    """{iface: {"auto": bool, "method": "dhcp|static|manual", "address", "netmask", "gateway"}}"""
    out, cur = {}, None
    try:
        lines = open(INTERFACES).read().splitlines()
    except OSError:
        return out
    for line in lines:
        f = line.split()
        if not f or f[0].startswith("#"):
            continue
        if f[0] == "auto" or f[0].startswith("allow-"):
            for n in f[1:]:
                out.setdefault(n, {})["auto"] = True
            cur = None
        elif f[0] == "iface" and len(f) >= 4 and f[2] == "inet":
            cur = out.setdefault(f[1], {})
            cur["method"] = f[3]
        elif f[0] in STANZA_START:
            cur = None
        elif cur is not None and len(f) >= 2 and f[0] in ("address", "netmask", "gateway"):
            cur[f[0]] = f[1]
    return out


def _live(iface):
    addrs = []
    r = _run("ip", "-o", "addr", "show", "dev", iface)
    for line in r.stdout.splitlines():
        p = line.split()
        if len(p) > 3:
            addrs.append(p[3])
    gw = None
    for line in _run("ip", "route").stdout.splitlines():
        p = line.split()
        if p[:1] == ["default"] and "dev" in p and p[p.index("dev") + 1] == iface and "via" in p:
            gw = p[p.index("via") + 1]

    def rd(f):
        try:
            return open("/sys/class/net/%s/%s" % (iface, f)).read().strip()
        except OSError:
            return ""
    return {"addrs": addrs, "gateway": gw, "mac": rd("address"), "link": rd("operstate"),
            "carrier": rd("carrier") == "1"}


def dns_servers():
    try:
        return [l.split()[1] for l in open(RESOLV) if l.startswith("nameserver") and len(l.split()) > 1]
    except OSError:
        return []


def net_state():
    conf = _parse_interfaces()
    out = []
    for n in ifaces():
        c = conf.get(n, {})
        method = c.get("method")  # no stanza, or "manual": the port is off
        mode = method if method in ("dhcp", "static") else "off"
        st = {"name": n, "mode": mode, "address": None, "gateway": c.get("gateway")}
        if c.get("address"):
            a = c["address"]
            if "/" not in a and c.get("netmask"):
                a = "%s/%s" % (a, prefix_of(c["netmask"]))
            st["address"] = a
        st.update(_live(n))
        out.append(st)
    return {"ifaces": out, "dns": dns_servers()}


def _rewrite_interfaces(iface, stanza):
    lines = open(INTERFACES).read().splitlines() if os.path.exists(INTERFACES) else ["auto lo", "iface lo inet loopback"]
    out, skip = [], False
    for line in lines:
        f = line.split()
        if re.match(r"#\s*%s: set by " % re.escape(iface), line):
            continue
        if f and (f[0] == "auto" or f[0].startswith("allow-")):
            rest = [n for n in f[1:] if n != iface]
            skip = False
            if rest:
                out.append(" ".join([f[0]] + rest))
            continue
        if f and f[0] == "iface":
            skip = len(f) >= 3 and f[1] == iface and f[2] == "inet"
            if skip:
                continue
        elif f and f[0] in STANZA_START:
            skip = False
        if skip and (not f or not f[0].startswith("#")):
            continue  # option lines of the stanza being replaced (and blank lines inside it)
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    text = "\n".join(out) + "\n\n# %s: set by the kiosk menu\n%s\n" % (iface, stanza)
    _write(INTERFACES, text)


def set_net(iface, mode, address=None, gateway=None, dns=None, apply=True):
    if not IFACE_RE.match(iface or "") or iface not in ifaces():
        raise ConfError("no such network port: %s" % iface)
    dns = [d for d in (dns or []) if d]
    if mode == "dhcp":
        stanza = "auto %s\niface %s inet dhcp" % (iface, iface)
    elif mode == "off":
        stanza = "iface %s inet manual" % iface
    elif mode == "static":
        a, _, p = (address or "").partition("/")
        if not ipv4_ok(a) or not p.isdigit() or not 1 <= int(p) <= 32:
            raise ConfError("address must look like 192.168.0.50/24")
        if gateway and gateway != "-" and not ipv4_ok(gateway):
            raise ConfError("gateway must be an IPv4 address")
        for d in dns:
            if not ipv4_ok(d):
                raise ConfError("DNS server must be an IPv4 address: %s" % d)
        if len(dns) > 3:
            raise ConfError("at most 3 DNS servers")
        stanza = "auto %s\niface %s inet static\n\taddress %s\n\tnetmask %s" % (iface, iface, a, netmask(int(p)))
        if gateway and gateway != "-":
            stanza += "\n\tgateway %s" % gateway
    else:
        raise ConfError("mode must be dhcp, static or off")
    _rewrite_interfaces(iface, stanza)
    if mode == "static" and dns:
        _write(RESOLV, "".join("nameserver %s\n" % d for d in dns))
    if apply:
        apply_net(iface, mode)


def apply_net(iface, mode):
    _run("ifdown", "-f", iface)
    if mode == "off":
        _run("ip", "link", "set", iface, "down")
    else:
        _run("ifup", iface)


# --- time ------------------------------------------------------------------------------

def timezone():
    try:
        t = open("/etc/timezone").read().strip()
        if t:
            return t
    except OSError:
        pass
    link = os.path.realpath("/etc/localtime")
    m = re.search(r"zoneinfo/(.+)$", link)
    return m.group(1) if m else "UTC"


def zones():
    out = []
    for root, dirs, files in os.walk(ZONEINFO):
        rel = os.path.relpath(root, ZONEINFO)
        if rel.split("/")[0] in ("posix", "right", "SystemV", "Etc") and rel != "Etc":
            dirs[:] = []
            continue
        for f in files:
            z = f if rel == "." else rel + "/" + f
            if "/" in z and re.fullmatch(r"[A-Z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)+", z):
                out.append(z)
    return sorted(out) or ["UTC"]


def set_timezone(zone):
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", zone or "") or \
            not os.path.isfile(os.path.join(ZONEINFO, zone)):
        raise ConfError("unknown time zone: %s" % zone)
    tmp = "/etc/localtime.gizmo-new"
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(os.path.join(ZONEINFO, zone), tmp)
    os.rename(tmp, "/etc/localtime")
    _write("/etc/timezone", zone + "\n")


def _save_swclock():
    for b in ("/lib/rc/sbin/swclock", "/lib/rc/bin/swclock", "/sbin/swclock"):
        if os.access(b, os.X_OK):
            _run(b, "--save")
            return


def set_date(value):
    v = (value or "").strip().replace("T", " ")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", v):
        v += ":00"
    if not re.fullmatch(r"20\d{2}-[01]\d-[0-3]\d [0-2]\d:[0-5]\d:[0-5]\d", v):
        raise ConfError("date must look like 2026-10-23 14:30")
    _run("date", "-s", v, check=True)
    _run("hwclock", "-w")
    _save_swclock()


def ntp_servers():
    try:
        return [l.split()[1] for l in open(CHRONY)
                if l.split()[:1] in (["server"], ["pool"]) and len(l.split()) > 1]
    except OSError:
        return []


def set_ntp(servers):
    servers = [s for s in servers if s]
    for s in servers:
        if not (ipv4_ok(s) or HOST_RE.match(s)) or re.fullmatch(r"[\d.]+", s) and not ipv4_ok(s):
            raise ConfError("not a host name or IPv4 address: %s" % s)
    if len(servers) > 4:
        raise ConfError("at most 4 time servers")
    lines = open(CHRONY).read().splitlines() if os.path.exists(CHRONY) else []
    keep = [l for l in lines if l.split()[:1] not in (["server"], ["pool"], ["peer"], ["makestep"], ["initstepslew"])
            and not l.startswith("# gizmo:")]
    while keep and not keep[-1].strip():
        keep.pop()
    block = ["", "# gizmo: time servers (kiosk menu); step the clock whenever it is off - the RTC battery may be flat"]
    block += ["server %s iburst" % s for s in servers] + ["makestep 1 -1"]
    _write(CHRONY, "\n".join(keep + block) + "\n")
    _run("rc-service", "chronyd", "restart")


def time_state():
    tr = {}
    r = _run("chronyc", "-n", "tracking")
    for line in r.stdout.splitlines():
        k, _, v = line.partition(":")
        tr[k.strip()] = v.strip()
    ref = tr.get("Reference ID", "")
    synced = r.returncode == 0 and tr.get("Leap status") == "Normal" and not ref.startswith("00000000") \
        and "127.127" not in ref
    return {"now": _run("date", "+%Y-%m-%dT%H:%M:%S").stdout.strip(), "timezone": timezone(),
            "ntp": ntp_servers(), "synced": synced, "reference": ref, "offset": tr.get("System time", "")}


def show():
    return {"hostname": get_hostname(), "net": net_state(), "time": time_state()}


def main(argv):
    a = argv[1:]
    try:
        if not a or a[0] in ("-h", "--help"):
            print(__doc__)
        elif a[0] == "show":
            print(json.dumps(show(), indent=1))
        elif a[0] == "hostname":
            set_hostname(a[1])
        elif a[0] == "net":
            mode = a[2]
            if mode == "static":
                set_net(a[1], "static", a[3], a[4] if len(a) > 4 else None, a[5:])
            else:
                set_net(a[1], mode)
        elif a[0] == "date":
            set_date(" ".join(a[1:]))
        elif a[0] == "timezone":
            set_timezone(a[1])
        elif a[0] == "ntp":
            set_ntp(a[1:])
        else:
            raise ConfError("unknown command %s" % a[0])
    except (ConfError, IndexError, OSError) as e:
        print("gizmo-sysconf: %s" % (e if not isinstance(e, IndexError) else "missing argument"), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
