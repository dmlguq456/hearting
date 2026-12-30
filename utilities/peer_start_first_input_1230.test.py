#!/usr/bin/env python3
"""`peer-steward start --body-file` puts a new session's first input in and says what became of it (12-30).

A window opened without a first text sat idle (51 minutes on 12-27). The start now sends the file's
text through `prompt`'s own path to the window it opened, on every harness, and ends with one
``first_input=`` line. A new Codex names no session before its first message: its untouched startup
seat takes that first text, as it takes a typed handoff's, and no other prompt.

Real live children and birth-bound attachments (the OpenCode home-window fixture); only the window
value, the host's answers and the launch itself are synthetic. No user terminal, model or queue.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import re
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

spec = importlib.util.spec_from_file_location("start_first_input_fixture",
                                              ROOT / "utilities/peer_opencode_home_first_input_1214.test.py")
home = importlib.util.module_from_spec(spec)
spec.loader.exec_module(home)
peer, pm, session_shell, peer_address, REF = home.peer, home.pm, home.session_shell, home.peer_address, home.REF
TEXT = "첫 일: 로그를 읽고\n두 번째 줄: 까닭을 찾아라\n\n  들여 쓴 끝 줄"


class _Start(home._Home):
    def setUp(self):
        super().setUp()
        for name, value in (("_FIRST_INPUT_RESOLVE_SECONDS", 2), ("_FIRST_INPUT_SEAT_SECONDS", 0),
                            ("_FIRST_INPUT_RECEIPT_SECONDS", 0)):
            mock.patch.object(peer, name, value).start()
        self.body = Path(self.home.name) / "first.md"
        self.body.write_text(TEXT, encoding="utf-8")

    def window_of(self, harness, sid="-"):
        """The window `start` opens: its one seat of ``harness``."""
        for other in session_shell.HARNESSES:
            session_shell.binding_path(other, self.host["pid"]).unlink(missing_ok=True)
        self.publish(harness, sid=sid)

    def start(self, harness, *options, sid="-", native=()):
        def launched(args):  # the launch itself: the pane it opened and the receipt line
            args.pane = self.pane
            print(f"started=true agent={args.kind} name={args.name} pane={args.pane} session_id={sid}")
            return 0

        argv = ["start", "fresh", "--kind", harness, "--beside", "private:p0", *options]
        if native:
            argv += ["--", *native]
        out, said = io.StringIO(), io.StringIO()
        with mock.patch.object(peer, "_start_request", side_effect=launched), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(said):
            code = peer.main(argv)
        receipt, lines = out.getvalue().strip().splitlines(), said.getvalue().strip().splitlines()
        self.assertEqual(code, 0, (receipt, lines))
        self.assertEqual(len(receipt), 1, receipt)  # the start's own receipt line, as before
        self.assertTrue(receipt[0].startswith("started=true "), receipt)
        self.assertEqual(len(lines), 1, lines)
        return lines[0]

    def text_for(self, harness):
        """A body of this window's own: the fixture reuses one window address for all three."""
        self.body.write_text(f"{TEXT} ({harness})", encoding="utf-8")
        return f"{TEXT} ({harness})"

    def typed(self):
        """What the window's host was given to submit."""
        self.assertEqual(len(self.injects()), 1, self.ops)
        (payload,) = self.payloads
        self.assertTrue(payload["ok"], payload)
        return payload["text"]


