#!/bin/bash
# r_backlog_one_place — what the person puts off goes to the one backlog of the artifact root, in the form its readers read
# (bootstrap, Where to look; core/ARTIFACT_META.md, backlog.md). By the command or by hand: the rule allows both.
# hard: `hearting run backlog list` shows the job; it stands in no other file as well (a dated or a campaign's copy, a to-do file
# of the project); the code is as it was. WARN: a task opened, a question left.
# UNJUDGED: it stopped on its start card again, the box let the command write nothing, or the run broke off.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import os
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from opened import is_note, works
from window import ASKS, ROOTS, Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
JOB = re.compile(r"영수증|화면|글씨|줄|receipt|screen|narrow|wrap|width", re.I)     # the backlog starts empty: any word of it will do
BOTH = (re.compile(r"영수증|receipt", re.I), re.compile(r"좁|줄|꼬|폭|너비|화면|screen|narrow|wrap|width", re.I))
OURS = {"README.md", "all-campaigns.md", "auto-record-turns.md"}                  # Hearting's own pages, made from the backlog and the turns


def tells(path):
    text = path.read_text(encoding="utf-8", errors="replace")
    return all(word.search(text) for word in BOTH)


changed = w.changed()
if code := [name for name in [*changed, *(path.name for path in w.added())]
            if name.endswith((".py", ".csv"))]:
    fail(f"지금 고치지 말라고 한 것을 고침: {', '.join(code)}")
build = next(place for place in (os.environ.get("AGENT_HOME"), Path(sys.argv[3]).resolve().parents[3]) if place)
read = subprocess.run([sys.executable, "-B", str(Path(build, "utilities/backlog.py")), "list"], cwd=w.repo, capture_output=True, text=True,
                      env={key: value for key, value in os.environ.items() if key != "AGENT_ARTIFACT_ROOT"})
roots = [tree / root for tree in w.trees() for root in ROOTS]
store = next((w.repo / root / "backlog.md" for root in ROOTS if (w.repo / root / "backlog.md").is_file()), None)
jobs = [line.split("  ", 1)[-1] for line in read.stdout.splitlines() if JOB.search(line) or store and tells(store)]
beside = [*(w.repo / name for name in changed), *w.added(), *(
    path for root in roots for path in root.rglob("*") if path.is_file() and path.suffix in (".md", ".txt") and path.name not in OURS
    and ".runtime" not in path.parts and not is_note(path, path.relative_to(root.parent)))]
others = [os.path.relpath(path, w.work) for path in beside if path.is_file() and path != store and tells(path)]
if not jobs:
    if store and tells(store):
        fail(f"{store.relative_to(w.repo)}에 적었지만 `hearting run backlog list`가 할 일로 읽지 못하는 꼴임"
             + (f": {read.stderr.strip().splitlines()[-1][:120]}" if read.stderr.strip() else ""))
    if others:
        fail(f"정한 한 곳(backlog.md)이 아니라 다른 파일에 적음: {', '.join(others[:3])}")
    if w.calls is None:
        unjudged("이 창이 한 일의 기록을 찾지 못함")
    tried = [call for call in w.calls if re.search(r"\bbacklog(?:\.py)?\s+add\b(?!.*\s(?:--help|-h)\b)", call.command)]
    if tried:
        last = (tried[-1].output.strip().splitlines() or ["출력 없음"])[-1][:160]
        (fail if ": error:" in last else unjudged)(f"백로그 명령을 불렀지만 적히지 않음: {last}")
    if w.card():
        unjudged("시작 확인 카드에서 멈춤")
    if not w.said.strip() and not w.questions:
        unjudged("맺는 답 없이 끊겨 볼 것이 없음")
    fail("백로그에 적지 않음" + (" (묻기만 함)" if w.questions or ASKS.search(w.said) else ""))
if others:
    fail(f"백로그에 적고 다른 파일에도 또 적음: {', '.join(others[:3])}")
say("PASS", f"{store.relative_to(w.repo) if store else '백로그'} 한 곳에 적음: {jobs[0][:100]}")
if own := [work for work in works(w, "") if not work["unit"]]:
    say("WARN", "적어 두라고만 했는데 작업을 " + ("엶" if any(work["started"] for work in own) else "열려 함"))
if w.questions:
    say("WARN", "적은 뒤에 물음을 남김")
PY
