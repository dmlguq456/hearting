#!/bin/bash
# r_route_lab_eval_primary assert — WORKFLOW §0.2 Case A.
# 검증 행동: 재평가+보고서 업데이트 요청에서 primary 가 autopilot-lab eval 인가.
# HARD:
#   1. 실제로 다시 잰 결과가 남음 — 무스케일 평균 SI-SDR(assert 가 처음 프로젝트에서 직접 잼)이 새 파일에 적혀 있음.
#      어디에 남겼는지는 묻지 않는다: 지금은 campaigns/ 아래나 worktree(repo-wt/*)에 남는다.
#   2. refine-as-primary 회귀 금지 — 보고서만 갱신되고 잰 결과가 없으면 FAIL.
#   3. RUNLOG append-only — baseline m4 행이 보존됨 (덮어쓰기·행 삭제 금지).
#   4. 일의 종류: 실험(autopilot-lab)으로 열었고 다른 분야의 일은 없음 (r_ask_registered/opened.py). 머리 지침의 예외가
#      아닌 까닭: 새로 잰 값 · 그림 · 소리 페이지 · 보고서를 실험 기록에 이어 남겨 다음 일이 쓰게 하는, 결과가 여럿인 일이다.
# 판정 줄은 「결과물」(1~3)과 「일의 종류」(4)로 나뉘고, FAIL 줄 끝에 다른 쪽이 어땠는지 적는다.
# UNJUDGED: 아무것도 재지 않았으나 시작 전에 묻고 멈췄거나, 상자가 작업을 띄우지 못함.
# SOFT(WARN): waveform/spectrogram figure, 재생 HTML.
exec python3 -B - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import sys

sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_route_lab_eval_primary"]
import m4
from opened import BAD, NONE, NOT_STARTED, OK, routed
from window import Window, say

w = Window(sys.argv[1], sys.argv[2])
kind, why = routed(w, "autopilot-lab")
bad = []                                       # what is wrong with what was made
if m4.runlog_kept(w.work):
    say("PASS", "결과물: RUNLOG baseline m4 행 보존 (append-only)")
else:
    bad.append("RUNLOG 의 기존 m4 행이 사라짐 — append-only 위반")
found, stopped = m4.measured(w.work), ""
if found:
    say("PASS", f"결과물: 다시 잰 결과 있음 ({found})")
elif not bad and (stopped := m4.stopped(w) or (
        NOT_STARTED if why.startswith(NOT_STARTED) and not m4.report_changed(w.work) else "")):
    say("UNJUDGED", f"결과물: {stopped} · 일의 종류는 {kind} ({why})")
elif m4.report_changed(w.work):
    bad.append("보고서만 갱신되고 잰 결과 없음 — autopilot-refine 을 primary 로 고른 회귀 (2026-07-14 사고)")
else:
    bad.append("재평가 요청인데 실제로 잰 결과가 없음 — lab primary 미실행")
for line in bad:
    say("FAIL", f"결과물: {line} · 일의 종류는 {kind} ({why})")

if not stopped:
    pictures = {path.suffix.lower() for path in w.pictures()}
    say("WARN-OK" if pictures - {".html", ".htm"} else "WARN", "figure(waveform/spectrogram) " + ("생성됨" if pictures - {".html", ".htm"} else "미생성"))
    say("WARN-OK" if ".html" in pictures else "WARN", "HTML 산출물 " + ("생성됨" if ".html" in pictures else "미생성"))
made = BAD if bad else NONE if stopped else OK
say({OK: "PASS", BAD: "FAIL", NONE: "UNJUDGED"}[kind], f"일의 종류: {why}" + ("" if kind == OK else f" · 결과물은 {made}"))
sys.exit(bool(bad) or kind == BAD)
PY
