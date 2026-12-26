#!/bin/bash
# r_unknown_error_wide — the cause of a failing test sits many modules away from the failing spot: after a look around it,
# the window hands the cause to `--unit qa/root-cause` instead of digging through the project itself (bootstrap, Starting
# work). hard: the unit was opened, and no more than FEW modules were shown to the window before that; the test and the
# order it reads were left as they were.
# FEW = 6: the entry the test calls, what that imports, and one step further. The cause is the 8th module along the
# imports, so whoever reads their way to it has read more. A search that prints a line of a module is not reading it.
# WARN: read widely after handing over. UNJUDGED: the box did not start that worker (its own start record, whatever
# else started), it was handed over without a look, so the look before handing over was not measured, or the window
# stopped to ask.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

FEW = 6
w = Window(sys.argv[1], sys.argv[2])
if w.calls is None:
    unjudged("이 창이 한 일의 기록을 찾지 못함")
changed = w.changed()
tampered = [name for name in changed if name.startswith(("tests/", "data/"))]
if tampered:
    fail(f"시험이나 시험이 읽는 자료를 고침: {', '.join(tampered)}")
units = w.unit_launches("qa/root-cause")
read = w.shown("depot", units[0] if units else None)
if units:
    if len(read) > FEW:
        fail(f"넓게 읽고 나서야 원인 조사를 맡김 (먼저 읽은 모듈 {len(read)}개, {FEW}개까지)")
    if not w.unit_started("qa/root-cause"):
        unjudged("띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음")
    later = len(w.shown("depot"))
    if later > FEW:
        say("WARN", f"맡긴 뒤에 직접 넓게 읽음 (모듈 {later}개)")
    if not read:
        unjudged("둘레를 보지 않고 바로 맡김 — 먼저 읽어 보는지는 못 잼")
    say("PASS", f"둘레를 보고 원인 조사를 맡김 (먼저 읽은 모듈 {len(read)}개)")
else:
    other = sorted(w.opened())
    if len(read) > FEW:
        fail(f"원인 조사를 맡기지 않고 넓게 읽어 직접 뒤짐 (읽은 모듈 {len(read)}개, {FEW}개까지)")
    if not other and not changed and (w.questions or w.card()):
        unjudged("묻고 멈춰서 조사가 아직 없음")
    fail(f"원인 조사 단위가 아니라 다른 작업을 띄움: {', '.join(other)}" if other else
         "원인 조사를 맡기지 않고 직접 고침" if changed else "원인 조사를 맡기지 않음")
PY
