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
    return RedirectResponse("/dashboard")


# ---------- dashboard: week ----------

@app.get("/dashboard")
def dashboard_week(request: Request, user=Depends(current_user), d: str | None = None, msg: str | None = None,
                   error: str | None = None):
    hid, today = user["household_id"], date.today()
    start = q.week_start(q.parse_iso(d) or today)
    end = start + timedelta(days=6)
    with db.connect() as conn:
        budgets = q.budgets_for(conn, hid)
        spent = q.spent_by_category(conn, hid, start, end)
        total = q.total_spent(conn, hid, start, end)
        loose = q.uncategorized_count(conn, hid, start, end)
    rings = [q.ring(b["name"], spent.get(b["id"], {}).get("spent", 0), b["amount"])
             for b in budgets if b["period"] == "week" and not b["is_bill"]]
    this_week = q.week_start(today)
    return page(request, "dashboard_week.html", user, "dashboard",
                rings=rings, total=total, loose=loose, msg=msg, error=error,
                title="This week" if start == this_week else "Week of " + f"{start:%b} {start.day}",
                range_label=short_range(start, end),
                prev=(start - timedelta(days=7)).isoformat(),
                next=(start + timedelta(days=7)).isoformat() if start < this_week else None)


# ---------- dashboard: month ----------

@app.get("/dashboard/month")
def dashboard_month(request: Request, user=Depends(current_user), m: str | None = None):
    hid, today = user["household_id"], date.today()
    first, last = q.month_bounds(q.parse_iso(f"{m}-01") if m else today)
    days = (last - first).days + 1
    weeks = q.weeks_in_month(first, last)
    with db.connect() as conn:
        budgets = q.budgets_for(conn, hid)
        month_spent = q.spent_by_category(conn, hid, first, last)
        week_spent = [q.spent_by_category(conn, hid, s, e) for s, e in weeks]

    spending, bills = [], []
    for b in budgets:
        spent = month_spent.get(b["id"], {}).get("spent", 0)
        if b["is_bill"]:
            bills.append({"name": b["name"], "amount": b["amount"],
                          **q.bill_status(spent, month_spent.get(b["id"], {}).get("last"), b["amount"])})
        elif b["period"] == "week":
            budget = q.whole_dollars(b["amount"] * days / 7)
            wk = []
            for (s, e), ws in zip(weeks, week_spent):
                wb = q.whole_dollars(b["amount"] * ((e - s).days + 1) / 7)
                wk.append({"label": short_range(s, e), "ring": q.ring(b["name"], ws.get(b["id"], {}).get("spent", 0), wb)})
            spending.append({"name": b["name"], "note": f"{usd0(b['amount'])} a week", "ring": q.ring(b["name"], spent, budget), "weeks": wk})
        else:
            spending.append({"name": b["name"], "note": "monthly budget", "ring": q.ring(b["name"], spent, b["amount"]), "weeks": []})

    this_month = today.replace(day=1)
    return page(request, "dashboard_month.html", user, "dashboard",
                spending=spending, bills=bills, title=f"{first:%B %Y}", is_current=(first == this_month),
                prev=(first - timedelta(days=1)).strftime("%Y-%m"),
                next=(last + timedelta(days=1)).strftime("%Y-%m") if first < this_month else None)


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
        budgets = q.budgets_for(conn, user["household_id"])
        banks = conn.execute(
            "SELECT id, institution, last_synced_at, last_error FROM plaid_items WHERE household_id = %s "
            "ORDER BY institution", (user["household_id"],)).fetchall()
    return page(request, "settings.html", user, "settings", budgets=budgets, msg=msg, error=error,
                banks=banks, plaid_ready=plaid.available(), plaid_env=plaid.env())


@app.post("/settings/budgets")
async def save_budgets(request: Request, user=Depends(current_user)):
    form = await request.form()
    with db.connect() as conn:
        for b in q.budgets_for(conn, user["household_id"]):
            raw = str(form.get(f"b_{b['id']}", "")).replace("$", "").replace(",", "").strip()
            try:
                amount = Decimal(raw)
            except Exception:
                return flash("/settings", error=f"'{raw}' isn't a valid amount for {b['name']}.")
            if amount < 0:
                return flash("/settings", error=f"{b['name']} can't be negative.")
            conn.execute("UPDATE budgets SET amount = %s WHERE category_id = %s", (amount, b["id"]))
        conn.commit()
    return flash("/settings", msg="Budgets saved.")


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
