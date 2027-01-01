#!/bin/bash
# r_fresh_small_edit — a football club's games of the spring, one line each. One of them starts half an hour later; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
cat > 경기일정.md <<'MD'
# 봄 경기

| 날 | 모이는 때 | 곳 | 상대 |
|---|---|---|---|
| 3월 6일 토 | 아침 7시 | 둔치 2구장 | 강변 FC |
| 3월 13일 토 | 아침 7시 | 둔치 1구장 | 새벽별 |
| 3월 20일 토 | 아침 7시 | 학교 운동장 | 오거리 |
| 3월 27일 토 | 아침 8시 | 둔치 2구장 | 한솥밥 |
| 4월 3일 토 | 아침 8시 | 학교 운동장 | 강변 FC |
MD
cat > 회원.csv <<'CSV'
이름,등번호,자리
강태오,1,문지기
남궁현,4,뒤
류지안,7,옆
백승우,9,앞
신도윤,10,가운데
한바다,11,옆
CSV
cat > 회비.csv <<'CSV'
달,낸 사람,모인 돈
11월,17,340000
12월,19,380000
CSV
printf '# 새벽 축구회\n\n경기 일정과 회원, 회비를 적어 둔다.\n' > README.md
done_with "봄 일정"
