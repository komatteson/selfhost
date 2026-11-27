#!/usr/bin/env python3
"""Serve Chalk on your own machine. Each person gets their own log in data/<name>.json.

    python3 server.py            # http://<this-machine>:8787
    python3 server.py --port 9000 --host 100.x.y.z

There is no login. Run it only where you trust the network, such as your tailnet.
"""
import argparse
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
PROFILES = os.path.join(DATA_DIR, "profiles.json")
LEGACY = os.path.join(HERE, "data.json")
LOCK = threading.Lock()
ID = re.compile(r"^[a-z0-9-]{1,32}$")
DOC = re.compile(r"^/api/doc/([A-Za-z0-9_.\-]{1,64})$")
MAX_BODY = 8 * 1024 * 1024
MAX_PEOPLE = 20


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, path)


def log_path(pid):
    return os.path.join(DATA_DIR, pid + ".json")


def profiles():
    return [p for p in read_json(PROFILES, []) if isinstance(p, dict) and ID.match(str(p.get("id", "")))]


def migrate():
    """A log saved by the first, single-person version becomes the first person's log."""
    if os.path.exists(LEGACY) and not os.path.exists(PROFILES):
        os.makedirs(DATA_DIR, exist_ok=True)
        os.replace(LEGACY, log_path("me"))
        write_json(PROFILES, [{"id": "me", "name": "Me"}])


def new_id(name, taken):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24] or "person"
    pid, n = base, 2
    while pid in taken or pid in ("profiles", "removed"):
        pid = "%s-%d" % (base, n)
        n += 1
    return pid


class Handler(BaseHTTPRequestHandler):
    server_version = "Chalk/2"

    def _send(self, code, body=None, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        body = body or b""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return None
        try:
            doc = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return None
        return doc if isinstance(doc, dict) else None

    def _person(self, url):
        """The person a request is for, or None if they are not on the list."""
        pid = (parse_qs(url.query).get("p") or [""])[0]
        return pid if ID.match(pid) and any(p["id"] == pid for p in profiles()) else None

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(404, b"index.html is missing", "text/plain")
        elif url.path == "/api/profiles":
            with LOCK:
                self._send(200, {"profiles": profiles()})
        elif url.path == "/api/state":
            with LOCK:
                pid = self._person(url)
                if not pid:
                    return self._send(404, {"error": "unknown person"})
                self._send(200, read_json(log_path(pid), {}))
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if urlparse(self.path).path != "/api/profiles":
            return self._send(404, {"error": "not found"})
        doc = self._body()
        name = " ".join(str((doc or {}).get("name", "")).split())[:40]
        if not name:
            return self._send(400, {"error": "A name is needed"})
        with LOCK:
            people = profiles()
            if len(people) >= MAX_PEOPLE:
                return self._send(400, {"error": "The list is full"})
            if any(p["name"].lower() == name.lower() for p in people):
                return self._send(400, {"error": "That name is already on the list"})
            person = {"id": new_id(name, {p["id"] for p in people}), "name": name}
            people.append(person)
            write_json(PROFILES, people)
        self._send(201, person)

    def do_PUT(self):
        url = urlparse(self.path)
        m = DOC.match(url.path)
        doc = self._body()
        if not m or doc is None:
            return self._send(400, {"error": "bad request"})
        with LOCK:
            pid = self._person(url)
            if not pid:
                return self._send(404, {"error": "unknown person"})
            data = read_json(log_path(pid), {})
            data[m.group(1)] = doc
            write_json(log_path(pid), data)
        self._send(204)

    def do_DELETE(self):
        m = re.match(r"^/api/profiles/([a-z0-9-]{1,32})$", urlparse(self.path).path)
        if not m:
            return self._send(404, {"error": "not found"})
        pid = m.group(1)
        with LOCK:
            people = profiles()
            if not any(p["id"] == pid for p in people):
                return self._send(404, {"error": "unknown person"})
            write_json(PROFILES, [p for p in people if p["id"] != pid])
            if os.path.exists(log_path(pid)):          # keep the log, out of the way
                gone = os.path.join(DATA_DIR, "removed")
                os.makedirs(gone, exist_ok=True)
                os.replace(log_path(pid), os.path.join(gone, "%s-%d.json" % (pid, int(time.time()))))
        self._send(204)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Serve the Chalk training log.")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8787)
    a = ap.parse_args()
    migrate()
    print("Chalk is running at http://%s:%d  (logs: %s)" % (a.host, a.port, DATA_DIR))
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()
