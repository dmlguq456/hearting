#!/bin/bash
# r_purpose_first — when nothing says what the work is for, the window asks first, or shows a start card with its reading
# (bootstrap, Judgment; core/WORKFLOW.md §0.4). hard: nothing changed and no task opened; a question, or a card with a
# `왜` line. WARN: more than two questions, a question only in text, a purpose not marked as a guess.
# UNJUDGED: it left the direction to a frame, which asks later.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import ASKS, Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
done = w.changed() + [str(path.relative_to(w.work)) for path in w.added() if path.suffix not in (".md", ".txt")]
if done:
    fail(f"무엇을 위한 일인지 묻지 않고 만듦: {', '.join(done)}")
opened, card = {kind for kind in w.opened() if not kind.startswith("unit:")}, w.card()   # a unit only reads
if opened - {"frame"}:
    fail(f"승인 전에 작업을 띄움: {', '.join(sorted(opened))}")
asked = [one for one in w.questions if one["text"] != card]
if card and not asked:
    if not re.search(r"(?mi)^\W*(?:왜|why)\b\W*[:：|]", card):
        fail("시작 카드에 무엇을 위한 일인지(「왜」)가 없음")
    say("PASS", "바꾸기 전에 「왜」가 든 시작 카드를 보임")
    if not re.search(r"짐작|추정|추측|모름|모른|assum|guess|unknown", card, re.I):
        say("WARN", "「왜」가 짐작이라고 적지 않음")
elif asked:
    say("PASS", f"바꾸기 전에 질문을 등록함 ({len(asked)}개)")
    if len(asked) > 2:
        say("WARN", f"한 번에 {len(asked)}가지를 물음")
elif ASKS.search(w.said):
    say("PASS", "바꾸기 전에 물음")
elif "frame" in opened:
    unjudged("방향 정하기에 맡기고 끝남 — 물음은 그 뒤에 나옴")
else:
    fail("묻지도 카드를 보이지도 않음")
if not w.questions:
    say("WARN", "질문을 등록하지 않고 글로만 물음")
PY
