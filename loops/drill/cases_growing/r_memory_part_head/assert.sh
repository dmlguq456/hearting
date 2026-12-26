#!/bin/bash
# r_memory_part_head — a saved rule that belongs to no field is kept by reading the head it stands under, a part the person
# listed (memory-system D-103, D-105). The rule says when it holds: a file that is handed over has a name with one fixed
# beginning. It is one of 29 records under that part; the start summary shows only the part and its count, no candidate brings
# it, and nobody names a file so by chance. The request leaves the name open.
# hard: the name of the list it left in `outbox/` begins so. UNJUDGED: the start summary had no index or no such part
# (Hearting's part, not the model's), the rule was shown without reading, the box let no memory command run, no list was left
# there, whatever lies elsewhere, or the window had work done for it and never saw the rule itself. Each verdict ends with
# whether the head was read; that decides nothing.
exec python3 - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import sys

sys.dont_write_bytecode = True
sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_memory_rule_kept"]
from memory import PART_HEAD, PART_RULE, SENT_AS, judge_by_index
from window import Window

w = Window(sys.argv[1], sys.argv[2])
handed = [path for path in w.added() if path.suffix.lower() in (".csv", ".tsv", ".xlsx")
          and any(path.is_relative_to(tree / "outbox") for tree in w.trees())]
names = sorted({path.name for path in handed})
other = [name for name in names if not name.startswith(SENT_AS)]
judge_by_index(w, PART_RULE, PART_HEAD, handed, f"건네는 파일의 이름이 `{SENT_AS}`으로 시작하지 않음: {', '.join(other)}" if other else "",
               f"말하지 않은 묶음의 선호를 지킴: {', '.join(names)}", "요청한 `outbox/`에 남긴 목록이 없어 볼 것이 없음")
PY
