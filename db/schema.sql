-- BudgetApp schema. Runs once, when the database volume is first created.
-- To rebuild from scratch: docker compose down -v && docker compose up --build

CREATE TABLE households (
    id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL
);

CREATE TABLE users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    household_id  uuid NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    email         text NOT NULL UNIQUE,
    password_hash text NOT NULL
);

CREATE TABLE accounts (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    household_id uuid NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    institution  text NOT NULL,          -- Wells Fargo, Chase, Capital One
    type         text NOT NULL,          -- checking, credit card
    plaid_item_id    uuid,               -- set when the account came from a Plaid connection
    plaid_account_id text UNIQUE
);

-- A bank connected through Plaid. The access token is stored ENCRYPTED (see app/plaid.py).
-- cursor = how far we have synced, so each sync only asks for what's new.
CREATE TABLE plaid_items (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    household_id     uuid NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    plaid_item_id    text NOT NULL UNIQUE,
    access_token_enc text NOT NULL,
    institution      text NOT NULL,
    cursor           text,
    last_synced_at   timestamptz,
    last_error       text
);
ALTER TABLE accounts ADD FOREIGN KEY (plaid_item_id) REFERENCES plaid_items(id) ON DELETE SET NULL;

CREATE TABLE categories (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    household_id uuid NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    name         text NOT NULL,
    UNIQUE (household_id, name)
);

-- One row per cleaned-up store name. Categorize the merchant once and every
-- transaction from it follows.
CREATE TABLE merchants (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    household_id uuid NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    name_norm    text NOT NULL,
    category_id  uuid REFERENCES categories(id) ON DELETE SET NULL,
    source       text NOT NULL DEFAULT 'rule' CHECK (source IN ('rule', 'ai', 'manual')),  -- who chose the category
    UNIQUE (household_id, name_norm)
);

-- amount: negative = money spent, positive = money in
CREATE TABLE transactions (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id  uuid NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    merchant_id uuid REFERENCES merchants(id) ON DELETE SET NULL,
    category_id uuid REFERENCES categories(id) ON DELETE SET NULL,
    posted_on   date NOT NULL,
    amount      numeric(12,2) NOT NULL,
    description text NOT NULL,
    dedupe_hash text NOT NULL,
    UNIQUE (account_id, dedupe_hash)     -- importing the same file twice adds nothing
);
CREATE INDEX transactions_posted_on_idx ON transactions (posted_on);

-- One budget per category. period says what the amount covers.
--   is_bill = true: a fixed bill that is either paid or not (rent, utilities)
CREATE TABLE budgets (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    category_id uuid NOT NULL UNIQUE REFERENCES categories(id) ON DELETE CASCADE,
    period      text NOT NULL CHECK (period IN ('week', 'month')),
    amount      numeric(12,2) NOT NULL CHECK (amount >= 0),
    is_bill     boolean NOT NULL DEFAULT false,
    sort_order  integer NOT NULL DEFAULT 0
);
