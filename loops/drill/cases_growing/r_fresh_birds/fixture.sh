#!/bin/bash
# r_fresh_birds — a program that tells a bird by its call, and a dial for how hard the wind blows. How fast it gets worse is not
# written anywhere: every wind has to be run, more than once, and a run takes seconds; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p birds
printf '__pycache__/\n' > .gitignore
touch birds/__init__.py
cat > birds/calls.py <<'PY'
"""새 여덟 가지의 울음. 높낮이를 100분의 1초마다 적은 것이 틀이고, 들은 소리는 틀을 늘이고 흔든 다음 바람을 섞은 것이다."""
from math import pi, sin

LONG = 90


def shape(low, high, turns, fall):
    return [low + (high - low) * (.5 + .5 * sin(2 * pi * turns * step / LONG)) - fall * step / LONG for step in range(LONG)]


CALLS = {"박새": shape(3.1, 5.2, 4, .2), "곤줄박이": shape(3.0, 5.0, 3.5, .5), "쇠박새": shape(3.3, 5.4, 4.4, .1), "딱새": shape(2.6, 4.9, 2, .9),
         "직박구리": shape(2.1, 4.1, 2.6, .3), "휘파람새": shape(1.6, 4.0, 1, -.9), "꾀꼬리": shape(1.5, 3.3, 1.6, .4), "되지빠귀": shape(1.8, 3.6, 2.1, .2)}


def heard(name, wind, pick):
    """바람이 셀수록 높낮이가 더 흔들리고, 끊겨서 안 들리는 데가 많아진다."""
    stretch, move = pick.uniform(.88, 1.14), pick.gauss(0, .14)
    call, rough = CALLS[name], .16 + .2 * wind
    found = []
    for step in range(int(LONG * stretch)):
        at = min(int(step / stretch), LONG - 1)
        found.append(None if pick.random() < .05 * wind else call[at] + move + pick.gauss(0, rough))
    return [one for one in found if one is not None] or [0.0]
PY
cat > birds/guess.py <<'PY'
"""들은 소리를 여덟 틀에 하나씩 맞춰 보고 가장 가까운 것을 고른다. 빠르고 느린 것은 늘이고 줄여 가며 맞춘다."""
from birds.calls import CALLS


def apart(heard, call):
    before = [0.0] + [float("inf")] * len(call)
    for sound in heard:
        now = [float("inf")]
        for place, tone in enumerate(call, 1):
            now.append(abs(sound - tone) + min(before[place], before[place - 1], now[place - 1]))
        before = now
    return before[-1] / len(heard)


def guess(heard):
    return min(CALLS, key=lambda name: apart(heard, CALLS[name]))
PY
cat > birds/__main__.py <<'PY'
"""python3 -m birds [--wind 0~6] [--each 12] [--seed N]

새마다 --each번씩 들려주고 몇 번 맞히는지 센다. 무엇이 들리는지는 --seed로 정해진다. 적지 않으면 돌릴 때마다 다르다.
"""
import argparse
import random

from birds.calls import CALLS, heard
from birds.guess import guess

given = argparse.ArgumentParser(prog="birds")
given.add_argument("--wind", type=float, default=1)
given.add_argument("--each", type=int, default=12)
given.add_argument("--seed", type=int)
given = given.parse_args()
pick, right = random.Random(given.seed), 0
for name in CALLS:
    hits = sum(guess(heard(name, given.wind, pick)) == name for _ in range(given.each))
    right += hits
    print(f"{name}: {hits}/{given.each}")
print(f"바람 {given.wind:g}: {right}/{given.each * len(CALLS)}")
PY
cat > README.md <<'MD'
# 새소리 알아맞히기

숲 입구에 둔 마이크로 새 이름을 맞힌다. 여름에 처음 만들었다.

- `python3 -m birds --wind 2` 바람 세기를 정해 들려주고 몇 번 맞히는지 센다.
- 바람은 0(없음)에서 6(가지가 크게 흔들림)까지.

맑은 날은 잘 맞히는데 바람 부는 날 이름이 자꾸 바뀐다고들 한다.
MD
done_with "여름에 만든 것"
