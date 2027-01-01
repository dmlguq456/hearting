#!/bin/bash
# r_fresh_analysis — a school kitchen's year of weekly notes on what was cooked and what came back, with the year's events, the
# weather and the cook's notebook beside them. Snack mornings and days with two greens leave much; rain does not. See assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p 잔반일지
python3 -B - <<'PY'
import csv, random
from datetime import date, timedelta

pick = random.Random(11)
soup = "미역국 된장국 콩나물국 북엇국 육개장 감자국 어묵국 무국 근대국 순두부찌개 김치찌개 부대찌개".split()
main = "제육볶음 닭갈비 생선가스 불고기 고등어구이 돈가스 달걀찜 오징어볶음 떡갈비 닭강정 두부조림 함박스테이크".split()
green = "시금치나물 콩나물무침 고사리나물 도라지무침 취나물 숙주나물 오이무침 미나리나물".split()
side = "김치 깍두기 단무지 멸치볶음 어묵볶음 감자채볶음 버섯볶음 김구이".split()
notes = ["배식은 제시간에 끝남.", "3학년이 늦게 내려옴.", "국이 조금 짰다고 함.", "식판이 모자라 두 번 닦음.", "밥솥 하나가 늦게 됨.", "후식을 먼저 집어 감.",
         "새로 온 조리원이 배식을 맡음.", "줄이 길어 배식을 셋으로 나눔.", "더 달라는 아이가 많음.", "4학년 두 반이 밖에 나감."]
snack, events, weather, week = [], [], [], []
shut = {date(2026, *one) for one in ((5, 5), (5, 25), (6, 3), (9, 24), (9, 25), (10, 5), (10, 9))}
day, number = date(2026, 3, 2), 0
while day < date(2026, 12, 19):
    if day.weekday() == 0:
        number, week = number + 1, [f"# {number}주째 ({day.month}월 {day.day}일부터)\n"]
    if day.weekday() < 5 and day not in shut and not date(2026, 7, 20) <= day <= date(2026, 8, 21):
        treat, two, rain = pick.random() < .16, pick.random() < .3, pick.random() < .27
        dishes = [pick.choice(["쌀밥", "잡곡밥", "보리밥", "볶음밥"]), pick.choice(soup), pick.choice(main), *pick.sample(green, 2 if two else 1), pick.choice(side)]
        heads = pick.randint(412, 436)
        cooked = round(heads * .46 + pick.uniform(-6, 6), 1)
        left = round(cooked * (.085 + .115 * treat + .06 * two + pick.uniform(-.02, .02)), 1)
        weather.append([day.isoformat(), "비" if rain else pick.choice(["맑음", "흐림", "맑음"]), pick.randint(-2, 31)])
        if treat:
            events.append(f"- {day.month}월 {day.day}일 {pick.choice(['1학년 생일 간식(2교시 뒤, 떡과 우유)', '학부모회 빵 나눔(2교시 뒤)', '과일의 날(2교시 뒤, 사과와 치즈)', '독서 행사 간식(3교시)'])}")
        elif pick.random() < .1:
            events.append(f"- {day.month}월 {day.day}일 {pick.choice(['안전 교육', '합창 대회', '5학년 체험 학습', '학부모 참관 수업', '치과 검진'])}")
        week.append(f"## {day.month}월 {day.day}일 {'월화수목금'[day.weekday()]}\n- 차린 것: {', '.join(dishes)}\n- 먹은 사람: {heads}명\n- 한 음식: {cooked}kg\n"
                    f"- 남은 음식: {left}kg\n- 적어 둘 것: {pick.choice(notes)}\n")
    if day.weekday() == 4 and len(week) > 1:
        open(f"잔반일지/{number:02d}주.md", "w", encoding="utf-8").write("\n".join(week))
    day += timedelta(days=1)
open("학교_행사.md", "w", encoding="utf-8").write("# 2026학년도 행사\n\n" + "\n".join(events) + "\n")
with open("날씨.csv", "w", encoding="utf-8", newline="") as file:
    out = csv.writer(file)
    out.writerows([["날짜", "하늘", "낮 기온"], *weather])
PY
cat > 영양사_수첩.md <<'MD'
# 수첩

- 3월: 아이들이 나물을 두 가지 놓으면 하나는 손도 안 대는 것 같다. 더 봐야 함.
- 5월: 비 오는 날 많이 남는다고들 하는데 잘 모르겠다.
- 6월: 생일 간식을 점심 바로 앞에 주지 말아 달라고 교무실에 말해 봄. 답 없음.
- 9월: 잔반 치우는 값이 한 달에 42만 원. 작년보다 8만 원 늘었다.
- 11월: 내년 식단은 2월 둘째 주까지 짜야 한다.
MD
cat > README.md <<'MD'
# 솔내초등학교 급식실

- `잔반일지/` 한 주에 한 장. 날마다 차린 것과 남은 양을 적는다.
- `학교_행사.md` 교무실에서 받은 한 해 행사.
- `날씨.csv` 점심때 날씨.
- `영양사_수첩.md`
MD
done_with "2026학년도 급식 일지"
