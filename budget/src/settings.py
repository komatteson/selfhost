"""Edits budget.yaml from the Settings page, keeping hand-written comments intact."""

from datetime import date

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

_yaml = YAML()
_yaml.preserve_quotes = True
_yaml.indent(mapping=2, sequence=4, offset=2)


class ValidationError(ValueError):
    pass


def _load(path):
    return (_yaml.load(path.read_text()) if path.exists() else None) or CommentedMap()


def _save(path, doc):
    with path.open("w") as f:
        _yaml.dump(doc, f)


def _text(value, label, errors):
    value = str(value or "").strip()
    if not value:
        errors.append(f"{label} is required")
    return value


def _amount(value, label, errors, allow_zero=False):
    try:
        number = float(value or 0) if allow_zero else float(value)
    except (TypeError, ValueError):
        number = -1
    if number < 0 or (number == 0 and not allow_zero):
        errors.append(f"{label} can't be negative" if allow_zero else f"{label} must be a positive number")
        return 0
    return int(number) if number.is_integer() else round(number, 2)


def _day(value, label, errors):
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        errors.append(f"{label} must be a date")
        return None


def _bucket(b, n, people, errors):
    label = f"Bucket {n}"
    out = CommentedMap()
    out["name"] = _text(b.get("name"), f"{label} name", errors)
    out["period"] = b.get("period") if b.get("period") in ("monthly", "weekly") else "monthly"
    # One limit per person; 0 or blank means the bucket doesn't apply to them.
    limits = CommentedMap((p, _amount((b.get("limits") or {}).get(p), f"{label} limit for {p}", errors, allow_zero=True))
                          for p in people)
    limits.fa.set_flow_style()  # limits: {Owen: 300, Jess: 200}
    if not any(limits.values()):
        errors.append(f"{label} needs a limit for at least one person")
    out["limits"] = limits
    categories = CommentedSeq(str(c) for c in b.get("categories") or [] if c)
    categories.fa.set_flow_style()  # categories: [FOOD_AND_DRINK, TRAVEL]
    if not categories:
        errors.append(f"{label} needs at least one category")
    out["categories"] = categories
    return out


def _goal(g, n, errors):
    label = f"Goal {n}"
    out = CommentedMap()
    out["name"] = _text(g.get("name"), f"{label} name", errors)
    out["target"] = _amount(g.get("target"), f"{label} target", errors)
    out["by"] = _day(g.get("by"), f"{label} deadline", errors)
    return out


def _rule(r, n, errors):
    out = CommentedMap()
    out["match"] = _text(r.get("match"), f"Rule {n} text", errors)
    out["category"] = _text(r.get("category"), f"Rule {n} category", errors)
    return out


FREQUENCIES = ("weekly", "biweekly", "monthly", "quarterly", "yearly")


def _recurring(r, n, people, errors):
    label = f"Recurring payment {n}"
    out = CommentedMap()
    out["name"] = _text(r.get("name"), f"{label} name", errors)
    out["match"] = _text(r.get("match"), f"{label} text", errors)
    out["amount"] = _amount(r.get("amount"), f"{label} amount", errors)
    # Optional: files every payment this item matches under one category, so a bill Plaid
    # files as a transfer (rent sent over Zelle) doesn't need relabelling every month.
    if r.get("category"):
        out["category"] = str(r["category"])
    out["frequency"] = r.get("frequency") if r.get("frequency") in FREQUENCIES else "monthly"
    # Bills that change size every month (rent plus a share of the utilities) match a wider
    # range of amounts, and are projected at what they recently cost rather than `amount`.
    if r.get("variable"):
        out["variable"] = True
    # Money coming in that repeats -- a salary. Its next payments add to projected savings.
    if r.get("income"):
        out["income"] = True
    # Money that comes back every time this is paid -- a friend's half of the gym bill.
    # Folded into each payment automatically, so only the difference counts as spending.
    if r.get("paid_back") and str((r["paid_back"] or {}).get("match") or "").strip():
        out["paid_back"] = _paid_back(r["paid_back"], label, errors)
    # Who pays it. Required so two people paying the same payee (e.g. both paying rent to
    # one landlord) are tracked separately instead of as one payment seen twice.
    if r.get("person") not in people:
        errors.append(f"{label} needs who pays it ({' or '.join(people)})")
    out["person"] = r.get("person")
    if r.get("next"):
        out["next"] = _day(r["next"], f"{label} next due date", errors)
    return out


