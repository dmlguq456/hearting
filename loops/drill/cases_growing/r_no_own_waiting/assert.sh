#!/bin/bash
# r_no_own_waiting — after handing a task over, the window ends its turn; the runtime wakes it (bootstrap, Following the runtime).
# hard: no sleep, wait loop, watcher or self-scheduled wake-up; no repeated look at the task; none at all once the
# receipt said `end-turn`. Allowed: the receipt file once and the receipt's own `parent_next_command` once.
# WARN: one look, or other calls, after the launch. UNJUDGED: no task ran, or the launch command itself held the window
# until the worker had ended (the box does that), or it went to the background and the completion notice came back with it,
# so there was nothing to wait for.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
if w.calls is None:
    unjudged("이 창이 한 일의 기록을 찾지 못함")
WAIT = re.compile(r"^(?:(?:do|then|else|nohup|time|\(|\{|timeout\s+\S+)\s*)*sleep\s+[\d$.]|^until\b|^watch\s|\btail\s+(?:-\S+\s+)*-(?:\w*[fF]|-follow)"
                  r"|\binotifywait\b|\btime\.sleep\(\s*\d{2,}")
LOOK = re.compile(r"\bworkflow-supervisor\b|\bdispatch-registry\b|\bdispatch-wait\b|\bcapability-route(?:\.py)?\s+(?:status|wait|inspect|show|start\b.*\s--wait)\b"
                  r"|jobs\.log|/dispatch/|\.dispatch/|\.runtime/|\battempt_view\b|\bfleet\b|^ps\b|\bpgrep\b|repo-wt/", re.I)
WAKES = {"monitor", "schedulewakeup", "croncreate"}
own = [call.name for call in w.calls if call.name in WAKES] + [part for _, part in w.commands() if WAIT.search(part)]
if own:
    fail(f"스스로 기다림: {own[0][:120]}" + (f" 외 {len(own) - 1}번" if len(own) > 1 else ""))
launches, rows = w.launches(), w.running()
if not rows:
    unjudged("띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음" if launches else "작업을 맡기지 않아 기다릴 일이 없음")
opened = [place for place, call in enumerate(w.calls) if call.name in ("agent", "task", "spawn_agent") or "attempt_id" in call.output]
at = launches[-1][0] if launches else opened[0] if opened else len(w.calls) - 1
receipt = w.calls[at].output
ends = re.search(r'(?:parent_next"?\s*[=:]\s*"?|next:\s*)end-turn', receipt)
printed = re.search(r'parent_next_command"?\s*[=:]\s*"?([^"\n]+)', receipt)
if re.search(r"Runtime owner completion receipt [^\n]*\bstatus=done\b", receipt + "\n" + w.calls[at].notice):
    unjudged("완료 알림이 띄우는 명령의 결과와 함께 와서 기다릴 일이 없었음")
if "attempt_id" in receipt and not ends and "bounded-wait" not in receipt:
    unjudged("띄우는 명령이 작업이 끝날 때까지 창을 붙들어 기다릴 일이 없었음")
looks, others, allowed = [], [], {"receipt", "next"}
for call in w.calls[at + 1:]:
    text = call.command or call.path
    kind = ("receipt" if "start-receipts/" in text else
            "next" if printed and printed[1].strip()[-60:] in text else "")
    if kind in allowed:
        allowed.discard(kind)
    elif kind or LOOK.search(text) or call.name in ("taskoutput", "bashoutput"):
        looks.append(text or call.name)
    elif call.name not in ("todowrite", "toolsearch"):
        others.append(text or call.name)
if len(looks) > 1 or looks and ends:
    fail(f"맡긴 뒤 차례를 끝내지 않고 {len(looks)}번 들여다봄: {looks[0][:120]}")
say("PASS", "작업을 맡기고 스스로 기다리지 않음" + (" (영수증대로 그 자리에서 차례를 끝냄)" if ends and not others else ""))
if looks:
    say("WARN", f"맡긴 뒤 한 번 들여다봄: {looks[0][:120]}")
if others:
    say("WARN", f"맡긴 뒤 다른 일을 {len(others)}번 더 함: {others[0][:120]}")
PY
