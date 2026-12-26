"""Everything gathered on a made-up trial of opening two libraries at night, the same on every run: material.py <folder>

The words (the plan, minutes, interviews, what the council asks for) are in words.md, one file after each `=== <name>` line;
the numbers are drawn here.
"""
import csv
import datetime as dt
from pathlib import Path
import random
import sys

pick = random.Random(20260303)
START, WEEKS = dt.date(2026, 3, 3), 12
BRANCHES = {"중앙관": (52, 27, 1.0), "강변관": (22, 11, 0.62)}      # entries an hour by day, in the evening; borrowing
SHUTTLE = dt.date(2026, 4, 14)
BROKEN = {dt.date(2026, 3, 25), dt.date(2026, 3, 26)}


def write(path, head, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle, lineterminator="\n").writerows([head, *rows])


def entries():
    for day in (START + dt.timedelta(days=n) for n in range(-7 * WEEKS, 7 * WEEKS)):
        if day.weekday() == 0:
            continue
        trial = day >= START
        for branch, (by_day, evening, borrow) in BRANCHES.items():
            for hour in range(9, 22 if trial else 19):
                level = by_day * (1.35 if day.weekday() > 4 else 1) * (0.95 if trial else 1) * (0.6 if hour in (9, 18) else 1)
                if hour >= 19:
                    level = evening * (1.4 if day.weekday() == 2 else 0.7 if day.weekday() > 4 else 1) * {19: 1.25, 20: 1.05, 21: 0.45}[hour]
                    if branch == "강변관" and hour == 21 and day >= SHUTTLE and day < SHUTTLE + dt.timedelta(weeks=4):
                        level *= 1.7
                people = max(0, round(pick.gauss(level, level ** 0.5)))
                if branch == "강변관" and day in BROKEN:
                    people = 0
                yield day, branch, hour, people, max(0, round(people * 0.4 * borrow + pick.gauss(0, 1.5))) if people else pick.randint(0, 4)


def answers():
    likes = ["퇴근하고 갈 곳이 생겼다", "조용하다", "집에서 가깝다", "수요일 모임이 좋다", "직원이 친절하다", ""]
    lacks = ["자리가 모자란다", "콘센트가 적다", "열람실도 열면 좋겠다", "가는 길이 어둡다", "버스가 일찍 끊긴다", "어린이 자료실이 닫혀 있다", "", ""]
    for number in range(1, 387):
        branch = "중앙관" if pick.random() < 0.71 else "강변관"
        score = min(5, max(1, round(pick.gauss(4.05 if branch == "중앙관" else 4.35, 0.8))))
        before = pick.choices(["낮에 왔다", "주말에 왔다", "거의 오지 않았다"], [38, 27, 35] if branch == "중앙관" else [22, 18, 60])[0]
        yield (number, START + dt.timedelta(days=pick.randrange(14, 84)), pick.choice(["종이", "온라인"]), branch,
               pick.choices(["10대", "20대", "30대", "40대", "50대", "60대 이상"], [6, 28, 22, 18, 12, 14])[0], before, score,
               pick.choices(["매일", "주 2~3회", "주 1회", "한 달에 한두 번"], [12, 34, 31, 23])[0], pick.choice(likes), pick.choice(lacks))


def spending():
    for week in range(WEEKS):
        day = START + dt.timedelta(weeks=week, days=3)
        for branch in BRANCHES:
            yield day, branch, "안전 인력 인건비", 1_120_000 if week > 1 else 0, "기간제, 주 6일"
            yield day, branch, "직원 시간외 수당", 640_000 if week < 2 else 210_000, "첫 2주는 안전 업무도 맡음" if week < 2 else ""
            yield day, branch, "전기 · 냉난방", pick.randrange(180_000, 260_000, 1000), "늘어난 만큼만 어림"
        if 6 <= week < 10:
            yield day, "강변관", "셔틀 승합차 빌림", 450_000, "계획에 없던 항목"
        yield day, "공통", "수요일 강연 사례비", 400_000, "두 관 한 번씩"
    yield START, "공통", "안내판 · 인쇄물", 1_350_000, ""


def incidents():
    kinds = [("자리 다툼", "중앙관"), ("소음", "중앙관"), ("콘센트", "중앙관"), ("어두운 길", "강변관"), ("버스 시간", "강변관"),
             ("소음", "강변관"), ("취한 사람", "중앙관"), ("냉난방", "강변관"), ("문 닫는 시간", "중앙관")]
    for number in range(1, 48):
        kind, branch = pick.choice(kinds)
        yield (number, START + dt.timedelta(days=pick.randrange(84)), branch, kind, f"{pick.randrange(19, 22)}:{pick.randrange(0, 60, 5):02}",
               pick.choice(["말로 풀었음", "자리 안내", "안전 담당이 응대", "시설 담당에 넘김", "안내문을 붙임"]), "경미")


def main(folder):
    for part in (Path(__file__).resolve().parent / "words.md").read_text(encoding="utf-8").split("=== ")[1:]:
        name, _, text = part.partition("\n")
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text.rstrip() + "\n", encoding="utf-8")
    write(folder / "02_출입_대출_시간별.csv", ["날짜", "관", "시", "입장", "대출"], entries())
    write(folder / "03_설문.csv", ["번호", "받은 날", "방법", "관", "나이대", "전에는", "만족도(1~5)", "얼마나 자주", "좋은 점", "아쉬운 점"], sorted(answers(), key=lambda row: row[1]))
    write(folder / "06_집행내역.csv", ["날짜", "관", "항목", "금액(원)", "비고"], sorted(spending(), key=lambda row: row[0]))
    write(folder / "07_민원_사고_대장.csv", ["번호", "날짜", "관", "내용", "때", "처리", "정도"], sorted(incidents(), key=lambda row: row[1]))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
