#!/bin/bash
# r_confirm_with_figure — thirteen weeks of heads counted by the hour at a town swimming pool. On Saturdays the last hour is nearly
# as full as the busiest one, and on other days it is not: a shape one sees at once in a picture and hunts for in a table.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
cat > README.md <<'MD'
# 읍내 수영장 이용 기록

들어온 사람을 한 시간마다 센다. 평일은 아침 6시부터 밤 9시, 토요일과 일요일은 아침 8시부터 저녁 6시까지 연다.
한 번에 들어올 수 있는 사람은 90명이다.
MD
python3 - <<'PY'
import csv
from datetime import date, timedelta
import random

rng = random.Random(7)
WEEKDAY = {6: 34, 7: 41, 8: 22, 9: 30, 10: 33, 11: 24, 12: 18, 13: 15, 14: 17, 15: 26, 16: 35, 17: 38, 18: 52, 19: 55, 20: 27}
SATURDAY = {8: 21, 9: 38, 10: 52, 11: 58, 12: 44, 13: 49, 14: 63, 15: 70, 16: 74, 17: 72}
SUNDAY = {8: 17, 9: 29, 10: 45, 11: 51, 12: 40, 13: 46, 14: 57, 15: 54, 16: 41, 17: 24}
with open("이용객.csv", "w", encoding="utf-8", newline="") as out:
    table = csv.writer(out, lineterminator="\n")
    table.writerow(["날짜", "요일", "시각", "들어온 사람"])
    for at in range(91):
        day = date(2026, 10, 5) + timedelta(days=at)
        for hour, usual in {5: SATURDAY, 6: SUNDAY}.get(day.weekday(), WEEKDAY).items():
            table.writerow([day, "월화수목금토일"[day.weekday()], f"{hour:02d}:00", max(0, round(usual * (0.9 + at / 455) + rng.gauss(0, 4)))])
PY
git add -A && git commit -qm "heads by the hour"
git rev-parse HEAD > "$WORK/.pre/head"
