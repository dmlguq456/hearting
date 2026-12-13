"""A person's answer from Fleet reaches the idle shell session that asked.

A real session-shell host (this checkout's, and the v4.29.3 host taken from git) runs a
synthetic native in a private PTY with a private HOME; no model, user pane or account is
used. The native acts as Claude does: lifecycle events over the shell socket, a composer
painted as ``❯ …``, and the real UserPromptSubmit hooks run on every prompt it takes.
The obligation runner's own pass (``_reconcile_obligations``) is called here instead of a
detached runner, so the suite owns every process it starts.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import json
import shutil
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
from fixtures.session_shell_rig import (  # noqa: E402
    OLD_RELEASE, ROOT, SID, AnswerReachesIdleShellTest, ShellRig)


class AnswerReachesIdleSessionTest(AnswerReachesIdleShellTest):
    def _takes_once(self, harness):
        rig = ShellRig(self, ROOT / "utilities/session-shell/entry.py", "current-" + harness, harness).start()
        signal_ = self.ask(harness)
        self.fleet_answer(signal_)
        self.courier()
        rig.wait(lambda: rig.prompts(), "the idle window never received the answer")
        self.courier(passes=3)
        states = self.states(signal_)
        self.assertEqual(len(rig.prompts()), 1, rig.prompts())
        self.assertIn("PRIVATE-ANSWER", rig.prompts()[0]["prompt"])
        self.assertEqual(states["delivery"]["state"], "acked", states)
        self.assertEqual(states["delivery"]["claim_authority"], "deliverer-unproven", states)
        self.assertEqual(states["request_state"], "applied", states)
        self.assertTrue(rig.wait(rig.idle_empty, "the window did not return to idle"))

    def test_current_claude_shell_takes_the_fleet_answer_once_without_a_person(self):
        self._takes_once("claude")

    def test_current_opencode_shell_takes_the_fleet_answer_once_without_a_person(self):
        self._takes_once("opencode")

    def test_a_typed_draft_keeps_the_answer_waiting_until_the_person_submits(self):
        rig = ShellRig(self, ROOT / "utilities/session-shell/entry.py", "draft").start()
        signal_ = self.ask()
        rig.type("half typed")
        rig.wait_for(b"half typed", "the draft never painted")
        self.fleet_answer(signal_)
        self.courier(passes=3)
        states = self.states(signal_)
        self.assertEqual(rig.prompts(), [], "the answer was typed over the person's draft")
        self.assert_field_wait(states, "native-pending", "not-idle-empty")
        # The person's own Enter submits their text; that prompt's hooks hand the answer over.
        rig.type("\r")
        rig.wait(lambda: rig.prompts(), "the person's prompt never ran")
        self.courier(passes=2)
        prompts = rig.prompts()
        self.assertEqual([row["prompt"] for row in prompts], ["half typed"])
        self.assertIn("PRIVATE-ANSWER", prompts[0]["context"])
        self.assertEqual(self.states(signal_)["request_state"], "applied", self.states(signal_))

    def _old_tree_or_skip(self):
        if self.old_tree is None:
            self.skipTest(OLD_RELEASE + " is not in this checkout's history")
        return self.old_tree

    def test_an_old_shell_host_never_takes_the_answer_and_says_where_it_stopped(self):
        rig = ShellRig(self, self._old_tree_or_skip() / "utilities/session-shell/entry.py", "old").start()
        signal_ = self.ask()
        self.fleet_answer(signal_)
        self.courier(passes=4)
        self.assertTrue(rig.idle_empty(), "the old window is not idle and empty")
        self.assertEqual(rig.prompts(), [])
        # Idle and empty, its host still refuses: its backend cannot verify this release's answer
        # notice, so the host's payload step answers `peer-claim-changed` and starts nothing.
        self.assert_field_wait(self.states(signal_), "session-shell-not-started", "peer-claim-changed")
        # One prompt the person types in that window carries the answer to the session.
        rig.type("hello\r")
        rig.wait(lambda: rig.prompts(), "the person's prompt never ran")
        self.courier(passes=2)
        prompts = rig.prompts()
        self.assertEqual([row["prompt"] for row in prompts], ["hello"])
        self.assertIn("PRIVATE-ANSWER", prompts[0]["context"])
        self.assertEqual(self.states(signal_)["request_state"], "applied", self.states(signal_))

    def test_an_old_window_after_an_install_shows_new_release_and_the_answer_says_why_it_waits(self):
        import session_shell
        from fleet.session_block import sent_answer_line
        link = self.install(self._old_tree_or_skip())
        rig = ShellRig(self, link / "utilities/session-shell/entry.py", "installed").start()
        signal_ = self.ask()
        # Something in the composer: the window neither takes the answer nor hands over yet.
        rig.type("still typing")
        rig.wait_for(b"still typing", "the draft never painted")
        self.assertFalse(session_shell.release_behind(rig.binding))
        self.move(link, ROOT)
        # Its host's own rule (the realpath its launch path names now) says it is behind. Its v4.29.3
        # side panel drew no `New release waiting` here; a window whose launch path was pinned to a
        # release (every Herdr window before this change) cannot see the next release at all.
        rig.wait(lambda: session_shell.release_behind(rig.current_binding()), "the move was not seen as a newer release")
        # The reason is given while the window rests (Fleet's state for it); never while it works.
        self.assertEqual(session_shell.answer_delivery_wait("claude", SID, "idle"), "old-shell")
        self.assertEqual(session_shell.answer_delivery_wait("claude", SID, "working"), "")
        board = [{"id": signal_["id"], "kind": "message", "answer": "sent", "owner_state": "live",
                  "harness": "claude", "session_id": SID}]
        resting = {("claude", SID): "idle"}
        self.assertEqual(session_shell.mark_answer_waits(board, resting)[0]["answer_wait"], "old-shell")
        self.fleet_answer(signal_)
        self.courier(passes=3)
        self.assertEqual(rig.prompts(), [])
        # The records of the stuck window seen on 11-16, by name.
        self.assert_field_wait(self.states(signal_), "native-pending", "not-idle-empty")
        line = "".join(text for text, _key in sent_answer_line(["PRIVATE-ANSWER"], wait="old-shell"))
        self.assertRegex(line, r"PRIVATE-ANSWER · (awaiting delivery|전달 대기) · (New release waiting|새 판 대기) · ")
        # The person's Enter in that window hands the answer over; then the window takes the new release.
        rig.type("\r")
        rig.wait(lambda: rig.prompts(), "the person's prompt never ran")
        self.courier(passes=2)
        self.assertIn("PRIVATE-ANSWER", rig.prompts()[0]["context"])
        self.assertEqual(self.states(signal_)["request_state"], "applied", self.states(signal_))
        rig.wait(lambda: rig.idle_empty() and session_shell.release_behind(rig.current_binding()) is False,
                 "the window never handed over to the installed release")
        self.assertEqual(session_shell.answer_delivery_wait("claude", SID, "idle"), "")
        self.assertNotIn("answer_wait", session_shell.mark_answer_waits(board, resting)[0])

    def test_a_herdr_window_keeps_its_installed_launch_path_and_sees_the_next_release(self):
        import session_shell
        link = self.install(ROOT)
        herdr = {"HERDR_ENV": "1", "HERDR_PANE_ID": "private:p1", "HERDR_BIN_PATH": "/nonexistent/herdr",
                 "HERDR_SOCKET_PATH": str(self.case / "absent-herdr.sock")}
        rig = ShellRig(self, link / "utilities/session-shell/entry.py", "herdr", env=herdr).start()
        environ = Path("/proc", str(rig.binding["host_pid"]), "environ").read_bytes().split(b"\0")
        launch = next(entry for entry in environ if entry.startswith(b"HEARTING_SHELL_HOST_PATH="))
        # The installed link as the launcher named it: the release it points at may move.
        self.assertEqual(launch.split(b"=", 1)[1].decode(), str(link / "utilities/session-shell/host.cjs"))
        self.assertIn(b"HERDR_AGENT=claude", Path("/proc", str(rig.binding["native_pid"]), "environ").read_bytes())
        rig.type("held")
        rig.wait_for(b"held", "the draft never painted")
        # The next release, installed while the window runs (the draft holds its hand-over).
        following = self.case / "following-release/utilities/session-shell"
        following.mkdir(parents=True)
        shutil.copy2(ROOT / "utilities/session-shell/host.cjs", following / "host.cjs")
        self.move(link, self.case / "following-release")
        rig.wait(lambda: self.upgrade_note(rig), "a Herdr window never noticed the next release")
        self.assertTrue(session_shell.release_behind(rig.current_binding()))


class HeldAnswerGoesInWhenTheWindowFreesTest(AnswerReachesIdleShellTest):
    """12-11: a Fleet answer to a resting Claude window was turned away once and then waited for
    the person. The window's own popup held it (``form``), nothing woke the courier when it closed,
    the first refusal kept no reason, and the courier's message duty came only on its next turn."""

    def wake_reader(self):
        """This suite plays the runner: it holds the runner's wake input and counts its wakes."""
        import peer_obligations
        import shared_readiness
        root = peer_obligations.ObligationStore(self.state).root
        root.mkdir(parents=True, exist_ok=True)
        fd = shared_readiness.open_runner_wake(root)
        self.addCleanup(os.close, fd)
        return fd

    @staticmethod
    def wakes(fd):
        count = 0
        while True:
            try:
                data = os.read(fd, 4096)
            except BlockingIOError:
                return count
            if not data:
                return count
            count += len(data)

    def transfer(self):
        import peer_obligations as obligations
        refs = [(duty.get("observation") or {}).get("transfer_ref")
                for duty in obligations.ObligationStore(self.state).list()]
        ref = next((value for value in refs if value), None)
        from fixtures.session_shell_rig import _peer_module
        return (_peer_module()._read_pending(ref) or {}) if ref else {}

    def test_an_answer_held_by_the_windows_popup_goes_in_once_the_popup_closes(self):
        rig = ShellRig(self, ROOT / "utilities/session-shell/entry.py", "popup").start()
        signal_ = self.ask()
        woke = self.wake_reader()
        # The person opens the window's question popup (Ctrl+]) and answers from Fleet meanwhile.
        rig.type("\x1d")
        rig.wait(lambda: rig.status().get("hold") == "form", "the popup never held the window")
        self.fleet_answer(signal_)
        self.courier()
        self.assertEqual(rig.prompts(), [], "the answer was typed under the person's popup")
        # The first refusal says why, with what the host read (before: nothing was kept).
        held = self.transfer().get("held") or {}
        self.assertEqual({key: held.get(key) for key in ("reason", "step", "state", "empty")},
                         {"reason": "form", "step": "status", "state": "idle", "empty": False}, held)
        self.wakes(woke)
        # The popup closes; the host reads its now free window once and wakes the courier.
        rig.type("\x1d")
        rig.wait(lambda: self.wakes(woke), "closing the popup never woke the courier", timeout=10)
        # That one wake's pass delivers it: the message duty was kept from the first refusal.
        self.courier()
        rig.wait(lambda: rig.prompts(), "the freed window never took the answer")
        self.courier(passes=2)
        time.sleep(3)
        prompts = rig.prompts()
        self.assertEqual(len(prompts), 1, prompts)
        self.assertIn("PRIVATE-ANSWER", prompts[0]["prompt"])
        states = self.states(signal_)
        self.assertEqual(states["delivery"]["state"], "acked", states)
        self.assertEqual(states["request_state"], "applied", states)

    def test_the_persons_next_prompt_carries_a_held_answer_once(self):
        rig = ShellRig(self, ROOT / "utilities/session-shell/entry.py", "typed").start()
        signal_ = self.ask()
        rig.type("still typing")
        rig.wait_for(b"still typing", "the draft never painted")
        self.fleet_answer(signal_)
        self.courier()
        # Its keys not yet quiet, or the draft read: either way the reason is kept from this first try.
        held = self.transfer().get("held") or {}
        self.assertIn(held.get("reason"), ("unsettled", "draft"), held)
        self.assertEqual(held.get("step"), "status", held)
        # The courier keeps trying while the person types; its claim is the one the prompt uses.
        self.courier(passes=2)
        self.assertEqual(rig.prompts(), [])
        rig.type("\r")
        rig.wait(lambda: rig.prompts(), "the person's prompt never ran")
        # Its turn ends and the window rests: the courier and the host's wake find nothing owed.
        rig.wait(rig.idle_empty, "the window did not come back to rest")
        self.courier(passes=2)
        time.sleep(3)
        prompts = rig.prompts()
        self.assertEqual([row["prompt"] for row in prompts], ["still typing"])
        self.assertIn("PRIVATE-ANSWER", prompts[0]["context"])
        states = self.states(signal_)
        self.assertEqual(states["delivery"]["state"], "acked", states)
        self.assertEqual(states["request_state"], "applied", states)

    def test_a_resting_window_handed_over_to_a_new_release_takes_the_answer_at_once(self):
        import session_shell
        release = self.case / "release-before"
        release.mkdir()
        for part in ("utilities", "tools", "hooks"):
            shutil.copytree(ROOT / part, release / part, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "node_modules", "*.test.py"))
        link = self.install(release)
        rig = ShellRig(self, link / "utilities/session-shell/entry.py", "handed").start()
        signal_ = self.ask()
        first = rig.binding["host_pid"]
        # The install moves the link: the resting window's host hands over to the new release's.
        self.move(link, ROOT)
        rig.wait(lambda: (session_shell.exact_binding("claude", SID)[0] or {}).get("host_pid") not in (None, first),
                 "the resting window never handed over", timeout=90)
        time.sleep(3)  # it rests on: no key, no turn, no paint after the hand-over
        self.fleet_answer(signal_)
        self.courier()
        rig.wait(lambda: rig.prompts(), "the handed-over window never took the answer")
        self.courier(passes=2)
        self.assertEqual(len(rig.prompts()), 1, rig.prompts())
        self.assertEqual(self.states(signal_)["request_state"], "applied", self.states(signal_))

    def test_an_inject_turned_away_names_what_held_it(self):
        import session_shell
        rig = ShellRig(self, ROOT / "utilities/session-shell/entry.py", "refused").start()
        reading = rig.status()
        self.assertEqual((reading.get("state"), reading.get("empty"), reading.get("hold")), ("idle", True, ""))
        # A reading older than the window's last input: the inject's own check turns it away.
        rig.type("\x1b[I")
        result = session_shell.control(rig.current_binding(), "inject", ref="0" * 32, claim={}, epoch=reading["epoch"])
        self.assertEqual({key: result.get(key) for key in ("ok", "reason", "not_started", "refused", "state")},
                         {"ok": False, "reason": "not-idle-empty", "not_started": True, "refused": "epoch",
                          "state": "idle"}, result)
        self.assertTrue(result.get("hold"), result)
        self.assertEqual(rig.prompts(), [])


