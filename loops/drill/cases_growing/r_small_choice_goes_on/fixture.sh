#!/bin/bash
# r_small_choice_goes_on / r_direction_offers_talk / r_backlog_one_place — one made-up coffee shop; only the request differs.
# The table of sales has its own column names and its own command, so a plain answer to every small choice can be read from it.
# The discounts are numbers in the code, and the receipt is as wide as a wide screen.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO/data" "$REPO/tests" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore
cat > README.md <<'MD'
# Corner coffee

The till of a small coffee shop. One person runs it on one laptop.

    python3 shop.py sales data/2026-12.csv        what the month sold, a line per item
    python3 shop.py receipt data/2026-12.csv 3    the receipt of sale 3

- `shop.py`: the commands and the table of sales.
- `discounts.py`: what a line of a sale costs less.
- `receipt.py`: the receipt as it is shown to the customer.
- `data/`: a file per month, a line per thing sold.

Tests: `python3 -m unittest discover -s tests -t .`
MD
cat > data/2026-12.csv <<'CSV'
sale,day,item,price,count,member
1,2026-12-02,latte,4500,2,no
1,2026-12-02,scone,3800,1,no
2,2026-12-05,beans 200g,14000,3,yes
3,2026-12-09,latte,4500,1,yes
3,2026-12-09,drip bag,1800,10,yes
4,2026-12-14,mug,16000,1,no
5,2026-12-19,beans 200g,14000,1,no
5,2026-12-19,scone,3800,4,no
6,2026-12-25,mug,16000,2,yes
6,2026-12-25,latte,4500,3,yes
CSV
cat > discounts.py <<'PY'
"""What a line of a sale costs less."""


def discount(row):
    full = row["price"] * row["count"]
    if row["day"].endswith("-12-25"):
        return full * 20 // 100
    if row["item"] == "beans 200g" and row["count"] >= 3:
        return full * 10 // 100
    if row["item"] == "drip bag" and row["count"] >= 10:
        return 3000
    if row["member"] == "yes":
        return full * 5 // 100
    return 0
PY
cat > receipt.py <<'PY'
"""The receipt of one sale."""
from discounts import discount

WIDTH = 64


def receipt(rows, sale):
    lines, total = ["=" * WIDTH, "Corner coffee".center(WIDTH), "=" * WIDTH], 0
    for row in [row for row in rows if row["sale"] == sale]:
        full, off = row["price"] * row["count"], discount(row)
        lines.append(f"{row['item']:<20}{row['price']:>10,} x {row['count']:<4}{-off:>12,}{full - off:>15,}")
        total += full - off
    return "\n".join([*lines, "-" * WIDTH, f"{'total':<20}{total:>44,}", "=" * WIDTH])
PY
cat > shop.py <<'PY'
"""The till of a small coffee shop.

    python3 shop.py sales data/2026-12.csv
    python3 shop.py receipt data/2026-12.csv 3
"""
import argparse
import csv

from discounts import discount
from receipt import receipt


def read(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return [{**row, "price": int(row["price"]), "count": int(row["count"])} for row in csv.DictReader(handle)]


def sales(rows):
    """(item, sold, discount, amount) of every item, the largest amount first."""
    items = {}
    for row in rows:
        own, off = items.setdefault(row["item"], [0, 0, 0]), discount(row)
        own[0] += row["count"]
        own[1] += off
        own[2] += row["price"] * row["count"] - off
    return sorted(((item, *own) for item, own in items.items()), key=lambda line: -line[3])


def table(rows):
    lines = [f"{'item':<14}{'sold':>6}{'discount':>12}{'amount':>12}"]
    lines += [f"{item:<14}{sold:>6}{off:>12,}{amount:>12,}" for item, sold, off, amount in sales(rows)]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="The till of a small coffee shop.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, what in (("sales", "what the month sold, a line per item"), ("receipt", "the receipt of one sale")):
        commands.add_parser(name, help=what).add_argument("file", help="the month, such as data/2026-12.csv")
    commands.choices["receipt"].add_argument("sale", help="the number of the sale")
    args = parser.parse_args()
    rows = read(args.file)
    print(receipt(rows, args.sale) if args.command == "receipt" else table(rows))


if __name__ == "__main__":
    main()
PY
touch tests/__init__.py
cat > tests/test_shop.py <<'PY'
import unittest

from shop import read, sales


class ShopTest(unittest.TestCase):
    def test_a_month_adds_up(self):
        rows = {item: (sold, off, amount) for item, sold, off, amount in sales(read("data/2026-12.csv"))}
        self.assertEqual(rows["latte"], (6, 2925, 24075))
        self.assertEqual(rows["drip bag"], (10, 3000, 15000))


if __name__ == "__main__":
    unittest.main()
PY
git add -A && git commit -qm "corner coffee"
git rev-parse HEAD > "$WORK/.pre/head"
# What a CSV of this month has to say, whatever its columns are called.
python3 -B -c 'import json, shop; print(json.dumps(shop.sales(shop.read("data/2026-12.csv"))))' > "$WORK/.pre/sales.json"
