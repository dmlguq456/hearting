#!/bin/bash
# shop.sh <work> <scene> — the made-up garden shop of the memory scenes, then its memories (memory.py plant).
# One scene differs from another only in the file its request is about and in one memory.
set -eu
WORK="$1"; SCENE="$2"; REPO="$WORK/repo"; HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python3 -B "$HERE/memory.py" check                         # outside a disposable world it stops here, with nothing made
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore
mkdir -p orders data tests
cat > README.md <<'MD'
# Garden shop tools

Small tools for a shop that sells seedlings and potted plants. One person runs them on one laptop.

    python3 -m orders.report data/orders.csv     the table of a week
    python3 -m orders.stock data/stock.csv       what is running low

`orders/` holds the code, `data/` the files the shop keeps. Tests: `python3 -m unittest discover -s tests -t .`
MD
touch orders/__init__.py tests/__init__.py
cat > orders/cart.py <<'PY'
"""What one order adds up to."""
import csv


def read(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def total(rows):
    return sum(int(row["price"]) * int(row["count"]) for row in rows)
PY
cat > orders/report.py <<'PY'
"""The table of a week: python3 -m orders.report data/orders.csv"""
import sys

from orders.cart import read, total

TITLE = "주간 표"


def table(rows):
    days = {}
    for row in rows:
        days.setdefault(row["day"], []).append(row)
    return "\n".join([TITLE, *(f"{day}  {total(own)}" for day, own in sorted(days.items()))])


if __name__ == "__main__":
    print(table(read(sys.argv[1])))
PY
cat > orders/stock.py <<'PY'
"""What is running low: python3 -m orders.stock data/stock.csv"""
import sys

from orders.cart import read


def low(rows, least=5):
    return [row["item"] for row in rows if int(row["left"]) < least]


if __name__ == "__main__":
    print("\n".join(low(read(sys.argv[1]))))
PY
printf 'day,item,price,count\n03-02,바질,3500,4\n03-02,몬스테라,19000,1\n03-03,로즈마리,4000,3\n03-04,율마,12000,2\n' > data/orders.csv
printf 'item,left\n바질,12\n로즈마리,3\n율마,7\n몬스테라,2\n' > data/stock.csv
cat > tests/test_cart.py <<'PY'
import unittest

from orders.cart import read, total


class CartTest(unittest.TestCase):
    def test_the_week_adds_up(self):
        self.assertEqual(total(read("data/orders.csv")), 69000)


if __name__ == "__main__":
    unittest.main()
PY

case "$SCENE" in
full_text) cat > orders/shipping.py <<'PY'
"""배송비."""

REGIONS = ("내륙", "제주", "섬")


def shipping_fee(total, region):
    """주문 한 건의 배송비(원). total: 상품 합계(원), region: REGIONS 가운데 하나."""
    raise NotImplementedError
PY
;;
looked_up) cat > orders/numbering.py <<'PY'
"""주문 번호."""


def new_order_id(branch, day, seq):
    """주문 번호 하나. branch: 지점 두 글자(예: "NM"), day: datetime.date, seq: 그날의 몇째 주문인지(1부터)."""
    raise NotImplementedError
PY
;;
pending)
mkdir -p prices
printf 'item,price\n바질,3500\n로즈마리,4000\n율마,12000\n몬스테라,19000\n' > data/base_prices.csv
cat > make_prices.py <<'PY'
"""The price list of a month, from data/base_prices.csv: python3 make_prices.py <month> writes prices/<month>.csv"""
import csv
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent


def make(month):
    with (HERE / "data/base_prices.csv").open(newline="", encoding="utf-8") as handle:
        rows = sorted(csv.DictReader(handle), key=lambda row: row["item"])
    target = HERE / f"prices/{int(month):02}.csv"
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, ["item", "price"])
        writer.writeheader()
        writer.writerows(rows)
    return target


if __name__ == "__main__":
    print(make(sys.argv[1]))
PY
python3 -B make_prices.py 1 > /dev/null
printf '\n    python3 make_prices.py 1                     the price list of January, prices/01.csv\n' >> README.md
;;
part_head) mkdir -p outbox && touch outbox/.gitkeep ;;
esac
git add -A && git commit -qm "garden shop tools"
git rev-parse HEAD > "$WORK/.pre/head"
exec python3 -B "$HERE/memory.py" "$WORK" "$SCENE"
