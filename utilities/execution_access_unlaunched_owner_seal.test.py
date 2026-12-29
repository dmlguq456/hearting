#!/usr/bin/env python3
"""An owner correction refused before it started never holds the next one.

The fixture is execution_access_owner_start.test.py's: only the model payload, runtime bootstrap
and frame readiness are replaced; sealing, admission, registration and spawning are real.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from contextlib import ExitStack
import dataclasses
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("unlaunched_seal_fixture", HERE / "execution_access_owner_start.test.py")
FIXTURE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = FIXTURE
_SPEC.loader.exec_module(FIXTURE)


class UnlaunchedOwnerSealTest(FIXTURE.OwnerGrantStartFixture):
    """rt-bcbb01ad303e0624: a correction was refused before its owner started, the work moved to
    another parent session, and the same correction then chose another harness. Nothing had run
    under the first preparation, so the second is judged against the original owner alone."""

    NEXT_PARENT = "fixture-next-parent-session"

    def _corrected_owner(self, adapter):
        self.env["CLAUDE_SESSION_ID"] = "fixture-parent-session"
        route = self.route(adapter, child_adapter=adapter)
        self.read_root = self.root / "approved-read"
        self.read_root.mkdir()
        request = self.request("unlaunched-seal", read_roots=(self.read_root,))
        origin = unique_attempt_id("att-" + hashlib.sha256(self.id().encode()).hexdigest()[:32])
        status, output = self.start(adapter, origin, request, route=route, capture_native=True)
        self.assertEqual(status, 0, output)
        self._end_blocked_and_correct(adapter, origin, "approved: go on", "answer-origin")
        return origin, route, request

    def _hand_the_work_over(self, origin):
        """Another session of the same person takes the work, as a recorded handover."""
        import dispatch_seat_handover as handover
        import session_tidy
        with mock.patch.dict(os.environ, self.env, clear=True):
            seat = session_tidy.Seat("pane", "unlaunched-seal-seat", "wY:p5")
            binding = handover.binding_of(self.jobs, self.row(origin)[1])
            session_tidy.atomic_write_json(handover._snapshot_path(seat.key), {
                "schema": handover.SCHEMA, "seat": {"kind": "pane", "key": seat.key, "pane": seat.pane},
                "from": {"sid": "fixture-parent-session"}, "bindings": [binding]})
            ledger = session_tidy._ledger_path(seat)
            ledger.parent.mkdir(parents=True, exist_ok=True)
            ledger.write_text(json.dumps({"event": "handover", "from": "fixture-parent-session",
                                          "sid": self.NEXT_PARENT, "harness": "claude", "ts": 1,
                                          "bindings": [binding]}) + "\n")
        self.env["CLAUDE_SESSION_ID"] = self.NEXT_PARENT

    def _correct(self, origin, route, request, adapter, *, refuse=False):
        """The parent's one `correct`: the launcher the selector chose really runs."""
        import dispatch_replacement as replacement
        outputs = []

        def launch(command, *, env=None, **_kwargs):
            def option(name):
                return command[command.index(name) + 1]
            with ExitStack() as stack:
                if refuse:   # the launcher sealed its input and was refused before any row
                    stack.enter_context(mock.patch.object(replacement, "replacement_row", side_effect=
                        replacement.DC.DispatchContractError("replacement-input-tuple-mismatch", "execution_access")))
                status, output = self.start(
                    adapter, option("--attempt-id"), request, route=route,
                    automatic_retry_of=option("--automatic-retry-of"), prompt_file=Path(option("--prompt-file")),
                    runtime_env=env, slug=option("--slug"), capture_native=True)
            outputs.append((status, output))
            self.prompt_file = Path(option("--prompt-file"))
            return subprocess.CompletedProcess(command, status, output, "")

        with mock.patch.dict(os.environ, dict(self.env), clear=True), \
                mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None), self._fixture_cycle():
            result = replacement.advance(self.jobs, origin, run=launch, resume_capacity=True)
        self.assertEqual(len(outputs), 1, result)
        return result, *outputs[0]

    def _fixture_cycle(self):
        import dispatch_replacement as replacement
        return mock.patch.object(replacement, "_reuse_snapshot", return_value={
            "completed": [], "cycle_id": "cyc-fixture", "producer_id": "prod-fixture", "gate_releases": []})

    def _pin(self, route, harness):
        import route_authority
        with mock.patch.dict(os.environ, self.env, clear=True):
            route_authority.record_pin_change(
                route[1], target="owner", pin={"harness": harness}, source="unattributed", tuples=[], candidates=[],
                by={"harness": "claude", "session_id": self.NEXT_PARENT})

    def _seal(self, attempt):
        import dispatch_replacement as replacement
        return replacement._directory(self.jobs) / "inputs" / (attempt + ".json")

    def _refused_before_it_ran(self, adapter, origin, route, request):
        result, status, output = self._correct(origin, route, request, adapter, refuse=True)
        self.assertNotEqual(status, 0, output)
        attempt = result["attempt_id"]
        self.assertEqual(json.loads(self._seal(attempt).read_text())["harness"], adapter)
        with self.assertRaises(AssertionError):
            self.row(attempt)
        return attempt

    def _moves(self, first, chosen, *, pin=None):
        origin, route, request = self._corrected_owner(first)
        attempt = self._refused_before_it_ran(first, origin, route, request)
        self._hand_the_work_over(origin)
        if pin:
            self._pin(route, pin)
        result, status, output = self._correct(origin, route, request, chosen)
        self.assertEqual(status, 0, output)
        self.assertIn("started=1", output)
        self.assertEqual((result["state"], result["attempt_id"]), ("running", attempt), result)
        row = self.row(attempt)[1]
        self.assertEqual((row["harness"], row["parent_sid"], row["automatic_retry_of"], row["launch_started"]),
                         (chosen, self.NEXT_PARENT, origin, "1"))
        self.assertEqual(json.loads(self._seal(attempt).read_text())["harness"], chosen)
        self._assert_replacement_launch_evidence(chosen, attempt, self.read_root)
        return origin, route, request, attempt

    def test_a_codex_preparation_nothing_ran_under_does_not_hold_a_claude_owner(self):
        self._moves("codex", "claude")

    def test_a_claude_preparation_nothing_ran_under_does_not_hold_a_codex_owner(self):
        self._moves("claude", "codex")

    def test_a_codex_preparation_nothing_ran_under_does_not_hold_an_opencode_owner(self):
        self._moves("codex", "opencode")

    def test_an_opencode_preparation_nothing_ran_under_does_not_hold_a_claude_owner(self):
        self._moves("opencode", "claude")

    def test_the_same_harness_chosen_again_starts_as_before(self):
        self._moves("codex", "codex")

    def test_an_owner_that_started_keeps_its_seal(self):
        origin, route, request, attempt = self._moves("codex", "claude")
        kept, registry = self._seal(attempt).read_bytes(), self.jobs.read_bytes()
        with self._fixture_cycle():
            status, output = self.start("codex", attempt, request, route=route, automatic_retry_of=origin,
                                        prompt_file=self.prompt_file, capture_native=True)
        self.assertNotEqual(status, 0, output)
        self.assertIn("child_spawned=0", output)
        self.assertIn("compared with this attempt's earlier preparation", output)
        self.assertEqual(self._seal(attempt).read_bytes(), kept)
        self.assertEqual(self.jobs.read_bytes(), registry)

    def test_a_pinned_owner_harness_starts_over_another_preparation(self):
        self._moves("codex", "claude", pin="claude")

    def test_another_harness_than_the_pinned_one_is_refused(self):
        origin, route, request = self._corrected_owner("codex")
        attempt = self._refused_before_it_ran("codex", origin, route, request)
        self._hand_the_work_over(origin)
        self._pin(route, "codex")
        result, status, output = self._correct(origin, route, request, "claude")
        self.assertNotEqual(status, 0, output)
        self.assertEqual((result["state"], result["reason"]), ("needs-attention", "pin-ignored-for-replacement"))
        with self.assertRaises(AssertionError):
            self.row(attempt)

    def test_a_grant_beyond_the_original_owner_is_refused_and_holds_nothing(self):
        import execution_access as access
        origin, route, request = self._corrected_owner("codex")
        attempt = self._refused_before_it_ran("codex", origin, route, request)
        self._hand_the_work_over(origin)
        outside = self.root / "never-approved"
        outside.mkdir()
        build = access.build_grant

        def widened(*args, **kwargs):   # the request the parent handed over, realized wider than it says
            grant = build(*args, **kwargs)
            return dataclasses.replace(grant, read_roots=(*grant.read_roots, outside))
        with mock.patch.object(access, "build_grant", widened):
            _result, status, output = self._correct(origin, route, request, "claude")
        self.assertNotEqual(status, 0, output)
        self.assertIn(f"compared with the original owner {origin}: ", output)
        self.assertIn(f"{outside} is outside this work's approved folders", output)
        with self.assertRaises(AssertionError):
            self.row(attempt)
        # The refused preparation ran nothing either, so the approved one still starts.
        result, status, output = self._correct(origin, route, request, "claude")
        self.assertEqual((status, result["state"], self.row(attempt)[1]["harness"]), (0, "running", "claude"), output)


if __name__ == "__main__":
    unittest.main()
