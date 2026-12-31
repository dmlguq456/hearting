#!/usr/bin/env python3
"""A target the steward panel takes is listed under the seat that steward proves for its own `watch` (12-07, piece E).

The panel saves in its backend, a process with no harness session of its own that descends from the shell host, not from
the steward's TUI, so the steward's own pane proof refused it. It proves the seat from the window binding it checked, as
that TUI. Real processes make the session-shell attachment: this test process is its PTY owner (broker), one child its host
and one its native TUI (a process named as the harness's TUI, as the readers know one; Claude's with its own session
record). Only the terminal's answer about the window is synthetic (`_pane_process_info`: the broker leads the pane's
foreground)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location("peer_steward_test_fixture", Path(__file__).with_name("peer_steward.test.py"))
FIXTURE = sys.modules.setdefault(_SPEC.name, importlib.util.module_from_spec(_SPEC))
if not hasattr(FIXTURE, "_WatchMixin"):
    _SPEC.loader.exec_module(FIXTURE)
peer_steward = FIXTURE.peer_steward

import pane_ownership  # noqa: E402
import session_shell  # noqa: E402

REAL_PANE_PROOF = pane_ownership.verified_pane
STEWARD = {"claude": "steward-1", "codex": "019a0000-0000-7000-8000-0000000000cc", "opencode": "ses-oc-steward"}
TARGETS = (("claude", "sid-peer"), ("claude", "sid-peer2"))


class PanelSeatTest(FIXTURE._WatchMixin, unittest.TestCase):
    PANE = "w1:p7"
    # Herdr exports its socket with the pane id: the seat key carries that endpoint.
    WINDOW = {"HERDR_PANE_ID": PANE, "HERDR_SOCKET_PATH": "/tmp/hbt-x/herdr.sock"}

    def setUp(self):
        super().setUp()
        self.native_seat("sid-peer2", pane="w1:p8")
        proof = mock.patch.object(pane_ownership, "verified_pane", REAL_PANE_PROOF)
        proof.start()
        self.addCleanup(proof.stop)
        self.po = pane_ownership
        self.broker = session_shell.process(os.getpid())
        self.host = self.spawn("sleep")
        claude = self.native_seat(STEWARD["claude"], pane=self.PANE)
        self.natives = {"claude": session_shell.process(claude.pid), "codex": self.spawn("codex"),
                        "opencode": self.spawn("opencode")}
        self.bindings = {harness: self.publish(harness) for harness in STEWARD}
        self.info = {"pane_id": self.PANE, "foreground_process_group_id": self.broker["pid"],
                     "foreground_processes": [{"pid": self.broker["pid"]}, {"pid": self.host["pid"]}]}
        window = mock.patch.object(pane_ownership, "_pane_process_info",
                                   side_effect=lambda pane, **_kw: self.info if pane == self.PANE else None)
        window.start()
        self.addCleanup(window.stop)

    def steward_env(self, harness=None):
        """The steward's own command environment; ``None``: the panel backend's, which names no harness session."""
        env = self._env()
        env.pop("CLAUDE_CODE_SESSION_ID", None)
        name = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID", "opencode": "OPENCODE_SESSION_ID"}.get(harness)
        return {**env, **self.WINDOW, **({name: STEWARD[harness]} if name else {})}

    def spawn(self, name):
        """A child of this test process named ``name`` (its own pid, stopped by this test)."""
        env = {key: value for key, value in os.environ.items() if not key.startswith(("AGENT_", "HERDR_", "TMUX"))}
        proc = subprocess.Popen([name, "3600"], executable="/bin/sleep", env={**env, **self.WINDOW},
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait(timeout=5)))
        deadline = time.monotonic() + 5
        while Path(f"/proc/{proc.pid}/cmdline").read_bytes().split(b"\0")[0] != name.encode():
            self.assertLess(time.monotonic(), deadline, f"{name} never started")
            time.sleep(0.01)
        return session_shell.process(proc.pid)

    def publish(self, harness):
        native = self.natives[harness]
        value = {"schema": session_shell.SCHEMA, "harness": harness, "sid": STEWARD[harness], "incarnation": "a" * 32,
                 "socket": "/tmp/hbt-x/native.sock", "host_pid": self.host["pid"], "host_start": self.host["start"],
                 "native_pid": native["pid"], "native_start": native["start"],
                 "broker_pid": self.broker["pid"], "broker_start": self.broker["start"]}
        path = session_shell.binding_path(harness, value["host_pid"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        self.addCleanup(path.unlink, True)
        self.assertTrue(session_shell.valid_binding(value))
        return value

    def marker(self, harness):
        path = peer_steward.peer_message.steward_marker_path(harness, STEWARD[harness])
        return json.loads(path.read_text()) if path.exists() else {}

    def choices(self, harness, sid, _screen=None):
        """The panel's list, read from the steward marker the real commands write."""
        marker = self.marker(harness)
        held = {(entry.get("harness"), entry.get("session_id")) for entry in (marker.get("targets") or {}).values()}
        return {"steward": peer_steward.peer_message.is_steward_marker(marker),
                "rows": [{"harness": h, "sid": s, "tag": None, "held": (h, s) in held} for h, s in TARGETS]}

    def panel_takes(self, harness, target=TARGETS[0]):
        """The real `_panel_steward` in the panel backend; the steward's marker after it."""
        steward = peer_steward
        with mock.patch.dict(os.environ, self.steward_env(), clear=True), \
                mock.patch.dict(sys.modules, {"hearting_shell_peer_steward": steward}), \
                mock.patch.object(steward, "_current_session_identity", steward._current_session_identity), \
                mock.patch.object(steward, "_from_name", lambda h, s: "steward"), \
                mock.patch.object(steward, "_ensure_steward_runner"), \
                mock.patch.object(session_shell, "_steward_notices", return_value=False), \
                mock.patch.object(session_shell, "answer_attachment_current", lambda binding: True), \
                mock.patch("session_tidy.codex_pane_for_session", lambda *a, **k: None), \
                mock.patch("fleet.session_panel.steward_choices", self.choices):
            answer = session_shell._panel_steward(dict(self.bindings[harness]), {"step": "save", "changes": [
                {"harness": target[0], "sid": target[1], "want": True}]})
        self.assertEqual([row["ok"] for row in answer["results"]], [True], answer)
        return self.marker(harness)

    def direct_seat(self, harness):
        """The seat the same steward proves for its own `watch`: a tool command under its TUI, in the same window. This
        process stands for that command, so its nearest runtime is the TUI (which has its terminal); the proof is real."""
        record = self.po._process(self.natives[harness]["pid"])
        tui = (*record[:3], record[3] or 34816, *record[4:])
        runtime, worker = self.po._caller_runtime, self.po._registered_worker
        with mock.patch.dict(os.environ, self.steward_env(harness), clear=True), \
                mock.patch.object(self.po, "_caller_runtime",
                                  lambda pid, h: (tui, False) if pid == os.getpid() else runtime(pid, h)), \
                mock.patch.object(self.po, "_registered_worker", lambda pid: pid != os.getpid() and worker(pid)):
            return peer_steward._steward_seat(harness, STEWARD[harness])

    def test_a_panel_target_is_listed_under_the_seat_the_steward_proves_for_its_own_watch(self):
        for harness in STEWARD:
            with self.subTest(harness):
                direct = self.direct_seat(harness)
                self.assertIn((direct or {}).get("kind"), {"pane", "native"}, direct)
                self.assertTrue(direct.get("key") and direct.get("endpoint"), direct)
                marker = self.panel_takes(harness)
                self.assertEqual((marker["seat_key"], "sid-peer" in marker["targets"]), (direct["key"], True))

    def test_a_binding_the_pane_does_not_join_proves_no_seat(self):
        # Its foreground is not this attachment's owner.
        self.info = {**self.info, "foreground_process_group_id": self.host["pid"]}
        marker = self.panel_takes("claude", TARGETS[1])
        self.assertEqual((marker.get("seat_key"), "sid-peer2" in marker["targets"]), (None, True))


if __name__ == "__main__":
    unittest.main()
