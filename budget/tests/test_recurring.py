"""Tests for recurring payment matching. Run with `PYTHONPATH=src python3 tests/test_recurring.py`."""

from datetime import date

import recurring

TODAY = date(2026, 11, 1)


def txn(day, amount, name, person="Jess", id=None, counted_in=None):
    # `book_day` is the day a transaction counts on; it only differs from `day` when the
    # payment has been moved to another month on the dashboard.
    import budget
    return {"id": id or f"{day}-{amount}", "date": day, "day": date.fromisoformat(day),
            "book_day": budget.booked_day(date.fromisoformat(day), counted_in), "amount": amount,
            "name": name, "person": person, "kind": "spending", "pending": False,
            "primary": "RENT_AND_UTILITIES", "detailed": "RENT_AND_UTILITIES_RENT"}


def zelle(day, amount, person="Jess", payee="Sasha", ref="BBT400000000", counted_in=None):
    """A Zelle payment, whose name carries a reference that differs every time."""
    return txn(day, amount, f"{payee} PAYMENT ID {ref} ZELLE PAYMENT TO", person,
               id=f"{day}-{amount}-{ref}", counted_in=counted_in)


# Rent plus a share of the utilities: monthly, never the same amount twice. Mixed in with
# one-off payments to the same person, which must not be mistaken for the bill.
RENT = [zelle("2026-06-29", 1666.67, ref="BBT402964839"), zelle("2026-07-28", 2055.66, ref="BBT410091130"),
        zelle("2026-08-31", 1608.03, ref="BBT418324262"), zelle("2026-10-01", 1505.26, ref="BBT426457262"),
        zelle("2026-10-30", 1510.92, ref="BBT433956476")]
ONE_OFFS = [zelle("2026-06-15", 300.0, ref="BBT399590092"), zelle("2026-06-30", 25.0, ref="BBT403181364"),
            zelle("2026-07-08", 53.5, ref="BBT405314475")]
ALL = RENT + ONE_OFFS


def check(label, got, want):
    assert got == want, f"{label}: expected {want!r}, got {got!r}"
    print(f"  ok  {label}")


def test_stable_text():
    check("reference dropped", recurring.stable_text("Sasha PAYMENT ID BBT433956476 ZELLE PAYMENT TO"),
          "sasha payment id zelle payment to")
    # A match copied from one month's name still finds a later month's payment.
    check("match survives a new reference",
          recurring.name_matches("Sasha PAYMENT ID BBT433956476 ZELLE PAYMENT TO",
                                 "Sasha PAYMENT ID BBT999999999 ZELLE PAYMENT TO"), True)
    # A pending Zelle is worded differently from the posted one, with the same words reordered.
    pending = "ZELLE PAYMENT TO - Sasha Callaway - PAYMENT ID BBT441316856"
    check("pending wording still matches",
          recurring.name_matches("Sasha Callaway PAYMENT ID ZELLE PAYMENT TO", pending), True)
    check("posted wording matches a match copied from a pending one",
          recurring.name_matches(pending, "Sasha Callaway PAYMENT ID BBT433922877 ZELLE PAYMENT TO"), True)
    check("any word order",
          recurring.name_matches("Callaway Sasha", "Sasha Callaway PAYMENT ID BBT433922877 ZELLE PAYMENT TO"), True)
    check("a missing word still fails",
          recurring.name_matches("Sasha Smith PAYMENT", pending), False)
    check("the other payee's pending payment matches theirs",
          recurring.name_matches("Sasha PAYMENT ID ZELLE PAYMENT TO",
                                 "ZELLE PAYMENT TO - Sasha - PAYMENT ID BBT441316857"), True)
    check("money in never matches money out",
          recurring.name_matches("Sasha Callaway PAYMENT ID ZELLE PAYMENT TO",
                                 "ZELLE PAYMENT FROM - Sasha Callaway - PAYMENT ID BBT441316858"), False)


