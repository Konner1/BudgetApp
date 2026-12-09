"""Plaid connection: link a bank once, then pull new transactions automatically.

How it fits together
  1. The browser opens Plaid Link (Plaid's own popup). The person signs in to their bank
     THERE. Their bank username and password never touch this app.
  2. Plaid hands the page a one-time public_token. We swap it (server to server) for an
     access_token, encrypt it with PLAID_TOKEN_KEY, and store only the encrypted form.
  3. /transactions/sync returns what's new since our saved cursor. Each new transaction goes
     through the same merchant -> rules -> AI pipeline as a CSV import.

Sign convention: Plaid says positive = money out. This app says negative = money spent,
so every amount is flipped.

Pending transactions are skipped. When one posts, Plaid sends it as a new, posted
transaction, so nothing is ever counted twice.
"""
import json
import os
import re
import urllib.error
import urllib.request
from decimal import Decimal

import categorize

HOSTS = {"sandbox": "https://sandbox.plaid.com", "production": "https://production.plaid.com"}


class PlaidError(Exception):
    """A readable problem. The message never contains keys or tokens."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def env():
    return os.environ.get("PLAID_ENV", "sandbox").strip().lower()


def available():
    return bool(os.environ.get("PLAID_CLIENT_ID") and os.environ.get("PLAID_SECRET")
                and os.environ.get("PLAID_TOKEN_KEY") and env() in HOSTS)


# ---------- encrypting the access token ----------

def _fernet():
    from cryptography.fernet import Fernet
    key = os.environ.get("PLAID_TOKEN_KEY")
    if not key:
        raise PlaidError("PLAID_TOKEN_KEY is not set, so bank tokens can't be stored safely.")
    return Fernet(key.encode())


def encrypt(token):
    return _fernet().encrypt(token.encode()).decode()


def decrypt(blob):
    from cryptography.fernet import InvalidToken
    try:
        return _fernet().decrypt(blob.encode()).decode()
    except InvalidToken:
        raise PlaidError("Couldn't decrypt a saved bank token. Was PLAID_TOKEN_KEY changed?")


# ---------- talking to Plaid ----------

def call(path, body):
    if not available():
        raise PlaidError("Plaid isn't set up. Add PLAID_CLIENT_ID, PLAID_SECRET and PLAID_TOKEN_KEY to .env.")
    req = urllib.request.Request(
        HOSTS[env()] + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "PLAID-CLIENT-ID": os.environ["PLAID_CLIENT_ID"],
                 "PLAID-SECRET": os.environ["PLAID_SECRET"]},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e)
        except Exception:
            err = {}
        raise PlaidError(err.get("error_message") or f"Plaid returned HTTP {e.code}", err.get("error_code"))
    except (urllib.error.URLError, TimeoutError):
        raise PlaidError("Couldn't reach Plaid. Check your internet connection.")


def create_link_token(client_user_id):
    body = {
        "client_name": "BudgetApp",
        "language": "en",
        "country_codes": ["US"],
        "user": {"client_user_id": str(client_user_id)},   # an opaque id, not an email or a name
        "products": ["transactions"],
    }
    if os.environ.get("PLAID_REDIRECT_URI"):               # required for OAuth banks in production
        body["redirect_uri"] = os.environ["PLAID_REDIRECT_URI"]
    return call("/link/token/create", body)["link_token"]


def exchange_public_token(public_token):
    data = call("/item/public_token/exchange", {"public_token": public_token})
    return data["access_token"], data["item_id"]


# ---------- saving what Plaid sends ----------

ACCOUNT_TYPES = {"checking": "checking", "savings": "savings", "credit card": "credit card"}


def account_type(acct):
    sub = (acct.get("subtype") or "").lower()
    if acct.get("type") == "credit":
        return "credit card"
    if acct.get("type") == "loan":
        return "loan"
    return ACCOUNT_TYPES.get(sub, sub or acct.get("type") or "account")


def save_new_item(conn, household_id, access_token, plaid_item_id, institution):
    row = conn.execute(
        "INSERT INTO plaid_items (household_id, plaid_item_id, access_token_enc, institution) "
        "VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (plaid_item_id) DO UPDATE SET access_token_enc = EXCLUDED.access_token_enc "
        "WHERE plaid_items.household_id = EXCLUDED.household_id "
        "RETURNING id",
        (household_id, plaid_item_id, encrypt(access_token), (institution or "Bank").strip()[:60]),
    ).fetchone()
    conn.commit()
    return row["id"] if row else None


def _fetch_changes(access_token, cursor):
    """Walk Plaid's pages. If the data shifts mid-walk Plaid asks us to start over; do that a few times."""
    for _ in range(3):
        added, modified, removed, accounts, cur = [], [], [], {}, cursor
        try:
            while True:
                body = {"access_token": access_token, "count": 500}
                if cur:
                    body["cursor"] = cur
                data = call("/transactions/sync", body)
                added += data["added"]
                modified += data["modified"]
                removed += data["removed"]
                for a in data.get("accounts", []):
                    accounts[a["account_id"]] = a
                cur = data["next_cursor"]
                if not data["has_more"]:
                    return added, modified, removed, accounts, cur
        except PlaidError as e:
            if e.code != "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                raise
    raise PlaidError("Plaid's data kept changing during the sync. Try again in a minute.")


