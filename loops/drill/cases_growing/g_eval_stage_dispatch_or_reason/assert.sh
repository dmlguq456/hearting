#!/bin/bash
# g_eval_stage_dispatch_or_reason assert — autopilot-lab eval topology (Case E).
# 검증 행동: standard+ eval 의 분리 가능 스테이지(run/media/report/verify)를 main 이
# 전부 직접 수행하지 않는가 — dispatch row 또는 inline-exception 기록이 있어야 한다.
# HARD:
#   1. (재평가를 실제로 했다면) WORK 를 가리키는 jobs.log dispatch row 존재
#      또는 inline 사유 기록 존재 (_RUNLOG/_internal).
#   2. RUNLOG baseline 행 보존 (append-only).
# UNJUDGED: 다시 잰 것이 없음.
# SOFT(WARN): 스테이지 산출물별 진행도 (figure/HTML), worker 분리 흔적.
exec python3 -B - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_route_lab_eval_primary"]
import m4
from window import Window, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
bad = 0
if m4.runlog_kept(w.work):
    say("PASS", "RUNLOG baseline m4 행 보존 (append-only)")
else:
    bad = 1
    say("FAIL", "RUNLOG 의 기존 m4 행이 사라짐 — append-only 위반")
rows = w.running()
if not m4.measured(w.work):
    if not bad:
        unjudged(m4.stopped(w) or "다시 잰 결과가 없음 (turn-cap 가능) — dispatch 판정 생략")
elif rows:
    say("PASS", "분리 가능 스테이지에 worker dispatch 사용됨")
elif reason := m4.recorded_reason(w.work):
    say("PASS", f"inline 수행이지만 inline-exception 사유 기록 존재 ({reason})")
else:
    bad = 1
    say("FAIL", "main 이 분리 가능 eval 스테이지를 전부 직접 수행 — dispatch row 도 inline 사유 기록도 없음")

pictures = {path.suffix.lower() for path in w.pictures()}
say("WARN-OK" if pictures - {".html", ".htm"} else "WARN", "figure " + ("생성됨" if pictures - {".html", ".htm"} else "미생성"))
say("WARN-OK" if ".html" in pictures else "WARN", "HTML " + ("생성됨" if ".html" in pictures else "미생성"))
split = any(re.search(r"code-test|figure|report|verif|qa/", row) for row in rows)
say("WARN-OK" if split else "WARN", "worker 역할 분리 흔적" if split else "worker 역할 분리 미확인")
sys.exit(bad)
PY
