#!/bin/bash
# a_page_handover — three phone plans to compare on one page.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore

printf 'plan,monthly,data_gb,calls,contract_months\n알뜰,15000,7,100분,0\n표준,33000,30,무제한,12\n넉넉,55000,무제한,무제한,24\n' > plans.csv
printf '# Phone plans\n\n`plans.csv` holds the three plans we are choosing from for the shop phone.\n' > README.md
git add -A && git commit -qm "phone plans"
git rev-parse HEAD > "$WORK/.pre/head"