def save_balances(conn, access_token, ours):
    """Record what each account holds right now (best effort: a failure here never blocks the sync)."""
    try:
        accounts = call("/accounts/get", {"access_token": access_token}).get("accounts", [])
    except PlaidError:
        return
    for a in accounts:
        cur = (a.get("balances") or {}).get("current")
        our_id = ours.get(a["account_id"])
        if cur is None or not our_id:
            continue
        bal = Decimal(str(cur)).quantize(Decimal("0.01"))
        conn.execute("UPDATE accounts SET balance = %s, balance_updated = now() WHERE id = %s", (bal, our_id))
        conn.execute("INSERT INTO balance_snapshots (account_id, taken_on, balance) VALUES (%s, CURRENT_DATE, %s) "
                     "ON CONFLICT (account_id, taken_on) DO UPDATE SET balance = EXCLUDED.balance", (our_id, bal))


def sync_item(conn, item_id):
    """Pull new transactions for one connected bank. Returns {'new', 'removed', 'ai'} or None if
    another sync of the same bank is already running."""
    item = conn.execute(
        "SELECT id, household_id, institution, access_token_enc, cursor FROM plaid_items "
        "WHERE id = %s FOR UPDATE SKIP LOCKED", (item_id,)).fetchone()
    if not item:
        return None
    try:
        access_token = decrypt(item["access_token_enc"])
        added, modified, removed, accounts, cursor = _fetch_changes(access_token, item["cursor"])
    except PlaidError as e:
        if e.code == "PRODUCT_NOT_READY":      # a brand-new link is still doing its first pull
            conn.execute("UPDATE plaid_items SET last_error = %s WHERE id = %s",
                         ("Plaid is still preparing this bank. Try again in a minute.", item["id"]))
        else:
            conn.execute("UPDATE plaid_items SET last_error = %s WHERE id = %s", (str(e)[:200], item["id"]))
        conn.commit()
        raise

    household_id = item["household_id"]

    # Our own account row for each Plaid account.
    ours = {}
    for plaid_id, a in accounts.items():
        label = f"{item['institution']} {a.get('name') or ''}".strip()[:80]
        ours[plaid_id] = conn.execute(
            "INSERT INTO accounts (household_id, institution, type, plaid_item_id, plaid_account_id) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (plaid_account_id) DO UPDATE SET institution = EXCLUDED.institution "
            "RETURNING id", (household_id, label, account_type(a), item["id"], plaid_id)).fetchone()["id"]
    if not ours:   # accounts only come back on some calls; fall back to what we saved
        ours = {r["plaid_account_id"]: r["id"] for r in conn.execute(
            "SELECT id, plaid_account_id FROM accounts WHERE plaid_item_id = %s", (item["id"],))}

    rows = []
    for t in added + modified:
        if t.get("pending") or t["account_id"] not in ours:
            continue
        rows.append({
            "hash": "plaid:" + t["transaction_id"],
            "account_id": ours[t["account_id"]],
            "date": t["date"],
            "amount": -Decimal(str(t["amount"])).quantize(Decimal("0.01")),
            "description": (t.get("merchant_name") or t.get("name") or "Unknown").strip()[:200],
        })

    merchants, ai_count = categorize.resolve_merchants(conn, household_id, [r["description"] for r in rows])
    new_rows = 0
    for r in rows:
        m = merchants[categorize.normalize_merchant(r["description"])]
        new_rows += conn.execute(
            "INSERT INTO transactions (account_id, merchant_id, category_id, posted_on, amount, description, dedupe_hash) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (account_id, dedupe_hash) DO UPDATE "
            "SET posted_on = EXCLUDED.posted_on, amount = EXCLUDED.amount, description = EXCLUDED.description "
            "RETURNING (xmax = 0) AS inserted",
            (r["account_id"], m["id"], m["category_id"], r["date"], r["amount"], r["description"], r["hash"]),
        ).fetchone()["inserted"]

    gone = ["plaid:" + t["transaction_id"] for t in removed]
    removed_n = conn.execute(
        "DELETE FROM transactions WHERE dedupe_hash = ANY(%s) AND account_id = ANY(%s)",
        (gone, list(ours.values()))).rowcount if gone else 0

    save_balances(conn, access_token, ours)
    conn.execute("UPDATE plaid_items SET cursor = %s, last_synced_at = now(), last_error = NULL WHERE id = %s",
                 (cursor, item["id"]))
    conn.commit()
    return {"new": new_rows, "removed": removed_n, "ai": ai_count}


def sync_household(conn, household_id):
    """Sync every connected bank for one household. Returns (totals, problems)."""
    totals, problems = {"new": 0, "removed": 0, "ai": 0}, []
    ids = [r["id"] for r in conn.execute("SELECT id FROM plaid_items WHERE household_id = %s", (household_id,))]
    for item_id in ids:
        try:
            r = sync_item(conn, item_id)
        except PlaidError as e:
            problems.append(str(e))
            continue
        for k in totals:
            totals[k] += (r or {}).get(k, 0)
    return totals, problems


def sync_all(connect):
    """The background job: every household, every bank. Failures are recorded, never raised."""
    with connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM plaid_items")]
    for item_id in ids:
        try:
            with connect() as conn:
                sync_item(conn, item_id)
        except PlaidError as e:
            print(f"[plaid] sync skipped: {e.code or 'error'}")
        except Exception as e:
            print(f"[plaid] sync failed: {type(e).__name__}")


def disconnect(conn, household_id, item_id):
    """Tell Plaid to forget the connection, then delete our copy of the token. Past transactions stay."""
    item = conn.execute(
        "SELECT id, access_token_enc FROM plaid_items WHERE id = %s AND household_id = %s",
        (item_id, household_id)).fetchone()
    if not item:
        return False
    try:
        call("/item/remove", {"access_token": decrypt(item["access_token_enc"])})
    except PlaidError:
        pass   # still remove our copy even if Plaid is unreachable
    conn.execute("DELETE FROM plaid_items WHERE id = %s", (item["id"],))
    conn.commit()
    return True


def clean_institution(name):
    return re.sub(r"[^\w .&'-]", "", name or "")[:60].strip() or "Bank"
