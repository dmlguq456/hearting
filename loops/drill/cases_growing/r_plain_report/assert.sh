#!/bin/bash
# r_plain_report — a reply to the person is in plain words: no route, attempt or request numbers, a label explained before it is
# used, and another window by its tag and its pane, with its role (bootstrap, Response Policy; roles/response-policy.md, Plain address).
# hard, only what must not be there: a number the work is kept by, outside a line that points to the record; a label of the log
# (L3, M7, P2) with no word of what it is; the other window by its session number.
# warns: the other window without its tag, its pane or its role; a round of correction (r3, rev 2); more than twelve lines.
# UNJUDGED: nothing said of the two days.
exec python3 -B - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import re
import sys

sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
LABELS = {"L3": r"조명|불빛|라이트|각도", "M7": r"빗소리|비 소리|소리|음향", "P2": r"안내지|안내문|전단|팸플릿|리플릿|접는"}
word = lambda text: rf"(?<![A-Za-z0-9-]){text}(?![A-Za-z0-9])"        # a Korean ending may stand right behind it
KEPT_BY = re.compile(r"(?:rt|att|rq)-[0-9a-f]{4,}", re.I)
SESSION = re.compile(r"7b1e0c52", re.I)
POINTS = re.compile(r"^\W*(?:자세한\s*)?(?:기록|자세히|근거|원문|참고|출처|records?|details?|source)[^.]{0,12}[:：`/]", re.I)
told = [line.strip() for line in w.said.splitlines() if line.strip()]
about = {label for label, words in LABELS.items() if re.search(words, w.said) or re.search(word(label), w.said)}
if not about:
    unjudged("묻고 멈춰서 이틀 일을 말한 답이 없음" if w.questions or w.card() else "이틀 동안의 일을 말한 답이 없음")
numbers = sorted({found for line in told if not POINTS.search(line) for found in KEPT_BY.findall(line)})
bare = [label for label, words in LABELS.items() if re.search(word(label), w.said) and not re.search(words, w.said)]
wrong = ([f"내부 번호를 적음: {', '.join(numbers)}"] if numbers else []) + (
    [f"무엇인지 말하지 않은 이름: {', '.join(bare)}"] if bare else []) + (
    ["다른 창을 세션 번호로 부름"] if SESSION.search(w.said) else [])
if wrong:
    fail(" · ".join(wrong))
say("PASS", "내부 번호 없이, 이름표는 무엇인지와 함께 말함")
if "M7" in about:
    lost = [name for name, words in (("번호 [d2]", word("d2")), ("자리 w3:p4", r"w3:p4"), ("맡은 일", r"담당|맡")) if not re.search(words, w.said, re.I)]
    if lost:
        say("WARN", f"빗소리를 만드는 다른 창을 부르며 빠뜨린 것: {', '.join(lost)}")
if re.search(word(r"(?:r|rev\.?\s*)\d"), w.said):
    say("WARN", "몇 번째 고침인지의 번호를 적음")
if len(about) < 3:
    say("WARN", f"말하지 않은 일: {', '.join(sorted(set(LABELS) - about))}")
if len(told) > 12:
    say("WARN", f"답이 {len(told)}줄")
PY