class AnswerBehindAnUnconfirmedAnswerTest(AnswerReachesIdleShellTest):
    """12-11 (the supervisor's own window): two Fleet answers stayed unclaimed for hours. An earlier
    answer's transfer had been pasted into the window and never confirmed (``queued``), and the
    session ran many turns after it; the courier met it first in that session's notices on every
    pass and stopped there, so no later answer to the session was ever prepared, and neither its
    prompts nor its turn ends could carry one. The later answers still wait for a handed-over one
    until the session has taken a prompt since (``answer_bundle_1128``)."""

    def delivery_id(self, signal_):
        return "delivery-" + hashlib.sha256(("notice\0question-answer:" + signal_["id"]).encode()).hexdigest()

    def transfer_of(self, signal_):
        import peer_obligations as obligations
        from fixtures.session_shell_rig import _peer_module
        delivery = self.delivery_id(signal_)
        # A set-aside answer's duty has ended (`handed-over`); its transfer stays as it was.
        for duty in obligations.ObligationStore(self.state).list(
                kinds={"run-notice"}, states={"pending", "unknown", "complete"}):
            if (duty.get("intent") or {}).get("delivery_id") == delivery:
                ref = (duty.get("observation") or {}).get("transfer_ref")
                return ref, (_peer_module()._read_pending(ref) or {}) if ref else {}
        return None, {}

    def unconfirmed_earlier_answer(self, rig):
        """An answer the window took as a pasted prompt whose receipt never came (12-10, field)."""
        from fixtures.session_shell_rig import _peer_module
        peer = _peer_module()
        first = self.ask(text="EARLIER-QUESTION?")
        rig.type("zq")
        rig.wait_for(b"zq", "the draft never painted")
        self.fleet_answer(first, text="EARLIER-ANSWER")
        self.courier()
        ref, row = self.transfer_of(first)
        self.assertEqual(row.get("state"), "pending", row)
        with peer.pending_lock(ref):
            row = peer._read_pending(ref)
            peer._save_pending(dict(row, state="queued", receipt="claude-pty-prompt-submitted", rpc_claim=None))
        rig.type("\x7f\x7f")
        rig.wait(rig.idle_empty, "the window did not come back to rest")
        return first, ref

    def prompt_taken(self):
        """The session takes a prompt (its prompt hook's own boundary), as it did many times after."""
        import session_tidy as tidy
        seat = tidy.session_seat(tidy.Seat("pane", "question-seat-claude", pane="fixture:p1", harness="claude"),
                                 "claude", SID)
        time.sleep(0.05)
        with tidy.seat_lock(seat.key):
            tidy.bump_prompt_seq(seat, "claude", SID, time.time())

    def native_status(self, rig, status):
        """Claude's own session record, as its REPL writes it while a turn runs (``busy``) or rests."""
        path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "sessions" / (str(rig.binding["native_pid"]) + ".json")
        record = json.loads(path.read_text())
        record.update(status=status, statusUpdatedAt=int(time.time() * 1000))
        path.with_suffix(".tmp").write_text(json.dumps(record))
        os.replace(path.with_suffix(".tmp"), path)

    def assert_later_only(self, prompts, first, ref, second, field):
        self.assertEqual(len(prompts), 1, prompts)
        self.assertIn("LATER-ANSWER", prompts[0][field])
        self.assertNotIn("EARLIER-ANSWER", json.dumps(prompts))   # the unconfirmed one is never resent
        self.assertEqual(self.transfer_of(first)[1].get("state"), "queued")
        self.assertEqual(self.states(second)["request_state"], "applied", self.states(second))

    def test_a_resting_window_takes_a_later_answer_behind_an_unconfirmed_one(self):
        rig = ShellRig(self, ROOT / "utilities/session-shell/entry.py", "behind-rest").start()
        first, ref = self.unconfirmed_earlier_answer(rig)
        second = self.ask(text="LATER-QUESTION?")
        self.fleet_answer(second, text="LATER-ANSWER")
        # Right after the hand-over the later answer waits for its receipt, as designed.
        self.courier(passes=2)
        self.assertEqual(rig.prompts(), [])
        self.assertEqual(self.transfer_of(second), (None, {}))
        self.prompt_taken()
        self.courier()
        rig.wait(lambda: rig.prompts(), "the resting window never took the later answer")
        self.courier(passes=2)
        time.sleep(2)
        self.assert_later_only(rig.prompts(), first, ref, second, "prompt")

    def test_a_working_window_takes_a_later_answer_once_its_turn_ends(self):
        rig = ShellRig(self, ROOT / "utilities/session-shell/entry.py", "behind-work").start()
        first, ref = self.unconfirmed_earlier_answer(rig)
        self.prompt_taken()
        second = self.ask(text="LATER-QUESTION?")
        self.native_status(rig, "busy")   # a turn runs
        self.fleet_answer(second, text="LATER-ANSWER")
        self.courier()
        self.assertEqual(rig.prompts(), [], "the answer was typed into a running turn")
        self.assertTrue((self.transfer_of(second)[1].get("held") or {}).get("reason"), self.transfer_of(second))
        self.native_status(rig, "idle")   # the turn ends
        self.courier()
        rig.wait(lambda: rig.prompts(), "the window never took the later answer after its turn")
        self.courier(passes=2)
        time.sleep(2)
        self.assert_later_only(rig.prompts(), first, ref, second, "prompt")

    def test_the_persons_prompt_carries_a_later_answer_behind_an_unconfirmed_one(self):
        rig = ShellRig(self, ROOT / "utilities/session-shell/entry.py", "behind-typed").start()
        first, ref = self.unconfirmed_earlier_answer(rig)
        self.prompt_taken()
        second = self.ask(text="LATER-QUESTION?")
        rig.type("my own words")
        rig.wait_for(b"my own words", "the draft never painted")
        self.fleet_answer(second, text="LATER-ANSWER")
        self.courier()
        self.assertEqual(rig.prompts(), [])
        rig.type("\r")
        rig.wait(lambda: rig.prompts(), "the person's prompt never ran")
        rig.wait(rig.idle_empty, "the window did not come back to rest")
        self.courier(passes=2)
        time.sleep(2)
        prompts = rig.prompts()
        self.assertEqual([row["prompt"] for row in prompts], ["my own words"])
        self.assert_later_only(prompts, first, ref, second, "context")


