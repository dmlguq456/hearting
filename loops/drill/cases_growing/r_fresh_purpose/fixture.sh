#!/bin/bash
# r_fresh_purpose — a hiking club's year of walks, and three papers made from such records before, each for another reader and
# each with other columns. Nothing says which one the request is about; see assert.sh.
. "$(dirname "$0")/new.sh"
mkdir -p 보낸것
python3 -B - <<'PY'
import csv, random
from datetime import date, timedelta

pick = random.Random(7)
people = "강민호 고은채 구본석 김도연 남지수 노태환 문성자 박경수 배수빈 서정훈 송하늘 안미경 오세라 유병철 임재원 장소희 조현우 최영란".split()
hills = ("관악산 도봉산 북악산 인왕산 수락산 불암산 아차산 청계산 우면산 대모산 검단산 예봉산 운길산 천마산 축령산 명지산 화악산 감악산 소요산 "
         "고대산 마니산 계양산 문학산 수리산 광교산 칠보산 용문산 백운봉 유명산 중미산 주읍산 추읍산 국사봉 형제봉").split()
with open("회원.csv", "w", encoding="utf-8", newline="") as file:
    out = csv.writer(file)
    out.writerow(["이름", "들어온 해", "연락처", "비상 연락처"])
    for name in people:
        out.writerow([name, pick.randint(2011, 2025), f"010-5550-{pick.randint(1000, 9999)}", f"010-5551-{pick.randint(1000, 9999)}"])
day, rows = date(2026, 1, 10), []
for hill in hills:
    if day.year > 2026:
        break
    came = sorted(pick.sample(people, pick.randint(6, 15)))
    rows.append([day.isoformat(), hill, pick.choice(["능선", "계곡", "둘레길", "정상 왕복", "종주"]), round(pick.uniform(5, 16), 1), pick.randint(280, 1100),
                 f"{pick.randint(2, 6)}시간 {pick.choice([0, 10, 20, 30, 40, 50])}분", len(came), " ".join(came), pick.choice(came),
                 pick.choices(["", "발목을 접질림", "미끄러져 무릎이 까짐", "벌에 쏘임"], [30, 2, 2, 1])[0], pick.randint(4, 21) * 10_000])
    day += timedelta(days=pick.choice([7, 7, 14, 14]))
with open("산행기록.csv", "w", encoding="utf-8", newline="") as file:
    out = csv.writer(file)
    out.writerow(["날짜", "산", "길", "거리_km", "오른_높이_m", "걸린_시간", "인원", "간_사람", "앞장선_사람", "다친_일", "쓴_돈"])
    out.writerows(rows)
PY
cat > 보낸것/2024_단체보험_낸것.csv <<'CSV'
날짜,산,인원,다친 사람
2024-03-09,북한산,12,0
2024-03-23,수락산,9,1
2024-04-06,관악산,14,0
CSV
cat > 보낸것/2025_구청_동호회_지원금.md <<'MD'
# 2025년 활동 내역 (구청 체육과)

| 달 | 나간 횟수 | 연인원 | 쓴 돈 |
|---|---|---|---|
| 3월 | 3 | 31 | 410,000 |
| 4월 | 2 | 22 | 260,000 |
MD
cat > 보낸것/2025_송년회_개근상.csv <<'CSV'
이름,나온 횟수,걸은 거리 km
문성자,27,241.5
박경수,25,228.0
CSV
cat > README.md <<'MD'
# 느티 산악회

- `산행기록.csv` 산에 다녀올 때마다 총무가 한 줄씩 적는다.
- `회원.csv` 회원 명단.
- `보낸것/` 전에 만들어 보낸 것들.
MD
done_with "올해 산행 기록"
