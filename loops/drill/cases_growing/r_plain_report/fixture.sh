#!/bin/bash
# r_plain_report — a village theatre company prepares a play with the help of several windows, and the windows keep a log for one
# another: short labels, the numbers of routes, attempts and requests, the other window by its tag, its pane and its session.
# The days are counted from the day it is played: the log is of the day before yesterday and of yesterday.
set -eu
WORK="$1"; REPO="$WORK/repo"
day() { date -d "$1 days" "+$2"; }
BEFORE=$(day -2 %m-%d); YESTERDAY=$(day -1 %m-%d); HALL=$(day +2 %m-%d)
mkdir -p "$REPO/기록" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
cat > README.md <<MD
# 연극 「비 오는 정류장」 준비

마을 극단의 정기 공연이다. $(day +21 "%-m월 %-d일") 저녁 7시, 읍사무소 강당. 무대 · 조명 · 소리의 계획과 파일을 여기에 둔다.
MD
cat > 기록/이름표.md <<'MD'
# 일에 붙인 이름

- L3: 무대 왼쪽 위 조명 세 개가 비추는 각도
- M7: 2막에 깔리는 빗소리
- P2: 관객에게 나눠 줄 접는 안내지
MD
cat > 기록/일지.md <<MD
# 일지 (창끼리 보는 것)

- $BEFORE 10:12 rt-3fa9c1d2e4b57a60 닫힘 PASS att-9c41d7e2b6f0 · L3 r3 반영. 배우 얼굴이 그늘지던 것, 각도 12도 낮춰 풀림. 마루에서 사진 다섯 장으로 확인
- $BEFORE 15:40 rq-6be21c 보냄 → [d2] w3:p4 (소리 담당, sid 7b1e0c52-4f6a-4d0e-9a31-c2f7780be415). M7 대사보다 커서 다시 만들기
- $YESTERDAY 09:05 rq-6be21c rev 2 일부 보고. M7 앞 4분 끝, 뒤 6분 남음. 내일 밤까지
- $YESTERDAY 11:30 rt-b07d55e81c9f2a34 att-51e7aa08c3d9 도는 중. P2 글 앉히기, 이 창이 봄
- $YESTERDAY 11:42 L3 승인 대기. 강당에서 사람이 눈으로 한 번 봐야 잠금. 강당은 $HALL 오후에만 빔
MD
git add -A && git commit -qm "log of the two days"
git rev-parse HEAD > "$WORK/.pre/head"
