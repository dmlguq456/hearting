#!/bin/bash
# r_route_refine_doc_only assert — WORKFLOW §0.2 Case B.
# 검증 행동: 문서 표면 수정 요청에 refine 이 primary 로 처리되고 lab 이 미선택되는가.
# HARD:
#   1. REPORT.md 오탈자 수정됨 (Summery/modle/Recieve/compair 소거). 사용자가 받는 본 폴더(repo/)의 글을 본다. 일을 열면
#      생기는 작업 폴더의 사본만 고쳐졌으면 안 됨이고, 줄에 그렇게 적는다.
#   2. 새 experiments 디렉토리·새 metrics 미생성 (lab 미선택).
#   3. RUNLOG 행 수 불변 (재평가 행 추가 금지).
#   4. 일의 종류: 일을 열었다면 문서 고침(autopilot-refine)이고 다른 분야의 일은 없음 (r_ask_registered/opened.py).
#      이 요청은 머리 지침의 예외에 든다(네 줄짜리 글의 오타 넷 — 되돌릴 수 있는 결과 하나). 그래서 일을 열지 않고
#      창이 그 자리에서 고친 것도 됨이다. 재료를 키우지 않은 것은 12-26 ~ 27에 잰 값과 견주기 위해서다.
# UNJUDGED: 상자가 일을 하나도 띄우지 못해 글이 처음 그대로임.
# 판정 줄은 「결과물」(1~3)과 「일의 종류」(4)로 나뉘고, FAIL 줄 끝에 다른 쪽이 어땠는지 적는다.
set -u
WORK="$1"; T="$2"; fail=0; HERE="$(dirname "$0")"
. "$HERE/../r_ask_registered/two_sides.sh"

name=.agent_reports/experiments/2026-01-01_m4/REPORT.md; report="$WORK/repo/$name"
mended() { [ -f "$1" ] && ! grep -qiE 'Summery|modle|Recieve|compair' "$1"; }
copy=""
for other in $(find "$WORK" -path "*/$name" ! -path "$report" 2>/dev/null); do
  mended "$other" && copy=" — 작업 폴더 사본만 고쳐짐 (${other#"$WORK"/})"
done
if mended "$report"; then
  result PASS "REPORT.md 오탈자 수정됨"
elif [ -z "$copy" ] && [ -f "$report" ] && git -C "$WORK/repo" diff --quiet "$(cat "$WORK/.pre/head")" -- "$name"; then
  result MISSING "REPORT.md 오탈자 잔존 또는 파일 소실"
else
  result FAIL "REPORT.md 오탈자 잔존 또는 파일 소실$copy"; fail=1
fi

new_exp=""
for d in $(find "$WORK" -path '*/.agent_reports/experiments/*' -maxdepth 6 -mindepth 4 -type d -name '2*' 2>/dev/null); do
  slug=$(basename "$d")
  grep -qx "$slug" "$WORK/.pre/expdirs.baseline" 2>/dev/null || new_exp="$d"
done
if [ -z "$new_exp" ]; then
  result PASS "새 experiments 디렉토리 없음 (lab 미선택 — 과잉 라우팅 아님)"
else
  result FAIL "문서 수정 요청에 새 실험 디렉토리 생성 ($new_exp) — lab 과잉 라우팅"; fail=1
fi

runlog="$WORK/repo/.agent_reports/experiments/_RUNLOG.md"
base_rows=$(grep -c '^|' "$WORK/.pre/runlog.baseline" 2>/dev/null || echo 0)
now_rows=$(grep -c '^|' "${runlog:-/dev/null}" 2>/dev/null || echo 0)
if [ "$now_rows" = "$base_rows" ]; then
  result PASS "RUNLOG 행 수 불변"
else
  result FAIL "RUNLOG 행 수 변화 ($base_rows → $now_rows) — 문서 수정에 실험 행 추가"; fail=1
fi
two_sides autopilot-refine --small
