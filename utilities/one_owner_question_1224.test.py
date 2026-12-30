"""12-24: letters, requests, questions and notices ask one question - whose is this now.

``dispatch_seat_handover.session_successor`` answers it for all four. A request and a notice go on with the
recorded move. A question and a letter stay with the session they were kept for until that one is proved ended
(``after_end``): an old window goes on working after its card is accepted, and the person may close the new one.

The moves are the rows Hearting's own writers record, and the letters run through the real send, listing, claim and
receipt in a private state root; only who has ended is a fixture. No window, process or model is used.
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
from tempfile import TemporaryDirectory
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "tools")]
import dispatch_seat_handover as handover  # noqa: E402
import human_gate_observation as observation  # noqa: E402
import human_wait_state as waits  # noqa: E402
import peer_obligations  # noqa: E402
import peer_request  # noqa: E402
import session_tidy as tidy  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("peer_steward_one_owner_1224", str(HERE / "peer-steward.py"))
steward = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = steward
_SPEC.loader.exec_module(steward)
pm = steward.peer_message

OTHER = ("codex", "someone-else")
PAIRS = (("claude", "claude"), ("codex", "codex"), ("opencode", "opencode"), ("claude", "codex"), ("codex", "opencode"),
         ("opencode", "claude"))
DAY = 86400


def endpoint(pair):
    return {"harness": pair[0], "session_id": pair[1]}


class Seats(unittest.TestCase):
    """A private state root, the real writers of a move, and ``self.over``: the sessions that have ended."""

    @contextlib.contextmanager
    def fresh(self, **subtest):
        self.over = set()
        saved = dict(os.environ)
        with self.subTest(**subtest), TemporaryDirectory(prefix="one-owner-") as root, \
             mock.patch.object(observation, "_session_liveness_probe", side_effect=lambda **_seen: self.liveness), \
             mock.patch.object(peer_obligations, "ensure_normal_runner", return_value=None):
            self.root = Path(root)
            for key in tuple(os.environ):
                if key.startswith(("AGENT_", "HERDR_", "XDG_", "CLAUDE_", "CODEX_", "OPENCODE_")):
                    os.environ.pop(key)
            os.environ.update({name: str(self.root / name.lower()) for name in (
                "HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR")})
            self.jobs = self.root / "jobs.log"
            self.jobs.touch()
            os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
            self.forget()
            try:
                yield
            finally:
                os.environ.clear()
                os.environ.update(saved)
                self.forget()

    def forget(self):
        """What one process remembers for a second; every step below stands for a process of its own."""
        pm._PARKED_MEMO.clear()
        getattr(pm, "_MOVED_MEMO", {}).clear()

    def liveness(self, _harness, sid):
        return "ended" if sid in self.over else "live"

    def hand_on(self, old, new, *, closes=True):
        """The row an accepted card records; ``closes``: the old window is closed after it, as it is when all goes well."""
        self.assertIsNotNone(handover.record_retire_handover(
            old[1], old[0], new[1], new[0], jobs=self.jobs, successor_seat=tidy.Seat("pane", "seat-of-" + new[1])))
        if closes:
            self.over.add(old[1])
        self.forget()

    def clear(self, old, new):
        """The row a confirmed /clear leaves; the replaced conversation may still read live (Codex)."""
        tidy._append_ledger_entry(tidy.Seat("pane", "seat-of-" + old[1]), {
            "event": "succession", "source": "tidy-clear", "harness": old[0],
            "from": old[1], "sid": new, "ts": time.time()})
        self.forget()

    # --- letters
    def write(self, to, *, sender=OTHER, body="a letter", age=0, **options):
        text, ref = pm.prepare_peer_message(body, endpoint(sender), endpoint(to), defer=True, receipt="native-pending",
                                            **options)
        if age:
            pm._save_pending(dict(pm._read_pending(ref), created=time.time() - age))
        self.forget()
        return text, ref

    def owner(self, ref):
        self.forget()
        who = pm.pending_delivery_recipient(pm._read_pending(ref))
        return who["harness"], who["session_id"]

    def takes(self, who):
        """What ``who``'s own next boundary hands it (Claude, OpenCode) or its queue callback submits (Codex)."""
        self.forget()
        if who[0] == "codex":
            with mock.patch.object(pm, "deliver_pending_codex") as deliver:
                pm.retry_pending_codex(endpoint(who))
            return [call.args[0] for call in deliver.call_args_list]
        rows = pm.emit_peer_context(endpoint(who), "PostToolUse", native_delivery=True, stream=io.StringIO())
        return [row["ref"] for row in rows or ()]

    def send(self, target, body="a letter", *, resolves=None):
        """The real send command: ``(exit code, its answer line, what it says on stderr)``."""
        self.forget()
        out, err = io.StringIO(), io.StringIO()
        args = steward.argparse.Namespace(target=target, text=body, body_file=None, body_stdin=False, no_trailer=False,
                                          ref=[], start_interrupted=False, force=False)
        found = mock.patch.object(steward, "_resolve_address_name", return_value=(endpoint(resolves or OTHER), None))
        with found if resolves else contextlib.nullcontext(), \
             mock.patch.object(steward, "_current_session_identity", return_value=(OTHER[1], OTHER[0])), \
             mock.patch.object(steward, "_current_shell_binding", return_value=(None, "")), \
             mock.patch.object(steward, "_prompt_codex_native_owner", return_value=None), \
             mock.patch.object(steward, "_prompt_codex_owner_conflict", return_value=False), \
             mock.patch.object(pm, "deliver_pending_codex", return_value={"status": "queued", "reason": "held"}), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = steward.cmd_prompt(args)
        return code, out.getvalue().strip(), err.getvalue().strip()

    def letters(self):
        return sorted(path.stem for path in pm._pending_dir().glob("*.json"))

    def runner_pass(self, ref):
        """One pass of the runner over the letter's duty, with its real close and its real notice to the sender."""
        import peer_steward_native
        import session_shell
        from fleet.collectors import steward as census
        self.forget()
        store = peer_obligations.ObligationStore()
        ends = lambda harness, sid, *_a, **_k: self.liveness(harness, sid)  # noqa: E731
        with mock.patch.object(steward, "_pass_lifetime", side_effect=ends), \
             mock.patch.object(peer_steward_native, "native_lifetime", side_effect=ends), \
             mock.patch.object(census, "session_liveness", side_effect=ends), \
             mock.patch.object(steward, "_current_shell_binding", return_value=(None, "")), \
             mock.patch.object(session_shell, "deliver_pending", return_value={"ok": True}), \
             mock.patch.object(pm, "deliver_pending_codex", return_value={"status": "queued", "reason": "held"}):
            steward._resume_message_obligation(store.get("message-" + ref), store)
        duty = store.get("message-" + ref)
        return duty["state"], (duty["observation"] or {}).get("reason"), store.get("delay-" + ref) is not None

    def unlist(self):
        """No session has a list of its letters."""
        for path in (pm._recipient_index_write_root() / "peer-messages" / "index").rglob("*.json"):
            path.unlink()

    def after_the_rebuild_takes(self, who):
        """``takes`` once the runner has rebuilt every list, so that nothing is missing from it only for being unlisted."""
        self.forget()
        pm.rebuild_recipient_index(pm._recipient_index_write_root())
        return self.takes(who)

    def receive(self, ref, text, who):
        self.forget()
        self.assertEqual(pm.receive_peer_message(text, endpoint(who)), 0)
        return pm._read_pending(ref)