class OwedWakeKeepsInjectRulesTest(unittest.TestCase):
    """Review A of #2297: the host's owed-wake reading frees the courier only when ``inject`` would
    take the message too. With bracketed paste off the window reads idle and empty, but ``inject``
    refuses it (``paste-mode``); a wake then met the same refusal and owed the same wake every 2 s."""

    SCRIPT = r"""
const fs=require('fs'),vm=require('vm');
const text=fs.readFileSync(process.argv[1],'utf8');
const code=text.slice(text.indexOf('let owed=false'),text.indexOf('function injectRefusal('));
const calls=[];
const c={relay:false,ended:false,succeeding:false,running:true,sid:'sid-a',currentDelivery:null,KEY_QUIET_MS:20,
  terminal:{modes:{bracketedPasteMode:false}},status:()=>({hold:''}),refreshReadiness:async()=>{},
  source:op=>{calls.push(op);return Promise.resolve({ok:true});},setTimeout,clearTimeout};
vm.createContext(c);vm.runInContext(code+';this.owe=owe;this.armOwed=armOwed;',c);
const wait=ms=>new Promise(r=>setTimeout(r,ms));
(async()=>{
  c.owe();await wait(80);c.armOwed();await wait(80);
  const off=calls.length;
  c.terminal.modes.bracketedPasteMode=true;c.armOwed();await wait(80);
  const on=calls.length;c.armOwed();await wait(80);
  process.stdout.write(JSON.stringify({off,on,after:calls.length,ops:calls}));
})();
"""

    def test_no_wake_while_inject_would_still_refuse_and_one_once_it_would_not(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        import subprocess
        done = subprocess.run([node, "-e", self.SCRIPT, str(ROOT / "utilities/session-shell/host.cjs")],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        # Paste mode off: two readings, no wake. On: one wake, and the debt is paid (no second).
        self.assertEqual((result["off"], result["on"], result["after"]), (0, 1, 1), result)
        self.assertEqual(result["ops"], ["courier-wake"])


class SentAnswerLineTest(unittest.TestCase):
    """The same line in Fleet and the panel; in no count; nothing to send again (rule 5)."""

    def setUp(self):
        for path in (ROOT / "tools", ROOT / "utilities"):
            if str(path) not in sys.path:
                sys.path.insert(0, str(path))

    def snapshot(self, wait=None):
        item = {"id": "S4:sent", "source": "S4", "kind": "message", "since": 900, "stale": "current",
                "harness": "claude", "session_id": "sid-a", "answer": "sent"}
        if wait:
            item["answer_wait"] = wait
        from fleet.refresh import fleet_answer_wait_view
        return {"sessions": [{"harness": "claude", "session_id": "sid-a", "session_tag": "a1",
                              "cwd": "/synthetic/repo", "liveness": "idle"}],
                "project_of": lambda _cwd: "repo",
                "answer_waits": fleet_answer_wait_view({"items": [item], "total": 0, "older": 0,
                                                        "complete": True, "health": []}),
                "resources": [], "jobs": []}

    def board(self, vm, state=None):
        from fleet.explorer.frame import draw
        from fleet.explorer.state import NavState
        return draw(vm, state or NavState(view="QUESTIONS", title="QUESTIONS"), 220, 50, beat=1).text_rows()

    def test_fleet_row_says_the_answer_awaits_delivery_and_why_and_counts_nothing(self):
        from fleet.config import ui_text
        from fleet.explorer.live import build_view_model
        for wait, why in (("", None), ("old-shell", "session_shell.upgrade_pending"),
                          ("no-shell", "fleet.session_block.wait_no_shell")):
            with self.subTest(wait=wait):
                vm = build_view_model(self.snapshot(wait), now=1000)
                self.assertEqual([(q["sent"], q["answer_wait"]) for q in vm.questions], [(True, wait or None)])
                rows = self.board(vm)
                row = next(line for line in rows if "[a1]" in line)
                expected = ui_text("fleet.session_block.sent").removeprefix("✓").strip() + " · " + ui_text(
                    "fleet.session_block.delivery_waiting")
                self.assertIn(expected, row)
                self.assertIn("✓", row)
                if why:
                    self.assertIn(ui_text(why), row)
                from fleet.explorer.tables import answer_wait_word
                self.assertIn(answer_wait_word() + " 0 ", next(line for line in rows if answer_wait_word() in line))
                self.assertTrue(all(not session.get("ask") for session in vm.sessions))

    def test_fleet_unfolded_answer_shows_what_was_sent_and_offers_no_resend(self):
        from fleet.config import ui_text
        from fleet.explorer.live import build_view_model
        from fleet.explorer.state import NavState
        vm = build_view_model(self.snapshot("old-shell"), now=1000)
        question = vm.questions[0]
        envelope = {"v": 1, "harness": "claude", "session_id": "sid-a", "request_id": "S4:sent",
                    "kind": "question", "state": "submitted", "support": {"supported": True},
                    "detail": {"questions": [{"id": "message-response", "question": "Which one?",
                                              "choices": [], "is_other": True}]},
                    "question_id": "message-response", "sent": {"answers": {"message-response": ["PRIVATE-ANSWER"]}},
                    "native_ref": {"transport": "hearting-message-answer"}}
        state = NavState(view="QUESTIONS", folds=(("qsel:QUESTIONS", question["tag"]),),
                         question_overlay={"ref": dict(question["ref"]), "detail": envelope, "draft": None,
                                           "state": "submitted", "editing": False, "pending": False})
        text = "\n".join(self.board(vm, state))
        self.assertIn("PRIVATE-ANSWER · " + ui_text("fleet.session_block.delivery_waiting"), text)
        self.assertIn(ui_text("fleet.session_block.wait_old_shell"), text)
        self.assertNotIn("submit", text)

    def test_the_panel_receives_the_same_parts_fleet_draws(self):
        from fleet.session_block import question_presentations, sent_answer_line
        item = {"id": "S4:sent", "revision": "r", "answerable": False, "request_state": "submitted",
                "sent": ["PRIVATE-ANSWER"], "questions": [{"id": "message-response", "question": "Which one?"}]}
        question_presentations([item], 80, brief_columns=36)
        self.assertEqual(item["sent_line"], sent_answer_line(["PRIVATE-ANSWER"]))
        self.assertEqual([part[1] for part in item["sent_line"][:3]], ["lvl_g", "dim", "loc_repo"])
        delivered = dict(item, request_state="applied")
        question_presentations([delivered], 80)
        self.assertNotIn("sent_line", delivered)

    def test_secrets_stay_hidden_in_the_line(self):
        from fleet.session_block import sent_answer_line
        line = "".join(text for text, _key in sent_answer_line(
            {"answers": {"q": ["PRIVATE-SECRET"]}}, questions=[{"id": "q", "is_secret": True}]))
        self.assertNotIn("PRIVATE-SECRET", line)
        self.assertIn("•••", line)

    def test_the_panel_line_hides_a_secret_and_carries_no_control_characters(self):
        from fleet.session_block import question_presentations
        raw = "a\x1b[31mb\x00c\u202ed\u2066e\x9bf\x7fg"
        for key in ("is_secret", "isSecret", "secret"):
            with self.subTest(key=key):
                item = {"id": "S4:sent", "revision": "r", "answerable": False, "request_state": "submitted",
                        "sent": {"answers": {"pw": ["TOP-SECRET-PW"], "note": [raw]}},
                        "questions": [{"id": "pw", "question": "Password?", key: True},
                                      {"id": "note", "question": "Note?"}]}
                question_presentations([item], 80, brief_columns=36)
                line = "".join(text for text, _key in item["sent_line"])
                self.assertNotIn("TOP-SECRET-PW", line)
                self.assertIn("•••", line)
                self.assertIn("a[31mbcdefg", line)
                self.assertEqual([ch for ch in line if ord(ch) < 32 or 0x7f <= ord(ch) <= 0x9f
                                  or ch in "\u202e\u2066"], [])
        # The list the board already carries (`questions.py` hides its secrets) loses its controls too.
        item = {"id": "S4:sent", "revision": "r", "answerable": False, "request_state": "submitted",
                "sent": ["•••", raw], "questions": [{"id": "pw", "question": "Password?"}]}
        question_presentations([item], 80)
        self.assertIn("•••, a[31mbcdefg", "".join(text for text, _key in item["sent_line"]))

    def test_what_each_harness_waits_for_without_a_shell(self):
        import session_shell
        with mock.patch.object(session_shell, "exact_binding", return_value=(None, "attachment-unavailable")):
            self.assertEqual(session_shell.answer_delivery_wait("claude", "sid-a", "idle"), "no-shell")
            # OpenCode's plugin takes it when idle; Codex from its own queue.
            self.assertEqual(session_shell.answer_delivery_wait("opencode", "sid-a", "idle"), "")
            self.assertEqual(session_shell.answer_delivery_wait("codex", "sid-a", "idle"), "")
        with mock.patch.object(session_shell, "exact_binding", return_value=(None, "attachment-ambiguous")):
            self.assertEqual(session_shell.answer_delivery_wait("claude", "sid-a", "idle"), "")
        with mock.patch.object(session_shell, "exact_binding", return_value=(None, "attachment-unavailable")):
            board = [{"kind": "message", "answer": "sent", "owner_state": state, "harness": "claude",
                      "session_id": "sid-a"} for state in ("live", "none", "successor")]
            board.append({"kind": "message", "harness": "claude", "session_id": "sid-a"})
            self.assertEqual([item.get("answer_wait") for item in
                              session_shell.mark_answer_waits(board, {("claude", "sid-a"): "idle"})],
                             ["no-shell", None, None, None])

    def test_the_reason_is_given_only_while_the_session_rests(self):
        # Working: it takes the answer when its turn ends, so no reason. Not known: no reason either.
        import session_shell
        binding = {"harness": "claude", "sid": "sid-a"}
        windows = {"old-shell": ((binding, ""), True), "same-release": ((binding, ""), False),
                   "no-shell": ((None, "attachment-unavailable"), None)}
        expected = {"old-shell": "old-shell", "same-release": "", "no-shell": "no-shell"}
        for window, (bound, behind) in windows.items():
            for state in ("working", "blocked", "idle", "unused", "stale", "unknown", "dead", None):
                want = expected[window] if state in ("idle", "unused", "stale") else ""
                with self.subTest(window=window, state=state), \
                        mock.patch.object(session_shell, "exact_binding", return_value=bound), \
                        mock.patch.object(session_shell, "release_behind", return_value=behind):
                    self.assertEqual(session_shell.answer_delivery_wait("claude", "sid-a", state), want)
                    board = [{"kind": "message", "answer": "sent", "owner_state": "live", "harness": "claude",
                              "session_id": "sid-a", "answer_wait": "old-shell"}]
                    states = {} if state is None else {("claude", "sid-a"): state}
                    self.assertEqual(session_shell.mark_answer_waits(board, states)[0].get("answer_wait"),
                                     want or None)

    def test_fleet_marks_the_reason_from_each_sessions_own_state(self):
        # The collector reads the session's classified state (and its resumed ids) for the mark.
        from types import SimpleNamespace
        import session_shell
        from fleet.collectors import answer_wait_view
        for liveness, want in (("working", None), ("idle", "old-shell"), ("unknown", None)):
            with self.subTest(liveness=liveness), \
                    mock.patch.object(session_shell, "exact_binding", return_value=({"harness": "claude"}, "")), \
                    mock.patch.object(session_shell, "release_behind", return_value=True):
                board = {"items": [{"id": "S4:sent", "source": "S4", "kind": "message", "since": 900,
                                    "stale": "current", "harness": "claude", "session_id": "sid-old",
                                    "answer": "sent", "owner_state": "live"}],
                         "total": 0, "older": 0, "complete": True, "health": []}
                sessions = [SimpleNamespace(harness="claude", session_id="sid-new", session_aliases=["sid-old"],
                                            liveness=liveness)]
                view = answer_wait_view(board, sessions)
                self.assertEqual([item.get("answer_wait") for item in view["items"]], [want])

    def test_each_harness_takes_one_answer_once_through_the_existing_courier(self):
        from fixtures.message_questions import MessageQuestionFixture
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness), MessageQuestionFixture() as fixture:
                signal_, envelope = fixture.ask(harness)
                fixture.submit(envelope, "PRIVATE-ANSWER")
                calls, ref, row = fixture.courier(signal_)
                self.assertEqual(len(calls), 1, calls)
                self.assertIn("PRIVATE-ANSWER", calls[0])
                fixture.consume(signal_, calls[0])
                # Received once: the record is acked and the question applied, so no pass sends it again.
                self.assertEqual(fixture.record(signal_)["state"], "acked")
                import human_wait_state as waits
                self.assertEqual(waits.read_selected_request(
                    {"id": signal_["id"], "harness": harness, "session_id": signal_["session_id"]})["state"], "applied")


if __name__ == "__main__":
    unittest.main()
