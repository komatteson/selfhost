"""Balance history: rebuilt backwards from transactions, plus saved daily snapshots."""

from collections import defaultdict
from datetime import date, timedelta

from budget import add_months

RANGE_MONTHS = {"1m": 1, "3m": 3, "6m": 6, "1y": 12}  # "all" = everything available

GROUPS = [
    ("cash", "Cash", ("depository",)),
    ("debt", "Credit card debt", ("credit", "loan")),
    ("retirement", "Retirement", ("investment",)),
]


def rebuild(account, txns, today):
    """End-of-day balances from today back to the account's first transaction.

    Works backwards from today's balance: yesterday's balance is today's balance
    with today's transactions undone. Plaid amounts are positive for money out, which
    lowers cash but raises card debt. Pending transactions are skipped since most
    banks leave them out of the current balance.
    """
    by_day = defaultdict(float)
    for t in txns:
        if not t["pending"]:
            by_day[t["date"]] += t["amount"]
    sign = 1 if account["type"] == "depository" else -1
    series = {}
    balance = account["balance"] or 0
    day = today
    first = date.fromisoformat(min(by_day)) if by_day else today
    while day >= first:
        series[day.isoformat()] = round(balance, 2)
        balance += sign * by_day.get(day.isoformat(), 0)
        day -= timedelta(days=1)
    return series


def interpolate(series):
    """Fills the gaps between known days with a straight line between them.

    Investment balances only exist on the days they were recorded — a sync, or a
    figure typed in from a statement. Drawing a line between those points is a
    guess, but a defensible one, and it lets net worth be computed on every day
    instead of only the handful where every account happens to have a value.
    """
    days = sorted(date.fromisoformat(d) for d in series)
    filled = dict(series)
    for before, after in zip(days, days[1:]):
        span = (after - before).days
        lo, hi = series[before.isoformat()], series[after.isoformat()]
        for step in range(1, span):
            filled[(before + timedelta(days=step)).isoformat()] = round(lo + (hi - lo) * step / span, 2)
    return filled


def take_snapshot(cache, snapshots, today):
    """Records today's balance for every account. Retirement history only comes from these."""
    snapshots[today.isoformat()] = {
        a["id"]: a["balance"]
        for entry in cache["items"].values()
        for a in entry.get("accounts", [])
        if a["balance"] is not None
    }


def build_balances(items, cache, snapshots, range_name, today=None, manual=None, assumed=None):
    today = today or date.today()
    months = RANGE_MONTHS.get(range_name)
    start = (add_months(today, -months) + timedelta(days=today.day - 1)) if months else None

    accounts = []
    for item in items:
        entry = cache.get("items", {}).get(item["item_id"], {})
        txns = defaultdict(list)
        for t in entry.get("transactions", {}).values():
            txns[t["account_id"]].append(t)
        for a in entry.get("accounts", []):
            group = next((key for key, _, types in GROUPS if a["type"] in types), None)
            if group is None:
                continue
            # Investment balances move with the market, not transactions, so they can't be rebuilt.
            series = rebuild(a, txns[a["id"]], today) if group != "retirement" else {}
            for day, value in ((manual or {}).get(a["id"]) or {}).items():
                series[str(day)] = value
            for day, balances in snapshots.items():
                if a["id"] in balances:
                    series[day] = balances[a["id"]]  # A real snapshot beats a rebuilt value.
            series[today.isoformat()] = a["balance"] or 0
            if group == "retirement":
                series = interpolate(series)
            accounts.append({
                "id": a["id"],
                "name": f"{a['name']} ({item['person']})",
                "person": item["person"],
                "institution": item["institution"],
                "group": group,
                "series": series,
                "assumed": (assumed or {}).get(a["id"]),
            })

    def clip(points):
        return [p for p in points if start is None or p[0] >= start.isoformat()]

    def net_worth(members):
        """Only days where every account has a value, so it never jumps when a history begins.

        An account given a stand-in balance in budget.yaml is exempt: before its real
        history starts it contributes that flat figure instead of holding the line back.
        """
        known = [a for a in members if a["assumed"] is None]
        days = sorted(set.intersection(*(set(a["series"]) for a in known))) if known else []
        sign = {"cash": 1, "retirement": 1, "debt": -1}
        value = lambda a, d: a["series"].get(d, a["assumed"])
        points = [[d, round(sum(sign[a["group"]] * value(a, d) for a in members), 2)] for d in days]
        return clip(points), (days[0] if days else None)

    # Everyone with an account, in the order their items were linked. "" is everyone together.
    people = list(dict.fromkeys(a["person"] for a in accounts))
    series_by_person, start_by_person = {}, {}
    for who in ["", *people]:
        members = [a for a in accounts if not who or a["person"] == who]
        series_by_person[who], start_by_person[who] = net_worth(members)

    groups = []
    for key, label, _ in GROUPS:
        members = [a for a in accounts if a["group"] == key]
        groups.append({
            "key": key,
            "label": label,
            "accounts": [
                {
                    "name": a["name"],
                    "person": a["person"],
                    "institution": a["institution"],
                    "history_start": min(a["series"]),
                    "balance": a["series"][today.isoformat()],
                    "points": clip(sorted(a["series"].items())),
                }
                for a in members
            ],
        })

    return {
        "today": today.isoformat(),
        "start": start.isoformat() if start else None,
        "people": people,
        # Named on the page so an assumed stretch of the net worth line is never mistaken for data.
        "assumptions": [
            {"name": a["name"], "person": a["person"], "value": a["assumed"], "until": min(a["series"])}
            for a in accounts if a["assumed"] is not None
        ],
        "net_worth": series_by_person,
        "net_worth_start": start_by_person,
        "groups": groups,
    }