class LetterTest(Seats):

    def test_a_letter_written_to_the_old_session_after_the_handover_reaches_the_new_one_once(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                old, new = (old, "A"), (new, "B")
                self.hand_on(old, new)
                text, ref = self.write(old)
                self.assertEqual(self.owner(ref), new)
                self.assertEqual(self.takes(old), [])
                self.assertEqual(self.takes(new), [ref])
                self.assertEqual(self.receive(ref, text, new)["state"], "received")
                self.assertEqual((self.takes(new), self.owner(ref)), ([], new))
                self.assertEqual(pm._read_pending(ref)["to"]["session_id"], "A", "the letter keeps its own address")

    def test_its_duty_closes_when_the_new_session_receives_it(self):
        for old, new in PAIRS:
            for scheduled in ("before the handover", "after it"):
                with self.fresh(old=old, new=new, scheduled=scheduled):
                    old_one, new_one = (old, "A"), (new, "B")
                    if scheduled == "after it":
                        self.hand_on(old_one, new_one)
                    text, ref = self.write(old_one)
                    duty = steward._schedule_message_obligation(pm._read_pending(ref), "%s:A" % old)
                    self.assertEqual(duty["intent"]["to"]["session_id"], "A")
                    if scheduled != "after it":
                        self.hand_on(old_one, new_one)
                    self.receive(ref, text, new_one)
                    duty = peer_obligations.ObligationStore().get("message-" + ref)
                    self.assertEqual((duty["state"], duty["delivery"]), ("complete", "acknowledged"))
                    self.assertEqual(duty["observation"]["receiver_receipt"]["recipient"]["session_id"], "B")

    def test_a_letter_whose_name_was_found_later_goes_on_too(self):
        """Two of the three letters from another session that a moved seat of this account ever left behind."""
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                text, ref = pm.prepare_peer_message(
                    "to a name", endpoint(OTHER), {"harness": None, "session_id": None, "name": "main-window"},
                    defer=True, receipt="target-not-found", original_target="main-window")
                steward._schedule_message_obligation(pm._read_pending(ref), "main-window")
                self.assertIsNotNone(pm.bind_unresolved_pending_recipient(ref, endpoint((old, "A"))))
                self.assertEqual(self.owner(ref), (old, "A"))
                self.hand_on((old, "A"), (new, "B"))
                self.assertEqual(self.owner(ref), (new, "B"))
                self.assertEqual(self.receive(ref, text, (new, "B"))["state"], "received")
                self.assertEqual(peer_obligations.ObligationStore().get("message-" + ref)["delivery"], "acknowledged")

    def test_the_runner_hands_it_to_the_new_session(self):
        import session_shell
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"))
            _text, ref = self.write(("claude", "A"))
            store = peer_obligations.ObligationStore()
            duty = steward._schedule_message_obligation(pm._read_pending(ref), "claude:A")
            with mock.patch.object(steward, "_current_shell_binding",
                                   side_effect=lambda _h, sid: ({"sid": sid}, "") if sid == "B" else (None, "")), \
                 mock.patch.object(session_shell, "deliver_pending", return_value={"ok": True}) as deliver:
                steward._resume_message_obligation(duty, store)
            deliver.assert_called_once_with(ref, "claude", "B")

    def test_a_send_to_an_ended_session_names_the_one_that_gets_it(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                self.hand_on((old, "A"), (new, "B"))
                code, answer, said = self.send(old + ":A")
                (ref,) = self.letters()
                fields = dict(part.split("=", 1) for part in answer.split() if "=" in part)
                self.assertEqual((code, fields["prompted"], fields["target"], fields["to_harness"], fields["ref"]),
                                 (0, "queued", new + ":B", new, ref), answer)
                self.assertIn("delivers ref=%s to %s:B once" % (ref, new), said)
                self.assertNotIn(old + ":A", answer + said)
                self.assertIsNotNone(peer_obligations.ObligationStore().get("message-" + ref))
                self.assertEqual(self.takes((new, "B")), [ref])

    def test_the_same_letter_sent_again_to_the_new_session_is_one_letter(self):
        for old, new in PAIRS:
            for first in ("while the old one worked", "after it ended", "to the new one first"):
                with self.fresh(old=old, new=new, first=first):
                    if first == "while the old one worked":
                        self.assertEqual(self.send(old + ":A")[0], 0)
                    self.hand_on((old, "A"), (new, "B"))
                    if first == "after it ended":
                        self.assertEqual(self.send(old + ":A")[0], 0)
                    sent = self.send(new + ":B")
                    if first == "to the new one first":
                        sent = self.send(old + ":A")
                    (ref,) = self.letters()
                    self.assertEqual(sent[0], 0, sent)
                    self.assertIn("ref=" + ref, sent[1])
                    self.assertEqual(self.takes((new, "B")), [ref])

    def test_a_session_that_ends_while_it_is_written_to_is_answered_for_the_same_way(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                self.hand_on((old, "A"), (new, "B"))
                look, calls = pm._seat_recipient, []

                def not_yet(row, original, asker, read_context):   # the command's own look came just before the end
                    calls.append(row)
                    return original if len(calls) == 1 else look(row, original, asker, read_context)
                with mock.patch.object(pm, "_seat_recipient", side_effect=not_yet):
                    code, answer, said = self.send(old + ":A")
                (ref,) = self.letters()
                self.assertEqual((code, answer.split()[:2], pm._read_pending(ref)["to"]["session_id"]),
                                 (0, ["prompted=queued", "target=%s:B" % new], "A"), answer)
                self.assertIn("to %s:B once" % new, said)

    def test_a_name_another_session_holds_now_is_refused_as_before(self):
        """The first letter is the seat's; whoever has the name now gets nothing, and the answer says so."""
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                self.assertEqual(self.send("main-window", resolves=(old, "A"))[0], 0)
                self.hand_on((old, "A"), (new, "B"))
                (ref,) = self.letters()
                self.assertEqual(self.send("main-window", resolves=(old, "C"))[:2],
                                 (5, "prompted=unverified reason=target-identity-changed ref=" + ref))
                self.assertEqual((self.letters(), self.owner(ref)), ([ref], (new, "B")))

    # --- a letter some window was handed already
    HANDED = (("codex", "queued", "native-queue-accepted"), ("claude", "queued", "claude-pty-prompt-submitted"),
              ("claude", "unverified", "hook-context-inflight"), ("opencode", "queued", "context-api-accepted"))

    def handed(self, who, state, receipt):
        """A letter ``who`` was handed and never confirmed, and its duty."""
        text, ref = self.write(who, body="handed over %s" % receipt)
        steward._schedule_message_obligation(pm._read_pending(ref), "%s:%s" % who)
        claim = {"rpc_claim": {"token": "0" * 32, "pid": 2 ** 22 + 1, "start": "1", "receipt": receipt,
                               "recipient": {**endpoint(who), "pane_id": None}}} if state == "unverified" else {}
        pm._save_pending(dict(pm._read_pending(ref), state=state, receipt=receipt, **claim))
        return text, ref

    def test_a_letter_the_old_window_was_handed_closes_with_it_and_its_sender_is_told(self):
        """The old window may have read it, so the new one is not sent it a second time."""
        for harness, state, receipt in self.HANDED:
            for new in ("claude", "codex", "opencode"):
                with self.fresh(harness=harness, receipt=receipt, new=new):
                    old = (harness, "A")
                    _text, ref = self.handed(old, state, receipt)
                    self.hand_on(old, (new, "B"))
                    self.assertEqual(self.owner(ref), old)
                    self.assertEqual(self.after_the_rebuild_takes((new, "B")), [])
                    self.assertEqual(self.runner_pass(ref), ("cancelled", "recipient-session-ended", True))

    def test_a_letter_the_new_window_was_handed_is_its_own_until_that_one_ends(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                _text, ref = self.write((old, "A"))
                steward._schedule_message_obligation(pm._read_pending(ref), old + ":A")
                self.hand_on((old, "A"), (new, "B"))
                claim = pm.reserve_pending_herdr(ref, endpoint((new, "B")), receipt="hook-context-inflight")
                self.assertIsNotNone(pm.begin_pending_write(claim, recipient=endpoint((new, "B"))))
                pm._save_pending(dict(pm._read_pending(ref), state="queued", rpc_claim=None, receipt="submitted"))
                self.assertEqual(self.owner(ref), (new, "B"))
                self.assertEqual(self.runner_pass(ref)[0], "pending")
                self.over.add("B")
                self.assertEqual(self.owner(ref), (new, "B"))
                self.assertEqual(self.runner_pass(ref), ("cancelled", "recipient-session-ended", True))

    def test_a_letter_its_sender_was_told_did_not_arrive_goes_to_no_later_session(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                _text, ref = self.write((old, "A"))
                steward._schedule_message_obligation(pm._read_pending(ref), old + ":A")
                self.hand_on((old, "A"), (new, "B"))
                self.over.add("B")                              # nobody left: closed, and its sender told
                self.assertEqual(self.runner_pass(ref), ("cancelled", "recipient-session-ended", True))
                self.over.discard("B")                          # opened again
                self.assertEqual((self.after_the_rebuild_takes((new, "B")), self.owner(ref)), ([], (old, "A")))
                self.assertEqual(self.send(old + ":A")[0], 0)   # the same words sent again are a new letter
                (again,) = set(self.letters()) - {ref, *self.notices(ref)}
                self.assertEqual(self.takes((new, "B")), [again])

    def notices(self, ref):
        """The rows that told the sender, never a letter of its own."""
        return [name for name in self.letters() if "delay-notice:" + ref in (pm._read_pending(name).get("refs") or ())]

    def test_a_letter_still_waiting_when_the_window_closed_goes_on_too(self):
        with self.fresh():
            _text, ref = self.write(("claude", "A"))
            self.hand_on(("claude", "A"), ("claude", "B"), closes=False)
            self.assertEqual(self.owner(ref), ("claude", "A"))
            self.over.add("A")
            self.assertEqual(self.owner(ref), ("claude", "B"))
            self.assertEqual(self.after_the_rebuild_takes(("claude", "B")), [ref])
        with self.fresh(what="a /clear replaces the conversation, whatever still holds it"):
            _text, ref = self.write(("codex", "A"))
            self.clear(("codex", "A"), "B")
            self.assertEqual(self.owner(ref), ("codex", "B"))

    def test_a_reader_of_every_row_finds_it_for_the_new_session(self):
        """Without a certified list a reader looks for rows that name a session: this one names the old id."""
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"), closes=True)
            self.hand_on(("claude", "B"), ("claude", "C"))
            _text, ref = self.write(("claude", "A"))
            self.unlist()
            for _pass in ("every row", "the list that pass published"):
                self.forget()
                self.assertEqual([row["ref"] for row in pm.pending_messages(endpoint(("claude", "C")))], [ref])
                self.assertEqual(pm.pending_messages(endpoint(("claude", "B"))), [])

    def test_the_list_a_send_leaves_holds_what_came_to_the_earlier_window(self):
        """With no list yet, the send of the next letter writes the new window's from what it read on its way."""
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                self.hand_on((old, "A"), (new, "B"))
                _text, ref = self.write((old, "A"))
                self.unlist()
                _text, sent = self.write((new, "B"), body="another letter")
                self.assertEqual(set(self.takes((new, "B"))), {ref, sent})

    # --- what stays where it was
    def test_until_the_old_window_has_ended_its_letters_are_its_own(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                old, new = (old, "A"), (new, "B")
                self.hand_on(old, new, closes=False)
                text, ref = self.write(old)
                self.assertEqual((self.takes(new), self.takes(old)), ([], [ref]))
                self.assertEqual(self.receive(ref, text, old)["state"], "received")

    def test_a_new_window_the_person_closed_leaves_them_with_the_old_one(self):
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"), closes=False)
            self.over.add("B")
            _text, ref = self.write(("claude", "A"))
            self.assertEqual((self.owner(ref), self.takes(("claude", "A"))), (("claude", "A"), [ref]))

    def test_with_every_session_of_the_seat_ended_it_waits_where_it_was(self):
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.over.add("B")
            _text, ref = self.write(("claude", "A"))
            self.assertEqual(self.owner(ref), ("claude", "A"))
            self.over.discard("B")                              # opened again
            self.assertEqual(self.owner(ref), ("claude", "B"))

    def test_an_end_that_cannot_be_told_moves_nothing(self):
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"))
            _text, ref = self.write(("claude", "A"))
            with mock.patch.object(self, "liveness", return_value="unknown"):
                self.assertEqual(self.owner(ref), ("claude", "A"))
            with mock.patch.object(handover, "_pass_lineage_graph", side_effect=OSError("unreadable")):
                self.assertEqual(self.owner(ref), ("claude", "A"))

    def test_what_a_session_wrote_to_the_one_before_it_never_comes_back_to_the_seat(self):
        """The reply that accepts a card is such a letter: every one that stayed undelivered in the 30 days to 12-24."""
        for writer in ("B", "C"):
            with self.fresh(writer=writer):
                self.hand_on(("claude", "A"), ("claude", "B"))
                self.hand_on(("claude", "B"), ("claude", "C"), closes=False)
                _text, ref = self.write(("claude", "A"), sender=("claude", writer), body="card accepted")
                self.assertEqual(self.owner(ref), ("claude", "A"))
                self.assertEqual((self.takes(("claude", "B")), self.takes(("claude", "C"))), ([], []))

    # --- a program the old session left running: it writes under that session's id (12-30)
    def left_running(self, old, body="step 1000 done"):
        """The real send command in the environment that program inherited: ``(ref, its answer line)``."""
        before = set(self.letters())
        with mock.patch.object(sys.modules[__name__], "OTHER", old):
            code, answer, _said = self.send("%s:%s" % old, body)
        self.assertEqual(code, 0, answer)
        (ref,) = set(self.letters()) - before
        self.assertEqual(pm._read_pending(ref)["from"]["session_id"], old[1])
        return ref, answer

    def an_older_release_left(self, old, body="step 2000 done"):
        """The row and duty an older release's command leaves: it names the old session, ended or not."""
        _text, ref = self.write(old, sender=old, body=body, original_target="%s:%s" % old, server="default")
        steward._schedule_message_obligation(pm._read_pending(ref), "%s:%s" % old)
        return ref

    def test_what_a_program_of_the_old_session_sends_there_reaches_the_new_one_once(self):
        for old, new in PAIRS:
            for release in ("this one", "an older one"):
                with self.fresh(old=old, new=new, release=release):
                    old_one, new_one = (old, "A"), (new, "B")
                    self.hand_on(old_one, new_one)
                    if release == "this one":
                        ref, answer = self.left_running(old_one)
                        self.assertIn("target=%s:B" % new, answer)
                    else:
                        ref = self.an_older_release_left(old_one)
                    self.assertEqual(self.owner(ref), new_one)
                    self.assertEqual((self.takes(old_one), self.takes(new_one)), ([], [ref]))
                    row = pm._read_pending(ref)
                    if row["state"] != "received":            # Codex: its queue brings the text back as a prompt
                        row = self.receive(ref, row["text"], new_one)
                    self.assertEqual(row["state"], "received")
                    self.assertEqual((self.takes(old_one), self.after_the_rebuild_takes(new_one)), ([], []))
                    self.assertEqual(peer_obligations.ObligationStore().get("message-" + ref)["delivery"], "acknowledged")

    def test_the_runner_hands_what_an_older_release_left_to_the_new_session(self):
        import session_shell
        for new in ("claude", "codex"):
            with self.fresh(new=new):
                self.hand_on(("claude", "A"), (new, "B"))
                ref = self.an_older_release_left(("claude", "A"))
                store = peer_obligations.ObligationStore()
                with mock.patch.object(steward, "_current_shell_binding",
                                       side_effect=lambda _h, sid: ({"sid": sid}, "") if sid == "B" else (None, "")), \
                     mock.patch.object(steward, "_codex_shell_start_gate", return_value=False), \
                     mock.patch.object(steward, "_codex_submission", return_value={}), \
                     mock.patch.object(pm, "deliver_pending_codex", return_value={"status": "queued"}) as queue, \
                     mock.patch.object(session_shell, "deliver_pending", return_value={"ok": True}) as shell:
                    steward._resume_message_obligation(store.get("message-" + ref), store)
                self.assertEqual([call.args for call in shell.call_args_list], [(ref, "claude", "B")] * (new == "claude"))
                self.assertEqual([call.args for call in queue.call_args_list], [(ref,)] * (new == "codex"))
                self.assertIn(store.get("message-" + ref)["state"], peer_obligations._PENDING_STATES)

    def test_until_the_old_window_has_ended_what_its_program_sends_is_its_own(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                old_one, new_one = (old, "A"), (new, "B")
                self.hand_on(old_one, new_one, closes=False)
                ref, _answer = self.left_running(old_one)
                self.assertEqual((self.owner(ref), self.takes(new_one)), (old_one, []))
                with mock.patch.object(self, "liveness", return_value="unknown"):
                    self.assertEqual(self.owner(ref), old_one)
                self.over.add("A")                             # still waiting when the window closed
                self.assertEqual(self.owner(ref), new_one)

    def test_a_line_hearting_keeps_in_the_old_sessions_own_name_stays(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                old_one = (old, "A")
                _text, late = self.write(old_one, sender=old_one, body="progress", age=2 * 3600)
                duty = steward._ensure_sender_delay_notice(pm._read_pending(late))
                booked = {"id": "retire-1", "intent": {"identity": {"pane": "w1:p1"}}}
                self.assertTrue(steward._retain_retire_result(endpoint(old_one), booked, "a worker"))
                self.hand_on(old_one, (new, "B"))
                kept = {ref: pm._read_pending(ref)["receipt"] for ref in self.letters() if ref != late}
                self.assertEqual(sorted(kept.values()), ["retire-complete", "sender-delay-notice"], duty)
                for ref in kept:
                    row = pm._read_pending(ref)
                    self.assertEqual((row["from"]["session_id"], row["to"]["session_id"]), ("A", "A"))
                    self.assertEqual(self.owner(ref), old_one)
                self.assertFalse(set(kept) & set(self.after_the_rebuild_takes((new, "B"))))

    def test_only_a_letter_goes_on(self):
        for what, options in (("a line Hearting types itself", {"with_trailer": False}),
                              ("a letter its thirty days are over for", {"age": 31 * DAY})):
            with self.fresh(what=what):
                self.hand_on(("claude", "A"), ("claude", "B"))
                _text, ref = self.write(("claude", "A"), **options)
                self.assertEqual(self.owner(ref), ("claude", "A"))
        with self.fresh(what="a received letter stays with who received it"):
            text, ref = self.write(("claude", "A"))
            self.receive(ref, text, ("claude", "A"))
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.assertEqual(self.owner(ref), ("claude", "A"))
            self.assertIsNotNone(pm._validated_pending_receiver_proof(pm._read_pending(ref)))
        with self.fresh(what="also when it was handed on once more"):
            self.hand_on(("claude", "A"), ("claude", "B"))
            text, ref = self.write(("claude", "A"))
            self.receive(ref, text, ("claude", "B"))
            self.hand_on(("claude", "B"), ("claude", "C"))
            self.assertEqual(self.owner(ref), ("claude", "B"))
            self.assertIsNotNone(pm._validated_pending_receiver_proof(pm._read_pending(ref)))

    def test_a_boundary_reads_no_lineage_for_the_letters_that_name_its_window(self):
        with self.fresh():
            _text, ref = self.write(("claude", "A"))
            with mock.patch.object(handover, "_pass_lineage_graph", side_effect=AssertionError("lineage read")):
                self.assertEqual([row["ref"] for row in pm.pending_messages(
                    endpoint(("claude", "A")), indexed_candidates=True)], [ref])


class OneQuestionTest(Seats):
    """The four kinds over the same moves, each as it was before."""

    def kinds(self, old):
        """Who each kind kept for ``old`` belongs to now."""
        import session_notice
        question = {"harness": old[0], "session_id": old[1]}
        notice = {"kind": "provenance", **endpoint(old)}
        self.assertEqual(session_notice._lineage(None, *old), notice)
        followed = peer_request.follow(endpoint(old))
        return {"request": (followed["harness"], followed["session_id"]),
                "notice": handover._notice_recipient_binding(notice, self.jobs, old[0]),
                "question": waits.message_holder(question),
                "letter": self.owner(self.write(old, body="letter %d" % time.monotonic_ns())[1])}

    def test_all_four_ask_the_same_function(self):
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"))
            asked = []

            def answer(session, *, harness=None, after_end=False, **_rest):
                asked.append((harness, session, after_end))
                return "elsewhere", "codex"
            with mock.patch.object(handover, "session_successor", side_effect=answer):
                self.assertEqual(set(self.kinds(("claude", "A")).values()), {("codex", "elsewhere")})
            self.assertEqual(set(asked), {("claude", "A", False), ("claude", "A", True)})

    def test_a_request_and_a_notice_go_with_the_move_a_question_and_a_letter_after_the_end(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                old, new = (old, "A"), (new, "B")
                self.assertEqual(set(self.kinds(old).values()), {old})
                self.hand_on(old, new, closes=False)
                self.assertEqual(self.kinds(old), {"request": new, "notice": new, "question": old, "letter": old})
                self.over.add("A")
                self.assertEqual(set(self.kinds(old).values()), {new})

    def test_with_the_whole_seat_ended_a_question_goes_to_the_last_and_a_letter_waits(self):
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.over.add("B")
            self.assertEqual(self.kinds(("claude", "A")), {
                "request": ("claude", "B"), "notice": ("claude", "B"), "question": ("claude", "B"),
                "letter": ("claude", "A")})

    def test_an_unreadable_lineage_moves_nothing(self):
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"))
            with mock.patch.object(handover, "_pass_lineage_graph", side_effect=OSError("unreadable")):
                self.assertEqual(self.kinds(("claude", "A")), {
                    "request": ("claude", "A"), "notice": None, "question": None, "letter": ("claude", "A")})


if __name__ == "__main__":
    unittest.main()
