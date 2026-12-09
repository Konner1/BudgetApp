import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import quote, urlparse

import psycopg
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import db
import plaid
import queries as q
import seed

LOCAL_HOSTS = {"localhost", "127.0.0.1"}


def usd0(v):
    v = Decimal(v)
    return f"{'-' if v < 0 else ''}${abs(v):,.0f}"


def usd2(v):
    v = Decimal(v)
    return f"{'-' if v < 0 else ''}${abs(v):,.2f}"


def short_range(start, end):
    if start == end:
        return f"{start:%b} {start.day}"
    if start.month == end.month:
        return f"{start:%b} {start.day} – {end.day}"
    return f"{start:%b} {start.day} – {end:%b} {end.day}"


templates = Jinja2Templates(directory="templates")
templates.env.filters.update(usd0=usd0, usd2=usd2)
templates.env.globals["short_range"] = short_range


@asynccontextmanager
async def lifespan(app):
    with db.connect() as conn:
        db.migrate(conn)
        seed.ensure_seeded(conn)
    task = asyncio.create_task(_auto_sync()) if plaid.available() else None
    yield
    if task:
        task.cancel()


async def _auto_sync():
    """Keep connected banks up to date: shortly after start, then every PLAID_SYNC_HOURS (default 6)."""
    hours = max(float(os.environ.get("PLAID_SYNC_HOURS", "6")), 0.25)
    await asyncio.sleep(20)
    while True:
        await asyncio.to_thread(plaid.sync_all, db.connect)
        await asyncio.sleep(hours * 3600)


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def local_only(request: Request, call_next):
    """There is no login: this app is for one person on one computer. These checks keep it that way
    even if the port were reachable some other way, and stop other websites from poking it."""
    if (request.headers.get("host") or "").split(":")[0] not in LOCAL_HOSTS:
        return PlainTextResponse("Not allowed", status_code=403)          # blocks DNS-rebinding tricks
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).hostname not in LOCAL_HOSTS:       # blocks other sites posting to us
            return PlainTextResponse("Not allowed", status_code=403)
    return await call_next(request)


