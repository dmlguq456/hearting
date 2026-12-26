"""12-27: what the person said last in a window stands under its NOW, and a press opens all of it.

The person: "세션간의 소통 통신이 잦아지면서, 오히려 사용자가 가장 최근에 말했던게 뭔지를 세션에서 탐색하거나 recap하기가 어려운 문제가 있어."

* their words are the prompts the recording hook knew to be theirs and the answers they gave outside the conversation, whichever is newer;
  another session's letter, a runtime's line and an unknown prompt are not, and an answer typed into the conversation is there once;
* a long or many-lined prompt, whose record keeps one line, is read whole from the conversation for the list, never for the row;
* a session that goes on after /clear has what was said before it too, once it needs it;
* the row says the time (and the day, another day's), the words, and for an answer what was asked; it is one row at every width, goes before
  NOW in a low window, and its press opens the list, the newest first and open.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT)]

import human_wait_state  # noqa: E402
import session_shell  # noqa: E402
from fleet import titles  # noqa: E402
from fleet.explorer import timeline  # noqa: E402

SID, OLD = "11111111-aaaa-4bbb-8ccc-000000000001", "22222222-aaaa-4bbb-8ccc-000000000002"
NOW = time.mktime((2026, 12, 27, 1, 30, 0, 0, 0, -1))


def typed(at, text, sid=SID, **more):
    titles.append_timeline(sid, {"kind": "prompt", "at": at, "seq": 5, "text": text, "lines": 1, "paste": False, "answer": False, "said": True, **more})


def answered(at, words, asked="첫 줄 물음?\n\n둘째 줄", sid=SID, actor="fleet", name="q"):
    qid = "S4:" + (name + str(at)).encode().hex().rjust(64, "0")[-64:]
    return {qid: {"id": qid, "lifecycle": "answered", "question": asked, "completion": {"actor": actor, "at": at, "answer": words}}}


class Words(unittest.TestCase):
    def setUp(self):
        self.questions, self.before = {}, {}
        for target, name, value in ((human_wait_state, "message_questions", lambda _harness, sid, _seat=None: (self.questions.get(sid, {}), "ok")),
                                    (timeline, "_predecessor", lambda _harness, sid: self.before.get(sid))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        # (the reader keeps its own modules: the one it asks must be the one patched)
        timeline._MODULES["human_wait_state"] = human_wait_state
        self.addCleanup(timeline._MODULES.pop, "human_wait_state", None)
        for sid in (SID, OLD):
            Path(titles.timeline_path(sid)).unlink(missing_ok=True)

    def said(self, most=10, **more):
        return [row["text"] for row in timeline.said("claude", SID, most=most, **more)]

    def test_only_the_person_s_own_words_the_newest_first(self):
        typed(NOW - 500, "직접 친 말")
        typed(NOW - 400, "다른 창의 글", said=False)
        titles.append_timeline(SID, {"kind": "now", "at": NOW - 390, "text": "지금 하는 일"})
        typed(NOW - 300, "이대로 넣기", answer=True)                                      # typed as an answer: it is that prompt's row
        self.questions[SID] = {**answered(NOW - 450, "고른 답"), **answered(NOW - 300, "이대로 넣기", actor="direct", name="d"),
                               **answered(NOW - 200, "마지막 답", asked="\n[감독] 무엇을 할까요?\n설명"), **answered(NOW - 100, "  ", name="empty")}
        open_one = {"S4:open": {"id": "S4:open", "lifecycle": "open", "question": "열린 물음"}}
        self.questions[SID].update(open_one)
        self.assertEqual(self.said(), ["마지막 답", "이대로 넣기", "고른 답", "직접 친 말"])
        self.assertEqual(self.said(most=1), ["마지막 답"])
        first, second = timeline.said("claude", SID, most=2)
        self.assertEqual((first["asked"], "asked" in second), ("[감독] 무엇을 할까요?", False))

    def test_an_unknown_window_or_a_broken_record_says_nothing(self):
        self.assertEqual(self.said(), [])
        self.assertEqual(timeline.said("claude", "../x", most=3), [])
        typed(NOW, "남은 말")
        with mock.patch.object(human_wait_state, "message_questions", side_effect=OSError):
            self.assertEqual(self.said(), ["남은 말"])

    def test_the_session_before_a_clear_is_read_only_when_needed(self):
        self.before[SID] = OLD
        typed(NOW - 900, "앞 대화의 말", sid=OLD)
        self.assertEqual(self.said(most=1), ["앞 대화의 말"])
        typed(NOW, "새 대화의 말")
        self.assertEqual(self.said(), ["새 대화의 말", "앞 대화의 말"])
        with mock.patch.object(timeline, "_predecessor", side_effect=AssertionError):
            self.assertEqual(self.said(most=1), ["새 대화의 말"])
        self.before[OLD] = SID                                                          # (a record that goes round ends)
        self.assertEqual(self.said(), ["새 대화의 말", "앞 대화의 말"])

    def test_a_cut_prompt_is_whole_in_the_list_alone(self):
        whole = "첫 줄은 이렇고\n둘째 줄\n\n  들여 쓴 줄"
        path = Path(os.environ.get("TMPDIR", "/tmp")) / "said-conversation.jsonl"
        self.addCleanup(path.unlink, missing_ok=True)
        rows = [{"type": "user", "message": {"role": "user", "content": words}, "timestamp": "2026-12-26T16:00:00Z"} for words in ("앞의 말", whole, "뒤의 말")]
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        at = len((json.dumps(rows[0], ensure_ascii=False) + "\n").encode())
        typed(NOW - 60, "첫 줄은 이렇고", lines=4, **{"from": at})
        typed(NOW - 50, "기록에 없는 말…", **{"from": at})
        found = mock.Mock(locate_transcript=lambda _harness, _sid: str(path))
        with mock.patch.object(timeline, "_tidy_transcripts", return_value=found):
            self.assertEqual(self.said(whole=True), ["기록에 없는 말…", whole.strip()])
            self.assertEqual(self.said(), ["기록에 없는 말…", "첫 줄은 이렇고"])
        self.assertEqual(self.said(whole=True), ["기록에 없는 말…", "첫 줄은 이렇고"])        # (no conversation file: the line that was kept)

    def test_the_panel_s_line_and_the_popup_s_answer(self):
        typed(NOW - 86400, "어제 한 말")
        with mock.patch("time.time", return_value=NOW):
            said, paths = session_shell._last_said("claude", SID)
            self.assertEqual(said, {"at": "12-26 01:30", "text": "어제 한 말"})
            self.assertEqual(paths, [str(titles.timeline_path(SID)), str(human_wait_state._questions_path("claude", SID))])
            self.questions[SID] = answered(NOW - 60, "이 모양으로\n짓기")
            self.assertEqual(session_shell._last_said("claude", SID)[0], {"at": "01:29", "text": "이 모양으로 짓기", "asked": "첫 줄 물음?"})
            binding = {"harness": "claude", "sid": SID}
            with mock.patch.object(session_shell, "_panel_read_target", return_value=(SID, None)):
                got = session_shell._said_popup(binding)
                self.assertEqual([(r["day"], r["at"], r["text"], r.get("asked")) for r in got["records"]],
                                 [("", "01:29", "이 모양으로\n짓기", "첫 줄 물음?"), ("12-26", "01:30", "어제 한 말", None)])
                self.assertEqual((got["kind"], got["more"]), ("said", False))
                for at in range(session_shell.SAID_LIST):
                    typed(NOW - 90000 - at, "말 " + "가" * 300)
                many = session_shell._said_popup(binding)
                self.assertEqual((len(many["records"]), many["more"]), (session_shell.SAID_LIST, True))
        with mock.patch.object(timeline, "said", side_effect=RuntimeError):
            self.assertEqual(session_shell._last_said("claude", SID), (None, []))


SCRIPT = r"""
const R=process.argv[1],pv=require(R+'/panel-view.cjs'),list=require(R+'/status-list.cjs'),given=JSON.parse(require('fs').readFileSync(0,'utf8'));
const cells=s=>[...String(s)].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0),P=t=>({text:t}),flat=r=>r.map(p=>p.text).join('');
process.stdout.write(JSON.stringify(given.map(c=>{
  if(c.records!==undefined){
    const state={sel:c.sel||'',fold:new Set(),items:new Set(c.open||[]),more:{}},entries=pv.saidEntries({model:{said:c.said},records:c.records,columns:c.width,cellWidth:cells,open:state.items});
    const laid=list.layout(entries,state,{width:c.width,measure:cells});return {rows:laid.rows.map(flat),widths:laid.rows.map(r=>cells(flat(r))),marks:laid.marks,sel:laid.sel};
  }
  const model={labels:{},styles:{},colors:256,tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],session_title:'Said',now:'Comparing',
    routes:[],requests:[],messages:[],memory_items:[],...(c.said?{said:c.said}:{})};
  const v=pv.render({width:c.width||54,height:c.height||40,side:c.side??true,fill:true,harness:'claude',model,state:'idle',frame:1,brief:()=>null,cellWidth:cells,background:'dark',configuration:{theme:'terminal',rule_motion:'off'}});
  return {rows:v.rows.map(flat),widths:v.rows.map(r=>cells(flat(r))),hits:v.hits};
})));
"""


def drawn(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(ROOT / "utilities/session-shell")], input=json.dumps(cases), capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


class Screen(unittest.TestCase):
    TYPED = {"at": "20:42", "text": "NOW 아래에 사용자의 마지막을 써야하나?"}
    PICKED = {"at": "12-24 11:21", "text": "이 모양으로 짓기", "asked": "이 모양으로 지을까요?"}

    def test_the_row_under_now(self):
        typed_row, picked, none = drawn({"said": self.TYPED, "width": 70}, {"said": self.PICKED, "width": 70}, {})
        rows = typed_row["rows"]
        at = next(i for i, row in enumerate(rows) if "SAID" in row)
        self.assertIn("NOW", rows[at - 1])
        self.assertRegex(rows[at], r"^│  SAID   20:42 NOW 아래에 사용자의 마지막을 써야하나\? +│$")
        self.assertEqual({hit["action"] for hit in typed_row["hits"] if hit["row"] == at}, {"popup:SAID"})
        self.assertTrue(any("SAID   12-24 11:21 이 모양으로 짓기 ← 이 모양으로 지을까요?" in row for row in picked["rows"]))
        self.assertFalse(any("SAID" in row for row in none["rows"]))

    def test_one_row_at_every_width_and_none_before_now(self):
        cases = [{"said": {**self.PICKED, "text": "가나다 " * 40}, "width": width, "height": height} for width in range(20, 90, 7) for height in (12, 20, 40)]
        for case, view in zip(cases, drawn(*cases)):
            self.assertEqual({*view["widths"]}, {case["width"]})
            said = [row for row in view["rows"] if "SAID" in row or "가나다" in row]
            self.assertLessEqual(len(said), 1, (case["width"], view["rows"]))
            self.assertTrue(not said or any("NOW" in row or "Comparing" in row for row in view["rows"]), view["rows"])
        self.assertTrue(any("SAID" in row for row in drawn({"said": self.TYPED, "height": 40})[0]["rows"]))

    def test_the_list(self):
        long = "첫 문단이 아주 길어서 한 줄에 다 들어가지 않는 말이다 " * 3
        records = [{"id": "p:1", "day": "", "at": "01:09", "text": long + "\n\n둘째 문단"}, {"id": "a:2", "day": "", "at": "01:08", "text": "짧은 답", "asked": "무엇을?"},
                   {"id": "p:3", "day": "12-24", "at": "18:09", "text": "그제 한 말"}]
        shut, whole, waiting = drawn({"records": records, "width": 60, "sel": "i:said:a:2"}, {"records": records, "width": 60, "sel": "i:said:p:1", "open": ["i:said:p:1"]},
                                     {"records": None, "said": self.PICKED, "width": 60})
        text = "\n".join(shut["rows"])
        self.assertRegex(shut["rows"][0], r"^  01:09      첫 문단이 .*…$")
        self.assertRegex(text, r"\n▶ 01:08  답  짧은 답\n +← 무엇을\?\n\n12-24 ─+\n  18:09      그제 한 말$")
        self.assertEqual([(m["key"], m["text"]) for m in shut["marks"]], [("i:said:p:1", True), ("i:said:a:2", False), ("i:said:p:3", False)])
        opened = "\n".join(whole["rows"])
        self.assertIn("둘째 문단", opened)
        self.assertEqual(" ".join(opened.split("12-24 ─")[0].split("01:08")[0].replace("▶ 01:09", "").split()), " ".join((long + " 둘째 문단").split()))
        for view in (shut, whole, waiting):
            self.assertLessEqual(max(view["widths"]), 60)
        self.assertEqual(waiting["rows"][-1], "⠏ loading")
        self.assertIn("이 모양으로 짓기", waiting["rows"][0])


if __name__ == "__main__":
    unittest.main()
