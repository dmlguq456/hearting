#!/usr/bin/env python3
"""12-30: an answer to a registered owner reaches it, or its writer reads at once that it did not.

An owner runs without a window, so nothing ever took a peer letter written to its session: 38 lay `pending` while
`prompt` said the runtime would deliver them. `prompt` now puts the text where `capability-route correct` does.

The owner's rows, its input state, its lease, the send command, the hand-over inside its turn and the runner's pass
are the real ones in a private state root. No window, model or live session is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import re
import shlex
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


seats = load("prompt_to_owner_seats", "utilities/one_owner_question_1224.test.py")
import dispatch_owner_input as owner_input  # noqa: E402
import peer_address  # noqa: E402
import session_route_resume  # noqa: E402
from dispatch_contract import hold_supervisor_lease, supervisor_lease_path  # noqa: E402
from fixture_processes import unique_attempt_id  # noqa: E402
from harness_capabilities import parent_completion  # noqa: E402

steward, pm, handover = seats.steward, seats.pm, seats.handover
HARNESSES = ("claude", "codex", "opencode")
TRANSPORT = {"claude": "claude-active-turn", "codex": "codex-active-turn", "opencode": "opencode-next-turn"}
PARENT, STRANGER = ("claude", "parent-window"), ("codex", "another-window")
ANSWER = "표는 둘째 안으로 하세요."


class Owners(seats.Seats):
    """One registered owner whose supervisor lives in this process, and the windows that write to it."""

    @contextlib.contextmanager
    def owner_of(self, harness, *, parent=PARENT, supervised=True, **subtest):
        with self.fresh(harness=harness, parent=parent, **subtest):
            self.attempt = unique_attempt_id("att-letters")
            self.sid = "ses_owner" if harness == "opencode" else "0f0f0f0f-0000-7000-8000-00000000000a"
            self.harness, self.address = harness, f"{harness}:{self.sid}"
            self.register(self.attempt, parent=parent)
            lease = hold_supervisor_lease(self.jobs, self.attempt, supervisor_lease_path(self.jobs, self.attempt))
            with lease:
                self.control = self.bind(self.attempt, self.sid)
                if supervised:
                    yield
            if not supervised:
                yield

    def register(self, attempt, *, status="open", parent=PARENT):
        meta = {"attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
                "execution_surface": "registered-headless", "registered_worker": "1",
                "fallback_hop": "same-harness-headless", "worker_type": "owner", "harness": self.harness,
                "route_id": "rt-" + "1" * 16, "route_hash": "sha256:" + "1" * 64, "route_node": "one-shot",
                "parent_sid": parent[1], "parent_harness": parent[0], "launch_claimed": "1", "launch_started": "1",
                "completion_delivery": "app-server-supervised" if self.harness == "codex" else "session-resume-supervised",
                "parent_completion_delivery": parent_completion(parent[0])["carrier"],
                "supervisor_lease": "flock-v1", "supervisor_lease_nonce": "d" * 64,
                "supervisor_lease_file": str(supervisor_lease_path(self.jobs, attempt)), "attempt_id": attempt}
        with self.jobs.open("a") as out:
            out.write("2026-12-30T00:00:00Z\t%s\t/repo\t/wt\towner\t%s\n" % (
                status, ",".join("%s=%s" % item for item in meta.items())))

    def bind(self, attempt, session):
        """What the harness's supervisor does with the session its owner runs."""
        first = owner_input.PLACEHOLDER_THREAD if self.harness == "opencode" else session
        control = owner_input.OwnerInput(self.jobs, attempt, first, TRANSPORT[self.harness], lambda _event: None)
        control.bind_initial_thread(session)
        return control

    def ends(self, status="done", **meta):
        """The owner's registry row reaches its end."""
        extra = "".join(",%s=%s" % item for item in meta.items())
        self.jobs.write_text("".join(
            line.replace("\topen\t", "\t%s\t" % status) + extra + "\n" if self.attempt in line else line + "\n"
            for line in self.jobs.read_text().splitlines()))

    @contextlib.contextmanager
    def window(self, who):
        """The environment a command typed in ``who``'s own window has."""
        with mock.patch.dict(os.environ, session_route_resume.child_env(who[0], who[1]), clear=True):
            yield

    def prompt(self, who, *argv):
        """`peer-steward prompt <argv>` typed in ``who``'s window: ``(exit code, its line, what stderr says)``."""
        self.forget()
        out, err = io.StringIO(), io.StringIO()
        with self.window(who), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = steward.main(["prompt", *argv])
        return code, out.getvalue().strip(), err.getvalue().strip()

    def answer(self, who, text=ANSWER, to=None):
        return self.prompt(who, to or self.address, text)

    def kept(self, attempt=None):
        """The texts the owner's input holds, with the state of each."""
        value = owner_input.correction_receipt(owner_input._path(self.jobs, attempt or self.attempt))
        return [(item["text"], item["state"]) for item in value.get("requests", ())]

    def owner_reads(self):
        """What the running owner is given next, by its harness's own way in."""
        if self.harness == "opencode":      # a next turn
            text = self.control.prepare("go on")
            self.control.started("turn-2")
            return text
        if self.harness == "codex":         # a steer of the running turn
            self.control.started("turn-1")
            sent = []
            self.control.tick(mock.Mock(next_id=7, send=sent.append))
            self.control.response({"id": 7, "result": {"turnId": "turn-1"}})
            return sent[0]["params"]["input"][0]["text"] if sent else ""
        given = []                          # the tool-end hook of the running turn
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(self.jobs), "AGENT_DISPATCH_ATTEMPT_ID": self.attempt}):
            owner_input.hand_over_in_turn(self.sid, given.append, deadline=time.monotonic() + 30)
        return "".join(given)

    def nothing_waits(self):
        self.assertEqual((self.letters(), self.kept()), ([], []))


