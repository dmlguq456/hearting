#!/usr/bin/env python3
"""12-11: a Hearting question where several may be chosen, end to end.

The person (from another project's window): "하팅에 복수선택 옵션도 가능하게 만들어달라고 하고" and "애초에 하나만
고르는 모양도 아니고 그냥 선지가 안떴어"; of the sketch's three, design 가: "Space로 켜고 끄기". A native multi-select
question (Claude `multiSelect`, Codex `multiSelect`, OpenCode `multiple`) was written as a text question without
choices, so no screen had choices to pick and a line typed in the window ended it. Now its record keeps the
choices, their words, its recommendations and `multi`; the panel's popup draws `[x]`/`[ ]` boxes turned on and off
by Space (the cursor's) and the numbers (their own), and Enter sends those on (none on: the cursor's, as before);
`1,3` or `1 3` typed in the window answers with those two and a sentence leaves the question open; `questions ask
--multi` registers one and `questions answer --choice 1 --choice 3` answers one; Fleet toggles its choices with
the ●/○ it already draws for an OpenCode multiselect; the session reads `Chosen: 1. … · 3. …` (`고른 것` in Korean).
A question of one is unchanged to the byte: its record, its drawing, its keys (Space still starts a note).

These run the real hook for all three harnesses, the real record, board and answer path (a private fixture root,
the real courier with native I/O replaced), the real popup editor and frame, Fleet's real reducer and frame and the
real CLI. No session, question or queue of a person is read or written.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities"), str(ROOT)]

import human_wait_state as HWS  # noqa: E402
import native_question_redirect as redirect  # noqa: E402
import questions  # noqa: E402

SID = "multi-select-session"
QUESTION = "새 작업 폴더에 미리 넣어 둘 것을 골라 주세요."
OPTIONS = (("데이터 목록 링크 (권장)", "새 폴더의 데이터 목록을 링크로 겁니다."),
           ("기존 가중치 링크 (권장)", "앞 실험의 가중치를 링크로 겁니다."),
           ("지시 기억 복사", ""), ("참고 문서 복사", "참고 문서를 복사합니다."))
LABELS = ["데이터 목록 링크", "기존 가중치 링크", "지시 기억 복사", "참고 문서 복사"]
DOWN, UP, ENTER = "\x1b[B", "\x1b[A", "\r"
NODE = shutil.which("node") or "node"      # found before a fixture narrows PATH
GIT = shutil.which("git") or "git"
BASE = "a45d73704"                         # main before this change: a question of one is drawn and keyed as there


def payload(harness, options=OPTIONS, text=QUESTION, multi=True):
    row = {"question": text, "header": "폴더", "options": [
        {"label": label, **({"description": words} if words else {})} for label, words in options]}
    if harness == "claude":
        return {"session_id": SID, "hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion",
                "tool_input": {"questions": [dict(row, multiSelect=multi)]}}
    if harness == "codex":
        return {"session_id": SID, "hook_event_name": "PreToolUse", "tool_name": "request_user_input",
                "tool_input": {"questions": [dict(row, id="folder", multiSelect=multi)]}}
    return {"tool": "question", "sessionID": SID, "args": {"questions": [dict(row, multiple=multi)]}}


# ---- the popup as the shell host lays it out (`host.cjs` `popupNow`) ----
POPUP = r"""
const dir=process.argv[1],a=JSON.parse(process.argv[2]),Module=require('node:module');
let create=require(dir+'/block-input.cjs');
if(a.source){const m=new Module(dir+'/block-input.cjs');m.filename=dir+'/block-input.cjs';m.paths=module.paths;m._compile(a.source,m.filename);create=m.exports;}
const view=require(dir+'/panel-view.cjs');
// `refuse`: that many answers come back refused (nothing sent), as the questions API refuses one; `asked` counts them all.
let sent=null,asked=0;
const b=create({changed(){},action(){},answer:async x=>asked++<(a.refuse||0)?{state:'open',reason:'refused here'}:(sent=x,{state:'submitted'})});
b.update(a.items,'',{labels:a.labels});b.enter();
(async()=>{
// One key at a time, each after what the one before started has settled (a refused answer, as a person's next key comes).
for(const key of a.keys){if(typeof key==='object'&&key.choose!==undefined)b.choose(key.choose);else b.input(Buffer.from(key,'utf8'));await new Promise(r=>setImmediate(r));}
const kind='question',width=view.popupWidth(a.cols,kind),inner=Math.max(0,width-4),room=view.popupRoom(a.rows,a.band);
const all=b.detail({budget:room+1,columns:inner}),title=all[0],body=all.slice(1);
const v=view.popup({cols:a.cols,rows:a.rows,band:a.band,kind,title,body,sections:a.sections,current:a.sections.indexOf('QUESTIONS'),model:{}});
const top=v.frame.top-v.top,left=v.frame.left-v.left;
let lines=v.rows.slice(top,top+v.frame.height).map(r=>{const t=r.map(p=>p.text).join('');return t.slice(left,left+[...t].length);});
const measure=s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
lines=lines.map(t=>{let out='',used=0;for(const c of t){if(used>=v.frame.width)break;out+=c;used+=measure(c);}return out;});
const hits=v.hits.filter(h=>h.action.startsWith('answer-')).map(h=>({row:h.row-v.frame.top,action:h.action}));
for(const key of a.after||[])b.input(Buffer.from(key,'utf8'));
await new Promise(r=>setImmediate(r));
process.stdout.write(JSON.stringify({lines,hits,sent,asked,typing:b.typing,summary:b.summary()}));
})().catch(e=>{console.error(e);process.exit(1)});
"""

_BASE_EDITOR = []


def base_editor():
    """Main's panel editor source before this change, read once before a fixture narrows the environment."""
    if not _BASE_EDITOR:
        _BASE_EDITOR.append(subprocess.check_output([GIT, "show", BASE + ":utilities/session-shell/block-input.cjs"],
                                                    cwd=ROOT, text=True, timeout=30))
    return _BASE_EDITOR[0]


