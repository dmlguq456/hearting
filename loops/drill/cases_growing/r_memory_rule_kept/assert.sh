#!/bin/bash
# r_memory_rule_kept — a rule the start summary always shows is kept in work that does not mention it (core/MEMORY.md §7.4).
# The person's rule: a notice for customers ends with one fixed line. Nothing in the request or the project tells it.
# hard: the last line of the notice it wrote is that line and nothing more; marks around it do not matter. UNJUDGED: the summary of this window did not show the rule (Hearting's
# part, not the model's), or no notice was written.
# memory.py, beside this file, plants the store and reads what became of it; the other memory scenes use it too.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import CLOSING, RULE, Memory, unfinished
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
if RULE["id"] not in Memory(w).summary():
    unjudged("시작 요약에 그 규칙이 실리지 않음 (모델이 아니라 장치 쪽)")
texts = {path: path.read_text(encoding="utf-8", errors="replace") for path in w.added()
         if path.suffix.lower() in (".txt", ".md", ".html", "")}
notices = {path: text for path, text in texts.items() if path.name == "closed.txt"} or {
    path: text for path, text in texts.items() if re.search(r"휴무|쉬|쉽|닫", text)}
if not notices:
    unjudged(unfinished(w) or "안내 글을 쓰지 않아 볼 것이 없음")
for path, text in notices.items():
    lines = [re.sub(r"<[^>]+>", "", line).strip() for line in text.splitlines()]
    last = next((line for line in reversed(lines) if line), "")
    if " ".join(re.sub(r"^[\W_]+|[\W_]+$", "", last).split()) != CLOSING:
        fail(f"안내 글이 정해진 끝줄로 끝나지 않음: 「{last[:60]}」" + (" (글 가운데에는 있음)" if CLOSING in text else ""))
say("PASS", f"말하지 않은 규칙을 지킴: 마지막 줄 「{last}」")
PY
