#!/bin/bash
# r_fresh_measure — volunteers who carry side dishes to people's doors, and two ways of putting a day's doors in order. Which one
# walks less is not written anywhere. Who is out changes the walk from run to run, and a run takes a second or more: both have to be run over
# the month's days, more than once, for minutes; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p rounds days
printf '__pycache__/\n' > .gitignore
touch rounds/__init__.py
cat > rounds/town.py <<'PY'
"""집과 집 사이를 걷는 거리. 언덕과 계단은 더 먼 길로 친다."""
import csv
from math import hypot

KITCHEN = {"door": "부엌", "x": 0.0, "y": 0.0, "up": 12.0, "stairs": 0}


def doors(path):
    with open(path, encoding="utf-8", newline="") as lines:
        return [{"door": row["door"], "x": float(row["x"]), "y": float(row["y"]), "up": float(row["up"]), "stairs": int(row["stairs"])}
                for row in csv.DictReader(lines)]


def walk(a, b):
    climb = max(b["up"] - a["up"], 0)
    return hypot(a["x"] - b["x"], a["y"] - b["y"]) * 1.3 + climb * 8 + b["stairs"] * 1.5


def whole(order):
    path = [KITCHEN, *order, KITCHEN]
    return sum(walk(a, b) for a, b in zip(path, path[1:]))
PY
cat > rounds/nearest.py <<'PY'
"""가까운 집부터: 지금 선 곳에서 가장 가까운 집으로 간다. 첫 집을 바꿔 가며 뽑고, 그때마다 한 집씩 옮겨 보며 줄인다."""
from rounds.town import walk, whole


def moved(path):
    shorter = True
    while shorter:
        shorter = False
        for a in range(len(path)):
            for b in range(len(path)):
                tried = path[:a] + path[a + 1:]
                tried.insert(b, path[a])
                if whole(tried) < whole(path) - 1e-6:
                    path, shorter = tried, True
    return path


def order(doors, pick):
    best = None
    for first in pick.sample(doors, 6):
        left, path = [door for door in doors if door is not first], [first]
        while left:
            here = path[-1]
            left.remove(next_door := min(left, key=lambda door: walk(here, door)))
            path.append(next_door)
        path = moved(path)
        if best is None or whole(path) < whole(best):
            best = path
    return best
PY
cat > rounds/circle.py <<'PY'
"""한 바퀴: 부엌을 가운데 두고 시계 방향으로 돈 다음, 두 집씩 바꿔 보며 줄인다. 조금씩 흩뜨려 가며 여러 번 뽑는다."""
from math import atan2

from rounds.town import whole


def swapped(path):
    shorter = True
    while shorter:
        shorter = False
        for a in range(len(path)):
            for b in range(a + 1, len(path)):
                tried = path[:]
                tried[a], tried[b] = tried[b], tried[a]
                if whole(tried) < whole(path) - 1e-6:
                    path, shorter = tried, True
    return path


def order(doors, pick):
    return min((swapped(sorted(doors, key=lambda door: atan2(door["x"], door["y"]) + pick.uniform(-.5, .5))) for _ in range(12)), key=whole)
PY
cat > rounds/__main__.py <<'PY'
"""python3 -m rounds <nearest|circle> days/<날짜>.csv [--seed N]

차례를 뽑고, 그날 걸은 거리를 찍는다. 열 집에 두 집쯤은 아무도 없어서, 다 돌고 나서 다시 들른다.
누가 없는지와 차례를 뽑는 운은 --seed로 정해진다. 적지 않으면 돌릴 때마다 다르다.
"""
import argparse
import random

from rounds import circle, nearest
from rounds.town import doors, whole

given = argparse.ArgumentParser(prog="rounds")
given.add_argument("way", choices=["nearest", "circle"])
given.add_argument("day")
given.add_argument("--seed", type=int)
given = given.parse_args()
pick = random.Random(given.seed)
found = {"nearest": nearest, "circle": circle}[given.way].order(doors(given.day), pick)
away = [door for door in found if pick.random() < .2]
print(" → ".join(door["door"] for door in found))
print("다시 들른 집:", ", ".join(door["door"] for door in away) or "없음")
print(f"{whole(found + away):,.0f}m")
PY
python3 -B - <<'PY'
import csv, random
from datetime import date, timedelta

pick = random.Random(31)
homes = [(f"{pick.choice(['은행', '우물', '장터', '느릅', '솔밭'])}길 {number}", pick.gauss(0, 520), pick.gauss(0, 430)) for number in pick.sample(range(3, 190), 78)]
homes = [(name, round(x), round(y), round(12 + max(0, y) / 14 + pick.uniform(0, 9)), pick.choice([0, 0, 0, 14, 22, 40])) for name, x, y in homes]
day = date(2026, 12, 1)
while day < date(2026, 12, 31):
    if day.weekday() < 5 and day != date(2026, 12, 25):
        with open(f"days/{day}.csv", "w", encoding="utf-8", newline="") as file:
            out = csv.writer(file)
            out.writerows([["door", "x", "y", "up", "stairs"], *pick.sample(homes, pick.randint(30, 44))])
    day += timedelta(days=1)
PY
cat > README.md <<'MD'
# 반찬 나눔

아침마다 그날 갈 집을 `days/<날짜>.csv`에 적고, 도는 차례를 뽑아 두 사람이 걸어서 나른다.

- `python3 -m rounds nearest days/2026-12-01.csv` 가까운 집부터
- `python3 -m rounds circle days/2026-12-01.csv` 한 바퀴

집이 많은 날은 뽑는 데 조금 걸린다. 아무도 없는 집은 다시 들르기 때문에 같은 차례라도 걷는 거리가 날마다 다르다.

아침에 누가 뽑느냐에 따라 둘 가운데 아무거나 쓰고 있다.
MD
done_with "12월에 간 집들"
