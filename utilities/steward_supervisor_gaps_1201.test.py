#!/usr/bin/env python3
"""Gaps seen while running several supervisors (2026-12-01).

1. Holders that ended long ago, whose end the census cannot prove, kept their seats
   in the per-repository count and refused a new supervisor.
2. ``peer-message release`` answered ``not-marked`` for a role marker under the Codex
   runtime's own root, which the readers still show.
3. ``peer-steward watch <name>`` could not find a session ``start <name>`` opened: the
   name labels the window, the session keeps its registry name.

Isolated homes, a private ledger root and injected process observations only.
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
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("gaps_cap_fixture", HERE / "peer_steward_cap.test.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
peer_message, peer_steward, fleet_steward = fixture.peer_message, fixture.peer_steward, fixture.fleet_steward
from fleet.collectors import codex  # noqa: E402
import peer_address  # noqa: E402

LIVE = "11111111-1111-4111-8111-111111111111"
OLD1 = "22222222-2222-4222-8222-222222222222"
OLD2 = "33333333-3333-4333-8333-333333333333"
BUSY = "44444444-4444-4444-8444-444444444444"
SEPTEMBER = time.mktime((2026, 9, 15, 0, 0, 0, 0, 0, 0))
SEPTEMBER_TS = "2026-09-15T00:00:00Z"


class GapsFixture(fixture.GrantFixture):
    def codex_holder(self, sid):
        self.session(sid, self.primary, harness="codex")
        result = peer_message.grant_steward("codex", sid, fixture.EXPLICIT_TO, "explicit",
                                            fixture.TS, source="explicit", steward_seat=None)
        self.assertEqual(result["status"], "granted", result)

    def age_marker(self, sid):
        """The holder last touched its role in September."""
        path = peer_message.steward_marker_path("codex", sid)
        data = json.loads(path.read_text())
        data.update(since=SEPTEMBER_TS, updated=SEPTEMBER_TS)
        path.write_text(json.dumps(data))
        os.utime(path, (SEPTEMBER, SEPTEMBER))

    def rollout(self, sid, mtime):
        directory = Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "09" / "15"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"rollout-2026-09-15T00-00-00-{sid}.jsonl"
        path.write_text("{}\n")
        os.utime(path, (mtime, mtime))

    def incomplete_codex_census(self, *open_sids):
        """A Codex process whose fd table cannot be read: no absent rollout proves exit."""
        patcher = mock.patch.object(codex, "open_rollout_sessions",
                                    return_value={"complete": False, "open": frozenset(open_sids)})
        patcher.start()
        self.addCleanup(patcher.stop)


class EndedHoldersLeaveTheCountTest(GapsFixture):
    def test_long_quiet_unproven_holders_free_their_seats_and_a_live_one_still_counts(self):
        self.settings(limit=3)
        for sid in (LIVE, OLD1, OLD2):
            self.codex_holder(sid)
        for sid in (LIVE, OLD1, OLD2):
            self.age_marker(sid)
        self.rollout(OLD1, SEPTEMBER)
        self.rollout(OLD2, SEPTEMBER)
        self.incomplete_codex_census(LIVE)

        self.session("new", self.primary)
        result = self.grant("new")

        self.assertEqual((result["status"], result["limit"]), ("granted", 3), result)
        holders = {h["session_id"]: h for h in result["holders"]}
        self.assertEqual((holders[LIVE]["liveness"], holders[LIVE]["counted"]), ("live", True))
        for sid in (OLD1, OLD2):
            self.assertEqual((holders[sid]["liveness"], holders[sid]["counted"],
                              holders[sid]["count_reason"]), ("unknown", False, "stale"))
        self.assertEqual(result["counted"], 1)
        for sid in (OLD1, OLD2):                      # counting is not a release
            self.assertTrue(peer_message.steward_marker_path("codex", sid).exists())

    def test_unproven_holder_with_recent_own_records_keeps_counting(self):
        self.settings(limit=2)
        self.codex_holder(BUSY)                       # old role marker, session still writing
        self.codex_holder(OLD1)                       # fresh role marker
        self.age_marker(BUSY)
        self.rollout(BUSY, time.time())
        self.incomplete_codex_census()

        self.session("new", self.primary)
        result = self.grant("new")

        self.assertEqual(result["status"], "limited", result)
        reasons = {h["session_id"]: (h["liveness"], h["count_reason"]) for h in result["holders"]}
        self.assertEqual(reasons, {BUSY: ("unknown", "end-unproven"),
                                   OLD1: ("unknown", "end-unproven")})


class ReleaseFindsEveryReadRootTest(GapsFixture):
    def test_release_removes_a_marker_kept_under_the_codex_runtime_root(self):
        legacy = Path(os.environ["CODEX_HOME"]) / ".harness" / "dispatch" / "peer-steward" / "codex"
        legacy.mkdir(parents=True)
        (legacy / f"{OLD1}.json").write_text(json.dumps({
            "schema_version": 2, "harness": "codex", "session_id": OLD1,
            "since": SEPTEMBER_TS, "updated": SEPTEMBER_TS,
            "targets": {"-": dict(fixture.EXPLICIT_TO, session_id=None, kind="explicit",
                                  ts=SEPTEMBER_TS, source="explicit")}}))
        roots, _source = peer_message.steward_marker_roots()
        self.assertIn(("codex", OLD1), peer_message.read_steward_markers(roots))

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = peer_message.cmd_release(SimpleNamespace(harness="codex", session_id=OLD1))

        self.assertEqual((rc, out.getvalue().strip()), (0, "released"))
        self.assertNotIn(("codex", OLD1), peer_message.read_steward_markers(roots))
        self.assertFalse((legacy / f"{OLD1}.json").exists())


class WatchByStartedNameTest(GapsFixture):
    def start_record(self, steward_sid, sid, name="s2a"):
        to = {"harness": "claude", "session_id": sid, "name": name, "pane": "w9:p9",
              "server": "default"}
        result = peer_message.grant_steward("claude", steward_sid, to, "steer", fixture.TS,
                                            source="start", steward_seat=None)
        self.assertEqual(result["written"], True, result)

    def watch(self, name):
        observed = []

        def native_agent(harness, session_id, **_kw):
            observed.append((harness, session_id))
            # No window value: the watch stops right after resolving its target.
            return {"result": {"agent": {"name": name, "agent_status": "idle"}}}

        out = io.StringIO()
        with mock.patch.object(peer_address, "native_sessions", return_value=[]), \
                mock.patch.object(peer_steward, "native_agent", side_effect=native_agent), \
                mock.patch.object(peer_steward, "_steward_seat", return_value=None), \
                contextlib.redirect_stdout(out):
            peer_steward.cmd_watch(SimpleNamespace(
                target=name, until=[], wake="none", timeout=None, ref=[], rearm_count=0,
                steward_identity=("receiver", "claude", str(self.primary))))
        return out.getvalue(), observed

    def test_another_supervisor_watches_the_started_session_by_its_start_name(self):
        self.start_record("starter", LIVE)
        with mock.patch.object(peer_address, "presence", return_value="present"):
            text, observed = self.watch("s2a")
        self.assertNotIn("target-name-not-found", text)
        self.assertEqual(observed[:1], [("claude", LIVE)])

    def test_a_name_two_live_sessions_were_started_under_stays_unresolved(self):
        self.start_record("starter", LIVE)
        self.start_record("other", OLD1)
        with mock.patch.object(peer_address, "presence", return_value="present"):
            text, observed = self.watch("s2a")
        self.assertIn("native-target-target-name-not-found", text)
        self.assertEqual(observed, [])

    def test_only_the_present_session_of_a_reused_name_is_taken(self):
        self.start_record("starter", LIVE)
        self.start_record("yesterday", OLD1)
        with mock.patch.object(peer_address, "presence",
                               side_effect=lambda harness, sid, **_kw: "present" if sid == LIVE else "absent"):
            text, observed = self.watch("s2a")
        self.assertEqual(observed[:1], [("claude", LIVE)], text)


if __name__ == "__main__":
    unittest.main()
