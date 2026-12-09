"""Fake starter data: one household with accounts, categories, budgets and ~3 months of
transactions. All made up. No real financial data is ever involved.
Runs automatically on startup if the database is empty.

Transactions are generated up to YESTERDAY, so the current week starts empty."""
import calendar
import hashlib
import random
from datetime import date, timedelta

from categorize import normalize_merchant


def dedupe_hash(row, occurrence):
    key = f"{row['date']}|{row['amount']}|{row['description']}|{occurrence}"
    return hashlib.sha1(key.encode()).hexdigest()

# name -> group on the balance sheet (None = not part of the budget)
CATEGORIES = {"Eating out": "Food & dining", "Groceries": "Food & dining", "Fun money": "Personal & lifestyle",
              "Gas": "Transportation", "Utilities": "Housing", "Rent": "Housing", "Income": None, "Transfer": None}

# name, period, amount, is_bill   (listed in display order)
BUDGETS = [
    ("Eating out", "week", 30, False),
    ("Groceries", "week", 70, False),
    ("Fun money", "week", 140, False),
    ("Gas", "month", 200, False),
    ("Utilities", "month", 155, True),
    ("Rent", "month", 1150, True),
]

# desc, category, low, high, purchases per month, account type, fixed day of month (or None)
MERCHANTS = [
    ("KROGER #482", "Groceries", 35, 80, 3, "card", None),
    ("WHOLE FOODS MARKET #10", "Groceries", 25, 55, 1, "card", None),
    ("TRADER JOES #121", "Groceries", 25, 45, 2, "card", None),
    ("STARBUCKS #8810", "Eating out", 4, 7, 5, "card", None),
    ("CHIPOTLE #2231", "Eating out", 10, 14, 3, "card", None),
    ("CAFE RIO #77", "Eating out", 10, 14, 2, "card", None),
    ("SQ *BLUE BOTTLE #123", "Eating out", 5, 8, 2, "card", None),
    ("CHEVRON #0932", "Gas", 40, 55, 3, "card", None),
    ("MAVERIK #455", "Gas", 30, 45, 1, "card", None),
    ("NETFLIX.COM", "Fun money", 15.49, 15.49, 1, "card", 8),
    ("SPOTIFY USA", "Fun money", 11.99, 11.99, 1, "card", 12),
    ("AMC THEATRES #34", "Fun money", 14, 40, 1, "card", None),
    ("AMAZON MKTPLACE PMTS", "Fun money", 15, 90, 4, "card", None),
    ("TARGET #1042", "Fun money", 20, 120, 2, "card", None),
    ("CASCADE PROPERTY MGMT", "Rent", 1150, 1150, 1, "checking", 1),
    ("ROCKY MOUNTAIN POWER", "Utilities", 85, 85, 1, "checking", 16),
    # Posts late in the month, and is left unpaid for the current month on purpose,
    # so importing the demo CSV flips Utilities from "partly paid" to "paid".
    ("COMCAST CABLE", "Utilities", 70, 70, 1, "checking", 29),
    ("PAYROLL DEPOSIT", "Income", 2400, 2600, 2, "checking", None),
]


def _day(year, month, day):
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def ensure_seeded(conn):
    if conn.execute("SELECT count(*) AS n FROM households").fetchone()["n"]:
        return
    rng = random.Random(452)
    today = date.today()
    end = today - timedelta(days=1)
    this_month = today.replace(day=1)
    months = [(this_month - timedelta(days=62)).replace(day=1), (this_month - timedelta(days=31)).replace(day=1), this_month]
    first_day = months[0]
    span = (end - first_day).days

    for label in ("My Budget",):
        hid = conn.execute("INSERT INTO households (name) VALUES (%s) RETURNING id", (label,)).fetchone()["id"]

        accounts = {}
        for inst, typ, bal in (("Wells Fargo", "checking", 4820.55), ("Chase", "credit card", 612.30),
                               ("Capital One", "credit card", 241.08)):
            accounts[(inst, typ)] = conn.execute(
                "INSERT INTO accounts (household_id, institution, type, balance, balance_updated) "
                "VALUES (%s, %s, %s, %s, now()) RETURNING id", (hid, inst, typ, bal)).fetchone()["id"]
            conn.execute("INSERT INTO balance_snapshots (account_id, taken_on, balance) VALUES (%s, CURRENT_DATE, %s)",
                         (accounts[(inst, typ)], bal))
        checking = accounts[("Wells Fargo", "checking")]
        cards = [accounts[("Chase", "credit card")], accounts[("Capital One", "credit card")]]

        cat_ids = {}
        for name, group in CATEGORIES.items():
            cat_ids[name] = conn.execute(
                "INSERT INTO categories (household_id, name, group_name) VALUES (%s, %s, %s) RETURNING id",
                (hid, name, group)).fetchone()["id"]
        for i, (name, period, amount, is_bill) in enumerate(BUDGETS):
            conn.execute("INSERT INTO budgets (category_id, period, amount, is_bill, sort_order) VALUES (%s, %s, %s, %s, %s)",
                         (cat_ids[name], period, amount, is_bill, i))

        n = 0
        for desc, cat, low, high, per_month, acct_type, fixed_day in MERCHANTS:
            norm = normalize_merchant(desc)
            merchant_id = conn.execute(
                "INSERT INTO merchants (household_id, name_norm, category_id) VALUES (%s, %s, %s) "
                "ON CONFLICT (household_id, name_norm) DO UPDATE SET name_norm = EXCLUDED.name_norm RETURNING id",
                (hid, norm, cat_ids[cat])).fetchone()["id"]

            if fixed_day:
                days = [_day(m.year, m.month, fixed_day) for m in months]
                if desc == "COMCAST CABLE":
                    days = [d for d in days if d.month != this_month.month]
                days = [d for d in days if d <= end]
            else:
                days = [first_day + timedelta(days=rng.randint(0, span)) for _ in range(round(per_month * span / 30))]

            for day in days:
                amount = round(rng.uniform(low, high), 2)
                signed = amount if cat == "Income" else -amount
                acct = checking if acct_type == "checking" else rng.choice(cards)
                full_desc = desc.split("#")[0].strip() + f" #{rng.randint(10, 999)}" if "#" in desc else desc
                n += 1
                conn.execute(
                    "INSERT INTO transactions (account_id, merchant_id, category_id, posted_on, amount, description, dedupe_hash) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (acct, merchant_id, cat_ids[cat], day, signed, full_desc,
                     dedupe_hash({"date": day, "amount": signed, "description": full_desc}, f"seed{n}")))
    conn.commit()
