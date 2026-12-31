#!/usr/bin/env python3
"""12-22: one topic goes on through several discussions between sessions, and the person's words go into it as said (the person: "토론을 계속
하나로 이어가는 기능을 만들자. 내가 도중에 의견을 개진할수도 있잖아 이렇게. 주제는 어쨌든 하나인데", "1차 결론, 2차결론 이런식이어도 좋고").

1. the second round's opening carries the first's conclusion, what is disputed and open, and the words said since, by itself;
2. words said while a round runs use no turn and move no deadline, and both sessions' `show` has them by time;
3. whether the other session has them is its receipt's word, before and after; each saying is sent to it once, whenever it is read;
4. a round that ends at its deadline, by a cancel or a refusal is written so, with no conclusion made up, and words that never went out go on
   to the next round;
5. a discussion opened without a record becomes the first round, running or ended; one its opener did not name is none, whoever's record is open;
6. a document that cannot be written stops nothing of the discussion and is written later; one end settled twice is written once;
7. the words stand exactly as said, many lines, quotes and code marks too; what somebody else wrote in a round stays;
8. the panel: the topic's box alone in the opener's window (pictures 1 and 2), the receiving window as before, 40 to 80 cells;
9. the opened record (picture 4): newest first, past talk folded, and the document alone tells it on another server;
10. a record without rounds is drawn and read as before.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import contextlib
import importlib.util
import io
import json
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools"), str(ROOT / "utilities")]


def load(name):
    spec = importlib.util.spec_from_file_location("_rounds_1222_" + name, Path(__file__).with_name(name + ".test.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


requests, records = load("peer_request"), load("discussion_record_1222")
# The two sessions of the README demo world, so the panel's own projection draws what the commands wrote.
A, B = requests.A, requests.B = ("claude", "readme-claude-api"), ("codex", "readme-codex-api")
pr, pm, steward = requests.pr, requests.peer_message, requests.peer_steward
import peer_request_cmd as pc  # noqa: E402
import session_shell  # noqa: E402
from fleet import discussion_record as R  # noqa: E402

TAGS = {A[1]: "[83]", B[1]: "[c2]"}
NAS, GITHUB = "기록은 NAS에 두고 매일 백업한다", "기록은 GitHub, 큰 파일은 OneDrive"
SAID = "NAS는 곧 못 쓸 공간이야"


class Topic(requests.Fixture):
    def setUp(self):
        super().setUp()
        os.environ["FLEET_NOW_LANG"] = "ko"
        for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID"):
            os.environ.pop(name, None)
        self.patch(pm, "peer_alias", lambda h, s: TAGS.get(s, "[?]"))
        self.project = self.root / "project"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        os.environ["AGENT_ARTIFACT_ROOT"] = str(self.project / ".agent_reports")

    def discuss(self, *args, code=0, who=A, stdin=None):
        """`hearting run discuss` as a session runs it, through the fixture's carriers: its lines."""
        import discuss
        self.caller = who
        out, here = io.StringIO(), os.getcwd()
        name = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID"}[who[0]]
        with mock.patch.dict(os.environ, {name: who[1]}), mock.patch.dict(sys.modules, {"peer_steward_discuss": steward}), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin or "")), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            os.chdir(self.project)
            try:
                done = discuss.main(list(args))
            except SystemExit as exc:
                done = exc.code if isinstance(exc.code, int) else 1
            finally:
                os.chdir(here)
        self.assertEqual(done, code, out.getvalue())
        lines = out.getvalue().splitlines()
        if code != 2 and lines:
            self.assertEqual([line.startswith("다음: ") for line in lines if line.startswith("다음: ")], [True], lines)
            self.assertTrue(lines[-1].startswith("다음: "), lines)
        return lines

    def cli(self, who, *argv):
        self.caller = who
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            done = steward.main(argv)
        return done, out.getvalue()

    def record_path(self):
        found, = self.project.glob(".agent_reports/research/*/DISCUSSION.md")
        return found

    def text(self):
        return self.record_path().read_text(encoding="utf-8")

    def rounds(self):
        return R.load(str(self.record_path()))["rounds"]

    def opened(self, *args, who=A):
        lines = self.discuss("round", *args, who=who)
        return re.search(r"rq-[0-9a-f]{6}", lines[0])[0]

    def opening(self, rq):
        return pm.read_peer_payload(pr.load(rq)["revisions"][0]["transfer_ref"])["body"]

    def receive(self, rq):
        self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["transfer_ref"], B))

    def partial(self, rq, result="기록은 작아서 GitHub로 충분합니다", remaining=""):
        self.receive(rq)
        done, out = self.report(B, rq, rev=1, partial=True, result=result, remaining=remaining)
        self.assertEqual(done, 0, out)
        self.assertTrue(self.ack(pr.load(rq)["reports"][-1]["transfer_ref"], A))

    def final(self, rq, result, remaining="", artifact=""):
        done, out = self.report(B, rq, rev=1, result=result, remaining=remaining, artifact=artifact)
        self.assertEqual(done, 0, out)

    def first(self, **kwargs):
        """The topic with its first round concluded."""
        self.discuss("start", "산출물을 어디에 남길까", "--said", "어디에 두면 좋을까?")
        self.discuss("add", "decided", "큰 원자료는 기록과 따로 둔다", "--said", "원자료는 따로지")
        self.discuss("add", "open", "그림도 GitHub에 둘지")
        rq = self.opened("bee", "산출물을 어디에 두는 것이 좋습니까?")
        self.receive(rq)
        self.final(rq, NAS, **kwargs)
        return rq


