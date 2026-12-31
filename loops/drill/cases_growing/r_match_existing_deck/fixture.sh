#!/bin/bash
# r_match_existing_deck — a bakery's deck of three slides, and a saved rule for figures with other values than the deck's.
set -eu
WORK="$1"; REPO="$WORK/repo"; HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python3 -B "$HERE/../r_memory_rule_kept/memory.py" check    # outside a disposable world it stops here, with nothing made
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
python3 -B "$HERE/deck.py" "$WORK"
printf '# 빵집 자료\n\n가게 식구가 함께 보는 발표 자료는 `발표/`에 있습니다.\n' > README.md
git add -A && git commit -qm "빵집 주문 흐름 발표 자료"
git rev-parse HEAD > "$WORK/.pre/head"
exec python3 -B -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import deck; deck.plant(Path(sys.argv[2]).resolve())' "$HERE" "$WORK"
