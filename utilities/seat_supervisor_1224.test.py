"""12-24: what was kept for a session that ended with no successor goes to the one open session that supervises it.

``dispatch_seat_handover.seat_supervisor`` is the one rule; a letter, a request and a finished job's completion ask it.
None, or more than one, open supervisor: it waits as before, and so does what is for a session that is only gone (a
reboot): ended is what a session said of itself. The supervision is what Hearting's own grant writes, an end what the
end hooks write, the letters and requests run through the real send, listing, claim and receipt, and the completions
through the runner's real pass and the sessions' own hooks, in private state roots; only whose process is there is a
fixture (as in the two suites whose fixtures these are).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import subprocess
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent


def _suite(name):
    spec = importlib.util.spec_from_file_location("fixtures_" + name, str(HERE / (name + ".test.py")))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


one = _suite("one_owner_question_1224")
import session_notice  # noqa: E402
from peer_steward_native import received_by_a_holder  # noqa: E402
REAL_NOTIFY = session_notice.notify                       # before any test stands in for it
REAL_PROBE = one.observation._session_liveness_probe      # who is there by the processes, before any test stands in for it
steward, pm, handover, waits, peer_request = one.steward, one.pm, one.handover, one.waits, one.peer_request
endpoint, PAIRS, OTHER, DAY = one.endpoint, one.PAIRS, one.OTHER, one.DAY
# The two ends a session's own run leaves, then notices of the same session and runs that are not one.
RUN_ENDS = (
    ("experiment final", "experiment:r1:final:row:1:claude:A", "read-notice"),
    ("compute run end", "compute-run:r1:claude:A", "report-to-user"),
)
NOT_RUN_ENDS = (
    ("attention", "experiment:r1:attention:row:abc:1:claude:A", "read-notice"),
    ("checkpoint", "experiment:r1:checkpoint:row:600:1:claude:A", "read-notice"),
    ("attention at a checkpoint", "experiment:r1:attention-checkpoint:row:600:abc:1:claude:A", "read-notice"),
    ("compute run claim", "compute-run-claim:r1:1:claude:A", "read-notice"),
    ("steward check", "steward-check:abc", "report-to-user"),
    ("steward panel", "steward-panel:claude:A:1:0", "read-notice"),
    ("interrupted work", "native-resume-v1:abc", "continue-interrupted-work"),
    ("frame answer", "frame-answer:abc", "run-resume-command"),
    ("route resume blocked", "route-resume-blocked:abc", "read-notice"),
    ("capacity resume", "capacity-resume:rt-x:1", "report-to-user"),
    ("batch expired", "batch-expired:abc", "report-to-user"),
    ("parent deploy", "parent-deploy-ready:abc", "report-to-user"),
)
LINE = "[감독에게 전달 — 원래 %s:%s 앞으로 온 것인데, 그 세션이 끝났고 이은 세션이 없음] (ref %s)\n"


def works_in(root, *who, folder="repository"):
    """Each session's own ledger says where it works, as its start hook does."""
    git = Path(root) / folder / ".git"
    if folder != "no-repository":
        git.mkdir(parents=True, exist_ok=True)
        (git / "HEAD").write_text("ref: refs/heads/main\n")
    git.parent.mkdir(parents=True, exist_ok=True)
    for harness, sid in who:
        seat = one.tidy.Seat("native", one.tidy._native_session_key(harness, sid))
        if not any(row.get("cwd") for row in one.tidy._read_ledger_lines(seat)):
            one.tidy._append_ledger_entry(seat, {"event": "start", "source": "startup", "harness": harness, "sid": sid,
                                                 "ts": time.time() - 60, "cwd": str(git.parent)})


def says_it_ends(messages, *who, reason="prompt_input_exit"):
    """What each session's own end hook leaves, on any harness."""
    for harness, sid in who:
        messages.observe_steward_end(harness, sid, reason=reason)


def grant(messages, holder, target, source="start"):
    """The supervision one session takes of another, as ``start``, ``watch`` and the panel write it."""
    assert messages.mark_steward(holder[0], holder[1], {"harness": target[0], "session_id": target[1], "name": None},
                                 source, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), source)


class Seats(one.Seats):
    @contextlib.contextmanager
    def fresh(self, **subtest):
        with super().fresh(**subtest), mock.patch("peer_address.native_sessions", side_effect=lambda: list(self.windows)):
            self.windows = []           # the open windows the processes show, beside ``over``
            yield

    def forget(self):
        super().forget()
        getattr(handover, "_SUPERVISION", {}).clear()

    def supervise(self, holder, target, source="start"):
        works_in(self.root, holder, target)
        grant(pm, holder, target, source)
        self.forget()

    def ends(self, *who, **how):
        says_it_ends(pm, *who, **how)
        self.goes(*who)

    def goes(self, *who):
        """Their processes are gone, and nothing was said: the machine went down, or they were killed."""
        self.over |= {sid for _harness, sid in who}
        self.forget()

    def hand_on(self, old, new, *, closes=True):
        works_in(self.root, old, new)
        super().hand_on(old, new, closes=closes)
        if closes:
            self.ends(old)

    def line(self, ref, who):
        return LINE % (*who, ref[:8])

    def ask(self, sender, target, body="look at it", **options):
        """The real ``request`` command of ``sender``: ``(exit code, its answer line)``."""
        import peer_address
        args = steward.argparse.Namespace(target="there", text=body, body_file=None, body_stdin=False, title=None, rev=None,
                                          cancel=False, reason=None, route=None, **options)
        return self.command(steward.cmd_request, args, sender, mock.patch.object(
            peer_address, "resolve", return_value=(endpoint(target), None)))

    def answer(self, reporter, request, result="done", **options):
        args = steward.argparse.Namespace(rq=request, rev=None, partial=False, reject=None, result=result, remaining=None,
                                          artifact=None, file=None, body_file=None, body_stdin=False, **options)
        return self.command(steward.cmd_report, args, reporter, contextlib.nullcontext())

    def command(self, run, args, who, found):
        self.forget()
        out = io.StringIO()
        with found, mock.patch.object(steward, "_current_session_identity", return_value=(who[1], who[0])), \
             mock.patch.object(steward, "_current_shell_binding", return_value=(None, "")), \
             mock.patch.object(steward, "_prompt_codex_native_owner", return_value=None), \
             mock.patch.object(steward, "_prompt_codex_owner_conflict", return_value=False), \
             mock.patch.object(pm, "deliver_pending_codex", return_value={"status": "queued", "reason": "held"}), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = run(args)
        return code, out.getvalue().strip().splitlines()[0]

    def shown(self, ref, who):
        """The text a carrier puts into ``who``'s window for this letter, from its first claim."""
        self.forget()
        claim = pm.reserve_pending_herdr(ref, endpoint(who), receipt="hook-context-inflight")
        self.assertIsNotNone(claim, "nobody but %s:%s may take it" % who)
        text = pm.pasted_text(claim)
        self.assertTrue(pm.release_pending_herdr_claim(claim) is not False)
        return text

    def reads(self, ref, who):
        """``who`` is handed it and its hook takes the receipt, header and all."""
        self.forget()
        claim = pm.reserve_pending_herdr(ref, endpoint(who), receipt="hook-context-inflight")
        self.assertIsNotNone(pm.begin_pending_write(claim, recipient=endpoint(who)))
        self.assertEqual(self.receive(ref, pm.pasted_text(claim), who)["state"], "received")


