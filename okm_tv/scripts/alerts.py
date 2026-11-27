#!/usr/bin/env python3
"""Phone notification when a download fails, sent to the ntfy topic "tv".

Radarr/Sonarr can notify when a download finishes (set up in setup.py) but have no
"download failed" trigger, so this reads their history for downloadFailed events, which
they log when qBittorrent reports a failure or a release is marked failed. Run on a timer
by ../../selfhost.py (every 15 minutes); safe to run by hand:

    python3 scripts/alerts.py

A torrent that is merely stuck (no seeders) isn't marked failed, so it won't alert.
Sent ones are remembered in config/alerts.json.
"""
import json
import pathlib
import sys
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent / "notify"))
import push  # noqa: E402
import setup  # noqa: E402

TOPIC = "tv"
INCLUDE = {"radarr": "includeMovie=true", "sonarr": "includeSeries=true&includeEpisode=true"}


def history(app):
    a = setup.APPS[app]
    url = (f"http://localhost:{a['port']}/api/v3/history?pageSize=100&sortKey=date"
           f"&sortDirection=descending&{INCLUDE[app]}")
    req = urllib.request.Request(url, headers={"X-Api-Key": setup.api_key(app)})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["records"]


def title(app, r):
    if app == "radarr" and r.get("movie"):
        return f"{r['movie']['title']} ({r['movie'].get('year', '')})".replace(" ()", "")
    if app == "sonarr" and r.get("series"):
        ep = r.get("episode") or {}
        code = f" S{ep['seasonNumber']:02d}E{ep['episodeNumber']:02d}" if "seasonNumber" in ep else ""
        return r["series"]["title"] + code
    return r.get("sourceTitle", "A download")


def main():
    # The first run only records failures already in history, so old ones don't replay.
    seen = push.Seen(setup.CONFIG / "alerts.json")
    for app in ("radarr", "sonarr"):
        try:
            records = history(app)
        except Exception as e:
            print(f"tv alerts: {app} not reachable ({e})")
            continue
        for r in records:
            if r.get("eventType") == "downloadFailed" and seen.first(f"{app}|{r['id']}"):
                reason = (r.get("data") or {}).get("message") or "no reason given"
                push.send(TOPIC, f"{title(app, r)}\n{reason}\n{app.capitalize()} will try another release "
                          "if one is available.", title="Download failed", priority="high", tags=["x"])
    seen.save()


if __name__ == "__main__":
    main()
