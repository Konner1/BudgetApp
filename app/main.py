import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import quote

import psycopg
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import db
import importer
import plaid
import queries as q
import seed

hasher = PasswordHasher()
DEMO_LOGIN = os.environ.get("DEMO_LOGIN", "0") == "1"   # demo mode: any login works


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
app.add_middleware(SessionMiddleware, secret_key=os.environ["SESSION_SECRET"],
                   same_site="lax", max_age=60 * 60 * 24 * 14)
app.mount("/static", StaticFiles(directory="static"), name="static")


class NotLoggedIn(Exception):
    pass


@app.exception_handler(NotLoggedIn)
async def _not_logged_in(request, exc):
    return RedirectResponse("/login", status_code=303)


def current_user(request: Request):
    uid = request.session.get("uid")
    if uid:
        try:
            with db.connect() as conn:
                user = conn.execute(
                    "SELECT u.id, u.email, u.household_id, h.name AS household "
                    "FROM users u JOIN households h ON h.id = u.household_id WHERE u.id = %s", (uid,)
                ).fetchone()
        except psycopg.Error:
            user = None
        if user:
            return user
    raise NotLoggedIn()


def page(request, template, user, active, **ctx):
    return templates.TemplateResponse(request, template, {"user": user, "active": active, **ctx})


def flash(path, **params):
    qs = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v)
    sep = "&" if "?" in path else "?"
    return RedirectResponse(f"{path}{sep}{qs}" if qs else path, status_code=303)


# ---------- login ----------

@app.get("/health")
def health():
    return {"ok": True}


@app.get("/login")
def login_page(request: Request, error: str | None = None):
    return templates.TemplateResponse(request, "login.html", {"error": error, "demo": DEMO_LOGIN})


@app.post("/login")
def login(request: Request, email: str = Form(""), password: str = Form("")):
    email = email.strip().lower()
    with db.connect() as conn:
        user = conn.execute("SELECT id, password_hash FROM users WHERE lower(email) = %s", (email,)).fetchone()
        if DEMO_LOGIN and not user:       # demo mode: anyone gets in as the first demo user
            user = conn.execute("SELECT id, password_hash FROM users ORDER BY email LIMIT 1").fetchone()
    if user and not DEMO_LOGIN:
        try:
            hasher.verify(user["password_hash"], password)
        except VerifyMismatchError:
            user = None
    if not user:
        return flash("/login", error="Email or password is incorrect.")
    request.session["uid"] = str(user["id"])
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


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
        accounts = conn.execute("SELECT id, institution, type FROM accounts WHERE household_id = %s ORDER BY institution",
                                (hid,)).fetchall()
    rings = [q.ring(b["name"], spent.get(b["id"], {}).get("spent", 0), b["amount"])
             for b in budgets if b["period"] == "week" and not b["is_bill"]]
    this_week = q.week_start(today)
    return page(request, "dashboard_week.html", user, "dashboard",
                rings=rings, total=total, loose=loose, accounts=accounts, msg=msg, error=error,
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
            "SELECT COALESCE(SUM(-t.amount) FILTER (WHERE COALESCE(c.name,'') NOT IN ('Income','Transfer')), 0) AS spent, "
            "COALESCE(SUM(t.amount) FILTER (WHERE c.name = 'Income'), 0) AS income, count(*) AS n " + base, args).fetchone()
        rows = months = by_cat = None
        if period == "year":
            found = {r["month"]: r for r in conn.execute(
                "SELECT date_trunc('month', t.posted_on)::date AS month, "
                "COALESCE(SUM(-t.amount) FILTER (WHERE COALESCE(c.name,'') NOT IN ('Income','Transfer')), 0) AS spent, "
                "COALESCE(SUM(t.amount) FILTER (WHERE c.name = 'Income'), 0) AS income " + base + " GROUP BY 1", args)}
            months = [{"month": date(start.year, i, 1), **{k: found.get(date(start.year, i, 1), {}).get(k, 0) for k in ("spent", "income")}}
                      for i in range(1, 13)]
            by_cat = conn.execute(
                "SELECT COALESCE(c.name, 'Uncategorized') AS name, SUM(-t.amount) AS spent " + base +
                " AND COALESCE(c.name,'') NOT IN ('Income','Transfer') GROUP BY 1 ORDER BY 2 DESC", args).fetchall()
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


@app.post("/import")
async def import_file(user=Depends(current_user), account_id: str = Form(...), next: str = Form("/transactions"),
                      file: UploadFile = File(...)):
    next = next if next in ("/transactions", "/dashboard") else "/transactions"
    text = (await file.read()).decode("utf-8-sig", errors="replace")
    try:
        with db.connect() as conn:
            r = importer.import_csv(conn, user["household_id"], account_id, text)
    except (ValueError, psycopg.Error) as e:
        return flash(next, error=str(e) if isinstance(e, ValueError) else "That didn't look like a bank CSV.")
    msg = f"Imported {file.filename}: {r['new']} new, {r['duplicates']} already imported."
    if r["ai"]:
        msg += f" AI sorted {r['ai']} new store{'s' if r['ai'] != 1 else ''}."
    return flash(next, msg=msg)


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
        members = conn.execute("SELECT email FROM users WHERE household_id = %s ORDER BY email",
                               (user["household_id"],)).fetchall()
        banks = conn.execute(
            "SELECT id, institution, last_synced_at, last_error FROM plaid_items WHERE household_id = %s "
            "ORDER BY institution", (user["household_id"],)).fetchall()
    return page(request, "settings.html", user, "settings", budgets=budgets, members=members, msg=msg, error=error,
                demo=DEMO_LOGIN, banks=banks, plaid_ready=plaid.available(), plaid_env=plaid.env())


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


@app.post("/settings/members")
def add_member(user=Depends(current_user), email: str = Form(...)):
    email = email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        return flash("/settings", error="Enter a valid email address.")
    try:
        with db.connect() as conn:
            conn.execute("INSERT INTO users (household_id, email, password_hash) VALUES (%s, %s, %s)",
                         (user["household_id"], email, hasher.hash("demo1234")))
            conn.commit()
    except psycopg.errors.UniqueViolation:
        return flash("/settings", error="That email already has an account.")
    return flash("/settings", msg=f"Added {email} to your household.")


# ---------- Plaid: connect a bank and keep it synced ----------

@app.post("/plaid/link-token")
def plaid_link_token(user=Depends(current_user)):
    """A short-lived token that lets this browser open Plaid's bank-login popup."""
    try:
        return {"link_token": plaid.create_link_token(user["id"])}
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