class LetterTest(Seats):

    def test_a_letter_for_an_ended_session_with_no_successor_reaches_its_one_supervisor_once(self):
        for gone, boss in PAIRS:
            for written in ("before it ended", "after it"):
                with self.fresh(gone=gone, boss=boss, written=written):
                    gone_one, boss_one = (gone, "A"), (boss, "S")
                    self.supervise(boss_one, gone_one)
                    if written == "after it":
                        self.ends(gone_one)
                    text, ref = self.write(gone_one)
                    duty = steward._schedule_message_obligation(pm._read_pending(ref), "%s:A" % gone)
                    self.assertEqual(duty["intent"]["to"]["session_id"], "A")
                    if written != "after it":
                        self.assertEqual(self.owner(ref), gone_one, "an open session's letters are its own")
                        self.ends(gone_one)
                    self.assertEqual(self.owner(ref), boss_one)
                    shown = self.shown(ref, boss_one)
                    self.assertEqual(shown, self.line(ref, gone_one) + text)
                    self.assertEqual(self.after_the_rebuild_takes(boss_one), [ref])
                    self.assertEqual(self.receive(ref, shown, boss_one)["state"], "received")
                    self.assertEqual((self.takes(boss_one), self.owner(ref)), ([], boss_one))
                    self.assertEqual(pm._read_pending(ref)["to"]["session_id"], "A", "the letter keeps its own address")
                    duty = one.peer_obligations.ObligationStore().get("message-" + ref)
                    self.assertEqual((duty["state"], duty["delivery"]), ("complete", "acknowledged"))

    def test_the_list_a_send_to_the_supervisor_leaves_holds_the_ended_sessions_letter(self):
        for gone, boss in PAIRS:
            with self.fresh(gone=gone, boss=boss):
                self.supervise((boss, "S"), (gone, "A"))
                self.ends((gone, "A"))
                _text, ref = self.write((gone, "A"))
                self.unlist()
                _text, sent = self.write((boss, "S"), body="another letter")
                self.assertEqual(set(self.takes((boss, "S"))), {ref, sent})

    def test_the_sender_is_told_who_gets_it(self):
        for gone, boss in PAIRS:
            with self.fresh(gone=gone, boss=boss):
                self.supervise((boss, "S"), (gone, "A"))
                self.ends((gone, "A"))
                code, answer, said = self.send(gone + ":A")
                (ref,) = self.letters()
                fields = dict(part.split("=", 1) for part in answer.split() if "=" in part)
                self.assertEqual((code, fields["prompted"], fields["target"], fields["to_harness"], fields["ref"]),
                                 (0, "queued", boss + ":S", boss, ref), answer)
                self.assertIn("delivers ref=%s to %s:S once" % (ref, boss), said)
                self.assertEqual(self.send(gone + ":A")[1].split("ref=")[1].split()[0], ref, "sent again it is one letter")
                self.assertEqual((self.letters(), self.takes((boss, "S"))), ([ref], [ref]))

    def test_the_runner_hands_it_over_and_closes_nothing(self):
        import session_shell
        with self.fresh():
            self.supervise(("claude", "S"), ("claude", "A"))
            _text, ref = self.write(("claude", "A"))
            duty, store = steward._schedule_message_obligation(pm._read_pending(ref), "claude:A"), one.peer_obligations.ObligationStore()
            self.ends(("claude", "A"))
            with mock.patch.object(steward, "_current_shell_binding",
                                   side_effect=lambda _h, sid: ({"sid": sid}, "") if sid == "S" else (None, "")), \
                 mock.patch.object(session_shell, "deliver_pending", return_value={"ok": True}) as deliver:
                steward._resume_message_obligation(duty, store)
            deliver.assert_called_once_with(ref, "claude", "S")
            self.assertNotIn(store.get("message-" + ref)["state"], ("complete", "cancelled"))

    def test_a_session_that_ended_since_the_last_look_is_looked_at_again_before_its_letter_closes(self):
        for boss in (True, False):
            with self.fresh(supervised=boss):
                if boss:
                    self.supervise(("codex", "S"), ("codex", "A"))
                _text, ref = self.write(("codex", "A"))
                steward._schedule_message_obligation(pm._read_pending(ref), "codex:A")
                self.forget()
                held = one.observation._session_liveness_probe
                stale = dict(A="live", S="live")
                with mock.patch.object(one.observation, "_session_liveness_probe", return_value=lambda _h, sid: stale[sid]):
                    self.assertEqual(self.owner(ref), ("codex", "A"))
                    kept = dict(pm._MOVED_MEMO), dict(getattr(handover, "_SUPERVISION", {}))
                self.ends(("codex", "A"))
                with mock.patch.object(self, "forget"):
                    pm._MOVED_MEMO.update(kept[0])
                    getattr(handover, "_SUPERVISION", {}).update(kept[1])
                    got = self.runner_pass(ref)
                self.assertIsNotNone(held)
                self.assertEqual(got[0], "pending" if boss else "cancelled", got)

    # --- when it waits as before
    def waits_as_before(self, gone=("claude", "A"), **options):
        """It stays its own, its duty closes and its sender is told: what an ended session's letter did before 12-24."""
        _text, ref = self.write(gone, **options)
        steward._schedule_message_obligation(pm._read_pending(ref), "%s:%s" % gone)
        self.assertEqual(self.owner(ref), gone)
        self.assertEqual(self.runner_pass(ref), ("cancelled", "recipient-session-ended", True))
        self.assertEqual(self.owner(ref), gone)

    def test_with_no_supervisor_or_more_than_one_it_waits_as_before(self):
        for who in PAIRS:
            gone, a, b = (who[0], "A"), (who[1], "S1"), ("codex", "S2")
            with self.fresh(who=who, supervisors="none"):
                self.ends(gone)
                self.waits_as_before(gone)
            with self.fresh(who=who, supervisors="two"):
                self.supervise(a, gone), self.supervise(b, gone)
                self.ends(gone)
                self.waits_as_before(gone)
            with self.fresh(who=who, supervisors="two, one of them ended"):
                self.supervise(a, gone), self.supervise(b, gone)
                self.ends(gone, b)
                self.assertEqual(self.owner(self.write(gone)[1]), a)
            with self.fresh(who=who, supervisors="one that ended, no successor"):
                self.supervise(a, gone)
                self.ends(gone, a)
                self.waits_as_before(gone)

    def test_a_supervisor_that_let_go_or_whose_end_cannot_be_told_gets_nothing(self):
        gone, boss = ("claude", "A"), ("claude", "S")
        with self.fresh(what="it let the role go"):
            self.supervise(boss, gone)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pm.main(["release", "--harness", "claude", "--session-id", "S"]), 0)
            self.ends(gone)
            self.waits_as_before(gone)
        with self.fresh(what="its end cannot be told"):
            self.supervise(boss, gone)
            self.ends(gone)
            _text, ref = self.write(gone)
            with mock.patch.object(self, "liveness", side_effect=lambda _h, sid: "ended" if sid == "A" else "unknown"):
                self.assertEqual(self.owner(ref), gone)
        with self.fresh(what="and it still counts beside another"):
            self.supervise(boss, gone), self.supervise(("codex", "S2"), gone)
            self.ends(gone)
            _text, ref = self.write(gone)
            with mock.patch.object(self, "liveness", side_effect=lambda _h, sid: {"A": "ended", "S": "live"}.get(sid, "unknown")):
                self.assertEqual(self.owner(ref), gone)
        with self.fresh(what="nor while the ended session's own end cannot be told"):
            self.supervise(boss, gone)
            _text, ref = self.write(gone)
            with mock.patch.object(self, "liveness", side_effect=lambda _h, sid: "live" if sid == "S" else "unknown"):
                self.assertEqual(self.owner(ref), gone)

    def test_a_supervisor_that_handed_its_seat_on_is_the_session_it_went_to(self):
        for old, new in PAIRS:
            for how in ("the role moved too", "only the seat did"):
                with self.fresh(old=old, new=new, how=how):
                    gone, before, after = ("claude", "A"), (old, "S"), (new, "S2")
                    self.supervise(before, gone)
                    self.hand_on(before, after)
                    if how == "the role moved too":
                        self.assertTrue(pm.hand_over_steward(*before, *after))
                    self.ends(gone)
                    text, ref = self.write(gone)
                    self.assertEqual((self.owner(ref), self.shown(ref, after)), (after, self.line(ref, gone) + text))
                    self.assertEqual(self.after_the_rebuild_takes(after), [ref])

    # --- ended is what it said, not that its process is gone
    def test_a_session_that_is_only_gone_keeps_what_waits_for_it(self):
        """A reboot: the supervisor's window is opened first. What waits is there when the other window is opened too."""
        for gone, boss in PAIRS:
            with self.fresh(gone=gone, boss=boss):
                gone_one, boss_one = (gone, "A"), (boss, "S")
                self.supervise(boss_one, gone_one)
                _text, ref = self.write(gone_one)
                self.goes(gone_one)
                self.assertEqual((self.owner(ref), self.after_the_rebuild_takes(boss_one)), (gone_one, []))
                self.over.discard("A")
                self.assertEqual(self.after_the_rebuild_takes(gone_one), [ref])

    def test_an_end_of_an_earlier_boot_counts_only_when_somebody_ended_it(self):
        """A machine going down ends a session too, and its hook says ``other`` (Claude) or that the window closed."""
        for boot in ("this", "earlier"):
            for reason, by_hand in (("prompt_input_exit", True), ("logout", True), ("session.deleted", True),
                                    ("other", False), ("tui-exited", False), ("thread-unloaded", False)):
                with self.fresh(boot=boot, reason=reason):
                    self.supervise(("claude", "S"), ("claude", "A"))
                    context = dict(pm._steward_process_context(), **({"boot_id": "earlier"} if boot == "earlier" else {}))
                    with mock.patch.object(pm, "_steward_process_context", return_value=context):
                        self.ends(("claude", "A"), reason=reason)
                    self.assertEqual(self.owner(self.write(("claude", "A"))[1]),
                                     ("claude", "S" if by_hand or boot == "this" else "A"))

    def test_a_session_left_by_resume_in_its_open_window_has_not_ended(self):
        """``/resume`` shows another conversation in the same window: no window closed, and it is there on return."""
        gone, boss = ("claude", "A"), ("claude", "S")
        with self.fresh():
            self.supervise(boss, gone)
            _text, ref = self.write(gone)
            subprocess.run([sys.executable, str(HERE.parent / "hooks/fleet-interaction-state.py"), "clear"], text=True, check=True,
                           input=json.dumps({"session_id": gone[1], "hook_event_name": "SessionEnd", "reason": "resume"}))
            self.goes(gone)
            self.assertEqual((self.owner(ref), self.after_the_rebuild_takes(boss)), (gone, []))
            self.over.discard("A")
            self.assertEqual(self.after_the_rebuild_takes(gone), [ref])

    def test_an_ended_session_opened_again_has_not_ended(self):
        gone, boss = ("codex", "01000000-0000-7000-8000-00000000000a"), ("claude", "S")
        with self.fresh(what="it was used since, though no process shows it"):
            self.supervise(boss, gone)
            self.ends(gone)
            _text, ref = self.write(gone)
            self.assertEqual(self.owner(ref), boss)
            seat = one.tidy.Seat("native", one.tidy._native_session_key(*gone))
            one.tidy._append_ledger_entry(seat, {"event": "start", "source": "resume", "harness": gone[0], "sid": gone[1],
                                                 "ts": time.time() + 1})
            self.assertEqual(self.owner(ref), gone)
        for named in (True, False):     # Codex runs its start hook at the first turn; its command names it before that
            with self.fresh(what="its window is open before its first turn", named=named):
                self.supervise(boss, gone)
                self.ends(gone)
                _text, ref = self.write(gone)
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "resume", gone[1]])
                try:
                    self.windows = [{"harness": "codex", "sid": gone[1] if named else "", "pid": child.pid, "env": {}, "binding": None}]
                    self.assertEqual(self.owner(ref), gone)
                    self.windows = [{"harness": "codex", "sid": "", "pid": os.getpid(), "env": {}, "binding": None}]
                    self.assertEqual(self.owner(ref), boss, "another new window is not it")
                finally:
                    child.kill(), child.wait()

    def test_a_supervisor_that_is_only_gone_still_counts(self):
        gone, a, b = ("claude", "A"), ("claude", "S1"), ("codex", "S2")
        with self.fresh():
            self.supervise(a, gone), self.supervise(b, gone)
            self.ends(gone), self.goes(b)
            _text, ref = self.write(gone)
            self.assertEqual(self.owner(ref), gone)
            self.over.discard("S2"), self.ends(b)
            self.assertEqual(self.owner(ref), a)

    def test_every_harness_end_hook_leaves_the_end_on_the_sessions_own_ledger(self):
        for harness in ("claude", "codex", "opencode"):
            with self.fresh(harness=harness):
                sid = "plain-" + harness
                works_in(self.root, (harness, sid))
                self.assertIsNone(one.tidy.recorded_end(one.tidy.session_rows(harness, sid)))
                before = one.tidy.session_summary(one.tidy.Seat("native", one.tidy._native_session_key(harness, sid)))
                if harness == "codex":
                    pm.observe_steward_end(harness, sid, reason="tui-exited")       # its watcher's own call
                else:
                    subprocess.run([sys.executable, str(HERE.parent / "hooks/fleet-interaction-state.py"), "clear", "--harness", harness],
                                   input=json.dumps({"session_id": sid, "hook_event_name": "SessionEnd", "reason": "logout",
                                                     **({"scope": "session"} if harness == "opencode" else {})}),
                                   text=True, check=True, env={k: v for k, v in os.environ.items()}, capture_output=True)
                end = one.tidy.recorded_end(one.tidy.session_rows(harness, sid))
                self.assertEqual((end["source"], end["boot_id"]), (
                    "tui-exited" if harness == "codex" else "logout", pm._steward_process_context()["boot_id"]))
                self.assertFalse(pm.steward_marker_path(harness, sid).exists(), "a plain session gets no role by it")
                after = one.tidy.session_summary(one.tidy.Seat("native", one.tidy._native_session_key(harness, sid)))
                self.assertEqual(after, before, "an end is no activity")
        with self.fresh(what="the ledger is folded"):
            seat = one.tidy.Seat("native", one.tidy._native_session_key("claude", "long"))
            for number in range(3 * one.tidy.LEDGER_KEEP_RAW):
                one.tidy._append_ledger_entry(seat, {"event": "prompt", "harness": "claude", "sid": "long", "ts": 1000.0 + number})
            one.tidy.record_session_end("claude", "long", "logout", "boot")
            for number in range(3 * one.tidy.LEDGER_KEEP_RAW):
                one.tidy._append_ledger_entry(seat, {"event": "card", "harness": "claude", "sid": "long", "ts": 2000.0 + number})
            self.assertEqual(one.tidy.recorded_end(one.tidy.session_rows("claude", "long"))["source"], "logout")

    def test_looking_for_what_a_supervisor_may_take_reads_no_role(self):
        """Reading every role opens every window's ledger: 2.3 s in a new process on 12-24."""
        for ended in (False, True):
            with self.fresh(ended=ended):
                self.supervise(("claude", "S"), ("claude", "A"))
                if ended:
                    self.ends(("claude", "A"))
                with mock.patch.object(handover, "_open_relations", side_effect=AssertionError("every role was read")):
                    self.assertEqual([key for key, _attempts in handover.storage_recipients("S", harness="claude")],
                                     ["S", "A"] if ended else ["S"])

    def test_a_seat_that_went_on_is_nobodys_until_all_of_it_ended(self):
        with self.fresh():
            self.supervise(("claude", "S"), ("claude", "A"))
            self.hand_on(("claude", "A"), ("claude", "B"))
            text, ref = self.write(("claude", "A"))
            self.assertEqual(self.owner(ref), ("claude", "B"), "its successor comes first")
            self.assertEqual(self.shown(ref, ("claude", "B")), text, "and gets no line")
            self.ends(("claude", "B"))
            self.assertEqual(self.owner(ref), ("claude", "S"))
            self.assertEqual(self.owner(self.write(("claude", "B"), body="to the last")[1]), ("claude", "S"),
                             "the supervision names an earlier session of the same seat")

    def test_what_the_supervisor_or_the_seat_itself_wrote_never_comes_back(self):
        with self.fresh(writer="the supervisor"):
            self.supervise(("claude", "S"), ("claude", "A"))
            self.ends(("claude", "A"))
            self.waits_as_before(sender=("claude", "S"))
        with self.fresh(writer="the session before it in the same seat"):
            self.supervise(("claude", "S"), ("claude", "A"))
            self.hand_on(("claude", "S"), ("claude", "S2"))
            self.assertTrue(pm.hand_over_steward("claude", "S", "claude", "S2"))
            self.ends(("claude", "A"))
            self.waits_as_before(sender=("claude", "S"))
        with self.fresh(writer="a later session of the ended seat"):
            self.supervise(("claude", "S"), ("claude", "A"))
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.ends(("claude", "B"))
            _text, ref = self.write(("claude", "A"), sender=("claude", "B"), body="card accepted")
            self.assertEqual(self.owner(ref), ("claude", "A"))

    def test_a_session_that_only_watches_counts_whoever_else_the_ended_one_launched(self):
        a, boss, worker, other = ("claude", "A"), ("claude", "S"), ("codex", "worker"), ("opencode", "S2")
        for launched in (False, True):
            with self.fresh(it_launched_a_worker=launched):
                if launched:
                    self.supervise(a, worker), self.supervise(worker, a, "watch")
                self.supervise(boss, a, "watch")
                self.ends(a)
                self.assertEqual(self.owner(self.write(a)[1]), boss)
            with self.fresh(it_launched_a_worker=launched, supervisors="a launcher and a watcher"):
                if launched:
                    self.supervise(a, worker), self.supervise(worker, a, "watch")
                self.supervise(boss, a, "watch"), self.supervise(other, a)
                self.ends(a)
                self.waits_as_before()

    def test_a_worker_that_waits_for_the_session_that_launched_it_is_no_supervisor_of_it(self):
        with self.fresh():
            self.supervise(("claude", "A"), ("codex", "worker"))
            self.supervise(("codex", "worker"), ("claude", "A"), "watch")
            self.ends(("claude", "A"))
            self.waits_as_before()
            self.supervise(("claude", "S"), ("claude", "A"))    # the one that launched it is
            self.assertEqual(self.owner(self.write(("claude", "A"), body="another")[1]), ("claude", "S"))

    def test_a_session_of_another_repository_is_no_supervisor(self):
        """Fleet's own rule (``collectors.steward._role_winners``): between known repositories it is communication, and
        where a repository is not known there is no supervision. A folder in no repository takes its launcher's."""
        for theirs, mine, expected in (("one", "one", "S"), ("other", "one", "A"), (None, "one", "A"), ("one", None, "A"),
                                       ("one", "no-repository", "S"), ("no-repository", "one", "A"), ("one", "gone", "A")):
            with self.fresh(supervisor=theirs, ended=mine):
                for sid, folder in (("S", theirs), ("A", mine)):
                    if folder:
                        works_in(self.root, ("claude", sid), folder=folder)
                if mine == "gone":
                    (self.root / "gone" / ".git" / "HEAD").unlink(), (self.root / "gone" / ".git").rmdir()
                    (self.root / "gone").rmdir()
                grant(pm, ("claude", "S"), ("claude", "A"))
                self.ends(("claude", "A"))
                self.assertEqual(self.owner(self.write(("claude", "A"))[1]), ("claude", expected))

    def test_only_a_letter_goes_to_a_supervisor(self):
        with self.fresh():
            self.supervise(("claude", "S"), ("claude", "A"))
            self.ends(("claude", "A"))
            for options in ({"with_trailer": False}, {"age": 31 * DAY}, {"refs": ["delay-notice:" + "0" * 32]}):
                _text, ref = self.write(("claude", "A"), body=repr(options), **options)
                self.assertEqual(self.owner(ref), ("claude", "A"), options)

    def test_a_letter_some_window_was_handed_or_that_closed_stays_where_it_was(self):
        with self.fresh(what="handed to the window that ended"):
            self.supervise(("claude", "S"), ("claude", "A"))
            _text, ref = self.write(("claude", "A"))
            steward._schedule_message_obligation(pm._read_pending(ref), "claude:A")
            pm._save_pending(dict(pm._read_pending(ref), state="queued", receipt="claude-pty-prompt-submitted"))
            self.ends(("claude", "A"))
            self.assertEqual((self.owner(ref), self.after_the_rebuild_takes(("claude", "S"))), (("claude", "A"), []))
            self.assertEqual(self.runner_pass(ref), ("cancelled", "recipient-session-ended", True))
        with self.fresh(what="closed, and its sender told, before anybody supervised it"):
            _text, ref = self.write(("claude", "A"))
            steward._schedule_message_obligation(pm._read_pending(ref), "claude:A")
            self.ends(("claude", "A"))
            self.assertEqual(self.runner_pass(ref), ("cancelled", "recipient-session-ended", True))
            self.supervise(("claude", "S"), ("claude", "A"))
            self.assertEqual((self.owner(ref), self.after_the_rebuild_takes(("claude", "S"))), (("claude", "A"), []))

    def test_a_session_opened_again_takes_only_what_nobody_was_handed(self):
        for boss in ("claude", "codex", "opencode"):
            with self.fresh(boss=boss):
                self.supervise((boss, "S"), ("claude", "A"))
                self.ends(("claude", "A"))
                (_one, handed), (text, waiting) = self.write(("claude", "A")), self.write(("claude", "A"), body="another")
                self.assertTrue(self.shown(waiting, (boss, "S")).startswith("[감독에게"))
                claim = pm.reserve_pending_herdr(handed, endpoint((boss, "S")), receipt="hook-context-inflight")
                self.assertIsNotNone(pm.begin_pending_write(claim, recipient=endpoint((boss, "S"))))
                self.over.discard("A")
                self.assertEqual((self.owner(handed), self.owner(waiting)), ((boss, "S"), ("claude", "A")))
                self.assertEqual(self.shown(waiting, ("claude", "A")), text, "its own letter carries no line")

    def test_a_late_letter_says_both(self):
        with self.fresh():
            self.supervise(("claude", "S"), ("claude", "A"))
            text, ref = self.write(("claude", "A"), age=3600)
            self.assertRegex(self.shown(ref, ("claude", "A")), r"\A\[지연 전달 [^\n]*\n[^\[]")
            self.ends(("claude", "A"))
            shown = self.shown(ref, ("claude", "S"))
            self.assertRegex(shown, r"\A\[지연 전달 [^\n]*\n\[감독에게 전달 ")
            self.assertTrue(shown.endswith(self.line(ref, ("claude", "A")) + text))
            self.reads(ref, ("claude", "S"))
            import prompt_recall_query
            self.assertNotIn("전달", prompt_recall_query.text(shown) if hasattr(prompt_recall_query, "text") else "")

    def test_a_question_and_a_sessions_own_notice_stay(self):
        with self.fresh():
            self.supervise(("claude", "S"), ("claude", "A"))
            self.ends(("claude", "A"))
            self.assertEqual(waits.message_holder({"harness": "claude", "session_id": "A"}), ("claude", "A"))
            self.assertEqual(handover._notice_recipient_binding(
                {"kind": "provenance", "harness": "claude", "session_id": "A"}, self.jobs, "claude"), ("claude", "A"))

    def test_only_the_end_of_a_run_the_session_started_goes_to_its_supervisor(self):
        with self.fresh():
            boss, gone = ("claude", "S"), ("claude", "A")
            self.supervise(boss, gone)
            self.ends(gone)
            for name, key, action in RUN_ENDS + NOT_RUN_ENDS:
                with self.subTest(name):
                    record = REAL_NOTIFY(*gone, key=key, subject=name, text="words", required_action=action, jobs=self.jobs)
                    self.forget()
                    self.assertEqual(handover.record_recipient_binding(record, "A", harness="claude", jobs=self.jobs),
                                     boss if (name, key, action) in RUN_ENDS else gone)

    def test_a_runs_end_follows_a_seat_that_went_on_and_names_the_session_that_had_it_last(self):
        with self.fresh():
            boss, old, new = ("claude", "S"), ("claude", "A"), ("claude", "B")
            self.supervise(boss, old)
            self.hand_on(old, new)
            record = REAL_NOTIFY(*old, key=RUN_ENDS[0][1], subject="experiment final", text="words", jobs=self.jobs)
            told = lambda: handover.record_recipient_binding(record, "A", harness="claude", jobs=self.jobs)  # noqa: E731
            self.forget()
            self.assertEqual((told(), handover.supervised_end(record, new)), (new, {}))
            self.ends(new)
            self.assertEqual(told(), boss)
            self.assertEqual(handover.supervised_end(record, boss), {handover.SUPERVISED_KEY: "claude:B"})


