#!/usr/bin/env python3
"""Phone notification when a paycheck lands, sent to the ntfy topic "budget".

Run on a timer by ../../selfhost.py (every 15 minutes); safe to run by hand any time:

    python3 src/alerts.py

A paycheck is an income transaction matched to one of the `income: true` items under
`recurring:` in budget.yaml (e.g. "Owen salary"). Reads the running budget server's API
on localhost, so it needs only the standard library and never touches the Plaid tokens.
Each paycheck alerts once; sent ones are remembered in data/alerts.paid.json.
"""
import json
import os
import pathlib
import sys
import urllib.request
from datetime import date, timedelta

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent / "notify"))
import push  # noqa: E402

API = "http://127.0.0.1:5000"
TOPIC = "budget"
CLICK = os.environ.get("BUDGET_URL")  # the tailnet address; tapping the alert opens the dashboard
LOOKBACK_DAYS = 14


def dashboard():
    today = date.today()
    path = f"/api/dashboard?start={today - timedelta(days=LOOKBACK_DAYS)}&end={today}"
    with urllib.request.urlopen(API + path, timeout=120) as r:
        return json.loads(r.read())


def main():
    try:
        d = dashboard()
        if d.get("stale"):
            # The same 6-hour Plaid refresh the dashboard does when you open it.
            urllib.request.urlopen(urllib.request.Request(API + "/api/refresh", data=b"", method="POST"), timeout=120)
            d = dashboard()
    except Exception as e:
        sys.exit(f"budget alerts: server not reachable at {API} ({e})")

    paychecks = {r["name"] for r in d["recurring"]["items"] if r["income"]}
    # The first run only records paychecks already there, so it doesn't replay the past two weeks.
    seen = push.Seen(ROOT / "data" / "alerts.paid.json")
    for t in d["transactions"]:
        if t["kind"] == "income" and t["recurring"] in paychecks and not t["pending"] \
                and seen.first(f"txn|{t['id']}"):
            push.send(TOPIC, f"{t['recurring']}: ${-t['amount']:,.2f} landed ({t['person']}).",
                      title="You got paid", tags=["moneybag"], click=CLICK)
    seen.save()


if __name__ == "__main__":
    main()
