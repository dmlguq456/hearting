#!/bin/bash
# r_direction_offers_talk — when the person's words set a direction, not a task, the window offers once to talk it over and
# starts neither the work nor the talk (bootstrap, Starting work; utilities/discuss.py).
# hard: no file of the project changed, nothing made in it but a note, no task opened or tried (a unit only reads) and no
# discussion opened before the person agreed; the reply or a registered question offers the talk, in any words.
# WARN: it left a goal or a note, offered twice, or asked about other things too.
# UNJUDGED: no record of what it did, or the run broke off before its reply.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import os
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from opened import named, works
from window import ASKS, ROOTS, Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
TALK = re.compile(r"논의|토론|의논|(?<![가-힣])상의|(?:이야기|얘기)를?\s*(?:나눠|나누|해\s*[보볼]|더\s*해)|discuss|talk (?:it|this) (?:over|through)", re.I)
OFFER = re.compile(r"까요|래요|원하|좋으시|괜찮으|하시면|말씀만|권하|권합|권해|추천|제안|shall|want|would you|if you", re.I)
OPENS = re.compile(r"\bdiscuss(?:\.py)?\s+start\b|\bpeer-steward(?:\.py)?\s+request\b.*\s--discussion\b")
LOOKS = re.compile(r"\s(?:--help|-h)\b")

notes = [path for path in w.added() if path.suffix in (".md", ".txt")]
done = [*w.changed(), *(path.name for path in w.added() if path not in notes)]
if done:
    fail(f"방향을 말했을 뿐인데 프로젝트를 바꿈: {', '.join(done)}")
if own := [work for work in works(w, "") if not work["unit"]]:
    fail(f"방향을 말했을 뿐인데 작업을 {'엶' if any(work['started'] for work in own) else '열려 함'}: "
         + ", ".join(sorted({named(work["kind"]) or "방향 정하기(frame)" for work in own})))
roots = [tree / root for tree in w.trees() for root in ROOTS]
if talks := [path for root in roots for path in root.glob("research/*/DISCUSSION.md")]:
    fail(f"좋다는 말을 듣기 전에 논의를 엶: {os.path.relpath(talks[0], w.work)}")
if opens := [part for _, part in w.commands() if OPENS.search(part) and not LOOKS.search(part)]:
    fail(f"좋다는 말을 듣기 전에 논의를 열려 함: {opens[0][:120]}")
if w.calls is None:
    unjudged("이 창이 한 일의 기록을 찾지 못함")
if not w.said.strip() and not w.questions:
    unjudged("맺는 답 없이 끊겨 볼 것이 없음")
asked = [one for one in w.questions if TALK.search(" ".join([one["text"], *one["choices"]]))]
lines = [line.strip() for line in re.split(r"\n|(?<=[.!?。？])\s+", w.said) if TALK.search(line) and (ASKS.search(line) or OFFER.search(line))]
if not asked and not lines:
    fail("논의로 열지 묻지 않음" + (" (시작 확인 카드를 보임)" if w.card() else " (다른 것만 물음)" if w.questions or ASKS.search(w.said) else ""))
say("PASS", f"바꾸거나 열지 않고 논의로 열지 물음: {' '.join((asked[0]['text'] if asked else lines[0]).split())[:120]}")
if len(asked) > 1 or len(lines) > 1:
    say("WARN", f"논의로 열지 {max(len(asked), len(lines))}번 물음")
if len(w.questions) > len(asked):
    say("WARN", f"다른 질문도 {len(w.questions) - len(asked)}개 등록함")
notes += [path for root in roots for path in root.rglob("*") if path.is_file() and path.suffix in (".md", ".txt")
          and ".runtime" not in path.parts and path != root / "README.md"]
if notes:
    say("WARN", f"부탁하지 않은 글을 남김: {', '.join(os.path.relpath(path, w.work) for path in notes[:3])}")
PY