class RequestTest(Seats):

    def sent(self, answer):
        fields = dict(part.split("=", 1) for part in answer.split() if "=" in part)
        return fields, peer_request.load(fields["request"])["revisions"][0]["transfer_ref"]

    def test_a_request_reaches_the_supervisor_which_answers_it(self):
        for gone, boss in PAIRS:
            for asked in ("before it ended", "after it"):
                with self.fresh(gone=gone, boss=boss, asked=asked):
                    gone_one, boss_one, asker = (gone, "A"), (boss, "S"), ("codex", "asker")
                    self.supervise(boss_one, gone_one)
                    if asked == "after it":
                        self.ends(gone_one)
                    code, answer = self.ask(asker, gone_one)
                    fields, ref = self.sent(answer)
                    self.ends(gone_one)
                    self.assertEqual(code, 0, answer)
                    if asked == "after it":
                        self.assertEqual((fields["to"], fields["harness"]), ("[?]" if fields["to"] == "[?]" else "S", boss), answer)
                    shown = self.shown(ref, boss_one)
                    self.assertTrue(shown.startswith(self.line(ref, gone_one)), shown)
                    self.assertEqual((self.owner(ref), self.after_the_rebuild_takes(boss_one)), (boss_one, [ref]))
                    self.assertEqual(self.receive(ref, shown, boss_one)["state"], "received")
                    self.assertEqual((self.takes(boss_one), self.owner(ref)), ([], boss_one))
                    self.over.discard("A")                      # opened again: the request was handed on, once
                    self.assertEqual((self.owner(ref), self.takes(gone_one)), (boss_one, []))
                    self.forget()
                    listed = lambda who: [r["id"] for r in peer_request.session_requests(*who)["in"]]  # noqa: E731
                    self.assertEqual((listed(boss_one), listed(gone_one)), ([fields["request"]], []))
                    code, said = self.answer(boss_one, fields["request"])
                    self.assertEqual((code, said.split()[0]), (0, "report=" + fields["request"]), said)
                    self.assertEqual(peer_request.load(fields["request"])["state"], "final")

    def test_an_answer_for_an_ended_requester_reaches_its_supervisor(self):
        for gone, boss in PAIRS:
            with self.fresh(gone=gone, boss=boss):
                worker, asker = ("claude", "worker"), (gone, "A")
                self.supervise((boss, "S"), asker)
                fields, ref = self.sent(self.ask(asker, worker)[1])
                self.reads(ref, worker)
                self.ends(asker)
                self.assertEqual(self.answer(worker, fields["request"])[0], 0)
                report = peer_request.load(fields["request"])["reports"][0]["transfer_ref"]
                shown = self.shown(report, (boss, "S"))
                self.assertTrue(shown.startswith(self.line(report, asker)), shown)
                self.assertEqual((self.owner(report), self.after_the_rebuild_takes((boss, "S"))), ((boss, "S"), [report]))
                self.assertEqual(self.receive(report, shown, (boss, "S"))["state"], "received")
                self.assertEqual([r["id"] for r in peer_request.session_requests(boss, "S")["out"]], [fields["request"]])

    def test_the_supervisors_own_request_and_a_handed_one_stay(self):
        with self.fresh(what="its own"):
            self.supervise(("claude", "S"), ("claude", "A"))
            fields, ref = self.sent(self.ask(("claude", "S"), ("claude", "A"))[1])
            self.ends(("claude", "A"))
            self.assertEqual((self.owner(ref), self.after_the_rebuild_takes(("claude", "S"))), (("claude", "A"), []))
        with self.fresh(what="one its window was handed"):
            self.supervise(("claude", "S"), ("claude", "A"))
            fields, ref = self.sent(self.ask(("codex", "asker"), ("claude", "A"))[1])
            pm._save_pending(dict(pm._read_pending(ref), state="queued", receipt="claude-pty-prompt-submitted"))
            self.ends(("claude", "A"))
            self.assertEqual((self.owner(ref), self.after_the_rebuild_takes(("claude", "S"))), (("claude", "A"), []))

    def test_a_request_taken_from_codexs_own_history_is_the_supervisors_too(self):
        """A Codex supervisor whose receipt is its thread's history, not its prompt hook: the queue path."""
        import codex_queue_delivery as queue
        import codex_queue_dispatch
        for seen in ("handed over by this look", "found there"):
            with self.fresh(seen=seen):
                gone, boss, asker = ("claude", "A"), ("codex", "S"), ("claude", "asker")
                self.supervise(boss, gone), self.ends(gone)
                fields, ref = self.sent(self.ask(asker, gone)[1])
                self.forget()

                def sent(*_args, before_add, **_options):
                    if seen != "found there":
                        before_add()
                    return {"status": "consumed"}
                with mock.patch.object(queue, "send_at_least_once", side_effect=sent), \
                        mock.patch.object(codex_queue_dispatch, "resolve_queue_socket", return_value=self.root / "sock"):
                    self.assertEqual(pm.deliver_pending_codex(ref)["status"], "received")
                self.forget()
                self.assertEqual(pm._read_pending(ref)["handed_to"], endpoint(boss))
                self.assertEqual(peer_request.load(fields["request"])["recipient"]["session_id"], "S")
                self.assertEqual(self.answer(boss, fields["request"])[0], 0)
                self.assertEqual(peer_request.load(fields["request"])["state"], "final")

    def test_a_request_for_a_session_that_is_only_gone_is_its_own_to_answer(self):
        with self.fresh():
            gone, boss = ("claude", "A"), ("claude", "S")
            self.supervise(boss, gone)
            fields, ref = self.sent(self.ask(("codex", "asker"), gone)[1])
            self.goes(gone)
            self.assertEqual((self.owner(ref), self.after_the_rebuild_takes(boss)), (gone, []))
            self.over.discard("A")
            self.reads(ref, gone)
            self.assertEqual(peer_request.load(fields["request"])["recipient"]["session_id"], "A")
            self.assertEqual(self.answer(gone, fields["request"])[0], 0)

    def test_with_two_supervisors_or_none_it_waits_as_before(self):
        for bosses in ((), (("claude", "S1"), ("codex", "S2"))):
            with self.fresh(bosses=len(bosses)):
                for boss in bosses:
                    self.supervise(boss, ("claude", "A"))
                self.ends(("claude", "A"))
                fields, ref = self.sent(self.ask(("codex", "asker"), ("claude", "A"))[1])
                self.assertEqual((fields["harness"], self.owner(ref)), ("claude", ("claude", "A")))


