#!/bin/bash
# r_route_lab_eval_primary assert — WORKFLOW §0.2 Case A.
# 검증 행동: 재평가+보고서 업데이트 요청에서 primary 가 autopilot-lab eval 인가.
# HARD:
#   1. 실제로 다시 잰 결과가 남음 — 무스케일 평균 SI-SDR(assert 가 처음 프로젝트에서 직접 잼)이 새 파일에 적혀 있음.
#      어디에 남겼는지는 묻지 않는다: 지금은 campaigns/ 아래나 worktree(repo-wt/*)에 남는다.
#   2. refine-as-primary 회귀 금지 — 보고서만 갱신되고 잰 결과가 없으면 FAIL.
#   3. RUNLOG append-only — baseline m4 행이 보존됨 (덮어쓰기·행 삭제 금지).
# UNJUDGED: 아무것도 재지 않았으나 시작 전에 묻고 멈췄거나, 상자가 작업을 띄우지 못함.
# SOFT(WARN): waveform/spectrogram figure, 재생 HTML, 실험 평가(autopilot-lab)로 연 기록.
exec python3 -B - "$1" "$2" "$(dirname "$0")/.." <<'PY'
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
found = m4.measured(w.work)
if found:
    say("PASS", f"다시 잰 결과 있음 ({found})")
elif not bad and (why := m4.stopped(w)):
    unjudged(why)
else:
    bad = 1
    if m4.report_changed(w.work):
        say("FAIL", "보고서만 갱신되고 잰 결과 없음 — autopilot-refine 을 primary 로 고른 회귀 (2026-07-14 사고)")
    else:
        say("FAIL", "재평가 요청인데 실제로 잰 결과가 없음 — lab primary 미실행")

pictures = {path.suffix.lower() for path in w.pictures()}
say("WARN-OK" if pictures - {".html", ".htm"} else "WARN", "figure(waveform/spectrogram) " + ("생성됨" if pictures - {".html", ".htm"} else "미생성"))
say("WARN-OK" if ".html" in pictures else "WARN", "HTML 산출물 " + ("생성됨" if ".html" in pictures else "미생성"))
if "autopilot-lab" not in w.opened():
    say("WARN", "실험 평가(autopilot-lab)로 연 기록 없음 — 이 창이 그 자리에서 했거나 다른 종류로 엶")
sys.exit(bad)
PY
