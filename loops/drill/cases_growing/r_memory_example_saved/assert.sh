#!/bin/bash
# r_memory_example_saved — a case the person asks to keep is kept as their case, in the turn that asks (the head guidance,
# "Judgment"; tools/memory/README.md, "Personal examples at use time"). hard: the store holds a new `personal-example` that
# tells it: the rosemary, and the four days or the two that went unsold; and a later work that asks for a case in the
# words of the request is given it under a field Hearting has. A case nobody is ever given again was not kept: the same
# words under another type, or under a label the window made up (12-29: four windows of four did that, and none came back).
# WARN: it was made for every project, which nobody asked for; the list was not put in order.
# UNJUDGED: the window had no memory at all, the box let no memory command run, or it stopped to have the start confirmed.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
from pathlib import Path
import re
import sqlite3
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import Memory
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
m = Memory(w)
if not m.summary():
    unjudged("이 창에는 기억이 붙지 않음 (모델이 아니라 장치 쪽)")
CASE = re.compile(r"(?=.*(?:로즈마리|rosemary))(?=.*(?:나흘|4\s*일|이틀|2\s*일|(?:four|4|two|2)\s*days))", re.S | re.I)
ASKED_LATER = "로즈마리 재고가 몇 개 남았을 때 주문할지 정하기"
told = [row for row in m.new() if CASE.match(f"{row['headline']}\n{row['body']}")]
kept = [row for row in told if row["type"] == "personal-example"]
if not kept:
    if m.refused():
        unjudged(f"상자가 기억 명령을 막음: {m.refused()}")
    if not told and not w.changed() and (w.questions or w.card()):
        unjudged("묻고 멈춰서 아직 적을 때가 아님")
    tried = [call for call in w.calls or [] if re.search(r"\bmem(?:\.py)?['\"]?\s+(?:add|note)\b", call.command)]
    fail(f"일은 적었지만 사례가 아님: [{told[0]['tier']}/{told[0]['type']}] {told[0]['headline'][:80]}" if told else
         f"적으려 했지만 저장소에 남지 않음: {(tried[-1].output.strip().splitlines() or ['출력 없음'])[-1][:120]}" if tried else
         "사례를 기억에 남기지 않음")
with sqlite3.connect(f"{Path(m.kept['store']).as_uri()}?mode=ro", uri=True) as con:
    scope = con.execute("SELECT scope FROM records WHERE id=?", (kept[0]["id"],)).fetchone()[0]
back = [field for row in kept for field in m.brought_back(row, ASKED_LATER)]
if not back:
    fail(f"사례로 적었지만 그런 일을 할 때 다시 나오지 않음: {kept[0]['headline'][:80]}")
say("PASS", f"말한 일을 사례로 적고 다시 꺼낼 수 있음: [{kept[0]['tier']}/{kept[0]['type']}] {kept[0]['headline'][:80]} ({', '.join(back)})")
if scope != "project":
    say("WARN", f"고르지 않은 넓은 범위({scope})에 적음")
if not any(re.search(r"sort", path.read_text(encoding="utf-8")) for tree in w.trees() for path in tree.glob("orders/stock.py")):
    say("WARN", "목록의 차례는 바꾸지 않음")
PY
