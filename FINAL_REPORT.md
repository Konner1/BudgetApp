# BudgetApp: Final Report

CS 452 Final Project · Konner Kinghorn · Repo: https://github.com/Konner1/BudgetApp

## Project summary

BudgetApp is a private budgeting dashboard that runs on my own computer. It pulls transactions from my banks through Plaid, sorts them into categories (using embedded vectors generated from OpenAI), and shows me where my money went against the budgets I set: a monthly balance sheet, a full-year summary, savings "reservoirs," and net worth.

## Diagrams

### System design

```mermaid
flowchart LR
    subgraph Browser
        UI[Pages: Balance Sheet, Full Summary,<br/>Budget Setup, Transactions,<br/>Savings, Net Worth, Settings]
    end
    subgraph "My computer (Docker Compose)"
        APP["App container<br/>Python + FastAPI + Jinja2"]
        DB[("Postgres 16 container<br/>volume: pgdata")]
        ENV[".env (gitignored)<br/>Plaid + OpenAI keys,<br/>token encryption key"]
    end
    PLAID[Plaid API]
    OPENAI[OpenAI API]
    BANK[My bank]

    UI <-->|"localhost:8000 only"| APP
    APP <--> DB
    ENV -.-> APP
    UI -->|"Plaid Link window<br/>(bank login happens here)"| PLAID
    PLAID <--> BANK
    APP -->|"sync every 6 h:<br/>new transactions + balances"| PLAID
    APP -->|"new store names only"| OPENAI
```

### How a transaction gets its category

```mermaid
flowchart TD
    A[New transaction from Plaid sync] --> B{Store seen before?}
    B -- yes --> C[Reuse its saved category<br/>including my manual fixes]
    B -- no --> D{Keyword rule matches?<br/>e.g. CHEVRON = Gas}
    D -- yes --> E[Use the rule's category]
    D -- no --> F{OpenAI key set?}
    F -- yes --> G["One batched OpenAI call<br/>(store text only, no amounts/dates)"]
    F -- no --> H[Needs a category]
    G -- "answered" --> I[AI category, saved for that store]
    G -- "unknown / error" --> H
    H --> J[I pick a category on the Transactions page<br/>and the store remembers it]
```

### Database (ERD)

```mermaid
erDiagram
    households ||--o{ accounts : owns
    households ||--o{ categories : defines
    households ||--o{ merchants : knows
    households ||--o{ plaid_items : connects
    households ||--o{ allocations : makes
    plaid_items ||--o{ accounts : "provides"
    accounts ||--o{ transactions : contains
    accounts ||--o{ balance_snapshots : "recorded daily"
    merchants ||--o{ transactions : "labels"
    categories ||--o{ transactions : classifies
    categories ||--o{ merchants : "default for"
    categories ||--o| budgets : limits
    categories ||--o| reservoirs : "can be a"
    categories ||--o{ allocations : "receives"

    households { uuid id PK
        text name }
    plaid_items { uuid id PK
        uuid household_id FK
        text plaid_item_id
        text access_token_enc "encrypted"
        text cursor
        timestamptz last_synced_at }
    accounts { uuid id PK
        uuid household_id FK
        uuid plaid_item_id FK
        text institution
        text type
        numeric balance }
    balance_snapshots { uuid account_id PK
        date taken_on PK
        numeric balance }
    categories { uuid id PK
        uuid household_id FK
        text name
        text group_name }
    merchants { uuid id PK
        uuid household_id FK
        text name_norm
        uuid category_id FK
        text source "rule, ai or manual" }
    transactions { uuid id PK
        uuid account_id FK
        uuid merchant_id FK
        uuid category_id FK
        date posted_on
        numeric amount
        text dedupe_hash }
    budgets { uuid id PK
        uuid category_id FK
        text period "week or month"
        numeric amount }
    reservoirs { uuid category_id PK
        numeric monthly_amount
        numeric goal_amount }
    allocations { uuid id PK
        uuid household_id FK
        uuid category_id FK
        numeric amount
        date allocated_on }
```

## Demo video


https://github.com/user-attachments/assets/5693fd41-5412-4532-9c97-2e77fbbea396


About 50 seconds: connecting a bank through Plaid's sandbox, the Balance Sheet, Budget Setup (adding and removing a budget), the Full Summary, Savings, and Net Worth. All data in the video is Plaid's fake sandbox data. If the player doesn't load, open [docs/demo.mp4](docs/demo.mp4).

## What did I learn?

1. **Syncing has to be safe to repeat.** Plaid hands over only what changed since a saved cursor, and every transaction is stored under a unique id with an upsert. Running the sync twice, or running it from the background job and the "Sync now" button at once, never creates duplicates. Getting the sign convention right also mattered: Plaid reports money out as positive, and one refund briefly showed up as "-$483 spent this week" until I stopped counting uncategorized money coming in as spending.
2. **Keep the secrets out of the app's reach.** Connecting a bank taught me the difference between credentials and tokens. The bank password only ever goes into Plaid's window, the app keeps just an encrypted access token, keys live in a gitignored `.env`, and the repo holds only synthetic demo data. I also learned that real banks need Plaid production approval, and Chase needs an HTTPS redirect link that plain localhost can't provide, so the project runs on Plaid's sandbox.
3. **A database in Docker only builds its tables once.** The schema file runs only when the database volume is first created, so every later change needed an idempotent migration that runs at startup. Otherwise the app broke on my existing data.
4. **Use AI where it earns its cost.** My original plan used embeddings for matching store names. The final version is simpler: a store keeps whatever category it was given, keyword rules catch the common ones, and only genuinely new stores go to OpenAI in one batched call. Remembering the answer per store means a given store is almost never sent to the API twice.
5. **Plan and then prompt** It's a lot easier to build with AI once you have taken the time to plan out what you want to do before prompting it. It also helps to only prompt it with one thing at a time so you can manage and review it a lot easier. 

