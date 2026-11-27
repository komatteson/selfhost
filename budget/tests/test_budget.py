"""Tests for budget classification. Run with `PYTHONPATH=src python3 tests/test_budget.py`."""

from datetime import date

import budget

PEER_OUT, PEER_IN = "TRANSFER_OUT_TRANSFER_OUT_FROM_APPS", "TRANSFER_IN_TRANSFER_IN_FROM_APPS"


def txn(day, amount, name, person, detailed, id):
    return {"id": id, "date": day, "day": date.fromisoformat(day), "amount": amount, "name": name,
            "person": person, "primary": budget.primary_of(detailed), "detailed": detailed, "pending": False}


def check(label, got, want):
    assert got == want, f"{label}: expected {want!r}, got {got!r}"
    print(f"  ok  {label}")


def test_rules_ignore_per_payment_references():
    rules = [{"match": "Sasha PAYMENT ID JPM99cz220tf ZELLE PAYMENT FROM", "category": "PERSONAL_CARE"}]
    later = txn("2026-11-07", -40, "Sasha PAYMENT ID JPM11aa111aa ZELLE PAYMENT FROM", "Owen", PEER_IN, "a")
    check("rule matches a later payment", budget.classify(later, rules)[2], "PERSONAL_CARE")
    other = txn("2026-11-07", -40, "Summer Hoss PAYMENT ID JPM11aa111aa ZELLE PAYMENT FROM", "Owen", PEER_IN, "b")
    check("rule leaves other payees alone", budget.classify(other, rules)[2], PEER_IN)


def test_household_transfers_pair_both_sides():
    txns = [
        txn("2025-08-18", 1378.0, "Jessica PAYMENT ID BBT328758669 ZELLE PAYMENT TO", "Owen", PEER_OUT, "out"),
        txn("2025-08-19", -1378.0, "Owen Matteson PAYMENT ID BBT328758669 ZELLE PAYMENT FROM", "Jess", PEER_IN, "in"),
        # Same amount, but to someone else: rent to the landlord is real spending.
        txn("2025-08-18", 1378.0, "Sasha PAYMENT ID BBT328758670 ZELLE PAYMENT TO", "Jess", PEER_OUT, "rent"),
        # Same person on both sides isn't a payment between the two of you.
        txn("2025-08-20", -1378.0, "Refund PAYMENT ID BBT1 ZELLE PAYMENT FROM", "Owen", PEER_IN, "self"),
    ]
    check("pair found", budget.household_transfers(txns), {"out", "in"})
    far = [{**txns[0]}, {**txns[1], "day": date(2025, 8, 30)}]
    check("too far apart", budget.household_transfers(far), set())


def test_offsets_fold_money_back_into_spending():
    txns = [
        txn("2026-11-02", 120.0, "SOME RESTAURANT", "Owen", "FOOD_AND_DRINK_RESTAURANT", "dinner"),
        txn("2026-11-04", -40.0, "Sasha ZELLE PAYMENT FROM", "Owen", PEER_IN, "back1"),
        txn("2026-11-05", -40.0, "Dana ZELLE PAYMENT FROM", "Owen", PEER_IN, "back2"),
        txn("2026-11-06", -15.0, "Someone else", "Owen", PEER_IN, "unrelated"),
    ]
    for t in txns:
        t["kind"] = "income" if t["amount"] < 0 else "spending"
    folded = budget.apply_offsets(txns, {"back1": "dinner", "back2": "dinner", "ghost": "dinner"})
    check("folded ids", folded, {"back1", "back2"})
    check("dinner net", txns[0]["amount"], 40.0)
    check("dinner gross kept", txns[0]["gross"], 120.0)
    check("children listed", [c["id"] for c in txns[0]["offsets"]], ["back1", "back2"])
    check("child stops counting", [t["kind"] for t in txns[1:3]], ["transfer", "transfer"])
    check("unrelated untouched", txns[3]["kind"], "income")
    check("no fold leaves no gross", "gross" in txns[3], False)
    # Full reimbursement nets to zero, which the dashboard reports as settled.
    one = [txn("2026-11-02", 50.0, "TICKETS", "Owen", "ENTERTAINMENT", "t"),
           txn("2026-11-03", -50.0, "Paid back", "Owen", PEER_IN, "b")]
    for t in one:
        t["kind"] = "income" if t["amount"] < 0 else "spending"
    budget.apply_offsets(one, {"b": "t"})
    check("settles to zero", one[0]["amount"], 0.0)


for name, fn in sorted((n, f) for n, f in vars().copy().items() if n.startswith("test_")):
    print(name)
    fn()
print("\nAll tests passed.")