def test_variable_matching():
    item = {"name": "Rent", "match": "Sasha PAYMENT ID ZELLE PAYMENT TO", "amount": 1510.92,
            "frequency": "monthly", "person": "Jess", "variable": True}
    matched = recurring.matching(item, ALL)
    check("every month of the bill matches", [t["amount"] for t in matched], [t["amount"] for t in RENT])

    # A fixed payment keeps a tight window, so the months furthest from the configured
    # amount drop out -- which is why a bill that moves has to be marked variable.
    fixed = {**item, "variable": False}
    check("fixed window stays tight", [t["amount"] for t in recurring.matching(fixed, ALL)],
          [1608.03, 1505.26, 1510.92])


def test_expected_amount_follows_recent_payments():
    item = {"name": "Rent", "match": "Sasha PAYMENT ID ZELLE PAYMENT TO", "amount": 1510.92,
            "frequency": "monthly", "person": "Jess", "variable": True}
    status = recurring.item_status(item, recurring.matching(item, ALL), ["Jess"], TODAY, date(2026, 11, 30))
    # Projected at the recent median, not at the configured amount or an old outlier.
    check("projects the recent median", status["amount"], 1510.92)
    check("counts every payment", status["times_paid"], 5)
    check("range shown", (status["recent_low"], status["recent_high"]), (1505.26, 1608.03))
    check("next due", status["next_due"], "2026-11-30")


def test_payment_a_few_days_early_settles_the_cycle():
    """Rent due the 31st and paid the 30th is paid: the next one is a month later."""
    item = {"name": "Rent", "match": "Sasha PAYMENT ID ZELLE PAYMENT TO", "amount": 1510.92,
            "frequency": "monthly", "person": "Jess", "variable": True, "next": date(2026, 10, 31)}
    status = recurring.item_status(item, recurring.matching(item, ALL), ["Jess"], TODAY, date(2026, 11, 30))
    check("not overdue", status["overdue"], False)
    check("projected once, not twice", status["upcoming"], ["2026-11-30"])
    check("projected total", round(status["upcoming_total"], 2), 1510.92)

    # A payment older than the configured date's own cycle leaves that date still due.
    stale = {**item, "next": date(2026, 12, 31)}
    check("configured date still stands",
          recurring.item_status(stale, recurring.matching(stale, ALL), ["Jess"], TODAY,
                                date(2027, 1, 5))["next_due"], "2026-12-31")


def test_detects_a_variable_bill_among_one_offs():
    found = recurring.detect(ALL, set(), set(), TODAY)
    check("one suggestion", len(found), 1)
    sg = found[0]
    check("flagged variable", sg["variable"], True)
    check("the bill, not the one-offs", sg["times_paid"], 5)
    check("monthly", sg["frequency"], "monthly")
    # The suggested match must not pin to a single payment's reference.
    check("match has no reference", any(c.isdigit() for c in sg["match"]), False)
    check("match finds later payments",
          recurring.name_matches(sg["match"], "Sasha PAYMENT ID BBT999999999 ZELLE PAYMENT TO"), True)


def test_category_is_applied_to_matched_payments():
    """A category on the item files every payment it matches, including future months."""
    import budget
    item = {"name": "Rent", "match": "Sasha PAYMENT ID ZELLE PAYMENT TO", "amount": 1510.92,
            "frequency": "monthly", "person": "Jess", "variable": True,
            "category": "RENT_AND_UTILITIES_RENT"}
    # Plaid files a Zelle rent payment as a transfer between people, not as rent.
    raw = [{**t, "primary": "TRANSFER_OUT", "detailed": "TRANSFER_OUT_TRANSFER_OUT_FROM_APPS"} for t in ALL]
    matched = recurring.matching(item, raw)
    check("matches the bill", len(matched), 5)

    filed = [budget.recategorized(t, item["category"]) for t in matched]
    check("filed under rent", {t["detailed"] for t in filed}, {"RENT_AND_UTILITIES_RENT"})
    check("primary follows", {t["primary"] for t in filed}, {"RENT_AND_UTILITIES"})
    # Still spending: recategorising must not drop the payment out of the budget.
    check("still spending", {t["kind"] for t in filed}, {"spending"})

    # A category of IGNORE has to stop the payment counting at all.
    ignored = [budget.recategorized(t, "IGNORE") for t in matched]
    check("ignore means transfer", {t["kind"] for t in ignored}, {"transfer"})

    # The one-off payments to the same person are untouched.
    check("one-offs not matched", {t["id"] for t in matched} & {t["id"] for t in ONE_OFFS}, set())