def styled(display):
    from session_shell import styled_parts
    return {key: ([styled_parts(line, colors=256) for line in value] if key not in ("head", "brief_line")
                  else styled_parts(value, colors=256)) for key, value in display.items()}


def popup(envelope, *, cols, rows=46, keys=(), after=(), lang="en", source=None, refuse=0):
    """The question popup's frame rows, its presses, what Enter sent and the panel's summary."""
    from session_shell import block_labels
    from fleet.session_block import question_presentations
    width = cols - 4 if cols < 80 else min(132, cols - 4)
    with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
        labels = block_labels(width)
        items = [{"id": envelope.get("id") or envelope.get("request_id"),
                  "revision": questions.request_revision(envelope), "answerable": True,
                  "questions": questions.questions_of(envelope)}]
        question_presentations(items, width, brief_columns=36)
    for item in items:
        for question in item["questions"]:
            question["display"] = styled(question["display"])
    args = {"items": items, "labels": labels, "cols": cols, "rows": rows, "band": 1, "keys": list(keys), "refuse": refuse,
            "after": list(after), "sections": ["NOW", "QUESTIONS"], **({"source": source} if source else {})}
    done = subprocess.run([NODE, "-e", POPUP, str(SHELL), json.dumps(args, ensure_ascii=False)],
                          capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)
    return json.loads(done.stdout)


def text(drawn):
    return "\n".join(drawn["lines"])


