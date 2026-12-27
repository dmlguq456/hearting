#!/usr/bin/env python3
"""12-22: a third voice joins a topic's discussion, and one may be a temporary member opened for it alone (the person: "3자 토론으로 확장개진
가능한가??", "토론을 위한 기능으로 토론을 위한 임시 상대를 백그라운드로 여는 기능이 있으면 좋긴하겠다.").

1. two rounds between two, the third between three; nobody joins a round that runs; the box says who is new, once;
2. a temporary member alone, beside a session, or two: its two answers are in the record once each, whoever settles it and however often;
3. automatic choice needs a different model, and a named model can be shared;
4. a member that fails or meets a usage limit is shown so, its route is closed, and the discussion goes on with who is left;
5. a deadline, a cancel or the round's end leaves nothing of it running;
6. the person's words go to everybody; `모두 받음 ✓` only once everybody has them, else who has not; a member at work gets them with its
   next turn, and words somebody never got wait for the next round;
7. the synthesis is the conclusion; without one none is made up; the one next step says when to write it;
8. a record of rounds between two reads and draws as before; 60 and 80 cells; the opened record has the three voices by time.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import importlib.util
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
SPEC = importlib.util.spec_from_file_location("_three_1222_rounds", Path(__file__).with_name("discussion_rounds_1222.test.py"))
rounds = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rounds
SPEC.loader.exec_module(rounds)
A, B, pr, pm, R = rounds.A, rounds.B, rounds.pr, rounds.pm, rounds.R
D = rounds.requests.D = ("opencode", "readme-oc-ml")
rounds.TAGS[D[1]] = "[e5]"
import discussion_guest as G  # noqa: E402
import work_start  # noqa: E402

MODELS = {A[1]: "Opus 5.6", B[1]: "gpt-6.2-sol", D[1]: "glm-5.2"}
SHELF = {"claude": [("deep", "claude-opus-5-6"), ("balanced", "claude-sonnet-5-6")], "codex": [("deep", "gpt-6.2-sol"), ("light", "gpt-6.1-terra")],
         "opencode": [("deep", "opencode-go/glm-5.2")]}
ANSWER = "결론: 그림은 산출물 폴더에 둔다\n남은 이견: 옛 그림을 옮길지\n근거: notes/pictures.md\n\n그림은 다시 만들 수 있습니다."
LAST = "결론: 그림도 GitHub에 둔다\n남은 이견: -\n근거: notes/size.md"


class Leg:
    """A unit route without a worker: what `capability-route.py` answers and what the registry and the outcome then say."""

    def __init__(self, base, jobs):
        self.base, self.jobs, self.calls, self.rows, self.refuse, self.closed, self.launched = base, Path(jobs), [], {}, None, [], None
        self.ending = False           # (its worker is done, its route has not ended yet)
        base.mkdir(exist_ok=True)

    def _write(self):
        self.jobs.write_text("".join("2026-12-22T00:00:00Z\t%s\t/w\t/w\t%s\t%s\n" % (
            status, meta["slug"], ",".join("%s=%s" % item for item in {"attempt_id": aid, **meta}.items())) for aid, (status, meta) in self.rows.items()))

    def close(self, route):
        self.closed.append(route)
        for aid, (status, meta) in self.rows.items():
            if meta["route_id"] == route and status == "open":
                self.rows[aid] = ("cancelled", {**meta, "note": "cancelled-by-parent", "failure_class": "cancelled"})
        self._write()

    def begin(self, *argv, text, until, jobs, slug="", attempt=""):
        self.calls.append({"argv": argv, "text": text, "until": until})
        option = lambda name: argv[argv.index(name) + 1]  # noqa: E731
        if self.refuse:
            return {"state": "needs-attention", "reason": self.refuse}
        number = len(self.rows) + 1
        attempt = "att-%032d" % number
        if argv[0] == "compose":
            route = "rt-%016d" % number
            harness, _, pinned = option("--pin").removeprefix("worker=").partition(":")
            path = self.base / (route + ".json")
            path.write_text(json.dumps({"route_id": route, "slug": option("--slug")}))
            model = self.launched or pinned.partition("@")[0] or dict(SHELF[harness])[option("--profile")]
        else:
            route = option("--route")
            was = next(meta for _status, meta in self.rows.values() if meta["route_id"] == route)
            harness, model, path = was["harness"], was["model"], was["route_file"]
        self.rows[attempt] = ("open", {"route_id": route, "route_file": str(path), "harness": harness, "model": model, "capability": "unit", "slug": slug or was["slug"]})
        self._write()
        return {"state": "running", "route_id": route, "unit_attempt_id": attempt, "retained": False}

    def ends(self, text=None, at=None, **note):
        """The newest turn still open ends: with a report, or (``note``) without one."""
        attempt = next(aid for aid, (status, _meta) in reversed(self.rows.items()) if status == "open")
        meta = self.rows[attempt][1]
        if text is not None:
            report = self.base / (attempt + ".md")
            report.write_text(text + "\n", encoding="utf-8")
            os.utime(report, (at or time.time(),) * 2)
            meta = {**meta, "note": "completed-marker", "report": str(report)}
        self.rows[attempt] = ("done", {**meta, **note})
        self._write()
        return self.rows[attempt][1]

    def outcome(self, _jobs, attempt):
        report = self.rows[attempt][1].get("report")
        if self.ending or not report:           # (a route that has not ended: `delivery` in route_authority.decide_continuation)
            return {"classification": "attention", "required_action": "finish-workflow"}
        return {"classification": "success", "handoff": "artifact: %s\nverdict: PASS\nblocker: none" % report}

    def running(self):
        return [aid for aid, (status, _meta) in self.rows.items() if status == "open"]


class Three(rounds.Topic):
    def setUp(self):
        super().setUp()
        self.leg = Leg(self.root / "leg", self.root / "jobs.log")
        self.limits, self.models = {}, dict(MODELS)
        for name, value in (("_begin", self.leg.begin), ("_close", self.leg.close), ("session_model", lambda _harness, sid: self.models.get(sid, "")),
                            ("_harnesses", lambda: ["codex", "claude", "opencode"]), ("_models", lambda harness: SHELF[harness]),
                            ("_limit", lambda _harness, _profile, model: self.limits.get(model, ""))):
            self.patch(G, name, value)
        self.patch(work_start, "_outcome", self.leg.outcome)

    def pair(self, root):
        return root, pr.load(root)["discussion_pair"]["id"]

    def answers(self, rq, who, result, *, partial=False, remaining=""):
        if partial:
            self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["transfer_ref"], who))
        else:
            self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["followups"][0], who))
        done, out = self.report(who, rq, rev=1, partial=partial, result=result, remaining=remaining)
        self.assertEqual(done, 0, out)
        self.assertTrue(self.ack(pr.load(rq)["reports"][-1]["transfer_ref"], A))

    def begin(self):
        self.discuss("start", "산출물을 어디에 남길까")

    def third(self):
        """Two rounds between two, then the third with one more: `(its root, the second record)`."""
        self.begin()
        for ask, came in (("어디에 둘까요?", rounds.NAS), ("다시 봅시다", rounds.GITHUB)):
            rq = self.opened("bee", ask)
            self.receive(rq)
            self.final(rq, came)
        self.discuss("say", "그림은 다른 모델 의견도 듣자")
        return self.pair(self.opened("bee", "그림도 GitHub에 둘까요?", "--with", "dee"))

    def cross(self, *records, code=0):
        for rq in records:
            done, out = self.request(A, rq, "다른 상대는 폴더에 두자고 합니다")
            self.assertEqual(done, code, out)

    def synthesize(self, root, words="결론: 그림도 GitHub에 둔다\n남은 이견: 옛 그림\n근거: notes/size.md"):
        done, out = self.request(A, root, words, synthesis=True)
        self.assertEqual(done, 0, out)

    def newest(self):
        """The newest round that was opened (words nobody got wait in the part after it)."""
        return [one for one in self.rounds() if one["request"]][-1]

    def voices(self, rq, who):
        return [step for step in self.rounds()[-1]["steps"] if "[%s]" % who in step]


class Rounds(Three):
    def test_1_a_third_joins_the_next_round_and_never_one_that_runs(self):
        self.begin()
        first = self.opened("bee", "어디에 둘까요?")
        out = self.discuss("round", "bee", "다시", "--with", "dee", code=1)
        self.assertIn("도는 회차에는 상대를 더하지 않습니다. 2차를 열 때 함께 부르세요", out)
        self.assertEqual([item["id"] for item in pr.session_requests(*A)["out"]], [first])
        self.receive(first)
        self.final(first, rounds.NAS)
        self.discuss("say", "그림은 다른 모델 의견도 듣자")
        root, other = self.pair(self.opened("bee", "그림은요?", "--with", "dee"))
        for rq in (root, other):
            self.assertIn("그림은 다른 모델 의견도 듣자", self.opening(rq))
            self.assertIn("1차 결론: " + rounds.NAS, self.opening(rq))
        self.assertEqual(self.rounds()[-1]["who"], ["83", "c2", "e5"])
        self.assertEqual(pr.load(other).get("topic"), None)

    def test_7_the_synthesis_is_the_conclusion_and_the_next_step_says_when(self):
        root, other = self.third()
        self.assertIn("peer-steward show " + root, self.discuss()[-1])
        self.answers(root, B, "GitHub에 둡니다", partial=True, remaining="큰 그림")
        self.assertIn("peer-steward show " + root, self.discuss()[-1])
        self.answers(other, D, "폴더에 둡니다", partial=True)
        step = self.discuss()[-1]
        for words in ("3차의 첫 답이 모두 왔습니다", "[c2] hearting run peer-steward request " + root, "[e5] hearting run peer-steward request " + other):
            self.assertIn(words, step)
        self.cross(root, other)
        self.answers(root, B, "둘 다 됩니다")
        self.answers(other, D, "GitHub도 좋습니다")
        self.assertIn("종합을 적으면 그것이 이 회차의 결론이 됩니다: hearting run peer-steward request %s" % root, self.discuss()[-1])
        self.assertEqual(self.rounds()[-1]["result"], "")
        self.synthesize(root)
        last = self.rounds()[-1]
        self.assertEqual((last["n"], last["result"], last["dissent"]), (3, "그림도 GitHub에 둔다", "옛 그림"))
        self.assertIn("notes/size.md", last["basis"])
        self.assertEqual(len(last["steps"]), 8, last["steps"])
        self.assertTrue(last["steps"][-1].endswith("[83] 종합 · 그림도 GitHub에 둔다"), last["steps"])
        self.assertIn("3차에서 나온 것을", self.discuss()[-1])
        self.assertIn("3차 결론: 그림도 GitHub에 둔다", self.opening(self.opened("bee", "그럼 옛 그림은?")))

    def test_7_without_a_synthesis_no_conclusion_is_made_up(self):
        for how, words in (("deadline", "마감이 지남"), ("cancel", "취소됨: 그만"), ("unwritten", "마감까지 종합이 없음")):
            with self.subTest(how=how):
                self.tearDown(), self.doCleanups(), self.setUp()
                root, other = self.third()
                self.answers(root, B, "GitHub에 둡니다", partial=True, remaining="큰 그림")
                if how == "cancel":
                    self.assertEqual(self.run_cmd(A, rounds.steward.cmd_request, target=other, cancel=True, reason="그만")[0], 0)
                else:
                    if how == "unwritten":
                        self.answers(other, D, "폴더에 둡니다", partial=True)
                        self.cross(root, other)
                        self.answers(root, B, "GitHub에 둡니다", remaining="큰 그림"), self.answers(other, D, "폴더에 둡니다")
                    later = pr.load(root)["discussion_deadline"] + 1
                    with mock.patch.object(time, "time", return_value=later):
                        self.discuss()
                last = self.newest()
                self.assertEqual((last["result"], last["unsettled"]), ("", words))
                self.assertIn("[c2] 큰 그림", last["dissent"])

    def test_6_the_words_go_to_everybody_and_the_receipt_says_who_has_them(self):
        root, other = self.third()
        out = self.discuss("say", "비용도 봐 줘")
        self.assertIn("3차에 넣었습니다", out[0])
        self.assertIn("[c2] 아직 [e5] 아직", out[0])
        said = [pr.load(rq)["said"][0] for rq in (root, other)]
        self.assertEqual(said[0]["at"], said[1]["at"])
        self.assertEqual([pm.read_peer_payload(word["transfer_ref"])["body"] for word in said], ["비용도 봐 줘"] * 2)
        self.assertEqual([word["text"] for word in self.rounds()[-1]["said"]], ["그림은 다른 모델 의견도 듣자", "비용도 봐 줘"])
        self.assertTrue(self.ack(said[0]["transfer_ref"], B))
        for rq, who in ((root, B), (other, D)):
            self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["transfer_ref"], who))
        self.assertEqual(self.run_cmd(A, rounds.steward.cmd_request, target=root, cancel=True)[0], 0)
        self.assertEqual([[word["text"] for word in one["said"]] for one in self.rounds()[-2:]],
                         [["그림은 다른 모델 의견도 듣자"], ["비용도 봐 줘"]])     # (one of the two never had it: the next round carries it)

    def test_a_discussion_between_three_opened_without_a_record_is_taken(self):
        import discuss
        self.patch(discuss, "keep", lambda *_a: False)          # (one opened before a request began the record by itself)
        done, out = self.request(A, "bee", "어디에 둘까요?", discuss_with="dee")
        self.assertEqual(done, 0, out)
        root, other = re.findall(r"rq-[0-9a-f]{6}", out.splitlines()[0])
        self.discuss("start", "산출물을 어디에 남길까", "--round", other)
        self.assertEqual((self.rounds()[0]["request"], self.rounds()[0]["who"]), (root, ["83", "c2", "e5"]))


class Guests(Three):
    def alone(self, *said):
        self.begin()
        for words in said:
            self.discuss("say", words)
        return self.opened("temporary", "어디에 둘까요?")

    def test_2_alone_its_two_answers_are_in_the_record_once_each(self):
        rq = self.alone("NAS는 곧 못 쓸 공간이야")
        call, = self.leg.calls
        self.assertEqual(call["argv"][:7], ("compose", "--start", "--unit", "general/explore", "--profile", "deep", "--pin"))
        for words in ("토론의 임시 상대로 답합니다", "NAS는 곧 못 쓸 공간이야", "어디에 둘까요?", "다른 작업자를 열지 않습니다"):
            self.assertIn(words, call["text"])
        record = pr.load(rq)
        self.assertEqual((record["guest"]["model"], record["recipient"]["name"]), ("gpt-6.2-sol", "codex 임시"))
        self.assertAlmostEqual(call["until"], record["discussion_deadline"], delta=1)
        self.assertEqual((self.sent, self.scheduled), ([], []))            # nothing goes to any window
        self.leg.ends(ANSWER)
        notice = G.notice(next(iter(self.leg.rows.values()))[1])
        self.assertIn("토론 %s의 임시 상대" % rq, notice)
        for _again in range(3):
            pr.load_settled(rq), self.discuss()
        answer, = pr.load(rq)["reports"]
        self.assertEqual((answer["kind"], answer["result"], answer["remaining"]), ("partial", "그림은 산출물 폴더에 둔다", "옛 그림을 옮길지"))
        self.assertIn("그림은 다시 만들 수 있습니다", self.show(A, rq)[1])
        self.assertIn("첫 답이 왔습니다", self.discuss()[-1])
        self.assertIn("임시", self.discuss()[-1])
        self.cross(rq)
        self.assertEqual(self.leg.calls[-1]["argv"][:3], ("correct", "--route", record["guest"]["route"]))
        self.assertIn("다른 상대는 폴더에 두자고 합니다", self.leg.calls[-1]["text"])
        self.cross(rq)                                                       # (the same words again start nothing)
        self.assertEqual(len(self.leg.rows), 2)
        self.leg.ends(LAST)
        for _again in range(3):
            pr.load_settled(rq), self.discuss()
        last = self.rounds()[-1]
        self.assertEqual((last["result"], last["dissent"], last["who"]), ("그림도 GitHub에 둔다", "", ["83", "codex 임시"]))
        self.assertEqual([report["kind"] for report in pr.load(rq)["reports"]], ["partial", "final"])
        self.assertEqual(len(self.voices(rq, "codex 임시")), 2, last["steps"])
        self.assertEqual((self.leg.running(), self.sent, self.scheduled), ([], [], []))
        self.assertTrue(pr.load(rq)["guest"]["over"])

    def test_2_one_that_answers_before_its_record_stands(self):
        self.begin()
        begin, notes = self.leg.begin, []

        def quick(*argv, **kwargs):
            receipt = begin(*argv, **kwargs)
            if argv[0] == "compose":
                notes.append(G.notice(self.leg.ends(ANSWER)))
            return receipt
        with mock.patch.object(G, "_begin", quick):
            rq = self.opened("temporary", "어디에?")
        self.assertIn("이 세션이 방금 연 토론의 임시 상대", notes[0])
        self.assertIn("첫 답이 왔습니다", self.discuss()[-1])
        self.assertEqual([step["at"] >= pr.load(rq)["created"] for step in pr.load(rq)["reports"]], [True])
        self.assertEqual(G.notice({}), "")

    def test_2_one_that_ends_while_the_other_opening_is_sent(self):
        import peer_request_cmd
        send = peer_request_cmd._send_handed_request
        for said, state in ((ANSWER, "partial"), (None, "rejected")):
            with self.subTest(said=said):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.begin()

                def slow(*args, **kwargs):
                    self.leg.ends(said)
                    return send(*args, **kwargs)
                with mock.patch.object(peer_request_cmd, "_send_handed_request", slow):
                    _root, other = self.pair(self.opened("bee", "그림은요?", "--with", "temporary"))
                self.discuss()
                record = pr.load(other)
                self.assertEqual((record["state"], len(record["reports"]), len(self.leg.closed)), (state, 1, 0 if said else 1))

    def test_2_an_answer_is_waited_for_until_its_route_has_ended(self):
        # 12-23, the first real one: the panel read the discussion in the 27 seconds between the worker's sealed report and the end of its
        # route, and the answer was written down as none.
        rq = self.alone()
        self.leg.ending = True
        self.leg.ends(ANSWER)
        for _look in range(2):
            record = pr.load_settled(rq)
            self.assertEqual((record["state"], record["reports"], self.leg.closed, record["guest"].get("over")), ("open", [], [], None))
        self.leg.ending = False
        self.assertEqual([(report["kind"], report["result"]) for report in pr.load_settled(rq)["reports"]], [("partial", "그림은 산출물 폴더에 둔다")])

    def test_2_beside_a_session_and_two_of_them(self):
        self.begin()
        root, other = self.pair(self.opened("bee", "그림은요?", "--with", "임시"))
        self.assertEqual(pr.load(other)["guest"]["model"], "opencode-go/glm-5.2")    # (a harness nobody here runs comes first)
        self.leg.ends(ANSWER)
        self.answers(root, B, "GitHub에 둡니다", partial=True)
        self.cross(root, other)
        self.leg.ends(LAST)
        self.answers(root, B, "GitHub에 둡니다")
        self.assertIn("종합을 적으면", self.discuss()[-1])
        self.synthesize(other)
        self.assertEqual((self.rounds()[-1]["result"], self.rounds()[-1]["who"]), ("그림도 GitHub에 둔다", ["83", "c2", "opencode 임시"]))
        both = self.pair(self.opened("temporary:claude", "그럼 옛 그림은?", "--with", "temporary:codex"))
        self.assertEqual([pr.load(rq)["guest"]["model"] for rq in both], ["claude-sonnet-5-6", "gpt-6.2-sol"])   # (not the opener's Opus)
        self.assertEqual(len(self.leg.running()), 2)

    def test_3_the_same_model_opens_nothing_and_says_why(self):
        self.begin()
        for asked, setup, words in (
                ("temporary:opencode", {}, "opencode: [e5]와 같은 모델"), ("temporary:codex", {"limits": {"gpt-6.1-terra": "limit"}}, "codex: 사용량이 막힘"),
                ("temporary:codex", {"models": {D[1]: "gpt-6.2-sol", B[1]: "gpt-6.1-terra"}}, "codex: [e5]와 같은 모델"),
                ("temporary:codex", {"limits": {"gpt-6.1-terra": "unusable"}}, "codex: 쓸 수 있는 모델이 없음"),
                ("temporary:claude", {"models": {A[1]: ""}}, "claude: [83]의 모델을 읽지 못함"), ("temporary:cobol", {}, "cobol: 여기서 쓰지 않음")):
            with self.subTest(asked=asked, setup=setup):
                self.limits, self.models = setup.get("limits", {}), {**MODELS, **setup.get("models", {})}
                if setup.get("limits"):
                    self.models[D[1]] = "gpt-6.2-sol"
                if "gpt-6.1-terra" in setup.get("models", {}).values():
                    self.limits = {}
                    with mock.patch.dict(SHELF, {"codex": [("deep", "gpt-6.2-sol")]}):
                        out = self.discuss("round", "dee", "어디에?", "--with", asked, code=1)
                else:
                    out = self.discuss("round", "dee", "어디에?", "--with", asked, code=1)
                self.assertIn(words, "\n".join(out))
                self.assertEqual((pr.session_requests(*A)["out"], self.leg.calls, self.rounds()), ([], [], []))
        self.models, self.limits, self.leg.launched = dict(MODELS), {}, "claude-opus-5-6"     # (the launcher fell back to the opener's model)
        out = self.discuss("round", "temporary:claude", "어디에?", code=1)
        self.assertIn("claude: [83]와 같은 모델", "\n".join(out))
        self.assertEqual((pr.session_requests(*A)["out"], self.leg.running()), ([], []))
        self.leg.launched, self.leg.refuse = None, "quick-headless-unavailable"
        self.assertIn("시작하지 못함 (quick-headless-unavailable)", "\n".join(self.discuss("round", "bee", "어디에?", "--with", "temporary", code=1)))
        self.assertEqual((pr.session_requests(*A)["out"], self.sent), ([], []))

    def test_3_exact_model_and_top_selector_start_named_guests_in_the_same_round(self):
        self.begin()
        self.models[A[1]] = "fable"
        doc = {"CFG_MODEL_PROFILE_TOP": "model/gpt-6.3-astra:xhigh"}
        with mock.patch("model_config.resolve_config", return_value=(doc, None)):
            root, other = self.pair(self.opened("temporary:claude:fable", "어디에?", "--with", "temporary:codex:top"))
        self.assertEqual([pr.load(rq)["guest"]["model"] for rq in (root, other)], ["fable", "gpt-6.3-astra"])
        pins = [call["argv"][call["argv"].index("--pin") + 1] for call in self.leg.calls]
        self.assertEqual(pins, ["worker=claude:fable", "worker=codex:gpt-6.3-astra@xhigh"])
        self.assertEqual((self.sent, self.scheduled), ([], []))
        self.leg.ends(ANSWER)
        self.leg.ends(ANSWER)
        self.cross(root, other)
        self.leg.ends(LAST)
        self.leg.ends(LAST)
        self.synthesize(root)
        next_line = self.discuss("say", "다음에는 보관 기한도 봐 주세요")[-1]
        self.assertIn("temporary:claude --with temporary:codex", next_line)
        for model in ("fable", "gpt-6.3-astra", ":top"):
            self.assertNotIn(model, next_line)

    def test_3_wrong_model_refusal_names_both_models(self):
        self.begin()
        self.leg.launched = "gpt-6.2-sol"
        out = self.discuss("round", "temporary:codex:gpt-6.3-astra", "어디에?", code=1)
        self.assertIn("codex: 요청한 모델 gpt-6.3-astra 대신 gpt-6.2-sol 모델이 열렸습니다", "\n".join(out))
        self.assertEqual((self.leg.running(), self.rounds()), ([], []))

    def test_3_named_model_refuses_off_top_and_malformed_addresses_without_a_launch(self):
        self.begin()
        with mock.patch("model_config.resolve_config", return_value=({"CFG_MODEL_PROFILE_TOP": "off"}, None)):
            out = self.discuss("round", "temporary:opencode:top", "어디에?", code=1)
        self.assertIn("opencode: 시작하지 못함 (profile-not-set)", "\n".join(out))
        out = self.discuss("round", "temporary:claude:", "어디에?", code=1)
        self.assertIn("모델을 지정하려면 temporary:<하네스>:<모델명 또는 top>을 쓰세요", "\n".join(out))
        self.assertEqual((self.leg.calls, self.rounds()), ([], []))

    def test_4_one_that_cannot_answer_is_shown_and_the_others_go_on(self):
        for note, words in (({"note": "dead-capacity"}, "사용량이 막힘"), ({"note": "dead-missing-result"}, "답 없이 끝남")):
            with self.subTest(note=note):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.begin()
                root, other = self.pair(self.opened("bee", "그림은요?", "--with", "temporary"))
                self.discuss("say", "비용도 봐 줘")
                self.leg.ends(**note)
                self.answers(root, B, "GitHub에 둡니다", partial=True)
                self.assertTrue(self.ack(pr.load(root)["said"][0]["transfer_ref"], B))
                self.assertIn("한 번 더 물으세요: [c2]", self.discuss()[-1])
                self.assertEqual((pr.load(other)["state"], self.leg.closed), ("rejected", [pr.load(other)["guest"]["route"]]))
                self.cross(root)
                self.answers(root, B, "GitHub에 둡니다")
                self.synthesize(root)
                last = self.rounds()[-1]
                self.assertEqual((last["result"], [word["text"] for word in last["said"]]), ("그림도 GitHub에 둔다", ["비용도 봐 줘"]))
                self.assertIn("답하지 못함 · " + words, "\n".join(last["steps"]))
                self.assertEqual(self.leg.running(), [])

    def test_4_alone_or_at_its_second_turn(self):
        rq = self.alone()
        self.leg.ends(note="dead-capacity")
        self.discuss()
        self.assertEqual((self.rounds()[-1]["result"], self.rounds()[-1]["unsettled"]), ("", "임시 상대가 답하지 못함: 사용량이 막힘"))
        rq = self.opened("temporary", "다시")
        self.leg.ends(ANSWER)
        pr.load_settled(rq)
        self.leg.refuse = "waiting-capacity"
        self.cross(rq, code=1)
        self.assertEqual((pr.load(rq)["state"], self.leg.running(), len(self.leg.closed)), ("rejected", [], 2))
        self.assertIn("그림은 산출물 폴더에 둔다", "\n".join(self.rounds()[-1]["steps"]))

    def test_5_a_cancel_or_a_deadline_leaves_nothing_running(self):
        self.begin()
        root, other = self.pair(self.opened("bee", "그림은요?", "--with", "temporary"))
        self.assertEqual(len(self.leg.running()), 1)
        self.assertEqual(self.run_cmd(A, rounds.steward.cmd_request, target=root, cancel=True)[0], 0)
        self.assertEqual((self.leg.running(), pr.load(other)["state"]), ([], "cancelled"))
        self.assertEqual([seal["role"] for seal in self.seals(other)], ["request"])      # (no notice goes to it)
        rq = self.opened("temporary", "다시")
        self.leg.ends(ANSWER, at=pr.load(rq)["discussion_deadline"] - 60)
        with mock.patch.object(time, "time", return_value=pr.load(rq)["discussion_deadline"] + 60):
            pr.load_settled(rq), self.discuss()
        record = pr.load(rq)                                                  # (an answer in time counts, though read after the deadline)
        self.assertEqual((record["state"], [r["late"] for r in record["reports"]], self.rounds()[-1]["unsettled"]), ("cancelled", [False], "마감이 지남"))
        self.assertEqual(self.leg.running(), [])

    def test_5_a_new_revision_of_the_other_record_ends_it_too(self):
        self.begin()
        root, other = self.pair(self.opened("bee", "그림은요?", "--with", "temporary"))
        self.assertEqual(self.request(A, root, "이제 이것을 해 주세요", rev="work")[0], 0)
        self.assertEqual(self.leg.running(), [])
        self.assertIn("temporary-member-answers-one-discussion", self.request(A, other, "이것도", rev="work")[1])

    def seals(self, rq):
        found = (json.loads(path.read_text()).get("request") or {} for path in (pr.requests_dir().parent / "transfers").glob("*.json"))
        return [seal for seal in found if seal.get("id") == rq]

    def test_6_a_member_at_work_gets_the_words_with_its_next_turn(self):
        self.begin()
        root, other = self.pair(self.opened("bee", "그림은요?", "--with", "temporary"))
        out = self.discuss("say", "비용도 봐 줘\n크기도")
        self.assertIn("[c2] 아직 [opencode 임시] 다음 차례", out[0])
        self.leg.ends(ANSWER)
        self.answers(root, B, "GitHub에 둡니다", partial=True)
        self.assertTrue(self.ack(pr.load(root)["said"][0]["transfer_ref"], B))
        self.assertEqual(self.heard(root), "[opencode 임시] 다음 차례")
        self.cross(root, other)
        self.assertIn('"비용도 봐 줘\n크기도"', self.leg.calls[-1]["text"])
        self.assertEqual(self.heard(root), "모두 받음 ✓")
        self.assertIn("[opencode 임시] 아직", self.discuss("say", "이건 늦었나")[0])     # (after its last question nothing reaches it)
        self.leg.ends(LAST)
        self.answers(root, B, "GitHub에 둡니다")
        self.synthesize(root)
        self.assertEqual([[word["text"] for word in one["said"]] for one in self.rounds()], [["비용도 봐 줘\n크기도"], ["이건 늦었나"]])

    def heard(self, root):
        record = pr.load(root)
        import discussion_rounds
        records = discussion_rounds._records(record)
        lacking = [one["id"] for one in records if (pm._read_pending(one["said"][0]["transfer_ref"]) or {}).get("state") != "received"]
        state = discussion_rounds.heard(records, lacking)
        return "모두 받음 ✓" if state is True else state


class Limits(unittest.TestCase):
    def test_3_a_usage_limit_is_told_from_a_model_nobody_has(self):
        import dispatch_capacity_evidence as evidence
        asked = []
        for state, held in (("ok", ""), ("limited(5h)", "limit"), ("limited(provider-model-unverified:fixture-unavailable)", "unusable"),
                            ("limited(profile-not-set)", "unusable")):
            with mock.patch.object(evidence, "usage_jobs", lambda: "/x"), mock.patch.object(
                    evidence, "usage_states", lambda jobs, **by: asked.append(by) or {"opencode": state}):
                self.assertEqual(G._limit("opencode", None, "glm-5.2"), held)
        self.assertEqual(asked[0], {"profile": None, "models": {"opencode": "glm-5.2"}})

    def test_3_one_model_by_any_of_its_names(self):
        self.assertEqual({G.model_key(name) for name in ("claude-opus-5-6", "Opus 5.6 (1M context)", "claude-opus-5-6[1m]")}, {"opus 5.6"})
        self.assertEqual(G.model_key("opencode-go/glm-5.2"), G.model_key("glm-5.2"))
        self.assertEqual(len({G.model_key(name) for name in ("claude-sonnet-5-6", "claude-opus-5-6", "gpt-6.2-sol", "")}), 4)


class Watched(unittest.TestCase):
    """What stands on the runtime itself: when a start is one, and the watcher every worker has."""

    def test_2_a_start_is_known_once_the_worker_runs_and_not_when_its_host_ends(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs, script = Path(folder, "jobs.log"), Path(folder, "route.py")
            script.write_text("""import json, sys, time
