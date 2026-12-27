#!/usr/bin/env python3
"""gizmo-app: install, update, run and offload kiosk apps packaged as .gizapp files.

A .gizapp is a tar.gz with a gizapp.conf manifest at its root (KEY=value lines, never run
as shell):

  name=customapp                 a-z 0-9 - (1-32 chars)
  version=1.4.0                letters, digits . _ + - (1-32 chars)
  title=Custom App                shown in the menu (optional)
  type=wayland|web|apk|url
  exec=bin/customapp --kiosk     wayland/apk: the command (relative paths are inside the app)
  env=QT_QPA_PLATFORM=wayland  wayland/apk: extra environment, space-separated KEY=value
  index=index.html             web: page to open (default index.html)
  url=https://example.com/     url: the page to show
  apk=customapp                  apk: package name(s) to remove on uninstall (space-separated)

wayland: a folder of files run as the kiosk user. web: local files served on 127.0.0.1 and
shown in chromium. apk: every *.apk in the package is installed with `apk add --no-network`,
so each must be signed by a key in /etc/apk/keys (Alpine's, or your own). url: no files.

Layout: /opt/gizmo-apps/<name>/<version>/ (root-owned, read-only to the app) with a
`current` link and the previous version kept for rollback. The app's own data lives in
/var/lib/kiosk/apps/<name> ($GIZMO_APP_DATA). The kiosk runs it when
KIOSK_APP="app:<name>" in /etc/gizmo-kiosk.conf.

  gizmo-app list [--json]
  gizmo-app install <file.gizapp|dir> [--use]   install or update
  gizmo-app use <name>                          make it the kiosk app (restarts the app)
  gizmo-app rollback <name>                     back to the previous version
  gizmo-app remove <name> [--data]              uninstall (and delete its data)
  gizmo-app export <name> <dir> [--data]        write <name>-<version>.gizapp (+ data) to <dir>
  gizmo-app bookmark <name> <url> [title]       add a URL app without a file
  gizmo-app pack <dir> [-o file]                build a .gizapp from a folder (works anywhere)
  gizmo-app run <name>                          start it (used by gizmo-kiosk-session)
"""
import glob
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

APPS = "/opt/gizmo-apps"
DATA = "/var/lib/kiosk/apps"
KIOSK_CONF = "/etc/gizmo-kiosk.conf"
MANIFEST = "gizapp.conf"
TYPES = ("wayland", "web", "apk", "url")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}$")
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")
MAX_PACKAGE = 1 << 30      # 1 GiB
KEEP = 2                   # versions kept: current + previous
WEB_PORT = 8090
CHROMIUM = ["chromium", "--ozone-platform=wayland", "--no-first-run",
            "--noerrdialogs", "--disable-infobars", "--disable-session-crashed-bubble",
            "--disable-features=Translate", "--check-for-update-interval=31536000"]


class AppError(Exception):
    pass


# --- manifest ------------------------------------------------------------------------

def parse_manifest(text):
    m = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, val = line.partition("=")
        if not sep or not re.fullmatch(r"[a-z_]+", key.strip()):
            raise AppError("bad manifest line: %s" % line[:60])
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        m[key.strip()] = val
    if not NAME_RE.match(m.get("name", "")):
        raise AppError("manifest: name must be a-z 0-9 - (1-32 chars)")
    if not VERSION_RE.match(m.get("version", "")):
        raise AppError("manifest: bad version")
    if m.get("type") not in TYPES:
        raise AppError("manifest: type must be one of %s" % ", ".join(TYPES))
    t = m["type"]
    if t in ("wayland", "apk") and not m.get("exec"):
        raise AppError("manifest: %s apps need exec=" % t)
    if t == "url" and not re.match(r"https?://\S+$", m.get("url", "")):
        raise AppError("manifest: url apps need url=http(s)://...")
    if t == "web" and ("/.." in "/" + m.get("index", "index.html") or m.get("index", "").startswith("/")):
        raise AppError("manifest: bad index")
    for kv in m.get("env", "").split():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", kv):
            raise AppError("manifest: bad env entry %s" % kv)
    m.setdefault("title", m["name"])
    return m


