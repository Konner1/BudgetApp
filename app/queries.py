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


def whole_dollars(x):
    return Decimal(x).quantize(Decimal(1))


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
GROUP_COLORS = [("#E3EDEF", "#3D757F"), ("#F6EFE0", "#C8A665"), ("#E4ECE9", "#5D7D72"),
                ("#F0E4E8", "#6B384A"), ("#F2F5E1", "#C1CD7E"), ("#E8EFED", "#96B1A8")]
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
            out[n] = ("#EDF1EF", "#B8C4BF")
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



# ---------- net worth ----------

LIABILITY_TYPES = {"credit card", "debt", "loan", "mortgage"}


def is_liability(account_type):
    return (account_type or "").lower() in LIABILITY_TYPES


def accounts_with_balance(conn, household_id):
    rows = conn.execute(
        """SELECT id, institution, type, balance, balance_updated, plaid_account_id IS NULL AS manual
           FROM accounts WHERE household_id = %s ORDER BY institution""", (household_id,)).fetchall()
    for r in rows:
        r["liability"] = is_liability(r["type"])
    return rows


def networth_history(conn, household_id):
    """[(date, net worth)] using each account's latest known balance on each recorded day."""
    kinds = {r["id"]: is_liability(r["type"]) for r in conn.execute(
        "SELECT id, type FROM accounts WHERE household_id = %s", (household_id,))}
    snaps = conn.execute(
        """SELECT s.account_id, s.taken_on, s.balance FROM balance_snapshots s JOIN accounts a ON a.id = s.account_id
           WHERE a.household_id = %s ORDER BY s.taken_on""", (household_id,)).fetchall()
    latest, out, i = {}, [], 0
    for day in sorted({s["taken_on"] for s in snaps}):
        while i < len(snaps) and snaps[i]["taken_on"] <= day:
            latest[snaps[i]["account_id"]] = snaps[i]["balance"]
            i += 1
        out.append((day, sum((-b if kinds[a] else b for a, b in latest.items()), Decimal(0))))
    return out


def line_points(history, width=640, height=170, pad=14):
    """Pixel coordinates for the net worth line. Needs two or more days of history."""
    if len(history) < 2:
        return []
    lo, hi = min(v for _, v in history), max(v for _, v in history)
    span = float(hi - lo) or 1.0
    t0, t1 = history[0][0].toordinal(), history[-1][0].toordinal()
    pts = []
    for d, v in history:
        x = pad + (d.toordinal() - t0) / max(t1 - t0, 1) * (width - 2 * pad)
        y = height - pad - float(v - lo) / span * (height - 2 * pad)
        pts.append({"x": round(x, 1), "y": round(y, 1), "date": d, "value": v})
    return pts


# ---------- full summary: every category, every month ----------

def year_summary(conn, household_id, year, today):
    """Spending per category per month for one year, in the same groups as the balance sheet."""
    start, end = date(year, 1, 1), date(year, 12, 31)
    names = {r["id"]: r for r in conn.execute(
        "SELECT id, name, group_name FROM categories WHERE household_id = %s", (household_id,))}
    skip = {r["category_id"] for r in conn.execute(
        "SELECT r.category_id FROM reservoirs r JOIN categories c ON c.id = r.category_id WHERE c.household_id = %s",
        (household_id,))}
    cells = {}
    for r in conn.execute(
            """SELECT t.category_id, EXTRACT(month FROM t.posted_on)::int AS m, SUM(-t.amount) AS s
               FROM transactions t JOIN accounts a ON a.id = t.account_id
               WHERE a.household_id = %s AND t.posted_on BETWEEN %s AND %s
                 AND (t.category_id IS NOT NULL OR t.amount < 0) GROUP BY 1, 2""", (household_id, start, end)):
        key = r["category_id"] or "loose"
        cells.setdefault(key, [Decimal(0)] * 12)[r["m"] - 1] = r["s"]
    income = [Decimal(0)] * 12
    for r in conn.execute(
            """SELECT EXTRACT(month FROM t.posted_on)::int AS m, SUM(t.amount) AS s
               FROM transactions t JOIN accounts a ON a.id = t.account_id JOIN categories c ON c.id = t.category_id
               WHERE a.household_id = %s AND c.name = 'Income' AND t.posted_on BETWEEN %s AND %s GROUP BY 1""",
            (household_id, start, end)):
        income[r["m"] - 1] = r["s"]

    budgets = {b["id"]: b for b in budgets_for(conn, household_id)}
    lines = {}
    for key, vals in cells.items():
        if key == "loose":
            lines[key] = {"name": "Needs a category", "group": OTHER_GROUP, "vals": vals}
            continue
        c = names.get(key)
        if not c or key in skip or c["name"] in NOT_SPENDING:
            continue
        lines[key] = {"name": c["name"], "group": c["group_name"] or OTHER_GROUP, "vals": vals}
    for bid, b in budgets.items():        # a budgeted category with no spending still gets a row
        if bid not in lines and bid not in skip and b["amount"] > 0:
            lines[bid] = {"name": b["name"], "group": b["group_name"] or OTHER_GROUP, "vals": [Decimal(0)] * 12}

    last_month = 12 if year < today.year else (today.month if year == today.year else 0)
    for key, ln in lines.items():
        b = budgets.get(key)
        ln["over"] = [bool(b and b["amount"] > 0 and i < last_month and
                           ln["vals"][i] > month_budget(b["amount"], b["period"], calendar.monthrange(year, i + 1)[1]))
                      for i in range(12)]
        ln["total"] = sum(ln["vals"], Decimal(0))

    by_group = {}
    for ln in lines.values():
        by_group.setdefault(ln["group"], []).append(ln)
    style = group_style(sorted(by_group, key=group_sort_key))
    groups = []
    for name in sorted(by_group, key=group_sort_key):
        rows = sorted(by_group[name], key=lambda r: (-r["total"], r["name"].lower()))
        groups.append({"name": name, "rows": rows, "tint": style[name][0], "color": style[name][1],
                       "vals": [sum((r["vals"][i] for r in rows), Decimal(0)) for i in range(12)],
                       "total": sum((r["total"] for r in rows), Decimal(0))})
    spent = [sum((g["vals"][i] for g in groups), Decimal(0)) for i in range(12)]
    return {"groups": groups, "income": income, "spent": spent, "last_month": last_month,
            "income_total": sum(income, Decimal(0)), "spent_total": sum(spent, Decimal(0))}


def first_year(conn, household_id):
    r = conn.execute("SELECT MIN(EXTRACT(year FROM t.posted_on))::int AS y FROM transactions t "
                     "JOIN accounts a ON a.id = t.account_id WHERE a.household_id = %s", (household_id,)).fetchone()
    return r["y"]