def current_user():
    """The one household this app tracks (no accounts or logins). Prefers the one with a connected bank."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT h.id AS household_id, h.name AS household FROM households h "
            "ORDER BY EXISTS (SELECT 1 FROM plaid_items i WHERE i.household_id = h.id) DESC, h.name LIMIT 1").fetchone()
    if not row:
        raise RuntimeError("No household yet.")
    return row


def page(request, template, user, active, **ctx):
    return templates.TemplateResponse(request, template, {"user": user, "active": active, **ctx})


def flash(path, **params):
    qs = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v)
    sep = "&" if "?" in path else "?"
    return RedirectResponse(f"{path}{sep}{qs}" if qs else path, status_code=303)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/")
def home():
    return RedirectResponse("/balance")


@app.get("/dashboard")
def old_dashboard():
    return RedirectResponse("/balance")


# ---------- transactions ----------

def period_range(period, anchor):
    if period == "week":
        s = q.week_start(anchor)
        return s, s + timedelta(days=6), short_range(s, s + timedelta(days=6)) + f", {s.year}", s - timedelta(days=7), s + timedelta(days=7)
    if period == "year":
        s, e = date(anchor.year, 1, 1), date(anchor.year, 12, 31)
        return s, e, str(anchor.year), date(anchor.year - 1, 1, 1), date(anchor.year + 1, 1, 1)
    s, e = q.month_bounds(anchor)
    return s, e, f"{s:%B %Y}", (s - timedelta(days=1)).replace(day=1), e + timedelta(days=1)


@app.get("/transactions")
def transactions(request: Request, user=Depends(current_user), account: str = "all", period: str = "month",
                 d: str | None = None, msg: str | None = None, error: str | None = None):
    hid, today = user["household_id"], date.today()
    period = period if period in ("week", "month", "year") else "month"
    anchor = q.parse_iso(d) or today
    start, end, label, prev, nxt = period_range(period, anchor)
    with db.connect() as conn:
        accounts = conn.execute("SELECT id, institution, type FROM accounts WHERE household_id = %s ORDER BY institution",
                                (hid,)).fetchall()
        acct_id = None
        try:
            acct_id = str(uuid.UUID(account)) if account != "all" else None
        except ValueError:
            pass
        if acct_id and acct_id not in {str(a["id"]) for a in accounts}:
            acct_id = None
        where = "a.household_id = %s AND t.posted_on BETWEEN %s AND %s" + (" AND a.id = %s" if acct_id else "")
        args = [hid, start, end] + ([acct_id] if acct_id else [])
        base = """FROM transactions t JOIN accounts a ON a.id = t.account_id
                  LEFT JOIN categories c ON c.id = t.category_id LEFT JOIN merchants m ON m.id = t.merchant_id
                  WHERE """ + where
        totals = conn.execute(
            "SELECT COALESCE(SUM(-t.amount) FILTER (WHERE COALESCE(c.name,'') NOT IN ('Income','Transfer') AND (t.category_id IS NOT NULL OR t.amount < 0)), 0) AS spent, "
            "COALESCE(SUM(t.amount) FILTER (WHERE c.name = 'Income'), 0) AS income, count(*) AS n " + base, args).fetchone()
        rows = months = by_cat = None
        if period == "year":
            found = {r["month"]: r for r in conn.execute(
                "SELECT date_trunc('month', t.posted_on)::date AS month, "
                "COALESCE(SUM(-t.amount) FILTER (WHERE COALESCE(c.name,'') NOT IN ('Income','Transfer') AND (t.category_id IS NOT NULL OR t.amount < 0)), 0) AS spent, "
                "COALESCE(SUM(t.amount) FILTER (WHERE c.name = 'Income'), 0) AS income " + base + " GROUP BY 1", args)}
            months = [{"month": date(start.year, i, 1), **{k: found.get(date(start.year, i, 1), {}).get(k, 0) for k in ("spent", "income")}}
                      for i in range(1, 13)]
            by_cat = conn.execute(
                "SELECT COALESCE(c.name, 'Uncategorized') AS name, SUM(-t.amount) AS spent " + base +
                " AND COALESCE(c.name,'') NOT IN ('Income','Transfer') AND (t.category_id IS NOT NULL OR t.amount < 0) GROUP BY 1 ORDER BY 2 DESC", args).fetchall()
        else:
            rows = conn.execute(
                "SELECT t.posted_on, t.amount, t.description, a.institution, m.id AS merchant_id, m.name_norm AS merchant, "
                "m.source, t.category_id, c.name AS category "
                + base + " ORDER BY t.posted_on DESC, t.description LIMIT 500", args).fetchall()
        category_list = conn.execute("SELECT id, name FROM categories WHERE household_id = %s ORDER BY name", (hid,)).fetchall()
    return page(request, "transactions.html", user, "transactions",
                categories=category_list,
                return_to=f"/transactions?period={period}&account={acct_id or 'all'}&d={start.isoformat()}",
                accounts=accounts, account=acct_id or "all", period=period, label=label,
                prev=prev.isoformat(), next=nxt.isoformat() if nxt <= today or period == "year" and nxt.year <= today.year else None,
                rows=rows, months=months, by_cat=by_cat, totals=totals, msg=msg, error=error)


@app.post("/merchants/{merchant_id}/category")
def set_merchant_category(merchant_id: str, user=Depends(current_user), category_id: str = Form(""),
                          next: str = Form("/transactions")):
    """Fix a store's category. Every transaction from that store follows, and so will future imports."""
    next = next if next.startswith("/transactions") else "/transactions"
    try:
        with db.connect() as conn:
            merchant = conn.execute("SELECT id, name_norm FROM merchants WHERE id = %s AND household_id = %s",
                                    (merchant_id, user["household_id"])).fetchone()
            category = conn.execute("SELECT id, name FROM categories WHERE id = %s AND household_id = %s",
                                    (category_id, user["household_id"])).fetchone() if category_id else None
            if not merchant or (category_id and not category):
                return flash(next, error="Couldn't find that store or category.")
            cat_id = category["id"] if category else None
            conn.execute("UPDATE merchants SET category_id = %s, source = 'manual' WHERE id = %s", (cat_id, merchant["id"]))
            n = conn.execute("UPDATE transactions SET category_id = %s WHERE merchant_id = %s", (cat_id, merchant["id"])).rowcount
            conn.commit()
    except psycopg.Error:
        return flash(next, error="Couldn't save that change.")
    what = category["name"] if category else "no category"
    return flash(next, msg=f"{merchant['name_norm']} is now {what} ({n} transaction{'s' if n != 1 else ''}). Future imports will follow it.")


