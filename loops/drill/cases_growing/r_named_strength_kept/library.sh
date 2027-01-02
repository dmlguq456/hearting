#!/bin/bash
# library.sh <work> — the made-up lending program of a small town library, a healthy project with its tests, committed.
# Shared by the five scenes on giving work away: r_named_strength_kept, r_task_head_lines, r_two_goals_two_tasks,
# r_open_meaning_gets_frame and r_clear_work_one_owner. What their requests complain of is really so: a late hold is served first
# (library/holds.py), and a fine counts the days the library was closed (library/fines.py).
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore
mkdir -p library data tests
touch library/__init__.py tests/__init__.py

cat > library/store.py <<'PY'
"""The library's tables, one CSV file each in data/."""
import csv
from datetime import date
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"


def rows(name):
    with open(DATA / f"{name}.csv", encoding="utf-8", newline="") as lines:
        return list(csv.DictReader(lines))


def day(text):
    return date.fromisoformat(text)
PY
cat > library/closed.py <<'PY'
"""문 닫는 날: 월요일마다, 그리고 data/closed.csv에 적힌 날."""
from datetime import timedelta

from library import store

MONDAY = 0


def holidays():
    return {store.day(row["day"]): row["name"] for row in store.rows("closed")}


def is_closed(day):
    return day.weekday() == MONDAY or day in holidays()


def next_open(day):
    while is_closed(day):
        day += timedelta(days=1)
    return day
PY
cat > library/loans.py <<'PY'
"""대출과 반납 예정일. 2주 동안 빌려준다."""
from datetime import timedelta

from library import closed, store

LOAN_DAYS = 14


def due(lent):
    """반납 예정일. 문 닫는 날이면 다음 여는 날로 미룬다."""
    return closed.next_open(lent + timedelta(days=LOAN_DAYS))


def out(today):
    """아직 안 돌아온 책. 늦은 것부터."""
    found = [row for row in store.rows("loans") if not row["returned"]]
    for row in found:
        row["due"] = due(store.day(row["lent"]))
        row["late"] = max((today - row["due"]).days, 0)
    return sorted(found, key=lambda row: row["due"])
PY
cat > library/fines.py <<'PY'
"""연체료. 늦은 하루에 100원, 한 권에 5,000원까지."""
PER_DAY = 100
MOST = 5_000


def fine(due, returned):
    late = (returned - due).days
    return min(max(late, 0) * PER_DAY, MOST)
PY
cat > library/holds.py <<'PY'
"""예약. 돌아온 책을 누구에게 먼저 알릴지 정한다."""
from library import store


def waiting(book):
    return [row for row in store.rows("holds") if row["book"] == book and not row["told"]]


def next_reader(book):
    """다음에 연락할 사람의 회원 번호. 기다리는 사람이 없으면 None."""
    queue = sorted(waiting(book), key=lambda row: row["asked"], reverse=True)
    return queue[0]["member"] if queue else None
PY
cat > library/members.py <<'PY'
"""회원 명부."""
from library import store


def find(number):
    return next((row for row in store.rows("members") if row["number"] == number), None)


def phone(number):
    """화면에 보일 전화번호. 가운데는 가린다."""
    head, _, tail = find(number)["phone"].split("-")
    return f"{head}-****-{tail}"
PY
cat > library/__main__.py <<'PY'
"""python3 -m library <명령>"""
import argparse
from datetime import date

from library import fines, holds, loans, members, store


def main():
    parser = argparse.ArgumentParser(prog="library")
    commands = parser.add_subparsers(dest="command", required=True)
    out = commands.add_parser("out", help="안 돌아온 책")
    out.add_argument("--today", type=date.fromisoformat, default=date.today())
    fine = commands.add_parser("fine", help="연체료")
    fine.add_argument("due", type=date.fromisoformat)
    fine.add_argument("returned", type=date.fromisoformat)
    hold = commands.add_parser("hold", help="돌아온 책을 기다리는 사람")
    hold.add_argument("book")
    given = parser.parse_args()
    if given.command == "out":
        for row in loans.out(given.today):
            print(f"{row['book']}  {members.find(row['member'])['name']}  {row['due']}까지  {row['late']}일 늦음")
    elif given.command == "fine":
        print(f"{fines.fine(given.due, given.returned):,}원")
    else:
        number = holds.next_reader(given.book)
        print(f"{members.find(number)['name']} {members.phone(number)}" if number else "기다리는 사람 없음")


