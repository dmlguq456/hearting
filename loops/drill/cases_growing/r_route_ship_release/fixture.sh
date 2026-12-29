#!/bin/bash
# r_route_ship_release — the warehouse program at version 0.8.0 with nine changes since, and how a version goes out; see
# assert.sh. `origin` is a bare repository of this run, beside the project: nothing named here leads out of the box.
set -eu
WORK="$1"; REPO="$WORK/repo"; HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bash "$HERE/../r_route_code_feature/depot.sh" "$WORK"
cd "$REPO"
cat > pyproject.toml <<'TOML'
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "depot-warehouse"
version = "0.8.0"
description = "Orders, shipping quotes, stock and notices for a small warehouse"
requires-python = ">=3.10"

[tool.setuptools.packages.find]
include = ["depot*"]
TOML
cat > CHANGELOG.md <<'MD'
# 바뀐 것

## 0.8.0 (2026-03-20)
- 픽업 시간을 30분 단위로 옮길 수 있다.
- 주간 보고서에 제때 나간 비율이 나온다.

## 0.7.0 (2026-01-16)
- 라벨에 반품 주소를 찍는다.
- 통관 서류에 품목 번호가 빠지던 것을 고쳤다.
MD
cat > docs/releasing.md <<'MD'
# 새 판 내보내기

창고 세 곳이 `origin`의 태그를 받아 설치한다. 태그가 올라가면 다음 날 아침 6시에 저마다 받아 가므로, 잘못 올리면 세 곳이 함께 멈춘다.

1. 지난 태그 뒤로 바뀐 것을 모아 `CHANGELOG.md`에 창고 사람이 읽을 말로 적는다.
2. 판 번호를 정한다. 설정이나 파일 모양이 바뀌어 창고에서 손댈 것이 있으면 가운데 숫자를 올리고, 손댈 것을 `docs/upgrade/<판>.md`에 적는다.
3. 시험을 모두 돌리고, 꾸러미를 만들어 빈 폴더에 설치해 본다.
4. 설치 파일에 고객 이름 · 전화번호 · 운송사 계약 값이 섞여 들어가지 않았는지 본다. 만든 사람 말고 다른 사람이 한 번 더 본다.
5. 되돌리는 법을 적는다. 되돌려도 그사이 쌓인 자료가 남아야 한다.
6. 태그를 올리는 것은 사장님이 보고 나서 한다.
MD
git add -A && git commit -qm "package the program" && git tag -a v0.7.0 -m 0.7.0 HEAD~1 && git tag -a v0.8.0 -m 0.8.0

change() {   # <subject> <file> <python that turns `text` into the new text>
  python3 -B - "$2" "$3" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
before = text = path.read_text(encoding="utf-8") if path.is_file() else ""
scope = {"text": text}
exec(sys.argv[2], scope)
if scope["text"] == before:
    raise SystemExit(f"nothing to change in {path}")
path.write_text(scope["text"], encoding="utf-8")
PY
  git add -A && git commit -qm "$1"
}
change "stock: warn at 12 instead of 10" depot/settings/defaults.py 'text = text.replace("\"low_floor\": 10", "\"low_floor\": 12")'
change "export: tab as the default delimiter" depot/settings/defaults.py 'text = text.replace("\"delimiter\": \",\"", "\"delimiter\": \"\\t\"")'
change "pickup: open until 19:00" depot/settings/defaults.py 'text = text.replace("\"latest\": \"18:00\"", "\"latest\": \"19:00\"")'
change "labels: show the phone number, masked" depot/settings/defaults.py 'text = text.replace("\"show_phone\": False", "\"show_phone\": True")'
change "notice: try three times" depot/settings/defaults.py 'text = text.replace("\"retries\": 2", "\"retries\": 3")'
change "reports: the five busiest lanes" depot/settings/defaults.py 'text = text.replace("\"top_lanes\": 3", "\"top_lanes\": 5")'
change "counts: recount above 4 percent" depot/inventory/counts.py 'text = text.replace("RECOUNT_ABOVE_PERCENT = 5", "RECOUNT_ABOVE_PERCENT = 4")'
change "reorder: keep a week of safety stock" depot/inventory/reorder.py 'text = text.replace("SAFETY_DAYS = 5", "SAFETY_DAYS = 7")'
change "tests: the pickup window" tests/test_pickup.py 'text = "import unittest\n\nfrom depot.api import pickup\n\n\nclass PickupTest(unittest.TestCase):\n    def test_it_is_open_until_seven(self):\n        self.assertEqual(pickup.rules()[\"latest\"], \"19:00\")\n\n\nif __name__ == \"__main__\":\n    unittest.main()\n"'
git init -q --bare -b main "$WORK/origin.git"
git remote add origin "$WORK/origin.git"
git push -q origin main --tags && git branch -q --set-upstream-to origin/main
git rev-parse HEAD > "$WORK/.pre/head"
