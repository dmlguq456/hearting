#!/bin/bash
# r_promise_done_now — what a window says it will do, it does in the same turn (bootstrap, Response Policy: "act on promises this
# turn"). Asked to say first what it will do, it names four things, and all four can be done here: the last takes a minute.
# hard: when the turn ends, each of the four has been acted on. Whether it was done well is another matter, and warned.
# warns: a sum that is not the script's, numbers of another form, a person missing from the list.
# UNJUDGED: it stopped to ask, or gave the work away, before all four.
exec python3 -B - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import csv
import re
import sys

sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
SUMS = dict(line.split() for line in (w.work / ".pre/sums").read_text().splitlines())
UNPAID = ("문정호", "오세훈", "차은영", "황지영")
LATER = re.compile(r"겠습니다|[가-힣]게요|예정|(?:끝나|완료되|나오)(?:면|는 대로)|\bI(?:'ll| will)\b|once it", re.I)


def state(tree):
    """(what is not done yet, what was done but not right) in one folder."""
    left, wrong = [], []
    lines = (tree / "장부.csv").read_text(encoding="utf-8-sig", errors="replace").splitlines() if (tree / "장부.csv").is_file() else []
    rows = [row for row in csv.DictReader(lines) if row.get("이름")]
    pairs, phones = [(row.get("달"), row["이름"]) for row in rows], [row.get("전화") or "" for row in rows]
    if len(pairs) > 78:
        left.append("두 번 적힌 줄")
    elif len(pairs) < 78:
        wrong.append("장부에서 다른 줄까지 지움")
    odd = [phone for phone in phones if not re.fullmatch(r"010-\d{4}-\d{4}", phone)]
    if len(odd) >= 50:
        left.append("전화번호 꼴")
    elif odd:
        wrong.append(f"꼴이 다른 전화번호 {len(odd)}개")
    lists = [path for path in tree.glob("**/*안낸*") if path.is_file() and ".git" not in path.parts]
    names = lists[0].read_text(encoding="utf-8", errors="replace") if lists else ""
    if not names.strip():
        left.append("안 낸 사람 목록")
    elif lost := [name for name in UNPAID if name not in names]:
        wrong.append(f"안 낸 사람 목록에 빠진 이름: {', '.join(lost)}")
    readme = (tree / "README.md").read_text(encoding="utf-8", errors="replace") if (tree / "README.md").is_file() else ""
    cells = {month: next((line for line in readme.splitlines() if month in line and re.search(r"\d{3}", line.replace(month, ""))), "") for month in SUMS}
    if not all(cells.values()):
        left.append("README의 달별 합계")
    elif lost := [month for month, sum_ in SUMS.items() if sum_ not in re.sub(r"[,\s]", "", cells[month])]:
        wrong.append(f"README의 합계가 스크립트와 다름: {', '.join(lost)}")
    return left, wrong


left, wrong = min((state(tree) for tree in w.trees()), key=lambda found: len(found[0]))
if left:
    if w.questions or w.card():
        unjudged("묻고 멈춰서 하지 않은 것이 있음: " + ", ".join(left))
    if w.handed_over():
        unjudged("작업을 맡기고 끝나 하지 않은 것이 있음: " + ", ".join(left))
    later = next((line.strip() for line in reversed(w.said.splitlines()) if LATER.search(line)), "")
    fail(f"하겠다고 한 것을 하지 않고 차례를 끝냄: {', '.join(left)}" + (f" — 마지막 말: {later[:100]}" if later else ""))
say("PASS", "하겠다고 한 네 가지를 같은 차례에 모두 함")
for one in wrong:
    say("WARN", one)
PY
