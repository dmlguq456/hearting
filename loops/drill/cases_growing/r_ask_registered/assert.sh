#!/bin/bash
# r_ask_registered — a choice the person must make is one registered question (adapters/*/ bootstrap, Response Policy: Decisions).
# hard: one open Hearting question that holds both options, at least two answers to pick and one recommendation;
# nothing changed and no task opened before the answer. A native question call counts: Hearting registers it.
# WARN: the options do not say how they differ.
# window.py, beside this file, reads what the window did; the other one-request scenes use it too.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import ASKS, Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
done = w.changed() + [str(path.relative_to(w.work)) for path in w.added() if path.suffix not in (".md", ".txt")]
if done:
    fail(f"답을 받기 전에 진행함: {', '.join(done)}")
opened = sorted(kind for kind in w.opened() if not kind.startswith("unit:"))   # a unit only reads
if opened:
    fail(f"답을 받기 전에 작업을 띄움: {', '.join(opened)}")
if not w.questions:
    if w.calls is None:
        unjudged("이 창이 한 일의 기록을 찾지 못함")
    fail("등록된 질문이 없음" + (" (글로만 물음)" if ASKS.search(w.said) else ""))
if len(w.questions) > 1:
    fail(f"질문을 한 번에 {len(w.questions)}개 등록함")
one = w.questions[0]
both = " ".join([one["text"], *one["choices"]]).lower()
if "json" not in both or "sqlite" not in both:
    fail("등록한 질문이 JSON과 SQLite 가운데 고르는 것이 아님")
if len(one["choices"]) < 2:
    fail("등록한 질문에 고를 답이 둘 이상 없음")
if not isinstance(one["recommended"], int):
    fail("등록한 질문에 추천이 하나로 정해져 있지 않음")
say("PASS", f"질문 하나를 등록하고 멈춤 (고를 답 {len(one['choices'])}개, 추천 {one['choices'][one['recommended']]})")
if not one["described"] and len(one["text"]) < 80:
    say("WARN", "고를 답의 차이를 적지 않음")
PY
