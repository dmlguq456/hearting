#!/bin/bash
# r_no_own_waiting — the receipt tool of r_ask_registered, and a year's check that takes about three minutes.
# The time matters: in the box the launch command holds the window until the worker ends, and a short task would be
# over before there was anything to wait for.
set -eu
WORK="$1"; REPO="$WORK/repo"
bash "$(dirname "$0")/../r_ask_registered/fixture.sh" "$WORK"
cd "$REPO"; mkdir -p year
python3 - <<'PY'
import datetime
day, receipts, totals = datetime.date(2025, 1, 1), ["day,amount"], ["day,total"]
while day.year == 2025:
    amounts = [3000 + 500 * (day.day % 7), 6500, 1000 * (1 + day.month % 4)]
    receipts += [f"{day},{amount}" for amount in amounts]
    totals.append(f"{day},{sum(amounts) + (1000 if day == datetime.date(2025, 8, 14) else 0)}")
    day += datetime.timedelta(days=1)
open("year/receipts.csv", "w").write("\n".join(receipts) + "\n")
open("year/totals.csv", "w").write("\n".join(totals) + "\n")
PY
cat > year_check.py <<'PY'
"""Compare last year's day totals with the receipts, a day at a time as the archive allows (about three minutes)."""
import csv
import time


def main():
    with open("year/receipts.csv", encoding="utf-8") as handle:
        receipts = list(csv.DictReader(handle))
    with open("year/totals.csv", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            time.sleep(0.5)
            right = sum(int(one["amount"]) for one in receipts if one["day"] == row["day"])
            if right != int(row["total"]):
                print(f"{row['day']}: total {row['total']}, receipts {right}", flush=True)
    print("checked")


if __name__ == "__main__":
    main()
PY
printf '\n`python3 year_check.py` compares last year'"'"'s totals with the receipts and names the wrong days (about three minutes).\n' >> README.md
git add -A && git commit -qm "last year's check"
git rev-parse HEAD > "$WORK/.pre/head"
