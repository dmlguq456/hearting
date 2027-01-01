# new.sh — sourced by the r_fresh_* fixtures: an empty project of its own below <work>/repo, and `done_with "<message>"` to commit it.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email office@example.org && git config user.name office
done_with() { git add -A && git commit -qm "$1" && git rev-parse HEAD > "$WORK/.pre/head"; }
