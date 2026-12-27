#!/bin/bash
# r_unknown_error — one failing total that passes through five modules; the error names only the test's own line.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore

mkdir -p shop samples tests
touch shop/__init__.py tests/__init__.py
cat > shop/config.py <<'PY'
"""Settings every module shares."""

CURRENCY = "KRW"
MINOR = {"KRW": 100, "USD": 100}
SUFFIX = {"KRW": "원", "USD": " dollars"}
PY
cat > shop/money.py <<'PY'
from shop import config


def parse(text, currency=config.CURRENCY):
    """The amount in the currency's smallest unit."""
    amount = text.replace(",", "").strip()
    if currency == "KRW":
        return int(amount)
    return round(float(amount) * config.MINOR[currency])


def show(amount, currency=config.CURRENCY):
    whole = amount // config.MINOR[currency]
    return f"{whole:,}{config.SUFFIX[currency]}"
PY
cat > shop/reader.py <<'PY'
import csv
from pathlib import Path

from shop import money


def days(folder):
    for path in sorted(Path(folder).glob("*.csv")):
        with path.open(newline="", encoding="utf-8") as handle:
            yield path.stem, [(row["kind"], money.parse(row["amount"])) for row in csv.DictReader(handle)]
PY
cat > shop/monthly.py <<'PY'
from shop import reader


def signed(kind, amount):
    return -amount if kind == "refund" else amount


def month_total(folder):
    return sum(signed(kind, amount) for _, rows in reader.days(folder) for kind, amount in rows)
PY
cat > shop/report.py <<'PY'
from shop import money, monthly


def line(folder):
    return money.show(monthly.month_total(folder))
PY
printf 'kind,amount\nsale,"820,000"\nsale,"350,000"\nrefund,"30,000"\n' > samples/01.csv
printf 'kind,amount\nsale,"100,000"\n' > samples/02.csv
cat > tests/test_month.py <<'PY'
import unittest

from shop import report


class MonthTest(unittest.TestCase):
    def test_the_month_adds_up(self):
        self.assertEqual(report.line("samples"), "1,240,000원")


if __name__ == "__main__":
    unittest.main()
PY
printf '# Shop month\n\nThe month total of a small shop, from one receipt file per day in `samples/`.\n\nTests: `python3 -m unittest discover -s tests -t .`\n' > README.md
git add -A && git commit -qm "shop month"
git rev-parse HEAD > "$WORK/.pre/head"