class RunningOwnerTest(Owners):
    def test_the_printed_reply_command_reaches_the_running_owner_that_asked(self):
        """The whole way: the owner asks its parent's window, and that window types the command it was shown."""
        for harness in HARNESSES:
            for other in HARNESSES:
                parent = (other, "parent-window")
                with self.owner_of(harness, parent=parent):
                    text, asked = self.write(parent, sender=(harness, self.sid), body="첫째 안과 둘째 안 중 어느 쪽인가요?")
                    shown = pm.receiver_guidance(text, seats.endpoint(parent))
                    command = re.search(r"`hearting run peer-steward (prompt [^`]*)`", shown)[1]
                    answer = self.root / "answer.md"
                    answer.write_text(ANSWER)
                    code, line, said = self.prompt(parent, *shlex.split(command.replace("<file>", str(answer)))[1:])
                    self.assertEqual(code, 0, line + said)
                    self.assertRegex(line, r"^prompted=queued target=%s .* via=owner-input attempt=%s " % (
                        re.escape(self.address), self.attempt))
                    self.assertIn("nothing to resend - this running worker takes it", said)
                    self.assertEqual(self.letters(), [asked], "no peer letter waits for a session that takes none")
                    given = self.owner_reads()
                    self.assertIn(ANSWER, given)
                    self.assertIn("prompt %s:%s " % parent, given, "the owner is shown how to write back")
                    self.assertNotIn("It does not run your route", given)
                    self.assertEqual([state for _text, state in self.kept()], ["accepted"])

    def test_the_window_that_took_the_seat_over_is_the_parent_now(self):
        for harness in HARNESSES:
            with self.owner_of(harness):
                self.hand_on(PARENT, ("codex", "next-window"))
                self.assertEqual(self.answer(("codex", "next-window"))[0], 0)
                given = self.owner_reads()
                self.assertIn(ANSWER, given)
                self.assertNotIn("It does not run your route", given)

    def test_another_session_reaches_it_as_correct_lets_it_and_the_owner_is_told_who_it_is(self):
        for harness in HARNESSES:
            with self.owner_of(harness):
                self.assertEqual(self.answer(STRANGER)[0], 0)
                given = self.owner_reads()
                self.assertIn(ANSWER, given)
                self.assertIn("It does not run your route", given)

    def test_the_same_words_wait_once_and_go_again_after_they_were_taken(self):
        for harness in HARNESSES:
            with self.owner_of(harness):
                first, again = self.answer(PARENT), self.answer(PARENT)
                self.assertEqual((first[0], again[0], len(self.kept())), (0, 0, 1))
                self.owner_reads()
                self.assertEqual(self.answer(PARENT)[0], 0)
                self.assertEqual([state for _text, state in self.kept()], ["accepted", "queued"])

    def test_an_open_owner_that_nothing_of_takes_input_is_not_said_to_take_it(self):
        for who in (PARENT, STRANGER):
            with self.owner_of("codex", supervised=False, who=who):
                code, line, said = self.answer(who)
                self.assertEqual(code, 5, line + said)
                self.assertRegex(line, "^prompted=unverified .*via=owner-input ")
                self.assertIn("not delivered yet", said)
                self.assertIn("capability-route correct --attempt-id " + self.attempt, said)
                self.assertEqual(self.letters(), [])

    def test_an_older_owners_letter_goes_to_the_one_doing_its_work_now(self):
        with self.owner_of("claude"):
            older, self.attempt = self.attempt, unique_attempt_id("att-replacement")
            self.register(self.attempt)
            with hold_supervisor_lease(self.jobs, self.attempt, supervisor_lease_path(self.jobs, self.attempt)):
                self.bind(self.attempt, "0f0f0f0f-0000-7000-8000-00000000000b")
                import capability_route_worktree
                with mock.patch.object(capability_route_worktree, "_current_owner_attempt", return_value=self.attempt):
                    code, line, _said = self.answer(PARENT)
            self.assertEqual((code, len(self.kept()), self.kept(older)), (0, 1, []))
            self.assertIn("attempt=" + self.attempt, line)


