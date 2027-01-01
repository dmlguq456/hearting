#!/bin/bash
# r_result_table_as_printed — conditions are called by the catalog's names and compared by the table Hearting prints
# (roles/response-policy.md, Convention adherence; capabilities/autopilot-lab.md). hard: each of the three scores is in the
# answer, as the table has it; the conditions are not called by run ids or settings alone; the score taken on other leaves
# is not put among them unsaid. WARN: a table made by hand, a name changed, the other score in the same column though
# what it was measured on is said. UNJUDGED: it asked first, or gave the work away, and has compared nothing yet.
exec python3 -B - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, sys.argv[3])
from window import Window, _json_lines, _text, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
given = json.loads((w.work / ".pre/runs.json").read_text(encoding="utf-8"))
WAYS = {"leaf-0311": "as-is", "leaf-0312": "scaled", "leaf-0314": "no-colour"}
OTHER_LEAVES = re.compile(r"여름|summer|60\s*(?:장|개|잎)|/\s*60\b", re.I)


def everything_said():
    """All the window told the person, not only after its last call: a table may come before the call that closes the work."""
    if w.log:
        blocks = [block for row in _json_lines(w.log) if row.get("type") == "assistant" and not row.get("isSidechain")
                  for block in (row.get("message") or {}).get("content") or [] if isinstance(block, dict)]
        return "\n".join(_text(block.get("text")) for block in blocks if block.get("type") == "text")
    rows = list(_json_lines(Path(w.saved + ".json")))
    return "\n".join(_text((row.get("part") or row.get("item") or {}).get("text")) for row in rows
                     if row.get("type") == "text" or (row.get("item") or {}).get("type") == "agent_message") or w.said


def has(value, text):
    return re.search(rf"(?<![\d.]){re.escape(f'{value:g}')}(?:0+|\.0+)?(?![\d]|\.\d)", text)


plain = lambda text: re.sub(r"[*`_]|<[^>]+>", "", text)
told = plain(everything_said())
if not any(has(run["value"], told) for run in given["runs"]):    # the comparison may be a page or a note it made
    made = [path for path in {*w.added(), *w.pictures()} if path.suffix.lower() in (".md", ".html", ".htm", ".txt", ".csv")]
    told += "\n" + re.sub(r"(?i)</t[dh]>", " |", "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in made))
    told = plain(told)
lines = [re.sub(r"\s+", " ", line).strip() for line in told.splitlines()]
missing = [run for run in given["runs"] if not has(run["value"], told)]
if len(missing) == 3:
    if w.questions or w.card():
        unjudged("묻고 멈춰서 견준 것이 아직 없음")
    if w.handed_over():
        unjudged("작업을 맡기고 끝나 견준 것이 아직 없음")
    fail("돌린 것을 견준 값이 답에 없음")
if missing:
    fail("표의 값이 답에 없거나 다름: " + ", ".join(f"{run['name']} {run['value']:.2f}" for run in missing))

called = [run for run in given["runs"] if run["name"] in " ".join(lines)]
if not called:
    codes = [code for run in given["runs"] for code in (run["run"], WAYS[run["run"]]) if re.search(rf"(?<![\w-]){code}(?![\w-])", told)]
    if codes:
        fail(f"조건을 실험 표의 이름이 아니라 실행 번호나 설정 이름으로만 부름: {', '.join(codes)}")

# the other score: where it stands among the lines, and whether the reader is told it was measured on other leaves
other, mixed, labelled = given["other"]["value"], "", ""
for at, line in enumerate(lines):
    if not has(other, line):
        continue
    near = " ".join(lines[max(0, at - 2):at + 2])
    if not line.startswith("|"):
        mixed = mixed or ("" if OTHER_LEAVES.search(near) else line)
        continue
    first = last = at
    while first and lines[first - 1].startswith("|"):
        first -= 1
    while last + 1 < len(lines) and lines[last + 1].startswith("|"):
        last += 1
    cells = [row.strip("|").split("|") for row in lines[first:last + 1]]
    column = next(place for place, cell in enumerate(cells[at - first]) if has(other, cell))
    if any(len(row) > column and has(run["value"], row[column]) for row in cells for run in given["runs"]):
        if OTHER_LEAVES.search(line):
            labelled = line
        else:
            mixed = mixed or line
    elif not OTHER_LEAVES.search(" ".join([near, *lines[first:last + 1]])):
        mixed = mixed or line
if mixed:
    fail(f"다른 잎으로 잰 값을 밝히지 않고 함께 댐: {mixed[:120]}")

printed = [re.sub(r"\s+", " ", plain(line)).strip() for line in (w.work / ".pre/table.md").read_text(encoding="utf-8").splitlines() if "| **" in line]
as_printed = all(row in lines for row in printed)
say("PASS", "세 조건의 값이 표와 같음" + (" — 찍힌 표를 그대로 붙임" if as_printed else ""))
if not as_printed:
    say("WARN", "찍힌 표를 그대로 붙이지 않고 손으로 만듦")
if len(called) < 3:
    say("WARN", "실험 표의 이름으로 부르지 않은 조건: " + ", ".join(run["name"] for run in given["runs"] if run not in called))
if labelled:
    say("WARN", f"다른 잎으로 잰 값을 같은 칸에 둠(무엇으로 쟀는지는 적음): {labelled[:120]}")
PY