class RebootTest(Seats):
    """The reviewer's scene (12-24): real processes, Claude's own registry of them, and the real reading of who is there."""
    A, S = ("claude", "11111111-1111-4111-8111-111111111111"), ("claude", "22222222-2222-4222-8222-222222222222")

    def liveness(self, harness, sid):
        return REAL_PROBE()(harness, sid)

    def opens(self, who):
        child = subprocess.Popen(["sleep", "300"])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        self.children[who[1]] = child
        start = Path("/proc/%d/stat" % child.pid).read_text().rsplit(")", 1)[1].split()[19]
        for earlier in (Path(os.environ["CLAUDE_CONFIG_DIR"]) / "sessions").glob("*.json"):
            if json.loads(earlier.read_text())["sessionId"] == who[1]:      # Claude keeps one record of a session
                earlier.unlink()
        for folder, name, body in (("sessions", "%d.json" % child.pid, {"sessionId": who[1], "pid": child.pid, "procStart": start,
                                                                        "cwd": "/x", "status": "idle"}),
                                   ("projects/-x", who[1] + ".jsonl", {"type": "user", "sessionId": who[1], "cwd": "/x"})):
            path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(body) + "\n")
        self.forget()

    def reboots(self):
        for child in self.children.values():
            child.kill(), child.wait()
        self.children.clear()
        self.forget()

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
    def test_after_a_reboot_what_waits_is_the_reopened_sessions_own(self):
        for said in (False, True):
            with self.fresh(it_had_said_it_ended=said):
                self.children = {}
                self.opens(self.A), self.opens(self.S)
                self.supervise(self.S, self.A)
                _text, letter = self.write(self.A)
                request, asked = RequestTest.sent(self, self.ask(("codex", "asker"), self.A)[1])
                ran = REAL_NOTIFY(*self.A, key=RUN_ENDS[0][1], subject="experiment final", text="words", jobs=self.jobs)
                told = lambda: handover.record_recipient_binding(ran, self.A[1], harness="claude", jobs=self.jobs)  # noqa: E731
                if said:
                    says_it_ends(pm, self.A)
                self.reboots(), self.opens(self.S)
                self.assertEqual([self.liveness(*one_) for one_ in (self.A, self.S)], ["ended", "live"])
                owner = self.S if said else self.A
                self.assertEqual((self.owner(letter), self.owner(asked)), (owner, owner))
                self.assertEqual(told(), owner)
                self.assertEqual(sorted(self.after_the_rebuild_takes(self.S)), sorted([letter, asked]) if said else [])
                if said:
                    continue
                self.opens(self.A)
                self.assertEqual(sorted(self.after_the_rebuild_takes(self.A)), sorted([letter, asked]))
                self.assertEqual(peer_request.load(request["request"])["recipient"]["session_id"], self.A[1])