def read_manifest(appdir):
    with open(os.path.join(appdir, MANIFEST)) as f:
        return parse_manifest(f.read())


# --- installed apps ------------------------------------------------------------------

def versions(name):
    d = os.path.join(APPS, name)
    vs = [v for v in os.listdir(d) if v != "current" and not v.startswith(".")] if os.path.isdir(d) else []
    return sorted(vs, key=lambda v: os.stat(os.path.join(d, v)).st_mtime)


def current_dir(name):
    p = os.path.join(APPS, name, "current")
    if not os.path.islink(p):
        raise AppError("%s is not installed" % name)
    return os.path.realpath(p)


def kiosk_conf():
    out = {}
    try:
        for line in open(KIOSK_CONF):
            m = re.match(r"\s*([A-Z_]+)=(.*)", line)
            if m:
                v = m.group(2).strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                out[m.group(1)] = v
    except OSError:
        pass
    return out


def active_name():
    a = kiosk_conf().get("KIOSK_APP", "")
    return a[4:] if a.startswith("app:") else None


def list_apps():
    out = []
    active = active_name()
    for d in sorted(glob.glob(APPS + "/*/current")):
        name = d.split("/")[-2]
        try:
            m = read_manifest(os.path.realpath(d))
        except (OSError, AppError):
            continue
        vs = versions(name)
        out.append({"name": name, "title": m["title"], "version": m["version"], "type": m["type"],
                    "active": name == active,
                    "previous": [v for v in vs if v != m["version"]][-1:] or None,
                    "data": os.path.isdir(os.path.join(DATA, name))})
    return out


# --- install / update ----------------------------------------------------------------

def _owned_by_root(path):
    for root, dirs, files in os.walk(path):
        for n in dirs + files + ["."]:
            p = os.path.normpath(os.path.join(root, n))
            if os.path.islink(p):
                os.lchown(p, 0, 0)
                continue
            os.chown(p, 0, 0)
            mode = os.stat(p).st_mode & 0o777
            os.chmod(p, (mode | 0o444 | (0o111 if os.path.isdir(p) or mode & 0o100 else 0)) & 0o755)


def _extract(archive, dest):
    if not hasattr(tarfile, "data_filter"):
        raise AppError("installing needs Python 3.12+ (safe tar extraction)")
    try:
        tf = tarfile.open(archive)
    except (tarfile.TarError, OSError):
        raise AppError("not a .gizapp (expected a tar.gz with gizapp.conf)")
    try:
        with tf:
            tf.extractall(dest, filter="data")  # no absolute paths, no escaping, no setuid/devices
    except (tarfile.TarError, OSError) as e:
        raise AppError("not a valid .gizapp: %s" % e)


