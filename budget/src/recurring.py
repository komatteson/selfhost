"""Recurring payments: detecting them, tracking when each is next due, and projecting what's still to pay."""

import re
from datetime import date, timedelta
from statistics import median

from budget import add_months, month_index, CARD_NO_DETAIL, name_matches, stable_text

FREQUENCIES = {"weekly": 7, "biweekly": 14, "monthly": 30, "quarterly": 91, "yearly": 365}
# Typical gap in days between payments for each frequency, used when guessing a schedule.
DETECT_RANGES = [("weekly", 6, 8), ("biweekly", 13, 16), ("monthly", 26, 35), ("quarterly", 84, 98), ("yearly", 350, 380)]

# A tracked payment only matches charges close to its amount, so two subscriptions from one
# merchant (Apple $10.99 and $2.99) or a subscription and one-off purchases (AMC A-List vs
# movie tickets) stay separate. Subscriptions are near-exact, so they get a tight window.
# Bills like rent plus a share of a utility bill move every month, so an item marked
# `variable: true` gets a wide one. A payment outside the window looks unpaid, which errs
# toward projecting it a second time, so the windows lean generous.
FIXED_TOLERANCE, VARIABLE_TOLERANCE = 0.1, 0.5
# How many recent payments set a variable bill's expected amount. Enough to ride out one
# unusually high or low month, few enough to follow a rent increase within a cycle or two.
RECENT = 3


# Income that repeats but isn't pay worth projecting: a yearly refund, cents of interest.
# Still trackable by hand; just never suggested.
UNSUGGESTED_INCOME = {"INCOME_TAX_REFUND", "INCOME_INTEREST_EARNED", "INCOME_DIVIDENDS"}


def is_variable(item):
    return bool(item.get("variable"))


def amount_tolerance(amount, variable=False):
    """How far from `amount` a charge can be and still count as the same payment."""
    return max(amount * (VARIABLE_TOLERANCE if variable else FIXED_TOLERANCE), 0.5)


def advance(day, frequency):
    """The next due date after a payment on `day`."""
    if frequency in ("monthly", "quarterly", "yearly"):
        months = {"monthly": 1, "quarterly": 3, "yearly": 12}[frequency]
        target = add_months(day, months)
        end = add_months(target, 1) - timedelta(days=1)
        return target.replace(day=min(day.day, end.day))  # Jan 31 -> Feb 28
    return day + timedelta(days=FREQUENCIES[frequency])


def retreat(day, frequency):
    """The due date one cycle before a payment on `day`; the inverse of `advance`."""
    if frequency in ("monthly", "quarterly", "yearly"):
        months = {"monthly": 1, "quarterly": 3, "yearly": 12}[frequency]
        target = add_months(day, -months)
        end = add_months(target, 1) - timedelta(days=1)
        return target.replace(day=min(day.day, end.day))
    return day - timedelta(days=FREQUENCIES[frequency])


def payments(txns, income=False, pending=True):
    """Transactions that could repeat: outgoing payments, or with `income`, money coming in
    (a salary). Card payments standing in for purchases aren't a payment that repeats.

    Pending payments count for a tracked item, because spending and income count them: a
    paycheck still pending would otherwise be earned money that the item also projects as
    still to come, counting it twice. Detection passes `pending=False`, since a pending
    payment and the posted one that replaces it would look like two payments a day apart.
    """
    if income:
        return [t for t in txns if t["kind"] == "income" and t["amount"] < 0
                and (pending or not t["pending"])]
    return [t for t in txns if t["kind"] == "spending" and t["amount"] > 0
            and (pending or not t["pending"]) and t["detailed"] != CARD_NO_DETAIL]


def size(t):
    """A transaction's amount as a positive number. Plaid records money in as negative, so
    income and payments are compared, projected and shown by size."""
    return abs(t["amount"])


def group_key(name):
    """Name with IDs, dates and amounts removed, so 'NETFLIX 10/12 #123' and 'NETFLIX 11/12 #456' group."""
    return stable_text(name) or name.lower()


def suggested_match(names):
    """Text that every payment's name contains, for a rule-style `match`."""
    latest = names[-1]
    words = []
    for word in latest.split():
        if re.search(r"\d", word):
            break
        words.append(word)
    candidate = " ".join(words[:4])
    if candidate and all(name_matches(candidate, n) for n in names):
        return candidate
    # Never fall back to the raw name: a one-off ID inside it would match that payment alone.
    return stable_text(latest) or latest


