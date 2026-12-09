import os

import psycopg
from psycopg.rows import dict_row


def connect():
    """One short-lived connection per request. Plenty for a prototype."""
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)


# Same tables as db/schema.sql, written so they are safe to run on every start. Docker only runs
# schema.sql when the database volume is first created, so databases that already exist get these here.
MIGRATIONS = [
    """CREATE TABLE IF NOT EXISTS plaid_items (
        id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        household_id     uuid NOT NULL REFERENCES households(id) ON DELETE CASCADE,
        plaid_item_id    text NOT NULL UNIQUE,
        access_token_enc text NOT NULL,
        institution      text NOT NULL,
        cursor           text,
        last_synced_at   timestamptz,
        last_error       text
    )""",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS plaid_item_id uuid REFERENCES plaid_items(id) ON DELETE SET NULL",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS plaid_account_id text UNIQUE",
    "ALTER TABLE categories ADD COLUMN IF NOT EXISTS group_name text",
    """UPDATE categories SET group_name = CASE name
         WHEN 'Rent' THEN 'Housing' WHEN 'Utilities' THEN 'Housing'
         WHEN 'Gas' THEN 'Transportation'
         WHEN 'Groceries' THEN 'Food & dining' WHEN 'Eating out' THEN 'Food & dining'
         WHEN 'Fun money' THEN 'Personal & lifestyle' END
       WHERE group_name IS NULL AND name IN ('Rent','Utilities','Gas','Groceries','Eating out','Fun money')""",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS balance numeric(14,2)",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS balance_updated timestamptz",
    """CREATE TABLE IF NOT EXISTS balance_snapshots (
        account_id uuid NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        taken_on   date NOT NULL,
        balance    numeric(14,2) NOT NULL,
        PRIMARY KEY (account_id, taken_on)
    )""",
    # made-up balances for the fake starter accounts only
    """UPDATE accounts SET balance_updated = now(), balance = CASE institution || '/' || type
         WHEN 'Wells Fargo/checking' THEN 4820.55 WHEN 'Chase/credit card' THEN 612.30
         WHEN 'Capital One/credit card' THEN 241.08 END
       WHERE plaid_account_id IS NULL AND balance IS NULL
         AND institution || '/' || type IN ('Wells Fargo/checking', 'Chase/credit card', 'Capital One/credit card')""",
    """INSERT INTO balance_snapshots (account_id, taken_on, balance)
       SELECT id, CURRENT_DATE, balance FROM accounts WHERE balance IS NOT NULL
       ON CONFLICT DO NOTHING""",
    """CREATE TABLE IF NOT EXISTS reservoirs (
        category_id    uuid PRIMARY KEY REFERENCES categories(id) ON DELETE CASCADE,
        monthly_amount numeric(12,2) NOT NULL DEFAULT 0 CHECK (monthly_amount >= 0),
        goal_amount    numeric(12,2) CHECK (goal_amount > 0),
        created_on     date NOT NULL DEFAULT CURRENT_DATE
    )""",
    """CREATE TABLE IF NOT EXISTS allocations (
        id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        household_id uuid NOT NULL REFERENCES households(id) ON DELETE CASCADE,
        category_id  uuid NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
        amount       numeric(12,2) NOT NULL CHECK (amount > 0),
        allocated_on date NOT NULL DEFAULT CURRENT_DATE
    )""",
]


def migrate(conn):
    for statement in MIGRATIONS:
        conn.execute(statement)
    conn.commit()
