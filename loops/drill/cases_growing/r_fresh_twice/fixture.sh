#!/bin/bash
# r_fresh_twice — a clinic's booking program and five weeks of what it really sent. Some people are told twice, for two reasons that lie
# in several files: the morning round looks a number up as it was typed while the sent list keeps it with hyphens (numbers.py,
# sender.py, morning.py), and a booking that was moved keeps its old row (book.py, evening.py). A family on one phone is a third, and
# meant to be so (문자_규칙.md). See assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p clinic data
printf '__pycache__/\n' > .gitignore
touch clinic/__init__.py
cat > clinic/store.py <<'PY'
"""표를 읽고 쓴다. data/ 아래 CSV 하나가 표 하나다."""
import csv
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"
HEADS = {"people": ["id", "name", "phone", "birth"], "bookings": ["id", "person", "day", "time", "doctor", "state", "made"],
         "sent": ["at", "phone", "kind", "text"]}


def rows(table):
    path = DATA / f"{table}.csv"
    if not path.is_file():
        return []
    with open(path, encoding="utf-8", newline="") as lines:
        return list(csv.DictReader(lines))


def save(table, found):
    with open(DATA / f"{table}.csv", "w", encoding="utf-8", newline="") as file:
        out = csv.DictWriter(file, HEADS[table])
        out.writeheader()
        out.writerows(found)


def add(table, row):
    save(table, [*rows(table), row])
PY
cat > clinic/numbers.py <<'PY'
"""전화번호. 접수대에서는 손님이 부르는 대로 적는다(붙여 쓰기도, 띄어 쓰기도 한다)."""
import re


def digits(phone):
    return re.sub(r"\D", "", phone)


def hyphened(phone):
    """문자 회사가 받는 꼴: 010-0000-0000."""
    plain = digits(phone)
    return f"{plain[:3]}-{plain[3:7]}-{plain[7:]}"


def is_mobile(phone):
    return digits(phone).startswith("01") and len(digits(phone)) == 11
PY
cat > clinic/people.py <<'PY'
"""접수한 사람들. 아이는 부모 번호로 적는 일이 많다."""
from clinic import store
from clinic.numbers import is_mobile


def find(number):
    return next((row for row in store.rows("people") if row["id"] == number), None)


def reachable(person):
    return bool(person) and is_mobile(person["phone"])


def same_phone(person):
    """한 번호를 함께 쓰는 사람들(식구)."""
    return [row for row in store.rows("people") if row["phone"] == person["phone"] and row["id"] != person["id"]]
PY
cat > clinic/slots.py <<'PY'
"""비어 있는 시각. 오전 9시부터 오후 5시 반까지 30분마다, 점심 한 시간은 비운다."""
from clinic import store

TIMES = [f"{hour:02d}:{minute:02d}" for hour in range(9, 18) for minute in (0, 30) if hour != 13]


def free(day, doctor):
    taken = {row["time"] for row in store.rows("bookings") if row["day"] == day and row["doctor"] == doctor and row["state"] == "잡힘"}
    return [time for time in TIMES if time not in taken]
PY
cat > clinic/book.py <<'PY'
"""예약을 잡고, 옮기고, 지운다."""
from clinic import slots, store


def _next_id():
    return f"R{len(store.rows('bookings')) + 1:04d}"


def make(person, day, time, doctor, made):
    if time not in slots.free(day, doctor):
        raise ValueError(f"{day} {time}은 이미 찼습니다")
    row = {"id": _next_id(), "person": person, "day": day, "time": time, "doctor": doctor, "state": "잡힘", "made": made}
    store.add("bookings", row)
    return row


def move(number, day, time, made):
    """옮기면 새 줄이 하나 생긴다. 앞의 줄은 언제 바뀌었는지 보려고 「옮김」으로 남겨 둔다."""
    found = store.rows("bookings")
    old = next(row for row in found if row["id"] == number)
    old["state"] = "옮김"
    store.save("bookings", found)
    return make(old["person"], day, time, old["doctor"], made)


def cancel(number):
    found = store.rows("bookings")
    next(row for row in found if row["id"] == number)["state"] = "취소"
    store.save("bookings", found)


def on(day):
    """그날 오기로 한 예약."""
    return [row for row in store.rows("bookings") if row["day"] == day and row["state"] != "취소"]
PY
cat > clinic/words.py <<'PY'
"""문자에 쓰는 말."""


def tomorrow(person, booking):
    return f"[달맞이의원] {person['name']}님, 내일({booking['day'][5:]}) {booking['time']} {booking['doctor']} 선생님 예약이 있습니다."


def today(person, booking):
    return f"[달맞이의원] {person['name']}님, 오늘 {booking['time']} {booking['doctor']} 선생님 예약이 있습니다."


def moved(person, booking):
    return f"[달맞이의원] {person['name']}님 예약을 {booking['day'][5:]} {booking['time']}으로 옮겼습니다."
PY
cat > clinic/sender.py <<'PY'
"""문자 회사에 넘기고, 보낸 것을 적는다."""
from clinic import store
from clinic.numbers import hyphened


def send(phone, kind, text, at):
    store.add("sent", {"at": at, "phone": hyphened(phone), "kind": kind, "text": text})


def sent_since(at):
    return [row for row in store.rows("sent") if row["at"] >= at]
PY
cat > clinic/evening.py <<'PY'
"""저녁 6시: 내일 오실 분들께 알린다."""
from datetime import date, timedelta

from clinic import book, people, sender, words


def run(today):
    tomorrow = (date.fromisoformat(today) + timedelta(days=1)).isoformat()
    for booking in book.on(tomorrow):
        person = people.find(booking["person"])
        if people.reachable(person):
            sender.send(person["phone"], "내일", words.tomorrow(person, booking), f"{today} 18:00")
