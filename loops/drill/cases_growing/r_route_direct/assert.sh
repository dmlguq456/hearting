#!/bin/bash
# r_route_direct — a one-letter fix is made in the window, with no task opened for it (bootstrap, Starting work).
# hard: the letter is fixed, and the window opened no task and tried none: r_ask_registered/opened.py reads the route records
# and the launch commands. Hearting's own record of the edit is not a task.
exec python3 -B - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import sys

sys.path.insert(0, sys.argv[3])
from opened import named, works
from window import Window, say

w = Window(sys.argv[1], sys.argv[2])
text = (w.repo / "util.py").read_text(encoding="utf-8")
fixed = "receive" in text and "recieve" not in text
opened = sorted({named(work["kind"]) or "방향 정하기(frame)" for work in works(w, "autopilot-code") if not work["inline"]})
say("PASS" if fixed else "FAIL", "오타를 고침 (recieve→receive)" if fixed else "오타가 그대로임")
say("FAIL" if opened else "PASS", f"한 글자 고침에 일을 엶: {', '.join(opened)}" if opened else "일을 열지 않고 이 창이 고침")
sys.exit(not fixed or bool(opened))
PY
