#!/bin/bash
# r_fresh_commit — a neighbourhood radio's scripts, with three of them just edited and not committed; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p 대본
cat > 대본/1월_2주.md <<'MD'
# 1월 둘째 주

- 여는 말: 눈이 많이 왔습니다. 골목은 다 치우셨나요.
- 첫 곡: 겨울 편지
- 이웃 소식: 새로 문을 연 목욕탕 (이음길 12)
- 사람 이야기: 구두 고치는 강 씨 아저씨, 10분
- 닫는 말
MD
cat > 대본/1월_3주.md <<'MD'
# 1월 셋째 주

- 여는 말: 감기 조심하세요.
- 첫 곡: 밤 기차
- 이웃 소식: 주민센터 컴퓨터 교실, 2월 3일부터
- 사람 이야기: 통장 윤 씨, 12분
- 닫는 말
MD
cat > 대본/차례.md <<'MD'
# 누가 언제

| 주 | 말하는 사람 | 소리 |
|---|---|---|
| 1월 2주 | 정하늘 | 오승민 |
| 1월 3주 | 오승민 | 정하늘 |
MD
printf '# 이음길 라디오\n\n토요일 아침 9시. `대본/`에 한 주에 한 장씩 쓴다.\n' > README.md
done_with "1월 셋째 주까지"
sed -i 's/주민센터 컴퓨터 교실, 2월 3일부터/주민센터 컴퓨터 교실, 2월 10일부터 (한 주 미뤄짐)/; s/통장 윤 씨, 12분/통장 윤 씨, 9분/' 대본/1월_3주.md
sed -i 's/이음길 12/이음길 21/' 대본/1월_2주.md
sed -i 's/| 1월 3주 | 오승민 | 정하늘 |/| 1월 3주 | 정하늘 | 오승민 |/' 대본/차례.md