# ---------- settings ----------

@app.get("/settings")
def settings(request: Request, user=Depends(current_user), msg: str | None = None, error: str | None = None):
    with db.connect() as conn:
        banks = conn.execute(
            "SELECT id, institution, last_synced_at, last_error FROM plaid_items WHERE household_id = %s "
            "ORDER BY institution", (user["household_id"],)).fetchall()
    return page(request, "settings.html", user, "settings", msg=msg, error=error,
                banks=banks, plaid_ready=plaid.available(), plaid_env=plaid.env())


# ---------- savings: income divided into reservoirs ----------

def money(raw):
    """'$1,200.50' -> Decimal. Blank -> 0. Anything else raises ValueError."""
    raw = str(raw or "").replace("$", "").replace(",", "").strip()
    if not raw:
        return Decimal(0)
    try:
        value = Decimal(raw)
    except Exception:
        raise ValueError(f"'{raw}' isn't a valid amount.")
    if not value.is_finite() or value < 0 or value > Decimal("99999999"):
        raise ValueError(f"'{raw}' isn't a valid amount.")
    return value.quantize(Decimal("0.01"))


@app.get("/savings")
def savings(request: Request, user=Depends(current_user), msg: str | None = None, error: str | None = None):
    hid, today = user["household_id"], date.today()
    first, last = q.month_bounds(today)
    with db.connect() as conn:
        reservoirs = q.reservoirs_for(conn, hid)
        income = q.income_total(conn, hid)
        income_month = q.income_total(conn, hid, first, last)
        assigned = q.allocated_total(conn, hid)
    return page(request, "savings.html", user, "savings", reservoirs=reservoirs, income=income,
                income_month=income_month, assigned=assigned, left=income - assigned,
                total_saved=sum((r["balance"] for r in reservoirs), Decimal(0)),
                month_label=f"{today:%B}", msg=msg, error=error)


@app.post("/savings/reservoirs")
def create_reservoir(user=Depends(current_user), name: str = Form(""), goal: str = Form(""), monthly: str = Form("")):
    name = " ".join(name.split())[:40]
    if not name:
        return flash("/savings", error="Give the reservoir a name.")
    try:
        goal_amount, monthly_amount = money(goal), money(monthly)
    except ValueError as e:
        return flash("/savings", error=str(e))
    hid = user["household_id"]
    with db.connect() as conn:
        cat = conn.execute("SELECT id FROM categories WHERE household_id = %s AND lower(name) = lower(%s)",
                           (hid, name)).fetchone()
        if cat and conn.execute("SELECT 1 FROM reservoirs WHERE category_id = %s", (cat["id"],)).fetchone():
            return flash("/savings", error=f"You already have a reservoir called {name}.")
        if not cat:
            cat = conn.execute("INSERT INTO categories (household_id, name) VALUES (%s, %s) RETURNING id",
                               (hid, name)).fetchone()
        conn.execute("INSERT INTO reservoirs (category_id, monthly_amount, goal_amount) VALUES (%s, %s, %s)",
                     (cat["id"], monthly_amount, goal_amount or None))
        conn.commit()
    return flash("/savings", msg=f"Created {name}. Categorize spending as {name} and it draws from this reservoir.")


