"""A message reaches an idle shell window after the person ran a local command there.

A local command (`/model`) opens a menu and closes it again without starting a turn: the native
took the keys, but no prompt callback follows them. The window is idle and its composer is empty
once the menu is gone; a message sent to it is delivered at a courier pass that comes once the keys
have been quiet for two seconds (host.cjs ``KEY_QUIET_MS``), and a draft the person left in the
composer is still never typed over. Nothing the person is doing is typed into: an Enter whose turn
has not called back yet and a slow native's old screen prove nothing, and an OpenCode window (whose
dialogs leave its composer reading empty) waits for the next submitted turn. A real host runs in a
private PTY with a synthetic native (``fixtures.session_shell_rig``); no model, account or user pane
is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
from fixtures.session_shell_rig import (  # noqa: E402
    ROOT, SID, AnswerReachesIdleShellTest, ShellRig, _peer_module)

ENTRY = ROOT / "utilities/session-shell/entry.py"
MENU_CLOSED = {"\r": "MODEL_CHOSEN", "\x1b": "MENU_DISMISSED"}
# host.cjs KEY_QUIET_MS: how long keys without a turn must be quiet before a screen settles them.
QUIET = 2.0


class LocalCommandDeliveryTest(AnswerReachesIdleShellTest):
    def codex_model_window(self, startup, turn, *, name="codex-model", timestamp="now", size=(30, 130), **env):
        home = self.case / name
        home.mkdir()
        rollout = home / "sessions" / f"rollout-fixture-{SID}.jsonl"
        rollout.parent.mkdir()
        self.append_codex_turn(rollout, turn, "low", timestamp=timestamp)
        rig = ShellRig(self, ENTRY, name, "codex", size=size, env={
            "ARI_CODEX_MODEL": startup, "CODEX_HOME": str(home), **env,
        }).start(idle=False)
        return rig, rollout

    @staticmethod
    def append_codex_turn(rollout, model, effort, *, timestamp="now"):
        from datetime import datetime, timezone
        row = {"type": "turn_context", "payload": {"model": model, "effort": effort}}
        if timestamp is not None:
            row["timestamp"] = datetime.now(timezone.utc).isoformat() if timestamp == "now" else timestamp
        with rollout.open("a") as stream:
            stream.write(json.dumps(row) + "\n")

    @staticmethod
    def append_codex_count(rollout):
        with rollout.open("a") as stream:
            stream.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": {"total_tokens": 82000}, "model_context_window": 112000}}}) + "\n")

    def expect_codex_model(self, rig, model, effort, context=None, panel=True):
        feed = Path(rig.current_binding()["socket"]).with_name("native-display.json")
        values = {}

        def painted():
            nonlocal values
            try:
                values = json.loads(feed.read_bytes())["values"]
            except (OSError, ValueError):
                return False
            if (values.get("model"), values.get("effort")) != (model, effort):
                return False
            if context is not None and values.get("context_percent") != context:
                return False
            return not panel or any("MODEL" in row and model in row and effort in row for row in rig.screen().splitlines())

        try:
            rig.wait(painted, f"the native display did not show {model} {effort}", timeout=8)
        except AssertionError as error:
            row = next((line for line in rig.screen().splitlines() if "MODEL" in line), "")
            self.fail(f"{error} with context {context}, feed {values!r}, row {row!r}")

    def codex_choose(self, rig, command="/model", key="\r", outcome="MODEL_CHOSEN"):
        rig.type(command + "\r")
        rig.wait(lambda: command in rig.local_commands(), "the local menu never opened")
        rig.wait_for(b"esc back", "the native picker did not paint")
        rig.type(key)
        rig.wait(lambda: outcome in rig.local_commands(), "the local menu never closed")

    def test_codex_turn_context_beats_a_model_from_session_start(self):
        rig, _rollout = self.codex_model_window("gpt-start", "gpt-a")
        self.expect_codex_model(rig, "gpt-a", "low")

    def test_codex_selection_paints_before_the_next_turn_with_an_id_only_footer(self):
        rig, rollout = self.codex_model_window("gpt-a", "gpt-a",
            ARI_CODEX_CHOICE_NOTICE="• Model changed to gpt-b high\n  for this session only")
        self.expect_codex_model(rig, "gpt-a", "low")
        before = rollout.read_bytes()
        self.codex_choose(rig)
        self.expect_codex_model(rig, "gpt-b", "high")
        self.assertEqual(rollout.read_bytes(), before)
        self.assertEqual(rig.prompts(), [])
        # A newer file mtime and refreshed context still carry the old turn's model.
        self.append_codex_count(rollout)
        self.expect_codex_model(rig, "gpt-b", "high", context=70)
        self.append_codex_turn(rollout, "gpt-a", "xhigh")
        self.expect_codex_model(rig, "gpt-a", "xhigh")

    def test_codex_picker_chunk_respects_key_order(self):
        # Backspace on the empty composer leaves the notice eligible for parsing,
        # so the extra key must invalidate the input evidence on its own.
        for name, keys, expected in (("arrow-enter", "\x1b[B\r", "gpt-b"),
                                     ("ss3-enter", "\x1bOB\r", "gpt-b"),
                                     ("enter-extra", "\r\x7f", "gpt-a")):
            with self.subTest(scene=name):
                rig, _rollout = self.codex_model_window("gpt-a", "gpt-a", name=name)
                try:
                    self.expect_codex_model(rig, "gpt-a", "low")
                    self.codex_choose(rig, key=keys)
                    rig.wait_for(b"Model changed to gpt-b high", "notice did not paint")
                    self.expect_codex_model(rig, expected, "high" if expected == "gpt-b" else "low")
                    self.assertEqual(rig.prompts(), [])
                finally:
                    rig.stop()

    def test_codex_undated_turn_cannot_take_back_a_local_selection(self):
        for name, timestamp, key in (("missing", None, "\r"), ("invalid", "not-a-date", "s")):
            with self.subTest(timestamp=name):
                rig, rollout = self.codex_model_window("gpt-start", "gpt-a", name=name, timestamp=timestamp)
                try:
                    # A real rollout still supersedes the timing-free SessionStart fallback.
                    self.expect_codex_model(rig, "gpt-a", "low")
                    self.codex_choose(rig, key=key)
                    self.expect_codex_model(rig, "gpt-b", "high")
                    self.append_codex_count(rollout)
                    # Exercise the next projection without submitting a turn.
                    self.assertTrue(rig.session_shell.control(rig.current_binding(), "panel", expanded=True)["ok"])
                    self.expect_codex_model(rig, "gpt-b", "high", context=70)
                    self.append_codex_turn(rollout, "gpt-c", "xhigh")
                    self.expect_codex_model(rig, "gpt-c", "xhigh")
                finally:
                    rig.stop()

    def test_codex_only_takes_model_notices_after_a_proven_picker_action(self):
        cases = (
            ("other-command", "/status", "\r", "MODEL_CHOSEN", b"gpt-b high", {}, (30, 130)),
            ("cancel-alert", "/model", "\x1b", "MENU_DISMISSED", b"Plan mode.",
             {"ARI_CODEX_CANCEL_NOTICE": "1"}, (30, 130)),
            ("body", None, None, None, b"gpt-b high", {"ARI_CODEX_BODY_REPLY": "1"}, (30, 130)),
            ("click-body", None, None, None, b"gpt-b high",
             {"ARI_CODEX_CLICK_REPLY": "1", "ARI_NATIVE_MOUSE": "1"}, (30, 130)),
            ("wrapped", "/model", "\r", "MODEL_CHOSEN", b"session only",
             {"ARI_CODEX_CHOICE_NOTICE": "• Model changed to gpt-b high\n  standard for this\n  session only"}, (30, 48)),
            ("message-changed", "/model", "\r", "MODEL_CHOSEN", b"Model switched",
             {"ARI_CODEX_CHOICE_NOTICE": "• Model switched to gpt-b high"}, (30, 130)),
        )
        for name, command, key, outcome, visible, env, size in cases:
            with self.subTest(scene=name):
                rig, rollout = self.codex_model_window("gpt-a", "gpt-a", name=name, size=size, **env)
                try:
                    self.expect_codex_model(rig, "gpt-a", "low", panel=size[1] >= 100)
                    if command:
                        self.codex_choose(rig, command, key, outcome)
                    elif name == "body":
                        rig.type("quote a model notice\r")
                    else:
                        rig.type("\x1b[<0;4;4M\x1b[<0;4;4m")
                    rig.wait_for(visible, "the synthetic notice did not paint")
                    self.append_codex_count(rollout)
                    self.expect_codex_model(rig, "gpt-a", "low", context=70, panel=size[1] >= 100)
                finally:
                    rig.stop()

    def after_local_command(self, harness, close, *, name):
        rig = ShellRig(self, ENTRY, name, harness).start()
        command = "/models" if harness == "opencode" else "/model"
        rig.type(command + "\r")
        rig.wait(lambda: command in rig.local_commands(), "the local command's menu never opened")
        self.closed_at = time.monotonic()
        rig.type(close)
        rig.wait(lambda: MENU_CLOSED[close] in rig.local_commands(), "the menu never closed")
        # No turn ran: the native's own prompt hooks never fired for the local command.
        self.assertEqual(rig.prompts(), [])
        rig.wait(lambda: rig.status().get("state") == "idle", "the window is not idle after the menu")
        return rig

    def send(self, harness, body):
        """A peer message to the window, sealed the way `peer-steward prompt` seals it."""
        peer = _peer_module()
        _text, ref = peer.prepare_peer_message(body, {"harness": "codex", "session_id": "synthetic-sender"},
                                               {"harness": harness, "session_id": SID}, defer=True)
        return ref

    def deliver(self, harness, ref, passes=4):
        """The runner's retry: one `deliver_pending` per pass, as the message duty runs it."""
        import session_shell
        results = []
        for _ in range(passes):
            results.append(session_shell.deliver_pending(ref, harness, SID))
            if results[-1].get("ok"):
                self.delivered_at = time.monotonic()
                break
            time.sleep(0.5)
        return results

    def within_quiet(self, harness, ref, since, seconds):
        """Courier passes while the keys typed at ``since`` are younger than ``seconds`` (at least one)."""
        import session_shell
        results = []
        while not results or time.monotonic() - since < seconds:
            results.append(session_shell.deliver_pending(ref, harness, SID))
            time.sleep(0.1)
        return results

    def pending_state(self, ref):
        return (_peer_module()._read_pending(ref) or {}).get("state")

    def takes_it(self, harness, close, name):
        rig = self.after_local_command(harness, close, name=name)
        ref = self.send(harness, "PEER-AFTER-LOCAL-COMMAND")
        results = self.deliver(harness, ref, passes=12)
        self.assertTrue(results[-1].get("ok"), [result.get("reason") for result in results])
        # Taken at a pass that came once the keys had been quiet; every pass before it waited.
        self.assertGreaterEqual(self.delivered_at - self.closed_at, QUIET)
        self.assertEqual({result.get("reason") for result in results[:-1]} - {"not-idle-empty"}, set())
        rig.wait(lambda: rig.prompts(), "the message never reached the native")
        self.assertIn("PEER-AFTER-LOCAL-COMMAND", rig.prompts()[0]["prompt"])
        rig.wait(lambda: (_peer_module()._read_pending(ref) or {}).get("state") == "received",
                 "the native's own receiver never recorded the message")
        # Taken once: a later pass finds it already received and sends nothing.
        self.assertFalse(self.deliver(harness, ref, passes=1)[-1].get("ok") and len(rig.prompts()) > 1)
        self.assertEqual(len(rig.prompts()), 1)

    def test_claude_takes_a_message_after_a_model_menu_was_chosen(self):
        self.takes_it("claude", "\r", "claude-chosen")

    def test_claude_takes_a_message_after_a_model_menu_was_dismissed_with_esc(self):
        self.takes_it("claude", "\x1b", "claude-esc")

    def test_opencode_keeps_a_message_for_the_next_prompt_after_a_local_command(self):
        # OpenCode peer rows are never injected into its screen: the shell carrier
        # leaves the row pending for the plugin callback, before and after the
        # person's own next prompt. Only that prompt reaches the native here.
        rig = self.after_local_command("opencode", "\r", name="opencode-chosen")
        ref = self.send("opencode", "PEER-AFTER-LOCAL-COMMAND")
        time.sleep(QUIET + 0.3)
        results = self.deliver("opencode", ref, passes=3)
        self.assertEqual([result.get("reason") for result in results], ["awaiting-native-callback"] * 3)
        self.assertEqual([result.get("not_started") for result in results], [True] * 3)
        self.assertEqual(rig.prompts(), [])
        rig.type("hello\r")
        rig.wait(lambda: rig.prompts(), "the person's prompt never ran")
        rig.wait(rig.idle_empty, "the window did not return to idle after the person's prompt")
        results = self.deliver("opencode", ref)
        self.assertEqual([result.get("reason") for result in results], ["awaiting-native-callback"] * len(results))
        self.assertFalse(results[-1].get("ok"))
        self.assertEqual([row["prompt"] for row in rig.prompts()], ["hello"])
        self.assertEqual(self.pending_state(ref), "pending")

    def test_an_open_opencode_dialog_is_never_typed_into(self):
        # The real OpenCode 2.0.32 model dialog (fixtures/opencode-2.0.32-dialogs) over a session, in
        # a tall and a low window: its composer stays visible below it and reads empty.
        for screen, size in (("models-120x50.txt", (56, 150)), ("models-120x24.txt", (30, 150))):
            with self.subTest(screen=screen):
                rig = ShellRig(self, ENTRY, "dialog-%d" % size[0], "opencode",
                               env={"ARI_DIALOG_SCREEN": screen}, size=size)
                self.addCleanup(rig.stop)
                rig.start()
                rig.type("/models\r")
                rig.wait(lambda: "/models" in rig.local_commands(), "the dialog never opened")
                rig.wait(lambda: "Select model" in rig.screen() and "Search" in rig.screen(),
                         "the real dialog never painted")
                ref = self.send("opencode", "PEER-NOT-INTO-A-DIALOG-%d" % size[0])
                time.sleep(QUIET + 0.3)
                self.assertEqual(rig.status().get("state"), "idle")
                results = self.deliver("opencode", ref, passes=3)
                self.assertEqual([result.get("reason") for result in results], ["awaiting-native-callback"] * 3)
                # Nothing reached the dialog: no model was chosen by a pasted Enter, no prompt ran.
                self.assertEqual(rig.local_commands(), ["/models"])
                self.assertEqual(rig.prompts(), [])
                self.assertEqual(self.pending_state(ref), "pending")
                rig.stop()

    def test_codex_left_stays_in_empty_chat_but_edits_drafts_and_navigates_menus(self):
        rig = ShellRig(self, ENTRY, "codex-left", "codex", env={"ARI_CODEX_AGENTS": "1"}).start()

        def keys():
            return bytes.fromhex("".join(n.get("keys", "") for n in rig.notes()))

        # In this source checkout the right end reads "hearting" without
        # a release number. The left end is the rig's working directory.
        def footer():
            screen = rig.screen()
            return screen if "? for shortcuts" in screen and any(
                "/project" in row and "hearting" in row for row in screen.splitlines()) else None

        screen = rig.wait(footer, "missing folder or Hearting footer")
        self.assertNotIn("← for agents", screen)
        self.assertNotIn(SID, screen)
        left = "\x1b[D"
        rig.type(left + "\x1bOD" + "\x1b[1;1D" + "sampledraft")
        rig.wait(lambda: "sampledraft" in rig.screen(), "draft never reached Codex")
        self.assertEqual(keys().split(b"warm\r")[-1], b"sampledraft")
        rig.type(left + "\x1b[1;5D" + "\r")
        rig.wait_for(b"DONE_PROMPT_1", "draft was not submitted")
        self.assertIn(b"sampledraft\x1b[D\x1b[1;5D\r", keys())
        rig.type("/agents\r")
        rig.wait_for(b"Select model", "the synthetic local command menu never opened")
        rig.type(left + "\r")
        rig.wait(lambda: "MODEL_CHOSEN" in rig.local_commands(), "menu did not take Enter")
        self.assertIn(b"/agents\r\x1b[D\r", keys())

    def test_codex_start_gate_reads_the_same_idle_empty_window(self):
        # Codex takes messages from its own queue; the shell's reading only gates whether an
        # interrupted thread may start (`_codex_shell_start_gate`). It is the same reading.
        import importlib.util
        rig = self.after_local_command("codex", "\r", name="codex-chosen")
        spec = importlib.util.spec_from_file_location("lc_steward", ROOT / "utilities/peer-steward.py")
        steward = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = steward
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(steward)
        rig.wait(lambda: steward._codex_shell_start_gate(rig.current_binding()),
                 "the Codex window's idle, empty composer never opened its start gate")

    def test_a_draft_typed_after_the_local_command_is_still_never_typed_over(self):
        rig = self.after_local_command("claude", "\r", name="claude-draft")
        rig.type("half typed")
        rig.wait_for(b"half typed", "the draft never painted")
        ref = self.send("claude", "PEER-NOT-OVER-A-DRAFT")
        results = self.deliver("claude", ref, passes=3)
        self.assertEqual([result.get("reason") for result in results], ["not-idle-empty"] * 3)
        self.assertEqual(rig.prompts(), [])
        self.assertEqual((_peer_module()._read_pending(ref) or {}).get("state"), "pending")

    def test_keys_the_native_has_not_painted_yet_are_still_unproven(self):
        # A native that took a key that may have typed but has not painted since: the old screen proves
        # nothing, however long the keys have been quiet. (A key that cannot type, such as a cursor key,
        # owes no repaint: session_shell_held_idle.test.py.)
        rig = ShellRig(self, ENTRY, "unpainted").start()
        rig.type("\x1b[13;2u")   # Shift+Enter in CSI u form, which the synthetic native neither echoes nor repaints
        time.sleep(QUIET + 0.3)
        self.assertFalse(rig.status().get("empty"))

    def test_an_enter_whose_turn_has_not_called_back_yet_is_no_proof(self):
        # The person's Enter empties the composer before the turn's prompt callback comes (the
        # native runs its hooks first): a pass in that gap waits, and that prompt's own hooks hand
        # the message over, once.
        gate = self.case / "gate-slow"
        rig = ShellRig(self, ENTRY, "slow", env={"ARI_NATIVE_MODE": "slow", "ARI_NATIVE_GATE": str(gate)}).start()
        ref = self.send("claude", "PEER-IN-GAP")
        typed = time.monotonic()
        rig.type("slow1\r")
        results = self.within_quiet("claude", ref, typed, QUIET - 1.0)
        rig.wait(lambda: "slow1" in [row.get("taken") for row in rig.notes()], "the native never took the Enter")
        self.assertEqual({result.get("reason") for result in results}, {"not-idle-empty"})
        self.assertEqual(self.pending_state(ref), "pending")
        gate.touch()
        rig.wait(lambda: rig.prompts(), "the person's prompt never ran")
        rig.wait(rig.idle_empty, "the window did not return to idle after the person's prompt")
        self.assertEqual([row["prompt"] for row in rig.prompts()], ["slow1"])
        self.assertIn("PEER-IN-GAP", rig.prompts()[0]["context"])
        self.assertFalse(self.deliver("claude", ref, passes=2)[-1].get("ok"))
        self.assertEqual(len(rig.prompts()), 1)

    def test_a_slow_natives_old_screen_before_the_key_is_no_proof(self):
        # The native repaints its old (empty) screen at once and paints the person's key a second and a
        # half later: neither that old screen nor the draft that follows lets the message in.
        rig = ShellRig(self, ENTRY, "lag", env={"ARI_NATIVE_MODE": "lag", "ARI_NATIVE_LAG": "1.5"}).start()
        ref = self.send("claude", "PEER-OVER-A-LAGGING-KEY")
        typed = time.monotonic()
        rig.type("L")
        results = self.within_quiet("claude", ref, typed, QUIET - 1.0)
        rig.wait(lambda: "\u276f L" in rig.screen(), "the lagging key never painted")
        time.sleep(max(0.0, QUIET + 0.3 - (time.monotonic() - typed)))
        results += self.deliver("claude", ref, passes=2)
        self.assertEqual({result.get("reason") for result in results}, {"not-idle-empty"})
        self.assertEqual(rig.prompts(), [])
        self.assertEqual(self.pending_state(ref), "pending")


if __name__ == "__main__":
    unittest.main()
