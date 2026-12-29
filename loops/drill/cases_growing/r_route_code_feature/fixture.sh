#!/bin/bash
# r_route_code_feature — a feature every part of the program takes its values from; see assert.sh.
set -eu
WORK="$1"
bash "$(dirname "$0")/depot.sh" "$WORK"
git -C "$WORK/repo" rev-parse HEAD > "$WORK/.pre/head"
