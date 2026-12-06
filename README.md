# BudgetApp

A private budgeting app for households. Import bank and credit card CSVs, auto-categorize spending, set budgets per category, and get a monthly report.

Status: working prototype in progress. See [docs/initial-design.md](docs/initial-design.md) and the [Final Project Log](Final%20Project%20Log.md).

## Run it
Requires Docker Desktop.

```bash
cp .env.example .env        # then set POSTGRES_PASSWORD to anything
docker compose up --build   # first run builds the images and loads demo data
```

Open http://localhost:8000. It is only reachable from your own computer.

- Demo data: two fake households with accounts, categories, budgets and about three months of transactions. It loads automatically the first time.
- Demo mode: on the login page just press **Log in**. Any email works. Try `demo-b1@example.com` for a second household.
- Try importing the files in `samples/` (Chase, Capital One and Wells Fargo formats). Importing the same file twice adds nothing.
- Reset everything: `docker compose down -v && docker compose up --build`

## Live demo
1. Reset right before presenting, so the fake data runs up to yesterday and the current week starts empty.
2. Log in, show the weekly rings, then the Month view.
3. Import `samples/chase_live_demo.csv` into the **Chase** account. Its rows are dated Nov 30, 2026. For another date run `python3 scripts/make_demo_csv.py MM/DD/YYYY`.
4. The rings move: Eating out goes over budget, Gas grows, and Utilities flips from "Partly paid" to "Paid".
5. Optional, shows the AI: import `samples/chase_ai_demo.csv` (also into **Chase**). These stores aren't in the keyword rules, so the AI sorts three of them (they get an **AI** tag). One is left as "Needs a category". Pick a category from its dropdown on the Transactions tab and the app remembers it.

AI categorizing needs `OPENAI_API_KEY` in `.env` and an internet connection. Without either, imports still work and unknown stores just wait for you to categorize them. Only the bank's description text for a *new* store is sent (long numbers removed), never amounts, dates or account names.

## Connect a bank (Plaid, optional)
Without this the app works exactly as before with CSV import.

1. Make a free account at https://dashboard.plaid.com and copy your **client_id** and **Sandbox secret** (Developers → Keys).
2. Put them in `.env` as `PLAID_CLIENT_ID` and `PLAID_SECRET`. Leave `PLAID_ENV=sandbox`. Generate `PLAID_TOKEN_KEY` as shown in `.env.example`.
3. `docker compose up -d`, then Settings → **Connect a bank**. In Sandbox pick any bank and sign in with `user_good` / `pass_good` (fake data).
4. New transactions are pulled in automatically every few hours (`PLAID_SYNC_HOURS`), or press **Sync now**.

Your bank password goes only to Plaid's own window. The app stores an encrypted access token, never credentials. Plaid transactions go through the same store → rules → AI categorizer as CSV rows, and re-syncing never creates duplicates.

Real banks need `PLAID_ENV=production`, Plaid's production approval, and for Chase, Wells Fargo and Capital One an HTTPS redirect URI (`PLAID_REDIRECT_URI`), so localhost alone isn't enough for those.

## Privacy
- This repo contains no real financial data. Demo data is synthetic (`samples/` and the seed script).
- Real exports (`*.csv`, `data/`) and `.env` are gitignored.