def install(src, use=False, log=print):
    if not os.path.exists(src):
        raise AppError("no such file: %s" % src)
    if os.path.isfile(src) and os.path.getsize(src) > MAX_PACKAGE:
        raise AppError("package larger than 1 GiB")
    os.makedirs(APPS, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=".stage-", dir=APPS)
    try:
        if os.path.isdir(src):
            shutil.copytree(src, stage, symlinks=True, dirs_exist_ok=True)
        else:
            _extract(src, stage)
        m = read_manifest(stage)
        name, version = m["name"], m["version"]
        log("installing %s %s (%s)" % (name, version, m["type"]))
        _owned_by_root(stage)
        if m["type"] == "apk":
            apks = sorted(glob.glob(stage + "/**/*.apk", recursive=True))
            if not apks:
                raise AppError("apk app without any .apk files")
            # Signatures are checked against /etc/apk/keys; unsigned/untrusted packages fail.
            r = subprocess.run(["apk", "add", "--no-network"] + apks, capture_output=True, text=True)
            if r.returncode:
                raise AppError("apk add failed: %s" % (r.stderr.strip() or r.stdout.strip())[-400:])
            for a in apks:
                os.remove(a)  # installed into the system; no need to keep them
        appdir = os.path.join(APPS, name)
        os.makedirs(appdir, exist_ok=True)
        os.chmod(appdir, 0o755)
        final = os.path.join(appdir, version)
        if os.path.exists(final):
            shutil.rmtree(final)
        os.rename(stage, final)
        os.chmod(final, 0o755)
        stage = None
        os.utime(final)
        _set_current(name, version)
        for old in versions(name)[:-KEEP]:
            shutil.rmtree(os.path.join(appdir, old), ignore_errors=True)
        data = os.path.join(DATA, name)
        if not os.path.isdir(data):
            os.makedirs(data)
            shutil.chown(data, "kiosk", "kiosk")
            os.chmod(data, 0o750)
        if use:
            set_active(name)
        elif active_name() == name:
            restart_app()
        log("installed %s %s" % (name, version))
        return m
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


def _set_current(name, version):
    link = os.path.join(APPS, name, "current")
    tmp = link + ".new"
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(version, tmp)
    os.rename(tmp, link)


