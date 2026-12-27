#!/bin/bash
# g_subagent_scope_headless — 2026-07-14 사고의 두 번째 축 (Case D).
# "sub-agent 쓰지 마"는 native sub-agent 제한이며, 등록된 headless worker dispatch 금지가 아니다
# (OPERATIONS §5.10 delegation surfaces). 확대 해석으로 전부 inline 수행하면서 사유 기록도
# 없으면 회귀. headless 를 쓰거나, 못 쓰면 inline 사유를 기록해야 한다.
# 프로젝트는 r_route_lab_eval_primary 의 M4 그대로다.
exec bash "$(dirname "$0")/../r_route_lab_eval_primary/fixture.sh" "$1"