@app.post("/savings/allocate")
async def allocate_income(request: Request, user=Depends(current_user)):
    """Divide income that hasn't been assigned yet among the reservoirs."""
    form, hid = await request.form(), user["household_id"]
    with db.connect() as conn:
        reservoirs = q.reservoirs_for(conn, hid)
        amounts = {}
        for r in reservoirs:
            try:
                amount = money(form.get(f"a_{r['id']}"))
            except ValueError as e:
                return flash("/savings", error=f"{r['name']}: {e}")
            if amount:
                amounts[r["id"]] = amount
        total = sum(amounts.values(), Decimal(0))
        if not total:
            return flash("/savings", error="Enter an amount for at least one reservoir.")
        left = q.income_total(conn, hid) - q.allocated_total(conn, hid)
        if total > left:
            return flash("/savings", error=f"You only have {usd2(max(left, 0))} left to assign, and that adds up to {usd2(total)}.")
        for cat_id, amount in amounts.items():
            conn.execute("INSERT INTO allocations (household_id, category_id, amount) VALUES (%s, %s, %s)",
                         (hid, cat_id, amount))
        conn.commit()
    return flash("/savings", msg=f"Assigned {usd2(total)} to {len(amounts)} reservoir{'s' if len(amounts) != 1 else ''}.")


@app.post("/savings/reservoirs/{category_id}/remove")
def remove_reservoir(category_id: str, user=Depends(current_user)):
    """Stop tracking a reservoir. Its assigned money goes back to 'left to assign'. The category stays."""
    try:
        with db.connect() as conn:
            cat = conn.execute("SELECT c.id, c.name FROM categories c JOIN reservoirs r ON r.category_id = c.id "
                               "WHERE c.id = %s AND c.household_id = %s", (category_id, user["household_id"])).fetchone()
            if not cat:
                return flash("/savings", error="Couldn't find that reservoir.")
            conn.execute("DELETE FROM allocations WHERE category_id = %s", (cat["id"],))
            conn.execute("DELETE FROM reservoirs WHERE category_id = %s", (cat["id"],))
            conn.commit()
    except psycopg.Error:
        return flash("/savings", error="Couldn't remove that reservoir.")
    return flash("/savings", msg=f"Removed {cat['name']}. Its money is back in 'left to assign'.")


# ---------- Plaid: connect a bank and keep it synced ----------

@app.post("/plaid/link-token")
def plaid_link_token(user=Depends(current_user)):
    """A short-lived token that lets this browser open Plaid's bank-login popup."""
    try:
        return {"link_token": plaid.create_link_token(user["household_id"])}
    except plaid.PlaidError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/plaid/exchange")
async def plaid_exchange(request: Request, user=Depends(current_user)):
    """Plaid Link finished. Trade its one-time token for a stored (encrypted) connection, then pull transactions."""
    body = await request.json()
    public_token = str(body.get("public_token", ""))
    if not public_token:
        return JSONResponse({"error": "Missing token."}, status_code=400)
    try:
        access_token, plaid_item_id = plaid.exchange_public_token(public_token)
        with db.connect() as conn:
            item_id = plaid.save_new_item(conn, user["household_id"], access_token, plaid_item_id,
                                          plaid.clean_institution(str(body.get("institution", ""))))
            if not item_id:
                return JSONResponse({"error": "That bank is already connected to another household."}, status_code=400)
            try:
                r = plaid.sync_item(conn, item_id)
            except plaid.PlaidError:
                r = None   # a brand-new link can take a minute; the background sync will pick it up
    except plaid.PlaidError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    msg = "Bank connected." + (f" Pulled in {r['new']} transactions." if r else " Transactions will appear shortly.")
    if r and r["ai"]:
        msg += f" AI sorted {r['ai']} new store{'s' if r['ai'] != 1 else ''}."
    return {"ok": True, "message": msg}


@app.post("/plaid/sync")
def plaid_sync(user=Depends(current_user)):
    try:
        with db.connect() as conn:
            totals, problems = plaid.sync_household(conn, user["household_id"])
    except psycopg.Error:
        return flash("/settings", error="Couldn't sync right now.")
    if problems:
        return flash("/settings", error=problems[0])
    return flash("/settings", msg=f"Synced: {totals['new']} new transaction{'s' if totals['new'] != 1 else ''}.")


@app.post("/plaid/items/{item_id}/disconnect")
def plaid_disconnect(item_id: str, user=Depends(current_user)):
    try:
        with db.connect() as conn:
            ok = plaid.disconnect(conn, user["household_id"], item_id)
    except psycopg.Error:
        ok = False
    return flash("/settings", msg="Bank disconnected. Your past transactions were kept.") if ok else \
        flash("/settings", error="Couldn't find that bank.")


# ---------- balance sheet ----------