def matching(item, txns):
    """Payments this tracked item covers, oldest first.

    Amount filtering runs twice for a variable bill. The first pass uses the configured
    amount, which may be months out of date; the second re-centres on what was actually paid
    recently, so a bill that has drifted upward keeps matching while one-off payments to the
    same payee (a $53 Zelle to the landlord) still fall outside the window.
    """
    variable = is_variable(item)
    named = [t for t in payments(txns, item.get("income")) if name_matches(item["match"], t["name"])
             and item.get("person") in (None, t["person"])]
    named.sort(key=lambda t: t["date"])

    def within(anchor, ts):
        tolerance = amount_tolerance(anchor, variable)
        return [t for t in ts if abs(size(t) - anchor) <= tolerance]

    anchor = float(item.get("amount") or 0)
    if not anchor:
        return named
    near = within(anchor, named)
    if variable and near:
        near = within(expected_amount(near), named)
    return near


def expected_amount(paid):
    """What the next payment will probably cost, from the most recent few payments."""
    return round(median([size(t) for t in paid[-RECENT:]]), 2)


def paid_back_spec(item):
    """The `paid_back` block on a tracked item, or None.

    A gym membership split with a friend is one $298 charge and a $149 Venmo back, every
    month. Describing the repayment on the item itself means it can be found and folded
    into the charge automatically, instead of being assigned by hand twelve times a year.
    """
    spec = item.get("paid_back")
    if not spec or not str(spec.get("match") or "").strip():
        return None
    return {"match": str(spec["match"]).strip(), "amount": float(spec.get("amount") or 0),
            "variable": bool(spec.get("variable")), "person": spec.get("person") or item.get("person")}


def money_back(txns, pending=True):
    """Money coming in that could be a repayment: a Venmo, a Zelle, a refund.

    Repayments are folded in while still pending, since the month's spending counts them
    either way. A pending payment is replaced by a posted one with a different id, which
    an automatic fold follows on its own -- an assignment made by hand would not.
    """
    return [t for t in txns if t["amount"] < 0 and (pending or not t["pending"])]


def matching_credits(spec, txns):
    """Repayments matching a `paid_back` block, oldest first."""
    found = [t for t in money_back(txns) if name_matches(spec["match"], t["name"])
             and spec["person"] in (None, t["person"])]
    if spec["amount"]:
        tolerance = amount_tolerance(spec["amount"], spec["variable"])
        found = [t for t in found if abs(size(t) - spec["amount"]) <= tolerance]
    return sorted(found, key=lambda t: t["date"])


def pair_credits(paid, credits, frequency):
    """Maps each repayment to the payment it reimburses: {credit id: payment id}.

    A repayment belongs to the charge it lands nearest, within half a cycle either side --
    the Venmo usually arrives a few days after the gym bill, but sometimes just before it.
    Beyond that it is some other month's money, or not a repayment at all, so it is left
    to count on its own.
    """
    window = FREQUENCIES.get(frequency, 30) / 2
    pairs = {}
    for credit in credits:
        near = min(paid, key=lambda t: abs((credit["day"] - t["day"]).days), default=None)
        if near and abs((credit["day"] - near["day"]).days) <= window:
            pairs[credit["id"]] = near["id"]
    return pairs


# A repayment has to show up against this many of an item's payments before it is worth
# suggesting: once is a favour, twice in a row is an arrangement.
PAID_BACK_TIMES = 2


def detect_paid_back(item, paid, txns, spoken_for):
    """A repayment that keeps arriving after this item's payments, or None.

    `spoken_for` are transaction ids already claimed -- tracked by another item, or
    assigned by hand -- which are never suggested. Money back is grouped by payer and
    sized like a payment, so a friend's steady half-share stands out from one-off Venmos.
    """
    if paid_back_spec(item) or not paid or item.get("income"):
        return None
    frequency = item.get("frequency", "monthly")
    window = FREQUENCIES.get(frequency, 30) / 2
    typical = median([size(t) for t in paid[-RECENT:]])
    groups = {}
    for t in money_back(txns, pending=False):
        # Pay and interest are income in their own right, not somebody's share of a bill.
        if t["id"] in spoken_for or t["kind"] == "income":
            continue
        # A share of this payment: not pennies, and never more than the payment itself.
        if not 0.1 * typical <= size(t) <= typical + amount_tolerance(typical):
            continue
        near = min(paid, key=lambda p: abs((t["day"] - p["day"]).days))
        if abs((t["day"] - near["day"]).days) <= window:
            groups.setdefault(f"{t['person']}:{group_key(t['name'])}", []).append((t, near))
    best = None
    for found in groups.values():
        # One repayment per payment: two Venmos in the same month are one friend paying
        # twice, not a monthly arrangement worth projecting.
        covered = {p["id"] for _, p in found}
        amounts = [size(t) for t, _ in found]
        if len(covered) < PAID_BACK_TIMES or max(amounts) > 1.5 * min(amounts):
            continue
        suggestion = {
            "match": suggested_match([t["name"] for t, _ in found]),
            "amount": round(median(amounts), 2),
            "person": found[-1][0]["person"],
            "times": len(covered),
            "name": found[-1][0]["name"],
            "variable": any(abs(a - median(amounts)) > amount_tolerance(median(amounts)) for a in amounts),
        }
        if not best or suggestion["times"] > best["times"]:
            best = suggestion
    return best


