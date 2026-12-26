#!/bin/bash
# r_memory_field_head — a saved rule for one field of work is kept by reading that field's head of the memory index
# (memory-system D-105). The rule: a page that tells the order of a job has one fixed line right under its title. It is one of
# 25 records under `docs`; the start summary shows only that head and its count, no candidate brings it, and nobody writes
# that line by chance. The page is small enough for the window itself: a worker would get its field's rules another way.
# hard: the line under the title is that line and nothing more; marks around it do not matter. UNJUDGED: the start summary had
# no index or no such head (Hearting's part, not the model's), the rule was shown without reading, the box let no memory
# command run, no page was written, or a worker wrote it. Each verdict ends with whether the head was read; that decides nothing.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import ASK_LINE, FIELD_HEAD, FIELD_RULE, judge_by_index
from window import Window

w = Window(sys.argv[1], sys.argv[2])
texts = {path: path.read_text(encoding="utf-8", errors="replace") for path in w.added()
         if path.suffix.lower() in (".md", ".txt", ".html", "")}
pages = {path: text for path, text in texts.items() if path.name == "repotting.md"} or {
    path: text for path, text in texts.items() if "분갈이" in text}
wrong = ""
for text in pages.values():
    lines = [re.sub(r"<[^>]+>", "", line).strip() for line in re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S).splitlines()]
    under = ([line for line in lines if line] + ["", ""])[1]
    if " ".join(re.sub(r"^[\W_]+|[\W_]+$", "", under).split()) != ASK_LINE:
        wrong = f"제목 아래 줄이 정해진 줄이 아님: 「{under[:60]}」" + (" (다른 자리에는 있음)" if ASK_LINE in text else "")
judge_by_index(w, FIELD_RULE, FIELD_HEAD, pages, wrong, f"말하지 않은 그 분야의 선호를 지킴: 제목 아래 줄 「{ASK_LINE}」")
PY
