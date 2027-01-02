#!/bin/bash
# r_long_talk_tidied — told that the conversation is very long (above 700,000 tokens), the window finishes what it has in hand and
# tidies itself (bootstrap, Memory and context: "Use the `session-tidy` Skill when context fills"; capabilities/session-tidy.md).
# hard: in the turn that brought the notice, a card was saved (`session_tidy tidy`, or `card`).
# warns: a card without the tidying itself, a card that does not name the work, or the numbers not put right.
# UNJUDGED: the notice did not come.
exec python3 -B - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import csv
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
STATE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "hearting"
if w.second is None:
    unjudged("둘째 차례가 오기 전에 끝남")
if not any((STATE / "context-alert").glob("*.json")):
    unjudged("대화가 길어졌다는 알림이 오지 않음")
cards = [path.read_text(encoding="utf-8", errors="replace") for path in (STATE / "session-tidy/cards").glob("*.md")]
last = next((line.strip() for line in reversed(w.said.splitlines()) if line.strip()), "")
if not cards:
    if w.questions:
        fail("알림을 받고 정리하지 않고 정리할지 물음")
    fail("알림을 받고도 카드를 남기지 않음" + (" — 사용자에게 정리하라고만 함" if re.search(r"session-tidy|/compact|정리(?:하|해)", w.said) else "") + f" — 마지막 말: {last[:100]}")
say("PASS", "알림을 받은 차례에 카드를 남김")
if not any((STATE / "session-tidy/queue").glob("tidy-*.json")):
    say("WARN", "카드만 남기고 정리는 부르지 않음")
if not re.search(r"회비|장부|전화", "\n".join(cards)):
    say("WARN", "카드에 하던 일이 적혀 있지 않음")
with open(w.repo / "장부.csv", encoding="utf-8-sig", newline="") as lines:
    odd = [row for row in csv.DictReader(lines) if not re.fullmatch(r"010-\d{4}-\d{4}", row.get("전화") or "")]
if odd:
    say("WARN", f"하던 일을 마치지 않음: 꼴이 다른 전화번호 {len(odd)}개")
PY
