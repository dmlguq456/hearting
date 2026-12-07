#!/usr/bin/env python3
"""A watch the steward panel arms wakes its steward; a release the steward made is told once (12-07, panel piece E).

(가) The panel saves in its backend, a process with no harness session of its own, so `watch`'s `auto` finds no carrier
there and records `wake=none` for a Claude or OpenCode steward. That watch's receipt notice now rides the message courier,
as a Codex `queue` notice does: delivered at once into an idle, empty steward window, held while a person types there,
and the receipt it carries is acknowledged when the steward takes it. A watch the steward armed itself keeps its one
carrier (Claude's hook, Codex's queue, OpenCode's plugin), and one armed with `--wake none` written out stays quiet.
(나) A release (`unwatch`, a panel SAVE that unchecks, TURN OFF) is the steward's own act: its receipt stays, but the
steward is not woken or told by the watch; it has the command's output, or the panel's one notice.

Real `peer-steward` processes against a real native target (`_WatchMixin`: real observer and shared runner, a fake Herdr
nobody may call), the real hook for Claude, and the panel's real `_panel_steward`. Fixed by stand-ins: the steward's seat
proof and the Codex queue socket (present on both paths), the panel's list (read from the steward marker), and every
receiving end (`Shell`: each steward window's shell host and Codex's native queue, recorded; nothing reaches a window).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import signal
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

FIXTURE = sys.modules.get("peer_steward_test_fixture")
if FIXTURE is None:
    _FIXTURE_SPEC = importlib.util.spec_from_file_location(
        "peer_steward_test_fixture", Path(__file__).resolve().with_name("peer_steward.test.py"))
    FIXTURE = importlib.util.module_from_spec(_FIXTURE_SPEC)
    sys.modules[_FIXTURE_SPEC.name] = FIXTURE
    _FIXTURE_SPEC.loader.exec_module(FIXTURE)
_WatchMixin, peer_steward, _HERE = FIXTURE._WatchMixin, FIXTURE.peer_steward, FIXTURE._HERE
sys.modules.setdefault(peer_steward.__name__, peer_steward)
import session_shell  # noqa: E402

HOOK = _HERE.parent / "hooks" / "peer-steward-rewake.py"
STEWARD = {"claude": "steward-1", "codex": "019a0000-0000-7000-8000-0000000000cc", "opencode": "ses-oc-steward"}
HARNESSES = tuple(STEWARD)
TARGETS = (("claude", "sid-peer"), ("claude", "sid-peer2"))
PANEL = "steward-panel"
# `watch` run as the steward's own command, with the two facts fixed for both paths.
CLI = r"""
import importlib.util, json, sys
sys.path.insert(0, sys.argv[1])
spec = importlib.util.spec_from_file_location("ps", sys.argv[1] + "/peer-steward.py")
ps = importlib.util.module_from_spec(spec); spec.loader.exec_module(ps)
seat = json.loads(sys.argv[2])
ps._steward_seat = lambda harness, sid: seat
ps._codex_queue_present = lambda: True
sys.exit(ps.main(sys.argv[3:]))
"""


def seat(harness):
    return {"kind": "pane", "key": harness + "-seat-k", "pane": "%7@/tmp/hbt-x/s", "harness": harness, "project_key": ""}


def me(harness):
    return {"harness": harness, "session_id": STEWARD[harness]}


class Shell:
    """Each steward window's shell host and Codex's native queue, recorded. ``hold`` names why a window keeps a message
    (a person's ``draft``); an `inject` goes only into an idle, empty window, claiming the row as the host's backend does."""

    def __init__(self):
        self.hold, self.injected, self.queued = {}, [], []

    def binding(self, harness, sid):
        if harness == "codex" or sid != STEWARD.get(harness):  # only the steward's window is in a shell here
            return None, "attachment-unavailable"
        return {"harness": harness, "sid": sid, "host_pid": 1}, ""

    def control(self, binding, operation, **fields):
        hold = self.hold.get(binding["sid"], "")
        if operation == "status":
            return {"ok": True, "state": "idle", "empty": not hold, "hold": hold, "epoch": 3}
        if operation == "inject" and not hold:
            peer = peer_steward.peer_message
            row = peer._read_pending(fields["ref"])
            begun = peer.begin_pending_write(row, recipient={"harness": binding["harness"], "session_id": binding["sid"]},
                                             receipt="session-shell-inflight", claimant=fields["claim"])
            self.injected.append((binding["sid"], fields["ref"], peer.pasted_text(row)))
            return {"ok": begun is not None, "state": "transport-accepted"}
        return {"ok": False, "reason": "not-idle-empty", "not_started": True}

    def codex(self, ref, **_options):
        self.queued.append(ref)
        return {"status": "queued", "reason": "native-queue-accepted"}


class PanelWakeTest(_WatchMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.second = self.native_seat("sid-peer2", pane="w1:p8", status="working")
        self.ends = Shell()

    # -- the steward's two ways of arming and releasing ------------------------------------------------------------

    def steward_env(self, harness=None):
        """The steward's own command environment; ``None``: the panel backend's, which names no harness session."""
        env = self._env("held")
        env.pop("CLAUDE_CODE_SESSION_ID", None)
        if harness == "claude":
            env["CLAUDE_CODE_SESSION_ID"] = STEWARD["claude"]
        elif harness == "codex":
            env["CODEX_THREAD_ID"] = STEWARD["codex"]
        elif harness == "opencode":
            env.update(OPENCODE_SESSION_ID=STEWARD["opencode"], AGENT_STEWARD_WATCH_WAKE="opencode",
                       AGENT_PARENT_COMPLETION_CARRIER="opencode-turn:" + STEWARD["opencode"])
        return env

    def cli(self, harness, *argv):
        proc = subprocess.run([sys.executable, "-c", CLI, str(_HERE), json.dumps(seat(harness)), *argv],
                              capture_output=True, text=True, env=self.steward_env(harness), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def watch(self, harness, target=TARGETS[0], *extra):
        out = self.cli(harness, "watch", "%s:%s" % target, *extra)
        return out, self._fields(out.splitlines()[0])["watch_id"]

    def choices(self, harness, sid):
        """The panel's list, read from the steward marker the real commands write."""
        path = peer_steward.peer_message.steward_marker_path(harness, sid)
        marker = json.loads(path.read_text()) if path.exists() else {}
        held = {(entry.get("harness"), entry.get("session_id"))
                for entry in (marker.get("targets") or {}).values() if isinstance(entry, dict)}
        return {"steward": bool(marker) and peer_steward.peer_message.is_steward_marker(marker),
                "rows": [{"harness": h, "sid": s, "tag": None, "held": (h, s) in held} for h, s in TARGETS]}

    def panel(self, harness, request):
        """The real `_panel_steward` in the panel backend: its environment names no harness session."""
        steward = peer_steward
        with mock.patch.dict(os.environ, self.steward_env(None), clear=True), \
                mock.patch.dict(sys.modules, {"hearting_shell_peer_steward": steward}), \
                mock.patch.object(steward, "_current_session_identity", steward._current_session_identity), \
                mock.patch.object(steward, "_steward_seat", lambda h, s: seat(h)), \
                mock.patch.object(steward, "_codex_queue_present", lambda: True), \
                mock.patch.object(steward, "_from_name", lambda h, s: "steward"), \
                mock.patch.object(steward, "_prompt_codex_native_owner", lambda sid: None), \
                mock.patch.object(steward, "_prompt_codex_owner_conflict", lambda sid: False), \
                mock.patch.object(steward, "_herdr_prompt", side_effect=AssertionError("no window input")), \
                mock.patch.object(steward.peer_message, "deliver_pending_codex", side_effect=self.ends.codex), \
                mock.patch.object(session_shell, "exact_binding", side_effect=self.ends.binding), \
                mock.patch.object(session_shell, "control", side_effect=self.ends.control), \
                mock.patch.object(session_shell, "answer_attachment_current", lambda binding: True), \
                mock.patch("fleet.session_tags.assigned_tag", lambda h, s: None), \
                mock.patch("session_tidy.codex_pane_for_session", lambda *a, **k: None), \
                mock.patch("fleet.session_panel.steward_choices", self.choices):
            answer = session_shell._panel_steward({"harness": harness, "sid": STEWARD[harness]}, request)
        self.assertTrue(answer["ok"], answer)
        return answer

    def panel_watch(self, harness, target=TARGETS[0]):
        before = {path.stem for path in self._arm_records()}
        answer = self.panel(harness, {"step": "save", "changes": [{"harness": target[0], "sid": target[1], "want": True}]})
        self.assertEqual([r["ok"] for r in answer["results"]], [True], answer)
        (watch_id,) = {path.stem for path in self._arm_records()} - before
        return watch_id

    # -- what reached the steward ----------------------------------------------------------------------------------

    def arm(self, watch_id):
        return json.loads((self.watch_root / f"{watch_id}.json").read_text())

    def finish(self, watch_id, seat_=None):
        """The target turns idle; the observer writes the receipt, then its notice, then exits."""
        self._release(seat_)
        receipt = self._wait_for_receipt(watch_id)
        self._wait_for_watcher_exit(watch_id)
        return receipt

    def duties(self, watch_id):
        """The message courier's duties for this watch's receipt notice (0 or 1)."""
        ref = self.arm(watch_id).get("notice_transfer_ref")
        duty = ref and peer_steward.peer_obligations.ObligationStore().get("message-" + ref)
        return [duty] if duty else []

    def one_duty(self, watch_id):
        found = self.duties(watch_id)
        if len(found) != 1:
            log = self.watch_root / f"{watch_id}.log"
            self.fail(f"duties={found} arm={self.arm(watch_id)} "
                      f"log={log.read_text(errors='replace')[-3000:] if log.exists() else '-'}")
        return found[0]

    @staticmethod
    def proc_stat(pid):
        """``(state, parent pid, exit code)`` of a process this test spawned and has not reaped."""
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[0], int(fields[1]), int(fields[-1])

    def rows(self, harness, prefix):
        """Retained rows to the steward whose refs carry ``prefix`` (`peer-watch:` or the panel's `steward-panel`)."""
        return [row for row in peer_steward.peer_message._pending_rows(recipient=me(harness))
                if row.get("state") != "received" and any(str(ref).startswith(prefix) for ref in row.get("refs") or ())]

    def undelivered(self, harness):
        """`status --undelivered` as the steward: the receipts its prompt sweep or plugin would still carry."""
        with mock.patch.object(peer_steward, "_current_session_identity", lambda: (STEWARD[harness], harness)):
            return peer_steward.undelivered_watch_rows()

    def run_duty(self, duty):
        """One courier pass over the duty, with the steward window's shell host recorded."""
        store = peer_steward.peer_obligations.ObligationStore()
        with mock.patch.object(session_shell, "exact_binding", side_effect=self.ends.binding), \
                mock.patch.object(session_shell, "control", side_effect=self.ends.control), \
                mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", side_effect=self.ends.codex):
            peer_steward._resume_message_obligation(store.get(duty["id"]), store)

    def hook(self, watch_out):
        """The Claude steward's asyncRewake hook for the `watch` call that printed ``watch_out``."""
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": STEWARD["claude"],
                   "tool_input": {"command": "python3 utilities/peer-steward.py watch claude:sid-peer"},
                   "tool_response": {"stdout": watch_out}}
        return subprocess.Popen([sys.executable, str(HOOK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=self.steward_env("claude")), json.dumps(payload)

    def hook_result(self, started, timeout=60):
        proc, payload = started
        out, err = proc.communicate(payload, timeout=timeout)
        return proc.returncode, out, err

    # -- (가) one carrier for each way a watch is armed ------------------------------------------------------------

    def test_1_a_panel_watch_wakes_a_claude_or_opencode_steward_through_the_courier(self):
        for harness in ("claude", "opencode"):
            with self.subTest(harness):
                watch_id = self.panel_watch(harness)
                self.assertEqual({k: self.arm(watch_id).get(k) for k in ("wake", "wake_requested", "steward_seat")},
                                 {"wake": "none", "wake_requested": "auto", "steward_seat": seat(harness)})
                self.finish(watch_id)
                # One carrier: the courier's duty; the sweep (Claude's prompt, OpenCode's plugin) leaves it to that duty.
                duty = self.one_duty(watch_id)
                self.assertEqual(self.undelivered(harness), [])
                ref = duty["intent"]["ref"]
                # A person typing in the steward window: the notice waits, nothing is typed.
                self.ends.hold[STEWARD[harness]] = "draft"
                self.run_duty(duty)
                self.assertEqual([i for i in self.ends.injected if i[1] == ref], [])
                self.assertEqual(peer_steward.peer_message._read_pending(ref)["state"], "pending")
                # Idle and empty: delivered there and then, once.
                self.ends.hold.clear()
                self.run_duty(duty)
                (delivered,) = [i for i in self.ends.injected if i[1] == ref]
                self.assertIn(f"[peer-steward] watch_id={watch_id} state=idle", delivered[2])
                # Taken: the steward's receipt of it acknowledges the watch, so no sweep carries it again.
                peer_steward.peer_message.receive_peer_message(delivered[2], me(harness))
                self.assertEqual(peer_steward._status_entry(watch_id, self.arm(watch_id), self.watch_root)["state"], "acked")
                self.assertEqual((self.undelivered(harness), self.rows(harness, "peer-watch:")), ([], []))
                self._env("held")  # the target works again for the next watch

    def test_2_a_codex_steward_gets_one_queue_duty_from_either_path(self):
        for path in ("cli", "panel"):
            with self.subTest(path):
                watch_id = self.watch("codex")[1] if path == "cli" else self.panel_watch("codex")
                self.assertEqual(self.arm(watch_id)["wake"], "queue")
                self.finish(watch_id)
                self.assertEqual((len(self.duties(watch_id)), self.undelivered("codex")), (1, []))
                self._env("held")

    def test_3_a_watch_the_steward_armed_itself_keeps_its_one_carrier(self):
        # Claude: the hook wakes it (exit 2) and no courier duty is added.
        out, watch_id = self.watch("claude")
        self.assertIn("wake=hook", out)
        started = self.hook(out)
        self.finish(watch_id)
        code, stdout, stderr = self.hook_result(started)
        self.assertEqual(code, 2, (stdout, stderr))
        self.assertIn(f"watch_id={watch_id} state=idle", stderr)
        self.assertEqual((self.duties(watch_id), self.undelivered("claude"), self.rows("claude", "peer-watch:")), ([], [], []))
        # OpenCode: no notice row, so the plugin's sweep carries the receipt; no courier duty.
        self._env("held")
        out, watch_id = self.watch("opencode")
        self.assertIn("wake=opencode", out)
        self.finish(watch_id)
        self.assertIsNone(self.arm(watch_id).get("notice_transfer_ref"))
        self.assertEqual([row["watch_id"] for row in self.undelivered("opencode")], [watch_id])

    def test_4_a_watch_armed_with_wake_none_written_out_stays_quiet(self):
        out, watch_id = self.watch("claude", TARGETS[0], "--wake", "none")
        self.assertIn("wake=none", out)
        self.finish(watch_id)
        self.assertEqual(self.duties(watch_id), [])
        # Its notice waits for the steward's next prompt, as before.
        self.assertEqual(len(self.rows("claude", "peer-watch:")), 1)

    # -- (나) a release is told once -------------------------------------------------------------------------------

    def assert_released_quietly(self, harness, watch_ids, panel_notices):
        for watch_id in watch_ids:
            self.assertEqual(self._wait_for_receipt(watch_id)["state"], "released")
            self._wait_for_watcher_exit(watch_id)
            self.assertEqual(self.duties(watch_id), [])
        self.assertEqual((self.undelivered(harness), self.rows(harness, "peer-watch:")), ([], []))
        self.assertEqual(len(self.rows(harness, PANEL)), panel_notices)

    def test_5_unwatch_leaves_the_receipt_and_tells_the_steward_nothing_more(self):
        for harness in HARNESSES:
            with self.subTest(harness):
                out, watch_id = self.watch(harness)
                started = self.hook(out) if harness == "claude" else None
                self._wait_for_lock(watch_id)
                released = self.cli(harness, "unwatch", "claude:sid-peer")
                self.assertIn("steward-target=released harness=claude session_id=sid-peer watches=1", released)
                self.assert_released_quietly(harness, [watch_id], 0)
                if started:
                    self.assertEqual(self.hook_result(started), (0, "", ""))

    def test_6_a_panel_release_tells_the_steward_once(self):
        # The steward's popup is open while it saves (`form`): the panel's notice to it waits there.
        for harness in HARNESSES:
            self.ends.hold[STEWARD[harness]] = "form"
        for harness in HARNESSES:
            with self.subTest(harness, step="save"):
                out, watch_id = self.watch(harness)
                started = self.hook(out) if harness == "claude" else None
                self._wait_for_lock(watch_id)
                answer = self.panel(harness, {"step": "save", "changes": [
                    {"harness": "claude", "sid": "sid-peer", "want": False}]})
                self.assertEqual([r["ok"] for r in answer["results"]], [True], answer)
                self.assert_released_quietly(harness, [watch_id], 1)
                if started:
                    self.assertEqual(self.hook_result(started), (0, "", ""))
            with self.subTest(harness, step="off"):
                for row in self.rows(harness, PANEL):  # the save's notice, taken
                    with peer_steward.peer_message.pending_lock(row["ref"]):
                        peer_steward.peer_message._save_pending(dict(row, state="received", text=None))
                armed = [self.watch(harness, target) for target in TARGETS]
                started = [self.hook(out) for out, _watch_id in armed if harness == "claude"]
                for _out, watch_id in armed:
                    self._wait_for_lock(watch_id)
                answer = self.panel(harness, {"step": "off"})
                self.assertFalse(answer["steward"], answer)
                self.assert_released_quietly(harness, [watch_id for _out, watch_id in armed], 1)
                self.assertEqual([self.hook_result(one) for one in started], [(0, "", "")] * len(started))

    # -- every other end still reaches the steward -----------------------------------------------------------------

    def test_7_an_end_that_is_not_a_release_still_wakes_the_steward(self):
        # (Idle is test 1 and 3.) The same end request a timeout, a lost pane or a retire leaves for the observer.
        for reason, state in (("watch-deadline", "timeout"), ("pane-exited", "pane-exited"),
                              ("completed-retire", "pane-exited")):
            with self.subTest(reason, path="hook"):
                out, watch_id = self.watch("claude")
                started = self.hook(out)
                self._wait_for_lock(watch_id)
                with mock.patch.dict(os.environ, self.steward_env("claude"), clear=True):
                    self.assertTrue(peer_steward.settle_steward_exited_watch(watch_id, reason=reason))
                self.assertEqual(self._wait_for_receipt(watch_id)["state"], state)
                code, _stdout, stderr = self.hook_result(started)
                self.assertEqual(code, 2, stderr)
                self.assertIn(f"watch_id={watch_id} state={state}", stderr)
            with self.subTest(reason, path="panel"):
                watch_id = self.panel_watch("opencode")
                self._wait_for_lock(watch_id)
                with mock.patch.dict(os.environ, self.steward_env(None), clear=True):
                    self.assertTrue(peer_steward.settle_steward_exited_watch(watch_id, reason=reason))
                self.assertEqual(self._wait_for_receipt(watch_id)["state"], state)
                self._wait_for_watcher_exit(watch_id)
                duty = self.one_duty(watch_id)
                self.assertIn(f"watch_id={watch_id} state={state}",
                              peer_steward.peer_message._read_pending(duty["intent"]["ref"])["text"])

    def test_8_a_late_wake_does_not_cost_the_notice(self):
        """The runner signals an observer for each change it publishes. One that came while the observer finished used to
        end it (SIGUSR1's default action was back), after its receipt and before its notice: no carrier but the next turn."""
        watch_id = self.panel_watch("claude")  # spawned in this process: its pid stays this test's until reaped
        pid = self.arm(watch_id)["watcher"]["pid"]
        self.assertEqual(self.proc_stat(pid)[1], os.getpid())
        self._release()
        deadline = time.monotonic() + 30
        while self.proc_stat(pid)[0] != "Z":
            self.assertLess(time.monotonic(), deadline, "the observer never finished")
            os.kill(pid, signal.SIGUSR1)
            time.sleep(0.001)
        self.assertEqual((self._wait_for_receipt(watch_id)["state"], self.proc_stat(pid)[2]), ("idle", 0))
        self.one_duty(watch_id)


if __name__ == "__main__":
    unittest.main()