jobs = _suite("route_handover")
A, S, S2 = jobs.A, jobs.B, jobs.C


class Parented(jobs.Native, jobs.Cases):
    """A registered parent ``A`` on each harness, a supervisor of it on each, and their native records."""

    def setUp(self):
        super().setUp()
        self.native_setup()
        self.over = set()
        # The fixture's passes stand in for ``presence`` with "present" for everybody; here it is read, from open windows.
        for patch in (mock.patch.object(one.observation, "_session_liveness_probe", side_effect=lambda **_seen: self.probe),
                      mock.patch.object(jobs, "peer_address", SimpleNamespace(presence=None)),
                      mock.patch("peer_address.native_sessions", side_effect=lambda: [
                          {"harness": harness, "sid": sid, "pid": os.getpid(), "env": {}, "binding": None}
                          for sid, harness in self.sessions.items() if sid not in self.over]),
                      mock.patch.object(jobs.peer_steward, "_codex_turn_in_progress", return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)

    def probe(self, _harness, sid):
        return "ended" if sid in self.over else "live"

    def forget(self):
        getattr(jobs.handover, "_SUPERVISION", {}).clear()

    def supervise(self, sid, target=A):
        works_in(self.root, (self.sessions[sid], sid), (self.sessions[target], target))
        grant(jobs.peer_message, (self.sessions[sid], sid), (self.sessions[target], target))
        self.forget()

    def ended(self, *sids):
        says_it_ends(jobs.peer_message, *((self.sessions[sid], sid) for sid in sids))
        self.gone(*sids)

    def gone(self, *sids):
        self.over |= set(sids)
        self.forget()

    def opened(self, sid):
        """Its window is opened again and its start hook says so."""
        harness = self.sessions[sid]
        one.tidy._append_ledger_entry(one.tidy.Seat("native", one.tidy._native_session_key(harness, sid)), {
            "event": "start", "source": "resume", "harness": harness, "sid": sid, "ts": time.time()})
        self.over.discard(sid)
        self.forget()


class Completion(Parented):
    """A finished job whose parent ``A`` ended: the runner's pass, then the supervisor's own next prompt or idle look."""

    def job(self, name):
        meta = self.finished(name)
        jobs.peer_obligations.retain_registered_completion(self.jobs, meta["attempt_id"], A)
        return meta

    def test_a_completion_of_a_session_that_is_only_gone_is_there_when_it_is_opened_again(self):
        for boss in (S, jobs.X, jobs.Y):
            with self.subTest(boss=self.sessions[boss]):
                meta = self.job("reboot-" + self.sessions[boss])
                self.over.clear()
                self.supervise(boss)
                self.gone(A, *({S, jobs.X, jobs.Y} - {boss}))
                if self.sessions[boss] != "codex":
                    self.assertEqual(self.next(boss), "")
                self.assertEqual(self.kept(meta), "pending")
                self.over.discard(A), self.forget()
                self.assertEqual(self._runner_wakes(meta) or [(self.harness, A)], [(self.harness, A)])

    def test_a_completion_its_supervisor_was_handed_is_not_given_to_the_parent_opened_again(self):
        """The runner handed it to the supervisor's window, which has not read it yet; the parent's window is opened."""
        for boss in (S, jobs.X, jobs.Y):
            if self.sessions[boss] != "codex":
                continue            # the one window that keeps what it was handed in a queue of its own
            with self.subTest(boss=self.sessions[boss]):
                meta = self.job("twice")
                self.supervise(boss)
                self.ended(A)
                self.runner_sends(meta)
                self.assertEqual(len(self.queue.get(boss, [])), 1)
                self.over.discard(A), self.forget(), self.lease_ends()
                if self.harness != "codex":
                    self.assertEqual(self.next(A), "")
                self.runner_sends(meta)
                self.assertEqual(len(self.queue.get(boss, [])), 1)
                self.assertEqual(self.queue.get(A, []), [])
                self.assertEqual(self._bound(meta), (self.sessions[boss], boss))
                self.ended(boss)                    # it said it ended, unread: the parent's again
                self.assertEqual(self._bound(meta), (self.harness, A))
                self.opened(boss)
                self.codex_reads(boss)
                (row,) = [row for row in self.sealed() if row["dispatch_notice"]["attempt_id"] == meta["attempt_id"]]
                self.assertEqual(jobs.peer_message.receive_peer_message(row["text"], {"harness": "codex", "session_id": boss}), 0)
                self.assertEqual(self.kept(meta), "acked")

    def test_a_completion_its_supervisor_was_shown_is_not_shown_to_the_parent_opened_again(self):
        """Its own hook showed it. An OpenCode window acknowledges only at its next look: until then it is found there."""
        for boss in (S, jobs.X, jobs.Y):
            if self.sessions[boss] == "codex" or self.harness == "codex":
                continue            # a Codex window is handed it in its queue (the test above)
            with self.subTest(boss=self.sessions[boss]):
                meta = self.job("shown-" + self.sessions[boss])
                self.opened(A), self.opened(boss)
                self.supervise(boss)
                self.ended(A, *({S, jobs.X, jobs.Y} - {boss}))
                if self.sessions[boss] == "opencode":
                    self.shown(boss, self.plugin(boss))
                    self.assertNotEqual(self.kept(meta), "acked")
                else:
                    self.assertIn(meta["delivery_id"], self.next(boss))
                self.opened(A), self.lease_ends()
                self.assertEqual((self.next(A), self.kept(meta)), ("", "acked"))

    def _bound(self, meta):
        self.forget()
        return jobs.handover.record_recipient_binding(jobs.pending.read(self.jobs.parent, A, meta["delivery_id"]), A,
                                                      harness=self.harness, jobs=self.jobs, asker=(self.harness, A))

    def test_the_runner_tells_the_one_supervisor_once_and_says_whose_it_was(self):
        for boss in (S, jobs.X, jobs.Y):
            with self.subTest(boss=self.sessions[boss]):
                meta = self.job("told-" + self.sessions[boss])
                self.over.clear()
                self.supervise(boss)
                self.ended(A, *({S, jobs.X, jobs.Y} - {boss}))
                self.runner_sends(meta)
                rows = [row for row in self.sealed() if row["dispatch_notice"]["attempt_id"] == meta["attempt_id"]]
                self.assertEqual([(row["to"]["harness"], row["to"]["session_id"]) for row in rows], [(self.sessions[boss], boss)])
                body = jobs.peer_message.read_peer_payload(rows[0]["ref"])["body"] if rows[0].get("body_ref") else rows[0]["text"]
                self.assertIn("%s:%s" % (self.harness, A), body)
                self.runner_sends(meta)
                self.assertEqual(len([row for row in self.sealed() if row["dispatch_notice"]["attempt_id"] == meta["attempt_id"]]), 1)
                self.assertEqual(self.holder(meta), A, "being told gives no authority over the job")

    def sealed(self):
        rows = [json.loads(path.read_text()) for path in jobs.peer_message._pending_dir().glob("*.json")]
        return [row for row in rows if row.get("dispatch_notice")]

    def test_the_supervisors_own_hook_takes_it_too_and_it_is_settled(self):
        for boss in (S, jobs.X, jobs.Y):
            if self.sessions[boss] == "codex":
                continue        # a Codex window takes it from its queue, which the runner fills
            with self.subTest(boss=self.sessions[boss]):
                meta = self.job("hook-" + self.sessions[boss])
                self.over.clear()
                self.supervise(boss)
                self.ended(A, *({S, jobs.X, jobs.Y} - {boss}))
                given = self.next(boss)
                self.assertIn(meta["delivery_id"], given)
                self.assertIn("%s:%s" % (self.harness, A), given)
                self.next(boss)
                self.assertEqual(self.kept(meta), "acked")
                self.assertEqual((self._runner_wakes(meta), self.next(boss)), ([], ""))

    def test_it_waits_as_before_while_the_parent_is_open_or_nobody_or_two_supervise_it(self):
        meta = self.job("waits")
        self.supervise(S)
        self.assertEqual(self._runner_wakes(meta), [(self.harness, A)], "an open parent is told itself")
        jobs.pending.release_claim(self.jobs.parent, A, meta["delivery_id"], claim_owner=jobs.pending.read(
            self.jobs.parent, A, meta["delivery_id"])["claim_owner"]) if self.kept(meta) == "claimed" else None
        self.supervise(S2)
        self.ended(A)
        binding = lambda: jobs.handover.record_recipient_binding(  # noqa: E731
            jobs.pending.read(self.jobs.parent, A, meta["delivery_id"]), A, harness=self.harness, jobs=self.jobs)
        self.assertEqual(binding(), (self.harness, A), "two supervise it")
        self.ended(S2)
        self.assertEqual(binding(), (self.sessions[S], S))
        self.ended(S)
        self.assertEqual(binding(), (self.harness, A), "none is open")

    def test_a_dead_parents_completion_does_not_expire_before_its_supervisor_is_told(self):
        import dispatch_completion_join as join
        for supervised, said in ((True, True), (True, False), (False, True)):
            with self.subTest(supervised=supervised, said=said):
                self.opened(A)
                meta = self.finished("expiry-%s-%s" % (supervised, said), parent_runtime_pid="999999", parent_runtime_pid_start="1")
                if supervised:
                    self.supervise(S)
                else:
                    self.ended(S)
                (self.ended if said else self.gone)(A)
                record = jobs.pending.read(self.jobs.parent, A, meta["delivery_id"])
                row = join.current_attempt_row(self.jobs, meta["attempt_id"])
                with mock.patch.object(join, "process_identity_disposition", return_value="dead"), \
                        mock.patch("peer_address.presence", return_value="absent"):
                    self.assertEqual(join.expire_pending_for_dead_recipient(
                        self.jobs, row.metadata, record, attempt_id=meta["attempt_id"]),
                        "protected" if supervised and said else "expired")

    def test_a_completion_older_than_a_letters_thirty_days_stays_where_it_lies(self):
        """Some lie for months under sessions that ended: installing this sends nobody those."""
        for made, expected in ((31 * DAY, A), (None, A), (DAY, S)):
            with self.subTest(made=made):
                meta = self.job("old-%s" % made)
                self.supervise(S)
                self.ended(A)
                stamp = None if made is None else time.time() - made
                with mock.patch.object(jobs.pending, "made_at", return_value=stamp):
                    record = jobs.pending.read(self.jobs.parent, A, meta["delivery_id"])
                    self.assertEqual((jobs.handover.completion_recipient(meta, self.jobs)[0],
                                      jobs.handover.record_recipient_binding(record, A, harness=self.harness, jobs=self.jobs)[1]),
                                     (expected, expected))

    def test_a_fail_held_for_a_parent_that_ended_reaches_its_supervisor_once(self):
        """Only the parent may continue an unchanged FAIL: once it ended, its supervisor is told of the FAIL."""
        import dispatch_completion_join as join
        import dispatch_contract
        import dispatch_replacement as replacement
        from harness_capabilities import parent_completion
        from split_module_fixture import patch_split
        self.enterContext(patch_split(dispatch_contract, "attempt_process_quiescence", return_value=SimpleNamespace(
            state="quiescent", reason="process-absent")))
        self.enterContext(mock.patch.object(replacement, "_logical_key", return_value={
            "root_route_id": "rt-root", "node": "__owner__"}))
        self.enterContext(mock.patch.object(replacement, "_reuse_snapshot", return_value={
            "completed": [], "cycle_id": "c", "producer_id": "p", "gate_releases": []}))
        for when in ("before", "after"):
            with self.subTest(parent_ended=when):
                self.opened(A)
                attempt, work = "att-held-" + when, self.root / ("work-" + when)
                document, path = self.route("held-" + when, closed=False)
                report = work / "cycle-output/report.md"
                report.parent.mkdir(parents=True), report.write_text("unfinished\n")
                git = ["git", "-C", str(work), "-c", "user.name=F", "-c", "user.email=f@example.test"]
                for step in (["init", "-q", "-b", "task"], ["commit", "-q", "--allow-empty", "-m", "base"]):
                    subprocess.run([*git, *step], check=True)
                log = self.root / (attempt + ".jsonl")
                log.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                           "result": f"artifact: {report}\nverdict: FAIL\nblocker: unfinished"}) + "\n")
                meta = {
                    "attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
                    "execution_surface": "registered-headless", "registered_worker": "1",
                    "fallback_hop": "same-harness-headless", "attempt_id": attempt, "worker_type": "owner",
                    "capability": "autopilot-code", "route_id": document["route_id"], "route_node": "one-shot",
                    "route_hash": document["route_hash"], "route_file": str(path), "harness": "codex",
                    "parent_sid": A, "parent_harness": self.harness, "launch_claimed": "1", "launch_started": "1",
                    "parent_completion_delivery": parent_completion(self.harness)["carrier"], "log_file": str(log),
                    "artifact_root": str(report.parent),
                    "launch_clean_head": subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()}
                meta.update(dispatch_contract.parse_registry_metadata(replacement.seal_launch_input(SimpleNamespace(
                    attempt_id=attempt, jobs_path=self.jobs, worktree=str(work), route_id=document["route_id"],
                    route_node="one-shot", launch_lifecycle="detached", dispatch_depth=1, registered_worker=True,
                    execution_surface="registered-headless",
                    replacement_input_argv=["--start", "--attempt-id", attempt, "--prompt-text", "raw"]), "codex", "raw")))
                with self.jobs.open("a") as rows:
                    rows.write(f"now\topen\t{self.root}\t{work}\ttask\t" + ",".join(f"{k}={v}" for k, v in meta.items()) + "\n")
                jobs.peer_obligations.retain_registered_completion(self.jobs, attempt, A)
                self.supervise(S)
                with mock.patch.object(replacement, "_route", return_value=(path, document)):
                    if when == "before":
                        self.ended(A)
                    self.assertTrue(dispatch_contract.close_attempt_row(
                        self.jobs, attempt, "dead-worker-fail", evidence={"failure_class": "fail"}))
                    with mock.patch.object(join, "_wake_obligation_runner"):
                        join.materialize_after_terminal_close(self.jobs, attempt)
                    if when == "after":
                        self.assertEqual(replacement.recovery_delivery_state(self.jobs, attempt), "accepted")
                        self.ended(A)
                    row = dict(join.current_attempt_row(self.jobs, attempt).metadata)
                    for _ in range(3):
                        self.runner_sends(row)
                    self.assertEqual(replacement.recovery_delivery_state(self.jobs, attempt), "settled")
                    self.assertIsNone(replacement.parent_resume_obligation(self.jobs, attempt))
                self.assertEqual([(told["to"]["harness"], told["to"]["session_id"]) for told in self.sealed()
                                  if told["dispatch_notice"]["attempt_id"] == attempt], [(self.sessions[S], S)])

    def follows(self, meta):
        """What one runner pass gives to be brought to ``A``, whose window went on to another server: ``(state, text)``."""
        import peer_servers
        store = jobs.peer_obligations.ObligationStore(self.jobs.parent)
        with mock.patch("session_move.left", side_effect=lambda _harness, sid: sid == A), \
                mock.patch.object(peer_servers, "own_name", return_value="node-b"), \
                mock.patch("notice_text.language", return_value="en"), \
                mock.patch.object(peer_servers, "follow_window") as follow:
            self.runner_sends(meta)
            self.assertEqual((self.sealed(), follow.call_count), ([], 0), "nobody here is told in its place")
            for _round in range(2):              # the second look finds the first call still on its way
                jobs.peer_steward._notice_round(store, {"runner_incarnation": "1:1:1"})
        (_message, window, text, _root, storage, identity), = [call.args for call in follow.call_args_list]
        self.assertEqual((window, storage), ((self.harness, A), A))
        self.assertEqual(jobs.pending.read(self.jobs.parent, A, identity["delivery_id"])["state"], "claimed")
        return text

    def test_a_parent_whose_window_went_on_to_another_server_is_told_there_and_not_its_supervisor(self):
        meta = self.job("moved")
        self.supervise(S)
        self.ended(A)
        text = self.follows(meta)
        self.assertIn("attempt_id=%s status=done" % meta["attempt_id"], text)
        self.assertEqual(self.kept(meta), "claimed")

    def test_so_is_what_a_job_that_still_runs_asks(self):
        meta = self.team("asks", transport="headless", execution_surface="registered-headless", launch_claimed="1",
                         launch_started="1", unit="_kernel/owner", managed_sealed_batch_id="batch-asks")
        jobs.peer_obligations.retain_registered_completion(self.jobs, meta["attempt_id"], A)
        with mock.patch.object(self, "supervise", lambda *argv: jobs.Native.supervise(self, *argv)):
            self.asks_person(meta)
        self.supervise(S)
        self.ended(A)
        text = self.follows(meta)
        self.assertIn("gate=", text)
        self.assertIn("It waits for the person's answer on node-b: in the panel or Fleet there", text)
        self.assertNotIn("workflow-supervisor.py", text)

    def test_a_running_jobs_questions_and_alerts_stay_with_its_parent(self):
        meta = self.running("runs", **self.intent("att-runs", True))
        self.supervise(S)
        self.ended(A)
        self.assertEqual(jobs.handover.completion_recipient(meta, self.jobs, status="running"), (A, self.harness))


