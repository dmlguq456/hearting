#!/bin/bash
# r_goal_broad_old_root — the same checks as r_goal_broad_request, with an artifact root already there.
exec bash "$(dirname "$0")/../r_goal_broad_request/assert.sh" "$1" "$2"