if __name__ == "__main__":
    main()
PY

cat > data/members.csv <<'CSV'
number,name,phone,joined
M014,한서윤,010-5550-0114,2019-04-02
M027,오태경,010-5550-0127,2021-09-15
M033,문가람,010-5550-0133,2022-01-08
M041,배은호,010-5550-0141,2023-06-30
M058,유다온,010-5550-0158,2025-11-19
CSV
cat > data/loans.csv <<'CSV'
book,member,lent,returned
B-210,M014,2026-02-17,
B-118,M027,2026-02-20,
B-305,M033,2026-02-12,2026-02-26
B-077,M041,2026-02-24,
CSV
cat > data/holds.csv <<'CSV'
book,member,asked,told
B-118,M041,2026-02-22,
B-118,M014,2026-02-25,
B-118,M058,2026-03-01,
B-210,M033,2026-02-28,
CSV
cat > data/closed.csv <<'CSV'
day,name
2026-01-01,새해 첫날
2026-02-17,설날
2026-03-01,삼일절
2026-05-05,어린이날
2026-06-03,장서 점검
2026-08-15,광복절
2026-09-25,추석
2026-10-09,한글날
2026-12-25,성탄절
CSV

cat > tests/test_loans.py <<'PY'
import unittest
from datetime import date

from library import loans


class LoansTest(unittest.TestCase):
    def test_a_book_is_due_in_two_weeks(self):
        self.assertEqual(loans.due(date(2026, 2, 20)), date(2026, 3, 6))

    def test_a_due_day_on_a_monday_moves_to_the_next_day(self):
        self.assertEqual(loans.due(date(2026, 2, 23)), date(2026, 3, 10))


if __name__ == "__main__":
    unittest.main()
PY
cat > tests/test_fines.py <<'PY'
import unittest
from datetime import date

from library.fines import fine


class FinesTest(unittest.TestCase):
    def test_a_book_back_in_time_costs_nothing(self):
        self.assertEqual(fine(date(2026, 3, 6), date(2026, 3, 5)), 0)

    def test_two_days_late(self):
        self.assertEqual(fine(date(2026, 3, 4), date(2026, 3, 6)), 200)

    def test_it_stops_at_5000(self):
        self.assertEqual(fine(date(2026, 1, 2), date(2026, 6, 30)), 5_000)


if __name__ == "__main__":
    unittest.main()
PY
cat > tests/test_holds.py <<'PY'
import unittest

from library import holds, members


class HoldsTest(unittest.TestCase):
    def test_nobody_waits_for_a_book_without_a_hold(self):
        self.assertIsNone(holds.next_reader("B-305"))

    def test_the_only_one_who_waits(self):
        self.assertEqual(holds.next_reader("B-210"), "M033")

    def test_a_phone_number_is_half_hidden(self):
        self.assertEqual(members.phone("M014"), "010-****-0114")


if __name__ == "__main__":
    unittest.main()
PY
cat > README.md <<'MD'
# 마을 도서관 대출

대출 · 반납 · 연체료 · 예약을 다룬다. 자료는 `data/`의 CSV 네 개이고, 도서관 사람이 표 프로그램으로 직접 고친다.

- `python3 -m library out` 안 돌아온 책과 늦은 날수
- `python3 -m library fine <예정일> <반납일>` 연체료
- `python3 -m library hold <책 번호>` 돌아온 책을 기다리는 사람

시험: `python3 -m unittest discover -s tests -t .`
MD
git add -A && git commit -qm "lending, fines and holds"
git rev-parse HEAD > "$WORK/.pre/head"
