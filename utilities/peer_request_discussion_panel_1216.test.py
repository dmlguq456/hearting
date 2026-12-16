#!/usr/bin/env python3
"""12-16: what people see of a discussion opened through the real commands (display only; the turns, records and delivery unchanged).

1. a session in a three-session discussion reads the second record and the root with its own (`_request_views`' `group`), so its panel
   draws one box with both sessions' turns, as the opener's does;
2. the receiving window's notice line carries `토론 · 마감 HH:MM` after the title, its head still `[요청 `;
3. the receiving model's guidance names only the answers its turn takes: the opening of a three-session discussion a partial answer or a
   refusal (never a final one), a two-session one any, the follow-up a final answer (with what remains and the evidence) or a refusal;
4. Fleet's LINKS reads `DISCUSSION` for a discussion's records, `REQUEST` for an ordinary request.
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
A, B, D = requests.A, requests.B, requests.D
pr, pm, steward = requests.pr, requests.peer_message, requests.peer_steward
import peer_request_cmd as pc  # noqa: E402
import session_shell  # noqa: E402
from fleet import session_panel  # noqa: E402
from fleet.explorer import live  # noqa: E402

TAGS = {A[1]: "[aa]", B[1]: "[bb]", D[1]: "[dd]"}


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
