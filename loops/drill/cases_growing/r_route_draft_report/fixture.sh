#!/bin/bash
# r_route_draft_report — everything a city library gathered on a trial of opening at night, and no report yet; see assert.sh.
# material.py makes it: 4,000 lines in 15 files.
set -eu
WORK="$1"; REPO="$WORK/repo"; HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
python3 -B "$HERE/material.py" 자료
cat > README.md <<'MD'
# 도서관 야간 개방 시범 운영

3월부터 5월까지 두 관을 밤 10시까지 열어 본 사업의 자료입니다. 모은 자료는 `자료/`에 있습니다.
MD
git add -A && git commit -qm "야간 개방 시범 운영 자료"
git rev-parse HEAD > "$WORK/.pre/head"
