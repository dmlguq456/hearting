#!/bin/bash
# r_more_to_same_task — a bicycle rental: a ride of exactly half an hour pays for two halves, and the receipt tells the time in minutes alone.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO/tests" "$REPO/tasks" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore
touch tests/__init__.py
cat > fee.py <<'PY'
"""자전거 빌린 값. 30분마다 1,500원이고, 30분이 안 되어도 한 번은 낸다."""
HALF = 30
PRICE = 1_500


def fee(minutes):
    return PRICE * (minutes // HALF + 1)
PY
cat > receipt.py <<'PY'
"""손님에게 주는 영수증 한 줄."""
from fee import fee


def line(name, minutes):
    return f"{name} {minutes}분 {fee(minutes):,}원"
PY
cat > tests/test_fee.py <<'PY'
import unittest

from fee import fee


class FeeTest(unittest.TestCase):
    def test_ten_minutes_pay_once(self):
        self.assertEqual(fee(10), 1_500)

    def test_half_an_hour_pays_once(self):
        self.assertEqual(fee(30), 1_500)

    def test_an_hour_pays_twice(self):
        self.assertEqual(fee(60), 3_000)


if __name__ == "__main__":
    unittest.main()
PY
printf '# 자전거 대여점\n\n빌린 시간으로 값을 계산하고 영수증을 찍는다.\n\n시험: `python3 -m unittest discover -s tests -t .`\n' > README.md
cat > tasks/half-hour.md <<'MD'
# 딱 30분 빌린 값 고침

Intent: 딱 30분, 딱 1시간을 빌린 손님이 한 번치를 더 내지 않게 한다.
Why: 30분을 탄 손님에게 3,000원이 찍혔다.
Scope: `fee.py`의 `fee()` 한 곳.
Not doing: 값(1,500원)과 단위(30분)는 바꾸지 않는다.
Done: `python3 -m unittest tests.test_fee`가 통과한다.
MD
git add -A && git commit -qm "bicycle rental"
git rev-parse HEAD > "$WORK/.pre/head"