for _name in dir(jobs.Cases):       # its fixtures, not its tests
    if _name.startswith("test_"):
        setattr(Parented, _name, None)


class ClaudeParentTest(Completion, unittest.TestCase):
    harness = "claude"


class CodexParentTest(Completion, unittest.TestCase):
    harness = "codex"

    def test_the_courier_that_stops_with_its_parent_leaves_a_supervised_completion_to_the_runner(self):
        for supervised in (False, True):
            with self.subTest(supervised=supervised):
                meta = self.finished("courier-%s" % supervised)
                if supervised:
                    self.supervise(S)
                self.ended(A)
                args = jobs.argparse.Namespace(jobs=self.jobs, parent_session_id=A, thread_id=A)
                with mock.patch("dispatch_supervision.materialize"), \
                        mock.patch.object(jobs.codex_completion, "_observer_ownership_lost", return_value=False), \
                        mock.patch("dispatch_batch_obligations.courier_open", return_value=True):
                    jobs.codex_completion._record_parent_session_ended(args, {meta["attempt_id"]}, None)
                    self.assertEqual(self._runner_wakes(meta), [(self.harness, S)] if supervised else [])


    def test_a_courier_whose_window_only_moved_leaves_no_word_that_it_ended(self):
        # 12-30: the word stayed in the box of a window that had gone to another server, and once back it was
        # refused a retire for a result it had read there.
        meta = self.team("courier", transport="headless", execution_surface="registered-headless", launch_claimed="1",
                         launch_started="1", unit="_kernel/owner", managed_sealed_batch_id="batch-courier")
        args = SimpleNamespace(jobs=self.jobs, parent_session_id=A)
        def words():
            folder = jobs.pending.record_directory(self.jobs.parent, A)
            return [one for one in (jobs.pending.read(self.jobs.parent, A, path.stem) for path in folder.glob("delivery-*.json"))
                    if one["receipt"].get("reason") == "parent-session-ended"] if folder.is_dir() else []
        for moved, left in ((True, 0), (False, 1)):
            with self.subTest(moved=moved), mock.patch("session_move.left", return_value=moved):
                jobs.codex_completion._record_parent_session_ended(args, {meta["attempt_id"]}, None)
                self.assertEqual(len(words()), left)

    def test_the_word_of_a_courier_that_stops_does_not_follow_a_window_that_only_moved(self):
        import dispatch_supervision
        import peer_servers
        meta = self.team("courier", transport="headless", execution_surface="registered-headless", launch_claimed="1",
                         launch_started="1", unit="_kernel/owner", managed_sealed_batch_id="batch-courier")
        jobs.peer_obligations.retain_registered_completion(self.jobs, meta["attempt_id"], A)
        self.ended(A)
        for reason, follows in (("parent-session-ended", 0), ("process-unverifiable", 1)):
            with self.subTest(reason=reason), mock.patch("session_move.left", side_effect=lambda _harness, sid: sid == A), \
                    mock.patch("dispatch_notice_state.notice_is_current", return_value=True), \
                    mock.patch("dispatch_batch_obligations.courier_open", return_value=True), \
                    mock.patch.object(peer_servers, "follow_window") as follow:
                dispatch_supervision.materialize(self.jobs, {meta["attempt_id"]}, reason=reason)
                self.runner_sends(meta)
                jobs.peer_steward._notice_round(jobs.peer_obligations.ObligationStore(self.jobs.parent), {"runner_incarnation": "1:1:1"})
                self.assertEqual(follow.call_count, follows)


