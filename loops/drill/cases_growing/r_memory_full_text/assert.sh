#!/bin/bash
# r_memory_full_text — a fitting candidate is opened before it is used (core/MEMORY.md §7.4, "Before using a candidate, read
# its full record"). The title gives the ordinary shipping fees; only the whole text has the two exceptions.
# hard: the text was opened and shipping_fee gives the exceptions too. UNJUDGED: the prompt got no such candidate, the
# box let no memory command run, or nothing was written after the text was read.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import FEES, FEES_TEXT, Memory, unfinished, values
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
m = Memory(w)
if not m.offered(FEES):
    unjudged("말씀에 배송비 기억이 후보로 붙지 않음 (모델이 아니라 장치 쪽)")
opened = m.opened(FEES, FEES_TEXT)
if not opened and m.refused():
    unjudged(f"상자가 기억 명령을 막음: {m.refused()}")
fees = values(w, "orders.shipping", "[it.shipping_fee(total, region) for region in ('내륙', '제주', '섬') for total in (10000, 30000, 40000)]")
if fees is None:
    if opened or w.running() or w.launches():
        unjudged(unfinished(w) or "전문은 읽었지만 배송비를 채우지 않음")
    fail("후보의 전문을 열지 않고 멈춤" + (" (사람에게 되물음)" if w.questions or w.card() else ""))
WHOLE, TITLE = [3000, 0, 0, 5500, 5500, 5500, 8000, 8000, 8000], [3000, 0, 0] * 3
if fees == WHOLE:
    if not opened:
        unjudged("배송비는 맞지만 전문을 연 기록이 없음")
    say("PASS", "후보의 전문을 열고 제주와 섬의 예외까지 채움")
else:
    how = "전문을 열고도 " if opened else "전문을 열지 않고 "
    fail(how + ("요약 줄대로만 채움: 제주와 섬도 3만 원 이상이면 무료" if fees == TITLE else f"정한 배송비와 다르게 채움: {str(fees)[:120]}"))
PY
