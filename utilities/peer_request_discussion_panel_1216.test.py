#!/usr/bin/env python3
"""12-16: what people see of a discussion opened through the real commands (display only; the turns, records and delivery unchanged).

1. a session in a three-session discussion reads the second record and the root with its own (`_request_views`' `group`), so its panel
   draws one box with both sessions' turns, as the opener's does;
2. the receiving window's notice line carries `토론 · 마감 HH:MM` after the title, its head still `[요청 `;
3. the receiving model's guidance names only the answers its turn takes: the opening of a three-session discussion a partial answer or a
   refusal (never a final one), a two-session one any, the follow-up a final answer (with what remains and the evidence) or a refusal;
4. Fleet's LINKS reads `DISCUSSION` for a discussion's records, `REQUEST` for an ordinary request.
5. (12-16, the review of #2533) the opener ends a three-session discussion with a new revision of the first ID (`--rev`): its box reads ended
   with the saved summary's conclusion in the opener's window and in the window of the session left on the opening, whose record (still open)
   is a request row again; that session's answer after it ended is late, and reads so; past the deadline the conclusion still stands;
6. a synthesis written with `--synthesis --body-file` in another form than `결론: <value>` reads its conclusion, never `✕`, and the popup
   carries it whole with its step in the timeline;
7. a window that took over a session in a discussion draws its own number bold, and `다음:` names it when the turn is that session's;
8. (the reviews of #2537) only what the synthesis begins with is read, in the box and in the timeline's synthesis step: label lines (a
   label alone takes the text line under it, a dash says none), else `synthesis: <its first sentence>`, else (a heading, a quote, a fence)
   nothing; blank lines and `종합` alone are passed by;
9. the timeline of an ended discussion: a cancel or a refusal of a record's later (ordinary) revision is not its step, a record its opener
   revised keeps the answers its opening took, with no synthesis written and no conclusion there is no synthesis step, and the synthesis a
   new revision wrote stands at that revision, before a later cancel of the other record;
10. `show` guides the opener's synthesis with its first line `결론: …` (in the person's language), a guide only;
11. the opener's follow-up that has not reached a session reads so in the opener's box, and no final answer is owed by that session
    until it arrives;
12. an automatic summary is stored as who and which step and read in the reader's language (box and `show`); an older record's
    sentence is read as it stands.
"""

