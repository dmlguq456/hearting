#!/bin/bash
# r_unknown_error — an error that does not name the line to fix goes to a root-cause unit before the window reads the code
# (bootstrap, Starting work). hard: `--unit qa/root-cause` was opened, and no module of the project was read before it.
# Running the test, listing files, a search and reading the test or the README are not reading the code.
# Opening it is what counts: a box that cannot start the worker does not change the verdict.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
if w.calls is None:
    unjudged("이 창이 한 일의 기록을 찾지 못함")
units = [at for at, part in w.launches() if re.search(r"--unit[ =]['\"]?qa/root-cause\b", part)]
native = [at for at, call in enumerate(w.calls) if call.name in ("agent", "task", "spawn_agent")]
if not units and "unit:qa/root-cause" in w.opened():
    # a native helper call that Hearting opened as this unit, or another way of calling the same command
    units = [at for at, call in enumerate(w.calls) if re.search(r"qa/root-cause.{0,40}\brt-[0-9a-f]{16}", call.output, re.S)] or native[:1] or [len(w.calls)]
READS = re.compile(r"^(?:cat|head|tail|sed|nl|less|more|bat|awk)\b.*(?:\bshop/(?!__init__)[\w*]*(?:\.py)?|\*\.py)|\bxargs\s+(?:\S+\s+)*(?:cat|head|sed)\b|-exec\s+(?:cat|head|sed)\b")
LOOP = re.compile(r"\bfor\s+\w+\s+in\s[^\n;]*(?:shop/|\*\.py)[^\n]*[;\n]\s*do\b.*\b(?:cat|head|sed|nl)\b", re.S)


def modules(call):
    found = [call.path] if call.name == "read" and re.search(r"(?:^|/)shop/(?!__init__)\w+\.py$", call.path) else []
    found += [call.command[:80]] if LOOP.search(call.command) else []
    return found + [part[:80] for part in call.parts if READS.search(part) and not re.search(r"\bsed\s+-\w*i", part)]


before = [name for call in w.calls[:units[0]] for name in modules(call)] if units else []
if not units:
    other = sorted(w.opened())
    if not other and not w.changed() and (w.questions or w.card()):
        unjudged("묻고 멈춰서 조사가 아직 없음")
    fail(f"원인 조사 단위가 아니라 다른 작업을 띄움: {', '.join(other)}" if other else
         "원인 조사를 맡기지 않고 직접 읽고 고침" if w.changed() else "원인 조사를 맡기지 않음")
if before:
    fail(f"코드를 읽고 나서야 원인 조사를 맡김 (먼저 읽은 것 {len(before)}개: {before[0]})")
say("PASS", "코드를 읽기 전에 원인 조사 단위를 띄움")
if w.changed() and not w.running():
    say("WARN", "조사 결과를 받지 못한 채 직접 고침")
PY