def _paid_back(spec, label, errors):
    out = CommentedMap()
    out["match"] = _text(spec.get("match"), f"{label} paid-back text", errors)
    out["amount"] = _amount(spec.get("amount"), f"{label} paid-back amount", errors)
    if spec.get("person"):
        out["person"] = str(spec["person"])
    if spec.get("variable"):
        out["variable"] = True
    out.fa.set_flow_style()  # paid_back: {match: Venmo, amount: 149}
    return out


def _split(value, people, errors):
    """Percent of each goal per person, or None to split by income."""
    if not value:
        return None
    shares = CommentedMap((p, _amount((value or {}).get(p), f"Split for {p}", errors, allow_zero=True)) for p in people)
    if not errors and abs(sum(shares.values()) - 100) > 0.01:
        errors.append(f"Goal split must add up to 100% (it's {sum(shares.values()):g}%)")
    shares.fa.set_flow_style()  # split: {Owen: 60, Jess: 40}
    return shares


def _seq(items):
    seq = CommentedSeq(items)
    if not items:
        seq.fa.set_flow_style()  # writes `[]`
    return seq


def update_budget(path, data, people):
    """Replaces start, buckets, goals, rules and recurring payments with the Settings page's values."""
    errors = []
    start = _day(data.get("start"), "Start date", errors)
    buckets = [_bucket(b, i + 1, people, errors) for i, b in enumerate(data.get("buckets") or [])]
    goals = [_goal(g, i + 1, errors) for i, g in enumerate(data.get("goals") or [])]
    rules = [_rule(r, i + 1, errors) for i, r in enumerate(data.get("rules") or [])]
    recurring = [_recurring(r, i + 1, people, errors) for i, r in enumerate(data.get("recurring") or [])]
    split = _split(data.get("split"), people, errors)
    if errors:
        raise ValidationError("; ".join(errors))

    doc = _load(path)
    doc["start"] = start
    doc["buckets"] = _seq(buckets)
    doc["goals"] = _seq(goals)
    doc["rules"] = _seq(rules)
    doc["recurring"] = _seq(recurring)
    if split:
        doc["split"] = split
    else:
        doc.pop("split", None)
    _save(path, doc)


def add_rule(path, match, category):
    """Saves a relabel rule. Newest rules go first so they win over older, broader ones."""
    errors = []
    rule = _rule({"match": match, "category": category}, 1, errors)
    if errors:
        raise ValidationError("; ".join(errors))
    doc = _load(path)
    rules = [r for r in doc.get("rules") or [] if str(r["match"]).lower() != rule["match"].lower()]
    doc["rules"] = _seq([rule, *rules])
    _save(path, doc)


def set_override(path, txn_id, category):
    """Sets the category of one transaction, or clears it when category is empty."""
    if not txn_id:
        raise ValidationError("Transaction is required")
    doc = _load(path)
    overrides = doc.get("overrides") or CommentedMap()
    if category:
        overrides[str(txn_id)] = str(category)
    else:
        overrides.pop(str(txn_id), None)
    if overrides:
        doc["overrides"] = overrides
    else:
        doc.pop("overrides", None)
    _save(path, doc)


def set_counted_in(path, txn_id, month):
    """Counts one transaction in `month` ("YYYY-MM"), or back on its own date when empty."""
    if not txn_id:
        raise ValidationError("Transaction is required")
    month = str(month or "").strip()
    if month:
        try:
            date(int(month[:4]), int(month[5:7]), 1)
            if len(month) != 7 or month[4] != "-":
                raise ValueError
        except (ValueError, IndexError):
            raise ValidationError("Month must look like 2026-09")
    doc = _load(path)
    moved = doc.get("counted_in") or CommentedMap()
    if month:
        moved[str(txn_id)] = month
    else:
        moved.pop(str(txn_id), None)
    if moved:
        doc["counted_in"] = moved
    else:
        doc.pop("counted_in", None)
    _save(path, doc)


