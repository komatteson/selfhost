"""Budget math: turns cached Plaid data plus budget.yaml into dashboard numbers."""

import csv
import re
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

# Money moving between your own accounts. Counting these would double-count
# spending (card purchase + card payment) or treat savings moves as spending.
TRANSFER_CATEGORIES = {"TRANSFER_IN", "TRANSFER_OUT", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT", "IGNORE"}
INCOME_CATEGORIES = {"INCOME"}
# Zelle/Venmo/Cash App payments to and from other people (e.g. rent). Plaid files these
# under transfers, but they're real money in and out, so they count as spending (or money back).
PEER_PAYMENT_CATEGORIES = {"TRANSFER_OUT_TRANSFER_OUT_FROM_APPS", "TRANSFER_IN_TRANSFER_IN_FROM_APPS"}

CARD_PAYMENT = "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"
# Card payments from a bank account that stand in for card purchases the app can't see
# (card not linked, or from before the card's transaction history begins).
CARD_NO_DETAIL = "CARD_SPENDING_NO_DETAIL"
LABELS = {CARD_NO_DETAIL: "Card spending (no detail)"}
# Card issuers whose payment descriptions don't contain the first word of their name.
CARD_ALIASES = {"american express": "amex"}

# Plaid's broad categories; specific ones are these plus a suffix.
PRIMARY_CATEGORIES = {
    "INCOME", "TRANSFER_IN", "TRANSFER_OUT", "LOAN_PAYMENTS", "BANK_FEES", "ENTERTAINMENT",
    "FOOD_AND_DRINK", "GENERAL_MERCHANDISE", "HOME_IMPROVEMENT", "MEDICAL", "PERSONAL_CARE",
    "GENERAL_SERVICES", "GOVERNMENT_AND_NON_PROFIT", "TRANSPORTATION", "TRAVEL", "RENT_AND_UTILITIES", "OTHER",
}
# Plaid's published taxonomy (plaid.com/documents/transactions-personal-finance-category-taxonomy.csv).
TAXONOMY_FILE = Path(__file__).parent / "plaid_categories.csv"
SPECIAL_CATEGORIES = [("INCOME", "Income"), ("IGNORE", "Ignore (not counted)")]

# Goals are split by each person's share of income over this many recent days.
SHARE_DAYS = 90

# How far back the "fold money back into" picker offers spending to assign to.
OFFSET_TARGET_DAYS = 120

RANGES = ("this_month", "last_month", "last_3", "last_6", "this_year", "since_start")


def pretty(category):
    if category in LABELS:
        return LABELS[category]
    return category.replace("_", " ").capitalize() if category else "Uncategorized"


def primary_of(category):
    """PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS -> PERSONAL_CARE."""
    return max((p for p in PRIMARY_CATEGORIES if category.startswith(p + "_")), key=len, default=category)


def detail_label(category):
    """Label for a specific category without its broad prefix, e.g. 'Gyms and fitness centers'."""
    primary = primary_of(category)
    return pretty(category[len(primary) + 1:] if category != primary else category)


def category_catalog(extra=()):
    """Every category for pickers: Plaid's taxonomy plus any others seen in data or config."""
    with TAXONOMY_FILE.open() as f:
        codes = {row["DETAILED"].strip() for row in csv.DictReader(f)}
    codes |= {c for c in extra if c and c not in dict(SPECIAL_CATEGORIES) and c != CARD_NO_DETAIL}
    groups = {}
    for code in sorted(codes):
        primary = primary_of(code)
        group = groups.setdefault(primary, {"code": primary, "label": pretty(primary), "categories": []})
        if code != primary:
            group["categories"].append({"code": code, "label": detail_label(code)})
    return {
        "special": [{"code": c, "label": label} for c, label in SPECIAL_CATEGORIES],
        "groups": sorted(groups.values(), key=lambda g: g["label"]),
    }


def card_key(institution):
    """Text expected in a bank's description of a payment to this card issuer."""
    name = institution.lower()
    if name in CARD_ALIASES:
        return CARD_ALIASES[name]
    first = name.split()[0]
    return first[:-4] if first.endswith("bank") and len(first) > 4 else first  # Citibank -> citi


def stable_text(name):
    """A transaction name with its volatile parts removed.

    Many payees stamp a one-off reference into every transaction name -- a Zelle payment
    reads `Sasha PAYMENT ID BBT433922877 ZELLE PAYMENT TO`, with a different ID each month.
    Dropping every word containing a digit leaves the part that repeats, so a `match` copied
    from one month's name still finds the next month's payment.
    """
    words = [w for w in re.split(r"\s+", name.lower()) if w and not re.search(r"\d", w)]
    return " ".join(words)


@lru_cache(maxsize=None)
def stable_words(name):
    """The words of `name`'s stable text, with punctuation like a lone ` - ` dropped."""
    return frozenset(w for w in (w.strip("-_,.:;*#()[]/") for w in stable_text(name).split()) if w)


def name_matches(match, name):
    """True if `match` is in `name`, or every word of it is, in any order.

    Word order is ignored because banks reword a payment while it is pending: Truist shows
    a posted Zelle as `Sasha Callaway PAYMENT ID BBT433922877 ZELLE PAYMENT TO` but the
    pending one as `ZELLE PAYMENT TO - Sasha Callaway - PAYMENT ID BBT441316856`. Words
    holding digits (per-payment IDs) are ignored on both sides.
    """
    if match.lower() in name.lower():
        return True
    wanted = stable_words(match)
    return bool(wanted) and wanted <= stable_words(name)


def classify(txn, rules, overrides=None):
    """Returns (kind, primary, detailed) where kind is income, spending or transfer.
    A category set on this one transaction wins over rules."""
    primary, detailed = txn["primary"], txn["detailed"]
    if overrides and txn["id"] in overrides:
        detailed = overrides[txn["id"]]
        primary = primary_of(detailed)
    else:
        for rule in rules:
            if name_matches(rule["match"], txn["name"]):
                detailed = rule["category"]
                primary = primary_of(detailed)
                break
    cats = {primary, detailed}
    if detailed in PEER_PAYMENT_CATEGORIES:
        return "spending", primary, detailed
    if cats & TRANSFER_CATEGORIES:
        return "transfer", primary, detailed
    if cats & INCOME_CATEGORIES:
        return "income", primary, detailed
    return "spending", primary, detailed


def household_transfers(txns):
    """Ids of payments one of you sent the other, found as matching pairs.

    A Zelle from Owen to Jess shows up twice: money out on Owen's account and money in on
    Jess's. Counted as peer payments, it would be Owen's spending and Jess's money back --
    a wash for the two of you together, but wrong for each person's savings and for the
    goal split. A pair is an outgoing and an incoming peer payment of the same amount, on
    different people's accounts, within a few days, where at least one side names the
    other person ("Jessica PAYMENT ID ..." on Owen's side). Needing both the pair and the
    name keeps out coincidences: Jess paying $1,378 rent the week Owen is paid back $1,378
    by a friend matches on amount and dates, but neither side names the other.
    """
    def names(t, person):
        return any(w.startswith(person.lower()) for w in stable_text(t["name"]).split())

    peer = [t for t in txns if t["detailed"] in PEER_PAYMENT_CATEGORIES and not t["pending"]]
    incoming = [t for t in peer if t["amount"] < 0]
    used = set()
    for out in (t for t in peer if t["amount"] > 0):
        match = next((t for t in incoming if t["id"] not in used and t["person"] != out["person"]
                      and abs(t["amount"] + out["amount"]) < 0.005 and abs((t["day"] - out["day"]).days) <= 3
                      and (names(out, t["person"]) or names(t, out["person"]))), None)
        if match:
            used |= {out["id"], match["id"]}
    return used


def apply_offsets(txns, offsets):
    """Folds money back into the spending it pays for, in place.

    Buying dinner for four and being paid back by three of them is one $120 charge and
    three Venmo credits. Counted separately they are $120 of spending and $90 of "money
    back", which nets out for the month but reads as a dinner nobody can afford. Assigning
    each credit to the charge instead subtracts it there: the dinner becomes $30, and the
    credits stop counting on their own (kind "transfer", like any money that only moves).

    `offsets` maps a reimbursement's transaction id to the id of the spending it pays for.
    Returns the list of ids that were folded away, which the transaction list hides.
    """
    by_id = {t["id"]: n for n, t in enumerate(txns)}
    folded = {}
    for child_id, target_id in (offsets or {}).items():
        child_id, target_id = str(child_id), str(target_id)
        # A missing id is normal: the payment may be outside the history Plaid shares.
        if child_id not in by_id or target_id not in by_id or child_id == target_id:
            continue
        child = txns[by_id[child_id]] = {**txns[by_id[child_id]], "kind": "transfer", "offset_to": target_id}
        folded.setdefault(target_id, []).append(child)
    for target_id, children in folded.items():
        t = txns[by_id[target_id]]
        # Plaid amounts are positive for money out, so adding a credit's negative amount
        # subtracts it. Works the same for a refund posted to the card it was bought on.
        txns[by_id[target_id]] = {
            **t,
            "gross": t["amount"],
            "amount": round(t["amount"] + sum(c["amount"] for c in children), 2),
            "offsets": sorted(children, key=lambda c: c["date"]),
        }
    return {c["id"] for cs in folded.values() for c in cs}


def recategorized(txn, category):
    """`txn` with `category` forced onto it, and kind re-derived to match.

    Re-deriving matters: filing a Zelle rent payment under RENT_AND_UTILITIES has to keep it
    counting as spending, while filing something under IGNORE has to stop it counting at all.
    """
    kind, primary, detailed = classify({**txn, "primary": primary_of(category), "detailed": category}, [])
    return {**txn, "kind": kind, "primary": primary, "detailed": detailed}


def month_index(d):
    return d.year * 12 + d.month - 1


def add_months(d, n):
    """First day of the month n months from d's month."""
    i = month_index(d) + n
    return date(i // 12, i % 12 + 1, 1)


def month_end(d):
    return add_months(d, 1) - timedelta(days=1)


def booked_day(day, month):
    """Which day a transaction counts on: its own, or the same day-of-month in `month`.

    Rent paid on the 1st covers the month it lands in, but rent paid on the 30th covers the
    next one, so a calendar month can hold two rents or none. Moving a payment's booked day
    puts it in the month it belongs to, without touching the date it actually cleared --
    balances and recurring schedules still follow the real date.
    """
    if not month:
        return day
    try:
        target = date(int(str(month)[:4]), int(str(month)[5:7]), 1)
    except (ValueError, IndexError):
        return day  # A hand-edited budget.yaml shouldn't break the dashboard.
    return target.replace(day=min(day.day, month_end(target).day))


def month_overlaps(start, end):
    """Yields (month_start, fraction of that month covered by start..end)."""
    m = start.replace(day=1)
    while m <= end:
        lo, hi = max(start, m), min(end, month_end(m))
        yield m, ((hi - lo).days + 1) / month_end(m).day
        m = add_months(m, 1)


def resolve_window(range_name, track_start, today):
    """Turns a preset name into (start, end). Windows including this month run to its end."""
    this_month = today.replace(day=1)
    end = month_end(today)
    if range_name == "last_month":
        start = add_months(this_month, -1)
        return start, month_end(start)
    if range_name == "last_3":
        return add_months(this_month, -2), end
    if range_name == "last_6":
        return add_months(this_month, -5), end
    if range_name == "this_year":
        return date(today.year, 1, 1), end
    if range_name == "since_start":
        return track_start, end
    return this_month, end


def window_label(start, end):
    if start.day == 1 and end == month_end(start):
        return start.strftime("%B %Y")
    left = start.strftime("%b %-d") + (start.strftime(", %Y") if start.year != end.year else "")
    return f"{left} – {end.strftime('%b %-d, %Y')}"


def bucket_limits(bucket, people):
    """Per-person limits. Older configs had one `limit` (optionally for one `person`)."""
    if "limits" in bucket:
        return {p: float((bucket["limits"] or {}).get(p) or 0) for p in people}
    if bucket.get("person"):
        return {p: float(bucket["limit"]) if p == bucket["person"] else 0 for p in people}
    return {p: float(bucket.get("limit") or 0) for p in people}


def build_dashboard(items, cache, cfg, people, start=None, end=None, today=None, view_start=None, view_end=None, view_person=None):
    """Savings, goals, buckets and recurring use start..end; spending by category and the
    transaction list use view_start..view_end (defaults to the same window)."""
    today = today or date.today()
    track_start = cfg.get("start") or today.replace(day=1)
    start = start or today.replace(day=1)
    end = end or month_end(today)
    as_of = min(end, today)
    view_start, view_end = view_start or start, view_end or end
    week_start = today - timedelta(days=today.weekday())
    rules = cfg.get("rules") or []
    overrides = cfg.get("overrides") or {}
    counted_in = cfg.get("counted_in") or {}
    offsets = cfg.get("offsets") or {}
    names = cfg.get("names") or {}
    goals = sorted(cfg.get("goals") or [], key=lambda g: g["by"])

    accounts, txns, warnings, notes, cards = [], [], [], [], []
    entries = [(item, cache.get("items", {}).get(item["item_id"], {})) for item in items]
    for item, entry in entries:
        if entry.get("error"):
            warnings.append(f"{item['institution']} ({item['person']}): {entry['error']['message']}")
        if item["kind"] == "bank" and entry.get("status") == "NOT_READY":
            warnings.append(f"{item['institution']} ({item['person']}): Plaid is still pulling transaction history.")
        item_accounts = entry.get("accounts", [])
        for a in item_accounts:
            accounts.append({**a, "person": item["person"], "institution": item["institution"]})
        # Card issuers often share less history than banks; note where each card's purchases begin.
        credit_ids = {a["id"] for a in item_accounts if a["type"] == "credit"}
        if credit_ids:
            dates = [t["date"] for t in entry.get("transactions", {}).values() if t["account_id"] in credit_ids]
            cards.append({"key": card_key(item["institution"]), "person": item["person"],
                          "institution": item["institution"], "history_start": min(dates) if dates else None})
    depository = {a["id"] for a in accounts if a["type"] == "depository"}

    def card_purchases_visible(t, person):
        matched = [c for c in cards if c["key"] in t["name"].lower()]
        card = next((c for c in matched if c["person"] == person), matched[0] if matched else None)
        return bool(card and card["history_start"] and t["date"] >= card["history_start"])

    for item, entry in entries:
        for t in entry.get("transactions", {}).values():
            kind, primary, detailed = classify(t, rules, overrides)
            if detailed == CARD_PAYMENT and t["account_id"] in depository and not card_purchases_visible(t, item["person"]):
                # The purchases this payment covers aren't visible, so the payment stands in for them.
                kind, primary, detailed = "spending", CARD_NO_DETAIL, CARD_NO_DETAIL
            txns.append({**t, "person": item["person"], "kind": kind, "primary": primary, "detailed": detailed,
                         "day": (day := date.fromisoformat(t["date"])),
                         "book_day": booked_day(day, counted_in.get(t["id"]))})

    # Money moved between the two of you is a transfer, not spending. Only payments still
    # filed as peer payments are paired, so a category set by a rule or override wins.
    household = household_transfers(txns)
    for n, t in enumerate(txns):
        if t["id"] in household:
            txns[n] = {**t, "kind": "transfer", "between_people": True}

    # Tracked recurring payments, matched once here so every later step agrees on which
    # transaction belongs to which item. A payment matches on name, amount and payer, so an
    # item's `category` is a sharper statement than a `rules` entry, which only sees the
    # name -- it wins over one. A category set on a single transaction still beats both.
    import recurring  # Imported here: recurring imports helpers from this module.
    recurring_items = cfg.get("recurring") or []
    recurring_paid = [recurring.matching(item, txns) for item in recurring_items]
    by_id = {t["id"]: n for n, t in enumerate(txns)}
    for item, paid in zip(recurring_items, recurring_paid):
        if not item.get("category"):
            continue
        for t in paid:
            if t["id"] not in overrides:
                txns[by_id[t["id"]]] = recategorized(t, item["category"])
    # Re-read the matches from `txns`, so the status rows below describe the recategorized
    # transactions rather than the copies made before the category was applied.
    recurring_paid = [[txns[by_id[t["id"]]] for t in paid] for paid in recurring_paid]

    # A tracked item that says it gets paid back folds its repayments in on its own, so a
    # half-share of the gym bill doesn't have to be assigned by hand every month. An entry
    # in `offsets` always wins, including the `no` that unfolding an automatic one writes.
    auto_offsets, item_credits = {}, []
    for item, paid in zip(recurring_items, recurring_paid):
        spec = recurring.paid_back_spec(item)
        credits = recurring.matching_credits(spec, txns) if spec else []
        pairs = recurring.pair_credits(paid, credits, item.get("frequency", "monthly")) if spec else {}
        pairs = {k: v for k, v in pairs.items() if k not in offsets}
        auto_offsets.update(pairs)
        item_credits.append([c for c in credits if c["id"] in pairs])

    # Money back assigned to the spending it pays for, folded in before anything is summed,
    # so savings, buckets, categories and history all see the net amount.
    folded = apply_offsets(txns, {**auto_offsets, **{k: v for k, v in offsets.items() if v}})
    automatic = set(auto_offsets)
    recurring_paid = [[txns[by_id[t["id"]]] for t in paid] for paid in recurring_paid]

    # Every savings figure for this month is projected: saved so far, less tracked bills
    # still due before the month ends, plus tracked pay still coming. The headline, goals,
    # surplus and history all use it, so they never disagree. At the start of the month it
    # can look like the goals are already met; each purchase then eats the surplus, and
    # after that the goals.
    this_month = today.replace(day=1)
    month_due = [recurring.item_status(i, paid, people, today, month_end(today), credits)
                 for i, paid, credits in zip(recurring_items, recurring_paid, item_credits)]
    bills_to_come = {p: sum(r["upcoming_total"] for r in month_due if r["person"] == p and not r["income"]) for p in people}
    pay_to_come = {p: sum(r["upcoming_total"] for r in month_due if r["person"] == p and r["income"]) for p in people}
    to_come = {p: pay_to_come[p] - bills_to_come[p] for p in people}

    for c in cards:
        if c["history_start"] and view_start < date.fromisoformat(c["history_start"]):
            notes.append(
                f"{c['institution']} ({c['person']}) shares card purchases from "
                f"{date.fromisoformat(c['history_start']).strftime('%b %-d, %Y')}. Before that, card payments count "
                f"as spending instead."
            )

    def between(lo, hi):
        return [t for t in txns if lo <= t["book_day"] <= hi]

    def matches(t, bucket):
        return t["kind"] == "spending" and bool({t["primary"], t["detailed"]} & set(bucket["categories"]))

    def net(ts):
        income = sum(-t["amount"] for t in ts if t["kind"] == "income")
        spending = sum(t["amount"] for t in ts if t["kind"] == "spending")
        return income, spending

    def saved_between(lo, hi, person):
        income, spending = net([t for t in between(lo, hi) if t["person"] == person])
        return income - spending

    # Each person's share of every goal follows their share of recent income.
    recent = between(as_of - timedelta(days=SHARE_DAYS), as_of)
    incomes = {p: max(0, net([t for t in recent if t["person"] == p])[0]) for p in people}
    total_income = sum(incomes.values())
    shares = {p: incomes[p] / total_income if total_income else 1 / len(people) for p in people}
    # A split chosen in Settings (percentages) replaces the income-based one.
    manual = cfg.get("split") or {}
    manual_split = bool(manual) and all(p in manual for p in people)
    if manual_split:
        shares = {p: float(manual[p]) / 100 for p in people}

    def goals_for(person):
        return [{**g, "target": g["target"] * shares[person]} for g in goals]

    def monthly_amounts(mine, saved, m):
        """Each goal's amount for month m: what it still needs, spread over the months left."""
        return {g["name"]: max(0, g["target"] - saved[g["name"]]) / max(1, month_index(g["by"]) - month_index(m))
                for g in mine}

    def simulate(person):
        """Month by month from tracking start: each month's savings fill the goals' monthly
        amounts, nearest deadline first, and anything beyond that is surplus. A month where
        spending beats income draws the surplus down; goals never go backwards."""
        mine = goals_for(person)
        saved = {g["name"]: 0.0 for g in mine}
        surplus, months = 0.0, {}
        m = track_start.replace(day=1)
        while m <= as_of:
            amounts = monthly_amounts(mine, saved, m)
            month_saved = saved_between(max(m, track_start), min(month_end(m), as_of), person)
            if m == this_month:
                month_saved += to_come[person]
            left, funded = max(0, month_saved), {}
            for g in mine:  # Already sorted by deadline.
                funded[g["name"]] = min(left, amounts[g["name"]])
                saved[g["name"]] += funded[g["name"]]
                left -= funded[g["name"]]
            surplus += left if month_saved > 0 else month_saved
            months[m] = {"amounts": amounts, "funded": funded, "saved": dict(saved), "surplus": surplus}
            m = add_months(m, 1)
        return mine, saved, surplus, months

    sims = {p: simulate(p) for p in people}
    target_start = max(start, track_start)

    def period_progress(person, name):
        """(funded, monthly amounts) for one goal over the window's months, prorated for partial months."""
        mine, saved, _, months = sims[person]
        funded = amount = 0.0
        for m, frac in month_overlaps(target_start, end) if target_start <= end else []:
            if m in months:
                funded += months[m]["funded"][name] * frac
                amount += months[m]["amounts"][name] * frac
            else:
                amount += monthly_amounts(mine, saved, m)[name] * frac
        return funded, amount

    def needed_for_month(m, person):
        """What this person needed to save in month m (based on progress before that month)."""
        mine, saved, _, months = sims[person]
        amounts = months[m]["amounts"] if m in months else monthly_amounts(mine, saved, m)
        return sum(amounts.values())

    window = between(start, end)

    def history():
        """Each month's savings, savings target and spending by category per person, for the
        Analytics page's charts.

        Runs from the first full month of data -- a month the bank history starts partway
        through would read as a month of near-zero income -- through this month, which is
        marked partial since it's still underway. Months before tracking started have no
        target, the same as everywhere else, but their savings are still shown.
        """
        first = min((t["book_day"] for t in txns), default=as_of)
        m = first if first.day == 1 else add_months(first.replace(day=1), 1)
        track_month = track_start.replace(day=1)
        rows = []
        while m <= as_of:
            tracked_month = m >= track_month
            lo, hi = max(m, track_start) if tracked_month else m, min(month_end(m), as_of)
            row = {"month": m.isoformat(), "partial": hi < month_end(m), "projected": m == this_month, "people": {}}
            for person in people:
                mine = [t for t in between(lo, hi) if t["person"] == person]
                income, spending = net(mine)
                if m == this_month:  # Projected, like everywhere else.
                    income, spending = income + pay_to_come[person], spending + bills_to_come[person]
                categories = {}
                for t in mine:
                    if t["kind"] == "spending":
                        categories[t["primary"]] = categories.get(t["primary"], 0) + t["amount"]
                row["people"][person] = {"income": income, "spending": spending, "saved": income - spending,
                                         "target": needed_for_month(m, person) if tracked_month else None,
                                         "categories": categories}
            rows.append(row)
            m = add_months(m, 1)
        return rows

    # Recurring payments still to come before the window ends (only when the window includes today).
    in_window = start <= today <= end
    horizon = end if in_window else today - timedelta(days=1)
    tracked = [recurring.item_status(i, paid, people, today, horizon, credits)
               for i, paid, credits in zip(recurring_items, recurring_paid, item_credits)]
    # Repayments that keep arriving after a tracked item's payments but aren't described
    # on it yet, offered on the page as "half of this comes back -- track it?".
    spoken_for = set(folded) | {str(k) for k in offsets} | {t["id"] for paid in recurring_paid for t in paid}
    for item, paid, status in zip(recurring_items, recurring_paid, tracked):
        status["paid_back_suggestion"] = recurring.detect_paid_back(item, paid, txns, spoken_for)

    # An item's category describes the payments still to come as well as the ones already
    # made, so a projected payment lands in the same bucket the real one will.
    for item, status in zip(recurring_items, tracked):
        if item.get("category"):
            status["detailed"] = item["category"]
            status["primary"] = primary_of(item["category"])
            status["category_label"] = detail_label(item["category"])
    # Bills still due come off projected savings; salary still due (a recurring item marked
    # `income`) is added. One-off income -- a gift, a bonus -- is never projected.
    # A window that has already ended has nothing left to come: its projection is what was saved.
    upcoming_for = {p: sum(r["upcoming_total"] for r in tracked if r["person"] == p and not r["income"])
                    if in_window else 0 for p in people}
    income_due_for = {p: sum(r["upcoming_total"] for r in tracked if r["person"] == p and r["income"])
                      if in_window else 0 for p in people}
    recurring_ids = {t["id"]: i["name"] for i, paid in zip(recurring_items, recurring_paid) for t in paid}

    def shown(t):
        """What to call a transaction on screen, and where that name came from.

        Bank descriptions are written for a statement, not a person: rent over Zelle reads
        "Sasha PAYMENT ID BBT433922877 ZELLE PAYMENT TO". A name typed in by hand wins; a
        payment matched to a tracked recurring item takes that item's name; otherwise the
        bank's own text stands. The original is kept alongside, since rules and recurring
        matching are written against it.
        """
        if names.get(t["id"]):
            return str(names[t["id"]]), "custom"
        if recurring_ids.get(t["id"]):
            return recurring_ids[t["id"]], "recurring"
        return t["name"], None

    # Savings target for the window: each month's target, prorated for partial months.
    # Months before tracking started have no target.
    people_stats = []
    for person in people:
        income, spending = net([t for t in window if t["person"] == person])
        target = sum(needed_for_month(m, person) * frac for m, frac in month_overlaps(target_start, end)) \
            if target_start <= end else 0
        projected = income - spending - upcoming_for[person] + income_due_for[person]
        people_stats.append({"name": person, "income": income, "spending": spending,
                             "saved": income - spending, "target": target, "share": shares[person],
                             "upcoming": upcoming_for[person], "income_due": income_due_for[person],
                             "projected": projected,
                             # What can still be spent this month, beyond the bills already counted,
                             # and still hit the savings target. Negative: short even with no more spending.
                             "disposable": projected - target})
    income, spending = net(window)

    # Goals as they stood at the end of the window, filled separately from each person's savings.
    as_of_month = as_of.replace(day=1)
    goal_rows = []
    for g in goals:
        months_left = max(1, month_index(g["by"]) - month_index(as_of))
        rows = []
        for person in people:
            mine, saved, _, months = sims[person]
            target = g["target"] * shares[person]
            period_funded, period_amount = period_progress(person, g["name"])
            rows.append({
                "period_funded": period_funded,
                "period_amount": period_amount,
                "name": person,
                "target": target,
                "saved": saved[g["name"]],
                # Fixed at the start of the month, so it doesn't drift as the month goes on.
                "monthly_needed": (months[as_of_month]["amounts"] if as_of_month in months
                                   else monthly_amounts(mine, saved, as_of_month))[g["name"]],
            })
        goal_rows.append({
            "name": g["name"],
            "target": g["target"],
            "by": g["by"].isoformat(),
            "months_left": months_left,
            "saved": sum(r["saved"] for r in rows),
            "monthly_needed": sum(r["monthly_needed"] for r in rows),
            # This window's contributions vs. the goal's monthly amounts over the same months.
            "period_funded": sum(r["period_funded"] for r in rows),
            "period_amount": sum(r["period_amount"] for r in rows),
            "people": rows,
        })

    # Bucket limits scale with the window: monthly limits by months covered, weekly by days / 7.
    months_covered = sum(frac for _, frac in month_overlaps(start, end))
    buckets = []
    for b in cfg.get("buckets") or []:
        weekly = b.get("period") == "weekly"
        scale = ((end - start).days + 1) / 7 if weekly else months_covered
        rows = []
        for person, limit in bucket_limits(b, people).items():
            if limit <= 0:
                continue  # This bucket doesn't apply to them.
            mine = [t for t in window if t["person"] == person and matches(t, b)]
            row = {"name": person, "base_limit": limit, "limit": limit * scale, "spent": sum(t["amount"] for t in mine),
                   # Recurring payments in this bucket's categories that are still due this period.
                   "upcoming": sum(r["upcoming_total"] for r in tracked if r["person"] == person and not r["income"]
                                   and {r["primary"], r["detailed"]} & set(b["categories"]))}
            if in_window and weekly:
                row["this_week"] = sum(t["amount"] for t in mine if t["book_day"] >= week_start)
            rows.append(row)
        bucket = {"name": b["name"], "period": "weekly" if weekly else "monthly", "people": rows}
        if in_window:
            bucket["resets"] = (week_start + timedelta(days=7) if weekly else add_months(today, 1)).isoformat()
        buckets.append(bucket)

    view = [t for t in between(view_start, view_end) if not view_person or t["person"] == view_person]
    by_category = {}
    for t in view:
        if t["kind"] == "spending":
            by_category[t["primary"]] = by_category.get(t["primary"], 0) + t["amount"]
    # For the buckets' caveat, so it follows the savings window rather than the view.
    no_detail = sum(t["amount"] for t in window if t["kind"] == "spending" and t["detailed"] == CARD_NO_DETAIL)

    def bucket_for(t):
        return next((b["name"] for b in cfg.get("buckets") or []
                     if matches(t, b) and bucket_limits(b, people)[t["person"]] > 0), None) if t["person"] in people else None

    return {
        "today": today.isoformat(),
        "track_start": track_start.isoformat(),
        "view": {
            "start": view_start.isoformat(),
            "end": view_end.isoformat(),
            "label": window_label(view_start, view_end),
        },
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "as_of": as_of.isoformat(),
            "label": window_label(start, end),
            "is_month": start.day == 1 and end == month_end(start),
            "past": end < today,
        },
        "synced_at": cache.get("synced_at"),
        "warnings": warnings,
        "notes": notes,
        "has_items": bool(items),
        "people": people_stats,
        "savings": {
            "income": income,
            "spending": spending,
            "saved": income - spending,
            "target": sum(p["target"] for p in people_stats),
            "upcoming": sum(upcoming_for.values()),
            "income_due": sum(income_due_for.values()),
            "projected": income - spending - sum(upcoming_for.values()) + sum(income_due_for.values()),
            "saved_total": sum(saved_between(track_start, as_of, p) + (to_come[p] if as_of >= this_month else 0)
                               for p in people),
            # Saved beyond the goals' monthly amounts (negative if spending outran income).
            "surplus": {p: sims[p][2] for p in people},
        },
        "history": (monthly := history()),
        "category_labels": {c: pretty(c) for r in monthly for v in r["people"].values() for c in v["categories"]},
        "share_days": SHARE_DAYS,
        "manual_split": manual_split,
        "recurring": {
            "items": sorted(tracked, key=lambda r: r["next_due"] or "9999"),
            "suggestions": recurring.detect(txns, set(recurring_ids), set(cfg.get("dismissed_recurring") or []), today)
            if in_window else [],
            "upcoming_total": sum(upcoming_for.values()),
            "income_due_total": sum(income_due_for.values()),
            "horizon": end.isoformat() if in_window else None,
        },
        "goals": goal_rows,
        "buckets": buckets,
        # Spending that can't be assigned to a bucket because its purchases aren't visible.
        "no_detail_spending": no_detail,
        # Every category, including net money back, so the list sums to total spending.
        "categories": sorted(
            [{"code": c, "name": pretty(c), "amount": v, "no_detail": c == CARD_NO_DETAIL}
             for c, v in by_category.items() if round(v, 2) != 0],
            key=lambda c: -c["amount"],
        ),
        "transactions": [
            {
                "id": t["id"],
                "date": t["date"],
                "person": t["person"],
                "name": t["name"],  # The bank's own text; rules and recurring match on it.
                "label": shown(t)[0],
                "renamed": shown(t)[1],
                "category": pretty(t["detailed"][len(t["primary"]) + 1:] if t["detailed"].startswith(t["primary"] + "_") else t["detailed"]),
                "primary": t["primary"],
                "primary_label": pretty(t["primary"]),
                "detailed": t["detailed"],
                "kind": t["kind"],
                "between_people": t.get("between_people", False),
                "counted_in": t["book_day"].strftime("%Y-%m") if t["book_day"] != t["day"] else None,
                "bucket": bucket_for(t),
                "amount": t["amount"],
                "pending": t["pending"],
                "no_detail": t["detailed"] == CARD_NO_DETAIL,
                "recurring": recurring_ids.get(t["id"]),
                "overridden": t["id"] in overrides,
                # Reimbursements folded into this one. `gross` is what it cost before them,
                # and `settled` means they cancelled it out, so the list can hide it.
                "gross": t.get("gross"),
                "settled": "gross" in t and abs(t["amount"]) < 0.005,
                "offsets": [{"id": c["id"], "date": c["date"], "person": c["person"],
                             "name": c["name"], "label": shown(c)[0], "amount": c["amount"],
                             "auto": c["id"] in automatic}
                            for c in t.get("offsets", [])],
            }
            for t in sorted(view, key=lambda t: t["date"], reverse=True)
            if t["id"] not in folded
        ],
        # Spending the last few months can be folded into, so a reimbursement that arrives
        # in November can still be assigned to October's dinner.
        "offset_targets": [
            {"id": t["id"], "date": t["date"], "person": t["person"], "name": t["name"],
             "label": shown(t)[0], "amount": t["amount"], "gross": t.get("gross")}
            for t in sorted(txns, key=lambda t: t["date"], reverse=True)
            if t["kind"] == "spending" and t["id"] not in folded
            and t["day"] >= as_of - timedelta(days=OFFSET_TARGET_DAYS)
        ],
    }