import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py")
    os.execv(sys.executable, [sys.executable, runner, "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import importlib.util
import io
import re
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


def load_fixture(name):
    spec = importlib.util.spec_from_file_location("_panel_1216_" + name, Path(__file__).with_name(name + ".test.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


requests = load_fixture("peer_request")
A, B, B2, D = requests.A, requests.B, requests.B2, requests.D
pr, pm, steward = requests.pr, requests.peer_message, requests.peer_steward
import peer_request_cmd as pc  # noqa: E402
import session_shell  # noqa: E402
from fleet import session_panel  # noqa: E402
from fleet.explorer import live  # noqa: E402

TAGS = {A[1]: "[aa]", B[1]: "[bb]", B2[1]: "[b2]", D[1]: "[dd]"}


def tag_of(harness, sid):
    return TAGS.get(sid)


class DiscussionShown(requests.Fixture):
    def cli(self, who, *argv):
        self.caller = who
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                rc = steward.main(argv)
            except SystemExit as exc:
                rc = exc.code
        return rc, output.getvalue()

    def open_pair(self):
        rc, out = self.cli(A, "request", "bee", "How should a run recover?", "--discuss-with", "dee")
        self.assertEqual(rc, 0, out)
        ids = tuple(dict.fromkeys(re.findall(r"\brequest=(rq-[0-9a-f]{6})\b", out)))
        self.assertEqual(len(ids), 2, out)
        return ids

    def partial(self, rq, who):
        self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["transfer_ref"], who))
        rc, out = self.report(who, rq, rev=1, partial=True, result="Keep one retry", remaining="Crash")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.ack(pc._field(out, "ref"), A))

    def test_1_a_session_in_it_reads_both_records(self):
        root, second = self.open_pair()
        self.partial(root, B)
        views, watched = session_shell._request_views(B[0], B[1], time.time())
        view = next(v for v in views if v["record"]["id"] == root)
        self.assertEqual([r["id"] for r in view["group"]], [root, second])
        self.assertTrue(any(path.endswith(second + ".json") for path in watched), watched)
        box, = session_panel.discussion_rows(views, time.time(), tag_of, own=B)
        self.assertEqual(box["id"], root)
        self.assertEqual([m["tag"] for m in box["members"]], ["bb", "dd"])
        self.assertEqual([[t["mark"] for t in m["turns"]] for m in box["members"]], [["✓", "·", "·"], ["·", "·", "·"]])
        self.assertEqual(([e["tag"] for e in box["next"]["who"]], box["next"]["word"]), (["dd"], session_panel.ui_text(
            "fleet.session_panel.request_state_partial")))
        self.assertEqual([m.get("me", False) for m in box["members"]], [True, False])
        # The opener's window: its two records, one box.
        with mock.patch.object(pr, "discussion_records", wraps=pr.discussion_records) as read_pair:
            mine, watched = session_shell._request_views(A[0], A[1], time.time())
        read_pair.assert_called_once()
        self.assertEqual(set(read_pair.call_args.kwargs["known"]), {root, second})
        self.assertEqual(len(watched), len(set(watched)), watched)
        self.assertEqual(len([v for v in mine if v["record"]["id"] in (root, second)]), 2)
        box, = session_panel.discussion_rows(mine, time.time(), tag_of, own=A)
        self.assertTrue(box["opener"].get("me"))
        rows = session_panel.request_rows(mine, time.time(), tag_of)
        self.assertEqual({r["discussion"] for r in rows}, {root})

    def test_closed_pairs_stop_reading_after_afterglow_and_unseen_replies(self):
        root, second = self.open_pair()
        for rq, who in ((root, B), (second, D)):
            self.partial(rq, who)
        finals = []
        for rq, who in ((root, B), (second, D)):
            rc, out = self.request(A, rq, "Does that also work after interruption?")
            self.assertEqual(rc, 0, out)
            self.assertTrue(self.ack(pc._field(out, "ref"), who))
            rc, out = self.report(who, rq, rev=1, result="Use one retry")
            self.assertEqual(rc, 0, out)
            finals.append(pc._field(out, "ref"))
        record = pr.load(root)
        now = record["discussion_deadline"] + 16 * 60
        summary = "결론: Use one retry\n남은 이견: Crash\n근거: final reports"
        rc, out = self.cli(A, "request", root, summary, "--synthesis")
        self.assertEqual(rc, 0, out)

        # The opener still sees the pair while a final reply is unseen, even outside the time window.
        views, _ = session_shell._request_views(*A, now)
        box, = session_panel.discussion_rows(views, now, tag_of, own=A)
        self.assertTrue(box["done"])
        for ref in finals:
            self.assertTrue(self.ack(ref, A))
        for who in (A, B, D):
            with self.subTest(who=who), mock.patch.object(pr, "discussion_records", wraps=pr.discussion_records) as read_pair:
                views, watched = session_shell._request_views(*who, now)
                self.assertTrue(views)
                self.assertEqual(len(watched), len(set(watched)), watched)
                read_pair.assert_not_called()
                self.assertFalse(session_panel.discussion_rows(views, now, tag_of, own=who))

        # A fresh write to the root keeps the synthesis visible in the second member's window.
        # Its own record and the original deadline are still outside the afterglow.
        record = pr.load(root)
        record["updated"] = now - 60
        path = pr._record_path(root)
        pr._atomic_write(path, record)
        os.utime(path, (record["updated"], record["updated"]))
        views, watched = session_shell._request_views(*D, now)
        box, = session_panel.discussion_rows(views, now, tag_of, own=D)
        self.assertEqual([r["text"] for r in box["lines"]], ["Use one retry", "Crash", "final reports"])
        self.assertEqual(watched.count(str(path)), 1)

    def word(self, key, **fields):
        return session_panel.ui_text("fleet.session_panel." + key, **fields)

    def boxes(self, who, now):
        views, _ = session_shell._request_views(who[0], who[1], now)
        return session_panel.discussion_rows(views, now, tag_of, own=who), session_panel.request_rows(views, now, tag_of)

    def test_5_a_new_revision_ends_the_three_session_discussion(self):
        root, second = self.open_pair()
        self.partial(root, B)
        self.assertTrue(self.ack(pr.load(second)["revisions"][0]["transfer_ref"], D))
        rc, out = self.cli(A, "request", root, "A new direction for bee", "--rev", "v2")
        self.assertEqual(rc, 0, out)
        summary = pr.load(root)["discussion_pair"]["summary"]
        self.assertEqual(summary["result"], ["Keep one retry"], summary)
        self.assertEqual(pr.load(second)["state"], "open")
        now = time.time()
        for who in (A, D):
            (box,), rows = self.boxes(who, now)
            self.assertEqual((box["id"], box["done"], box["mark"], box["next"]), (root, True, "✓", None), who)
            self.assertEqual(box["lines"][0], {"label": self.word("discussion_result"), "text": "Keep one retry"}, who)
            # (The record left on the opening is open: its row is the request row the requests tab draws again, `소통 1` for [dd].)
            row = next(r for r in rows if r["id"] == second)
            self.assertEqual((row["discussion"], row["state"]), (root, "open"), who)
        self.assertEqual(self.boxes(B, now)[0], [])
        # [dd] answers as it is still asked to: the answer is late, and the opener reads it so.
        rc, out = self.report(D, second, rev=1, partial=True, result="dd late answer")
        self.assertEqual(rc, 0, out)
        self.assertEqual([r["late"] for r in pr.load(second)["reports"]], [True])
        (box,), rows = self.boxes(A, time.time())
        late = self.word("request_late")
        self.assertEqual(box["popup"]["timeline"][-1]["text"],
                         " · ".join([late, self.word("request_state_partial"), "dd late answer"]))
        self.assertEqual(box["popup"]["timeline"][-2]["text"], self.word("discussion_synthesis") + " · Keep one retry")
        row = next(r for r in rows if r["id"] == second)
        self.assertTrue(any("1(%s)" % late in value for _label, value, _tone in row["details"]), row["details"])
        # Past the deadline: [dd]'s record cancelled at it; the saved conclusion stands.
        deadline = pr.load(second)["discussion_deadline"]
        with mock.patch.object(pr.time, "time", return_value=deadline + 5):    # (settled as the deadline passes)
            pr.settle(second, now=deadline + 5)
        self.assertEqual(pr.load(second)["state"], "cancelled")
        for who in (A, D):
            (box,), _rows = self.boxes(who, deadline + 60)
            self.assertEqual((box["mark"], box["lines"][0]["text"]), ("✓", "Keep one retry"), who)

    def test_6_a_written_synthesis_in_any_form(self):
        for body, result in (("결론:\n재시도는 한 번만 한다.\n남은 이견: 없음", "재시도는 한 번만 한다."),
                             ("## 종합\n\n**결론:** 재시도는 한 번만 한다.", "재시도는 한 번만 한다."),
                             ("Conclusion: retry once\nDissent: crash path\nBasis: log.md", "retry once")):
            with self.subTest(body=body):
                root, second = self.open_pair()
                for rq, who in ((root, B), (second, D)):
                    self.partial(rq, who)
                for rq, who in ((root, B), (second, D)):
                    rc, out = self.report(who, rq, rev=1, reject="done")
                    self.assertEqual(rc, 0, out)
                    self.ack(pc._field(out, "ref"), A)
                path = Path(os.environ["TMPDIR"]) / "synthesis.txt"
                path.write_text(body)
                rc, out = self.cli(A, "request", root, "--body-file", str(path), "--synthesis")
                self.assertEqual(rc, 0, out)
                boxes, _rows = self.boxes(A, time.time())
                box = next(b for b in boxes if b["id"] == root)
                self.assertEqual((box["mark"], box["lines"][0]["text"]), ("✓", result))
                self.assertEqual(box["popup"]["synthesis"], body.splitlines())
                self.assertEqual(box["popup"]["timeline"][-1]["text"], self.word("discussion_synthesis") + " · " + result)

    def test_7_a_window_that_took_over_a_session_in_it(self):
        root, second = self.open_pair()
        self.assertTrue(self.ack(pr.load(root)["revisions"][0]["transfer_ref"], B))
        self.successors[B] = (B2[1], B2[0])
        (box,), _rows = self.boxes(B2, time.time())
        self.assertEqual(box["id"], root)
        self.assertEqual([(m["tag"], m.get("me", False)) for m in box["members"]], [("b2", True), ("dd", False)])
        self.assertEqual([(e["tag"], e.get("me", False)) for e in box["next"]["who"]], [("b2", True), ("dd", False)])
        # (The opener's window still names the session it opened it with, as its request row does.)
        (box,), _rows = self.boxes(A, time.time())
        self.assertEqual([m["tag"] for m in box["members"]], ["bb", "dd"])

    def closed_pair(self):
        root, second = self.open_pair()
        for rq, who in ((root, B), (second, D)):
            self.partial(rq, who)
        for rq, who in ((root, B), (second, D)):
            rc, out = self.report(who, rq, rev=1, reject="stop")
            self.assertEqual(rc, 0, out)
            self.ack(pc._field(out, "ref"), A)
        return root, second

    def synthesize(self, root, body):
        path = Path(os.environ["TMPDIR"]) / "synthesis.txt"
        path.write_text(body)
        rc, out = self.cli(A, "request", root, "--body-file", str(path), "--synthesis")
        self.assertEqual(rc, 0, out)

    def test_8_only_what_a_synthesis_begins_with_is_read(self):
        result, synthesis, evidence, remaining = (self.word("discussion_result"), self.word("discussion_synthesis") + ":",
                                                  self.word("discussion_evidence"), self.word("discussion_remaining"))
        once = "재시도는 한 번만 한다."
        # (the synthesis written, the box's lines, then the mark and the timeline's last step when they are not `✓` and
        # `synthesis · <the first line's value>`)
        for body, lines, *other in (
                # (the third review: a participant's section, a title or a section begins it, and nothing stands)
                ("## dd의 입장\n결론: 세 번 재시도한다.\n\n## 종합\n결론: 합의하지 못했다.", []),
                ("## 각 입장\n- 결론: 세 번\n- 근거: bb\n\n## 결론\n" + once, []),
                ("## dd의 입장\n세 번 재시도해야 한다.", []),
                ("# 재시도 정책 토론\n결론: 한 번만 한다.", []),
                ("## 배경\n재시도 정책이 두 갈래였다.\n\n## 결론\n" + once, []),
                # (`종합` alone is passed by)
                ("## 종합\n결론: 한 번만 한다.", [(result, "한 번만 한다.")]),
                ("**종합**\n\n결론: " + once, [(result, once)]),
                ("종합:\n결론: 재시도는 한 번", [(result, "재시도는 한 번")]),
                ("## 결론\n한 번만 한다.", [(result, "한 번만 한다.")]),
                ("합의에 이르지 못했다.\n```\n결론: PASS\n```", [(synthesis, "합의에 이르지 못했다.")]),
                ("종합: 한 번만 재시도한다.", [(synthesis, "한 번만 재시도한다.")]),
                ("> 결론: 세 번 재시도한다. (dd의 주장, 채택 안 함)\n\n## 결론\n" + once, []),
                ("```\n" + once + "\n```", []),
                # (a dash says none and takes nothing; the automatic form)
                ("결론: -\n\ndd는 세 번을 주장했지만 채택하지 않았다.", [], "✕"),
                ("결론: 한 번\n남은 이견: -\n\n두 세션 모두 로그를 확인했다.", [(result, "한 번")]),
                ("결론: -\n남은 이견: [bb] 최종 답\n근거: -", [(remaining, "[bb] 최종 답")], "✕", None),
                ("결론: 한 번\n남은 이견: 없음\n근거: rq-1 판 1 답 1", [(result, "한 번"), (remaining, "없음"), (evidence, "rq-1 판 1 답 1")]),
                # (the first review's six forms and the second's four)
                ("## 근거\n- 로그에 충돌 2건\n## 결론\n" + once, [(result, once), (evidence, "로그에 충돌 2건")]),
                ("**결론**\n" + once, [(result, once)]),
                ("결론\n" + once, [(result, once)]),
                ("***\n" + once, [(synthesis, once)]),
                ("---\n" + once, [(synthesis, once)]),
                ("## 배경\n```\n결론: PASS\n```\n## 결론\n합의하지 못했다.", []),
                ("합의 못 함. 템플릿:\n```\n## 결론\n<여기에 적기>\n```", [(synthesis, "합의 못 함. 템플릿:")]),
                # (the guide's form, and another language's label)
                ("결론: " + once + "\n\n## 배경\n재시도 정책이 두 갈래였다.", [(result, once)]),
                ("## Conclusion\nretry once", [(result, "retry once")])):
            with self.subTest(body=body):
                root, _second = self.closed_pair()
                self.synthesize(root, body)
                boxes, _rows = self.boxes(A, time.time())
                box = next(b for b in boxes if b["id"] == root)
                mark = other[0] if other else "✓"
                said = other[1] if len(other) > 1 else self.word("discussion_synthesis") + (" · " + lines[0][1] if lines else "")
                self.assertEqual(box["mark"], mark)
                self.assertEqual([(l["label"], l["text"]) for l in box["lines"]], lines)
                steps = [s["text"] for s in box["popup"]["timeline"] if s["text"].startswith(self.word("discussion_synthesis"))]
                self.assertEqual(steps, [said] if said else [])

    def test_9_a_cancel_after_a_new_revision_is_not_the_discussions(self):
        cancelled = self.word("request_state_cancelled")
        # The opener revised the root and later cancelled that ordinary request: no cancel step in the discussion.
        root, second = self.open_pair()
        self.partial(root, B)
        self.partial(second, D)
        self.assertEqual(self.cli(A, "request", root, "A new direction", "--rev", "v2")[0], 0)
        rc, out = self.cli(A, "request", root, "--cancel", "--reason", "no longer needed")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr.load(root)["state"], "cancelled")
        box = next(b for b in self.boxes(A, time.time())[0] if b["id"] == root)
        self.assertFalse([s for s in box["popup"]["timeline"] if s["text"].startswith(cancelled)], box["popup"]["timeline"])
        self.assertEqual([[t["mark"] for t in m["turns"]] for m in box["members"]], [["✓", "·", "·"], ["✓", "·", "·"]])

    def test_9_a_revised_second_record_keeps_its_answers(self):
        # The opener revised the second record: [dd]'s answer to the opening stays in the discussion's timeline.
        root, second = self.open_pair()
        self.partial(root, B)
        self.partial(second, D)
        self.assertEqual(self.cli(A, "request", second, "A new direction for dee", "--rev", "v2")[0], 0)
        for who in (A, B):
            box = next(b for b in self.boxes(who, time.time())[0] if b["id"] == root)
            self.assertEqual([s["who"]["tag"] for s in box["popup"]["timeline"]
                              if s["text"].startswith(self.word("request_state_partial"))], ["bb", "dd"], who)

    def test_9_the_synthesis_step_stands_when_a_new_revision_wrote_it(self):
        # The opener revised the second record (the summary is written then), then cancelled the root: the synthesis, then the cancel.
        cancelled, synthesis = self.word("request_state_cancelled"), self.word("discussion_synthesis")
        root, second = self.open_pair()
        self.partial(root, B)
        self.partial(second, D)
        self.assertEqual(self.cli(A, "request", second, "A new direction for dee", "--rev", "v2")[0], 0)
        time.sleep(0.05)
        rc, out = self.cli(A, "request", root, "--cancel", "--reason", "drop")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr.load(root)["state"], "cancelled")
        box = next(b for b in self.boxes(A, time.time())[0] if b["id"] == root)
        words = [s["text"].split(" · ")[0] for s in box["popup"]["timeline"]]
        self.assertIn(synthesis, words)
        self.assertIn(cancelled, words)
        self.assertLess(words.index(synthesis), words.index(cancelled), box["popup"]["timeline"])

    def test_9_no_synthesis_step_without_one(self):
        synthesis = self.word("discussion_synthesis")
        # Nobody wrote a synthesis and none of it concluded (cancelled, or past the deadline with no answer): no synthesis step.
        root, second = self.open_pair()
        self.assertEqual(self.cli(A, "request", root, "--cancel", "--reason", "drop")[0], 0)
        box = next(b for b in self.boxes(A, time.time())[0] if b["id"] == root)
        self.assertEqual((box["done"], box["mark"]), (True, "✕"))
        self.assertFalse([s for s in box["popup"]["timeline"] if s["text"].startswith(synthesis)], box["popup"]["timeline"])
        root, second = self.open_pair()
        deadline = pr.load(root)["discussion_deadline"]
        with mock.patch.object(pr.time, "time", return_value=deadline + 2):
            pr.maintain(now=deadline + 2)
        box = next(b for b in self.boxes(A, deadline + 60)[0] if b["id"] == root)
        self.assertFalse([s for s in box["popup"]["timeline"] if s["text"].startswith(synthesis)], box["popup"]["timeline"])

    def test_10_show_guides_the_synthesis_first_line(self):
        root, _second = self.closed_pair()
        for lang, placeholder in (("en", "synthesis, first line conclusion: …"), ("ko", "종합, 첫 줄은 결론: …")):
            with self.subTest(lang=lang), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                rc, shown = self.show(A, root)
                self.assertEqual(rc, 0, shown)
                self.assertIn('next=%s %s "<%s>" --synthesis' % (pr.REQUEST_COMMAND, root, placeholder), shown.splitlines())

    def test_11_an_undelivered_follow_up_reads_so_in_the_openers_box(self):
        root, second = self.open_pair()
        self.partial(root, B)
        self.partial(second, D)
        self.hold = True
        rc, out = self.cli(A, "request", root, "what dee said")
        self.assertEqual(rc, 0, out)
        self.hold = False
        ref, = pr.load(root)["revisions"][0]["followups"]
        self.assertEqual(pm._read_pending(ref)["state"], "pending")
        views, watched = session_shell._request_views(A[0], A[1], time.time())
        self.assertIn(str(pm._pending_path(ref)), watched)
        box, = session_panel.discussion_rows(views, time.time(), tag_of, own=A)
        bee, dee = box["members"]
        self.assertEqual(bee["delivery"]["head"], session_panel.ui_text("peer.delivery.waiting"))
        self.assertNotIn("delivery", dee)
        # No final answer is owed by [bb] yet: the next turn is the opener's follow-up to [dd].
        self.assertEqual(([e["tag"] for e in box["next"]["who"]], box["next"]["word"]), (["aa"], self.word("discussion_followup")))
        self.assertTrue(self.ack(ref, B))
        views, _ = session_shell._request_views(A[0], A[1], time.time())
        box, = session_panel.discussion_rows(views, time.time(), tag_of, own=A)
        self.assertNotIn("delivery", box["members"][0])
        self.assertEqual(([e["tag"] for e in box["next"]["who"]], box["next"]["word"]), (["bb"], self.word("request_state_final")))

    def test_12_an_automatic_summary_is_worded_in_the_readers_language(self):
        root, second = self.open_pair()
        self.partial(root, B)
        rc, out = self.cli(A, "request", root, "--cancel")
        self.assertEqual(rc, 0, out)
        record = pr.load(root)
        bee = pr._name(record["recipient"])
        summary = record["discussion_pair"]["summary"]
        self.assertEqual(summary, {"result": ["Keep one retry"], "evidence": [{"id": root, "n": 1}], "remaining": [
            {"who": bee, "stage": "final"}, "Crash", {"who": pr._name(pr.load(second)["recipient"]), "stage": "final"}]})
        for stored in (summary, record["cancel"]["summary"]):
            self.assertIsInstance(stored, dict)
        for lang, final, evidence, label in (("en", "final answer", "%s rev 1 report 1" % root, "dissent:"),
                                             ("ko", "최종 답", "%s 판 1 답 1" % root, "남은 이견:")):
            with self.subTest(lang=lang), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                (box,), _rows = self.boxes(A, time.time())
                lines = {line["label"]: line["text"] for line in box["lines"]}
                self.assertEqual(lines[label], "[bb] %s · Crash · [dd] %s" % (final, final))
                self.assertEqual(lines[self.word("discussion_evidence")], evidence)
                self.assertEqual(box["mark"], "✓")
                self.assertNotIn("synthesis", box["popup"])
                rc, shown = self.show(A, root)
                self.assertIn("%s [%s] %s · Crash" % (label, bee, final), shown)
                self.assertIn(evidence, shown)
        # An older record holds the sentence itself: it is read as it stands, in any language.
        old = "결론: Keep one retry\n남은 이견: [%s] 최종 답\n근거: %s 판 1 답 1" % (bee, root)
        for rq in (root, second):
            stored = pr.load(rq)
            stored["cancel"]["summary"] = old
            if rq == root:
                stored["discussion_pair"]["summary"] = old
            pr._store(stored)
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            (box,), _rows = self.boxes(A, time.time())
            self.assertEqual([line["text"] for line in box["lines"]],
                             ["Keep one retry", "[bb] 최종 답", "%s 판 1 답 1" % root])
            rc, shown = self.show(A, root)
            self.assertIn(old, shown)

    def test_2_the_notice_line_says_discussion_and_deadline(self):
        root, _second = self.open_pair()
        record = pr.load(root)
        line = pr.render_line(record, "request", revision=1)
        deadline = time.strftime("%H:%M", time.localtime(record["discussion_deadline"]))
        self.assertTrue(line.startswith("[요청 %s] " % root), line)
        self.assertIn(" │ 토론 · 마감 %s │ " % deadline, line)
        self.assertEqual(pr._PREFIX_KIND[-6][0], "[요청 ")       # the kind is still read from the head
        rc, out = self.request(A, "bee", "an ordinary request")
        self.assertEqual(rc, 0, out)
        plain = pr.load(pc._field(out, "request"))
        self.assertNotIn("토론", pr.render_line(plain, "request", revision=1))

    def test_3_the_guidance_names_the_answers_of_the_turn(self):
        root, _second = self.open_pair()
        cmds = pr.report_commands(root, 1)
        opening = pm._discussion_turn_guidance(pr, root, {"revision": 1, "role": "request"}, cmds)
        self.assertIn(cmds["partial"], opening)
        self.assertIn(cmds["reject"], opening)
        self.assertNotIn(cmds["final"] + " ", opening.replace(cmds["partial"], ""))
        self.assertNotIn(cmds["final"] + "`", opening.replace(cmds["partial"], ""))
        rc, out = self.cli(A, "request", "bee", "two of us", "--discussion")
        self.assertEqual(rc, 0, out)
        two = pc._field(out, "request")
        cmds2 = pr.report_commands(two, 1)
        self.assertTrue(self.ack(pr.load(two)["revisions"][0]["transfer_ref"], B))
        for lang, fields in (("en", ' --remaining "<remaining dissent>" --artifact "<evidence>"'),
                             ("ko", ' --remaining "<남은 이견>" --artifact "<근거>"')):
            with self.subTest(lang=lang), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                followup = pm._discussion_turn_guidance(pr, root, {"revision": 1, "role": "followup"}, cmds)
                self.assertIn(cmds["final"] + fields, followup)
                self.assertIn(cmds["reject"], followup)
                self.assertNotIn(cmds["partial"], followup)
                both = pm._discussion_turn_guidance(pr, two, {"revision": 1, "role": "request"}, cmds2)
                for kind in ("partial", "reject"):
                    self.assertIn(cmds2[kind], both)
                rc, shown = self.show(B, two)
                self.assertEqual(rc, 0, shown)
                final = cmds2["final"] + fields
                self.assertIn("report-final: " + final, shown)
                self.assertIn(final, both)
        rc, out = self.request(A, "bee", "an ordinary request")
        plain = pc._field(out, "request")
        self.assertEqual(pm._discussion_turn_guidance(pr, plain, {"revision": 1, "role": "request"}, pr.report_commands(plain, 1)), "")
        # The whole guidance the received line gets: the discussion's, from the sealed transfer.
        ref = pr.load(root)["revisions"][0]["transfer_ref"]
        text = (pm._read_pending(ref) or {}).get("text") or ""
        self.assertIn(" │ 토론 · 마감 ", text)
        guidance = pm._request_receiver_guidance(text, {"harness": B[0], "session_id": B[1]})
        self.assertTrue(guidance.startswith("Peer discussion %s" % root), guidance)
        self.assertIn(cmds["partial"], guidance)
        self.assertNotIn("(final)", guidance)

    def test_4_links_read_discussion(self):
        root, second = self.open_pair()
        rc, out = self.request(A, "bee", "an ordinary request")
        plain = pc._field(out, "request")
        records = {rid: pr.load(rid) for rid in (root, second, plain)}
        ends = {A[1]: ("aa", "claude"), B[1]: ("bb", "codex"), D[1]: ("dd", "opencode")}
        links = live._one_request_line([], lambda sid, harness: ends.get(sid), {"requests": records}, time.time())
        kinds = {(link[0][0], link[1][0]): link[2] for _stamp, link in links}
        self.assertEqual(kinds[("aa", "dd")], "DISCUSSION")
        # (The newest record of a pair stands: the ordinary request [aa] sent [bb] after the discussion.)
        self.assertEqual(kinds[("aa", "bb")], "REQUEST")
        from fleet.explorer import peers
        self.assertEqual(peers.link_kind_text("DISCUSSION"), "DISCUSSION")
        self.assertEqual(peers.LINK_KIND_KEYS["DISCUSSION"], "label")


if __name__ == "__main__":
    unittest.main()
