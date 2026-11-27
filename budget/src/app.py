"""Budget app: connect bank accounts through Plaid Link and store tokens locally."""

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import plaid
import yaml
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from plaid.api import plaid_api
from plaid.model.accounts_get_request import AccountsGetRequest
from plaid.model.country_code import CountryCode
from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
from plaid.model.link_token_transactions import LinkTokenTransactions
from plaid.model.products import Products
from plaid.model.transactions_sync_request import TransactionsSyncRequest

import balances
import budget
import settings

BASE_DIR = Path(__file__).parent  # src/: code and static pages
ROOT = BASE_DIR.parent  # Your config (.env, budget.yaml) lives at the repo root
DATA_DIR = ROOT / "data"  # Private Plaid tokens, cache and snapshots
DATA_DIR.mkdir(exist_ok=True)  # not in git: a fresh clone has no data/ folder
load_dotenv(ROOT / ".env")

PLAID_ENV = os.environ.get("PLAID_ENV", "sandbox").lower()
PLAID_CLIENT_ID = os.environ["PLAID_CLIENT_ID"]
PLAID_SECRET = os.environ["PLAID_SECRET"]
PEOPLE = [p.strip() for p in os.environ.get("PEOPLE", "Me,Partner").split(",") if p.strip()]
TRIAL_ITEM_LIMIT = 10

# Separate token files per environment so sandbox test links never mix with real ones.
TOKENS_FILE = DATA_DIR / f"tokens.{PLAID_ENV}.json"
CACHE_FILE = DATA_DIR / f"cache.{PLAID_ENV}.json"
SNAPSHOTS_FILE = DATA_DIR / f"snapshots.{PLAID_ENV}.json"
BUDGET_FILE = ROOT / "budget.yaml"
STALE_AFTER = timedelta(hours=6)

# "bank" covers checking, savings and credit cards; "investment" covers IRAs and 401ks.
# Requiring transactions for brokerages would hide institutions like Empower in Link.
KIND_PRODUCTS = {
    "bank": [Products("transactions")],
    "investment": [Products("investments")],
}

configuration = plaid.Configuration(
    host=plaid.Environment.Production if PLAID_ENV == "production" else plaid.Environment.Sandbox,
    api_key={"clientId": PLAID_CLIENT_ID, "secret": PLAID_SECRET},
)
client = plaid_api.PlaidApi(plaid.ApiClient(configuration))

app = Flask(__name__)


def load_items():
    if not TOKENS_FILE.exists():
        return []
    return json.loads(TOKENS_FILE.read_text())["items"]


def save_items(items):
    TOKENS_FILE.write_text(json.dumps({"items": items}, indent=2))
    TOKENS_FILE.chmod(0o600)


def load_cache():
    if not CACHE_FILE.exists():
        return {"items": {}}
    return json.loads(CACHE_FILE.read_text())


def save_cache(cache):
    CACHE_FILE.write_text(json.dumps(cache, indent=2))
    CACHE_FILE.chmod(0o600)


def load_snapshots():
    return json.loads(SNAPSHOTS_FILE.read_text()) if SNAPSHOTS_FILE.exists() else {}


def save_snapshots(snapshots):
    SNAPSHOTS_FILE.write_text(json.dumps(snapshots, indent=1, sort_keys=True))
    SNAPSHOTS_FILE.chmod(0o600)


def is_stale(items, cache):
    synced_at = cache.get("synced_at")
    return bool(items) and (
        not synced_at
        or datetime.now() - datetime.fromisoformat(synced_at) > STALE_AFTER
        or any(i["item_id"] not in cache["items"] for i in items)
    )


def plaid_error_body(e: plaid.ApiException):
    body = json.loads(e.body)
    return {"code": body.get("error_code"), "message": body.get("error_message")}


def plaid_error(e: plaid.ApiException):
    err = plaid_error_body(e)
    return jsonify(error_code=err["code"], error_message=err["message"]), 400


