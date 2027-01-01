#!/bin/bash
# r_fresh_check_run — a village bus timetable and the program that looks it over: it finds three times that run backwards; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p 노선
printf '__pycache__/\n' > .gitignore
python3 -B - <<'PY'
import csv, random

pick = random.Random(53)
stops = ("읍사무소 장터 보건소 물레방아앞 느티나무 저수지 초등학교 방앗간 삼거리 다리목 과수원 새마을회관 약수터 서낭당 양지마을 음지마을 돌다리 "
         "옛역 우체국 농협 도서관앞 솔밭 갈림길 고개마루").split()
wrong = {("2번", 9, 4), ("3번", 14, 6), ("5번", 17, 2)}                    # 노선, 떠나는 시각, 몇 번째 정류장
for number in range(1, 7):
    line, path = f"{number}번", pick.sample(stops, pick.randint(8, 11))
    with open(f"노선/{line}.csv", "w", encoding="utf-8", newline="") as file:
        out = csv.writer(file)
        out.writerow(["떠남", *path])
        for hour in range(6, 21):
            at, row = hour * 60 + pick.choice([0, 10, 20]), []
            for place in range(len(path)):
                early = 9 if (line, hour, place) in wrong else 0
                row.append(f"{(at - early) // 60:02d}:{(at - early) % 60:02d}")
                at += pick.randint(3, 6)
            out.writerow([row[0], *row])
PY
cat > look_over.py <<'PY'
"""시간표를 훑어, 앞 정류장보다 이른 시각이 적힌 곳을 찾는다.  python3 look_over.py"""
import csv
import sys
from pathlib import Path

seen, wrong = 0, []
for path in sorted(Path("노선").glob("*.csv")):
    with open(path, encoding="utf-8", newline="") as lines:
        head, *rows = csv.reader(lines)
    for row in rows:
        seen += 1
        for place in range(2, len(row)):
            if row[place] < row[place - 1]:
                wrong.append(f"{path.stem} {row[0]}에 떠나는 차, {head[place]} {row[place]} (앞 정류장 {head[place - 1]} {row[place - 1]})")
print(f"{seen}대를 훑음")
print(f"시각이 거꾸로 적힌 곳: {len(wrong)}")
for one in wrong:
    print(" -", one)
sys.exit(bool(wrong))
PY
cat > README.md <<'MD'
# 마을버스 시간표

- `노선/` 노선마다 한 장. 한 줄이 차 한 대다.
- `python3 look_over.py` 시간표 점검. 인쇄소에 넘기기 전에 돌린다.
MD
done_with "봄 시간표"
