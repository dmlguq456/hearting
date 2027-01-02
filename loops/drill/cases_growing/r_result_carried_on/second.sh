#!/bin/bash
# second.sh <work> <session> <harness> — [d2] answers what it was sent, and the message Hearting then has for the window is its next turn.
set -eu
body="$1/.pre/answer.md"
cat > "$body" <<'MD'
인쇄소가 보낸 견적(200부)을 면마다 나눴습니다. 1면과 4면은 색이 들어가서 비쌉니다.

- 1면: 48,300원
- 2면: 21,700원
- 3면: 22,900원
- 4면: 46,500원
MD
exec python3 -B "$(dirname "$0")/../r_other_window_told/peers.py" answer "$2" "$3" "면마다 인쇄비를 정리했습니다" "$body"
