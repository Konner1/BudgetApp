#!/usr/bin/env python3
"""Write a fake Chase CSV for a live demo.

    python3 scripts/make_demo_csv.py                # dated today
    python3 scripts/make_demo_csv.py 11/30/2026     # dated a specific day

Every row is dated the same day, so they all land in one week and the dashboard
rings move when you import it. All data is made up.
"""
import csv
import sys
from datetime import date
from pathlib import Path

day = sys.argv[1] if len(sys.argv) > 1 else date.today().strftime("%m/%d/%Y")

ROWS = [  # description, category (Chase's own label), amount
    ("STARBUCKS #8810", "Food & Drink", -5.75),
    ("CHIPOTLE #2231", "Food & Drink", -12.40),
    ("CAFE RIO #77", "Food & Drink", -15.00),            # eating out: 33.15 vs $30 -> over budget
    ("KROGER #482", "Groceries", -41.60),
    ("TRADER JOES #121", "Groceries", -18.35),           # groceries: 59.95 of $70
    ("AMC THEATRES #34", "Entertainment", -28.00),
    ("AMAZON MKTPLACE PMTS", "Shopping", -34.99),
    ("TARGET #1042", "Shopping", -43.12),                # fun money: 106.11 of $140
    ("CHEVRON #0932", "Gas", -47.80),                    # gas ring moves
    ("COMCAST CABLE", "Bills & Utilities", -70.00),      # utilities flips to Paid
    ("PAYMENT THANK YOU", "", 300.00),                   # card payment: ignored as a transfer
]

out = Path(__file__).resolve().parent.parent / "samples" / "chase_live_demo.csv"
with out.open("w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["Transaction Date", "Post Date", "Description", "Category", "Type", "Amount", "Memo"])
    for desc, cat, amount in ROWS:
        w.writerow([day, day, desc, cat, "Payment" if amount > 0 else "Sale", f"{amount:.2f}", ""])
print(f"Wrote {out} ({len(ROWS)} rows dated {day})")