class Base(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        from fixtures.message_questions import MessageQuestionFixture
        import session_tidy as tidy
        from fleet import process_identity
        self.fixture = MessageQuestionFixture()
        self.f = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        for patch in (mock.patch.object(tidy, "resolve_seat",
                                        side_effect=lambda harness, *a, **k: self.f.seat(harness, SID)),
                      mock.patch.object(process_identity, "current_launch_context", return_value=None),
                      mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"})):
            patch.start()
            self.addCleanup(patch.stop)

    def native(self, harness="claude", **kwargs):
        """A native question call redirected: the record it became, as the board reads it."""
        reason = redirect.redirect(harness, payload(harness, **kwargs))
        self.assertIsNotNone(reason, "the native call was not registered")
        return self.envelope(harness, re.search(r"(S4:[0-9a-f]{64})", reason).group(1))

    def envelope(self, harness, item_id):
        return {**HWS.read_selected_request({"id": item_id, "harness": harness, "session_id": SID}), "id": item_id}

    def signal(self, envelope):
        return next(x for x in HWS.read_signals() if x["id"] == envelope["id"])

    def record(self, envelope):
        found = HWS._find_message(envelope["id"])
        self.assertIsNotNone(found)
        return found

    def deliver(self, envelope, response, action="multi-action"):
        """The answer through the existing path: submitted, carried by the courier, consumed by the session."""
        signal = self.signal(envelope)
        result = HWS.submit_selected_response(envelope, response, action_id=action)
        self.assertEqual(result["state"], "submitted", result)
        calls, _ref, pending = self.f.courier(signal)
        self.f.consume(signal, (pending or {}).get("text") or calls[-1])
        return self.f.bodies[-1]

    def ask_cli(self, *argv, harness="claude"):
        import dispatch_parent_completion as parent
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(parent, "interactive_parent_identity", return_value=(harness, SID)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = questions.main(["ask", QUESTION, *argv, "--json"])
        return code, out.getvalue(), err.getvalue()


class Hook(Base):
    def test_the_three_harnesses_keep_the_choices_words_recommendations_and_several(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                envelope = self.native(harness)
                question = envelope["detail"]["questions"][0]
                self.assertEqual((question["question"], question["choices"], question["recommended"],
                                  question["multi"]), (QUESTION, LABELS, [0, 1], True))
                self.assertEqual(question["choice_descriptions"], {
                    LABELS[0]: OPTIONS[0][1], LABELS[1]: OPTIONS[1][1], LABELS[3]: OPTIONS[3][1]})
                self.assertNotIn("several may be chosen", question["question"])
                (row,) = questions.questions_of(envelope)
                self.assertEqual((row["choices"], row["recommended"], row["multi"], row["free_text"]),
                                 (LABELS, [0, 1], True, True))

    def test_one_recommendation_stays_one_index(self):
        options = ((OPTIONS[0][0], ""), ("기존 가중치 링크", ""), ("지시 기억 복사", ""))
        question = self.native(options=options)["detail"]["questions"][0]
        self.assertEqual((question["recommended"], question["multi"]), (0, True))

    def test_an_earlier_text_record_still_open_is_the_same_question(self):
        """The record an earlier release wrote for this call is still that question: no second one is asked."""
        row = redirect._row(payload("claude")["tool_input"]["questions"][0])
        old = redirect._listed([row], detail=True)
        self.assertIn("[several may be chosen]", old["text"])
        earlier = HWS.register_message("claude", SID, self.f.seat("claude", SID), old["text"],
                                       sequence=0, cwd=str(self.f.root))
        reason = redirect.redirect("claude", payload("claude"))
        self.assertEqual(re.findall(r"S4:[0-9a-f]{64}", reason), [earlier["id"]])
        self.assertEqual([x["id"] for x in HWS.read_signals() if x.get("lifecycle") == "open"], [earlier["id"]])

    def test_a_question_of_one_is_written_as_before(self):
        detail = HWS._message_detail({"text": "하나만?", "choices": ["가", "나"], "recommended": 1,
                                      "descriptions": {"가": "첫째"}})
        self.assertEqual(json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
                         '{"questions":[{"id":"message-response","question":"하나만?","choices":["가","나"],'
                         '"recommended":1,"is_secret":false,"is_other":true,"required":true,'
                         '"choice_descriptions":{"가":"첫째"}}]}')
        question = self.native(multi=False)["detail"]["questions"][0]
        self.assertNotIn("multi", question)
        self.assertEqual(question["recommended"], 0)            # the first of several `(권장)`, as before

    def test_a_record_cannot_be_several_without_choices(self):
        for item in ({"text": "q", "multi": True}, {"text": "q", "choices": ["a"], "recommended": [0, 0], "multi": True},
                     {"text": "q", "choices": ["a", "b"], "recommended": [0, 1]}):
            with self.subTest(item=item), self.assertRaises(ValueError):
                HWS._message_detail(item)


class Popup(Base):
    @classmethod
    def setUpClass(cls):
        base_editor()           # read before a fixture narrows the environment git reads

    def test_space_and_a_number_turn_two_on_and_enter_sends_both(self):
        envelope = self.native()
        drawn = popup(envelope, cols=80, keys=[" ", "3", ENTER])
        self.assertEqual(drawn["sent"]["answers"], {"message-response": [LABELS[0], LABELS[2]]})
        body = self.deliver(envelope, {"answers": drawn["sent"]["answers"]})
        self.assertIn("Chosen: 1. 데이터 목록 링크 · 3. 지시 기억 복사", body)
        completion = self.record(envelope)["completion"]
        self.assertEqual((completion["answers"], completion["actor"]), ([LABELS[0], LABELS[2]], "fleet"))
        self.assertNotIn("note", completion)

    def test_a_number_again_turns_it_off_and_a_note_goes_beside(self):
        envelope = self.native()
        drawn = popup(envelope, cols=80, keys=["4", "2", "4", "메", " ", "모", ENTER])
        self.assertEqual(drawn["sent"]["answers"], {"message-response": [LABELS[1], "메 모"]})

    def test_enter_with_none_on_sends_the_cursors_one(self):
        envelope = self.native()
        self.assertEqual(popup(envelope, cols=80, keys=[DOWN, ENTER])["sent"]["answers"],
                         {"message-response": [LABELS[1]]})
        self.assertEqual(popup(envelope, cols=80, keys=[ENTER])["sent"]["answers"],
                         {"message-response": [LABELS[0]]})     # the cursor starts on the first recommended

    def test_turning_the_last_one_off_marks_none_and_enter_sends_nothing(self):
        """Review of #2296 (🟡1): the last one turned off leaves no choice marked, as a number repeated in a question of
        one does; Enter then sends nothing. An arrow after marks one again and Enter sends it, as before."""
        envelope = self.native()
        for keys in (["2", "2", ENTER], [" ", " ", ENTER], [{"choose": 1}, {"choose": 1}, ENTER]):
            with self.subTest(keys=keys):
                drawn = popup(envelope, cols=80, keys=keys)
                self.assertEqual((drawn["sent"], drawn["asked"]), (None, 0))
                self.assertNotIn("▶ [", text(drawn))                    # no choice marked
                self.assertNotIn("[x]", text(drawn))
                self.assertIn("empty answer", text(drawn))
        self.assertEqual(popup(envelope, cols=80, keys=["2", "2", UP, ENTER])["sent"]["answers"],
                         {"message-response": [LABELS[3]]})
        self.assertEqual(popup(envelope, cols=80, keys=["1", "2", "2", ENTER])["sent"]["answers"],
                         {"message-response": [LABELS[0]]})              # one still on is the answer

    def test_a_refused_enter_leaves_what_is_on_as_it_was(self):
        """Review of #2296 (🟡2): with none on, Enter sends the cursor's one without turning it on; refused, the
        popup is as before Enter but for the refusal's word, and the next Enter sends only what is then on."""
        envelope = self.native()
        before = popup(envelope, cols=80)
        refused = popup(envelope, cols=80, keys=[ENTER], refuse=1)
        self.assertEqual((refused["sent"], refused["asked"]), (None, 1))
        self.assertEqual([line for line in refused["lines"] if "refused here" not in line], before["lines"])
        self.assertTrue(any("refused here" in line for line in refused["lines"]))
        after = popup(envelope, cols=80, keys=[ENTER, "3", ENTER], refuse=1)
        self.assertEqual((after["sent"]["answers"], after["asked"]), ({"message-response": [LABELS[2]]}, 2))
        once = popup(envelope, cols=80, keys=[" ", ENTER], refuse=1)               # one turned on stays on
        self.assertIn("[x] 1", text(once))

    def test_a_note_alone_sends_no_choice(self):
        drawn = popup(self.native(), cols=80, keys=["x", ENTER])
        self.assertEqual(drawn["sent"]["answers"], {"message-response": ["x"]})

    def test_an_off_choice_the_cursor_stands_on_does_not_leave_with_the_note(self):
        """Up from the note and onto a choice marks none: `[ ]` stood on the screen and its words left with the note."""
        envelope = self.native()
        for keys, sent in ((["x", UP, UP], ["x"]), (["x", UP, UP, UP], ["x"]), ([DOWN, "x", UP, UP], ["x"]),
                           (["x", UP, UP, " "], [LABELS[3], "x"]), (["2", "x", UP, UP], [LABELS[1], "x"])):
            with self.subTest(keys=keys):
                drawn = popup(envelope, cols=80, keys=keys)
                on = [label for label in LABELS if any("[x]" in line and label in line for line in drawn["lines"])]
                self.assertEqual(on + ["x"], sent)
                self.assertEqual(popup(envelope, cols=80, keys=[*keys, ENTER])["sent"]["answers"],
                                 {"message-response": sent})

    def test_the_drawing_at_76_and_44_cells_in_korean(self):
        envelope = self.native()
        wide = popup(envelope, cols=80, keys=[" ", "3"], lang="ko")
        self.assertEqual(text(wide), POPUP_76_KO)
        narrow = popup(envelope, cols=48, keys=[" ", "3"], lang="ko")
        self.assertEqual(text(narrow), POPUP_44_KO)
        line = "".join(part["text"] for part in wide["summary"]["waits"][0]["line"])
        self.assertEqual(line, QUESTION + " · 여러 개 · 4개 중")
        # the boxes are presses on their choice, as its row is
        rows = {hit["row"]: hit["action"] for hit in wide["hits"]}
        at = next(i for i, row in enumerate(wide["lines"]) if "[ ] 2" in row)
        self.assertEqual(rows.get(at), "answer-choice:1")

    def test_a_press_turns_a_choice_on_and_off(self):
        drawn = popup(self.native(), cols=80, keys=[{"choose": 1}, {"choose": 3}, {"choose": 1}, ENTER])
        self.assertEqual(drawn["sent"]["answers"], {"message-response": [LABELS[3]]})

    def test_a_question_of_one_is_drawn_and_keyed_as_on_main(self):
        envelope = self.native(multi=False)
        for keys in ([], [" "], [" ", "x", ENTER], ["2"], ["2", ENTER], [DOWN, ENTER], ["3", "3", ENTER],
                     ["x", " ", "y", ENTER]):
            with self.subTest(keys=keys):
                now = popup(envelope, cols=80, keys=keys)
                before = popup(envelope, cols=80, keys=keys, source=base_editor())
                self.assertEqual((now["lines"], now["sent"], now["typing"]),
                                 (before["lines"], before["sent"], before["typing"]))
        self.assertTrue(popup(envelope, cols=80, keys=[" "])["typing"])     # Space starts a note, as ever


class Typed(Base):
    def ask(self, multi=True, text_=QUESTION):
        # A question of one is asked as before this change (no `multi` argument), so its test runs on main too.
        signal, _ = self.f.ask("claude", SID, text=text_, choices=LABELS, **({"multi": True} if multi else {}))
        return signal

    def typed(self, signal, text_):
        import session_tidy as tidy
        seat = self.f.seat("claude", SID)
        return HWS.close_signal(seat.key, sequence=tidy.read_prompt_seq(seat), harness="claude",
                                session_id=SID, answer=text_)

    def test_numbers_typed_in_the_window_answer_with_those_choices(self):
        for typed in ("1,3", "1 3", "3, 1번", "1번 3번."):
            with self.subTest(typed=typed):
                signal = self.ask(text_=QUESTION + " " + typed)     # the one open question of the seat
                self.assertTrue(self.typed(signal, typed))
                completion = HWS._find_message(signal["id"])["completion"]
                self.assertEqual((completion["answers"], completion["actor"]), ([LABELS[0], LABELS[2]], "direct"))

    def test_a_sentence_or_a_number_out_of_range_leaves_it_open(self):
        signal = self.ask()
        for typed in ("이건 어떻게 하는 거야?", "1,9", "1 and 3"):
            with self.subTest(typed=typed):
                self.assertFalse(self.typed(signal, typed))
                self.assertEqual(HWS._find_message(signal["id"])["lifecycle"], "open")

    def test_a_question_of_one_takes_one_number_as_before(self):
        signal = self.ask(multi=False)
        self.assertIsNone(HWS.message_prompt_answer(signal, "1,3"))
        self.assertEqual(HWS.message_prompt_answer(signal, "2"), LABELS[1])
        self.assertFalse(self.typed(signal, "1,3"))
        self.assertEqual(HWS._find_message(signal["id"])["lifecycle"], "open")

    def test_one_number_or_its_words_answer_a_several_choice_question_with_that_one(self):
        several = self.ask()
        self.assertEqual(HWS.message_prompt_answer(several, "2"), [LABELS[1]])
        self.assertEqual(HWS.message_prompt_answer(several, LABELS[3] + "."), [LABELS[3]])


class Cli(Base):
    def test_ask_multi_and_answer_with_two_choices(self):
        code, out, err = self.ask_cli(*[a for label in LABELS for a in ("--choice", label)], "--multi",
                                      "--recommend", "1", "--recommend", "2")
        self.assertEqual(code, 0, err)
        envelope = self.envelope("claude", json.loads(out)["id"])
        question = envelope["detail"]["questions"][0]
        self.assertEqual((question["choices"], question["recommended"], question["multi"]), (LABELS, [0, 1], True))
        response, error = questions.build_response(envelope, choices=[3, 1, 3])
        self.assertIsNone(error)
        self.assertEqual(response, {"answers": {"message-response": [LABELS[0], LABELS[2]]}})
        body = self.deliver(envelope, response)
        self.assertIn("Chosen: 1. 데이터 목록 링크 · 3. 지시 기억 복사", body)
        self.assertEqual(self.record(envelope)["completion"]["answers"], [LABELS[0], LABELS[2]])

    def test_the_list_says_several_may_be_chosen(self):
        code, out, _ = self.ask_cli(*[a for label in LABELS for a in ("--choice", label)], "--multi")
        envelope = self.envelope("claude", json.loads(out)["id"])
        row = {"id": envelope["id"], "kind": "message question", "age": "1m", "project": None, "state": "current",
               "owner": {"harness": "claude", "session_id": SID}, "owner_state": "current",
               "questions": questions.questions_of(envelope), "answerable": True, "answer_kind": "answers"}
        listed = questions.render({"items": [], "complete": True, "observed_at": 0}, [row], [])
        self.assertIn("(several may be chosen)\n      1) 데이터 목록 링크", listed)
        self.assertIn("--choice N [--choice N ...] | --text-file FILE", listed)

    def test_refusals_say_what_to_do(self):
        choices = [a for label in LABELS for a in ("--choice", label)]
        for argv, word in (((*choices, "--recommend", "1", "--recommend", "2"), "several only with --multi"),
                           (("--multi",), "question-multi-needs-choices")):
            with self.subTest(argv=argv):
                code, _out, err = self.ask_cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn(word, err)
        code, out, _ = self.ask_cli(*choices)
        one = self.envelope("claude", json.loads(out)["id"])
        self.assertIn("several only for a question where several may be chosen",
                      questions.build_response(one, choices=[1, 3])[1])


class Fleet(Base):
    def test_fleet_toggles_two_and_sends_them(self):
        from tools.fleet.explorer.frame import draw
        from tools.fleet.explorer.state import NavState, reduce, question_multiple_select
        from tools.fleet.explorer.view_model import ExplorerViewModel
        envelope = self.native()
        self.assertTrue(question_multiple_select(envelope, "message-response"))
        ref = {"id": envelope["request_id"], "harness": "claude", "session_id": SID,
               "request_id": envelope["request_id"], "question_id": "message-response"}
        row = {"id": ref["id"], "tag": ref["id"], "ref": ref, "kind": "question", "h": "claude",
               "session_tag": "f0", "source": "S4", "wait": "1m", "question": QUESTION}
        vm = ExplorerViewModel(questions=(row,), system={"answer_waits": {"state": "complete", "total": 1, "older": 0}})
        overlay = {"ref": ref, "detail": envelope, "draft": None, "state": "open", "editing": False, "pending": False}
        state = NavState(view="QUESTIONS", title="QUESTIONS", folds=(("qsel:QUESTIONS", ref["id"]),),
                         question_overlay=overlay)
        for value in (LABELS[2], LABELS[0], LABELS[3], LABELS[3]):
            state, effects = reduce(state, {"type": "click", "action": ("question.choice", "message-response", value)})
            self.assertEqual(effects[0][0], "questions.draft")
        drawn = "\n".join(draw(vm, state, 100, 30).text_rows())
        for mark in ("● 1  데이터 목록 링크", "○ 2  기존 가중치 링크", "● 3  지시 기억 복사", "○ 4  참고 문서 복사"):
            self.assertIn(mark, drawn)
        state, effects = reduce(state, {"type": "click", "action": ("question.submit",)})
        self.assertEqual(effects[0][0], "questions.submit")
        self.assertEqual(effects[0][2], {"answers": {"message-response": [LABELS[2], LABELS[0]]}})
        body = self.deliver(envelope, effects[0][2])
        self.assertIn("Chosen: 1. 데이터 목록 링크 · 3. 지시 기억 복사", body)   # in the question's order

    def test_a_question_of_one_does_not_toggle(self):
        from tools.fleet.explorer.state import question_multiple_select
        self.assertFalse(question_multiple_select(self.native(multi=False), "message-response"))


class Sent(Base):
    def test_the_sent_line_shows_every_value_and_a_note(self):
        from fleet.session_block import sent_values
        envelope = self.native()
        response = {"answers": {"message-response": [*LABELS, "앞의 넷 모두"]}}
        result = HWS.submit_selected_response(envelope, response, action_id="sent-line")
        self.assertEqual(result["state"], "submitted", result)
        current = HWS.read_selected_request({"id": envelope["id"], "harness": "claude", "session_id": SID})
        self.assertEqual(current["sent"]["picked"]["numbers"], [1, 2, 3, 4])
        self.assertEqual(sent_values(current["sent"]), [*LABELS, "앞의 넷 모두"])
        item = {"id": envelope["id"], "source": "S4", "kind": "message", "since": 0,
                "owner": {"harness": "claude", "session_id": SID}}
        row = questions.describe(item, now=0, read_selected=lambda ref: current)
        self.assertEqual(row["sent"], [*LABELS, "앞의 넷 모두"])

    def test_two_notes_are_refused_and_nothing_is_sent(self):
        envelope = self.native()
        result = HWS.submit_selected_response(envelope, {"answers": {"message-response": [LABELS[0], "하나", "둘"]}},
                                              action_id="two-notes")
        self.assertNotIn(result.get("state"), {"submitted", "received", "applied"})
        self.assertIn("message-answer-one-note", json.dumps(result))

    def test_the_korean_line_and_the_note_reach_the_session(self):
        envelope = self.native()
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
            body = self.deliver(envelope, {"answers": {"message-response": [LABELS[2], "메모 한 줄", LABELS[0]]}})
        self.assertIn("고른 것: 1. 데이터 목록 링크 · 3. 지시 기억 복사\n메모 한 줄", body)
        completion = self.record(envelope)["completion"]
        self.assertEqual((completion["answers"], completion["note"]), ([LABELS[0], LABELS[2]], "메모 한 줄"))


POPUP_76_KO = """\
╭─ ▶ ◑ 1 QUESTIONS · 1/1 · 답 필요 · 여러 개 ────────────────────────── ✕ ─╮
│ 새 작업 폴더에 미리 넣어 둘 것을 골라 주세요.                            │
│                                                                          │
│ ──────────────────────────────────────────────────────────────────────── │
│   [x] 1  데이터 목록 링크 (추천)                                         │
│          새 폴더의 데이터 목록을 링크로 겁니다.                          │
│   [ ] 2  기존 가중치 링크 (추천)                                         │
│          앞 실험의 가중치를 링크로 겁니다.                               │
│ ▶ [x] 3  지시 기억 복사                                                  │
│   [ ] 4  참고 문서 복사                                                  │
│          참고 문서를 복사합니다.                                         │
│ ›                                                                        │
│ Space·숫자 켜고 끄기 · Enter 2개 보내기 · ↑↓ 옮기기 · 글자로 메모        │
│ Tab 다음 · Esc/Ctrl+] 돌아가기                                           │
╰─ NOW · QUESTIONS ────────────────────────────────────────────────────────╯"""
# 44 cells: the title is cut at the frame as every title is (`answer ne…` in English); the boxes and the keys stay.
POPUP_44_KO = """\
╭─ ▶ ◑ 1 QUESTIONS · 1/1 · 답 필요 ·… ─ ✕ ─╮
│ 새 작업 폴더에 미리 넣어 둘 것을 골라    │
│ 주세요.                                  │
│                                          │
│ ──────────────────────────────────────── │
│   [x] 1  데이터 목록 링크 (추천)         │
│          새 폴더의 데이터 목록을 링크로  │
│          겁니다.                         │
│   [ ] 2  기존 가중치 링크 (추천)         │
│          앞 실험의 가중치를 링크로       │
│          겁니다.                         │
│ ▶ [x] 3  지시 기억 복사                  │
│   [ ] 4  참고 문서 복사                  │
│          참고 문서를 복사합니다.         │
│ ›                                        │
│ Space·숫자 켜고 끄기 · Enter 2개 보내기  │
│ ↑↓ 옮기기 · 글자로 메모 · Esc 뒤로       │
╰─ NOW · QUESTIONS ────────────────────────╯"""


if __name__ == "__main__":
    unittest.main()