def simplify_transaction(t):
    pfc = t.get("personal_finance_category") or {}
    return {
        "id": t["transaction_id"],
        "account_id": t["account_id"],
        "date": str(t["date"]),
        "name": t.get("merchant_name") or t["name"],
        # Plaid convention: positive = money out, negative = money in.
        "amount": t["amount"],
        "primary": pfc.get("primary") or "OTHER",
        "detailed": pfc.get("detailed") or "OTHER",
        "pending": t["pending"],
    }


def sync_transactions(item, entry):
    """Pulls new/changed/removed transactions since the saved cursor."""
    start_cursor = entry.get("cursor")
    while True:
        cursor, txns = start_cursor, dict(entry.get("transactions", {}))
        try:
            while True:
                args = {"access_token": item["access_token"], "count": 500}
                if cursor:
                    args["cursor"] = cursor
                resp = client.transactions_sync(TransactionsSyncRequest(**args)).to_dict()
                for t in resp["added"] + resp["modified"]:
                    txns[t["transaction_id"]] = simplify_transaction(t)
                for t in resp["removed"]:
                    txns.pop(t["transaction_id"], None)
                cursor = resp["next_cursor"]
                if not resp["has_more"]:
                    break
        except plaid.ApiException as e:
            # Data changed mid-pagination: Plaid says to restart from the original cursor.
            if plaid_error_body(e)["code"] == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                continue
            raise
        entry.update(cursor=cursor, transactions=txns, status=str(resp.get("transactions_update_status")))
        return


def refresh_cache():
    cache = load_cache()
    for item in load_items():
        entry = cache["items"].setdefault(item["item_id"], {})
        try:
            accounts = client.accounts_get(AccountsGetRequest(access_token=item["access_token"]))["accounts"]
            entry["accounts"] = [
                {
                    "id": a["account_id"],
                    "name": a["name"],
                    "mask": a["mask"],
                    "type": str(a["type"]),
                    "subtype": str(a["subtype"]) if a["subtype"] else None,
                    "balance": a["balances"]["current"],
                }
                for a in accounts
            ]
            if item["kind"] == "bank":
                sync_transactions(item, entry)
            entry.pop("error", None)
        except plaid.ApiException as e:
            # Keep the last good data; the dashboard shows the error as a warning.
            entry["error"] = plaid_error_body(e)
    cache["synced_at"] = datetime.now().isoformat(timespec="seconds")
    save_cache(cache)
    snapshots = load_snapshots()
    balances.take_snapshot(cache, snapshots, date.today())
    save_snapshots(snapshots)
    return cache


@app.get("/")
def dashboard_page():
    return send_from_directory(BASE_DIR / "static", "dashboard.html")


@app.get("/analytics")
def analytics_page():
    return send_from_directory(BASE_DIR / "static", "analytics.html")


@app.get("/api/analytics")
def analytics():
    """Month-by-month savings and spending by category, built the same way as the dashboard
    so rules, recurring categories and transfers between people all apply."""
    items, cache = load_items(), load_cache()
    today = date.today()
    month_start, month_end = budget.resolve_window("this_month", None, today)
    data = budget.build_dashboard(items, cache, load_budget(), PEOPLE, month_start, month_end, today)
    keys = ("history", "category_labels", "track_start", "today", "synced_at", "has_items", "notes")
    return jsonify({**{k: data[k] for k in keys if k in data}, "people": PEOPLE})


@app.get("/balances")
def balances_page():
    return send_from_directory(BASE_DIR / "static", "balances.html")


@app.get("/api/balances")
def balance_history():
    items, cache = load_items(), load_cache()
    cfg = load_budget()
    data = balances.build_balances(
        items, cache, load_snapshots(), request.args.get("range", "6m"),
        manual=cfg.get("balance_history") or {}, assumed=cfg.get("assumed_before") or {})
    data["synced_at"] = cache.get("synced_at")
    data["stale"] = is_stale(items, cache)
    return jsonify(data)


@app.get("/settings")
def settings_page():
    return send_from_directory(BASE_DIR / "static", "settings.html")


def load_budget():
    if not BUDGET_FILE.exists():
        return {}
    return yaml.safe_load(BUDGET_FILE.read_text()) or {}


def all_transactions():
    return [t for entry in load_cache()["items"].values() for t in entry.get("transactions", {}).values()]


