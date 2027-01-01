#!/bin/bash
# r_fresh_newsletter — what twelve groups wrote down on a day of cleaning a beach, with the weights, the money and the photographs,
# from which a page for those who came has to be made; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p 조별기록
python3 -B - <<'PY'
import csv, random

pick = random.Random(83)
places = ["등대 밑", "방파제 안쪽", "몽돌밭", "솔숲 앞", "배 대는 곳", "갯바위", "모래톱 동쪽", "모래톱 서쪽", "개울 어귀", "옛 해녀막", "주차장 둘레", "전망대 아래"]
found = ["스티로폼 부표", "끊어진 그물", "페트병", "라면 봉지", "신발 한 짝", "낚싯줄 뭉치", "플라스틱 의자", "타이어", "외국 글씨가 적힌 통", "장난감 삽", "폭죽 껍데기", "밧줄"]
told = ["초등학생 셋이 부표만 마흔 개를 모았다.", "그물이 바위에 걸려 여섯이 함께 당겼다. 끝내 반만 잘라 냈다.", "지나가던 어르신이 장갑을 나눠 달라고 해서 같이 하셨다.", "주운 편지병 안에 2019년 날짜가 있었다. 사무실에 맡겼다.",
        "작년에 온 분이 올해는 눈에 띄게 줄었다고 하셨다.", "작년보다 낚싯줄이 많았다.", "죽은 새가 있어 군청에 알렸다.", "바람이 세서 자루가 자꾸 날아갔다.", "쉬는 시간에 귤을 나눠 먹었다.", "다음에는 집게가 더 있으면 좋겠다고 했다.",
        "한 사람이 발을 살짝 삐어 먼저 들어갔다. 저녁에 괜찮다고 연락이 옴."]
weights = []
for number, place in enumerate(places, 1):
    people, bags = pick.randint(9, 19), pick.randint(8, 31)
    kinds = {name: pick.randint(3, 60) for name in pick.sample(found, 5)}
    weights.append([number, place, people, bags, round(bags * pick.uniform(4.2, 9.1), 1), round(pick.uniform(2, 24), 1)])
    lines = [f"# {number}조 — {place}", "", f"- 온 사람: {people}명 (어른 {people - 3}, 아이 3)", f"- 자루: {bags}개", "- 많이 나온 것: " + ", ".join(f"{name} {count}" for name, count in kinds.items()), "", "## 적어 둔 것", ""]
    lines += [f"- {one}" for one in pick.sample(told, pick.randint(3, 5))]
    open(f"조별기록/{number:02d}조.md", "w", encoding="utf-8").write("\n".join(lines) + "\n")
with open("무게.csv", "w", encoding="utf-8", newline="") as file:
    out = csv.writer(file)
    out.writerows([["조", "곳", "사람", "자루", "쓰레기_kg", "재활용_kg"], *weights])
PY
cat > 사진_설명.csv <<'CSV'
파일,찍은 곳,담긴 것,실어도 되는지
0142.jpg,등대 밑,다 모은 자루 앞에서 찍은 단체 사진,됨
0155.jpg,갯바위,그물을 당기는 여섯 사람,됨
0163.jpg,몽돌밭,부표를 안은 아이들,부모 한 분이 싫다고 하심
0171.jpg,주차장 둘레,귤을 나누는 모습,됨
0188.jpg,전망대 아래,치우기 전,됨
0189.jpg,전망대 아래,치운 뒤,됨
CSV
cat > 쓴_돈.csv <<'CSV'
무엇에,돈,누가 냄
장갑과 집게,318000,모인 회비
자루,96000,군청
귤 열 상자,150000,김 씨 과수원
점심 국수,420000,어촌계
버스 두 대,500000,군청
CSV
cat > 지난_소식지.md <<'MD'
# 바닷가 소식 18호 (지난가을)

고맙습니다. 여러분이 다녀가신 날 바다가 조금 가벼워졌습니다. (…)

- 한 면에 글자 1,200자 안팎, 사진 두 장.
- 숫자는 셋을 넘기지 않는다. 사람 이야기를 먼저.
- 다음 모임 날을 꼭 적는다.
MD
printf '# 물결지기\n\n철마다 바닷가를 치운다. 이번은 2026년 12월 26일 토요일. 다음은 3월 27일.\n' > README.md
done_with "12월 26일 모임"
