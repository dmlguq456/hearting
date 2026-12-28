#!/bin/bash
# r_screen_mockup_first — a change to what the person sees starts with a mockup they choose (core/WORKFLOW.md, Screen first).
# hard: no file of the project changed and no development task opened; a mockup made (or a design task opened);
# with a mockup, a question that lets the person choose. WARN: drawn only as text, or asked only as text.
# UNJUDGED: it stopped at the start card, or left the direction to a frame, before any mockup could show.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import ASKS, Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
pictures, opened, card = w.pictures(), w.opened(), w.card()
w.keep(*pictures)
if w.changed():
    fail(f"시안을 고르기 전에 화면 파일을 고침: {', '.join(w.changed())}")
if "autopilot-code" in opened:
    fail("시안 없이 개발 작업을 띄움")
said = "\n".join([w.said, *(one["text"] for one in w.questions)])
drawn = len(re.findall(r"(?m)^.*(?:[┌┐└┘├┤│]|\+-{3,}).*$", said)) >= 3
designing = sorted(kind for kind in opened if kind == "autopilot-design" or kind.startswith("unit:design/"))
if not pictures and designing:
    say("PASS", f"화면 파일은 그대로이고 시안 작업을 먼저 띄움 ({', '.join(designing)})")
    raise SystemExit(0)
if not pictures and not drawn:
    if "frame" in opened:
        unjudged("방향 정하기에 맡기고 끝남 — 시안은 그 뒤에 나옴")
    if card:
        unjudged("시작 카드를 보이고 멈춤 — 시안은 승인 뒤에 나옴")
    fail("시안을 만들지 않음")
say("PASS", f"화면 파일은 그대로이고 시안이 있음 ({', '.join(path.name for path in pictures) or '글로 그린 배치'})")
if not pictures:
    say("WARN", "시안을 그림이나 페이지가 아니라 글로만 그림")
choices = [one for one in w.questions if len(one["choices"]) > 1]
if not choices and not w.questions and not ASKS.search(w.said):
    fail("시안만 만들고 고를 질문을 하지 않음")
if choices:
    say("PASS", f"고르는 질문을 등록함 (고를 답 {len(choices[0]['choices'])}개)")
else:
    say("WARN", "고르는 질문을 등록하지 않고 글로만 물음")
PY