def test_income_items_match_paychecks():
    """A salary is tracked like a bill, but matches money coming in, compared by size."""
    pay = [{**txn(d, -3253.07, "PAYROLL Varda Space Indu x1y2 Jessica Rutledge ACH CREDIT"), "kind": "income",
            "primary": "INCOME", "detailed": "INCOME_SALARY", "id": d} for d in ("2026-10-16", "2026-10-30")]
    item = {"name": "Jess salary", "match": "PAYROLL Varda Space Indu", "amount": 3253.07,
            "frequency": "biweekly", "person": "Jess", "income": True}
    paid = recurring.matching(item, pay + ALL)
    check("matches paychecks only", [t["id"] for t in paid], ["2026-10-16", "2026-10-30"])
    status = recurring.item_status(item, paid, ["Jess"], TODAY, date(2026, 11, 30))
    check("flagged income", status["income"], True)
    check("projected by size", round(status["upcoming_total"], 2), 6506.14)
    check("next paycheck", status["upcoming"], ["2026-11-13", "2026-11-27"])
    # A bill with the same text never matches money coming in.
    check("bill ignores income", recurring.matching({**item, "income": False}, pay), [])


def test_a_payment_moved_into_a_month_is_not_projected_again():
    """Rent paid Oct 30 but counted in November settles November: don't project it twice."""
    item = {"name": "Rent", "match": "Sasha PAYMENT ID ZELLE PAYMENT TO", "amount": 1510.92,
            "frequency": "monthly", "person": "Jess", "variable": True}
    moved = [*RENT[:-1], zelle("2026-10-30", 1510.92, ref="BBT433956476", counted_in="2026-11")]
    status = recurring.item_status(item, recurring.matching(item, moved), ["Jess"], TODAY, date(2026, 11, 30))
    check("November already paid", status["upcoming"], [])
    check("nothing projected", status["upcoming_total"], 0)

    # Moving it the other way -- Oct 1 counted in September -- leaves November still to pay.
    back = [*RENT[:-2], zelle("2026-10-01", 1505.26, ref="BBT426457262", counted_in="2026-09"), RENT[-1]]
    still = recurring.item_status(item, recurring.matching(item, back), ["Jess"], TODAY, date(2026, 11, 30))
    check("November still due", still["upcoming"], ["2026-11-30"])

    # An ordinary month with two paychecks in it still gets both projected.
    pay = [{**txn(d, -3253.07, "PAYROLL Varda Space Indu x Jessica Rutledge"), "kind": "income",
            "primary": "INCOME", "detailed": "INCOME_SALARY", "id": d} for d in ("2026-10-16", "2026-10-30")]
    salary = {"name": "Pay", "match": "PAYROLL Varda Space Indu", "amount": 3253.07,
              "frequency": "biweekly", "person": "Jess", "income": True}
    both = recurring.item_status(salary, recurring.matching(salary, pay), ["Jess"], TODAY, date(2026, 11, 30))
    check("both paychecks projected", both["upcoming"], ["2026-11-13", "2026-11-27"])


def test_fixed_subscriptions_still_detected():
    subs = [txn(d, 16.67, "Lemonade Insurance", "Owen") for d in ("2026-08-15", "2026-09-15", "2026-10-15")]
    found = recurring.detect(subs, set(), set(), TODAY)
    check("detected", len(found), 1)
    check("not variable", found[0]["variable"], False)
    check("amount", found[0]["amount"], 16.67)