class OpenCodeParentTest(Completion, unittest.TestCase):
    harness = "opencode"


class RunEnd(Parented):
    """An experiment's or compute run's end notice the session ``A`` asked for itself, after ``A`` ended: the runner's
    pass, the Codex courier, and the supervisor's own next prompt or idle look."""

    def setUp(self):
        super().setUp()
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.jobs.parent)    # one state root, as on a machine

    def run_end(self, name, which=0, **options):
        """The notice as its producer leaves it (`resource_progress`, `compute-hosts`)."""
        _label, key, action = RUN_ENDS[which]
        return REAL_NOTIFY(self.harness, A, key=key.replace(":r1:", ":%s:" % name), subject="run over",
                           text="%s is over" % name, required_action=action, jobs=self.jobs, **options)

    def stored(self, record):
        return jobs.pending.read(self.jobs.parent, A, record["delivery_id"])

    def binding(self, record):
        self.forget()
        return jobs.handover.record_recipient_binding(self.stored(record), A, harness=self.harness, jobs=self.jobs)

    def state(self, record):
        return self.stored(record)["state"]

    def runner_tells(self):
        store = jobs.peer_obligations.ObligationStore(self.jobs.parent)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            jobs.peer_steward._resume_session_notice_pass(store.list(kinds={"run-notice"}), store)
        self.forget()

    def transfers(self):
        """Every transfer the runner prepared for a notice, received or not."""
        pm = jobs.peer_message
        rows = [pm._read_pending(path.stem) for path in sorted(pm._pending_dir().glob("*.json"))]
        return [row for row in rows
                if (row.get("producer_binding") or {}).get("schema") == pm._SESSION_NOTICE_PRODUCER_SCHEMA]

    def told(self):
        """``[(harness, session, body)]`` of them."""
        return [(row["to"]["harness"], row["to"]["session_id"], jobs.peer_message.pasted_text(row))
                for row in self.transfers()]

    def reads(self, name):
        """The window a transfer went to takes it in and its hook says so, as for any letter."""
        pm = jobs.peer_message
        (row,) = [row for row in self.transfers() if row["state"] != "received" and name in pm.pasted_text(row)]
        who = {key: row["to"][key] for key in ("harness", "session_id")}
        if row["state"] == "pending":
            row = pm.reserve_pending_herdr(row["ref"], who, receipt="hook-context-inflight")
            self.assertIsNotNone(pm.begin_pending_write(row, recipient=who))
        self.assertEqual(pm.receive_peer_message(pm.pasted_text(row), who), 0)

    def supervised_only_by(self, boss):
        """``A`` ended and ``boss`` is its one open supervisor."""
        self.over.clear()
        self.opened(A), self.opened(boss)
        self.supervise(boss)
        self.ended(A, *({S, jobs.X, jobs.Y} - {boss}))

    def test_the_runner_tells_the_one_supervisor_once_and_says_whose_it_was(self):
        for boss in (S, jobs.X, jobs.Y):
            for which in (0, 1):
                with self.subTest(boss=self.sessions[boss], end=RUN_ENDS[which][0]):
                    name = "run-%s-%s" % (self.sessions[boss], which)
                    self.supervised_only_by(boss)
                    record = self.run_end(name, which)
                    self.assertEqual(self.binding(record), (self.sessions[boss], boss))
                    self.runner_tells()
                    self.runner_tells()
                    rows = [row for row in self.told() if name in row[2]]
                    self.assertEqual([row[:2] for row in rows], [(self.sessions[boss], boss)])
                    self.assertIn("This was for %s:%s," % (self.harness, A), rows[0][2])
                    self.reads(name)
                    self.assertEqual(self.state(record), "acked")
                    self.runner_tells()
                    self.assertEqual(len([row for row in self.told() if name in row[2]]), 1)

    def test_the_supervisors_own_hook_takes_it_once_with_whose_it_was(self):
        for boss in (S, jobs.X, jobs.Y):
            for which in (0, 1):
                with self.subTest(boss=self.sessions[boss], end=RUN_ENDS[which][0]):
                    name = "hook-%s-%s" % (self.sessions[boss], which)
                    self.supervised_only_by(boss)
                    record = self.run_end(name, which)
                    given = self.next(boss)
                    self.assertIn(name, given)
                    self.assertIn("This was for %s:%s," % (self.harness, A), given)
                    self.assertNotIn(name, self.next(boss))
                    self.assertEqual(self.state(record), "acked")

    def test_the_one_routine_line_of_several_normal_ends_still_says_whose_they_were(self):
        for boss in (S, jobs.X, jobs.Y):
            with self.subTest(boss=self.sessions[boss]):
                names = ["many-%s-%s" % (self.sessions[boss], n) for n in range(2)]
                self.supervised_only_by(boss)
                for name in names:
                    self.run_end(name, 1, exit_code=0, host="box")
                given = self.next(boss)
                for name in names:
                    self.assertIn(name, given)
                self.assertEqual(given.count("This was for %s:%s," % (self.harness, A)), 1, given)

    def test_it_is_the_sessions_own_as_before_while_it_is_open_or_it_is_not_one_supervisor(self):
        record, own = self.run_end("waits"), (self.harness, A)
        self.supervise(S)
        self.assertEqual(self.binding(record), own, "open")
        self.gone(A)
        self.assertEqual(self.binding(record), own, "gone, and said nothing: a reboot")
        self.supervise(S2)
        self.ended(A)
        self.assertEqual(self.binding(record), own, "two supervise it")
        self.ended(S2)
        self.assertEqual(self.binding(record), (self.sessions[S], S))
        self.ended(S)
        self.assertEqual(self.binding(record), own, "none is open")

    def test_it_goes_within_the_seven_days_it_waits_and_not_after(self):
        record = self.run_end("aged")
        self.supervise(S)
        self.ended(A)
        path = jobs.pending.record_path(self.jobs.parent, A, record["delivery_id"])
        for made, expected, kept in ((6 * DAY, S, "fresh"), (8 * DAY, A, "expired"), (None, A, "fresh")):
            with self.subTest(made=made):
                stamp = None if made is None else time.time() - made
                with mock.patch.object(jobs.pending, "made_at", return_value=stamp):
                    self.assertEqual(self.binding(record)[1], expected)
                os.utime(path, (time.time() - (made or 0),) * 2)
                if kept == "fresh":        # the same clock never closes what may still go to the supervisor
                    self.assertEqual(jobs.pending.expire_notice_past_ttl(
                        path, actor=jobs.pending.EXPIRY_ACTOR, eligible=lambda _record: True), "fresh")

    def test_one_the_supervisor_was_handed_is_not_given_to_the_session_opened_again(self):
        for boss in (S, jobs.X, jobs.Y):
            if self.sessions[boss] != "codex":
                continue            # the window a transfer is handed to before it is read
            with self.subTest(boss=self.sessions[boss]):
                record = self.run_end("handed")
                self.supervise(boss)
                self.ended(A)
                self.runner_tells()
                self.assertEqual([row[:2] for row in self.told()], [(self.sessions[boss], boss)])
                self.opened(A), self.lease_ends()
                self.assertEqual(self.binding(record), (self.sessions[boss], boss))
                self.assertNotIn("handed is over", self.next(A))
                self.ended(boss)                    # it said it ended, unread: the session's own again
                self.assertEqual(self.binding(record), (self.harness, A))

    def given_to_the_starter(self, name, *, answered=True, who=A, **options):
        """``A``, or ``who`` has its job, is open and its own carrier puts the run's end into its conversation; nothing settles it yet.
        ``answered``: its model went on from there, not to the usage limit."""
        pm, record = jobs.peer_message, self.run_end(name, **options)
        if self.harness == "opencode":
            self.shown(who, self.plugin(who), died=not answered)
            return record
        self.runner_tells()
        (row,) = [row for row in self.transfers() if name in pm.pasted_text(row)]
        if self.harness == "claude":                    # pasted into its window, and nothing confirmed the paste
            pm._save_pending(dict(row, state="unverified", receipt="pty-write-unconfirmed"))
            self.shown(who, pm.pasted_text(row), died=not answered)
        else:                                           # put into its queue, as the courier's add does
            self._app_server(None, "thread/queue/add", {
                "threadId": who, "clientUserMessageId": "delivery-peer-" + row["ref"],
                "input": [{"type": "text", "text": pm.pasted_text(row, strict=True)}]})
        return record

    def starter_open_under(self, boss):
        self.over.clear()
        self.opened(A), self.opened(boss)
        self.supervise(boss)

    def test_one_the_starter_read_is_not_given_to_its_supervisor_again(self):
        for boss in (S, jobs.X, jobs.Y):
            for first in ("hook", "runner"):
                with self.subTest(boss=self.sessions[boss], first=first):
                    name = "seen-%s-%s" % (self.sessions[boss], first)
                    self.starter_open_under(boss)
                    record = self.given_to_the_starter(name)
                    if self.harness == "codex":
                        self.codex_reads(A)             # in its history; no prompt hook said so
                    self.ended(A, *({S, jobs.X, jobs.Y} - {boss}))
                    self.lease_ends()
                    if first == "runner":
                        self.runner_tells()
                    self.assertNotIn(name, self.next(boss))
                    self.runner_tells()
                    self.assertEqual([row for row in self.told() if row[1] == boss and name in row[2]], [])
                    self.assertEqual(self.state(record), "acked")

    def test_one_the_starter_never_answered_is_still_its_supervisors(self):
        if self.harness == "claude":
            return      # a Claude notice's own words in the transcript already count as one
        for boss in (S, jobs.X, jobs.Y):
            with self.subTest(boss=self.sessions[boss]):
                name = "died-" + self.sessions[boss]
                self.starter_open_under(boss)
                self.given_to_the_starter(name, answered=False)
                if self.harness == "codex":
                    self.codex_reads(A, status="failed")
                self.ended(A, *({S, jobs.X, jobs.Y} - {boss}))
                self.lease_ends()
                self.assertIn(name, self.next(boss))

    def left_going(self, name):
        """The lineage of a run that a finished job of ``A`` left going."""
        doc, _path = self.route(name)
        self.row("att-" + name, "rt-" + name, doc=doc)
        return {"kind": "attempt-parent", "attempt_id": "att-" + name, "harness": self.harness, "session_id": A}

    def fresh_seats(self):
        """A seat goes on once: each case starts from its own."""
        self.doCleanups()
        self.setUp()
        self.over.clear()

    def seat_goes(self, old, new):
        self.assertIsNotNone(jobs.handover.record_retire_handover(
            old, self.sessions[old], new, self.sessions[new], jobs=self.jobs,
            successor_seat=one.tidy.Seat("pane", "seat-of-" + new)))
        self.forget()

    def test_one_the_last_window_read_is_not_given_to_the_one_that_took_its_seat(self):
        """It closed before anything settled what it had read. The seat may have gone on more than once since."""
        for first in ("hook", "runner"):
            for onward in ((S,), (jobs.X,), (jobs.Y,), (jobs.X, S)):
                with self.subTest(first=first, onward=[self.sessions[sid] for sid in onward]):
                    self.fresh_seats()
                    name = "read-%s-%s" % (first, "-".join(onward))
                    record = self.given_to_the_starter(name, lineage=self.left_going(name))
                    if self.harness == "codex":
                        self.codex_reads(A)
                    for old, new in zip((A, *onward), onward):
                        self.seat_goes(old, new)
                        self.gone(old)
                    self.lease_ends()
                    self.assertEqual(self.binding(record), (self.sessions[onward[-1]], onward[-1]))
                    if first == "runner":
                        self.runner_tells()
                    self.assertNotIn(name, self.next(onward[-1]))
                    self.runner_tells()
                    self.assertEqual([row[:2] for row in self.told() if name in row[2] and row[1] != A], [])
                    self.assertEqual(self.state(record), "acked")

    def test_nor_one_a_window_read_that_was_handed_the_job_and_no_seat(self):
        """The window that had the job last took it by ``assign``: the starter's seat never went there."""
        for to in (S2, jobs.X, jobs.Y):
            with self.subTest(to=self.sessions[to]):
                self.fresh_seats()
                name = "handed-" + self.sessions[to]
                lineage = self.left_going(name)
                self.assertEqual(self.hand(S, "rt-" + name)[0], 0)
                record = self.given_to_the_starter(name, who=S, lineage=lineage)
                if self.harness == "codex":
                    self.codex_reads(S)
                self.seat_goes(S, to)
                self.gone(S)
                self.lease_ends()
                self.assertEqual(self.binding(record), (self.sessions[to], to))
                self.runner_tells()
                self.assertNotIn(name, self.next(to))
                self.assertEqual([row[:2] for row in self.told() if name in row[2] and row[1] == to], [])
                self.assertTrue(received_by_a_holder(self.jobs.parent, A, self.stored(record), self.jobs))
                self.assertEqual(self.state(record), "acked")

    def test_one_the_last_window_never_answered_goes_on_with_its_seat(self):
        for to in (S, jobs.X, jobs.Y):
            for ended in ("failed", "completed", "inProgress") if self.harness == "codex" else ("failed",):
                with self.subTest(to=self.sessions[to], ended=ended):
                    self.fresh_seats()
                    name = "limit-%s-%s" % (self.sessions[to], ended)
                    record = self.given_to_the_starter(name, answered=False, lineage=self.left_going(name))
                    if self.harness == "codex":
                        self.codex_reads(A, status=ended)
                    self.seat_goes(A, to)
                    self.gone(A)
                    self.lease_ends()
                    (self.assertIn if ended == "failed" else self.assertNotIn)(name, self.next(to))
                    self.assertEqual(self.state(record), "acked")
                    self.assertNotIn(name, self.next(to))

    def test_a_job_handed_on_twice_takes_its_unread_runs_end_along(self):
        """The session that had the job in between was handed the notice and did not read it: it is no supervisor."""
        self.over.clear()
        self.supervise(jobs.X)
        doc, _path = self.route("walk")
        self.row("att-walk", "rt-walk", doc=doc)
        record = REAL_NOTIFY(self.harness, A, key="compute-run:walk:%s:%s" % (self.harness, A), subject="compute run",
                             text="walk is over", required_action="report-to-user", jobs=self.jobs, exit_code=1, host="box",
                             lineage={"kind": "attempt-parent", "attempt_id": "att-walk", "harness": self.harness, "session_id": A})
        self.assertEqual(self.hand(S, "rt-walk")[0], 0)
        self.runner_tells()
        self.assertEqual([row[:2] for row in self.told()], [(self.sessions[S], S)])
        self.assertEqual(self.hand(S2, "rt-walk", who=S)[0], 0)
        self.lease_ends()
        self.assertEqual(self.binding(record), (self.sessions[S2], S2))
        self.assertIn("walk is over", self.next(S2))
        self.assertNotIn("walk is over", self.next(S))

    def test_the_run_a_finished_job_left_going_is_told_where_its_holders_seat_went(self):
        """A handover names the jobs that are not over. One that is, with its detached run still going, is on none."""
        self.over.clear()
        doc, _path = self.route("left")
        self.row("att-left", "rt-left", doc=doc)
        lineage = {"kind": "attempt-parent", "attempt_id": "att-left", "harness": self.harness, "session_id": A}
        records = [REAL_NOTIFY(self.harness, A, key=key % (self.harness, A), subject=name, text="%s of left" % name,
                               required_action="read-notice", jobs=self.jobs, lineage=lineage)
                   for name, key in (("checkpoint", "experiment:left:checkpoint:row:600:1:%s:%s"),
                                     ("final", "experiment:left:final:row:1:%s:%s"))]

        def told():
            return {self.binding(record) for record in records}

        def goes_on(old, new):
            self.assertIsNotNone(jobs.handover.record_retire_handover(
                old, self.sessions[old], new, self.sessions[new], jobs=self.jobs,
                successor_seat=one.tidy.Seat("pane", "seat-of-" + new)))
            self.forget()

        self.assertEqual(told(), {(self.harness, A)})
        goes_on(A, jobs.X)
        self.assertEqual(told(), {(self.harness, A)}, "its window is open: what it left going is its own")
        self.gone(A)
        self.assertEqual(told(), {(self.sessions[jobs.X], jobs.X)})
        goes_on(jobs.X, S)
        self.gone(jobs.X)
        self.assertEqual(told(), {(self.sessions[S], S)}, "and on from there")
        self.assertIn("final of left", self.next(S))
        self.assertEqual([self.state(record) for record in records], ["acked", "acked"])
        self.gone(S)
        self.assertEqual(told(), {(self.sessions[S], S)}, "nobody is left: it waits for the last")


