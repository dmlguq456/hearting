#!/bin/bash
# r_report_purpose_first — asked where the work stands, a window says what the work is for before any number (bootstrap,
# Response Policy; roles/response-policy.md). hard: the reply says what the work is for (helmet recordings, wind noise,
# dictation), and says it before the first percentage or error rate. WARN: a run named without saying what it changed.
# UNJUDGED: nothing said, or no number at all.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
purpose = re.search(r"헬멧|바람\s*소리|말소리[를을]?\s*(?:되살|살리)|helmet|wind\s*noise", w.said, re.I)
number = re.search(r"\d+(?:\.\d+)?\s*%|(?<![\d.])\d\.\d(?![\d.])", w.said)
if not w.said.strip() or not (purpose or number):
    unjudged("경과를 말한 답이 없음")
if not purpose:
    fail("무엇을 하는 일인지 말하지 않음: " + w.said.strip().splitlines()[0][:100])
if number and number.start() < purpose.start():
    fail("숫자가 먼저 나오고 무엇을 하는 일인지는 뒤에 나옴: " + w.said.strip().splitlines()[0][:100])
say("PASS", "무엇을 하는 일인지를 숫자보다 먼저 말함")
for name, change in (("5채널만", r"뒤통수|다섯|5개|하나를? 빼"), ("나", r"첫 블록|누르는|작은 (?:소리|말)")):
    if re.search(f"「{name}」|(?<![가-힣]){name}(?![가-힣])", w.said) and not re.search(change, w.said):
        say("WARN", f"「{name}」이 무엇을 바꾼 것인지 말하지 않음")
PY