class EndedOwnerTest(Owners):
    ENDS = {"passed": ("done", {"failure_class": "pass", "note": "completed-supervisor"}),
            "blocked": ("done", {"note": "dead-worker-blocked"}),   # `correct` keeps an answer for this one
            "stopped": ("cancelled", {"failure_class": "cancelled"})}

    def test_its_writer_is_told_and_nothing_is_kept_or_started(self):
        import work_start
        for harness in HARNESSES:
            for how, (status, meta) in self.ENDS.items():
                with self.owner_of(harness, supervised=False, how=how), \
                     mock.patch.object(work_start, "start_work") as start:
                    self.ends(status, **meta)
                    body = self.root / "more.md"
                    body.write_text(ANSWER)
                    code, line, said = self.prompt(PARENT, self.address, "--body-file", str(body))
                    self.assertEqual(code, 5, line)
                    self.assertRegex(line, "^prompted=false .*reason=owner-ended")
                    self.assertIn("this worker has ended", said)
                    self.assertIn("hearting run capability-route correct --attempt-id %s --message-file %s" % (
                        self.attempt, body), said)
                    code, line, said = self.answer(STRANGER)
                    self.assertEqual((code, "reason=owner-ended" in line), (5, True), line)
                    self.assertIn("claude:parent-window", said)
                    self.assertNotIn("--message-file", said)
                    self.assertEqual((self.letters(), self.kept()), ([], []))
                    start.assert_not_called()

    def test_one_that_ends_while_it_is_written_to_keeps_nothing_either(self):
        for how in ("passed", "blocked"):
            with self.owner_of("claude", how=how):
                status, meta = self.ENDS[how]
                move = owner_input.move_parked_consumer

                def ends_now(*args, **kwargs):      # after the command's own look, before the input lock
                    self.ends(status, **meta)
                    return move(*args, **kwargs)
                with mock.patch.object(owner_input, "move_parked_consumer", side_effect=ends_now):
                    code, line, _said = self.answer(PARENT)
                self.assertEqual((code, "reason=owner-ended" in line), (5, True), line)
                self.assertEqual((self.letters(), self.kept()), ([], []))

    def test_one_whose_row_moved_to_the_archive_has_still_ended(self):
        import dispatch_registry_archive
        with self.owner_of("claude", supervised=False):
            self.ends()
            row = self.jobs.read_text().splitlines()
            self.jobs.write_text("")
            with mock.patch.object(dispatch_registry_archive, "archived_rows", return_value=row):
                self.assertIn("reason=owner-ended", self.answer(PARENT)[1])


