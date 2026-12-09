# BudgetApp

A private budgeting dashboard that runs on your own computer. It pulls transactions from your banks (through Plaid), sorts them into categories, and shows how you're doing against your budgets.

Status: working prototype in progress. See [docs/initial-design.md](docs/initial-design.md) and the [Final Project Log](Final%20Project%20Log.md).

## Run it
Requires Docker Desktop.

```bash
cp .env.example .env        # then set POSTGRES_PASSWORD to anything
docker compose up --build   # first run builds the images and loads fake starter data
```

Open http://localhost:8000. There is no login: the app is for one person on one computer, and it only answers to `localhost`.

- Starter data: one fake household with accounts, categories, budgets and about three months of transactions. It loads automatically the first time.
- Stop: `docker compose down` (your data is kept). Start again: `docker compose up -d`.
- Reset everything, including connected banks: `docker compose down -v && docker compose up --build`

## Pages
- **Balance Sheet** (home): this month's budgets in groups (Housing, Food & dining...) with Category, Budget, Spent and Balance, with a small ring on each row showing how much of the budget is used. Spent is filled in automatically from your transactions; a negative balance shows in red.
- **Budget Setup**: add, change and delete budgets (monthly or weekly), choose each one's group, or add a list of suggested categories at $0.
- **Full Summary** (every category by month for the year), **Net Worth** (assets minus debts), **Transactions**, **Savings** (reservoirs, below) and **Settings** (bank connections).

## Connect a bank (Plaid)
1. Make a free account at https://dashboard.plaid.com and copy your **client_id** and **Sandbox secret** (Developers → Keys).
2. Put them in `.env` as `PLAID_CLIENT_ID` and `PLAID_SECRET`. Leave `PLAID_ENV=sandbox`. Generate `PLAID_TOKEN_KEY` as shown in `.env.example`.
3. `docker compose up -d`, then Settings → **Connect a bank**. In Sandbox pick any bank and sign in with `user_good` / `pass_good` (fake data).
4. New transactions are pulled in automatically every few hours (`PLAID_SYNC_HOURS`), or press **Sync now**.

Your bank password goes only to Plaid's own window. The app stores an encrypted access token, never credentials. Re-syncing never creates duplicates.

Real banks need `PLAID_ENV=production`, Plaid's production approval, and for Chase, Wells Fargo and Capital One an HTTPS redirect URI (`PLAID_REDIRECT_URI`), so localhost alone isn't enough for those.

## Savings: reservoirs
Savings page: your **income received** is divided into **reservoirs** (Car, MBA program, Kids...).
- A reservoir is a category. Money you assign to it piles up, spending categorized as it draws it down, and what's left rolls over.
- Income is whatever is categorized as Income. **Left to assign** = income minus what you've already divided up, and you can't assign more than that.
- Each reservoir can have a goal (shows a progress bar) and a monthly plan. "Fill in my monthly plan" pre-fills the boxes; nothing is added until you press Assign.

## How transactions get a category
1. A store you've seen before keeps its category (including any you fixed by hand).
2. New stores try the built-in keyword rules (`app/categorize.py`).
3. Still unknown? One batched call to OpenAI sorts them, if `OPENAI_API_KEY` is set. Only the bank's description text for the *new* store is sent (long numbers removed), never amounts, dates or account names.
4. Anything left shows as "Needs a category". Pick one from the dropdown on the Transactions tab and the app remembers it for that store.

## Privacy
- This repo contains no real financial data. The starter data is synthetic (`app/seed.py`).
- `.env` and `data/` are gitignored, so keys never reach GitHub.
- Bank access tokens are encrypted in the database with `PLAID_TOKEN_KEY`. Keep a private copy of that key: if it is lost, connected banks have to be reconnected.
- The app only answers requests addressed to `localhost`, and rejects form posts from other websites.
