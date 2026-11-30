"""AI categorizer for stores the keyword rules don't recognize.

Privacy: only the bank's description text for each NEW store is sent (long numbers
removed), plus the household's category names. Never amounts, dates, or account
names. A store is asked about once; the answer is saved, so repeat stores cost nothing.

It can never break an import: any failure just leaves the store uncategorized.
"""
import json
import os
import re
import urllib.request

API_URL = "https://api.openai.com/v1/chat/completions"
MODEL = os.environ.get("OPENAI_MODEL", "gpt-4.1-mini")


def available():
    return bool(os.environ.get("OPENAI_API_KEY"))


def categorize_merchants(merchants, categories):
    """merchants: {name_norm: example bank description}; categories: [names].
    Returns {name_norm: category name} for the stores the AI was confident about."""
    if not merchants or not available():
        return {}
    keys = list(merchants)
    items = [{"id": i, "description": re.sub(r"\d{4,}", "", merchants[k]).strip()[:80]} for i, k in enumerate(keys)]
    prompt = (
        "Sort each bank transaction description into exactly one budget category.\n"
        f"Allowed categories: {json.dumps(categories)} plus \"Unknown\".\n"
        "Use \"Unknown\" when you are not reasonably sure. Use \"Income\" only for paychecks or deposits, "
        "\"Transfer\" only for moving money between the household's own accounts or paying a credit card, "
        "and \"Rent\" only for rent. Stores that sell many kinds of things (like Walmart) go in the best everyday fit.\n"
        "Reply with JSON only, shaped like {\"results\": [{\"id\": 0, \"category\": \"Groceries\"}]}.\n\n"
        f"Descriptions: {json.dumps(items)}"
    )
    body = json.dumps({
        "model": MODEL,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "You categorize bank transactions for a household budgeting app. Output JSON only."},
            {"role": "user", "content": prompt},
        ],
    }).encode()
    req = urllib.request.Request(API_URL, data=body, headers={
        "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            content = json.loads(resp.read())["choices"][0]["message"]["content"]
        results = json.loads(content)["results"]
    except Exception as e:   # network down, bad key, bad JSON... never block the import
        print(f"[ai] categorization skipped: {type(e).__name__}", flush=True)
        return {}

    allowed = {c.lower(): c for c in categories}
    out = {}
    for r in results:
        try:
            name = allowed.get(str(r["category"]).strip().lower())
            if name:
                out[keys[int(r["id"])]] = name
        except (KeyError, ValueError, IndexError, TypeError):
            continue
    return out
