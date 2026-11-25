#!/usr/bin/env python3
"""HTTP server for netbooting and provisioning Gizmos on a network without internet.

- Serves the netboot files (kernel, initramfs, modloop, key, scripts) from --root.
- Relays /alpine/... to Alpine's mirror over this computer's internet connection and
  caches every file under --cache, so each package is downloaded once. Package
  indexes (APKINDEX) are refreshed after an hour; the cached copy is served when
  the mirror can't be reached.

Gizmos reach the relay either through alpine_repo=http://<mac>/alpine/v3.24/main
(netboot command line) or with "<mac> dl-cdn.alpinelinux.org" in /etc/hosts, which
leaves provision.sh's mirror URLs untouched.

Usage: gizmo-netserve.py [--root DIR] [--cache DIR] [--ports 80,8000] [--log FILE]
"""
import argparse
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from functools import partial

UPSTREAM = "http://dl-cdn.alpinelinux.org"
INDEX_MAX_AGE = 3600
CHUNK = 1 << 20
log_lock = threading.Lock()
log_file = None


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    with log_lock:
        print(line, file=log_file or sys.stderr, flush=True)


class Handler(SimpleHTTPRequestHandler):
    cache_dir = None

    def log_message(self, fmt, *args):
        log(f"{self.client_address[0]} {fmt % args}")

    def do_GET(self):
        if self.path.split("?")[0].startswith("/alpine/"):
            self.relay(head=False)
        else:
            super().do_GET()

    def do_HEAD(self):
        if self.path.split("?")[0].startswith("/alpine/"):
            self.relay(head=True)
        else:
            super().do_HEAD()

    def cached_path(self, path):
        rel = os.path.normpath(path.lstrip("/"))
        if rel.startswith("..") or os.path.isabs(rel):
            return None
        return os.path.join(self.cache_dir, rel)

    def relay(self, head):
        path = self.path.split("?")[0]
        local = self.cached_path(path)
        if local is None:
            self.send_error(400)
            return
        fresh = os.path.isfile(local) and (
            "APKINDEX" not in path or time.time() - os.path.getmtime(local) < INDEX_MAX_AGE)
        if fresh:
            self.send_cached(local, head, "cache")
            return
        try:
            upstream = urllib.request.urlopen(UPSTREAM + path, timeout=30)
        except urllib.error.HTTPError as e:
            if os.path.isfile(local):
                self.send_cached(local, head, f"stale (mirror {e.code})")
            else:
                self.send_error(e.code)
            return
        except (urllib.error.URLError, OSError) as e:
            if os.path.isfile(local):
                self.send_cached(local, head, f"stale (mirror unreachable: {e})")
            else:
                self.send_error(502, f"mirror unreachable: {e}")
            return
        with upstream:
            self.send_response(200)
            length = upstream.headers.get("Content-Length")
            if length:
                self.send_header("Content-Length", length)
            self.send_header("Content-Type", upstream.headers.get("Content-Type", "application/octet-stream"))
            self.end_headers()
            if head:
                return
            os.makedirs(os.path.dirname(local), exist_ok=True)
            tmp = f"{local}.part.{threading.get_ident()}"
            done = False
            try:
                with open(tmp, "wb") as out:
                    while chunk := upstream.read(CHUNK):
                        out.write(chunk)
                        self.wfile.write(chunk)
                done = length is None or os.path.getsize(tmp) == int(length)
            finally:
                if done:
                    os.replace(tmp, local)
                elif os.path.exists(tmp):
                    os.remove(tmp)
            log(f"{self.client_address[0]} relayed {path} ({'cached' if done else 'incomplete, not cached'})")

    def send_cached(self, local, head, how):
        self.send_response(200)
        self.send_header("Content-Length", str(os.path.getsize(local)))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        if not head:
            with open(local, "rb") as f:
                shutil.copyfileobj(f, self.wfile, CHUNK)
        log(f"{self.client_address[0]} served {self.path} from {how}")


def main():
    global log_file
    here = os.getcwd()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=os.path.join(here, "serve"))
    ap.add_argument("--cache", default=os.path.join(here, "mirror"))
    ap.add_argument("--ports", default="80,8000")
    ap.add_argument("--log")
    args = ap.parse_args()
    if args.log:
        log_file = open(args.log, "a", buffering=1)
    os.makedirs(args.cache, exist_ok=True)
    Handler.cache_dir = args.cache
    handler = partial(Handler, directory=args.root)
    servers = []
    for port in (int(p) for p in args.ports.split(",")):
        srv = ThreadingHTTPServer(("", port), handler)
        srv.daemon_threads = True
        servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"serving {args.root} and relaying /alpine/ to {UPSTREAM} (cache {args.cache}) on ports {args.ports}")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