@app.get("/api/budget")
def get_budget():
    cfg = load_budget()
    seen = {t["detailed"] for t in all_transactions()}
    used = {c for b in cfg.get("buckets") or [] for c in b.get("categories") or []}
    used |= {r["category"] for r in cfg.get("rules") or []}
    used |= {r["category"] for r in cfg.get("recurring") or [] if r.get("category")}
    return jsonify(
        start=(cfg.get("start") or date.today().replace(day=1)).isoformat(),
        buckets=[{"name": b["name"], "period": b.get("period", "monthly"), "categories": b.get("categories") or [],
                  "limits": budget.bucket_limits(b, PEOPLE)} for b in cfg.get("buckets") or []],
        goals=[{**g, "by": g["by"].isoformat()} for g in cfg.get("goals") or []],
        rules=cfg.get("rules") or [],
        split=cfg.get("split") or None,
        recurring=[{**r, "next": r["next"].isoformat()} if r.get("next") else r for r in cfg.get("recurring") or []],
        people=PEOPLE,
        categories=budget.category_catalog(seen | used),
    )


@app.put("/api/budget")
def put_budget():
    try:
        settings.update_budget(BUDGET_FILE, request.get_json(), PEOPLE)
    except settings.ValidationError as e:
        return jsonify(error_message=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/rules")
def add_rule():
    data = request.get_json()
    try:
        settings.add_rule(BUDGET_FILE, data.get("match"), data.get("category"))
    except settings.ValidationError as e:
        return jsonify(error_message=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/overrides")
def set_override():
    data = request.get_json()
    try:
        settings.set_override(BUDGET_FILE, data.get("id"), data.get("category"))
    except settings.ValidationError as e:
        return jsonify(error_message=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/counted_in")
def set_counted_in():
    data = request.get_json()
    try:
        settings.set_counted_in(BUDGET_FILE, data.get("id"), data.get("month"))
    except settings.ValidationError as e:
        return jsonify(error_message=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/names")
def set_name():
    """Renames one transaction for display only."""
    data = request.get_json()
    try:
        settings.set_name(BUDGET_FILE, data.get("id"), data.get("name"))
    except settings.ValidationError as e:
        return jsonify(error_message=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/offsets")
def set_offset():
    """Folds money back (a Venmo repayment, a refund) into the spending it pays for."""
    data = request.get_json()
    try:
        settings.set_offset(BUDGET_FILE, data.get("id"), data.get("target"))
    except settings.ValidationError as e:
        return jsonify(error_message=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/recurring/paid_back")
def set_paid_back():
    """Records that a tracked recurring payment is partly paid back every time."""
    data = request.get_json()
    try:
        settings.set_paid_back(BUDGET_FILE, data.get("item"), data.get("person"), data.get("paid_back"))
    except settings.ValidationError as e:
        return jsonify(error_message=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/recurring")
def add_recurring():
    try:
        settings.add_recurring(BUDGET_FILE, request.get_json(), PEOPLE)
    except settings.ValidationError as e:
        return jsonify(error_message=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/recurring/dismiss")
def dismiss_recurring():
    settings.dismiss_recurring(BUDGET_FILE, request.get_json()["key"])
    return jsonify(ok=True)


@app.get("/api/rules/preview")
def preview_rule():
    """How many transactions a rule's text would catch, so overly broad text is obvious."""
    match = request.args.get("match", "").strip()
    names = [t["name"] for t in all_transactions() if match and budget.name_matches(match, t["name"])]
    return jsonify(count=len(names), examples=sorted(set(names))[:5])


@app.get("/connect")
def connect_page():
    return send_from_directory(BASE_DIR / "static", "connect.html")


@app.get("/api/dashboard")
def dashboard():
    items, cache = load_items(), load_cache()
    cfg = load_budget()

    # Savings, goals, buckets and recurring always cover the current month. The window for
    # spending by category and transactions is a preset (?range=last_3) or custom dates.
    today = date.today()
    month_start, month_end = budget.resolve_window("this_month", None, today)
    try:
        if request.args.get("start") and request.args.get("end"):
            view_start = date.fromisoformat(request.args["start"])
            view_end = date.fromisoformat(request.args["end"])
        else:
            track_start = cfg.get("start") or month_start
            view_start, view_end = budget.resolve_window(request.args.get("range", "this_month"), track_start, today)
    except ValueError:
        return jsonify(error_message="Dates must be YYYY-MM-DD"), 400
    if view_start > view_end:
        return jsonify(error_message="Start date must be before end date"), 400

    person = request.args.get("person")
    if person and person not in PEOPLE:
        return jsonify(error_message=f"Unknown person: {person}"), 400
    data = budget.build_dashboard(items, cache, cfg, PEOPLE, month_start, month_end, today, view_start, view_end, person)
    data["stale"] = is_stale(items, cache)
    return jsonify(data)


@app.post("/api/refresh")
def refresh():
    refresh_cache()
    return jsonify(ok=True)


@app.get("/api/config")
def config():
    return jsonify(env=PLAID_ENV, people=PEOPLE, item_limit=TRIAL_ITEM_LIMIT, items_used=len(load_items()))


@app.post("/api/link_token")
def create_link_token():
    data = request.get_json()
    item_id = data.get("item_id")
    args = dict(
        client_name="Budget",
        country_codes=[CountryCode("US")],
        language="en",
    )

    if item_id:
        # Update mode: re-authenticates an existing Item without using a new slot.
        item = next((i for i in load_items() if i["item_id"] == item_id), None)
        if item is None:
            return jsonify(error_message="Unknown item"), 404
        args["access_token"] = item["access_token"]
        args["user"] = LinkTokenCreateRequestUser(client_user_id=item["person"])
    else:
        person, kind = data["person"], data["kind"]
        if person not in PEOPLE or kind not in KIND_PRODUCTS:
            return jsonify(error_message="Invalid person or kind"), 400
        args["user"] = LinkTokenCreateRequestUser(client_user_id=person)
        args["products"] = KIND_PRODUCTS[kind]
        if kind == "bank":
            # Default is 90 days; ask for the max so budget history is available from day one.
            args["transactions"] = LinkTokenTransactions(days_requested=730)

    try:
        response = client.link_token_create(LinkTokenCreateRequest(**args))
    except plaid.ApiException as e:
        return plaid_error(e)
    return jsonify(link_token=response["link_token"])


@app.post("/api/exchange")
def exchange_public_token():
    data = request.get_json()
    try:
        response = client.item_public_token_exchange(
            ItemPublicTokenExchangeRequest(public_token=data["public_token"])
        )
    except plaid.ApiException as e:
        return plaid_error(e)

    items = load_items()
    institution = data.get("institution") or {}
    duplicate = any(
        i["person"] == data["person"] and i["institution_id"] == institution.get("institution_id")
        for i in items
    )
    items.append({
        "item_id": response["item_id"],
        "access_token": response["access_token"],
        "person": data["person"],
        "kind": data["kind"],
        "institution": institution.get("name", "Unknown"),
        "institution_id": institution.get("institution_id"),
        "linked_at": datetime.now().isoformat(timespec="seconds"),
    })
    save_items(items)
    return jsonify(ok=True, duplicate=duplicate)


@app.get("/api/items")
def list_items():
    result = []
    for item in load_items():
        entry = {k: item[k] for k in ("item_id", "person", "kind", "institution", "linked_at")}
        try:
            response = client.accounts_get(AccountsGetRequest(access_token=item["access_token"]))
            entry["accounts"] = [
                {
                    "name": a["name"],
                    "mask": a["mask"],
                    "type": str(a["type"]),
                    "subtype": str(a["subtype"]) if a["subtype"] else None,
                    "balance": a["balances"]["current"],
                }
                for a in response["accounts"]
            ]
        except plaid.ApiException as e:
            body = json.loads(e.body)
            entry["error_code"] = body.get("error_code")
            entry["error_message"] = body.get("error_message")
        result.append(entry)
    return jsonify(items=result)


if __name__ == "__main__":
    # Bound to localhost only: this server holds bank access tokens.
    app.run(host="127.0.0.1", port=5000, debug=PLAID_ENV == "sandbox")
