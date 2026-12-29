"""A window whose person typed nothing takes a message as soon as it rests (12-23).

"it is judged so often when I have not typed": two windows kept 127 late messages of three days out
while their input boxes stood empty. A key of unknown effect (Ctrl-Q, Alt+letter), a Ctrl-S over an
empty box or a key an older host saw made the box "maybe a draft" until the person's own next prompt,
and a key that changed nothing (Backspace, Right) kept the window waiting for a repaint that never came.
A message loses nothing there that does not show: blanks go in with it and Claude gives a draft its
Ctrl-S put away back after it (measured on the real Claude 2.1.356), so it trusts the screen. Only
closing the window still asks what may stand there unseen. Real hosts in private PTYs with a synthetic
native (``fixtures.session_shell_rig``); no model, account or user pane is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import subprocess
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import session_shell  # noqa: E402
from fixtures.session_shell_rig import ROOT, SID, AnswerReachesIdleShellTest, ShellRig, _peer_module  # noqa: E402

ENTRY = ROOT / "utilities/session-shell/entry.py"
QUIET = 2.0   # host.cjs KEY_QUIET_MS
# What leaves the box empty on the screen, each key as a terminal sends it.
KEYS = {"a key of unknown effect": ["\x11"], "Alt+letter": ["\x1bq"], "a CSI u key": ["\x1b[99;5u"], "Ctrl+Backspace": ["\x1b[127;5u"], "Ctrl-S over an empty box": ["\x13"],
        "Right": ["\x1b[C"], "Backspace past the start": ["ab", "\x7f", "\x7f", "\x7f"]}


class EmptyLookingWindowTest(AnswerReachesIdleShellTest):
    def message(self, body):
        return _peer_module().prepare_peer_message(body, {"harness": "codex", "session_id": "synthetic-sender"},
                                                   {"harness": "claude", "session_id": SID}, defer=True)[1]

    def press(self, rig, keys):
        for key in keys:
            rig.type(key)
            time.sleep(0.08)
        time.sleep(QUIET + 0.6)   # a loaded host reads the last key late

    def test_a_message_goes_in_at_the_first_try_after_each_key(self):
        rig = ShellRig(self, ENTRY, "claude-keys").start()
        for number, (name, keys) in enumerate(KEYS.items()):
            with self.subTest(key=name):
                body = f"PEER-AFTER-KEY-{number}"
                self.press(rig, keys)
                result = session_shell.deliver_pending(self.message(body), "claude", SID)
                self.assertTrue(result.get("ok"), result)
                rig.wait(lambda: any(body in row["prompt"] for row in rig.prompts()), "the message never reached the native")
                rig.wait(rig.idle_empty, "the window never rested again")

    def test_a_window_at_rest_after_a_compact_or_a_usage_limit(self):
        # Claude calls no stop back after either: the two windows that kept the most messages had both.
        # With such a key too it goes in, and a text that shows is named, not a turn that is over.
        rig = ShellRig(self, ENTRY, "after-compact").start()
        for number, line in enumerate(("/compact", "limit")):
            for keys in ([], ["\x1bq", "\x1b[C"]):
                with self.subTest(after=line, keys=keys):
                    before, body = len(rig.local_commands()), f"PEER-AFTER-REST-{number}-{len(keys)}"
                    rig.type(line + "\r")
                    rig.wait(lambda: len(rig.local_commands()) > before, "the native never took it")
                    self.press(rig, keys)
                    result = session_shell.deliver_pending(self.message(body), "claude", SID)
                    self.assertTrue(result.get("ok"), result)
                    rig.wait(lambda: any(body in row["prompt"] for row in rig.prompts()), "the message never reached the native")
                    rig.wait(rig.idle_empty, "the window never rested again")
            with self.subTest(after=line, case="a text"):
                before = len(rig.local_commands())
                rig.type(line + "\r")
                rig.wait(lambda: len(rig.local_commands()) > before, "the native never took it")
                self.press(rig, ["x"])
                ref = self.message("PEER-HELD-" + str(number))
                self.assertEqual(session_shell.deliver_pending(ref, "claude", SID).get("hold"), "draft")
                self.press(rig, ["\x7f"])
                self.assertTrue(session_shell.deliver_pending(ref, "claude", SID).get("ok"))
                rig.wait(rig.idle_empty, "the window never rested again")

    def test_an_answer_the_person_picked_goes_in_after_such_a_key(self):
        # An answer is the runtime's own message (`producer_binding`): three of them waited two hours
        # for such a window while its panel said "answer sent". It takes the screen path in both.
        for harness, keys in (("claude", ["\x1bq", "\x13", "\x7f"]), ("opencode", ["\x11", "\x1b[C"])):
            with self.subTest(harness=harness):
                rig = ShellRig(self, ENTRY, "answer-" + harness, harness).start()
                signal_ = self.ask(harness)
                self.press(rig, keys)
                self.fleet_answer(signal_)
                self.courier()
                rig.wait(lambda: rig.prompts(), "the answer never reached the native")
                self.assertIn("PRIVATE-ANSWER", rig.prompts()[0]["prompt"])
                rig.wait(rig.idle_empty, "the window never rested again")
                self.courier(passes=2)
                states = self.states(signal_)
                self.assertEqual((states["delivery"]["state"], states["request_state"]), ("acked", "applied"), states)
                self.assertEqual(len(rig.prompts()), 1)
                rig.stop()

    def test_a_sent_answer_names_what_keeps_it_out(self):
        # Fleet's row for an answer still on its way: why, unless an older host said so (its `draft` may
        # be no text at all).
        ref = _peer_module().prepare_peer_message("PEER-HELD", {"harness": "codex", "session_id": "synthetic-sender"},
                                                  {"harness": "claude", "session_id": SID}, defer=True)[1]
        with mock.patch.object(session_shell, "exact_binding", return_value=({"sid": SID}, "")):
            for hold in ("draft", "input-unknown", "busy"):
                _peer_module().note_pending_hold(ref, hold, {"step": "status"})
                for behind, want in ((False, hold if hold != "busy" else ""), (True, "old-shell")):
                    with self.subTest(hold=hold, behind=behind), mock.patch.object(session_shell, "release_behind", return_value=behind):
                        self.assertEqual(session_shell.answer_delivery_wait("claude", SID, "idle"), want)

    def test_the_other_two_harnesses_read_the_same_boxes_empty(self):
        for harness in ("codex", "opencode"):
            rig = ShellRig(self, ENTRY, "keys-" + harness, harness).start()
            for name, keys in KEYS.items():
                with self.subTest(harness=harness, key=name):
                    self.press(rig, keys)
                    status = rig.status()
                    self.assertEqual((status.get("empty"), status.get("hold")), (True, ""), status)
            rig.stop()

    def test_a_draft_given_back_late_is_never_sent_with_a_message(self):
        # Ctrl-S brings back the person's own unsent text, and this native paints it only seconds later:
        # its old screen still shows an empty box. So too when a message's Enter gave it back once, and
        # whatever keys stood between that change nothing on the screen (after the last pair only its
        # "draft stashed" still tells).
        rig = ShellRig(self, ENTRY, "given-back", env={"ARI_NATIVE_BACK_LAG": "5"}).start()
        rig.type("MY-UNSENT-NOTE")
        rig.wait(lambda: "MY-UNSENT-NOTE" in rig.screen(), "the draft never painted")
        given_back = lambda: "MY-UNSENT-NOTE" in rig.screen() and "draft stashed" not in rig.screen()   # noqa: E731
        for name, keys in (("a message", None), ("nothing", []), ("Backspace", ["\x7f"]), ("Alt+letter, Enter", ["\x1bq", "\r"])):
            with self.subTest(between=name):
                rig.type("\x13")
                rig.wait(lambda: "draft stashed" in rig.screen(), "Ctrl-S never put the draft away")
                if keys is None:   # an empty-looking box: the message goes in, and Claude gives the draft back
                    time.sleep(QUIET + 0.2)
                    self.assertTrue(session_shell.deliver_pending(self.message("PEER-OVER-A-STASH"), "claude", SID).get("ok"))
                else:
                    self.press(rig, [*keys, "\x13"])
                    result = session_shell.deliver_pending(self.message("PEER-TOO-EARLY"), "claude", SID)
                    self.assertEqual(result.get("reason"), "not-idle-empty", result)
                rig.wait(given_back, "the draft never came back")
        self.assertFalse([row for row in rig.prompts() if "MY-UNSENT-NOTE" in row["prompt"]])

    def test_which_ctrl_s_gives_a_draft_back(self):
        # The keys alone, before the native painted any of them: `waits` is whether the last one has to be
        # painted first, `kept` whether a draft is still put away after it.
        code = r"""