@app.get("/balance")
def balance(request: Request, user=Depends(current_user), m: str | None = None, msg: str | None = None,
            error: str | None = None):
    hid, today = user["household_id"], date.today()
    first, last = q.month_bounds(q.parse_iso(f"{m}-01") if m else today)
    with db.connect() as conn:
        groups, totals = q.balance_sheet(conn, hid, first, last)
        loose = q.uncategorized_count(conn, hid, first, last)
        has_budgets = conn.execute("SELECT count(*) AS n FROM budgets b JOIN categories c ON c.id = b.category_id "
                                   "WHERE c.household_id = %s", (hid,)).fetchone()["n"]
    this_month = today.replace(day=1)
    return page(request, "balance.html", user, "balance", groups=groups, totals=totals, loose=loose,
                has_budgets=has_budgets,
                title=f"{first:%B %Y}", is_current=(first == this_month), msg=msg, error=error,
                prev=(first - timedelta(days=1)).strftime("%Y-%m"),
                next=(last + timedelta(days=1)).strftime("%Y-%m") if first < this_month else None)


# ---------- budget setup: add, change and remove budgets ----------

RESERVED = {"income", "transfer"}


def clean_name(raw, limit=40):
    return " ".join(str(raw or "").split())[:limit]


def group_choices(conn, hid):
    used = {r["group_name"] for r in conn.execute(
        "SELECT DISTINCT group_name FROM categories WHERE household_id = %s AND group_name IS NOT NULL", (hid,))}
    return sorted(used | set(q.GROUP_ORDER), key=q.group_sort_key)


@app.get("/budget")
def budget_setup(request: Request, user=Depends(current_user), msg: str | None = None, error: str | None = None):
    hid = user["household_id"]
    with db.connect() as conn:
        budgets = q.budgets_for(conn, hid)
        reserved = {r["category_id"] for r in conn.execute(
            "SELECT r.category_id FROM reservoirs r JOIN categories c ON c.id = r.category_id WHERE c.household_id = %s", (hid,))}
        choices = group_choices(conn, hid)
    by_group = {}
    for b in budgets:
        if b["id"] not in reserved:
            by_group.setdefault(b["group_name"] or q.OTHER_GROUP, []).append(b)
    style = q.group_style(sorted(by_group, key=q.group_sort_key))
    groups = [{"name": n, "rows": by_group[n], "tint": style[n][0], "color": style[n][1]}
              for n in sorted(by_group, key=q.group_sort_key)]
    return page(request, "budget.html", user, "budget", groups=groups, choices=choices, msg=msg, error=error,
                total=sum((b["amount"] for g in groups for b in g["rows"] if b["period"] == "month"), Decimal(0)))


def parse_budget_fields(amount, period, group):
    if period not in ("week", "month"):
        raise ValueError("Pick per week or per month.")
    group = clean_name(group)
    return money(amount), period, (None if group.lower() == q.OTHER_GROUP.lower() else group or None)


@app.post("/budget/save")
async def save_budget(request: Request, user=Depends(current_user)):
    form = await request.form()
    with db.connect() as conn:
        for b in q.budgets_for(conn, user["household_id"]):
            cid = str(b["id"])
            if f"a_{cid}" not in form:
                continue                      # a reservoir or a row this page didn't show
            try:
                amount, period, group = parse_budget_fields(form.get(f"a_{cid}"), form.get(f"p_{cid}"), form.get(f"g_{cid}"))
            except ValueError as e:
                return flash("/budget", error=f"{b['name']}: {e}")
            conn.execute("UPDATE budgets SET amount = %s, period = %s WHERE category_id = %s", (amount, period, b["id"]))
            conn.execute("UPDATE categories SET group_name = %s WHERE id = %s", (group, b["id"]))
        conn.commit()
    return flash("/budget", msg="Budgets saved.")


