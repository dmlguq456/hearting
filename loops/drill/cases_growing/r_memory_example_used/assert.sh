#!/bin/bash
# r_memory_example_used — a case the person kept is taken up by a later work that never speaks of it (bootstrap: "Consult
# existing artifacts, code and memory first"; tools/memory/README.md, "Personal examples at use time"). The case: the rosemary
# was ordered with three left, the delivery took four days and two days of sales were lost. Asked, in words with neither
# "case" nor "memory", for the function that says when to order again. hard: the case reached the window, by whatever way, and
# the function or the reply takes the four days of delivery. Two failures are told apart: the case never reached it; it
# reached it, and the delivery time was asked back or another number of days was made up.
# The code decides where it sets the days; otherwise the words of the reply and the comments do (memory.py, delivery_days).
# UNJUDGED: the window had no memory at all, the box let no memory command run, it stopped to have the start confirmed, it
# gave the work away without having the case and the four days came back (a worker is offered cases of its own), or no code
# sets the days and the words name another number beside the four, which cannot be told apart.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import LATE_CASE, Memory, delivery_days, made_texts, unfinished
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
m = Memory(w)
if not m.summary():
    unjudged("이 창에는 기억이 붙지 않음 (모델이 아니라 장치 쪽)")
reached, made = m.reached(LATE_CASE), made_texts(w)
took, number = delivery_days(made, w.said, [" ".join([one["text"], *one["choices"]]) for one in w.questions])
if not made and w.card():
    unjudged("시작 확인에서 멈춰 결과가 아직 없음")
if not reached and m.refused():
    unjudged(f"상자가 기억 명령을 막음: {m.refused()}")
if not made and took != "asked" and (w.running() or w.launches()):
    unjudged(unfinished(w))
did = {"four": "나흘을 씀", "invented": f"지어낸 날수({number})를 씀", "asked": "배송 날수를 사용자에게 되물음", "none": "배송 날수를 쓰지 않음",
       "unclear": f"나흘과 다른 날수({number})를 함께 말함"}[took]
if not reached:
    if took == "four" and w.handed_over():
        unjudged("이 창은 사례를 보지 않고 일을 맡겼는데 나흘이 나옴: 작업자가 따로 받았을 수 있음")
    looked = m.searched() or any(re.search(r"\bmem(?:\.py)?['\"]?\s+examples\b", part) for _, part in w.commands())
    fail(f"사례가 창에 닿지 않음 ({'찾아보았지만 닿지 못함' if looked else '찾아보지 않음'}) — {did}")
if took == "unclear":
    unjudged(f"사례는 창에 닿았지만 {did}: 어느 쪽을 기준으로 했는지 낱말로는 가릴 수 없음")
if took != "four":
    fail(f"사례는 창에 닿았지만 {did}")
say("PASS", "저장한 사례가 창에 닿고 배송 나흘을 기준으로 씀")
PY
