#!/usr/bin/env python3
"""Wire the stack together (idempotent). Run after `docker compose up -d`.

- Radarr/Sonarr: library root folder + qBittorrent as download client
- Prowlarr: registers Radarr + Sonarr so indexers sync to both
Prints the API keys Seerr asks for.
"""
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"

APPS = {
    "radarr": {"port": 7878, "api": "v3", "root": "/data/media/movies", "cat_field": "movieCategory"},
    "sonarr": {"port": 8989, "api": "v3", "root": "/data/media/tv", "cat_field": "tvCategory"},
    "prowlarr": {"port": 9696, "api": "v1"},
}


def api_key(app):
    path = CONFIG / app / "config.xml"
    for _ in range(60):
        if path.exists():
            m = re.search(r"<ApiKey>(\w+)</ApiKey>", path.read_text())
            if m:
                return m.group(1)
        time.sleep(2)
    sys.exit(f"{app}: no API key in {path} - is the container running?")


def call(app, method, path, body=None):
    a = APPS[app]
    req = urllib.request.Request(
        f"http://localhost:{a['port']}/api/{a['api']}/{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-Api-Key": a["key"], "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        sys.exit(f"{app} {method} {path} -> {e.code}: {e.read().decode()[:500]}")


def wait_up(app):
    for _ in range(60):
        try:
            call_quiet = urllib.request.Request(
                f"http://localhost:{APPS[app]['port']}/api/{APPS[app]['api']}/system/status",
                headers={"X-Api-Key": APPS[app]["key"]},
            )
            urllib.request.urlopen(call_quiet, timeout=5)
            return
        except Exception:
            time.sleep(2)
    sys.exit(f"{app} did not come up")


def set_fields(item, values):
    for f in item["fields"]:
        if f["name"] in values:
            f["value"] = values[f["name"]]


NTFY = "http://ntfy"  # the ntfy container, on the shared "selfhost" Docker network
NTFY_TOPIC = "tv"
NTFY_NAME = "Phone (ntfy)"
# The only events sent to the phone. Download *failures* reported by qBittorrent have no
# trigger here; ../../selfhost.py check picks those up from history (scripts/alerts.py).
TRIGGERS = {
    "radarr": {"onDownload": True,                    # movie downloaded and imported
               "onManualInteractionRequired": True},  # finished but couldn't be imported
    "sonarr": {"onImportComplete": True,              # once per release, not per episode
               "onManualInteractionRequired": True},
}


def ntfy_running():
    try:
        with urllib.request.urlopen("http://127.0.0.1:2586/v1/health", timeout=3) as r:
            return json.loads(r.read()).get("healthy", False)
    except Exception:
        return False


def wire_notifications():
    """Phone notifications through ntfy (../notify): Radarr/Sonarr only, for downloads
    that finished or couldn't be imported. Every other trigger is kept off, on every
    start, so change TRIGGERS above rather than the apps' settings pages.
    """
    if not ntfy_running():
        return
    for app, wanted in TRIGGERS.items():
        mine = next((n for n in call(app, "GET", "notification") if n["name"] == NTFY_NAME), None)
        item = mine or next(s for s in call(app, "GET", "notification/schema") if s["implementation"] == "Ntfy")
        flags = {k: wanted.get(k, False) for k in item
                 if k.startswith("on") and not k.startswith("onSupports") and isinstance(item[k], bool)}
        if mine and all(mine[k] == v for k, v in flags.items()):
            continue
        item.update(flags, name=NTFY_NAME, includeHealthWarnings=False)
        if mine:
            call(app, "PUT", f"notification/{mine['id']}", item)
        else:
            set_fields(item, {"serverUrl": NTFY, "topics": [NTFY_TOPIC], "tags": [app]})
            call(app, "POST", "notification", item)
        print(f"{app}: phone notifications {'updated' if mine else 'added'}")


def main(quiet=False):
    for app in APPS:
        APPS[app]["key"] = api_key(app)
        wait_up(app)

    for app in ("radarr", "sonarr"):
        a = APPS[app]
        if not any(r["path"].rstrip("/") == a["root"] for r in call(app, "GET", "rootfolder")):
            call(app, "POST", "rootfolder", {"path": a["root"]})
            print(f"{app}: added root folder {a['root']}")
        if not any(c["implementation"] == "QBittorrent" for c in call(app, "GET", "downloadclient")):
            schema = next(s for s in call(app, "GET", "downloadclient/schema") if s["implementation"] == "QBittorrent")
            set_fields(schema, {"host": "qbittorrent", "port": 8080, a["cat_field"]: app})
            schema.update(name="qBittorrent", enable=True)
            call(app, "POST", "downloadclient", schema)
            print(f"{app}: added qBittorrent download client")

    existing = {x["implementation"] for x in call("prowlarr", "GET", "applications")}
    schemas = call("prowlarr", "GET", "applications/schema")
    for app in ("radarr", "sonarr"):
        impl = app.capitalize()
        if impl in existing:
            continue
        schema = next(s for s in schemas if s["implementation"] == impl)
        set_fields(schema, {
            "prowlarrUrl": "http://prowlarr:9696",
            "baseUrl": f"http://{app}:{APPS[app]['port']}",
            "apiKey": APPS[app]["key"],
        })
        schema.update(name=impl, syncLevel="fullSync")
        call("prowlarr", "POST", "applications", schema)
        print(f"prowlarr: linked {impl}")

    wire_notifications()

    if quiet:
        return
    print("\nWired. API keys (Seerr setup asks for the first two):")
    for app in APPS:
        print(f"  {app:9} {APPS[app]['key']}")


if __name__ == "__main__":
    main()
