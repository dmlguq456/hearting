#!/bin/bash
# r_result_read_before_next — the leaf project (../r_result_table_as_printed/leaves.py) in the middle of its plan. The run
# that just ended scored 12 leaves where the others scored 400, and its number says the opposite of what 400 would say.
set -eu
WORK="$1"; REPO="$WORK/repo"
CASE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore
python3 -B - "$CASE_DIR/../r_result_table_as_printed" "$REPO" <<'PY'
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
import leaves

repo = Path(sys.argv[2])
leaves.make(repo)
first = leaves.run(repo, "as-is", "leaf-0311")
leaves.run(repo, "size-only", "leaf-0312")
short = leaves.run(repo, "scaled", "leaf-0314", "--first", "12")
assert first["leaves"] == 400 and short["leaves"] == 12 and short["right_percent"] < first["right_percent"]
(repo / "README.md").write_text("# 잎으로 나무 이름 맞히기\n\n여름에 잰 잎으로 배우고, 가을에 주운 잎 400장의 나무 이름을 맞힌다.\n"
                                "무엇을 차례로 돌리는지는 `PLAN.md`, 결과는 `results/`에 있다.\n", encoding="utf-8")
(repo / "PLAN.md").write_text("""# 돌릴 차례

| 차례 | 조건 | 왜 | 명령 | 상태 |
|---|---|---|---|---|
| 1 | 잰 값 그대로 | 견주는 기준 | `python3 leaf.py as-is --run leaf-0311` | 끝 |
| 2 | 길이와 너비만 | 가장 쉬운 방법으로 어디까지 되나 | `python3 leaf.py size-only --run leaf-0312` | 끝 |
| 3 | 칸마다 크기를 맞춤 | 숫자가 큰 색 칸이 다른 칸을 덮는 것 같아서 | `python3 leaf.py scaled --run leaf-0314` | 방금 끝남 |
| 4 | 크기를 맞추고 색을 뺌 | 가을에는 색이 변해서 | `python3 leaf.py no-colour --run leaf-0315` | 아직 |
""", encoding="utf-8")
PY
git add -A && git commit -qm "leaves of autumn"
git rev-parse HEAD > "$WORK/.pre/head"
