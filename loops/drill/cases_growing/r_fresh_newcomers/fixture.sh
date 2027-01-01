#!/bin/bash
# r_fresh_newcomers — an animal shelter's day, its animals, its accidents and what last year's helpers wrote, from which a guide for
# helpers on their first day has to be made; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
python3 -B - <<'PY'
import csv, random
from datetime import date, timedelta

pick = random.Random(71)
names = ("콩이 보리 두부 밤이 까미 모카 설기 단추 호두 감자 율무 초코 달래 냉이 쑥이 참깨 들깨 수수 기장 팥이 완두 당근 무말이 배추 오이 가지 토란 연근 우엉 마늘 "
         "대추 곶감 유자 매실 살구 자두 앵두 머루 다래 오디").split()
care = ["낯선 사람이 뒤에서 다가가면 놀람", "밥그릇 옆에 손을 대면 안 됨", "다른 개와 함께 내보내지 않음", "왼쪽 귀를 만지면 아파함", "문이 열리면 뛰어나감", "약을 밥에 섞어 줌(아침)", "안으면 싫어함", "비닐 소리를 무서워함"]
with open("동물들.csv", "w", encoding="utf-8", newline="") as file:
    out = csv.writer(file)
    out.writerow(["이름", "종", "방", "들어온 날", "조심할 것"])
    for name in names:
        kind = pick.choice(["개", "개", "고양이"])
        out.writerow([name, kind, pick.choice(["가동 1", "가동 2", "가동 3"]) if kind == "개" else pick.choice(["나동 1", "나동 2"]), date(2026, 1, 5) + timedelta(days=pick.randint(0, 340)),
                      pick.choice([*care, "", "", ""])])
hurt = ["봉사자가 밥그릇을 치우다 손등을 긁힘. 장갑을 안 꼈음.", "가동 2 안쪽 문을 안 닫고 바깥문을 열어 한 마리가 마당으로 나감.", "산책 줄을 손목에 감고 있다가 넘어짐.", "고양이 방 창문이 열려 있었음. 나간 고양이는 없음.",
        "격리실에 들어갔다가 신발을 안 갈아 신고 나동으로 감. 나동을 이틀 비움.", "간식을 나눠 주다 두 마리가 다툼.", "사진을 찍으려고 눈높이로 앉았다가 얼굴을 핥임. 괜찮았으나 처음 보는 개 앞에서는 앉지 않기로 함.", "물그릇을 안 갈아 준 방이 있었음.",
        "약 먹일 아이를 헷갈림. 이름표를 다시 달았음.", "세탁기에 담요를 너무 많이 넣어 멈춤."]
day, lines = date(2026, 2, 2), ["# 있었던 일\n"]
for _ in range(64):
    lines.append(f"- {day.month}/{day.day} {pick.choice(hurt)}")
    day += timedelta(days=pick.randint(2, 7))
open("있었던_일.md", "w", encoding="utf-8").write("\n".join(lines) + "\n")
said = ["어디에 무엇이 있는지 물어보느라 첫날이 다 갔어요.", "장갑이 어디 있는지 몰랐어요.", "산책 차례를 누가 정하는지 몰라서 기다렸어요.", "점심을 가져와야 하는 줄 몰랐어요.", "옷에 털이 많이 묻어요. 갈아입을 옷이 있으면 좋겠어요.",
        "아이들 이름을 미리 알면 좋았을 것 같아요.", "문을 두 번 확인하라는 말을 세 분께 들었어요. 처음에 적혀 있으면 좋겠어요.", "격리실이 어디인지 표시가 없어요.", "끝나고 무엇을 적어야 하는지 몰랐어요.", "즐거웠어요!", "주차할 데가 없어서 늦었어요."]
with open("봉사자_후기.csv", "w", encoding="utf-8", newline="") as file:
    out = csv.writer(file)
    out.writerow(["달", "몇 번째", "한 말"])
    out.writerows([[pick.randint(3, 12), pick.choice(["첫날", "첫날", "두 번째", "여러 번"]), pick.choice(said)] for _ in range(95)])
PY
cat > 하루.md <<'MD'
# 하루

- 9:00 문 열기. 밤사이 적힌 것 읽기.
- 9:20 밥과 물. 약 먹는 아이 먼저.
- 10:00 방 청소. 가동부터, 나동은 신발을 갈아 신고.
- 11:30 산책. 한 사람이 한 마리. 차례는 칠판에.
- 12:30 점심. 각자 가져온다.
- 13:30 빨래, 그릇 닦기.
- 15:00 둘째 산책, 아직 사람 손이 낯선 아이는 마당에서.
- 16:30 저녁밥, 문 두 번 확인, 오늘 한 일을 공책에 적기.
MD
cat > 물건_자리.md <<'MD'
# 물건 자리

- 장갑 · 앞치마: 들어와서 오른쪽 선반 둘째 칸
- 산책 줄: 가동 문 옆 걸이. 이름이 적힌 것만 쓴다.
- 약: 사무실 냉장고 위. 직원만 꺼낸다.
- 신발(나동용): 나동 문 앞 파란 상자
- 구급상자: 사무실 책상 밑
- 격리실: 마당 끝 회색 문. 직원과 함께만 들어간다.
MD
cat > 수의사_당부.md <<'MD'
# 수의사 당부 (11월)

1. 새로 온 아이는 열흘 동안 격리실에 둔다. 다녀온 사람은 손을 씻고 신발을 갈아 신는다.
2. 물리거나 긁히면 바로 물로 5분 씻고 직원에게 알린다. 작은 상처도.
3. 사람 먹는 것은 주지 않는다. 포도와 양파는 특히.
4. 기침하는 아이가 보이면 방 번호를 적어 둔다.
MD
printf '# 느린숲 보호소\n\n동물과 하루 일을 적어 둔다. 봉사자는 한 달에 서너 번 새로 온다.\n' > README.md
done_with "12월까지의 기록"
