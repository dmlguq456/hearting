"""A booked tidy and a watch reach a window through Hearting's own shell (12-23).

A session in a plain terminal (no Herdr, no tmux, no window value in any process) had its tidy
answered ``clear=manual`` and could not be watched. Real host, entry and PTY of this checkout over
a synthetic native; the booking's own detached helper and ``peer-steward.py`` do the typing. No
model, user pane or account is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import session_shell  # noqa: E402
import session_tidy as st  # noqa: E402
import session_tidy_clear as clear  # noqa: E402
import session_tidy_shell  # noqa: E402
import tidy_transcripts  # noqa: E402
from fixtures.session_shell_rig import ROOT, SID, AnswerReachesIdleShellTest, ShellRig  # noqa: E402

ENTRY = ROOT / "utilities/session-shell/entry.py"
_WINDOW_ENV = ("HERDR_PANE_ID", "HERDR_SOCKET_PATH", "HERDR_SESSION", "HERDR_ENV", "AGENT_HERDR_SESSION",
               "TMUX", "TMUX_PANE")


class BookedCompactInShellTest(AnswerReachesIdleShellTest):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ)
        patch.start()
        self.addCleanup(patch.stop)
        for name in _WINDOW_ENV:
            os.environ.pop(name, None)
        self.project = str(self.root / "project")

    # -- helpers ----------------------------------------------------------

    def rig(self, name, harness="claude", env=None, hooks="1"):
        rig = ShellRig(self, ENTRY, name, harness, env={"ARI_NATIVE_TIDY_HOOKS": hooks, **(env or {})}).start()
        self.addCleanup(self.end_booking, harness)
        return rig

    def seat(self, harness="claude"):
        seat = st.resolve_seat(harness, self.project, env={}, sid=SID)
        self.assertEqual(seat.kind, "project")          # no pane of any kind
        return st.session_seat(seat, harness, SID)

    def book(self, harness="claude", **options):
        seat = self.seat(harness)
        st.write_session_card(seat, harness, SID, "## 지금 상황\ncard", cwd=self.project)
        return clear.schedule_for_enqueue(seat, harness, SID, self.project, **options)

    def booking(self, harness="claude"):
        return clear.read_reservation(clear.booking_seat(self.seat(harness)).key) or {}

    def end_booking(self, harness):
        """No helper outlives its test: a cancelled booking ends it."""
        helper = self.booking(harness).get("helper") or {}
        clear.cancel(self.seat(harness))
        deadline = time.monotonic() + 20
        while helper.get("pid") and time.monotonic() < deadline and clear._helper_is_live(helper):
            time.sleep(0.2)

    def compacts(self, rig):
        return rig.local_commands().count("/compact")

    def wait_booking(self, rig, check, message, timeout=60.0):
        return rig.wait(lambda: check(self.booking(rig.harness)) and self.booking(rig.harness), message, timeout)

    # -- the booked /compact ----------------------------------------------

    def test_the_booked_compact_is_typed_once_and_the_session_continues(self):
        rig = self.rig("once")
        self.assertEqual(self.book(), "clear=scheduled")
        booked = self.booking()
        self.assertEqual((booked["transport"], booked["seat"]["kind"]), ("shell", "project"))
        ended = self.wait_booking(rig, lambda req: (req.get("continued") or {}).get("state") == "sent",
                                  "the booking never compacted and continued")
        self.assertEqual(ended["status"], "cleared")
        self.assertEqual(self.compacts(rig), 1)
        continues = lambda: [row["prompt"] for row in rig.prompts()].count(clear.CONTINUE_TEXT)
        rig.wait(continues, "the continue never reached the native")
        self.assertEqual(continues(), 1)
        # A helper started again for the same booking types nothing.
        self.assertEqual(clear.run_helper(ended["seat"]["key"], ended["nonce"]), "superseded")
        self.assertEqual(self.compacts(rig), 1)

    def test_a_helper_started_again_after_the_typing_types_nothing(self):
        rig = self.rig("again", hooks="")           # no compaction evidence: the booking still waits
        self.assertEqual(self.book(), "clear=scheduled")
        rig.wait(lambda: self.compacts(rig), "the command never reached the native")
        waiting = self.booking()
        self.assertEqual((waiting["status"], waiting["clear_claim"]["command"]), ("reserved", "compact"))
        self.assertEqual(clear.run_helper(waiting["seat"]["key"], waiting["nonce"]), "superseded")
        self.assertEqual(self.compacts(rig), 1)

    def test_codex_and_opencode_continue_by_their_own_carriers(self):
        for harness in ("codex", "opencode"):
            with self.subTest(harness=harness):
                rig = self.rig("carry-" + harness, harness)
                with mock.patch.object(clear, "_ensure_helper", return_value=(True, "")):
                    self.assertEqual(self.book(harness), "clear=scheduled")
                booked = self.booking(harness)
                key, nonce = booked["seat"]["key"], booked["nonce"]
                self.assertTrue(clear._finish(key, nonce, "cleared", observed=SID))
                peer = self.steward()
                args = peer.build_parser().parse_args(
                    ["continue", "", "--request", str(clear.reservation_path(key)), "--nonce", nonce])
                # The synthetic natives keep no turn record or rollout of their own.
                patches = (mock.patch("terminal_surface.native_turn", return_value="idle"),
                           mock.patch.object(session_shell, "_codex_current_root", return_value=True),
                           mock.patch.object(peer.peer_message, "deliver_pending_codex",
                                             return_value={"status": "queued"}),
                           mock.patch.object(peer, "_record"),
                           mock.patch.object(peer, "_herdr_missing", side_effect=AssertionError("Herdr probe")))
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    rig.type("MY-DRAFT")
                    rig.wait(lambda: rig.status().get("hold") == "draft", "the draft was not read")
                    with contextlib.redirect_stdout(io.StringIO()) as held:
                        peer.cmd_continue(args)
                    self.assertIn("continued=queued", held.getvalue())
                    self.assertIn("reason=draft", held.getvalue())
                    rig.type("\x7f" * len("MY-DRAFT"))
                    rig.wait(rig.idle_empty, "the box was never empty again")
                    with contextlib.redirect_stdout(io.StringIO()) as sent:
                        peer.cmd_continue(args)
                self.assertIn("continued=queued", sent.getvalue())
                self.assertIn("transfer_ref=", sent.getvalue())
                clear.cancel(self.seat(harness))
                rig.stop()

    def test_no_continue_compacts_and_types_nothing_after(self):
        rig = self.rig("no-continue")
        self.assertEqual(self.book(no_continue=True), "clear=scheduled continue=off")
        self.wait_booking(rig, lambda req: req.get("status") == "cleared", "the compaction was never confirmed")
        time.sleep(2)
        self.assertEqual(self.compacts(rig), 1)
        self.assertNotIn(clear.CONTINUE_TEXT, [row["prompt"] for row in rig.prompts()])

    def test_writing_in_the_box_keeps_the_compact_out(self):
        rig = self.rig("draft")
        rig.type("MY-DRAFT")
        rig.wait(lambda: rig.status().get("hold") == "draft", "the draft was not read")
        self.assertEqual(self.book(), "clear=scheduled")
        ended = self.wait_booking(rig, lambda req: req.get("status") != "reserved", "the booking never ended")
        self.assertEqual((ended["status"], ended["reason"]), ("skipped", "draft"))
        self.assertEqual(self.compacts(rig), 0)
        self.assertEqual([row for row in rig.local_commands() if "MY-DRAFT" in row], [])
        self.assertIn("MY-DRAFT", rig.screen())

    def test_a_draft_put_away_keeps_the_compact_out(self):
        rig = self.rig("put-away")
        rig.type("PUT-AWAY\x13")
        rig.wait_for(b"draft stashed", "Ctrl-S never put the draft away")
        rig.wait(lambda: rig.status().get("unseen") == "draft", "the draft put away was not told")
        self.assertEqual(self.book(), "clear=scheduled")
        ended = self.wait_booking(rig, lambda req: req.get("status") != "reserved", "the booking never ended")
        self.assertEqual((ended["status"], ended["reason"]), ("skipped", "draft"))
        self.assertEqual(self.compacts(rig), 0)

    def test_input_after_the_booking_cancels_it(self):
        rig = self.rig("new-input", env={"ARI_NATIVE_MODE": "slow", "ARI_NATIVE_GATE": str(self.case / "gate")})
        # The window is in a turn while the booking is made, then takes the person's next input.
        rig.type("slow one\r")
        rig.wait(lambda: any("taken" in row for row in rig.notes()), "the slow turn never started")
        self.assertEqual(self.book(), "clear=scheduled")
        (self.case / "gate").write_text("go")
        ended = self.wait_booking(rig, lambda req: req.get("status") != "reserved", "the booking never ended")
        self.assertEqual((ended["status"], ended["reason"]), ("skipped", "new-input"))
        self.assertEqual(self.compacts(rig), 0)

    def test_a_cancelled_booking_types_nothing(self):
        rig = self.rig("cancel", env={"ARI_NATIVE_MODE": "slow", "ARI_NATIVE_GATE": str(self.case / "gate")})
        rig.type("slow one\r")
        rig.wait(lambda: any("taken" in row for row in rig.notes()), "the slow turn never started")
        self.assertEqual(self.book(), "clear=scheduled")
        self.assertEqual(clear.cancel_booking(self.seat()), "cancel=booking")
        (self.case / "gate").write_text("go")
        rig.wait(rig.idle_empty, "the window never rested again")
        time.sleep(2)
        self.assertEqual(self.compacts(rig), 0)

    def test_the_host_types_only_what_the_booking_still_claims(self):
        rig = self.rig("claim")
        with mock.patch.object(clear, "_ensure_helper", return_value=(True, "")):
            self.assertEqual(self.book(), "clear=scheduled")
        booked = self.booking()
        status = rig.status()
        answer = session_shell.control(
            rig.current_binding(), "inject", ref="tidy:forged", epoch=status["epoch"],
            claim={"tidy": "compact", "seat": booked["seat"]["key"], "nonce": booked["nonce"], "token": "forged"})
        self.assertEqual((answer.get("ok"), answer.get("reason")), (False, "superseded"))
        time.sleep(1)
        self.assertEqual(self.compacts(rig), 0)

    def test_the_compact_goes_into_codex_and_opencode_too(self):
        for harness in ("codex", "opencode"):
            with self.subTest(harness=harness):
                rig = self.rig("kind-" + harness, harness)
                with mock.patch.object(clear, "_ensure_helper", return_value=(True, "")):
                    self.assertEqual(self.book(harness), "clear=scheduled")
                booked = self.booking(harness)
                path = clear.reservation_path(booked["seat"]["key"])
                # The synthetic codex has no rollout to prove its current root by.
                with mock.patch.object(session_shell, "_codex_current_root", return_value=True):
                    verdict = session_tidy_shell.command(booked, path, booked["nonce"], continuing=False)
                self.assertEqual((verdict["cleared"], verdict["reason"]), ("unverified", "compact-pending"))
                rig.wait(lambda: any("/compact" in json.dumps(row) for row in rig.notes()),
                         "the command never reached the native")
                self.assertEqual(sum("/compact" in json.dumps(row) for row in rig.notes()), 1)
                # The claim is spent: the same booking is not typed a second time.
                with mock.patch.object(session_shell, "_codex_current_root", return_value=True):
                    again = session_tidy_shell.command(booked, path, booked["nonce"], continuing=False)
                self.assertEqual(again["cleared"], "skipped")
                clear.cancel(self.seat(harness))
                rig.stop()

    def test_codex_types_a_dropped_compact_again_only_while_nothing_compacted(self):
        """A queued notice takes the window as /compact goes in, and Codex drops the command. Typed
        again after that turn, unless the turn compacted the session itself."""
        row = lambda payload, kind="response_item": json.dumps({"type": kind, "payload": payload}) + "\n"
        for compacts_itself, typed in ((True, 1), (False, 2)):
            with self.subTest(compacts_itself=compacts_itself):
                rig = self.rig(f"dropped-{typed}", "codex", hooks="")
                rollout = self.root / f"rollout-{typed}.jsonl"
                rollout.write_text(row({}, "session_meta"))
                with mock.patch.object(clear, "_ensure_helper", return_value=(True, "")):
                    self.assertEqual(self.book("codex"), "clear=scheduled")
                booked = self.booking("codex")
                verdicts = []

                def record(line):
                    with rollout.open("a") as stream:
                        stream.write(line)

                def count():
                    return sum("/compact" in json.dumps(note) for note in rig.notes())

                def steward(path, nonce, _pane):
                    verdict = session_tidy_shell.command(st.read_json(path), path, nonce, continuing=False)
                    verdicts.append(verdict["cleared"])
                    if len(verdicts) == 1:
                        rig.wait(count, "the command never reached the native")
                        record(row({"type": "message", "role": "user", "content": [{"text": "queued notice"}]}))
                    elif verdict["cleared"] == "unverified":
                        record(row({}, "compacted"))
                    return {key: value for key, value in verdict.items() if value}

                def wait_idle(*_args):
                    if len(verdicts) == 1:
                        rig.type("queued notice\r")
                        rig.wait(lambda: rig.prompts(), "the queued turn never ran")
                        rig.wait(rig.idle_empty, "the window never rested again")
                        if compacts_itself:
                            record(row({}, "compacted"))
                    return "idle"

                with mock.patch.object(tidy_transcripts, "locate_transcript", return_value=rollout), \
                        mock.patch.object(session_shell, "_codex_current_root", return_value=True), \
                        mock.patch.object(session_tidy_shell, "wait_idle", side_effect=wait_idle):
                    clear.run_helper(booked["seat"]["key"], booked["nonce"], steward=steward,
                                     continuer=lambda *_args: {"continued": "skipped", "reason": "test"})
                time.sleep(1)
                self.assertEqual((count(), len(verdicts)), (typed, 2), verdicts)
                clear.cancel(self.seat("codex"))
                rig.stop()

    def test_a_turn_only_the_runtime_records_keeps_the_compact_out(self):
        """The shell reads the window as resting while the runtime's own record holds a turn."""
        rig = self.rig("recorded")
        with mock.patch.object(clear, "_ensure_helper", return_value=(True, "")):
            self.assertEqual(self.book(), "clear=scheduled")
        booked = self.booking()
        path = clear.reservation_path(booked["seat"]["key"])
        with mock.patch("terminal_surface.native_turn", return_value="working"):
            verdict = session_tidy_shell.command(booked, path, booked["nonce"], continuing=False)
            self.assertEqual((verdict["cleared"], verdict["reason"]), ("queued", "not-idle-working"))
            self.assertEqual(session_tidy_shell.wait_idle("claude", SID, 1500), "timeout")
        self.assertNotIn("clear_claim", self.booking())
        self.assertEqual(self.compacts(rig), 0)
        self.assertEqual(session_tidy_shell.wait_idle("claude", SID, 5000), "idle")

    def test_without_a_shell_the_person_types_it(self):
        self.assertEqual(self.book(), "clear=manual hint=/compact")
        self.assertEqual(self.booking(), {})

    # -- the watch ----------------------------------------------------------

    def steward(self):
        spec = importlib.util.spec_from_file_location("shell_tidy_steward", ROOT / "utilities/peer-steward.py")
        peer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(peer)
        return peer

    def test_a_watch_reaches_the_session_by_its_shell_window(self):
        rig = self.rig("watched")
        peer = self.steward()
        args = peer.build_parser().parse_args(["watch", f"claude:{SID}", "--wake", "none", "--timeout", "90000"])
        # The real observer and obligation runner follow the arm; both inherit this suite's private root.
        with mock.patch.object(peer, "_current_session_identity", return_value=("steward-sid", "codex")), \
             mock.patch.object(peer, "_steward_seat", return_value=None), \
             mock.patch.object(peer, "_herdr_missing", side_effect=AssertionError("Herdr probe")), \
             mock.patch.object(peer, "_mark_observed", wraps=peer._mark_observed) as mark, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = peer.cmd_watch(args)
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("state=armed", output.getvalue())
        # A shell window is no terminal's pane: the supervision record names none.
        self.assertIsNone(mark.call_args.kwargs["pane"])
        root = peer._watch_root()
        (watch_id, arm), = [(w, a) for w, a in peer._watch_entries(root) if (a.get("agent") or {}).get("session_id") == SID]
        self.assertTrue(arm["agent"]["pane"].startswith("shell:"), arm["agent"])
        rig.type("a turn to watch\r")
        rig.wait(lambda: rig.prompts(), "the turn never ran")
        receipt = peer._watch_paths(watch_id, root).receipt
        rig.wait(receipt.exists, "the watch never told the turn's end", 90.0)
        self.assertEqual(json.loads(receipt.read_text())["state"], "idle")


if __name__ == "__main__":
    unittest.main()
