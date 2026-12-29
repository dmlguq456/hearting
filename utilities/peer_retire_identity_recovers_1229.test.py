#!/usr/bin/env python3
"""A ``peer-steward retire`` booked while its window's process could not be read reads it again by itself.

12-29: the same request was asked for twice and answered ``foreground-unverified pending=true`` both times,
because nothing ever looked at that window again. Real booking, native proof, runner step and exit over the
wrapped-seat fixture; only Herdr's own window list is given here.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
from pathlib import Path
import time
import unittest
from unittest import mock

_SPEC = importlib.util.spec_from_file_location("identity_recovers_wrapped_fixture",
                                               Path(__file__).with_name("peer_wrapped_foreground.test.py"))
wrapped = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(wrapped)
peer = wrapped.peer
EXIT = {"claude": [("send-text", "/exit"), ("send-keys", "enter")], "codex": [("send-keys", "ctrl+d")]}


class RetireReadsAgain(wrapped.WrappedForegroundTest):
    locals().update({name: None for name in dir(wrapped.WrappedForegroundTest) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.windows, self.looks = (self.pane,), 0

        def census(*, session=None, **_kwargs):
            self.looks += 1
            return None if self.windows is None else peer.herdr_observation.PaneCensus(
                "default", tuple({"pane_id": pane} for pane in self.windows), time.monotonic())
        mock.patch.object(peer.herdr_observation, "pane_census", side_effect=census).start()

    def unread_request(self, harness="claude"):
        """What a retire leaves when the window's process does not prove its session."""
        self.select(harness)
        self.current_sid = ""
        _rc, output = self.retire()
        duty, = self.store.list()
        self.assertIsNone(duty["intent"]["identity"]["foreground"])
        self.assertIn(f"retired=false reason=foreground-unverified agent={harness}", output)
        self.assertIn(f"pending=true request_id={duty['id']} detail=" + peer._retire_wait_detail("foreground-unread"), output)
        self.assertEqual(self.actions, [])
        return duty

    def runner(self, duty):
        with contextlib.redirect_stdout(io.StringIO()):
            peer._resume_retire_obligation(self.store.get(duty["id"]), self.store)
        return self.store.get(duty["id"])

    def closed(self, duty, harness="claude"):
        self.assertEqual(self.actions, EXIT[harness] + [("close", self.pane)])
        after = self.store.get(duty["id"])
        self.assertEqual((after["state"], after["result"]), ("complete", "normal-exit"))
        self.assertEqual(after["intent"]["identity"]["foreground"]["pid"], self.native["pid"])

    def test_the_runner_closes_it_once_the_process_reads(self):
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                duty = self.unread_request(harness)
                self.assertEqual(self.runner(duty)["intent"], duty["intent"])
                self.current_sid = self.sid
                self.runner(duty)
                self.closed(duty, harness)

    def test_asked_again_it_is_the_same_request(self):
        duty = self.unread_request()
        _rc, output = self.retire()
        self.assertIn("request_id=" + duty["id"], output)
        self.current_sid = self.sid
        rc, output = self.retire()
        self.assertEqual((rc, "retired=true reason=normal-exit" in output), (0, True), output)
        self.closed(duty)

    def test_two_unread_requests_under_different_addresses_close_it_once(self):
        first = self.unread_request()
        exact = first["intent"]["identity"]
        other = self.store.create(peer.peer_obligations.stable_duty_id("retire", exact, "private-target"), "retire",
                                  exact, {"target": "private-target", "requester": first["intent"]["requester"]})
        self.current_sid = self.sid
        rc, output = self.retire(target="another-address")
        self.assertEqual((rc, "retired=true reason=normal-exit" in output), (0, True), output)
        self.assertEqual(self.actions, EXIT["claude"] + [("close", self.pane)])
        self.windows = ()
        states = sorted(self.runner(duty)["state"] for duty in (first, other))
        self.assertEqual((states, len(self.actions)), (["cancelled", "complete"], 3))

    def test_a_request_from_a_persons_own_shell_is_read_again_too(self):
        with mock.patch.object(peer, "_current_session_identity", return_value=("", "unknown")), \
             mock.patch.object(peer, "_caller_pane", return_value=""):
            duty = self.unread_request()
        self.current_sid = self.sid
        self.runner(duty)
        self.closed(duty)

    def test_another_session_in_that_window_ends_the_request_without_a_key(self):
        duty = self.unread_request()
        self.current_sid = self.ident["session_id"] = "another-native-session"
        self.publish("claude", sid="another-native-session")
        self.assertEqual((self.runner(duty)["state"], self.actions), ("unknown", []))  # that process was there already
        with mock.patch.object(peer, "_process_born_after", return_value=True):
            after = self.runner(duty)
        self.assertEqual((after["state"], after["result"], self.actions), ("cancelled", "target-closed-unproven", []))

    def test_another_conversation_in_the_old_process_waits_for_the_first(self):
        duty = self.unread_request()
        self.current_sid = self.ident["session_id"] = "another-native-session"
        after = self.runner(duty)
        self.assertEqual((after["state"], after["intent"], self.actions), ("unknown", duty["intent"], []))
        self.current_sid = self.ident["session_id"] = self.sid
        self.runner(duty)
        self.closed(duty)

    def test_an_unread_window_list_changes_nothing(self):
        duty = self.unread_request()
        self.current_sid = self.sid
        self.windows = None
        after = self.runner(duty)
        self.assertEqual((after["state"], after["intent"], self.actions), ("unknown", duty["intent"], []))

    def test_a_request_that_knew_its_process_never_looks_at_the_list(self):
        self.select("claude")
        self.screen_reason = "draft"
        _rc, output = self.retire()
        duty, = self.store.list()
        self.assertIn("reason=draft", output)
        self.assertEqual((self.runner(duty)["intent"], self.looks), (duty["intent"], 0))


if __name__ == "__main__":
    unittest.main()
