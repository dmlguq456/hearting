#!/usr/bin/env python3
"""Run notices show their outcome first without changing their retained body."""
import os
import sys
import json
import tempfile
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

    def render(self, receipts, lang):
        records = [{"delivery_id": f"delivery-{i}", "receipt": value} for i, value in enumerate(receipts)]
        with mock.patch.object(session_notice, "_run_state", return_value=None), \
             mock.patch.object(sweep, "_experiment_run_state", return_value=None):
            return sweep.delivery_context([(Path("/fixture"), records)], lang=lang)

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
                    self.assertEqual(text.split("\n", 1)[1], self.render([bare], "ko" if language == "Korean" else "en"))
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
            self.assertEqual(self.render([old], "en").encode(), expected.encode())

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
            self.assertIsNone(sweep.delivery_display_text([(Path("/fixture"), [record, {"receipt": self.receipt(headline=False)}])]))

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
