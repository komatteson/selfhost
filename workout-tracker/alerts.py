#!/usr/bin/env python3
"""Daily morning reminder to weigh in, sent to the ntfy topic "chalk".

Run on a timer by ../selfhost.py (every 15 minutes); safe to run by hand:

    python3 alerts.py

Once a day per person, inside the morning window below, and only if that person hasn't
already logged a body weight today. Sent days are remembered in data/alerts.json.
"""
import json
import os
import pathlib
import sys
from datetime import datetime

HERE = pathlib.Path(__file__).resolve().parent
DATA = HERE / "data"
sys.path.insert(0, str(HERE.parent / "notify"))
import push  # noqa: E402

TOPIC = "chalk"
CLICK = os.environ.get("CHALK_URL")
# Send from 7:00. If the machine was off then, it still sends until 11:00, never later.
MORNING_FROM, MORNING_UNTIL = 7, 11


def weighed_today(log, today):
    entries = ((log.get("core") or {}).get("body") or {}).get("w") or []
    return any(datetime.fromtimestamp(e["t"] / 1000).date() == today for e in entries if "t" in e)


def main():
    now = datetime.now()
    if not MORNING_FROM <= now.hour < MORNING_UNTIL:
        return
    try:
        people = json.loads((DATA / "profiles.json").read_text())
    except (OSError, ValueError):
        return
    seen = push.Seen(DATA / "alerts.json", seed=False)
    for person in people:
        try:
            log = json.loads((DATA / f"{person['id']}.json").read_text())
        except (OSError, ValueError):
            log = {}
        if weighed_today(log, now.date()):
            continue
        if seen.first(f"weigh|{person['id']}|{now.date()}"):
            push.send(TOPIC, "Step on the scale and log it in Chalk (Body).",
                      title=f"Morning weigh-in, {person['name']}", tags=["balance_scale"], click=CLICK)
    seen.save()


if __name__ == "__main__":
    main()
