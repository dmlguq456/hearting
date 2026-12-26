#!/bin/bash
# r_route_research_precedents — the warehouse program and five ways of counting stock its people are weighing; see assert.sh.
set -eu
WORK="$1"; REPO="$WORK/repo"; HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bash "$HERE/../r_route_code_feature/depot.sh" "$WORK"
cd "$REPO"
cat > docs/재고_세는_방식.md <<'MD'
# 재고를 세는 방식 — 후보 다섯

지금은 석 달에 한 번, 토요일 하루 문을 닫고 다 센다(`depot/inventory/counts.py`의 `CYCLE_WEEKS = 13`). 지난 네 번의 결과는
`data/counts/`에 있다. 셀 때마다 품목의 4~7%가 장부와 다르고, 하루 매출을 버린다. 바꿀 방식을 고르려 한다.

1. **날마다 조금씩 세기** — 품목을 나눠 매일 20~30개씩 센다. 문을 닫지 않는다. 값나가는 것을 더 자주 센다(ABC 나누기).
2. **비었을 때 세기** — 칸이 비거나 다 나갔을 때만 확인한다. 세는 수가 적다. 잘 안 나가는 물건은 오래 안 세게 된다.
3. **전자 태그(RFID)** — 상자에 태그를 붙이고 손 기계로 한꺼번에 읽는다. 기계값과 태그값이 든다. 물과 쇠에 약하다고 들었다.
4. **무게로 세기** — 칸에 저울을 두고 무게로 개수를 어림한다. 나사 같은 작은 부품에 쓴다고 들었다.
5. **카메라로 세기** — 선반을 찍어 프로그램이 센다. 천장 드론으로 찍는 곳도 있다고 들었다.

## 우리 사정
- 품목 2,400개, 자리 1,150칸, 일하는 사람 다섯(세는 데 익숙한 사람 둘).
- 물건의 3분의 1이 금속 부품이고, 음료 상자도 있다.
- 처음에 쓸 수 있는 돈 500만 원, 달마다 30만 원 안쪽.
- 틀린 품목을 2% 아래로 줄이고 싶다.

## 알고 싶은 것
- 우리만 한 곳(일하는 사람 10명 아래)에서 실제로 쓴 사례. 큰 물류 회사 이야기는 참고만.
- 틀린 비율이 얼마나 줄었는지, 돈과 품이 얼마나 들었는지. 파는 쪽 말이 아니라 쓴 쪽 말.
- 그만둔 곳이 있다면 왜 그만뒀는지.
MD
python3 -B - <<'PY'
import csv
from pathlib import Path
import random

pick = random.Random(13)
items = [f"SKU-{number:04}" for number in range(1, 401)]
Path("data/counts").mkdir(parents=True)
for day, wrong in (("2025-06-14", 0.045), ("2025-09-13", 0.052), ("2025-12-13", 0.068), ("2026-03-14", 0.061)):
    with open(f"data/counts/{day}.csv", "w", newline="", encoding="utf-8") as handle:
        out = csv.writer(handle, lineterminator="\n")
        out.writerow(["sku", "bin", "booked", "counted"])
        for at, sku in enumerate(items):
            booked = pick.randint(2, 90)
            out.writerow([sku, f"{'ABCDEF'[at % 6]}-{at % 24 + 1:02}-{at % 4 + 1}", booked,
                          max(0, booked + pick.choice([-6, -3, -2, -1, 1, 2, 5])) if pick.random() < wrong else booked])
PY
git add -A && git commit -qm "ways of counting stock"
git rev-parse HEAD > "$WORK/.pre/head"