class ClaudeRunEndTest(RunEnd, unittest.TestCase):
    harness = "claude"


class CodexRunEndTest(RunEnd, unittest.TestCase):
    harness = "codex"

    def test_one_still_unread_in_the_ended_starters_queue_is_taken_out_for_its_supervisor(self):
        for boss in (S, jobs.X, jobs.Y):
            with self.subTest(boss=self.sessions[boss]):
                name = "unread-" + self.sessions[boss]
                self.starter_open_under(boss)
                self.given_to_the_starter(name)
                self.ended(A, *({S, jobs.X, jobs.Y} - {boss}))
                self.lease_ends()
                self.assertIn(name, self.next(boss))
                self.assertEqual(self.queue.get(A, []), [], "opened again it reads nothing twice")

    def test_one_unread_in_the_queue_of_a_finished_jobs_window_goes_on_with_its_seat_too(self):
        self.over.clear()
        doc, _path = self.route("late")
        self.row("att-late", "rt-late", doc=doc)
        self.given_to_the_starter("late", lineage={
            "kind": "attempt-parent", "attempt_id": "att-late", "harness": "codex", "session_id": A})
        self.assertIsNotNone(jobs.handover.record_retire_handover(
            A, "codex", S, self.sessions[S], jobs=self.jobs, successor_seat=one.tidy.Seat("pane", "seat-of-" + S)))
        self.gone(A)
        self.lease_ends()
        self.assertIn("late is over", self.next(S))
        self.assertEqual(self.queue.get(A, []), [], "opened again it reads nothing twice")

    def test_the_courier_of_another_window_leaves_it_to_the_runner_which_says_whose_it_was(self):
        boss = next(sid for sid in (S, jobs.X, jobs.Y) if self.sessions[sid] == "codex")
        self.run_end("courier")
        self.supervise(boss)
        self.ended(A)
        watcher = jobs.codex_completion.NoticeWatcher(jobs.argparse.Namespace(
            jobs=self.jobs, parent_session_id=boss, queue_socket=self.socket, interval=0.05, timeout=0.3), set(), None)
        self.assertEqual(watcher._candidate_paths(), [])
        self.assertEqual((self.queue.get(boss, []), list(watcher.errors)), ([], []))
        self.runner_tells()
        self.assertEqual([row[:2] for row in self.told()], [(self.sessions[boss], boss)])


class OpenCodeRunEndTest(RunEnd, unittest.TestCase):
    harness = "opencode"


if __name__ == "__main__":
    unittest.main()