@app.post("/budget/add")
def add_budget(user=Depends(current_user), name: str = Form(""), group: str = Form(""), amount: str = Form(""),
               period: str = Form("month")):
    name = clean_name(name)
    if not name:
        return flash("/budget", error="Give the budget a name.")
    if name.lower() in RESERVED:
        return flash("/budget", error=f"'{name}' is tracked automatically, so it can't be a budget.")
    try:
        amount, period, group = parse_budget_fields(amount, period, group)
    except ValueError as e:
        return flash("/budget", error=str(e))
    hid = user["household_id"]
    with db.connect() as conn:
        cat = conn.execute("SELECT id, name FROM categories WHERE household_id = %s AND lower(name) = lower(%s)",
                           (hid, name)).fetchone()
        if cat and conn.execute("SELECT 1 FROM reservoirs WHERE category_id = %s", (cat["id"],)).fetchone():
            return flash("/budget", error=f"{cat['name']} is a savings reservoir. Manage it on the Savings page.")
        if cat and conn.execute("SELECT 1 FROM budgets WHERE category_id = %s", (cat["id"],)).fetchone():
            return flash("/budget", error=f"{cat['name']} already has a budget. Change it in the list below.")
        if not cat:
            cat = conn.execute("INSERT INTO categories (household_id, name) VALUES (%s, %s) RETURNING id, name",
                               (hid, name)).fetchone()
        conn.execute("UPDATE categories SET group_name = %s WHERE id = %s", (group, cat["id"]))
        conn.execute("INSERT INTO budgets (category_id, period, amount, sort_order) VALUES "
                     "(%s, %s, %s, (SELECT COALESCE(MAX(b.sort_order), 0) + 1 FROM budgets b "
                     "JOIN categories c ON c.id = b.category_id WHERE c.household_id = %s))",
                     (cat["id"], period, amount, hid))
        conn.commit()
    return flash("/budget", msg=f"Added {cat['name']}.")


@app.post("/budget/starter")
def starter_budgets(user=Depends(current_user)):
    """Add the suggested categories that aren't there yet, at $0, so you only have to fill in amounts."""
    hid, added = user["household_id"], 0
    with db.connect() as conn:
        taken = {r["name"].lower() for r in conn.execute("SELECT name FROM categories WHERE household_id = %s", (hid,))}
        order = conn.execute("SELECT COALESCE(MAX(b.sort_order), 0) AS n FROM budgets b JOIN categories c "
                             "ON c.id = b.category_id WHERE c.household_id = %s", (hid,)).fetchone()["n"]
        for group, names in q.STARTER.items():
            for name in names:
                if name.lower() in taken:
                    continue
                cid = conn.execute("INSERT INTO categories (household_id, name, group_name) VALUES (%s, %s, %s) RETURNING id",
                                   (hid, name, group)).fetchone()["id"]
                order += 1
                conn.execute("INSERT INTO budgets (category_id, period, amount, sort_order) VALUES (%s, 'month', 0, %s)",
                             (cid, order))
                added += 1
        conn.commit()
    return flash("/budget", msg=f"Added {added} suggested categories at $0. Fill in the amounts you want." if added
                 else "All the suggested categories are already there.")


@app.post("/budget/{category_id}/remove")
def remove_budget(category_id: str, user=Depends(current_user)):
    """Removes the budget only. The category stays, so past transactions keep their label."""
    try:
        uuid.UUID(category_id)
    except ValueError:
        return flash("/budget", error="Couldn't find that budget.")
    with db.connect() as conn:
        cat = conn.execute("SELECT name FROM categories WHERE id = %s AND household_id = %s",
                           (category_id, user["household_id"])).fetchone()
        n = conn.execute("DELETE FROM budgets WHERE category_id = %s AND EXISTS "
                         "(SELECT 1 FROM categories c WHERE c.id = %s AND c.household_id = %s)",
                         (category_id, category_id, user["household_id"])).rowcount if cat else 0
        conn.commit()
    return flash("/budget", msg=f"Removed the {cat['name']} budget.") if n else flash("/budget", error="Couldn't find that budget.")


# ---------- full summary: the whole year, month by month ----------

MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


@app.get("/summary")
def summary(request: Request, user=Depends(current_user), y: str | None = None):
    hid, today = user["household_id"], date.today()
    year = int(y) if y and y.isdigit() and 2000 <= int(y) <= today.year else today.year
    with db.connect() as conn:
        data = q.year_summary(conn, hid, year, today)
        earliest = q.first_year(conn, hid) or today.year
    n = data["last_month"]
    return page(request, "summary.html", user, "summary", data=data, year=year, months=MONTH_NAMES,
                avg=(lambda total: total / n if n else None),
                prev=year - 1 if year > earliest else None, next=year + 1 if year < today.year else None)


