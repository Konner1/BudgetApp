"""Work out which category each store belongs to.

Used by the Plaid sync (and the seed script). A store is categorized once: known stores keep their
category (including ones you fixed by hand), new stores try the keyword rules first, then the AI,
and anything still unknown waits for you in "Needs a category".
"""
import re

import ai

# Built-in keyword guesses for brand-new merchants. Used only when we have not
# seen the merchant before. A correction by the user always wins.
KEYWORD_CATEGORIES = {
    "Transfer": ["PAYMENT THANK YOU", "AUTOPAY", "ONLINE TRANSFER", "ONLINE PAYMENT"],
    "Gas": ["CHEVRON", "SHELL", "EXXON", "MAVERIK", "SINCLAIR", "COSTCO GAS"],
    "Groceries": ["KROGER", "SAFEWAY", "WHOLE FOODS", "TRADER JOE", "SMITHS", "ALBERTSONS"],
    "Eating out": ["STARBUCKS", "CHIPOTLE", "MCDONALD", "BLUE BOTTLE", "CAFE RIO", "DOMINO", "WENDY", "SUBWAY"],
    "Fun money": ["NETFLIX", "SPOTIFY", "AMC", "HULU", "DISNEY", "AMAZON", "TARGET", "BEST BUY"],
    "Utilities": ["COMCAST", "ROCKY MOUNTAIN POWER", "DOMINION", "XFINITY"],
    "Rent": ["PROPERTY MGMT", "PROPERTY MANAGEMENT"],
}


def normalize_merchant(description):
    """'SQ *BLUE BOTTLE #123' -> 'Blue Bottle'. Same store, same name, every time."""
    s = description.upper()
    s = re.sub(r"^(SQ|TST|SP|PP|PY|PAYPAL)\s*\*\s*", "", s)   # payment-processor prefixes
    s = re.sub(r"[#*]\s*\d+", " ", s)                          # store numbers
    s = re.sub(r"\b\d+\b", " ", s)                             # stray numbers
    s = re.sub(r"[^A-Z& ]", " ", s)
    words = s.split()[:2]                                      # first two words is enough
    return " ".join(words).title() if words else description.strip()[:30].title()


def guess_category(description):
    desc = description.upper()
    for category, keywords in KEYWORD_CATEGORIES.items():
        if any(k in desc for k in keywords):
            return category
    return None


def resolve_merchants(conn, household_id, descriptions):
    """Find or create a merchant row for every bank description.

    Known stores keep their category. New stores: keyword rules first, then ask the AI
    once for whatever is left. Returns ({name_norm: merchant row}, number sorted by AI).
    Shared by the Plaid sync and anything else that brings in transactions."""
    categories = {
        r["name"]: r["id"]
        for r in conn.execute("SELECT id, name FROM categories WHERE household_id = %s", (household_id,))
    }
    names = {}
    for description in descriptions:
        names.setdefault(normalize_merchant(description), description)
    merchants = {
        r["name_norm"]: r for r in conn.execute(
            "SELECT id, name_norm, category_id FROM merchants WHERE household_id = %s AND name_norm = ANY(%s)",
            (household_id, list(names)))
    }
    new = {n: d for n, d in names.items() if n not in merchants}
    guessed = {n: guess_category(d) for n, d in new.items()}
    ai_answers = ai.categorize_merchants({n: new[n] for n in new if not guessed[n]}, list(categories))
    ai_count = 0
    for n in new:
        category, source = guessed[n], "rule"
        if not category and ai_answers.get(n):
            category, source = ai_answers[n], "ai"
            ai_count += 1
        merchants[n] = conn.execute(
            "INSERT INTO merchants (household_id, name_norm, category_id, source) VALUES (%s, %s, %s, %s) "
            "RETURNING id, name_norm, category_id",
            (household_id, n, categories.get(category), source),
        ).fetchone()
    return merchants, ai_count