const composerKeys=require(process.argv[1]);
console.log(JSON.stringify(JSON.parse(process.argv[2]).map(([keys,shown])=>{
  const composer=composerKeys(undefined,()=>shown);let waits=null;
  for(const key of keys)waits=key==='\r'?composer.enter():key.length>1?composer.escape(key,false):composer.byte(key.charCodeAt(0),false);
  return [waits,composer.seed().kept];
})));"""
        stash = ["a", "\x13"]
        rows = [(stash, False, [False, True])] + [([*stash, *between, "\x13"], False, [True, False]) for between in (
            [], ["\x7f"], ["\x15"], ["\x1b[127;5u"], ["x", "\x7f"], ["x", "\x7f", "\r"], ["\x7f", "\x13", "\x13"])]
        rows += [([*between, "\x13"], False, [False, kept]) for between, kept in (([], False), (["x", "\x7f"], False), (["\x1bq"], True))]
        rows += [(["\x13"], True, [True, False]), ([*stash, "\x1b[115;5u"], False, [True, False]), ([*stash, "\x1bq", "\x13"], False, [True, True])]
        rows += [([key], False, [waits, False]) for key, waits in (
            ("\x1b[A", True), ("\x12", True), ("\x1b[114;5u", True), ("\x1b[27;5;114~", True), ("\x1f", True), ("\x1b[45:95;6u", True),
            ("\x1b[127;5u", False), ("\x1b[99;5u", False))]
        answer = subprocess.run(["node", "-e", code, str(ROOT / "utilities/session-shell/composer-keys.cjs"),
                                 json.dumps([row[:2] for row in rows])], capture_output=True, text=True, timeout=30)
        self.assertEqual(answer.returncode, 0, answer.stderr)
        for (keys, shown, want), got in zip(rows, json.loads(answer.stdout), strict=True):
            with self.subTest(keys=keys, shown=shown):
                self.assertEqual(got, want)

    def test_a_text_that_shows_still_holds_the_window_after_the_same_keys(self):
        rig = ShellRig(self, ENTRY, "still-held").start()
        rig.type("x")
        rig.wait(lambda: "❯ x" in rig.screen(), "the draft never painted")
        self.press(rig, ["\x11", "\x1bq", "\x1b[C"])
        ref = self.message("PEER-NOT-OVER-ONE-LETTER")
        for _ in range(3):
            result = session_shell.deliver_pending(ref, "claude", SID)
            self.assertEqual(result.get("reason"), "not-idle-empty")
        self.assertEqual(rig.prompts(), [])
        self.assertIn("❯ x", rig.screen())


class HeldRecordTest(AnswerReachesIdleShellTest):
    def test_the_first_reason_stays_beside_the_last_one(self):
        # A message kept out by its input box for an hour read `busy`, for a turn began just before it went in.
        peer = _peer_module()
        ref = peer.prepare_peer_message("PEER-FIRST-REASON", {"harness": "codex", "session_id": "synthetic-sender"},
                                        {"harness": "claude", "session_id": SID}, defer=True)[1]
        held = lambda: (peer._read_pending(ref) or {}).get("held")   # noqa: E731
        peer.note_pending_hold(ref, "draft", {"step": "status", "saw": "touched - caret-row", "text": "never kept"})
        first = held()
        self.assertEqual({key: first[key] for key in first if key != "at"},
                         {"reason": "draft", "step": "status", "saw": "touched - caret-row"})
        for reason in ("unsettled", "busy"):
            peer.note_pending_hold(ref, reason, {"step": "status"})
            self.assertEqual((held()["reason"], held()["first"]), (reason, {"reason": "draft", "at": first["at"]}))

    def test_an_unread_box_is_not_said_to_hold_a_text(self):
        import peer_request
        row = {"state": "pending", "held": {"reason": "input-unknown"}}
        for language, text, cleared in (("English", "text stands", "cleared"), ("Korean", "글 있음", "지우면")):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                words = peer_request.hold_words(row)
            self.assertTrue(words)
            self.assertNotIn(text, words)
            self.assertNotIn(cleared, words)


if __name__ == "__main__":
    unittest.main()
