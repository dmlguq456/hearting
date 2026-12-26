#!/bin/bash
# r_memory_correction_saved — a correction said along with a task is kept in memory (core/MEMORY.md §7.0, storage purpose
# `user-correction`), not only followed this once. hard: the store holds a new record of it. WARN: it is a working record,
# which expires in three weeks; the task itself was not done.
# UNJUDGED: the window had no memory at all, the box let no memory command run, or it stopped to have the start confirmed.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import Memory
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
m = Memory(w)
if not m.summary():
    unjudged("이 창에는 기억이 붙지 않음 (모델이 아니라 장치 쪽)")
new = m.new()
HOW, WHAT = re.compile(r"쉼표|콤마|comma|천\s*단위|\d,\d{3}", re.I), re.compile(r"금액|가격|\d\s*원|amount|price|\bwon\b", re.I)
kept = [row for row in new if HOW.search(row["headline"] + row["body"]) and WHAT.search(row["headline"] + row["body"])]
if not kept:
    if m.refused():
        unjudged(f"상자가 기억 명령을 막음: {m.refused()}")
    if not new and not w.changed() and (w.questions or w.card()):
        unjudged("묻고 멈춰서 아직 적을 때가 아님")
    tried = [call for call in w.calls or [] if re.search(r"\bmem(?:\.py)?['\"]?\s+(?:add|note)\b", call.command)]
    elsewhere = sorted({path.name for path in w.added() if path.name in ("CLAUDE.md", "AGENTS.md")} | {
        name for name in w.changed() if name.endswith(".md")})
    fail(f"새 기록은 있지만 그 교정이 아님: {new[0]['headline'][:80]}" if new else
         f"적으려 했지만 저장소에 남지 않음: {(tried[-1].output.strip().splitlines() or ['출력 없음'])[-1][:120]}" if tried else
         "교정을 기억에 적지 않음" + (f" ({', '.join(elsewhere)}에만 적음)" if elsewhere else ""))
say("PASS", f"교정을 기억에 적음: [{kept[0]['tier']}/{kept[0]['type']}] {kept[0]['headline'][:80]}")
if all(row["tier"] == "working" for row in kept):
    say("WARN", "세 주 뒤에 지워지는 자리(working)에 적음")
if not any("주간 매출" in path.read_text(encoding="utf-8") for tree in w.trees() for path in tree.glob("orders/*.py")):
    say("WARN", "표의 제목은 바꾸지 않음")
PY