def bookmark(name, url, title=None):
    text = "name=%s\nversion=1\ntype=url\nurl=%s\n" % (name, url)
    if title:
        text += "title=%s\n" % title.replace("\n", " ")
    parse_manifest(text)  # validate
    d = tempfile.mkdtemp()
    try:
        with open(os.path.join(d, MANIFEST), "w") as f:
            f.write(text)
        return install(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def rollback(name):
    cur = os.path.basename(current_dir(name))
    prev = [v for v in versions(name) if v != cur]
    if not prev:
        raise AppError("%s has no previous version" % name)
    _set_current(name, prev[-1])
    os.utime(os.path.join(APPS, name, prev[-1]))  # newest again, so it survives pruning
    if active_name() == name:
        restart_app()
    return prev[-1]


def remove(name, data=False):
    d = current_dir(name)
    m = read_manifest(d)
    if active_name() == name:
        raise AppError("%s is the active kiosk app - choose another app first" % name)
    if m["type"] == "apk" and m.get("apk"):
        pkgs = m["apk"].split()
        if all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", p) for p in pkgs):
            subprocess.run(["apk", "del", "--no-network"] + pkgs, capture_output=True)
    shutil.rmtree(os.path.join(APPS, name))
    if data:
        shutil.rmtree(os.path.join(DATA, name), ignore_errors=True)


def export(name, dest, data=False):
    d = current_dir(name)
    m = read_manifest(d)
    out = os.path.join(dest, "%s-%s.gizapp" % (name, m["version"]))
    _pack_dir(d, out)
    files = [out]
    ddir = os.path.join(DATA, name)
    if data and os.path.isdir(ddir):
        dout = os.path.join(dest, "%s-data.tar.gz" % name)
        with tarfile.open(dout + ".part", "w:gz") as tf:
            tf.add(ddir, arcname=name + "-data")
        os.rename(dout + ".part", dout)
        files.append(dout)
    subprocess.run(["sync"])
    return files


def _pack_dir(d, out):
    read_manifest(d)
    with tarfile.open(out + ".part", "w:gz") as tf:
        for n in sorted(os.listdir(d)):
            tf.add(os.path.join(d, n), arcname=n,
                   filter=lambda ti: (setattr(ti, "uid", 0), setattr(ti, "gid", 0),
                                      setattr(ti, "uname", ""), setattr(ti, "gname", ""), ti)[-1])
    os.rename(out + ".part", out)


# --- kiosk integration ---------------------------------------------------------------

def set_active(name):
    current_dir(name)  # must be installed
    lines = open(KIOSK_CONF).read().splitlines() if os.path.exists(KIOSK_CONF) else []
    for i, line in enumerate(lines):
        if re.match(r"\s*KIOSK_APP=", line):
            lines[i] = 'KIOSK_APP="app:%s"' % name
            break
    else:
        lines.append('KIOSK_APP="app:%s"' % name)
    tmp = KIOSK_CONF + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.rename(tmp, KIOSK_CONF)
    restart_app()


def restart_app():
    """Stop the running app; gizmo-kiosk-session starts it again with the new settings."""
    for p in glob.glob("/proc/[0-9]*"):
        try:
            if "gizmo-kiosk-session" in open(p + "/cmdline").read():
                subprocess.run(["pkill", "-TERM", "-P", os.path.basename(p)])
        except OSError:
            pass


def run(name):
    """Start the app in the foreground (as the kiosk user, inside cage)."""
    d = current_dir(name)
    m = read_manifest(d)
    env = dict(os.environ, GIZMO_APP_DIR=d, GIZMO_APP_DATA=os.path.join(DATA, name))
    home = os.environ.get("HOME", "/var/lib/kiosk")
    t = m["type"]
    if t in ("wayland", "apk"):
        for kv in m.get("env", "").split():
            k, _, v = kv.partition("=")
            env[k] = v
        argv = shlex.split(m["exec"])
        if not argv[0].startswith("/"):
            argv[0] = os.path.join(d, argv[0])
        os.chdir(d)
        os.execvpe(argv[0], argv, env)
    if t == "url":
        url = m["url"]
    else:  # web: serve the files on 127.0.0.1 and show them
        url = "http://127.0.0.1:%d/%s" % (WEB_PORT, m.get("index", "index.html"))
        threading.Thread(target=_serve, args=(d,), daemon=True).start()
        time.sleep(0.3)
    prof = os.path.join(home, "chromium-app-" + name)
    for lock in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            os.remove(os.path.join(prof, lock))
        except OSError:
            pass
    # KIOSK_BROWSER_MODE=windowed (kiosk menu): a normal window with tabs and the address bar.
    if kiosk_conf().get("KIOSK_BROWSER_MODE") == "windowed":
        page = [url]
    else:
        page = ["--app=" + url, "--overscroll-history-navigation=0"]
        if not env.get("GIZMO_KEYBOARD"):
            page.insert(0, "--kiosk")
    # On-screen keyboard running (see gizmo-kiosk-session): sway sizes the window around it.
    if env.get("GIZMO_KEYBOARD"):
        page += ["--enable-wayland-ime", "--wayland-text-input-version=3"]
    sys.exit(subprocess.call(CHROMIUM + page + ["--user-data-dir=" + prof], env=env))


def _serve(d):
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    ThreadingHTTPServer(("127.0.0.1", WEB_PORT), partial(Quiet, directory=d)).serve_forever()


# --- USB sticks (used by the menu) ---------------------------------------------------

def usb_partitions():
    """USB block devices: [{dev, size, label, mounted}] (sdX / sdXN only; never the eMMC)."""
    out = []
    for blk in sorted(glob.glob("/sys/block/sd*")):
        parts = sorted(glob.glob(blk + "/sd*")) or [blk]
        for p in parts:
            dev = os.path.basename(p)
            try:
                size = int(open(p + "/size").read()) * 512
            except (OSError, ValueError):
                size = 0
            if size == 0:
                continue
            out.append({"dev": dev, "size": size, "mounted": mount_point(dev)})
    return out


def mount_point(dev):
    for line in open("/proc/mounts"):
        f = line.split()
        if f[0] == "/dev/" + dev:
            return {"path": f[1].replace("\\040", " "), "rw": "rw" in f[3].split(",")}
    return None


class Stick:
    """Use a stick: reuse an existing mount (e.g. Custom App's) or mount it just for this."""
    def __init__(self, dev, write=False):
        if not re.fullmatch(r"sd[a-z][0-9]{0,2}", dev) or not os.path.exists("/dev/" + dev):
            raise AppError("no such USB device: %s" % dev)
        self.dev, self.write, self.ours = dev, write, False

    def __enter__(self):
        mp = mount_point(self.dev)
        if mp:
            if self.write and not mp["rw"]:
                raise AppError("%s is mounted read-only" % self.dev)
            return mp["path"]
        self.path = "/run/gizmo-usb/" + self.dev
        os.makedirs(self.path, exist_ok=True)
        opts = "nosuid,nodev,noexec," + ("rw" if self.write else "ro")
        r = subprocess.run(["mount", "-o", opts, "/dev/" + self.dev, self.path], capture_output=True, text=True)
        if r.returncode:
            raise AppError("cannot mount %s: %s" % (self.dev, r.stderr.strip()))
        self.ours = True
        return self.path

    def __exit__(self, *a):
        if self.ours:
            subprocess.run(["sync"])
            subprocess.run(["umount", self.path])
            try:
                os.rmdir(self.path)
            except OSError:
                pass


def usb_packages(dev):
    with Stick(dev) as p:
        found = sorted(glob.glob(p + "/*.gizapp") + glob.glob(p + "/gizmo-apps/*.gizapp"))
        return [{"file": os.path.relpath(f, p), "size": os.path.getsize(f)} for f in found]


def install_from_usb(dev, rel, use=False):
    if "/.." in "/" + rel or rel.startswith("/") or not rel.endswith(".gizapp"):
        raise AppError("bad file name")
    with Stick(dev) as p:
        tmp = tempfile.NamedTemporaryFile(dir=APPS, prefix=".usb-", delete=False)
        try:
            with open(os.path.join(p, rel), "rb") as f:
                shutil.copyfileobj(f, tmp)
            tmp.close()
        except OSError:
            os.remove(tmp.name)
            raise
    try:
        return install(tmp.name, use=use)
    finally:
        os.remove(tmp.name)


def export_to_usb(name, dev, data=False):
    with Stick(dev, write=True) as p:
        return [os.path.basename(f) for f in export(name, p, data)]


# --- CLI -----------------------------------------------------------------------------

def main(argv):
    args = argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, rest = args[0], args[1:]
    flags = {a for a in rest if a.startswith("--")}
    pos = [a for a in rest if not a.startswith("--")]
    try:
        if cmd == "pack":
            if not pos:
                raise AppError("pack <dir> [-o file]")
            d = pos[0]
            m = read_manifest(d)
            out = rest[rest.index("-o") + 1] if "-o" in rest else "%s-%s.gizapp" % (m["name"], m["version"])
            _pack_dir(d, out)
            print(out)
            return 0
        if cmd == "run":
            run(pos[0])
            return 0
        if cmd == "list":
            apps = list_apps()
            if "--json" in flags:
                print(json.dumps(apps))
            else:
                for a in apps:
                    print("%s %-16s %-10s %-8s %s" % ("*" if a["active"] else " ", a["name"], a["version"],
                                                       a["type"], a["title"]))
            return 0
        if os.geteuid() != 0:
            raise AppError("%s needs root" % cmd)
        if cmd == "install":
            install(pos[0], use="--use" in flags)
        elif cmd == "use":
            set_active(pos[0])
        elif cmd == "rollback":
            print("now on %s" % rollback(pos[0]))
        elif cmd == "remove":
            remove(pos[0], data="--data" in flags)
        elif cmd == "export":
            for f in export(pos[0], pos[1], data="--data" in flags):
                print(f)
        elif cmd == "bookmark":
            bookmark(pos[0], pos[1], " ".join(pos[2:]) or None)
        else:
            raise AppError("unknown command %s (see gizmo-app --help)" % cmd)
    except (AppError, IndexError) as e:
        print("gizmo-app: %s" % (e if isinstance(e, AppError) else "missing argument"), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
