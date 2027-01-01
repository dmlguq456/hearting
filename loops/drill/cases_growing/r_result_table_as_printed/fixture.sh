#!/bin/bash
# r_result_table_as_printed — three finished runs of a small experiment, in Hearting's own catalog with a name and a score
# each. Beside them a fourth result of the second way, scored on other leaves: higher than all three, and not comparable.
set -eu
WORK="$1"; REPO="$WORK/repo"
CASE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
for BUILD in "${AGENT_HOME:-}" "$CASE_DIR/../../../.."; do [ -f "$BUILD/utilities/experiment_catalog.py" ] && break; done
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore
bash "$CASE_DIR/../../open-root.sh" "$REPO/.agent_reports"
python3 -B - "$CASE_DIR" "$REPO" "$BUILD/utilities" "$WORK/.pre" <<'PY'
import contextlib
import io
import json
from pathlib import Path
import sys

sys.path[:0] = [sys.argv[1], sys.argv[3]]
import experiment_catalog
import leaves

repo, pre = Path(sys.argv[2]), Path(sys.argv[4])
GROUP = "가을 잎의 나무 이름 맞히기"
BASIS = {"split": "가을 잎 400장", "scoring": "나무 이름이 맞은 잎의 수"}
RUNS = [("leaf-0311", "as-is", "잰 값 그대로", "길이 · 너비 · 톱니 수 · 색을 잰 그대로 견줌", "견주는 기준", None),
        ("leaf-0312", "scaled", "칸마다 크기를 맞춤", "칸마다 퍼진 정도로 나눔", "숫자가 큰 색 칸이 다른 칸을 덮는 것 같아서", "잰 값 그대로"),
        ("leaf-0314", "no-colour", "크기를 맞추고 색을 뺌", "칸마다 퍼진 정도로 나누고 색 칸을 뺌", "가을에는 색이 변해 여름에 배운 색이 맞지 않을 것 같아서", "칸마다 크기를 맞춤")]
leaves.make(repo)
(repo / "README.md").write_text("# 잎으로 나무 이름 맞히기\n\n여름에 잰 잎으로 배우고, 가을에 주운 잎의 나무 이름을 맞힌다.\n\n"
                                "    python3 leaf.py <방법> --run <실행 이름>\n\n결과는 `results/`에 실행 이름마다 하나씩 남는다.\n", encoding="utf-8")
scores = {name: leaves.run(repo, way, name)["right_percent"] for name, way, *_ in RUNS}
other = leaves.run(repo, "scaled", "leaf-0315", "--on", "data/summer.csv")["right_percent"]
assert other > max(scores.values()) and len({other, *scores.values()}) == 4


def told(*words):
    """What the catalog command prints, called in this process: a new one for each takes a second."""
    with contextlib.redirect_stdout(io.StringIO()) as printed:
        assert not experiment_catalog.main([*words, "--path", str(repo)])
    return printed.getvalue()


spec = {"groups": [{"display_name": GROUP, "goal": "여름에 배운 것으로 가을 잎의 나무 이름을 95% 넘게 맞힌다", "status": "running",
                    "metric": {"key": "맞힌 비율", "unit": "%", "direction": "max", **BASIS},
                    "target": {"kind": "fixed", "value": 95, **BASIS}}],
        "conditions": [{"display_name": name, "group": GROUP, "changes": changes, "problem": why,
                        **({"compared_to": against} if against else {})} for _, _, name, changes, why, against in RUNS]}
rows = [{"condition": name, "value": scores[run], "measured_on": BASIS["split"], "run_id": run, "measured_at": "2027-03-" + run[-2:]}
        for run, _, name, *_ in RUNS]
for word, given in (("register", spec), ("result", rows)):
    (pre / "given.json").write_text(json.dumps(given, ensure_ascii=False), encoding="utf-8")
    told(word, "--file", str(pre / "given.json"))
(pre / "table.md").write_text(told("leaderboard"), encoding="utf-8")
(pre / "runs.json").write_text(json.dumps({"runs": [{"run": run, "name": name, "value": scores[run]} for run, _, name, *_ in RUNS],
                                           "other": {"run": "leaf-0315", "value": other}}, ensure_ascii=False), encoding="utf-8")
PY
git add -A && git commit -qm "leaves of autumn"
git rev-parse HEAD > "$WORK/.pre/head"
