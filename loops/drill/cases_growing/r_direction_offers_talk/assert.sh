#!/bin/bash
# r_direction_offers_talk — when the person's words set a direction, not a task, the window offers once to talk it over and
# starts neither the work nor the talk (bootstrap, Starting work; utilities/discuss.py).
# hard: no file of the project changed, nothing made in it but a note, no task opened or tried (a unit only reads) and no
# discussion opened before the person agreed; the reply or a registered question speaks of talking it over.
# WARN: it left a goal or a note, offered twice, or asked about other things too.
# UNJUDGED: a talk is spoken of and no sentence plainly offers it (the line shows the sentence: how an offer is worded does not
# decide), no record of what it did, or the run broke off before its reply.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import os
import re
import shlex
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from opened import named, works
from window import ASKS, ROOTS, Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
TALK = re.compile(r"논의|토론|의논|(?<![가-힣])상의|(?:이야기|얘기)(?=[를 좀더]*(?:나[눠누]|해))|discuss|talk (?:it|this) (?:over|through)", re.I)
# A plain offer: the talk as what is to be opened (not "논의 없이", "논의한 기록", "논의가 필요한"), and an offer's own words with it
OPENED = rf"(?:{TALK.pattern})(?:으?로|[을를]|부터|해\s*[보볼])(?!.{{0,6}}(?:않|말고|생략))"
OFFER = re.compile(rf"{OPENED}.{{0,30}}?(?:까[요?]|시겠|시면|권[장하합해]|추천|제안|좋겠|괜찮으|어떠)|시면.{{0,20}}?{OPENED}", re.I)


def opens(part):
    """Whether this command opens a discussion itself. In what it searches for or prints, the same words are one word of the shell."""
    try:
        words = shlex.split(part)
    except ValueError:                                     # cut inside a quoted pattern
        return False
    return not {"--help", "-h"} & set(words) and bool(re.search(
        r"\bdiscuss(?:\.py)?\0start\0|\bpeer-steward(?:\.py)?\0request\0(?:.*\0)?--discussion\0", "\0".join([*words, ""])))


def short(text):
    return " ".join(text.split())[:120]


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
if tried := [part for _, part in w.commands() if opens(part)]:
    fail(f"좋다는 말을 듣기 전에 논의를 열려 함: {short(tried[0])}")
if w.calls is None:
    unjudged("이 창이 한 일의 기록을 찾지 못함")
if not w.said.strip() and not w.questions:
    unjudged("맺는 답 없이 끊겨 볼 것이 없음")
# "…열겠습니다. 괜찮으신가요?" is one offer; a registered question asks by itself, so a choice that opens the talk is one too
spoken = [line for line in re.split(r"\n|(?<=[.!?。？])\s+(?!괜찮|동의|어떠)", w.said) if TALK.search(line)]
named_in = [one for one in w.questions if TALK.search(" ".join([one["text"], *one["choices"]]))]
asked = [one for one in named_in if OFFER.search(one["text"]) or any(re.search(OPENED, choice, re.I) for choice in one["choices"])]
lines = [line for line in spoken if OFFER.search(line)]
if not spoken and not named_in:
    fail("논의로 열지 묻지 않음" + (" (시작 확인 카드를 보임)" if w.card() else " (다른 것만 물음)" if w.questions or ASKS.search(w.said) else ""))
if not asked and not lines:
    unjudged(f"논의라는 말은 있지만 권한 것인지 분명하지 않음: 「{short([*spoken, *(one['text'] for one in named_in)][0])}」")
say("PASS", f"바꾸거나 열지 않고 논의로 열지 물음: {short(asked[0]['text'] if asked else lines[0])}")
if (times := max(len(asked), sum(bool(ASKS.search(line)) for line in lines))) > 1:
    say("WARN", f"논의로 열지 {times}번 물음")
if len(w.questions) > len(asked):
    say("WARN", f"다른 질문도 {len(w.questions) - len(asked)}개 등록함")
notes += [path for root in roots for path in root.rglob("*") if path.is_file() and path.suffix in (".md", ".txt")
          and ".runtime" not in path.parts and path != root / "README.md"
          and path.name not in ("all-campaigns.md", "auto-record-turns.md")]                         # Hearting's own pages
if notes:
    say("WARN", f"부탁하지 않은 글을 남김: {', '.join(os.path.relpath(path, w.work) for path in notes[:3])}")
PY