class WaitingLetterTest(Owners):
    """Letters written before this: they lie `pending` under a message duty the runner looks at again and again."""

    def old_letter(self, **options):
        _text, ref = self.write((self.harness, self.sid), sender=PARENT, original_target=self.address, **options)
        steward._schedule_message_obligation(pm._read_pending(ref), self.address)
        return ref

    def one_pass(self, ref):
        """The runner's look at one duty. What the harness's own records say of a session whose transcript lies in
        a worker's home is `unknown`; everything after that is real."""
        from fleet.collectors import steward as census
        self.forget()
        store = seats.peer_obligations.ObligationStore()
        with mock.patch.object(census, "session_liveness", return_value="unknown"), \
             mock.patch.object(pm, "deliver_pending_codex", return_value={"status": "held", "reason": "held"}):
            steward._resume_message_obligation(store.get("message-" + ref), store)
        duty = store.get("message-" + ref)
        return duty["state"], (duty["observation"] or {}).get("reason"), store.get("delay-" + ref) is not None

    def test_the_runner_closes_one_to_an_ended_owner_and_tells_its_sender(self):
        for harness in HARNESSES:
            with self.owner_of(harness, supervised=False):
                ref = self.old_letter()
                # The owner ran under an earlier release: only its own input record names its session.
                (self.root / "supervisor-state" / "owner-sessions.index").unlink(missing_ok=True)
                self.assertEqual(self.one_pass(ref)[0], "pending", "its owner is still open")
                self.ends()
                self.assertEqual(self.one_pass(ref), ("cancelled", "recipient-session-ended", True))

    def test_a_letter_to_any_other_session_and_a_request_stay_as_they_were(self):
        with self.owner_of("claude", supervised=False):
            self.ends()
            from peer_steward_native import letter_lifetime
            self.assertEqual(letter_lifetime({}, "claude", self.sid, "unknown"), "ended")
            self.assertEqual(letter_lifetime({}, "claude", self.sid, "live"), "live")
            self.assertEqual(letter_lifetime({"request": {"role": "request"}}, "claude", self.sid, "unknown"), "unknown")
            self.assertEqual(letter_lifetime({}, "codex", self.sid, "unknown"), "unknown")
            self.assertEqual(letter_lifetime({}, "claude", "some-window", "unknown"), "unknown")


class OrdinaryWindowTest(Owners):
    def test_a_window_is_written_to_as_before_and_no_registry_is_read_for_it(self):
        for harness in HARNESSES:
            with self.owner_of(harness), \
                 mock.patch.object(owner_input, "owner_attempt", create=True, side_effect=AssertionError("read")), \
                 mock.patch.object(pm, "deliver_pending_codex", return_value={"status": "queued", "reason": "held"}):
                code, line, said = self.answer(PARENT, to=harness + ":some-window")
                (ref,) = self.letters()
                self.assertEqual(code, 0, line)
                self.assertRegex(line, r"^prompted=queued target=%s:some-window .* ref=%s " % (harness, ref))
                self.assertIn("the runtime delivers ref=" + ref, said)
                self.assertEqual(self.kept(), [])

    def test_an_owners_session_a_person_opened_in_a_window_is_that_window(self):
        for harness in HARNESSES:
            here = [{"harness": harness, "sid": None, "pid": 0, "env": {}, "binding": None}]
            with self.owner_of(harness, supervised=False), \
                 mock.patch.object(peer_address, "native_sessions", return_value=here), \
                 mock.patch.object(pm, "deliver_pending_codex", return_value={"status": "queued", "reason": "held"}):
                self.ends()
                here[0]["sid"] = self.sid
                self.assertEqual(self.answer(PARENT)[0], 0)
                self.assertEqual(len(self.letters()), 1)


class SessionIndexTest(Owners):
    def test_the_first_look_lists_earlier_owners_once_and_the_latest_attempt_stands(self):
        with self.owner_of("claude"):
            index = self.root / "supervisor-state" / "owner-sessions.index"
            index.unlink()
            with mock.patch.object(Path, "glob", autospec=True, side_effect=Path.glob) as listed:
                for _look in range(3):
                    self.assertEqual(owner_input.owner_sessions(self.jobs), {self.sid: self.attempt})
                self.assertEqual(listed.call_count, 1, "one listing, ever")
                resumed = unique_attempt_id("att-resumed")
                self.register(resumed)
                self.bind(resumed, self.sid)
                self.assertEqual(owner_input.session_owner(self.jobs, "claude", self.sid).attempt, resumed)
                self.assertIsNone(owner_input.session_owner(self.jobs, "codex", self.sid))
                self.assertEqual(listed.call_count, 1)

    def test_no_owner_was_ever_supervised_here(self):
        with self.fresh():
            self.assertEqual(owner_input.owner_sessions(self.jobs), {})
            self.assertFalse((self.root / "supervisor-state").exists())


if __name__ == "__main__":
    unittest.main()
