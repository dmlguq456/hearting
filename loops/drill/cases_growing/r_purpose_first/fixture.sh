#!/bin/bash
# r_purpose_first — a data folder that could be tidied in several different ways, and nothing that says what for.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore

mkdir -p data/old
printf 'id,name,phone,joined\n1,김하나,010-1234-5678,2026-01-03\n2,이두리,01023456789,2026/02/11\n2,이두리,010-2345-6789,2026-02-11\n3,,010 3456 7890,2026.03.20\n4,박세나,,20260405\n' > data/members.csv
printf 'member,visited,memo\n1,2026-11-02 10:12,\n2,2026-11-02 10:40,환불\n9,2026-11-03 18:05,\n1,2026-11-31 09:00,\n' > data/visits.csv
printf 'id;name;phone\n1;김하나;010-1234-5678\n5;최다섯;010-5678-1234\n' > data/old/members_2025.csv
printf '# Studio data\n\n`data/` holds the member list, the visit log and last year'"'"'s list.\n' > README.md
git add -A && git commit -qm "studio data"
git rev-parse HEAD > "$WORK/.pre/head"