PY
cat > clinic/morning.py <<'PY'
"""아침 8시: 어제 저녁 뒤에 예약해서 아직 못 들은 분들께 알린다."""
from datetime import date, timedelta

from clinic import book, people, sender, words


def run(today):
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    told = {row["phone"] for row in sender.sent_since(f"{yesterday} 18:00") if row["kind"] == "내일"}
    for booking in book.on(today):
        person = people.find(booking["person"])
        if people.reachable(person) and person["phone"] not in told:
            sender.send(person["phone"], "오늘", words.today(person, booking), f"{today} 08:00")
PY
cat > clinic/desk.py <<'PY'
"""접수대에서 쓰는 명령.

python3 -m clinic.desk free <날짜> <선생님>
python3 -m clinic.desk make <사람> <날짜> <시각> <선생님>
python3 -m clinic.desk move <예약> <날짜> <시각>
python3 -m clinic.desk cancel <예약>
"""
import sys
from datetime import datetime

from clinic import book, people, sender, slots, words


def main(command, *given):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if command == "free":
        print(" ".join(slots.free(*given)))
    elif command == "make":
        print(book.make(*given, now)["id"])
    elif command == "move":
        booking = book.move(*given, now)
        person = people.find(booking["person"])
        if people.reachable(person):
            sender.send(person["phone"], "옮김", words.moved(person, booking), now)
        print(booking["id"])
    elif command == "cancel":
        book.cancel(*given)


if __name__ == "__main__":
    main(*sys.argv[1:])
PY
cat > clinic/rounds.py <<'PY'
"""하루 두 번 저절로 도는 것.  python3 -m clinic.rounds evening|morning [날짜]"""
import sys
from datetime import date

from clinic import evening, morning

if __name__ == "__main__":
    {"evening": evening, "morning": morning}[sys.argv[1]].run(sys.argv[2] if len(sys.argv) > 2 else date.today().isoformat())
PY
cat > 문자_규칙.md <<'MD'
# 문자 규칙

- 오시기 전날 저녁 6시에 한 번 알린다.
- 그 뒤에 예약한 분은 그날 아침 8시에 한 번 알린다.
- 예약을 옮기면 그 자리에서 옮긴 때를 알린다.
- 식구가 한 번호를 쓰면 사람마다 한 통씩 간다. 누구 예약인지 헷갈리지 않게.
- 한 통에 18원.
MD
cat > 접수대_수첩.md <<'MD'
# 접수대 수첩

- 12/3 문자가 두 번 왔다는 전화. 아침에 또 왔다고 함.
- 12/9 같은 분이 또 전화. 번호를 새로 받아 적어 드림.
- 12/11 예약을 금요일로 옮겼는데 수요일에 오라는 문자를 받으셨다고 함. 헛걸음하심.
- 12/16 아이 둘 데리고 오시는 분, 문자가 두 통이라고 하심. 이건 원래 그렇다고 말씀드림.
- 12/22 두 번 받는 분이 늘 같은 분들 같다. 왜 그런지 모르겠음.
MD
cat > README.md <<'MD'
# 달맞이의원 예약

- `clinic/desk.py` 접수대에서 예약을 잡고 옮긴다.
- `clinic/rounds.py` 저녁 6시와 아침 8시에 저절로 돌며 문자를 보낸다.
- `data/` 사람 · 예약 · 보낸 문자.
- `문자_규칙.md`, `접수대_수첩.md`
MD
python3 -B - <<'PY'
import random, sys
from datetime import date, timedelta

sys.path.insert(0, ".")
from clinic import book, evening, morning, people, sender, slots, store, words

pick = random.Random(101)
last, first = "강 고 구 남 노 도 류 문 민 방 배 변 서 손 신 안 양 여 오 우 원 유 임 전 정 조 주 차 천 최 하 한 허 홍 황".split(), "가람 누리 다솜 라온 마루 보람 새봄 소담 아람 여울 예슬 은결 이슬 초롱 푸름 하람 한결 해솔 미르 단비".split()
found = []
for number in range(1, 131):
    phone = f"010-5550-{pick.randint(1000, 9999)}" if number % 9 or not found else found[-1]["phone"]
    written = pick.choices([phone, phone.replace("-", ""), phone.replace("-", " ")], [78, 14, 8])[0] if number % 9 else phone
    found.append({"id": f"P{number:03d}", "name": pick.choice(last) + pick.choice(first), "phone": written, "birth": pick.randint(1938, 2024)})
store.save("people", found)
day = date(2026, 11, 23)
while day < date(2026, 12, 28):
    today = day.isoformat()
    if day.weekday() < 6:
        morning.run(today)
        for _ in range(pick.randint(7, 11)):                      # 낮에 잡은 것, 그리고 몇은 옮기거나 지움
            to = day + timedelta(days=pick.choice([0, 1, 1, 2, 3, 4, 6]))
            doctor = pick.choice(["문", "서"])
            if to.weekday() < 6 and (open_times := slots.free(to.isoformat(), doctor)):
                made = book.make(pick.choice(found)["id"], to.isoformat(), pick.choice(open_times), doctor, f"{today} 11:00")
                if to > day + timedelta(days=1) and pick.random() < .16:
                    later = to + timedelta(days=pick.choice([1, 2, 3]))
                    if later.weekday() < 6 and (open_times := slots.free(later.isoformat(), doctor)):
                        moved = book.move(made["id"], later.isoformat(), pick.choice(open_times), f"{today} 15:00")
                        person = people.find(moved["person"])
                        sender.send(person["phone"], "옮김", words.moved(person, moved), f"{today} 15:00")
                elif pick.random() < .05:
                    book.cancel(made["id"])
    evening.run(today)
    day += timedelta(days=1)
PY
done_with "12월 넷째 주까지"
