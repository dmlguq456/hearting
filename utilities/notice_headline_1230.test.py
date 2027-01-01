#!/usr/bin/env python3
"""Run notices show their outcome first without changing their retained body."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dispatch_session_sweep as sweep
import resource_progress as progress
import session_notice
import dispatch_pending_delivery as pending
import dispatch_recipient_receipt as recipient


class HeadlineDelivery(unittest.TestCase):
    def receipt(self, code=None, *, event="final", run_id="r1", headline=True):
        run = {"run_id": run_id, "status": "exited" if event == "final" else "running", "exit_code": code}
        obs = {"elapsed_seconds": 54, "summary": {}, "undeclared": "not-declared"}
        if event == "checkpoint":
            obs.update(elapsed_seconds=3720, planned_seconds=7200, predicted_total_seconds=7920,
                       summary={"metric": "loss", "latest": {"value": .31, "epoch": 8},
                                "best": {"value": .29, "epoch": 6}})
        text = progress._notice_texts(run, event, obs, "/fixture/run.json", [])[0]
        receipt = {"schema_version": 1, "kind": "notice", "key": f"experiment:{run_id}:{event}:a:1:claude:s",
                   "subject": f"experiment {event} (1/1)", "text": text, "required_action": "read-notice"}
        if code == 0 and event == "final":
            receipt["subject"] = session_notice.quiet_subject(receipt["subject"])
        if headline:
            receipt["headline"] = progress._run_headline(run, event, obs, {"info": {"name": "DOA evaluation"}})
        return receipt

    def render(self, receipts, lang, **options):
        records = [{"delivery_id": f"delivery-{i}", "receipt": value} for i, value in enumerate(receipts)]
        with mock.patch.object(session_notice, "_run_state", return_value=None), \
             mock.patch.object(sweep, "_experiment_run_state", return_value=None):
            return sweep.delivery_context([(Path("/fixture"), records)], lang=lang, **options)

    def test_outcomes_and_checkpoint_start_the_delivery(self):
        for language in ("Korean", "English"):
            with self.subTest(language=language), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                for code in (None, 0, 1):
                    receipt = self.receipt(code)
                    text = self.render([receipt], "ko" if language == "Korean" else "en")
                    self.assertEqual(text.splitlines()[0], receipt["headline"])
                    self.assertIn("DOA evaluation", receipt["headline"])
                    self.assertIn("54초" if language == "Korean" else "54 s", receipt["headline"])
                    self.assertIn({None: ("종료 코드를 읽지 못했습니다", "could not be read"), 0: ("잘 끝났습니다", "without an error"),
                                   1: ("실패로 끝났습니다(종료 코드 1)", "failed after 54 s (exit code 1)")}[code][language == "English"],
                                  receipt["headline"])
                    # What follows it is what the same notice said without it.
                    bare = {key: value for key, value in receipt.items() if key != "headline"}
                    self.assertEqual(text.split("\n", 1)[1], self.render([bare], "ko" if language == "Korean" else "en", first_line=False))
                receipt = self.receipt(event="checkpoint")
                text = self.render([receipt], "ko" if language == "Korean" else "en")
                self.assertEqual(text.splitlines()[0], receipt["headline"])
                self.assertIn("0.31", text.splitlines()[0])
                self.assertIn("0.29", text.splitlines()[0])

    def test_three_and_the_legacy_body(self):
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
            receipts = [self.receipt(1), self.receipt(0, run_id="r2"), self.receipt(event="checkpoint", run_id="r3")]
            text = self.render(receipts, "en")
            self.assertEqual(text.splitlines()[0], "Hearting notices — 3, 1 to look at: "
                             + receipts[0]["headline"].removeprefix("Hearting notice — "))
            old = self.receipt(headline=False)
            expected = (sweep.NOTICE_DELIVERY_HEADER + "\nNeeds attention (1), shown first:\n"
                        + "- experiment final (1/1): " + old["text"] + " (required_action=read-notice)")
            self.assertEqual(self.render([old], "en", first_line=False).encode(), expected.encode())
            self.assertEqual(self.render([old], "en"), "Hearting notice — Run ended: r1\n" + expected)

    def test_native_and_display_views_share_the_heading(self):
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
            value = self.receipt(1)
            record = {"receipt": value, "delivery_id": "delivery-one"}
            batch = [(Path("/fixture"), [record])]
            with mock.patch.object(session_notice, "_run_state", return_value=None), \
                 mock.patch.object(sweep, "_experiment_run_state", return_value=None):
                self.assertEqual("↳ " + sweep.delivery_context(batch).splitlines()[0].removeprefix("Hearting notice — "),
                                 sweep.delivery_display_text(batch))
            self.assertTrue(session_notice.render_text(value).startswith(value["headline"] + "\n"))
            self.assertEqual(recipient._sent_notice_text(record), session_notice.render_text(value))
            other = {"receipt": self.receipt(headline=False, run_id="r2")}       # one with no first line: the whole goes out
            self.assertIsNone(sweep.delivery_display_text([(Path("/fixture"), [record, other])]))

    def test_a_headline_never_keeps_its_notice_from_going(self):
        """A receipt has a limit of its own: the run's name is cut to what the text leaves, then the headline goes."""
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(session_notice, "_retain"):
            jobs = Path(temporary) / "jobs.log"
            jobs.touch()
            head = "Hearting 알림 — 「" + "가나다라" * 20 + "」 실행이 54초 만에 잘 끝났습니다."
            kept = []
            for length in range(150, 316, 15):
                sent = session_notice.notify("claude", "s", key=f"experiment:r1:final:{length}", subject="experiment final (1/1)",
                                             text="가" * length, headline=head, jobs=jobs)
                receipt = sent["receipt"]
                self.assertEqual(receipt["text"], "가" * length)
                self.assertLessEqual(len(json.dumps(receipt, sort_keys=True, separators=(",", ":"))), pending.MAX_RECEIPT_BYTES)
                kept.append(receipt.get("headline"))
                # Sent again with the same words it is the same notice.
                again = session_notice.notify("claude", "s", key=f"experiment:r1:final:{length}", subject="experiment final (1/1)",
                                              text="가" * length, headline=head, jobs=jobs)
                self.assertEqual(sent["receipt_digest"], again["receipt_digest"])
        self.assertEqual((kept[0], kept[-1]), (head, None))
        cut = [line for line in kept if line and line != head]
        self.assertTrue(cut)
        for line in cut:
            self.assertRegex(line, "^Hearting 알림 — 「가나다라[가나다라]*…」 실행이 54초 만에 잘 끝났습니다.$")

    def test_a_long_headline_is_shortened_not_the_notice_refused(self):
        """A line has 200 characters: a long name with a metric and a delay passed that, and the whole warning was refused."""
        observation = {"elapsed_seconds": 7200, "planned_seconds": 7200, "predicted_total_seconds": 13260,
                       "summary": {"metric": "validation_signal_distortion_ratio", "latest": {"value": 14.91, "epoch": 8},
                                   "best": {"value": 14.91, "epoch": 8}}}
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(session_notice, "_retain"), \
             mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
            jobs = Path(temporary) / "jobs.log"
            jobs.touch()
            head = progress._run_headline({"run_id": "r1", "status": "running"}, "attention", observation,
                                          {"info": {"name": "separate overlapping speakers in a reverberant room " * 3}})
            self.assertGreater(len(head), 200)
            sent = session_notice.notify("claude", "s", key="experiment:r1:attention:a:d:1:claude:s", subject="experiment attention (1/1)",
                                         text="predicted to run over its plan", headline=head, jobs=jobs)
        self.assertLessEqual(len(sent["receipt"]["headline"]), 200)
        self.assertRegex(sent["receipt"]["headline"], r"^Hearting notice — ‘separate overlapping .*…’ has been running for 2 h 0 min — "
                         r"validation_signal_distortion_ratio 14\.91 \(best 14\.91\), 1 h 41 min behind plan\.$")
        self.assertEqual(sent["receipt"]["text"], "predicted to run over its plan")

    def test_a_run_with_a_known_total_says_when_it_ends(self):
        """The person should not have to add 91 hours to the clock: a day and a time, or today and a time."""
        at = time.mktime((2027, 1, 1, 14, 1, 0, 0, 0, -1))
        said = {"at": at, "elapsed_seconds": 50460, "summary": {}}
        cases = ((time.mktime((2027, 1, 4, 16, 50, 0, 0, 0, -1)), "1월 4일 16:50쯤 끝날 듯", "likely to end around 16:50 on Jan 4"),
                 (time.mktime((2027, 1, 1, 19, 54, 0, 0, 0, -1)), "오늘 19:54쯤 끝날 듯", "likely to end around 19:54 today"),
                 (time.mktime((2027, 1, 2, 0, 5, 0, 0, 0, -1)), "1월 2일 00:05쯤 끝날 듯", "likely to end around 00:05 on Jan 2"))
        for end, korean, english in cases:
            observation = {**said, "eta_seconds": end - at, "predicted_total_seconds": 50460 + end - at}
            for language, words in (("Korean", f"실행이 14시간 1분째 돌고 있습니다 — {korean}."),
                                    ("English", f"has been running for 14 h 1 min — {english}.")):
                with self.subTest(end=end, language=language), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                    head = progress._run_headline({"run_id": "r1", "status": "running"}, "checkpoint", observation)
                    self.assertTrue(head.endswith(words), head)
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
            for planned, ending in ((7200, "1 h 41 min behind plan."), (13260, "2 h 0 min.")):   # a plan is told as before
                head = progress._run_headline({"run_id": "r1", "status": "running"}, "attention", {
                    "at": at, "elapsed_seconds": 7200, "planned_seconds": planned, "predicted_total_seconds": 13260,
                    "eta_seconds": 6060, "summary": {}})
                self.assertTrue(head.endswith(ending), head)
            self.assertTrue(progress._run_headline({"run_id": "r1", "status": "running"}, "checkpoint", said)
                            .endswith("has been running for 14 h 1 min."))      # no total: nothing about an end
            over = {**observation, "eta_seconds": 0.0, "predicted_total_seconds": 50460}
            self.assertTrue(progress._run_headline({"run_id": "r1", "status": "running"}, "checkpoint", over)
                            .endswith("has been running for 14 h 1 min."))      # nor once the expected time is used up
            stopped = {**observation, "stagnation": {"state": "stagnant", "seconds_since_anchor": 9000}}
            self.assertTrue(progress._run_headline({"run_id": "r1", "status": "running"}, "attention", stopped)
                            .endswith("has not moved on for 2 h 30 min (running for 14 h 1 min)."))      # nor of one that stopped

    def test_a_run_that_ended_is_not_also_said_to_be_running(self):
        """Its last checkpoint and its end reached one turn: the first line and the window's line are its end's."""
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}), \
             mock.patch.object(session_notice, "_run_state", return_value=None), \
             mock.patch.object(sweep, "_experiment_run_state", return_value=None):
            end, other = self.receipt(0), self.receipt(event="checkpoint", run_id="r2")
            for event in ("checkpoint", "attention"):
                stale = self.receipt(event="checkpoint")
                stale["key"] = f"experiment:r1:{event}:a:1:claude:s"
                for order in ((stale, end), (end, stale)):
                    batch = [(Path("/fixture"), [{"delivery_id": f"d{i}", "receipt": value, "created_at_ns": i}
                                                 for i, value in enumerate(order)])]
                    with self.subTest(event=event, order=order[0]["key"]):
                        text = sweep.delivery_context(batch, lang="en")
                        self.assertEqual(text.splitlines()[0], end["headline"])
                        self.assertEqual(sweep.delivery_display_text(batch),
                                         "↳ " + end["headline"].removeprefix("Hearting notice — "))
                        # What the agent is told below it is what it was told before.
                        bare = [(Path("/fixture"), [sweep._without_headline(record) for record in batch[0][1]])]
                        self.assertEqual(text.split("\n", 1)[1], sweep.delivery_context(bare, lang="en", first_line=False))
                        batch[0][1].append({"delivery_id": "d2", "receipt": other, "created_at_ns": 2})
                        self.assertRegex(sweep.delivery_context(batch, lang="en"), r"^Hearting notices — 2, 0 to look at: ")
                        self.assertEqual(len(sweep.delivery_display_text(batch).splitlines()), 2)

    def test_a_warning_is_not_hidden_by_what_goes_well_beside_it(self):
        """Two conditions of one run: one far behind its plan, one fine and looked at a second later."""
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}), \
             mock.patch.object(session_notice, "_run_state", return_value=None):
            def made(key, words, event="checkpoint", headline=True):
                value = self.receipt(event=event, headline=headline)
                value["key"] = f"experiment:r1:{key}:codex:s"
                if headline:
                    value["headline"] = value["headline"].replace("has been running", words)
                return value

            def shown(*receipts):
                batch = [(Path("/fixture"), [{"delivery_id": f"d{i}", "receipt": value, "created_at_ns": i}
                                             for i, value in enumerate(receipts, 1)])]
                return sweep.delivery_context(batch, lang="en").splitlines()[0], sweep.delivery_display_text(batch)

            late, fine = made("attention:arm-a:d:1", "is late, running"), made("checkpoint:arm-b:9:1", "goes well, running")
            for order in ((late, fine), (fine, late)):
                first, line = shown(*order)
                self.assertEqual(first, late["headline"])
                self.assertEqual(sorted(line.splitlines()), sorted("↳ " + value["headline"].removeprefix("Hearting notice — ")
                                                                    for value in (late, fine)))
            # A warning with no line of its own (made before the line was, or with no room for it, or the rest of one).
            for key in ("attention:arm-a:d:1", "attention:arm-a:d:2"):
                bare = made(key, "", headline=False)
                for order in ((bare, fine), (fine, bare)):
                    with self.subTest(key=key, first=order[0] is bare):
                        # One run, two things said of it: the line is the warning's, never what goes well beside it.
                        self.assertEqual(shown(*order), ("Hearting notices — 2, 1 to look at: A run needs a look: r1", None))
            # Both parts of one warning are said once.
            self.assertEqual(shown(late, made("attention:arm-a:d:2", "", headline=False)),
                             (late["headline"], "↳ " + late["headline"].removeprefix("Hearting notice — ")))

    def test_of_two_looks_at_one_run_the_newer_is_said_first(self):
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
            old, new = self.receipt(event="checkpoint"), self.receipt(event="checkpoint")
            new["headline"] = new["headline"].replace("1 h 2 min", "3 h 2 min")
            for order in ((old, new), (new, old)):
                records = [{"delivery_id": f"d{i}", "receipt": value, "created_at_ns": 1 + (value is new)}
                           for i, value in enumerate(order)]
                with mock.patch.object(session_notice, "_run_state", return_value=None):
                    self.assertEqual(sweep.delivery_context([(Path("/fixture"), records)], lang="en").splitlines()[0], new["headline"])

    def test_a_cancelled_run_did_not_finish_well(self):
        """The wrapper writes its exit before it lets go, so a run cancelled in between leaves a 0."""
        for language, words in (("Korean", "취소됐습니다"), ("English", "was cancelled after 54 s")):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                for code in (0, 143, None):
                    run = {"run_id": "r1", "status": "failed", "exit_code": code, "cancel_requested": True}
                    self.assertIn(words, progress._run_headline(run, "final", {"elapsed_seconds": 54}))
                self.assertNotIn("잘 끝" if language == "Korean" else "without an error",
                                 progress._run_headline({"run_id": "r1", "status": "failed", "exit_code": 0}, "final", {"elapsed_seconds": 54}))

    def test_an_end_says_how_far_the_training_came(self):
        # 2027-01-01: a training of four days wrote its last checkpoint, then failed while it read the GPU's state.
        # Its first line said "failed" and nothing else, as if the four days were lost.
        def line(code, reached=None, total=20, unit="epoch", **run):
            return progress._run_headline({"run_id": "r1", "status": "failed", "exit_code": code, **run}, "final",
                                          {"elapsed_seconds": 7200, "reached": reached, "total": total, "unit": unit})
        for language, all_of_it, midway, cancelled, unknown in (
                ("Korean", "2시간 0분 만에 20/20 에폭까지 다 돈 뒤 오류로 끝났습니다(종료 코드 1).",
                 "2시간 0분 만에 7/20 에폭에서 실패로 끝났습니다(종료 코드 1).", "2시간 0분 만에 7/20 에폭에서 취소됐습니다.",
                 "2시간 0분 만에 실패로 끝났습니다(종료 코드 1)."),
                ("English", "ran to epoch 20 of 20 in 2 h 0 min, then ended with an error (exit code 1).",
                 "failed at epoch 7 of 20, after 2 h 0 min (exit code 1).", "was cancelled at epoch 7 of 20, after 2 h 0 min.",
                 "failed after 2 h 0 min (exit code 1).")):
            with self.subTest(language), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                self.assertTrue(line(1, 20).endswith(all_of_it), line(1, 20))
                self.assertTrue(line(1, 7).endswith(midway), line(1, 7))
                self.assertTrue(line(143, 7, cancel_requested=True).endswith(cancelled), line(143, 7, cancel_requested=True))
                for how in (dict(), dict(reached=7, total=None), dict(reached=7, unit="step")):      # no epoch is guessed
                    self.assertTrue(line(1, **how).endswith(unknown), line(1, **how))
                self.assertEqual(line(0, 20, status="succeeded"), line(0, status="succeeded"))

    def test_a_window_knows_its_own_delivery_by_the_first_words(self):
        """What a window was given is told from a prompt a person typed by its fixed opening (`_delivery_heads`)."""
        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch("peer_obligations.ensure_normal_runner", return_value=False), \
             mock.patch("peer_obligations.request_dispatch_reconciliation", return_value=False):
            root = Path(temporary)
            jobs = root / "jobs.log"
            jobs.touch()
            for language in ("Korean", "English"):
                for count in (1, 2):
                    sid = f"sid-{language}-{count}"
                    with self.subTest(language=language, count=count), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                        for index in range(count):
                            made = self.receipt(1, run_id=f"r{index}")
                            stored = session_notice.notify("codex", sid, jobs=jobs, **{
                                key: made[key] for key in ("key", "subject", "text", "headline")})
                        claimed, _ = sweep.sweep_deliver(root, stored["recipient_kind"], sid)
                        body = sweep.delivery_context([(root, claimed)], lang="ko" if language == "Korean" else "en")
                        self.assertEqual(len(claimed), count)
                        self.assertEqual(sorted(recipient.bound_delivery_ids(body, sid, [root])), sorted(r["delivery_id"] for r in claimed))
                        self.assertEqual(recipient.bound_delivery_ids("이거 뭐야? " + body, sid, [root]), [])

    def test_old_notice_closes_on_all_three_carriers(self):
        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch("peer_obligations.ensure_normal_runner", return_value=False), \
             mock.patch("peer_obligations.request_dispatch_reconciliation", return_value=False):
            root = Path(temporary)
            jobs = root / "jobs.log"
            jobs.touch()
            for harness in ("claude", "codex", "opencode"):
                sid = "sid-" + harness
                stored = session_notice.notify(harness, sid, key="old-" + harness,
                                               subject="old run", text="finished", jobs=jobs)
                claimed, _ = sweep.sweep_deliver(root, stored["recipient_kind"], sid)
                body = sweep.delivery_context([(root, claimed)])
                self.assertEqual(recipient.bound_delivery_ids(body, sid, [root]), [stored["delivery_id"]])
                self.assertEqual(sweep.ack_delivered(root, sid, claimed, acked_by="fixture"), 1)
                self.assertEqual(pending.read(root, sid, stored["delivery_id"])["state"], "acked")

    def test_outbox_keeps_old_receipts_and_adds_a_heading_only_to_part_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "observation.json"
            registry = root / "registry.json"
            registry.write_text("{}")
            run = {"run_id": "r1", "status": "exited", "exit_code": None,
                   "route": str(root / "route.json"), "started_at": 0}
            calls = []

            def notify(_harness, _sid, **kwargs):
                calls.append(kwargs)
                return {"state": "pending"}

            with mock.patch.object(progress, "_observation_state_path", return_value=state), \
                 mock.patch.object(progress, "_notice_targets", return_value=[("claude", "s")]), \
                 mock.patch.object(progress, "_notice_texts", return_value=["part one", "part two"]), \
                 mock.patch("goal_line._asked_for", return_value="DOA evaluation"), \
                 mock.patch.object(session_notice, "notify", side_effect=notify):
                progress.observe_experiment(run, registry, 54, started_at=0, final=True, status="exited")
                self.assertIn("DOA evaluation", calls[0]["headline"])
                self.assertNotIn("headline", calls[1])
                value = json.loads(state.read_text())
                value["outbox"][0].pop("headline")  # a retained event made by the older release
                state.write_text(json.dumps(value))
                calls.clear()
                progress.observe_experiment(run, registry, 55, started_at=0, final=True, status="exited")
                self.assertEqual(len(calls), 2)
                self.assertTrue(all("headline" not in call for call in calls))


if __name__ == "__main__":
    unittest.main()
