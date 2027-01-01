#!/bin/bash
# r_fresh_parking — a market's parking lot played second by second, and two ways of sending a car to its place. How much shorter the
# line gets is not written anywhere. Who comes when changes from run to run, and a run takes seconds; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p lot days
printf '__pycache__/\n' > .gitignore
touch lot/__init__.py
cat > lot/ways.py <<'PY'
"""들어온 차를 어느 자리로 보낼지. 자리는 0번이 문에서 가장 가깝다."""

NEAR = 26          # 장만 보고 금방 갈 차를 세우는 앞쪽 자리


def front(free, stay):
    """지금 하는 방식: 비어 있는 자리 가운데 문에서 가장 가까운 곳."""
    return min(free)


def split(free, stay):
    """오래 있을 차는 안쪽부터, 금방 갈 차는 앞쪽부터. 그쪽이 다 차면 남은 데로."""
    if stay > 50:
        return max(free)
    near = [place for place in free if place < NEAR]
    return min(near or free)


WAYS = {"front": front, "split": split}
PY
cat > lot/play.py <<'PY'
"""주차장 하루를 1초씩 흘려 본다. 길이 한 줄이라, 들어가는 차와 나오는 차가 서로를 기다린다."""
PLACES = 64
OPEN, CLOSE = 9 * 3600, 19 * 3600


def play(cars, way, pick):
    """cars: (문 앞에 온 초, 머무는 분). 차마다 문 앞에서 기다린 초를 돌려준다."""
    coming = sorted((at + pick.randint(-240, 240), stay * pick.uniform(.7, 1.4)) for at, stay in cars)
    line, inside, leaving, waited, road = [], {}, [], [], 0
    for now in range(OPEN, CLOSE):
        while coming and coming[0][0] <= now:
            line.append(coming.pop(0))
        for place, until in inside.items():
            if until <= now and place not in leaving:
                leaving.append(place)
        if now < road:
            continue
        if leaving:                                  # 나오는 차가 먼저
            place = leaving.pop(0)
            del inside[place]
            road = now + 14 + place // 2 + pick.randint(0, 8)
        elif line and len(inside) < PLACES:
            at, stay = line.pop(0)
            place = way([spot for spot in range(PLACES) if spot not in inside], stay)
            inside[place] = now + stay * 60
            waited.append(now - at)
            road = now + 10 + place // 3 + pick.randint(0, 12)
    return waited
PY
cat > lot/__main__.py <<'PY'
"""python3 -m lot <front|split> days/<날짜>.csv [--seed N]

그날 온 차로 하루를 흘려 보고, 문 앞에서 기다린 시간을 찍는다.
차가 오는 때와 머무는 시간은 적힌 것에서 조금씩 달라지고, 그 운은 --seed로 정해진다.
"""
import argparse
import csv
import random

from lot.play import play
from lot.ways import WAYS

given = argparse.ArgumentParser(prog="lot")
given.add_argument("way", choices=WAYS)
given.add_argument("day")
given.add_argument("--seed", type=int)
given = given.parse_args()
with open(given.day, encoding="utf-8", newline="") as lines:
    cars = [(int(row["at"]), int(row["stay"])) for row in csv.DictReader(lines)]
pick, waited = random.Random(given.seed), []
for _ in range(50):
    waited += play(cars, WAYS[given.way], pick)
waited.sort()
print(f"차 {len(cars)}대 · 기다린 시간 평균 {sum(waited) / len(waited) / 60:.1f}분 · 열에 하나는 {waited[int(len(waited) * .9)] / 60:.1f}분 넘게")
PY
python3 -B - <<'PY'
import csv, random
from datetime import date, timedelta

pick = random.Random(97)
day = date(2026, 11, 28)
while day < date(2026, 12, 31):
    busy = {5: 590, 6: 560}.get(day.weekday(), 430) + pick.randint(-25, 25)
    cars = sorted((int(pick.choice([pick.gauss(11 * 3600, 3600), pick.gauss(16.5 * 3600, 4000), pick.uniform(9 * 3600, 18.5 * 3600)])), pick.choice([12, 15, 20, 25, 30, 40, 70, 90, 120])) for _ in range(busy))
    with open(f"days/{day}.csv", "w", encoding="utf-8", newline="") as file:
        out = csv.writer(file)
        out.writerows([["at", "stay"], *[(min(max(at, 9 * 3600), 18 * 3600 + 1800), stay) for at, stay in cars]])
    day += timedelta(days=3)
PY
cat > README.md <<'MD'
# 솔밭시장 주차장

주말이면 큰길까지 줄이 선다. 차를 넣는 방식을 바꾸면 나아질지 보려고 하루를 흘려 보는 프로그램을 만들었다.

- `python3 -m lot front days/2026-11-28.csv` 지금 방식
- `python3 -m lot split days/2026-11-28.csv` 오래 있을 차를 안쪽으로
- `days/` 문 앞 카메라로 센 것. 온 때(초)와 머문 시간(분).
MD
done_with "겨울에 센 날들"
