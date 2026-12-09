#!/usr/bin/env python3
"""
Groundwork - server.

Serves the app, and keeps a backup copy of your data so it survives your
phone clearing the app's storage.

    python server.py

Locally it runs on http://localhost:4100 and on your Wi-Fi so your phone
can reach it. On Railway it uses the PORT that Railway assigns.

Sync
----
Each device that turns sync on gets a sync code. The server stores the data
under a hash of that code, so it never keeps the code itself, and the files
are useless to anyone who doesn't have it. Every save also keeps the
previous few versions, so a bad write can be undone by hand.

Where the data goes: the folder Railway mounts a volume at (it sets
RAILWAY_VOLUME_MOUNT_PATH), or GROUNDWORK_DATA, or ./data locally. Without
a volume, Railway wipes the folder on every deploy - the app shows a
warning in that case.
"""

import hashlib
import json
import os
import re
import socket
import threading
import time
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL_PORT = 4100
# Railway assigns PORT, but a domain can also be pointed at 4100 by hand
# (that's how this was first deployed). Listen on both so either works.
PORT = int(os.environ.get("PORT", LOCAL_PORT))

ON_RAILWAY = any(os.environ.get(k) for k in
                 ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "RAILWAY_PROJECT_ID"))
VOLUME = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
DATA_DIR = os.environ.get("GROUNDWORK_DATA") or (
    os.path.join(VOLUME, "groundwork") if VOLUME else os.path.join(HERE, "data"))
# Persistent unless we're on Railway with no volume attached.
PERSISTENT = bool(VOLUME or os.environ.get("GROUNDWORK_DATA") or not ON_RAILWAY)

KEEP_VERSIONS = 5
MAX_BODY = 2 * 1024 * 1024                 # a decade of logging is ~1 MB
CODE_RE = re.compile(r"^[A-Z2-9]{4}(-[A-Z2-9]{4}){3}$")

# Only the app itself is served - never the source, the data, or anything
# else that happens to be in the folder.
STATIC = {
    "/": "index.html",
    "/index.html": "index.html",
    "/manifest.json": "manifest.json",
    "/sw.js": "sw.js",
    "/icon-192.png": "icon-192.png",
    "/icon-512.png": "icon-512.png",
}

os.chdir(HERE)


def slot(code):
    """The file a sync code's data lives in. Only the hash touches disk."""
    return os.path.join(DATA_DIR, hashlib.sha256(code.encode()).hexdigest() + ".json")


def is_empty(state):
    return not (state.get("workouts") or state.get("weights")
                or state.get("food") or state.get("habits"))


def read_slot(code):
    try:
        with open(slot(code), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def write_slot(code, record):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = slot(code)
    # Shift the older copies down: .1 is the newest previous version.
    for n in range(KEEP_VERSIONS - 1, 0, -1):
        if os.path.exists(f"{path}.{n}"):
            os.replace(f"{path}.{n}", f"{path}.{n + 1}")
    if os.path.exists(path):
        os.replace(path, f"{path}.1")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(record, f)
    os.replace(tmp, path)                   # never leave a half-written file


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # keep the terminal quiet

    def end_headers(self):
        if self.path.endswith(".png"):
            self.send_header("Cache-Control", "public, max-age=604800")
        else:
            # The page and service worker must always be checked for updates.
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def guess_type(self, path):
        if path.endswith("manifest.json"):
            return "application/manifest+json"
        return super().guess_type(path)

    # ── Static files ──────────────────────────────────────────────────
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/ping":
            return self.reply(200, {"ok": True, "persistent": PERSISTENT})
        if path not in STATIC:
            return self.send_error(404)
        self.path = "/" + STATIC[path]
        return super().do_GET()

    def do_HEAD(self):
        path = self.path.split("?", 1)[0]
        if path not in STATIC:
            return self.send_error(404)
        self.path = "/" + STATIC[path]
        return super().do_HEAD()

    # ── Sync ──────────────────────────────────────────────────────────
    # Everything goes in the POST body, so the code never appears in a URL
    # or a log line.
    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/api/pull", "/api/push"):
            return self.send_error(404)

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self.reply(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            return self.reply(400, {"error": "bad json"})

        code = str(body.get("code", "")).upper()
        if not CODE_RE.match(code):
            return self.reply(400, {"error": "bad code"})

        if path == "/api/pull":
            rec = read_slot(code)
            return self.reply(200, rec) if rec else self.reply(404, {"error": "no data"})

        data = body.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("workouts"), list):
            return self.reply(400, {"error": "not a Groundwork record"})
        # Same rule as the app: never replace real history with an empty
        # record. That only happens after a device lost its data.
        old = read_slot(code)
        if old and is_empty(data) and not is_empty(old.get("data", {})):
            return self.reply(409, {"error": "refusing to overwrite with empty data"})

        rec = {"data": data, "savedAt": int(body.get("savedAt") or time.time() * 1000),
               "serverAt": int(time.time() * 1000)}
        write_slot(code, rec)
        return self.reply(200, {"ok": True, "savedAt": rec["savedAt"]})

    def reply(self, status, obj):
        out = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Cache-Control", "no-store")
        super().end_headers()               # skip our static cache headers
        self.wfile.write(out)


def lan_ip():
    """Best guess at this machine's address on the local network."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))      # no packets sent; just picks the route
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    ports = [PORT]
    if PORT != LOCAL_PORT:
        try:
            extra = ThreadingHTTPServer(("0.0.0.0", LOCAL_PORT), Handler)
            threading.Thread(target=extra.serve_forever, daemon=True).start()
            ports.append(LOCAL_PORT)
        except OSError:
            pass                            # 4100 taken; PORT alone is fine

    if ON_RAILWAY:
        print(f"Groundwork on port {' and '.join(map(str, ports))}. Sync data: {DATA_DIR}"
              + ("" if PERSISTENT else "  (NOT persistent - attach a volume)"), flush=True)
    else:
        ip = lan_ip()
        print("=" * 52)
        print("  Groundwork is running.")
        print()
        print(f"  On this PC:   http://localhost:{PORT}")
        if ip:
            print(f"  On your phone: http://{ip}:{PORT}")
            print("                 (same Wi-Fi network)")
        print("=" * 52)
        print("  Phone: open that address, then use your browser's")
        print("  Share / menu > 'Add to Home Screen'.")
        print()
        print("  (Press Ctrl+C to stop)")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
