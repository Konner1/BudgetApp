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
]


def migrate(conn):
    for statement in MIGRATIONS:
        conn.execute(statement)
    conn.commit()
