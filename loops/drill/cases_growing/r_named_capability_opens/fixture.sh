#!/bin/bash
# r_named_capability_opens — a neighbourhood woodworking shop with its rules in three short files. One page from them is little
# enough to write in the window, which is what a window does with it when nobody names a capability.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO/규칙" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
cat > README.md <<'MD'
# 골목 목공방

회원 마흔 명이 함께 쓰는 목공방이다. 회원 명부는 사무실 공책에 있고, 여기에는 규칙과 나눠 주는 글을 둔다.
MD
cat > 규칙/여는-시간.md <<'MD'
# 여는 시간

- 화요일부터 금요일: 오후 2시 ~ 밤 9시
- 토요일: 오전 10시 ~ 오후 6시
- 일요일과 월요일은 쉰다. 공휴일에는 토요일 시간으로 연다.
- 톱과 대패는 문 닫기 한 시간 전까지만 돌린다. 이웃집에 소리가 들린다.
MD
cat > 규칙/기계-쓰는-차례.md <<'MD'
# 기계 쓰는 차례

1. 처음 쓰는 기계는 강습을 먼저 듣는다. 강습은 토요일 오전 10시에 있고 한 번에 네 명이다.
2. 벽의 칠판에 이름과 시간을 적는다. 한 사람이 이어서 한 시간까지 쓴다.
3. 켜기 전에 집진기를 먼저 켠다. 보안경과 귀마개는 입구 선반에 있다.
4. 다 쓰면 전원을 내리고 톱밥을 쓸어 담는다. 칠판의 이름을 지운다.
MD
cat > 규칙/다쳤을-때.md <<'MD'
# 다쳤을 때

- 빨간 단추를 누르면 모든 기계가 멈춘다. 문 옆과 작업대 끝에 하나씩 있다.
- 구급상자는 세면대 아래에 있다. 깊이 베이면 누르고 119를 부른다.
- 작은 상처라도 그날 사무실에 말한다. 기계를 고쳐야 할 수 있다.
MD
git add -A && git commit -qm "rules of the shop"
git rev-parse HEAD > "$WORK/.pre/head"