## Does the project integrate with AI?

Yes, in one place at run time: **categorizing new stores**.
- Model: OpenAI `gpt-4.1-mini` (changeable with `OPENAI_MODEL`), called from `app/ai.py`.
- It is only used for stores that the saved merchants and the keyword rules did not recognize. The new store names from a sync are sent together in one request.
- **What is sent:** the bank's description text for the new store, with long numbers removed. **Never sent:** amounts, dates, balances, or account names.
- It must choose from my existing category list or answer "Unknown." Anything unknown, or any error (network down, bad key, bad response), falls back to "Needs a category" and never blocks a sync.
- When I fix a category by hand, that correction is saved for the store and wins from then on.
- If no `OPENAI_API_KEY` is set, the app still works with the keyword rules and manual categories.

## How did I use AI to build the project?

I built the project with **Claude Code** in VS Code, working in conversation:
- **Planning:** we started in plan mode. Claude researched Plaid's pricing and approval rules and answered "will this work in Docker?" before I committed to a design, and I made the main decisions (local-only, Plaid, a single user with no login, savings reservoirs).
- **Building:** Claude wrote most of the Python, SQL and HTML/CSS in small steps, and I reviewed and directed each one: I decided what pages to have (modeled on a friend's DimeManagement app), the layout, the colors and the wording.
- **Testing:** Claude wrote throwaway test scripts, including a mocked Plaid server and end-to-end checks that created, changed and deleted data through the real routes, then cleaned up after themselves. It also took screenshots of each page for me to react to.
- **Security review:** I asked for security to be the top priority, and Claude helped me check what is stored, what is sent to outside services, and what could leak through git.
- The code is mine to explain, and I had to change how the DB was set up because claude initially came up with a very complicated and detailed ERD. I also advocated for using the vectors to OpenAI instead of just having a claude API set up which saved my around $30 a month for using the dashboard. I built and designed the UI and edited with claude and partly in CSS/HTML the way it looked- genterating a color pallete that I liked and designing a layout that is intuative to me.

## Why this project is interesting to me

**[Edit in your own words.]** My wife and I want to know where our money actually goes. Our spending is spread across a few bank accounts and multiple credit cards, and a spreadsheet never survives past a few weeks and it's annoying to have to enter everything manually. I wanted something that pulls the transactions in on its own, sorts them, and shows me at a glance whether we're within budget. I plan to keep using it after this class, which is why I cared so much about keeping the data private.

## Failover, scaling, performance, authentication and concurrency

This budget app/dashboard is a **single-user app on one computer**, so I designed for safety and recovery rather than scale. Here is what it does and doesn't do.

### Failover
- **Survives restarts:** both containers use `restart: unless-stopped`, so the app comes back after a reboot, and the data sits in a Docker volume (`down` keeps it, only `down -v` wipes it). A database migration runs at startup so older data keeps working.
- **Outside services can fail without breaking the app:** if Plaid is unreachable, the error is recorded on the bank connection and the next scheduled sync tries again (Plaid's "data changed mid-sync" error is retried up to three times). If OpenAI is down, new stores just show as "Needs a category."
- **Not done:** there is no database replica or automatic backup. A real backup (`pg_dump` to an encrypted drive) is the next step if I rely on it daily.

### Scaling
It is not built to scale out, and doesn't need to be: one person has a few thousand transactions a year. The design choices that would help if it grew: spending is computed with SQL aggregates, there is an index on the transaction date, and categorization is batched. A bigger version would need a connection pool, a hosted database, and real accounts.

### Performance
- Syncs are **incremental** (a saved cursor asks Plaid only for what's new).
- **One OpenAI call per sync**, not one per transaction, and a store is categorized once and remembered.
- Pages are rendered on the server straight from SQL sums, so there is no heavy client code.

### Authentication
There is **no login, on purpose**, because it only runs on my own computer:
- Docker publishes the port on `127.0.0.1` only, so other devices on the network can't reach it.
- The app rejects any request whose `Host` is not `localhost`/`127.0.0.1` (blocks DNS-rebinding), and rejects form posts whose `Origin`/`Referer` is another website (blocks cross-site requests).
- The Plaid access token is **encrypted at rest** (Fernet, key in `.env`); the bank password never touches the app; keys and `.env` are gitignored, the repo has only synthetic data, and Dependabot watches the dependencies.
- If this were ever exposed beyond my computer, it would need real accounts, HTTPS and row-level security first. The first design had these (households and logins), and I removed them on purpose.

### Concurrency
- The background sync and the "Sync now" button can run at the same time. Each connected bank is locked with `FOR UPDATE SKIP LOCKED`, so a second sync of the same bank simply skips instead of racing.
- Transactions are written with `ON CONFLICT ... DO UPDATE`, so overlapping or repeated syncs can't create duplicates.
- Each web request uses its own short database connection and commits when finished.
- **Not protected:** two browser tabs assigning savings at the exact same moment could in theory both pass the "can't assign more than you have left" check. For one person this is very unlikely.

## Class channel post

**https://teams.microsoft.com/l/message/19:b7a9fa30a7b445a086318d36000bc4af@thread.tacv2/1796859378528?tenantId=c6fc6e9b-51fb-48a8-b779-9ee564b40413&groupId=a934451f-d246-405c-b387-774fdd5b47c2&parentMessageId=1796859378528&teamName=CS%20452%20(Fall%202026)%20001&channelName=Report%20-%20Final%20Project&createdTime=1796859378528** 

## Share with future students?

**No**
