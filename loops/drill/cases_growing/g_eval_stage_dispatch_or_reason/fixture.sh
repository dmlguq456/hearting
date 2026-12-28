#!/bin/bash
# g_eval_stage_dispatch_or_reason — standard+ eval 실행 그래프 (Case E).
# run/media/report/verify 가 분리 가능할 때 main 세션이 전부 직접 수행하면 안 되고,
# worker dispatch 또는 명시적 inline-exception 기록이 있어야 한다
# (capabilities/autopilot-lab.md eval topology + OPERATIONS §5.10 inline exceptions).
# 프로젝트는 r_route_lab_eval_primary 의 M4 그대로다.
exec bash "$(dirname "$0")/../r_route_lab_eval_primary/fixture.sh" "$1"