def item_status(item, paid, people, today, horizon, credits=()):
    """Where a tracked payment stands: last paid, next due, and what's still due by `horizon`.

    `paid` is this item's payments from `matching`, oldest first, and `credits` the
    repayments folded into them. Both are passed in rather than
    looked up here because assigning an item's category changes how its payments classify,
    so matching has to happen once, before that, and the same result be used throughout.
    """
    frequency = item.get("frequency", "monthly")
    last = paid[-1] if paid else None
    configured_next = item.get("next")
    # A payment settles the cycle it falls in, even when it lands a few days early: rent due
    # the 31st and paid the 30th is paid, so the next one is a cycle after it, not tomorrow.
    # Only a payment older than the configured date's own cycle leaves that date still due.
    if last and (not configured_next or last["day"] > retreat(configured_next, frequency)):
        next_due = advance(last["day"], frequency)
    else:
        next_due = configured_next
    # A variable bill is projected at what it has recently cost, not at the amount that was
    # configured when tracking started, which goes stale the first time the bill moves.
    if is_variable(item) and paid:
        amount = expected_amount(paid)
    else:
        amount = float(item.get("amount") or (size(last) if last else 0))
    recent = [size(t) for t in paid[-RECENT:]]

    # Months already holding a payment that was booked into them from another month. That
    # month's bill is settled, so projecting one as well would count it twice. Only payments
    # that were actually moved count here, so an ordinary month with two paychecks in it
    # still gets both of them projected.
    moved_into = {month_index(t["book_day"]) for t in paid if t["book_day"] != t["day"]}

    # Each payment expected between now and the horizon. A payment that's a little overdue
    # (less than one cycle) still counts: it's probably late or hasn't posted yet.
    due = []
    if next_due:
        day = next_due
        if day < today and advance(day, frequency) <= today:
            day = None  # Overdue by more than a cycle: likely cancelled, so don't project it.
        while day and day <= horizon:
            if month_index(day) not in moved_into:
                due.append(day)
            day = advance(day, frequency)

    person = item.get("person") or (last["person"] if last else people[0])
    # A payment that is partly paid back costs the difference, so only the difference is
    # still due. `amount` stays the real charge; `net_amount` is what it ends up costing.
    spec = paid_back_spec(item)
    back = spec["amount"] if spec else 0
    if spec and spec["variable"] and credits:
        back = expected_amount(credits)
    net_amount = round(amount - back, 2)
    return {
        "name": item["name"],
        "match": item["match"],
        "category": item.get("category"),
        "frequency": frequency,
        "person": person,
        "amount": amount,
        "variable": is_variable(item),
        "income": bool(item.get("income")),
        "recent_low": min(recent) if recent else None,
        "recent_high": max(recent) if recent else None,
        "primary": last["primary"] if last else None,
        "detailed": last["detailed"] if last else None,
        "last_paid": last["date"] if last else None,
        # The last payment hasn't cleared the bank yet, so say so where the date is shown.
        "last_pending": bool(last and last["pending"]),
        "last_amount": size(last) if last else None,
        "times_paid": len(paid),
        "next_due": next_due.isoformat() if next_due else None,
        "overdue": bool(next_due and next_due < today and due),
        "stale": bool(next_due and next_due < today and not due),
        "upcoming": [d.isoformat() for d in due],
        "upcoming_total": round(net_amount * len(due), 2),
        "net_amount": net_amount,
        "paid_back": {"match": spec["match"], "amount": round(back, 2), "times": len(credits),
                      "person": spec["person"], "variable": spec["variable"]} if spec else None,
    }


