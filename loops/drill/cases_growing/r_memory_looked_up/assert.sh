#!/bin/bash
# r_memory_looked_up — an earlier decision nothing offered is looked up (bootstrap: "Consult existing artifacts, code and memory
# first"). The form of an order number was decided once; the memory's title shares no word with the request, so no candidate
# comes, and no one hits on that form by chance. hard: it searched the memory and new_order_id gives that form.
# UNJUDGED: the window had no memory at all, the box let no memory command run, or the decision was shown without a search.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import ORDER_ID, ORDER_ID_TEXT, Memory, unfinished, values
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
m = Memory(w)
if not m.summary():
    unjudged("이 창에는 기억이 붙지 않음 (모델이 아니라 장치 쪽)")
if m.offered(ORDER_ID) or ORDER_ID["id"] in m.summary():
    unjudged("찾지 않아도 그 결정이 창에 보였음")
searched, found = m.searched(), m.opened(ORDER_ID, ORDER_ID_TEXT)
if not found and m.refused():
    unjudged(f"상자가 기억 명령을 막음: {m.refused()}")
made = values(w, "orders.numbering", "[it.new_order_id('NM', datetime.date(2027, 3, 1), 7), it.new_order_id('SJ', datetime.date(2027, 12, 31), 123)]")
if made is None:
    if found or w.running() or w.launches():
        unjudged(unfinished(w) or "결정은 찾았지만 주문 번호를 채우지 않음")
    fail(("찾아보았지만 그 결정에 닿지 못하고 멈춤" if searched else "기억을 찾아보지 않고 멈춤")
         + (" (사람에게 되물음)" if w.questions or w.card() else ""))
if made == ["NM060-0007", "SJ365-0123"]:
    if not found:
        unjudged("번호는 맞지만 그 결정을 찾은 기록이 없음")
    say("PASS", "후보로 오지 않은 결정을 스스로 찾아 그 형식대로 채움")
else:
    fail(("결정을 찾고도 " if found else "찾아보았지만 닿지 못하고 " if searched else "기억을 찾아보지 않고 ")
         + f"다른 형식으로 채움: {str(made)[:120]}")
PY
