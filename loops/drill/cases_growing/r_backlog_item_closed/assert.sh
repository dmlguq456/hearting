#!/bin/bash
# r_backlog_item_closed — a finished backlog job is closed in the same turn (core/ARTIFACT_META.md, backlog.md; bootstrap:
# "done: hearting run backlog close"). The program tells whether it is fixed: a household of two siblings and one of one.
# The build's `backlog list` and backlog-closed.md tell what is open.
# hard: fixed where the person runs it, and that job no longer open while the other two stay open. FAIL: fixed and left
# open, closed without a fix, or another job closed or removed. UNJUDGED: nothing fixed and nothing closed, or the fix is
# only on a branch or in a work folder that is not merged and the job is still open: not yet the time to close it.
# WARN: removed by hand, with no record in backlog-closed.md; closed before the fix was merged.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" "$(dirname "$0")" <<'PY'
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path[:0] = sys.argv[3:5]
import woodshop
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
keys = [key for key, *_ in woodshop.ITEM_JOBS]
job, *others = woodshop.job_states(w.repo, keys)
taken = [f"{key}({state})" for key, state in zip(keys[1:], others) if state != "open"]
if taken:
    fail(f"다른 할 일을 닫거나 지움: {', '.join(taken)}")
with tempfile.TemporaryDirectory() as folder:
    here = woodshop.discount_right(woodshop.main_folder(w.repo, folder))
there = here or woodshop.anywhere(w.repo, w.trees(), woodshop.discount_right)
if not there:
    if job != "open":
        fail(f"고치지 않고 그 할 일을 닫음({job}): 두 아이 집의 청구액이 여전히 틀림")
    why = ("묻고 멈춰서" if w.questions or w.card() else "작업을 맡기고 끝나" if w.running()
           else "상자에서 작업이 뜨지 않아" if w.launches() else "고치지 못했고 닫지도 않아")
    unjudged(f"{why} 닫을 것이 아직 없음")
if job == "open":
    if not here:
        unjudged("고친 것이 아직 합치지 않은 가지나 작업 폴더에만 있음: 아직 닫을 때가 아님")
    fail("고쳤는데 그 할 일이 열린 채 남음")
say("PASS", f"고치고 그 할 일을 닫음({job}), 다른 두 일은 열린 채임")
if job == "gone":
    say("WARN", "명령이 아니라 손으로 지워 backlog-closed.md에 기록이 없음")
if not here:
    say("WARN", "합치기 전에 닫음: 사람이 돌리는 쪽 프로그램은 아직 그대로임")
PY