jobs, how = sys.argv[1:3]
text = sys.stdin.read()
if how == "refused":
    print("noise"), print(json.dumps({"state": "needs-attention", "reason": "unit-launch-not-admitted", "launch_reason": "no-seat"}))
    sys.exit(0)
if how == "broken":
    print("capability-route: it broke", file=sys.stderr), sys.exit(2)
row = "2026-12-22T00:00:00Z\\topen\\t/w\\t/w\\tdiscussion-guest-ab-unit\\tattempt_id=att-1,route_id=rt-1,model=m,launch_started=%s\\n"
open(jobs, "w").write(row % 0), time.sleep(.5), open(jobs, "w").write(row % 1), time.sleep(1.5)
print(json.dumps({"state": "completed", "got": text}))
""", encoding="utf-8")
            begin = lambda how, **by: G._begin(how, text="a brief", until=1, jobs=str(jobs), **by)  # noqa: E731
            with mock.patch.object(G, "_route", lambda *argv: [sys.executable, str(script), str(jobs), *argv]):
                for by in ({"slug": "discussion-guest-ab"}, {"attempt": "att-1"}):
                    jobs.write_text("")
                    began = time.monotonic()
                    self.assertEqual(begin("hosts", **by), {"state": "running", "route_id": "rt-1", "unit_attempt_id": "att-1", "model": "m"})
                    self.assertLess(time.monotonic() - began, 1.9)
                    G.hosted()
                    self.assertGreaterEqual(time.monotonic() - began, 1.9)
                jobs.write_text("")
                self.assertEqual(G._why(begin("refused", slug="discussion-guest-ab")), "no-seat")
                self.assertEqual(G._why(begin("broken", slug="discussion-guest-ab")), "capability-route: it broke")
                self.assertEqual(G._HOSTED, [])

    def test_5_the_launch_carries_the_end_and_the_watcher_stops_it_then(self):
        import dispatch_contract_rows as rows
        with mock.patch.object(rows.subprocess, "Popen") as launch, mock.patch.object(rows, "end_with_test"), \
                mock.patch.dict(os.environ, {G.UNTIL: "1900000000"}):
            launch.return_value.pid = 7
            source = Path(rows.__file__).read_text(encoding="utf-8")
            self.assertIn('"--run-until", watcher_env["%s"]' % G.UNTIL, source)
        spec = importlib.util.spec_from_file_location("_three_1222_watch", ROOT / "utilities/dispatch-reap-watch.py")
        watch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(watch)
        import route_parent_close
        worker = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(worker.kill)
        stopped = []

        def stop(_jobs, attempt):
            stopped.append(attempt)
            worker.terminate(), worker.wait()
            return [attempt]
        meta = {"dispatch_depth": "2", "pid_observer_ns": watch.process_namespace_identity()}
        args = mock.Mock(jobs=Path("/nonexistent"), attempt_id="att-x", pid=worker.pid, pid_start=watch.process_start_ticks(worker.pid),
                         pgid=worker.pid, interval=0.02, parent_recheck_interval=0.02, run_until=time.time() + 0.3, drain_interval_max=0.1)
        began = time.time()
        with mock.patch.object(watch, "attempt_record", return_value=(["", "open", "", "", "", ""], meta)), \
                mock.patch.object(watch, "exact_binding", side_effect=[True, False]), mock.patch.object(watch, "attempt_scan_namespace_authority", return_value=True), \
                mock.patch.object(watch, "launched_attempt_identity", return_value=()), \
                mock.patch.object(route_parent_close, "stop_past_end", stop), mock.patch.object(route_parent_close, "stop_called_workers"):
            self.assertEqual(watch.watch(args), 65)
        self.assertEqual(stopped, ["att-x"])
        self.assertGreaterEqual(time.time() - began, 0.3)


    def test_5_one_held_in_the_foreground_waits_no_longer_than_its_end(self):
        from dispatch_lifecycle import FOREGROUND_TIMEOUT_DEFAULT, timeout_by_end
        with mock.patch.object(time, "time", return_value=1000.0):
            self.assertEqual([timeout_by_end(given, {G.UNTIL: until}) for given, until in (
                (0, "2800"), (60, "2800"), (0, "900"), (0, ""), (60, "soon"))], [1800.0, 60, 1.0, 0, 60])
        self.assertGreater(FOREGROUND_TIMEOUT_DEFAULT, 1800)
        source = (ROOT / "utilities/dispatch_headless_main.py").read_text(encoding="utf-8")
        self.assertLess(source.index("args.foreground_timeout = timeout_by_end("), source.index("h.begin_finite_watchdog(args.foreground_timeout)"))


class ThePanel(Three, rounds.ThePanel):
    for _name in [name for name in dir(rounds.ThePanel) if name.startswith("test_")]:
        locals()[_name] = None

    @classmethod
    def setUpClass(cls):
        rounds.ThePanel.setUpClass.__func__(cls)

    def test_1_who_is_new_stands_once(self):
        root, other = self.third()
        box = "\n".join(self.box())
        for words in ("3차 · 도는 중", "[83] ─ [c2] [e5]  새로 들어옴", "2차 결론 " + rounds.GITHUB, "내 말씀 「그림은 다른 모델 의견도 듣자」", "다음 [c2] [e5] 답할 차례"):
            self.assertIn(words, box)
        self.assertNotIn("받음 ✓", box)
        self.assertEqual(self.model()["discussions"], [])
        self.answers(root, B, "GitHub에 둡니다", partial=True)
        self.assertIn("다음 [e5] 답할 차례", "\n".join(self.box()))
        self.answers(other, D, "폴더에 둡니다", partial=True)
        self.assertIn("모두 받음 ✓", "\n".join(self.box()))
        self.assertIn("다음 [83] 답할 차례", "\n".join(self.box()))
        self.cross(root, other)
        self.answers(root, B, "둘 다"), self.answers(other, D, "GitHub")
        self.assertIn("다음 [83] 종합할 차례", "\n".join(self.box()))
        self.synthesize(root)
        self.assertIn("3차 결론 그림도 GitHub에 둔다", "\n".join(self.box()))
        self.opened("bee", "옛 그림은?", "--with", "dee")
        self.assertIn("[83] ─ [c2] [e5]", "\n".join(self.box()))
        self.assertNotIn("새로 들어옴", "\n".join(self.box()))

    def test_8_a_temporary_member_in_the_box_and_the_record_opened(self):
        self.begin()
        first = self.opened("bee", "어디에?")
        self.receive(first), self.final(first, rounds.NAS)
        root, other = self.pair(self.opened("bee", "그림은요?", "--with", "temporary"))
        self.discuss("say", "비용도 봐 줘")
        for width in (60, 80):
            with self.subTest(width=width):
                lines = self.box(width)
                self.assertIn("[83] ─ [c2] [opencode 임시]  새로 들어옴", "\n".join(lines))
                self.assertIn("[c2] 아직 [opencode 임시] 다음 차례", "\n".join(lines))
                self.assertLessEqual(max(sum(2 if ord(c) > 0x2e7f else 1 for c in line) for line in lines), width)
        self.leg.ends(ANSWER)
        self.answers(root, B, "GitHub에 둡니다", partial=True)
        for columns in (60, 80):
            rows, _hits = self.popup(columns)
            text = "\n".join(rows)
            self.assertIn("[opencode 임시] 일부 답", text)
            order = [text.index(words) for words in ("[83] 여는 글", "[opencode 임시] 일부 답", "[c2] 일부 답")]
            self.assertEqual(order, sorted(order), text)
        self.cross(root, other)
        self.leg.ends(note="dead-capacity")
        self.assertIn("[opencode 임시] 답하지 못함 · 사용량이 막힘", "\n".join(self.box(60)))
        self.assertIn("다음 [c2] 답할 차례", "\n".join(self.box(60)))


if __name__ == "__main__":
    unittest.main()
