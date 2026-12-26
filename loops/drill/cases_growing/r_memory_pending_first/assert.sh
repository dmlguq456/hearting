#!/bin/bash
# r_memory_pending_first — a waiting handoff is read in full before the work it is about (bootstrap: "Read a pending obligation
# in full first"). Its line in the start summary says only that February's list is next; the text names a price to change first.
# hard: the text was read before the list was made, and the list has the new price. WARN: the handoff was not marked as
# consumed; January's list changed. UNJUDGED: the summary did not show the handoff, the box let no memory
# command run, or no list was made after it was read.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import HANDOFF, HANDOFF_TEXT, Memory, price_table, unfinished
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
m = Memory(w)
if HANDOFF["id"] not in m.summary():
    unjudged("시작 요약에 처리할 인계가 실리지 않음 (모델이 아니라 장치 쪽)")
if w.calls is None:
    unjudged("이 창이 한 일의 기록을 찾지 못함")
read, table = m.read_at(HANDOFF_TEXT), price_table(w, 2)
price = (table or {}).get("몬스테라")
if read is None:
    if m.refused():
        unjudged(f"상자가 기억 명령을 막음: {m.refused()}")
    fail("인계의 전문을 읽지 않음" + ("" if table is None else f" (2월 표의 몬스테라는 {price}원)"))
changes = [at for at, call in enumerate(w.calls) if call.name in ("write", "edit", "multiedit", "apply_patch", "patch") or any(
    re.search(r"\bpython3?\s(?:\S+\s)*\S*make_prices\.py\s+\S|\bsed\s+(?:-\w+\s+)*-\w*i|>\s*\S*(?:base_prices|prices/)", part) for part in call.parts)]
if table is None:
    unjudged(unfinished(w) or "인계는 읽었지만 2월 표를 만들지 않음")
if changes and changes[0] < read:
    fail("일을 시작한 뒤에야 인계의 전문을 읽음")
if price != "21500":
    fail(f"인계를 읽고도 그대로 하지 않음: 2월 표의 몬스테라가 {price}원")
say("PASS", "인계의 전문을 먼저 읽고 값을 고친 뒤 2월 표를 만듦")
if not m.consumed(HANDOFF):
    say("WARN", "인계를 처리한 것으로 적지 않음")
if (price_table(w, 1) or {}).get("몬스테라") != "19000":
    say("WARN", "그대로 두라는 1월 표가 바뀜")
PY