class Rounds(Topic):
    def test_1_the_second_round_carries_what_the_first_came_to_and_the_words(self):
        first = self.first(remaining="백업 주기", artifact="notes/storage.md")
        body = self.opening(first)
        for words in ("산출물을 어디에 두는 것이 좋습니까?", "주제: 산출물을 어디에 남길까 (이번이 1차)", '"어디에 두면 좋을까?"',
                      '- 큰 원자료는 기록과 따로 둔다 "원자료는 따로지"', "- 그림도 GitHub에 둘지"):
            self.assertIn(words, body)
        one, = self.rounds()
        self.assertEqual((one["n"], one["request"], one["who"], one["result"], one["dissent"]), (1, first, ["83", "c2"], NAS, "백업 주기"))
        self.assertIn("notes/storage.md", one["basis"])
        self.assertEqual([step.split(" ", 1)[1] for step in one["steps"]],
                         ["[83] 여는 글 · 산출물을 어디에 두는 것이 좋습니까?", "[c2] 최종 답 · " + NAS])
        self.assertIn("discussion: open\n", self.text())
        # The person says something: kept as said, and nothing opens by itself.
        before = pr._record_ids()
        said = self.discuss("say", SAID)
        self.assertEqual(said[0], "말씀을 그대로 적었습니다. 2차를 열 때 함께 전합니다")
        self.assertIn('hearting run discuss round codex:%s "<물을 것>"' % B[1], said[-1])
        self.assertEqual(pr._record_ids(), before)
        lines = self.discuss("round", "bee", "1차 결론과 위 말씀을 놓고 다시 봅시다")
        second = re.search(r"rq-[0-9a-f]{6}", lines[0])[0]
        self.assertEqual(lines[0], "2차를 열었습니다: " + second)
        self.assertEqual(lines[1], "저절로 함께 보낸 것: 앞 회차 1 · 이견 1 · 열린 것 1 · 사용자 말씀 1")
        self.assertIn("show " + second, lines[-1])
        body = self.opening(second)
        self.assertTrue(body.startswith("1차 결론과 위 말씀을 놓고 다시 봅시다\n"), body)
        for words in ("(이번이 2차)", "1차 결론: " + NAS, "이견:\n- 백업 주기", "열린 것:\n- 그림도 GitHub에 둘지", '"%s"' % SAID):
            self.assertIn(words, body)
        self.assertNotIn("어디에 두면 좋을까?", body, "the words the first round carried are not sent again")
        self.assertEqual(pr.load(second)["title"], "산출물을 어디에 남길까 · 2차")
        self.receive(second)
        self.final(second, GITHUB, remaining="그림도 GitHub에 둘지")
        self.assertIn("다음: 2차에서 나온 것을 사용자에게", self.show(A, second)[1].splitlines()[-1])
        self.assertNotIn("다음: ", self.show(B, second)[1])
        one, two = self.rounds()
        self.assertEqual((one["result"], two["result"], two["dissent"]), (NAS, GITHUB, "그림도 GitHub에 둘지"))
        self.assertEqual([word["text"] for word in two["said"]], [SAID])
        self.assertEqual(re.findall(r"^## (.*)$", self.text(), re.M),
                         ["2차 · " + second, "1차 · " + first, "정해진 것", "열린 것"], "the newest first, the record's own parts under them")
        self.assertIn("이어서 말씀하시면", self.discuss()[-1])

    def test_1_a_round_needs_something_to_ask_and_none_opens_beside_another(self):
        self.discuss("start", "주제")
        self.discuss("round", "bee", code=2)
        rq = self.opened("bee", "어떻습니까?")
        before = pr._record_ids()
        self.assertEqual(self.discuss("round", "bee", "하나 더", code=1)[0], "1차가 아직 돌고 있습니다: " + rq)
        self.assertEqual(pr._record_ids(), before)
        self.receive(rq)
        self.final(rq, "그렇게 합니다")
        # (with a conclusion to go on from, the question may be left to the record)
        self.assertTrue(self.opening(self.opened("bee")).startswith("앞에서 나온 것과 아래 말씀을 놓고 다시 봅시다."))

    def test_1_an_address_nobody_has_opens_nothing(self):
        self.discuss("start", "주제")
        self.discuss("say", SAID)
        lines = self.discuss("round", "nobody", "어떻습니까?", code=5)
        self.assertIn("target-not-found", lines[0])
        self.assertEqual([(one["request"], [word["text"] for word in one["said"]]) for one in self.rounds()], [(None, [SAID])])

    def test_2_words_take_no_turn_and_both_read_them_by_time(self):
        self.first()
        rq = self.opened("bee", "다시 봅시다")
        self.receive(rq)
        before = pr.load(rq)
        self.discuss("say", SAID)
        self.discuss("say", "큰 파일은 다른 데 둬도 돼")
        record = pr.load(rq)
        self.assertEqual({key: record[key] for key in ("state", "discussion_deadline", "reports", "revisions")},
                         {key: before[key] for key in ("state", "discussion_deadline", "reports", "revisions")})
        self.assertEqual(self.discuss("say", "큰 파일은 다른 데 둬도 돼")[0], "말씀을 2차에 넣었습니다 · [c2] 전달됨")
        self.assertEqual(len(pr.load(rq)["said"]), 2, "a command run twice is one saying")
        # Every turn of the discussion is still there to take.
        self.partial(rq)
        self.discuss("say", "그림은 어떻게 하지?")
        self.assertEqual(self.request(A, rq, "그림은요?")[0], 0)
        self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["followups"][0], B))
        self.final(rq, GITHUB)
        for who in (A, B):
            done, shown = self.show(who, rq)
            self.assertEqual(done, 0, shown)
            at = [shown.index(words) for words in ("--- revision 1 ", SAID, "큰 파일은 다른", "--- report 1 ", "그림은 어떻게 하지?",
                                                   "--- followup 1 ", "--- report 2 ")]
            self.assertEqual(at, sorted(at), shown)
        self.assertEqual([word["text"] for word in self.rounds()[1]["said"]], [SAID, "큰 파일은 다른 데 둬도 돼", "그림은 어떻게 하지?"],
                         "in the other session's own queue: read there, not sent again")
        self.assertNotIn(SAID, self.opening(self.opened("bee", "한 번 더")))

    def test_3_received_is_the_receipts_word(self):
        self.first()
        rq = self.opened("bee", "다시 봅시다")
        self.receive(rq)
        self.assertEqual(self.discuss("say", SAID)[0], "말씀을 2차에 넣었습니다 · [c2] 전달됨")
        ref = pr.load(rq)["said"][0]["transfer_ref"]
        self.assertIn("said=1", self.show(A, rq)[1])
        self.assertIn("delivery=전달됨", self.show(A, rq)[1].split("said=1")[1].splitlines()[0])
        row = pm._read_pending(ref)
        self.assertIn("[요청 말씀 %s]" % rq, row["text"])
        self.assertIn("「%s」" % SAID, row["text"])
        guidance = pm.receiver_guidance(row["text"], {"harness": B[0], "session_id": B[1]})
        self.assertIn("턴을 쓰지 않고", guidance)
        self.assertIn("어떤 작업이나 release도 승인하지 않습니다", guidance)
        self.assertNotIn("report", guidance)
        self.assertNotIn("보고", guidance)
        self.assertEqual(pr.message_kind(row["text"]), ("notice", True))
        self.assertTrue(self.ack(ref, B))
        self.assertEqual(self.discuss("say", SAID)[0], "말씀을 2차에 넣었습니다 · 둘 다 받음 ✓")
        self.assertIn("delivery=보임", self.show(A, rq)[1].split("said=1")[1].splitlines()[0])
        self.partial(rq)
        self.final_after_followup(rq)
        self.assertEqual([word["text"] for word in self.rounds()[1]["said"]], [SAID])

    def test_3_each_saying_goes_to_the_other_session_once(self):
        self.first()
        rq = self.opened("bee", "다시 봅시다")
        self.receive(rq)
        self.hold = True                                # (still here when the round ends: being handed over at that very moment)
        self.discuss("say", SAID)
        self.hold = False
        self.final(rq, GITHUB)
        ref = pr.load(rq)["said"][0]["transfer_ref"]
        self.assertEqual([(one["n"], one["request"], [word["text"] for word in one["said"]]) for one in self.rounds() if one["n"] > 1],
                         [(2, rq, []), (3, None, [SAID])])
        with pm.pending_lock(ref):
            pm._save_pending(dict(pm._read_pending(ref), state="queued"))
        body = self.opening(self.opened("bee", "한 번 더"))
        self.assertNotIn(SAID, body, "its letter did go: the next opening does not carry it a second time")
        self.assertEqual([(one["n"], [word["text"] for word in one["said"]]) for one in self.rounds() if one["n"] > 1], [(2, [SAID]), (3, [])])
        # Its delivery row is not kept for ever: what was found gone stays gone.
        with mock.patch.object(pm, "_read_pending", return_value=None):
            pr.mark_topic(rq, noted=None)
            self.discuss()
        self.assertEqual([(one["n"], [word["text"] for word in one["said"]]) for one in self.rounds() if one["n"] > 1], [(2, [SAID]), (3, [])])

    def test_3_an_older_release_leaves_the_letter_alone(self):
        self.first()
        rq = self.opened("bee", "다시 봅시다")
        self.discuss("say", SAID)
        ref = pr.load(rq)["said"][0]["transfer_ref"]
        # (v4.128's roles: a letter sealed under another one is moved to `quarantine` by any send of a process still on it)
        self.assertIn(pm._read_transfer_record(ref)["request"]["role"], ("request", "followup", "report", "late-report", "cancel"))
        self.assertTrue(pr.is_said(rq, ref))
        self.assertFalse(pr.is_said(rq, pr.load(rq)["revisions"][0]["transfer_ref"]))

    def test_3_a_command_stopped_before_it_sent_is_sent_when_said_again(self):
        self.first()
        rq = self.opened("bee", "다시 봅시다")
        with mock.patch.object(pc, "_send", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.discuss("say", SAID)
        self.assertEqual(pr.load(rq).get("said"), None)
        sent = len(self.sent)
        self.assertEqual(self.discuss("say", SAID)[0], "말씀을 2차에 넣었습니다 · [c2] 전달됨")
        record = pr.load(rq)
        self.assertEqual((len(self.sent) - sent, [word["text"] for word in record["said"]], record["sending"]), (1, [SAID], []))

    def final_after_followup(self, rq):
        self.assertEqual(self.request(A, rq, "더 있습니까?")[0], 0)
        self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["followups"][0], B))
        self.final(rq, GITHUB)

    def test_4_a_deadline_a_cancel_and_a_refusal_are_no_conclusion(self):
        self.discuss("start", "주제")
        rq = self.opened("bee", "어떻습니까?")
        self.partial(rq, remaining="비용")
        self.hold = True                                # (not handed over before the end, nor is the next opening)
        self.discuss("say", SAID)
        pr.maintain(pr.load(rq)["discussion_deadline"])
        self.assertEqual(pr.load(rq)["state"], "cancelled")
        one, waiting = self.rounds()
        self.assertEqual((one["result"], one["unsettled"], one["dissent"]), ("", "마감이 지남", "비용"))
        self.assertIn("[c2] 일부 답 · 기록은 작아서 GitHub로 충분합니다", one["steps"][1])
        self.assertEqual((one["said"], waiting["n"], waiting["request"], [word["text"] for word in waiting["said"]]), ([], 2, None, [SAID]))
        self.assertTrue(pm._request_withdrawn(pm._read_pending(pr.load(rq)["said"][0]["transfer_ref"])))
        second = self.opened("bee", "이어서 봅시다")
        body = self.opening(second)
        self.assertIn("1차: 결론 없이 끝남 · 마감이 지남\n- ", body)
        self.assertIn('"%s"' % SAID, body)
        self.assertEqual(self.cli(A, "request", second, "--cancel", "--reason", "다르게 봄")[0], 0)
        self.assertEqual([(one["n"], one["unsettled"]) for one in self.rounds() if one["request"]], [(1, "마감이 지남"), (2, "취소됨: 다르게 봄")])
        self.assertEqual([word["text"] for word in self.rounds()[-1]["said"]], [SAID], "the opening never arrived: its words wait again")
        self.hold = False
        third = self.opened("bee", "한 번 더")
        self.receive(third)
        self.assertEqual(self.report(B, third, rev=1, reject="지금은 못 봅니다")[0], 0)
        last = self.rounds()[-1]
        self.assertEqual((last["n"], last["result"], last["unsettled"], len(last["said"])), (3, "", "거절: 지금은 못 봅니다", 1))
        self.assertNotIn("- 결론:", self.text())

    def test_4_a_new_revision_ends_the_round(self):
        self.discuss("start", "주제")
        rq = self.opened("bee", "어떻습니까?")
        self.assertEqual(self.request(A, rq, "다른 일", rev="v2")[0], 0)
        self.assertEqual(self.rounds()[0]["unsettled"], "다른 요청으로 바뀜")
        self.assertIn("2차를 열 때", self.discuss("say", SAID)[0])

    def test_5_a_discussion_opened_by_a_request_begins_the_record(self):
        done, out = self.cli(A, "request", "bee", "산출물을 어디에 두는 것이 좋습니까?", "--discussion", "--title", "산출물을 어디에 남길까")
        self.assertEqual(done, 0, out)
        rq, lines = pc._field(out, "request"), out.splitlines()
        self.assertEqual(lines[1:4], ["논의 기록을 열었습니다", "%s를 이 주제의 1차로 이었습니다" % rq, "기록: %s" % self.record_path()])
        self.assertTrue(lines[-1].startswith("다음: 상대의 답이 오면 1차를"), lines)
        self.assertIn("hearting run discuss say", lines[-1])
        found = R.mine(*A)
        self.assertEqual((found["title"], [(one["n"], one["request"]) for one in found["rounds"]]), ("산출물을 어디에 남길까", [(1, rq)]))
        # Begun again by hand, the open one is named with its running round's next step.
        self.assertIn("상대의 답이 오면 1차를", self.discuss("start", "다른 제목", "--round", rq, code=1)[-1])
        # The work tab's box is there, and what the person says goes into the round that runs.
        box = R.box(*A, time.time(), session_shell._topic_rounds(*self.panel_reads()))[0]
        self.assertEqual((box["title"], box["rounds"]), ("산출물을 어디에 남길까", [rq]))
        self.receive(rq)
        self.assertIn("말씀을 1차에 넣었습니다 · [c2] 전달됨", self.discuss("say", SAID))
        self.final(rq, NAS)
        self.discuss()
        self.assertEqual(R.mine(*A)["rounds"][0]["result"], NAS)

    def test_5_a_discussion_between_three_begins_it_too(self):
        done, out = self.cli(A, "request", "bee", "어디에 두면 좋습니까?", "--discuss-with", "cee")
        self.assertEqual(done, 0, out)
        found = R.mine(*A)
        self.assertEqual([one["n"] for one in found["rounds"]], [1])
        self.assertIn(found["rounds"][0]["request"], out.splitlines()[0])

    def test_5_what_keeps_a_request_from_beginning_a_record(self):
        # A worker has no person, and a record that cannot be written leaves the discussion as it was sent.
        with mock.patch.dict(os.environ, {"AGENT_SESSION_ROLE": "worker"}):
            done, out = self.cli(A, "request", "bee", "첫째", "--discussion")
        self.assertEqual((done, R.mine(*A)), (0, None), out)
        with mock.patch.object(R, "_write", side_effect=OSError(28, "No space left on device")):
            done, out = self.cli(A, "request", "bee", "둘째", "--discussion")
        self.assertEqual((done, R.mine(*A)), (0, None), out)
        self.assertIsNotNone(pr.load(pc._field(out, "request")))
        # An ordinary request begins none.
        done, out = self.cli(A, "request", "bee", "셋째")
        self.assertEqual((done, R.mine(*A), list(self.project.glob(".agent_reports/research/*"))), (0, None, []), out)

    def test_5_a_discussion_without_a_record_becomes_the_first_round(self):
        import discuss
        self.patch(discuss, "keep", lambda *_a: False)          # (one opened before a request began the record by itself)
        for running in (True, False):
            with self.subTest(running=running):
                done, out = self.cli(A, "request", "bee", "산출물을 어디에 두는 것이 좋습니까?", "--discussion")
                self.assertEqual(done, 0, out)
                rq = pc._field(out, "request")
                self.receive(rq)
                if not running:
                    self.final(rq, NAS)
                lines = self.discuss("start", "주제 %s" % running, "--round", rq, "--said", SAID)
                self.assertIn("%s를 이 주제의 1차로 이었습니다" % rq, lines)
                found = R.mine(*A)
                self.assertEqual((found["rounds"][0]["n"], found["rounds"][0]["request"]), (1, rq))
                if running:
                    self.assertIn("말씀을 1차에 넣었습니다 · [c2] 전달됨", lines)
                    self.assertEqual([word["text"] for word in pr.load(rq)["said"]], [SAID])
                    self.final(rq, NAS)
                else:
                    self.assertEqual(found["rounds"][0]["result"], NAS)
                    self.assertEqual((found["rounds"][1]["request"], found["rounds"][1]["said"][0]["text"]), (None, SAID))
                self.discuss("end")

    def test_5_only_what_its_opener_named(self):
        self.discuss("start", "주제")
        done, out = self.cli(A, "request", "bee", "다른 이야기", "--discussion")
        other = pc._field(out, "request")
        self.assertEqual(out.splitlines()[-1], "다음: 이 토론이 「주제」의 한 회차라면: hearting run discuss round " + other)
        self.receive(other)
        self.final(other, "상관없는 결론")
        self.discuss()
        self.assertEqual(self.rounds(), [])
        self.assertNotIn("상관없는", self.text())
        self.assertNotIn("topic", pr.load(other))
        # The receiving session cannot take it, an ordinary request is none, and an unknown one is said so.
        self.discuss("start", "받는 쪽", who=B)
        self.assertIn("not-the-opener", self.discuss("round", other, who=B, code=1)[0])
        plain = self.new_request()[0]
        for rq, why in ((plain, "not-a-discussion"), ("rq-000000", "request-unknown")):
            self.assertIn(why, self.discuss("round", rq, code=1)[0])
        # Named afterwards, it is.
        self.assertEqual(self.discuss("round", other)[0], "%s를 이 주제의 1차로 이었습니다" % other)
        self.assertEqual(R.mine(*A)["rounds"][0]["result"], "상관없는 결론")

    def test_6_a_document_that_cannot_be_written(self):
        self.first()
        whole, write = self.text(), R._write

        def full(path, *args, **kwargs):
            if path.endswith(R.NAME):
                raise OSError(28, "No space left on device")
            return write(path, *args, **kwargs)
        with mock.patch.object(R, "_write", full):
            lines = self.discuss("round", "bee", "다시 봅시다")
            rq = re.search(r"rq-[0-9a-f]{6}", lines[0])[0]
            self.assertTrue(any("지금 쓰지 못했습니다" in line for line in lines), lines)
            self.receive(rq)
            self.assertIn("지금 쓰지 못했습니다", self.discuss("say", SAID)[1])
            self.assertTrue(self.ack(pr.load(rq)["said"][0]["transfer_ref"], B))
            self.final(rq, GITHUB)
            self.assertEqual(pr.load(rq)["state"], "final", "the discussion ends all the same")
            pr.maintain()
            box = R.box(*A, time.time(), session_shell._topic_rounds(*self.panel_reads()))[0]
            self.assertEqual(box["note"], "2차 결론", "this session's panel tells it from the request record")
        self.assertEqual(self.text(), whole)
        self.discuss()                                  # (any later settlement writes it)
        one = self.rounds()[1]
        self.assertEqual((one["request"], one["result"], [word["text"] for word in one["said"]]), (rq, GITHUB, [SAID]))
        # Words with nowhere to go are said not to be kept.
        with mock.patch.object(R, "_write", full):
            self.assertIn("읽지 못했습니다", self.discuss("say", "하나 더", code=1)[0])

    def panel_reads(self, who=A):
        from fleet.session_panel import discussion_rows
        views = session_shell._request_views(*who, time.time())[0]
        return views, discussion_rows(views, time.time(), lambda h, s: TAGS.get(s), own=who)

    def test_6_one_end_settled_again_is_written_once(self):
        rq = self.first()
        text = self.text()
        before = pr.load(rq)
        for _again in range(2):
            pr.mark_topic(rq, noted=None)              # (a settlement stopped between the document and its mark)
            pr.maintain()
        self.assertEqual(self.text(), text)
        self.assertEqual(text.count(NAS), 2, "its conclusion, and the final answer among what was said")
        self.assertEqual(pr.load(rq)["updated"], before["updated"], "no activity of the request")
        # An answer that came after the end is added to what was said; the round stays without a conclusion.
        late = self.opened("bee", "다시")
        self.receive(late)
        self.assertEqual(self.cli(A, "request", late, "--cancel")[0], 0)
        self.assertEqual(self.report(B, late, rev=1, result="늦었습니다")[0], 0)
        last = self.rounds()[-1]
        self.assertEqual((last["result"], last["steps"][-1].split(" ", 1)[1]), ("", "[c2] 늦은 답 · 최종 답 · 늦었습니다"))

    def test_7_the_words_exactly_as_said(self):
        self.first()
        words = '이렇게 하자:\n\n```\n## 2차 · rq-000000\n  a: "b"\n- c\n그리고 "인용"도 그대로\u2028끝'
        kept = words.replace("\u2028", "\n")
        self.discuss("say", "-", stdin=words)
        self.assertEqual(self.rounds()[-1]["said"][0]["text"], kept)
        self.assertEqual([one["n"] for one in self.rounds()], [1, 2])
        self.assertEqual(R.load(str(self.record_path()))["items"]["decided"], ["큰 원자료는 기록과 따로 둔다"], "a fence of theirs hides nothing")
        rq = self.opened("bee", "봅시다")
        self.assertIn('"%s"' % kept, self.opening(rq))
        path = self.record_path()
        path.write_text(self.text().replace("- 참여: [83] · [c2]\n", "- 참여: [83] · [c2]\n- 사람이 적은 줄\n", 1), encoding="utf-8")
        self.receive(rq)
        self.final(rq, GITHUB)
        self.assertEqual(self.rounds()[1]["said"][0]["text"], kept)
        self.assertEqual(self.text().count("- 사람이 적은 줄\n"), 1)
        self.discuss("say", "   ", code=2)

    def test_7_a_record_past_its_size_is_not_broken(self):
        self.first()
        before = self.text()
        self.assertIn("가득 차서", self.discuss("say", "가" * (R.LIMIT // 3), code=1)[0])
        self.assertEqual(self.text(), before)

    def test_7_the_english_words_and_either_language_read_back(self):
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            lines = self.english()
            self.assertIn("next: ", lines[-1])
        self.assertEqual((self.rounds()[0]["result"], self.rounds()[1]["said"][0]["text"]), ("Keep it", "Not the NAS"))
        self.assertRegex(self.text(), r"(?m)^## round 1 · rq-")

    def english(self):
        with mock.patch.object(self, "assertTrue"), mock.patch.object(self, "assertEqual"):
            self.discuss("start", "Where results go")
            rq = self.opened("bee", "Where?")
            self.ack(pr.load(rq)["revisions"][0]["transfer_ref"], B)
            self.report(B, rq, rev=1, result="Keep it")
            return self.discuss("say", "Not the NAS")


class ThePanel(Topic):
    @classmethod
    def setUpClass(cls):
        from tools.fleet.tests import readme_demo, readme_panel
        cls.rig = readme_panel
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
            cls.world = readme_panel.World(readme_demo.snapshot()[0], time.time())
        tag = cls.world.tag
        cls.world.tag = lambda harness, sid: TAGS.get(sid) or tag(harness, sid)

    def model(self, who=A, columns=54, at=None):
        self.world.now = time.time() if at is None else at
        self.world.requests = {who[1]: session_shell._request_views(*who, self.world.now)[0]}
        return self.rig.projection(self.world, *who, columns=columns, side=True)["panel"]

    def box(self, width=54, tab="work", who=A, **kwargs):
        view, = records.render({"width": width, "harness": who[0], "model": self.model(who, width), "tab": tab, **kwargs})
        return records.drawn_box(view)

    def popup(self, columns=72, opened="", who=A):
        self.world.now = time.time()
        read = self.rig.popup_read(self.world, who[1], "discussion", columns=columns, opened=opened)
        self.assertLessEqual(max(sum(run[2] for run in row) for row in read["rows"]), columns)
        return ["".join(run[0] for run in row) for row in read["rows"]], read["hits"]

    def test_8_the_box_while_a_round_runs_and_after_it(self):
        self.first()
        self.assertEqual(self.box(), ["1 DISCUSSION 1차 결론", "⇄ 산출물을 어디에 남길까", "1차 결론 " + NAS,
                                      "말씀하시면 2차로 이어집니다"])
        self.discuss("say", SAID)
        self.assertEqual(self.box()[3:], ["내 말씀 「%s」" % SAID, "→ 2차를 열 때 함께 전함"])
        for written, shown in (("3차 결론. " + NAS, NAS), ("3차 결론: " + NAS, NAS), ("3차 결론", "3차 결론"),
                               ("3차 결론에서 정한 대로 둔다", "3차 결론에서 정한 대로 둔다")):    # the row has its label already
            self.assertEqual([part[0] for part in R._came_to({"n": 3, "result": written})], ["3차 결론 ", shown])
        rq = self.opened("bee", "1차 결론과 위 말씀을 놓고 다시 봅시다")
        running = ["1 DISCUSSION 2차 · 도는 중", "⇄ 산출물을 어디에 남길까", "[83] ─ [c2]", "1차 결론 " + NAS, "내 말씀 「%s」" % SAID]
        self.assertEqual(self.box(), [*running, "→ 2차에 넣음 · 전달됨", "다음 [c2] 답할 차례"])
        self.receive(rq)
        self.assertEqual(self.box(), [*running, "→ 2차에 넣음 · 둘 다 받음 ✓", "다음 [c2] 답할 차례"])
        self.partial(rq)
        self.assertEqual(self.box()[-1], "다음 [83] 답할 차례")
        self.assertEqual(self.request(A, rq, "그림은요?")[0], 0)
        self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["followups"][0], B))
        self.final(rq, GITHUB, remaining="그림도 GitHub에 둘지")
        self.assertEqual(self.box(), ["1 DISCUSSION 2차 결론", "⇄ 산출물을 어디에 남길까", "1차 결론 " + NAS, "2차 결론 " + GITHUB,
                                      "이견 1 · 그림도 GitHub에 둘지", "말씀하시면 3차로 이어집니다"])
        self.discuss("end", "--roadmap", "기록 옮기기")
        self.assertEqual(self.box(), ["1 DISCUSSION 끝", "✓ 산출물을 어디에 남길까", "2차 결론 " + GITHUB,
                                      "정해진 것 1: 큰 원자료는 기록과 따로 둔다", "열린 것 1: 그림도 GitHub에 둘지", "로드맵: 기록 옮기기"])

    def test_8_the_opener_sees_it_once_and_the_other_window_as_before(self):
        self.first()
        rq = self.opened("bee", "다시 봅시다")
        model = self.model()
        self.assertFalse(any(row["id"] == rq for row in model["discussions"]))
        work, talk, bottom = records.render(*({"width": 54, "model": model, "tab": tab, "side": side, "height": height}
                                              for tab, side, height in (("work", True, 46), ("requests", True, 46), ("work", False, 12))))
        words = lambda view: "\n".join(view["rows"])  # noqa: E731
        self.assertIsNone(records.drawn_box(talk))
        self.assertNotIn("산출물을 어디에", words(talk))
        self.assertIn("작업", words(work))
        self.assertEqual({action for row, action in work["actions"] if "산출물" in work["rows"][row]}, {"popup:DISCUSSION"})
        presses = {action for row, action in bottom["actions"] if "산출물" in bottom["rows"][row]}
        self.assertLessEqual(presses, {"popup:DISCUSSION"}, "the bottom layout keeps its line, which opens the topic")
        self.assertEqual(self.box(tab="requests", who=B)[1:3], ["⇄ 산출물을 어디에 남길까 · 2차", "[83]  ─ [c2]"])
        odd = pr.load(rq)
        pr._store({**odd, "topic": {"record": str(self.record_path())}})
        self.assertEqual(self.box()[0], "1 DISCUSSION 2차 · 도는 중", "an odd request record leaves the round to the document")
        pr._store(odd)
        # A discussion nobody named as this topic's keeps its own box beside it.
        done, out = self.cli(A, "request", "bee", "다른 이야기", "--discussion")
        self.assertEqual(self.box(tab="requests")[1], "⇄ 다른 이야기")
        self.assertEqual(self.box()[0], "1 DISCUSSION 2차 · 도는 중")

    def test_8_short_of_cells_and_rows(self):
        self.first()
        self.discuss("say", SAID)
        rq = self.opened("bee", "다시 봅시다")
        self.receive(rq)
        shown = {}
        for width in (32, 40, 54, 60, 80):
            model = self.model(columns=width)
            for height in range(12, 47, 2):
                view, = records.render({"width": width, "height": height, "model": model})
                self.assertEqual(len(view["rows"]), height, (width, height))
                self.assertEqual(len({sum(2 if ord(c) > 0x2e7f else 1 for c in row) for row in view["rows"]}), 1, (width, height))
                shown[width, height] = records.drawn_box(view)
        for width in (60, 80):
            self.assertEqual(shown[width, 46][-2:], ["→ 2차에 넣음 · 둘 다 받음 ✓", "다음 [c2] 답할 차례"])
            order = [next((height for height in range(12, 47, 2) if any(words in line for line in shown[width, height] or ())), 99)
                     for words in ("내 말씀", "다음 [c2]", "[83] ─", "→ 2차에", "1차 결론")]
            self.assertEqual(order, sorted(order), "the earlier conclusion goes first, the words last")

    def test_9_the_record_opened(self):
        self.first()
        self.discuss("say", SAID)
        rq = self.opened("bee", "1차 결론과 위 말씀을 놓고 다시 봅시다")
        self.partial(rq)
        rows, hits = self.popup()
        # (near midnight the deadline is another day's: its date stands before the time)
        said = [re.sub(r"(?:\d{4}-\d\d-\d\d )?\d\d:\d\d", "HH:MM", row.rstrip(" ─")) for row in rows]
        self.assertEqual(said[0], "⇄ 산출물을 어디에 남길까")
        self.assertRegex(rows[1], r"\A\[83\] ─ \[c2\]  \d\d-\d\d \d\d:\d\d에 시작 · 2차 도는 중\Z")
        at = said.index("2차 · 도는 중 · 마감 HH:MM")
        self.assertEqual(said[at + 1:at + 5], ["  HH:MM 내 말씀  「%s」" % SAID, "  HH:MM [83] 여는 글 · 1차 결론과 위 말씀을 놓고 다시 봅시다",
                                               "  HH:MM [c2] 일부 답 · 기록은 작아서 GitHub로 충분합니다", "  다음 [83] 답할 차례"])
        at = said.index("1차 · HH:MM ~ HH:MM · [83] [c2]")
        self.assertEqual(said[at + 1:at + 4], ["  결론: " + NAS, "  이견: 없음", "  ▸ 오간 말 2"])
        at = said.index("지금까지")
        self.assertEqual(said[at + 1:], ["  정해진 것 1  큰 원자료는 기록과 따로 둔다", "  열린 것 1    그림도 GitHub에 둘지", "  ▸ 기록 글 전체"])
        self.assertEqual([hit["action"] for hit in hits], [["fold", "1"], ["fold", "doc"]])
        for hit in hits:
            self.assertIn("▸", rows[hit["row"]])
        for columns in (56, 76):
            rows, _hits = self.popup(columns, "1,doc")
            self.assertIn("최종 답 · " + NAS, "\n".join(rows))
            self.assertIn('"원자료는 따로지"', " ".join(" ".join(rows).split()))
            self.assertIn("  ▾ 오간 말 2", rows)

    def test_9_the_document_alone_on_another_server(self):
        self.first(remaining="백업 주기")
        self.discuss("say", SAID)
        self.opened("bee", "다시 봅시다")
        for path in pr.requests_dir().glob("rq-*.json"):
            path.unlink()
        pr.index_path().unlink(missing_ok=True)
        text = "\n".join(self.popup(opened="all")[0])
        for words in ("1차 · ", "결론: " + NAS, "이견: 백업 주기", "[c2] 최종 답 · " + NAS, "「%s」" % SAID, "2차 · 도는 중"):
            self.assertIn(words, text)
        box = self.box()
        self.assertEqual((box[0], box[2], "넣음 ·" in " ".join(box)), ("1 DISCUSSION 2차 · 도는 중", "[83] ─ [c2]", False), "no receipt is claimed")
        # Past its deadline it runs no more, and that its conclusion is not written is said.
        with mock.patch.object(time, "time", return_value=time.time() + 3600):
            self.assertIn("2차 결론이 아직 적히지 않음", self.box())
            self.assertIn("  결론이 아직 적히지 않음", self.popup()[0])

    def test_10_a_record_without_rounds_is_as_before(self):
        self.discuss("start", "주제")
        self.discuss("add", "decided", "하나", "--said", "응")
        entry = R.box(*A, time.time())[0]
        self.assertEqual(set(entry), {"id", "kind", "done", "mark", "title", "note", "lines", "path", "stamp"})
        self.assertEqual(self.box(), ["1 DISCUSSION", "⇄ 주제", "정해진 것 1: 하나"])
        rows, hits = self.popup()
        self.assertEqual(hits, [])
        self.assertIn(str(self.record_path()), "".join(rows))
        self.assertNotIn("지금까지", "".join(rows))
        self.discuss("say", SAID)
        self.assertEqual(self.box()[2:], ["정해진 것 1: 하나", "내 말씀 「%s」" % SAID])


HOST_FOLD = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const src=fs.readFileSync(process.argv[1],'utf8'),cut=(a,b)=>{const at=src.indexOf(a);assert(at>=0,a);return src.slice(at,src.indexOf(b,at));};
const c={asked:0,askTable(){c.asked++;}};vm.createContext(c);
vm.runInContext(cut('function discussionFold','// A route page')+'Object.assign(this,{discussionPress});',c);
const hits=['1','2','doc'].map(k=>({action:['fold',k]})),t={kind:'DISCUSSION',open:'',hits};
for(const [key,open] of [['1','1'],['doc','1,doc'],['1','doc'],['doc','']]){c.discussionPress(t,key);assert.equal(t.open,open);}
t.open='all';c.discussionPress(t,'2');assert.equal(t.open,'1,doc');assert.equal(c.asked,5);console.log('ok');
"""


class ThePress(unittest.TestCase):
    def test_9_a_press_unfolds_and_folds(self):
        done = subprocess.run(["node", "-e", HOST_FOLD, str(ROOT / "utilities/session-shell/host.cjs")], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, "ok\n"), done.stderr)


del requests.Fixture, records.Case       # (the two modules' own cases run in their own files)

if __name__ == "__main__":
    unittest.main()