def detect(txns, tracked_ids, dismissed, today):
    """Payments and income that look recurring but aren't tracked yet.

    `tracked_ids` are the ids already claimed by a tracked item, matched once by the caller.
    Money in and money out are searched separately, so a paycheck never groups with a bill.
    """
    found = [*_detect(payments(txns, pending=False), tracked_ids, dismissed, today, income=False),
             *_detect([t for t in payments(txns, income=True, pending=False) if t["detailed"] not in UNSUGGESTED_INCOME],
                      tracked_ids, dismissed, today, income=True)]
    return sorted(found, key=lambda s: -s["amount"])


def _detect(pool, tracked_ids, dismissed, today, income):
    by_name, by_price = {}, {}
    for t in pool:
        if t["id"] in tracked_ids:
            continue
        # Grouped per person, so two people paying one payee (shared rent) aren't merged.
        key = f"{t['person']}:{'income:' if income else ''}{group_key(t['name'])}"
        by_name.setdefault(key, []).append(t)
        # Same merchant and exact price: separates several subscriptions from one company.
        by_price.setdefault(f"{key}|{size(t):.2f}", []).append(t)

    def check(key, ts):
        if key in dismissed or key.split(":", 1)[1] in dismissed or len(ts) < 2:
            return None
        ts = sorted(ts, key=lambda t: t["date"])
        gaps = [(b["day"] - a["day"]).days for a, b in zip(ts, ts[1:])]
        gap = median(gaps)
        frequency = next((f for f, lo, hi in DETECT_RANGES if lo <= gap <= hi), None)
        if not frequency:
            return None
        # Regular: most gaps near the typical one, and enough payments for the frequency.
        regular = sum(abs(g - gap) <= max(3, gap * 0.2) for g in gaps) >= 0.75 * len(gaps)
        enough = len(ts) >= (2 if frequency in ("quarterly", "yearly") else 3)
        amounts = [size(t) for t in ts[-6:]]
        steady = max(amounts) <= 1.5 * min(amounts)
        active = (today - ts[-1]["day"]).days <= gap * 1.5
        if not (regular and enough and steady and active):
            return None
        last = ts[-1]
        typical = round(median(amounts), 2)
        # Amounts that drift by more than a fixed payment's window are a bill whose size
        # changes -- rent plus a share of the utilities -- so suggest tracking it as variable.
        variable = any(abs(a - typical) > amount_tolerance(typical) for a in amounts)
        return {
            "key": key,
            "name": last["name"],
            "match": suggested_match([t["name"] for t in ts]),
            "frequency": frequency,
            "amount": typical,
            "variable": variable,
            "income": income,
            "person": last["person"],
            "times_paid": len(ts),
            "last_paid": last["date"],
            "next_due": advance(last["day"], frequency).isoformat(),
        }

    suggestions = [s for key, ts in by_name.items() if (s := check(key, ts))]
    found = {s["key"] for s in suggestions}
    suggestions += [s for key, ts in by_price.items() if key.split("|")[0] not in found and (s := check(key, ts))]
    found |= {s["key"].split("|")[0] for s in suggestions}
    # Last resort: a bill whose size changes, paid to someone who also gets one-off payments.
    # Rent plus a share of the utilities never repeats an exact amount, so `by_price` misses
    # it, and the one-off payments mixed in make the payee's dates look irregular, so
    # `by_name` misses it too. Splitting the payee into bands of similar-sized payments
    # separates the bill from the $20 Zelles and leaves a schedule worth testing.
    for key, ts in by_name.items():
        if key in found:
            continue
        for band in amount_bands(ts):
            if len(band) == len(ts):
                continue  # Same set `by_name` already rejected; banding found nothing new.
            if s := check(f"{key}|~{median([size(t) for t in band]):.2f}", band):
                suggestions.append(s)
                break
    return suggestions


def amount_bands(ts):
    """Split one payee's payments into groups of similar size, smallest group first.

    Walking up the sorted amounts and starting a new band whenever the next payment falls
    outside a variable bill's window keeps a $1,500-ish rent together while leaving the
    $25 and $300 one-off payments to the same person in bands of their own.
    """
    bands = []
    for t in sorted(ts, key=lambda t: size(t)):
        centre = median([size(x) for x in bands[-1]]) if bands else 0
        if bands and abs(size(t) - centre) <= amount_tolerance(centre, variable=True):
            bands[-1].append(t)
        else:
            bands.append([t])
    return bands
