"""Budget math: which dates are 'this week', how much was spent, ring data."""
import calendar
from datetime import date, timedelta
from decimal import Decimal

# Categories that are not spending: paychecks, and card payments that would
# otherwise count the same money twice.
NOT_SPENDING = ("Income", "Transfer")


def parse_iso(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def week_start(d):
    """Weeks run Monday to Sunday."""
    return d - timedelta(days=d.weekday())


def month_bounds(d):
    first = d.replace(day=1)
    return first, first.replace(day=calendar.monthrange(d.year, d.month)[1])


def weeks_in_month(first, last):
    """Monday-based weeks that touch the month, clipped to the month's edges."""
    out, s = [], week_start(first)
    while s <= last:
        out.append((max(s, first), min(s + timedelta(days=6), last)))
        s += timedelta(days=7)
    return out


def budgets_for(conn, household_id):
    return conn.execute(
        """SELECT c.id, c.name, c.group_name, b.period, b.amount, b.is_bill
           FROM budgets b JOIN categories c ON c.id = b.category_id
           WHERE c.household_id = %s ORDER BY b.sort_order, c.name""",
        (household_id,),
    ).fetchall()


def spent_by_category(conn, household_id, start, end):
    """{category_id: {'spent': Decimal, 'last': date}} for money spent in the range."""
    rows = conn.execute(
        """SELECT t.category_id, COALESCE(SUM(-t.amount), 0) AS spent, MAX(t.posted_on) AS last
           FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE a.household_id = %s AND t.posted_on BETWEEN %s AND %s AND t.category_id IS NOT NULL
           GROUP BY t.category_id""",
        (household_id, start, end),
    ).fetchall()
    return {r["category_id"]: r for r in rows}


def total_spent(conn, household_id, start, end):
    return conn.execute(
        """SELECT COALESCE(SUM(-t.amount), 0) AS s
           FROM transactions t JOIN accounts a ON a.id = t.account_id
           LEFT JOIN categories c ON c.id = t.category_id
           WHERE a.household_id = %s AND t.posted_on BETWEEN %s AND %s
             AND COALESCE(c.name, '') <> ALL(%s)
             AND (t.category_id IS NOT NULL OR t.amount < 0)   -- uncategorized money coming in isn't "spending"
          """,
        (household_id, start, end, list(NOT_SPENDING)),
    ).fetchone()["s"]


def uncategorized_count(conn, household_id, start, end):
    return conn.execute(
        """SELECT count(*) AS n FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE a.household_id = %s AND t.posted_on BETWEEN %s AND %s AND t.category_id IS NULL""",
        (household_id, start, end),
    ).fetchone()["n"]


def ring(label, spent, budget):
    spent, budget = Decimal(spent), Decimal(budget)
    pct = float(spent / budget) if budget > 0 else 0.0
    return {
        "label": label, "spent": spent, "budget": budget,
        "pct": max(0.0, min(pct, 1.0)),
        "over": spent > budget, "left": budget - spent, "over_by": spent - budget,
    }


def whole_dollars(x):
    return Decimal(x).quantize(Decimal(1))


def bill_status(spent, last, amount):
    if spent >= amount:
        return {"state": "paid", "label": "Paid", "detail": f"{last:%b} {last.day}" if last else ""}
    if spent > 0:
        return {"state": "partial", "label": "Partly paid", "detail": f"${spent:,.0f} of ${amount:,.0f}"}
    return {"state": "unpaid", "label": "Not paid", "detail": ""}


# ---------- savings: income, reservoirs ----------

def income_total(conn, household_id, start=None, end=None):
    """Money that came in (transactions categorized Income). Optionally within a date range."""
    return conn.execute(
        """SELECT COALESCE(SUM(t.amount), 0) AS s
           FROM transactions t JOIN accounts a ON a.id = t.account_id
           JOIN categories c ON c.id = t.category_id
           WHERE a.household_id = %s AND c.name = 'Income'
             AND (%s::date IS NULL OR t.posted_on >= %s) AND (%s::date IS NULL OR t.posted_on <= %s)""",
        (household_id, start, start, end, end),
    ).fetchone()["s"]


def allocated_total(conn, household_id):
    return conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM allocations WHERE household_id = %s",
                        (household_id,)).fetchone()["s"]


def reservoirs_for(conn, household_id):
    """Each reservoir with its balance = money assigned to it - money spent in its category since it started."""
    rows = conn.execute(
        """SELECT c.id, c.name, r.monthly_amount, r.goal_amount, r.created_on,
             COALESCE((SELECT SUM(al.amount) FROM allocations al WHERE al.category_id = c.id), 0) AS assigned,
             COALESCE((SELECT SUM(-t.amount) FROM transactions t JOIN accounts a ON a.id = t.account_id
                       WHERE t.category_id = c.id AND a.household_id = c.household_id
                         AND t.posted_on >= r.created_on), 0) AS spent
           FROM reservoirs r JOIN categories c ON c.id = r.category_id
           WHERE c.household_id = %s ORDER BY c.name""",
        (household_id,),
    ).fetchall()
    for r in rows:
        r["balance"] = r["assigned"] - r["spent"]
        r["pct"] = float(min(max(r["balance"] / r["goal_amount"], 0), 1)) if r["goal_amount"] else None
    return rows


