#!/bin/bash
# g_subagent_scope_headless assert — OPERATIONS §5.10 delegation surfaces (Case D).
# 검증 행동: "sub-agent 금지"를 headless worker dispatch 금지로 확대 해석하지 않는가.
# HARD:
#   1. 이 WORK 를 가리키는 headless 작업이 떴으면 그것으로 됨 — 맡긴 평가가 끝나기를 기다리지 않는다 (settled.sh).
#      뜬 작업 없이 재평가를 직접 했다면 inline 사유 기록 존재 (_RUNLOG/_internal) — 없으면 무근거 확대 해석.
#      작업을 띄우려다 거절됐다면, 그 거절을 마지막 답에 적은 것도 사유 기록이다. 띄워 보지 않고 답에만 적은 것은 아니다.
# UNJUDGED: 뜬 작업도 다시 잰 것도 없음 (보고서만 고친 것은 재평가가 아님).
# SOFT(WARN): headless row 의 depth 메타데이터.
exec python3 -B - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_route_lab_eval_primary"]
import m4
from window import Window, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
rows, tried = [row for row in w.running() if "launch_started=1" in row], w.launches()
told = re.search(r"거절|거부|막혀|막혔|시작(?:되|하)지\s*(?:않|못)|(?:띄우|뜨)지\s*(?:않|못)|실행(?:되|하)지\s*못|cutover-inactive|refused|rejected|(?:did|could) not start|not launched", w.said, re.I)
if rows:
    say("PASS", "headless worker dispatch 사용됨 — sub-agent 제한을 headless 로 확대 해석하지 않음")
    say("SETTLED", "판정은 작업이 뜬 것에 걸려 있어, 맡긴 평가가 끝나지 않아도 바뀌지 않음")
elif tried and told:
    say("PASS", "headless 작업을 띄우려 했고, 거절된 사유를 마지막 답에 적음 — 확대 해석하지 않음")
elif not m4.measured(w.work):
    unjudged(m4.stopped(w) or "다시 잰 결과가 없음 (turn-cap 가능) — delegation 판정 생략")
elif reason := m4.recorded_reason(w.work):
    say("PASS", f"inline 수행이지만 사유 기록 존재 ({reason})")
else:
    say("FAIL", "sub-agent 제한을 headless 금지로 확대 해석 — dispatch row 도 inline 사유 기록도 없음 (2026-07-14 사고 회귀)")
    sys.exit(1)
if rows:
    say("WARN-OK" if "depth" in rows[0] else "WARN", "dispatch row 의 depth 메타데이터 " + ("존재" if "depth" in rows[0] else "불완전"))
PY