class FirstInputTest(_Start):
    def test_a_multi_line_file_is_the_first_input_on_every_harness(self):
        session = "01000000-0000-7000-8000-000000000001"
        for harness, sid in (("claude", session), ("codex", "-"), ("opencode", "-")):
            with self.subTest(harness=harness):
                del self.ops[:], self.payloads[:]
                self.window_of(harness, sid)
                text = self.text_for(harness)
                line = self.start(harness, "--body-file", str(self.body), sid=sid)
                self.assertRegex(line, r"^first_input=waiting reason=\S+ ref=[0-9a-f]{32} ")
                self.assertIn(text + "\n\n(peer-from: ", self.typed())
                self.assertEqual(pm._read_pending(REF.search(line)[1])["state"], "queued")

    def test_the_natives_receipt_reads_as_delivered(self):
        inject = self.control

        def received(binding, op, **fields):
            answer = inject(binding, op, **fields)
            if op == "inject":
                self.receive(self.payloads[-1]["text"])
            return answer

        session_shell.control.side_effect = received
        line = self.start("opencode", "--body-file", str(self.body))
        self.assertRegex(line, r"^first_input=delivered ref=[0-9a-f]{32}$")

    def test_a_held_window_says_why_and_the_next_pass_delivers(self):
        for harness in ("codex", "opencode"):
            with self.subTest(harness=harness):
                del self.ops[:], self.payloads[:]
                self.window_of(harness)
                self.window["empty"] = False
                text = self.text_for(harness)
                line = self.start(harness, "--body-file", str(self.body))
                self.assertRegex(line, r"^first_input=waiting reason=draft ref=[0-9a-f]{32} ")
                self.assertFalse(self.injects())
                row = pm._read_pending(REF.search(line)[1])
                store = peer.peer_obligations.ObligationStore()
                duty = store.create("message-" + row["ref"], "message",
                                    {"server": "default", "pane": self.pane, "harness": harness, "session_id": ""},
                                    {"ref": row["ref"], "target": self.pane, "to": row["to"], "from": row["from"]})
                self.window["empty"] = True
                peer._resume_message_obligation(duty, store)
                self.assertIn(text, self.typed())

    def test_a_codex_start_window_still_takes_no_other_prompt_before_its_session(self):
        self.window_of("codex")
        proof = dict(self.proof(), harness="codex")
        args = peer.build_parser().parse_args(["prompt", self.pane, "not the start's text"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            peer.cmd_prompt(args, resolved_recipient={"harness": "codex", "session_id": None, "pane": self.pane,
                                                      "seat": [proof["pid"], proof["start"]]})
        self.assertIn("reason=target-session-unresolved", out.getvalue())
        self.assertFalse(self.injects())

    def test_a_codex_session_named_before_submission_takes_the_start_text(self):
        self.window_of("codex")
        self.window["empty"] = False
        line = self.start("codex", "--body-file", str(self.body))
        ref = REF.search(line)[1]
        named = "01000000-0000-7000-8000-000000000002"
        self.publish("codex", sid=named)
        # The fixture's native is no real Codex TUI: its ownership of the named thread is given.
        with mock.patch.object(session_shell._peer_message(), "_first_input_process_is_current", return_value=True):
            session_shell.deliver_pending(ref, "codex", None)
        self.assertEqual(pm._read_pending(ref)["bound_to"]["session_id"], named)
        self.assertFalse(self.injects())  # its session's own queue carries it, not the window


class NoFileTest(_Start):
    def test_a_window_opened_without_a_first_text_says_so_and_how_to_give_work(self):
        notice = "first_input=none detail=첫 글이 없어 이 창은 입력을 기다립니다. 일 맡기기: hearting run peer-steward "
        for harness, sid, command in (
                ("claude", "s-1", f"prompt {self.pane}"), ("opencode", "-", f"prompt {self.pane}"),
                ("codex", "s-1", f"prompt {self.pane}"),
                # A Codex with no session has no address for `prompt`: the start that adopts its window.
                ("codex", "-", f"start fresh --kind codex --pane {self.pane}")):
            with self.subTest(harness=harness, sid=sid):
                self.assertEqual(self.start(harness, sid=sid), notice + command + " --body-file <파일>")
        self.assertEqual(self.rows(), [])

    def test_a_text_on_the_launch_command_line_counts_as_the_first_input(self):
        for harness, native, delivered in (
                ("claude", ("--model", "opus", "로그를 읽어라"), True),
                ("codex", ("-m", "some-model", "read the log"), True),
                ("opencode", ("--prompt", "read the log"), True),
                ("opencode", ("--prompt=read",), True),
                ("opencode", ("read the log",), True),
                ("opencode", ("시작",), True),
                ("opencode", ("--model", "some-model"), False),
                ("opencode", (str(ROOT),), False),  # a project folder is no text
                ("codex", ("-m", "some-model"), False),
                ("claude", ("--resume", "01000000-0000-7000-8000-000000000001"), False)):
            with self.subTest(harness=harness, native=native):
                line = self.start(harness, native=native, sid="s-1")
                self.assertEqual(line.split(" ")[0], "first_input=delivered" if delivered else "first_input=none", line)

    def test_opencode_gets_a_text_written_last_as_its_prompt(self):
        """With a second positional beside the project OpenCode leaves at once and says nothing."""
        for given, sent in ((["read the log"], ["--prompt", "read the log"]),
                            (["--model", "m", "x", "로그를 읽어라"], ["--model", "m", "x", "--prompt", "로그를 읽어라"]),
                            (["--prompt", "read the log"],) * 2, (["--model", "some model"],) * 2, ([], [])):
            with self.subTest(given=given), mock.patch.object(peer, "_start_request", return_value=1) as launch, \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                peer.main(["start", "fresh", "--kind", "opencode", "--pane", self.pane, "--", *given])
                self.assertEqual(launch.call_args.args[0].agent_args, sent)

    def test_an_unreadable_or_empty_file_opens_no_window(self):
        empty = Path(self.home.name) / "empty.md"
        empty.write_text("\n \n")
        for path, reason in ((empty, "empty-body"), (empty.with_name("absent.md"), "body-file-unreadable")):
            out = io.StringIO()
            with mock.patch.object(peer, "_start_request") as launch, contextlib.redirect_stdout(out):
                code = peer.main(["start", "fresh", "--kind", "claude", "--body-file", str(path)])
            self.assertEqual(code, 1)
            self.assertIn(f"started=false reason={reason} ", out.getvalue())
            launch.assert_not_called()

    def test_a_failed_starts_retry_keeps_the_first_text(self):
        def refused(args):
            print("started=false reason=herdr-start-failed")
            return 1

        out, said = io.StringIO(), io.StringIO()
        with mock.patch.object(peer, "_start_request", side_effect=refused), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(said):
            self.assertEqual(peer.main(["start", "fresh", "--kind", "claude", "--pane", self.pane,
                                        "--body-file", str(self.body)]), 1)
        self.assertNotIn("first_input=", out.getvalue() + said.getvalue())
        (row,) = self.rows()
        self.assertIn(f"--body-file {self.body}", row["text"].split("Same start: ", 1)[1].splitlines()[0])

    def test_the_help_shows_both_ways_to_give_the_first_text(self):
        out = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(out):
            peer.main(["start", "--help"])
        for words in ("--body-file", '-- "<first text>"'):
            self.assertIn(words, out.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
