"""CSV import: parse a bank export, clean it up, save new transactions.

Sign convention: negative amount = money spent, positive = money in.
Handles Chase and Capital One (header rows), Wells Fargo (no header row),
and any generic CSV with Date / Description / Amount columns.
"""
import csv
import hashlib
import io
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation

import ai

DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y")
DATE_HEADERS = ("transaction date", "posting date", "posted date", "date")

# Built-in keyword guesses for brand-new merchants. Used only when we have not
# seen the merchant before. A correction by the user always wins.
KEYWORD_CATEGORIES = {
    "Transfer": ["PAYMENT THANK YOU", "AUTOPAY", "ONLINE TRANSFER", "ONLINE PAYMENT"],
    "Gas": ["CHEVRON", "SHELL", "EXXON", "MAVERIK", "SINCLAIR", "COSTCO GAS"],
    "Groceries": ["KROGER", "SAFEWAY", "WHOLE FOODS", "TRADER JOE", "SMITHS", "ALBERTSONS"],
    "Eating out": ["STARBUCKS", "CHIPOTLE", "MCDONALD", "BLUE BOTTLE", "CAFE RIO", "DOMINO", "WENDY", "SUBWAY"],
    "Fun money": ["NETFLIX", "SPOTIFY", "AMC", "HULU", "DISNEY", "AMAZON", "TARGET", "BEST BUY"],
    "Utilities": ["COMCAST", "ROCKY MOUNTAIN POWER", "DOMINION", "XFINITY"],
    "Rent": ["PROPERTY MGMT", "PROPERTY MANAGEMENT"],
}


def parse_date(s):
    s = (s or "").strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def parse_amount(s):
    s = (s or "").strip().replace("$", "").replace(",", "")
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    try:
        value = Decimal(s.strip("()"))
    except InvalidOperation:
        return None
    return -value if neg else value


def parse_csv(text):
    """Return [{'date', 'description', 'amount'}] from any supported bank CSV."""
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("﻿"))) if any(c.strip() for c in r)]
    if not rows:
        return []
    out = []
    if parse_date(rows[0][0]):
        # No header row: Wells Fargo style  date, amount, *, (blank), description
        for r in rows:
            d, a = parse_date(r[0]), parse_amount(r[1]) if len(r) > 1 else None
            desc = (r[4] if len(r) >= 5 else r[-1]).strip()
            if d and a is not None and desc:
                out.append({"date": d, "description": desc, "amount": a})
        return out

    header = [h.strip().lower() for h in rows[0]]
    date_col = next((header.index(h) for h in DATE_HEADERS if h in header), None)
    desc_col = header.index("description") if "description" in header else None
    if date_col is None or desc_col is None:
        raise ValueError("Could not find Date and Description columns in this CSV.")
    amount_col = header.index("amount") if "amount" in header else None
    debit_col = header.index("debit") if "debit" in header else None
    credit_col = header.index("credit") if "credit" in header else None
    if amount_col is None and debit_col is None and credit_col is None:
        raise ValueError("Could not find an Amount (or Debit/Credit) column in this CSV.")

    def cell(r, i):
        return r[i] if i is not None and i < len(r) else ""

    for r in rows[1:]:
        d = parse_date(cell(r, date_col))
        if amount_col is not None:
            a = parse_amount(cell(r, amount_col))
        else:  # Capital One: separate Debit and Credit columns
            a = (parse_amount(cell(r, credit_col)) or Decimal(0)) - (parse_amount(cell(r, debit_col)) or Decimal(0))
        desc = cell(r, desc_col).strip()
        if d and a is not None and desc:
            out.append({"date": d, "description": desc, "amount": a})
    return out


def normalize_merchant(description):
    """'SQ *BLUE BOTTLE #123' -> 'Blue Bottle'. Same store, same name, every time."""
    s = description.upper()
    s = re.sub(r"^(SQ|TST|SP|PP|PY|PAYPAL)\s*\*\s*", "", s)   # payment-processor prefixes
    s = re.sub(r"[#*]\s*\d+", " ", s)                          # store numbers
    s = re.sub(r"\b\d+\b", " ", s)                             # stray numbers
    s = re.sub(r"[^A-Z& ]", " ", s)
    words = s.split()[:2]                                      # first two words is enough
    return " ".join(words).title() if words else description.strip()[:30].title()


def guess_category(description):
    desc = description.upper()
    for category, keywords in KEYWORD_CATEGORIES.items():
        if any(k in desc for k in keywords):
            return category
    return None


def dedupe_hash(row, occurrence):
    # `occurrence` keeps two identical purchases on the same day (two $5 coffees)
    # from being mistaken for a duplicate, while re-importing the same file
    # still produces exactly the same hashes.
    key = f"{row['date']}|{row['amount']}|{row['description']}|{occurrence}"
    return hashlib.sha1(key.encode()).hexdigest()


def resolve_merchants(conn, household_id, descriptions):
    """Find or create a merchant row for every bank description.

    Known stores keep their category. New stores: keyword rules first, then ask the AI
    once for whatever is left. Returns ({name_norm: merchant row}, number sorted by AI).
    Shared by the CSV importer and the Plaid sync, so both categorize the same way."""
    categories = {
        r["name"]: r["id"]
        for r in conn.execute("SELECT id, name FROM categories WHERE household_id = %s", (household_id,))
    }
    names = {}
    for description in descriptions:
        names.setdefault(normalize_merchant(description), description)
    merchants = {
        r["name_norm"]: r for r in conn.execute(
            "SELECT id, name_norm, category_id FROM merchants WHERE household_id = %s AND name_norm = ANY(%s)",
            (household_id, list(names)))
    }
    new = {n: d for n, d in names.items() if n not in merchants}
    guessed = {n: guess_category(d) for n, d in new.items()}
    ai_answers = ai.categorize_merchants({n: new[n] for n in new if not guessed[n]}, list(categories))
    ai_count = 0
    for n in new:
        category, source = guessed[n], "rule"
        if not category and ai_answers.get(n):
            category, source = ai_answers[n], "ai"
            ai_count += 1
        merchants[n] = conn.execute(
            "INSERT INTO merchants (household_id, name_norm, category_id, source) VALUES (%s, %s, %s, %s) "
            "RETURNING id, name_norm, category_id",
            (household_id, n, categories.get(category), source),
        ).fetchone()
    return merchants, ai_count


def import_csv(conn, household_id, account_id, text):
    """Save new transactions. Returns counts for the on-screen message."""
    account = conn.execute(
        "SELECT id FROM accounts WHERE id = %s AND household_id = %s", (account_id, household_id)
    ).fetchone()
    if not account:
        raise ValueError("That account doesn't belong to this household.")

    rows = parse_csv(text)
    merchants, ai_count = resolve_merchants(conn, household_id, [r["description"] for r in rows])

    # Save the transactions. Each one takes its store's category.
    seen = Counter()
    new_rows = 0
    for row in rows:
        base = (row["date"], row["amount"], row["description"])
        seen[base] += 1
        merchant = merchants[normalize_merchant(row["description"])]
        new_rows += conn.execute(
            "INSERT INTO transactions (account_id, merchant_id, category_id, posted_on, amount, description, dedupe_hash) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (account_id, dedupe_hash) DO NOTHING",
            (account_id, merchant["id"], merchant["category_id"], row["date"], row["amount"],
             row["description"], dedupe_hash(row, seen[base])),
        ).rowcount
    conn.commit()
    return {"rows": len(rows), "new": new_rows, "duplicates": len(rows) - new_rows, "ai": ai_count}
