#!/usr/bin/env python3
"""Wire the stack together (idempotent). Run after `docker compose up -d`.

- Radarr/Sonarr: library root folder + qBittorrent as download client
- Radarr/Sonarr: tell Jellyfin to rescan the moment something is imported
- Prowlarr: registers Radarr + Sonarr so indexers sync to both
Prints the API keys Seerr asks for.
"""
import datetime
import json
import pathlib
import re
import secrets
import sqlite3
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


JELLYFIN_DB = CONFIG / "jellyfin" / "data" / "jellyfin.db"
JELLYFIN_KEY_NAME = "okm_tv"
JELLYFIN_CONNECTION = "Jellyfin (rescan)"
# What makes Radarr/Sonarr ask Jellyfin to rescan. Only events that change files in the
# library; each app's schema says which of these it has.
JELLYFIN_TRIGGERS = {"onDownload", "onUpgrade", "onImportComplete", "onRename",
                     "onMovieDelete", "onMovieFileDelete", "onSeriesDelete", "onEpisodeFileDelete"}


def jellyfin_api_key():
    """(key, just_made): our own Jellyfin API key, made on first use. Jellyfin only lets an admin create keys
    through its API, and setup has no admin login, so it's added to Jellyfin's key table
    directly (the same table Dashboard -> API Keys shows). (None, False) until Jellyfin is set up."""
    if not JELLYFIN_DB.exists():
        return None, False
    db = sqlite3.connect(JELLYFIN_DB, timeout=30)
    try:
        if not db.execute("select 1 from sqlite_master where name='ApiKeys'").fetchone():
            return None, False
        row = db.execute("select AccessToken from ApiKeys where Name=?", (JELLYFIN_KEY_NAME,)).fetchone()
        if row:
            return row[0], False
        key = secrets.token_hex(16)
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
        with db:
            db.execute("insert into ApiKeys (DateCreated, DateLastActivity, Name, AccessToken) values (?, ?, ?, ?)",
                       (now, now, JELLYFIN_KEY_NAME, key))
        print(f"jellyfin: added API key '{JELLYFIN_KEY_NAME}'")
        return key, True
    finally:
        db.close()


def jellyfin_accepts(key):
    try:
        # Newer Jellyfin only takes keys in this header (not X-Emby-Token or ?api_key=).
        req = urllib.request.Request("http://localhost:8096/System/Info",
                                     headers={"Authorization": f'MediaBrowser Token="{key}"'})
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception:
        return False


def wire_jellyfin():
    """Radarr/Sonarr -> Jellyfin: rescan the library as soon as a download is imported,
    instead of waiting for Jellyfin's own scan."""
    key, new_key = jellyfin_api_key()
    if not key or not jellyfin_accepts(key):
        return  # Jellyfin's welcome wizard isn't done yet; picked up on a later start
    for app in ("radarr", "sonarr"):
        mine = next((n for n in call(app, "GET", "notification") if n["name"] == JELLYFIN_CONNECTION), None)
        item = mine or next(s for s in call(app, "GET", "notification/schema") if s["implementation"] == "MediaBrowser")
        flags = {k: k in JELLYFIN_TRIGGERS for k in item
                 if k.startswith("on") and isinstance(item[k], bool)
                 and item.get("supports" + k[0].upper() + k[1:], True)}
        fields = {"host": "jellyfin", "port": 8096, "useSsl": False, "apiKey": key,
                  "notify": False, "updateLibrary": True}
        current = {f["name"]: f.get("value") for f in item["fields"]}
        # Radarr/Sonarr show a saved key as "********", so it only counts as changed when
        # visible, or when we just made a new one.
        same = lambda k, v: current.get(k) == v or (k == "apiKey" and not new_key and set(str(current.get(k))) == {"*"})
        if mine and all(mine[k] == v for k, v in flags.items()) and all(same(k, v) for k, v in fields.items()):
            continue
        item.update(flags, name=JELLYFIN_CONNECTION)
        set_fields(item, fields)
        if mine:
            call(app, "PUT", f"notification/{mine['id']}", item)
        else:
            call(app, "POST", "notification", item)
        print(f"{app}: Jellyfin rescan on import {'updated' if mine else 'added'}")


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
    wire_jellyfin()

    if quiet:
        return
    print("\nWired. API keys (Seerr setup asks for the first two):")
    for app in APPS:
        print(f"  {app:9} {APPS[app]['key']}")


if __name__ == "__main__":
    main()
