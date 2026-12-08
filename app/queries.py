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
        """SELECT c.id, c.name, b.period, b.amount, b.is_bill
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