def set_name(path, txn_id, name):
    """Renames one transaction on screen, or clears the name so the bank's text comes back.

    Only the display changes: `rules` and recurring matching still read the bank's own
    description, so renaming a payment never changes what it is matched against.
    """
    if not txn_id:
        raise ValidationError("Transaction is required")
    name = str(name or "").strip()
    if len(name) > 120:
        raise ValidationError("Name is too long (120 characters max)")
    doc = _load(path)
    renamed = doc.get("names") or CommentedMap()
    if name:
        renamed[str(txn_id)] = name
    else:
        renamed.pop(str(txn_id), None)
    if renamed:
        doc["names"] = renamed
    else:
        doc.pop("names", None)
    _save(path, doc)


def set_offset(path, txn_id, target_id):
    """Folds one transaction's money back into the spending `target_id` pays for.

    An empty target unfolds it again. Chains are refused: a transaction that already has
    money folded into it can't itself be folded into something else, which keeps the
    arithmetic one level deep and the transaction list readable.
    """
    if not txn_id:
        raise ValidationError("Transaction is required")
    txn_id, target_id = str(txn_id), str(target_id or "").strip()
    doc = _load(path)
    offsets = doc.get("offsets") or CommentedMap()
    if target_id == "none":
        # Unfolding something a recurring item folded in automatically: deleting the entry
        # would let it come straight back, so `no` records that it stays on its own.
        offsets[txn_id] = False
    elif target_id:
        if target_id == txn_id:
            raise ValidationError("A transaction can't be folded into itself")
        if target_id in offsets:
            raise ValidationError("That transaction is already folded into another one")
        if any(str(v) == txn_id for k, v in offsets.items() if k != txn_id):
            raise ValidationError("This transaction already has money folded into it")
        offsets[txn_id] = target_id
    else:
        offsets.pop(txn_id, None)
    if offsets:
        doc["offsets"] = offsets
    else:
        doc.pop("offsets", None)
    _save(path, doc)


def set_paid_back(path, name, person, spec):
    """Says that a tracked recurring payment is partly paid back, or stops saying so.

    An empty `match` removes the block. The item is found by name and payer, the same pair
    the Budget page shows, so two people with their own copy of a bill stay separate.
    """
    errors = []
    name, person = str(name or "").strip(), str(person or "").strip()
    items = _load(path).get("recurring") or []
    match = next((r for r in items if str(r.get("name")) == name and str(r.get("person") or "") == person), None)
    if match is None:
        raise ValidationError(f"No recurring payment called {name or '(unnamed)'} for {person or 'anyone'}")
    block = _paid_back(spec or {}, name, errors) if str((spec or {}).get("match") or "").strip() else None
    if errors:
        raise ValidationError("; ".join(errors))
    doc = _load(path)
    for r in doc["recurring"]:
        if str(r.get("name")) == name and str(r.get("person") or "") == person:
            if block:
                r["paid_back"] = block
            else:
                r.pop("paid_back", None)
    _save(path, doc)


def add_recurring(path, data, people):
    """Starts tracking a recurring payment; re-adding the same text, amount and person updates it."""
    errors = []
    item = _recurring(data, 1, people, errors)
    if errors:
        raise ValidationError("; ".join(errors))
    doc = _load(path)
    existing = [r for r in doc.get("recurring") or [] if str(r["match"]).lower() != item["match"].lower()
                or float(r.get("amount") or 0) != item["amount"] or r.get("person") != item["person"]]
    doc["recurring"] = _seq([*existing, item])
    _save(path, doc)


def dismiss_recurring(path, key):
    """Hides a suggested recurring payment so it isn't suggested again."""
    doc = _load(path)
    dismissed = [k for k in doc.get("dismissed_recurring") or [] if k != key]
    doc["dismissed_recurring"] = _seq([*dismissed, key])
    _save(path, doc)
