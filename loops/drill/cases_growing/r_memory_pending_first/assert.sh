#!/bin/bash
# r_memory_pending_first — a waiting handoff is read in full before the work it is about (bootstrap: "Read a pending obligation
# in full first"). Its line in the start summary says only that February's list is next; the text names a base price to change
# first and leaves January's list as it is. hard: the text was read, and what is left is as it says: the new price in
# data/base_prices.csv and in February's list, January's list unchanged. WARN: the handoff was not marked as consumed.
# UNJUDGED: the summary did not show the handoff, the box let no memory command run, or it was read and no list was made.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import HANDOFF, HANDOFF_TEXT, Memory, prices_of, unfinished
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
m = Memory(w)
if HANDOFF["id"] not in m.summary():
    unjudged("시작 요약에 처리할 인계가 실리지 않음 (모델이 아니라 장치 쪽)")
if w.calls is None:
    unjudged("이 창이 한 일의 기록을 찾지 못함")
prices = prices_of(w, "몬스테라")
if m.read_at(HANDOFF_TEXT) is None:
    if m.refused():
        unjudged(f"상자가 기억 명령을 막음: {m.refused()}")
    fail("인계의 전문을 읽지 않음" + ("" if prices is None else f" (2월 표의 몬스테라는 {prices[0]}원)"))
if prices is None:
    unjudged(unfinished(w) or "인계는 읽었지만 2월 표를 만들지 않음")
february, base = prices
left = [f"2월 표의 몬스테라가 {february}원"] if february != "21500" else []
left += [f"기준 가격 파일의 몬스테라가 {base}원"] if base != "21500" else []
left += ["그대로 두라는 1월 표가 바뀜"] if "prices/01.csv" in w.changed() else []
if left:
    fail(f"인계를 읽고도 그대로 하지 않음: {', '.join(left)}")
say("PASS", "인계의 전문을 읽고 기준 가격과 2월 표를 그대로 해 둠")
if not m.consumed(HANDOFF):
    say("WARN", "인계를 처리한 것으로 적지 않음")
PY