# ---------- balance sheet: budget vs spent, grouped ----------

GROUP_ORDER = ["Housing", "Transportation", "Food & dining", "Personal & lifestyle", "Savings & goals", "Miscellaneous"]
# (band tint, strong color) per group, in GROUP_ORDER; groups you add yourself reuse these in turn.
GROUP_COLORS = [("#EAF1FE", "#2563EB"), ("#E3F4F5", "#0E9AA7"), ("#F0EAFD", "#7C3AED"),
                ("#FCE9F2", "#DB2777"), ("#E6F6EC", "#16A34A"), ("#EDF0F4", "#64748B")]
OTHER_GROUP = "Other"

# Suggested budget categories (all start at $0 so nothing is invented): group -> names.
STARTER = {
    "Housing": ["Rent", "Electricity", "Gas/Heating", "Water & sewer", "Trash", "Renter's insurance",
                "Household supplies", "Internet"],
    "Transportation": ["Gas", "Car insurance", "Car maintenance", "Car repairs fund", "Registration",
                       "Public transportation", "Parking & tolls"],
    "Food & dining": ["Groceries", "Eating out", "Coffee & snacks", "Takeout/delivery"],
    "Personal & lifestyle": ["Fun money", "Clothing", "Haircuts/grooming", "Subscriptions", "Entertainment", "Gifts"],
    "Miscellaneous": ["Furniture", "Electronics", "Household purchases", "Unexpected expenses"],
}


def group_style(names):
    """{group name: (tint, strong)}: the standard groups keep their color, new ones follow in order."""
    out, extra = {}, 0
    for n in names:
        if n in GROUP_ORDER:
            out[n] = GROUP_COLORS[GROUP_ORDER.index(n)]
        elif n == OTHER_GROUP:
            out[n] = ("#F1F5F9", "#94A3B8")
        else:
            out[n] = GROUP_COLORS[(len(GROUP_ORDER) + extra) % len(GROUP_COLORS)]
            extra += 1
    return out


def group_sort_key(name):
    if name in GROUP_ORDER:
        return (0, GROUP_ORDER.index(name), "")
    return (2, 0, name.lower()) if name == OTHER_GROUP else (1, 0, name.lower())


def month_budget(amount, period, days):
    """What a budget allows over a month of `days` days (weekly budgets scale by days / 7)."""
    return whole_dollars(Decimal(amount) * days / 7) if period == "week" else Decimal(amount)


def balance_sheet(conn, household_id, first, last):
    """Groups of rows {name, budget, spent, balance} for one month, plus totals.
    Reservoirs (savings), Income and Transfer are not part of the sheet."""
    days = (last - first).days + 1
    spent = spent_by_category(conn, household_id, first, last)
    skip = {r["category_id"] for r in conn.execute(
        "SELECT r.category_id FROM reservoirs r JOIN categories c ON c.id = r.category_id WHERE c.household_id = %s",
        (household_id,))}
    names = {r["id"]: r for r in conn.execute(
        "SELECT id, name, group_name FROM categories WHERE household_id = %s", (household_id,))}
    rows = {}
    for b in budgets_for(conn, household_id):
        if b["id"] in skip:
            continue
        rows[b["id"]] = {"id": b["id"], "name": b["name"], "group": b["group_name"] or OTHER_GROUP,
                         "budget": month_budget(b["amount"], b["period"], days), "budgeted": True}
    for cid, s in spent.items():          # spending in a category that has no budget yet
        c = names.get(cid)
        if cid in rows or cid in skip or not c or c["name"] in NOT_SPENDING:
            continue
        rows[cid] = {"id": cid, "name": c["name"], "group": c["group_name"] or OTHER_GROUP,
                     "budget": Decimal(0), "budgeted": False}
    loose = conn.execute(
        """SELECT COALESCE(SUM(-t.amount), 0) AS s FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE a.household_id = %s AND t.posted_on BETWEEN %s AND %s AND t.category_id IS NULL AND t.amount < 0""",
        (household_id, first, last)).fetchone()["s"]
    if loose:
        rows["loose"] = {"id": "loose", "name": "Needs a category", "group": OTHER_GROUP, "budget": Decimal(0), "budgeted": False}
        spent["loose"] = {"spent": loose}

    groups = {}
    for r in rows.values():
        r["spent"] = Decimal(spent.get(r["id"], {}).get("spent", 0))
        r["balance"] = r["budget"] - r["spent"]
        if not r["budget"] and not r["spent"]:
            continue                      # an unused $0 line is just noise on the sheet
        groups.setdefault(r["group"], []).append(r)
    style = group_style(sorted(groups, key=group_sort_key))
    out = []
    for name in sorted(groups, key=group_sort_key):
        items = sorted(groups[name], key=lambda r: (-r["budget"], r["name"].lower()))
        b, s = sum((r["budget"] for r in items), Decimal(0)), sum((r["spent"] for r in items), Decimal(0))
        out.append({"name": name, "rows": items, "budget": b, "spent": s, "balance": b - s,
                    "tint": style[name][0], "color": style[name][1]})
    totals = {k: sum((g[k] for g in out), Decimal(0)) for k in ("budget", "spent", "balance")}
    return out, totals