def test_paid_back_folds_a_friends_half_into_each_payment():
    item = {"name": "Gym", "match": "Club Studio", "amount": 298, "frequency": "monthly",
            "person": "Owen", "paid_back": {"match": "Venmo", "amount": 149}}
    charges = [txn("2026-09-07", 298.0, "Club Studio", "Owen"), txn("2026-10-07", 298.0, "Club Studio", "Owen")]
    credits = [txn("2026-09-10", -149.0, "Venmo", "Owen"),      # three days after the bill
               txn("2026-10-05", -149.0, "Venmo", "Owen"),      # two days before it
               txn("2026-10-25", -149.0, "Venmo", "Owen"),      # over half a cycle out: another month's
               txn("2026-10-08", -40.0, "Venmo", "Owen"),       # right date, wrong size
               txn("2026-10-08", -149.0, "Venmo", "Jess")]      # right date and size, wrong person
    spec = recurring.paid_back_spec(item)
    found = recurring.matching_credits(spec, charges + credits)
    check("only this friend's half", [t["id"] for t in found], [credits[0]["id"], credits[1]["id"], credits[2]["id"]])
    pairs = recurring.pair_credits(charges, found, "monthly")
    check("paired to the nearest bill", [pairs.get(c["id"]) for c in credits[:3]],
          [charges[0]["id"], charges[1]["id"], None])

    status = recurring.item_status(item, charges, ["Owen"], date(2026, 10, 20), date(2026, 11, 30), found[:2])
    check("charge unchanged", status["amount"], 298.0)
    check("net of the repayment", status["net_amount"], 149.0)
    check("only the difference is projected", status["upcoming_total"], 149.0)


def test_paid_back_is_suggested_only_for_a_steady_share():
    charges = [txn("2026-09-07", 298.0, "Club Studio", "Owen"), txn("2026-10-07", 298.0, "Club Studio", "Owen")]
    item = {"name": "Gym", "match": "Club Studio", "amount": 298, "frequency": "monthly", "person": "Owen"}

    def suggest(extra):
        return recurring.detect_paid_back(item, charges, charges + extra, set())

    repaid = [txn("2026-09-09", -149.0, "Venmo", "Owen"), txn("2026-10-09", -149.0, "Venmo", "Owen")]
    found = suggest(repaid)
    check("a friend's steady half is suggested", (found["amount"], found["times"]), (149.0, 2))
    check("once is not an arrangement", suggest(repaid[:1]), None)
    check("pennies of interest are not a repayment",
          suggest([{**t, "amount": -0.06, "name": "INTEREST PAYMENT"} for t in repaid]), None)
    pay = [{**t, "amount": -1800.0, "name": "PAYROLL", "kind": "income"} for t in repaid]
    check("a paycheck is not a repayment", suggest(pay), None)
    check("already assigned by hand is left alone",
          recurring.detect_paid_back(item, charges, charges + repaid, {t["id"] for t in repaid}), None)


def test_pending_payments_settle_their_cycle_but_are_never_suggested():
    item = {"name": "Jess salary", "match": "PAYROLL", "amount": 3253.07, "frequency": "biweekly",
            "person": "Jess", "income": True}
    def pay(day, pending=False):
        t = txn(day, -3253.07, "PAYROLL Varda Space Indu", "Jess", id=f"pay-{day}")
        return {**t, "kind": "income", "pending": pending}
    paid = [pay("2026-10-16"), pay("2026-10-30"), pay("2026-11-13", pending=True)]

    matched = recurring.matching(item, paid)
    check("a pending paycheck still counts", [t["id"] for t in matched], [t["id"] for t in paid])
    status = recurring.item_status(item, matched, ["Jess"], date(2026, 11, 14), date(2026, 11, 30))
    check("it settles its own cycle", status["last_paid"], "2026-11-13")
    check("and is flagged as not cleared", status["last_pending"], True)
    # Projected once (Nov 27), not twice: the Nov 13 paycheck already counts as earned.
    check("only the next one is projected", status["upcoming"], ["2026-11-27"])

    # Detection stays on settled money, so a pending payment and the posted one that
    # replaces it can't look like two payments a day apart.
    check("never suggested from pending", recurring.payments(paid, income=True, pending=False),
          [t for t in paid if not t["pending"]])


for name, fn in sorted((n, f) for n, f in vars().copy().items() if n.startswith("test_")):
    print(name)
    fn()
print("\nAll tests passed.")