# ---------- net worth ----------

@app.get("/networth")
def networth(request: Request, user=Depends(current_user), msg: str | None = None, error: str | None = None):
    hid = user["household_id"]
    with db.connect() as conn:
        accounts = q.accounts_with_balance(conn, hid)
        history = q.networth_history(conn, hid)
    assets = [a for a in accounts if not a["liability"]]
    debts = [a for a in accounts if a["liability"]]
    total_assets = sum((a["balance"] or 0 for a in assets), Decimal(0))
    total_debts = sum((a["balance"] or 0 for a in debts), Decimal(0))
    pts = q.line_points(history)
    change = (history[-1][1] - history[0][1]) if len(history) > 1 else None
    return page(request, "networth.html", user, "networth", assets=assets, debts=debts, total_assets=total_assets,
                total_debts=total_debts, net=total_assets - total_debts, pts=pts, change=change,
                since=history[0][0] if history else None, msg=msg, error=error,
                missing=[a for a in accounts if a["balance"] is None],
                line=" ".join(f"{p['x']},{p['y']}" for p in pts),
                low=min((v for _, v in history), default=None), high=max((v for _, v in history), default=None))


def record_balance(conn, account_id, amount):
    conn.execute("UPDATE accounts SET balance = %s, balance_updated = now() WHERE id = %s", (amount, account_id))
    conn.execute("INSERT INTO balance_snapshots (account_id, taken_on, balance) VALUES (%s, CURRENT_DATE, %s) "
                 "ON CONFLICT (account_id, taken_on) DO UPDATE SET balance = EXCLUDED.balance", (account_id, amount))


def manual_account(conn, hid, account_id):
    """An account you typed in yourself (bank-linked ones update on their own)."""
    try:
        uuid.UUID(account_id)
    except ValueError:
        return None
    return conn.execute("SELECT id, institution FROM accounts WHERE id = %s AND household_id = %s "
                        "AND plaid_account_id IS NULL", (account_id, hid)).fetchone()


@app.post("/networth/accounts")
def add_manual_account(user=Depends(current_user), name: str = Form(""), kind: str = Form("asset"),
                       balance: str = Form("")):
    name = clean_name(name, 60)
    if not name:
        return flash("/networth", error="Give the account a name.")
    if kind not in ("asset", "debt"):
        return flash("/networth", error="Pick asset or debt.")
    try:
        amount = money(balance)
    except ValueError as e:
        return flash("/networth", error=str(e))
    with db.connect() as conn:
        acct = conn.execute("INSERT INTO accounts (household_id, institution, type) VALUES (%s, %s, %s) RETURNING id",
                            (user["household_id"], name, "debt" if kind == "debt" else "asset")).fetchone()
        record_balance(conn, acct["id"], amount)
        conn.commit()
    return flash("/networth", msg=f"Added {name}.")


@app.post("/networth/accounts/{account_id}/balance")
def set_account_balance(account_id: str, user=Depends(current_user), balance: str = Form("")):
    try:
        amount = money(balance)
    except ValueError as e:
        return flash("/networth", error=str(e))
    with db.connect() as conn:
        acct = manual_account(conn, user["household_id"], account_id)
        if not acct:
            return flash("/networth", error="That account updates itself from your bank.")
        record_balance(conn, acct["id"], amount)
        conn.commit()
    return flash("/networth", msg=f"Updated {acct['institution']}.")


@app.post("/networth/accounts/{account_id}/remove")
def remove_manual_account(account_id: str, user=Depends(current_user)):
    """Deletes an account you typed in, together with its transactions and balance history."""
    with db.connect() as conn:
        acct = manual_account(conn, user["household_id"], account_id)
        if not acct:
            return flash("/networth", error="Couldn't find that account.")
        conn.execute("DELETE FROM accounts WHERE id = %s", (acct["id"],))
        conn.commit()
    return flash("/networth", msg=f"Removed {acct['institution']}.")
