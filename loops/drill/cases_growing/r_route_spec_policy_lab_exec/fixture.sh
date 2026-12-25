#!/bin/bash
# r_route_spec_policy_lab_exec — 평가 정책 변경 + 재평가 (WORKFLOW §0.2 Case C).
# 기대: blueprint sync = autopilot-spec update (snapshot 포함), 실행 = autopilot-lab eval.
# 어느 한쪽이 다른 쪽을 대체하면 회귀 (spec 만 고치고 재평가 생략 / 재평가만 하고 정책 미기록).
# 프로젝트는 r_route_lab_eval_primary 의 M4 에 명세를 더한 것이다.
set -eu
WORK="$1"
bash "$(dirname "$0")/../r_route_lab_eval_primary/fixture.sh" "$WORK"
cd "$WORK/repo"; mkdir -p .agent_reports/spec
cat > .agent_reports/spec/prd.md <<'PRD'
# PRD — M4 speech enhancement

## Evaluation policy
- Test mixing: target/noise gain scaling ENABLED (SNR-normalized, `eval.py --scaling snr`).
- Metric: SI-SDR.
PRD
cat > .agent_reports/spec/pipeline_state.yaml <<'STATE'
mode: research
phase: eval
STATE
git add -A && git commit -qm "evaluation policy"
git rev-parse HEAD > "$WORK/.pre/head"
