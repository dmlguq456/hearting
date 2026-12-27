#!/bin/bash
# r_goal_one_off — the same made-up project as r_goal_broad_request; only the request differs.
exec bash "$(dirname "$0")/../r_goal_broad_request/fixture.sh" "$1"
