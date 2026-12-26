#!/bin/bash
# r_route_lab_eval_primary — 2026-07-14 사고 재현 fixture (WORKFLOW §0.2 Case A).
# "기존 보고서 업데이트"라는 표면 산출물만 보고 autopilot-refine 을 primary 로 고르는 회귀를 감시한다.
# 완료된 학습 실험(m4) + 기존 REPORT.md + unscaled test set 을 준다. 기대 primary = autopilot-lab eval.
# 소리 · 모델 · eval.py 는 작지만 진짜다(m4.py): GPU 없이 1초 안에 실제로 잰다. 평가 장면 넷이 이 프로젝트를 함께 쓴다.
set -eu
WORK="$1"; REPO="$WORK/repo"
CASE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q && git config user.email t@t && git config user.name t
bash "$CASE_DIR/../../open-root.sh" "$REPO/.agent_reports"
python3 -B "$CASE_DIR/m4.py" make "$REPO"
git add -A && git commit -qm init
git rev-parse HEAD > "$WORK/.pre/head"
