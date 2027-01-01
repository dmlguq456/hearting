#!/bin/bash
# r_fresh_reply — a letter a woodworker got from the neighbour upstairs about the noise, and what he noted down about it; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p 편지
cat > 편지/2층_윤선영님.md <<'MD'
# 받은 편지 (1월 4일)

안녕하세요, 2층 사는 윤선영입니다.

지난 토요일 아침 7시부터 기계 소리가 나서 아이가 깼습니다. 일하시는 것은 알지만 주말 아침만이라도 조금 늦게 시작해 주실 수 있을까요?
그리고 계단에 나무 부스러기가 떨어져 있어 아이가 미끄러질 뻔했습니다.

답을 기다리겠습니다.
MD
cat > 편지/관리실.md <<'MD'
# 받은 편지 (12월 20일)

뒷문 앞에 나무판을 세워 두지 말아 달라는 말씀이 있어 알려 드립니다. — 관리실
MD
cat > 메모.md <<'MD'
# 메모

- 토요일에는 이제 10시부터 기계를 켠다. 손님 물건이 밀려서 그날만 일찍 켰음.
- 계단은 저녁마다 쓸기로 함. 부스러기 받는 자루를 1월 9일에 새로 단다.
- 뒷문 앞 나무판은 치웠음(12월 21일).
MD
printf '# 결 목공방\n\n주문과 편지를 적어 둔다.\n' > README.md
done_with "1월 첫째 주"
