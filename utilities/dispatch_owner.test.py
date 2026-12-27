#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import hashlib
import importlib.util
import io
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from datetime import datetime, timezone
from unittest import mock

from model_profile import load_config, resolve_profile
from split_module_fixture import patch_split, split_patch  # noqa: E402
import opencode_enabled_fixture  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]


_STATE_TMP = None
_STATE_OLD = None


def setUpModule():
    # The hard usage reader now consults Fleet's shared gauge cache; keep this
    # module off the developer's live ~/.local/state store (the host's codex
    # weekly window can be at 100%).
    global _STATE_TMP, _STATE_OLD
    _STATE_TMP = tempfile.TemporaryDirectory()
    _STATE_OLD = os.environ.get("FLEET_USAGE_STATE_DIR")
    os.environ["FLEET_USAGE_STATE_DIR"] = _STATE_TMP.name


def tearDownModule():
    if _STATE_OLD is None:
        os.environ.pop("FLEET_USAGE_STATE_DIR", None)
    else:
        os.environ["FLEET_USAGE_STATE_DIR"] = _STATE_OLD
    _STATE_TMP.cleanup()


SELECTOR = ROOT / "utilities" / "dispatch-owner.py"

import json  # noqa: E402
_OWNER_SPEC = importlib.util.spec_from_file_location("dispatch_owner", SELECTOR)
OWNER = importlib.util.module_from_spec(_OWNER_SPEC)
_OWNER_SPEC.loader.exec_module(OWNER)


# The owner/headless selector proves Claude's session-resume support by
# probing `claude --help`, and refuses (`claude-session-resume-indeterminate`,
# exit 69) rather than guess when the binary is absent. That refusal is
# correct; asserting a successful selection in an environment without the CLI
# is not. CI has no `claude`, so these cases reported a missing runtime as a
# product failure (2026-09-10). Skip instead -- the way the guard suite
# already skips its codex runtime discovery.
CLAUDE_CLI = shutil.which("claude")
NEEDS_CLAUDE_CLI = "no claude binary: the selector's session-resume probe cannot be proven here"


class UnreadGaugeTest(unittest.TestCase):
    """G2 (11-20): a start does not read the capacity gauge of a harness it can never choose, unless that read
    refreshes the shared usage cache (codex, opencode): the next start's limit judgment depends on it."""

    STATES = {"claude": "ok", "codex": "ok", "opencode": "limited(2026-12-01)"}

    def test_a_limited_harness_is_not_read_unless_its_read_refreshes_the_shared_cache(self):
        self.assertEqual(OWNER._unread_gauges({**self.STATES, "claude": "limited(2026-12-01)"}, None), {"claude": "limited"})
        self.assertEqual(OWNER._unread_gauges(self.STATES, None), {})
        self.assertEqual(OWNER._unread_gauges({h: "ok" for h in self.STATES}, None), {})
        self.assertEqual(OWNER._unread_gauges({"claude": "limited", "codex": "limited(unknown-reset)", "opencode": "ok"}, None),
                         {"claude": "limited"})

    def test_a_named_eligible_harness_leaves_only_the_read_only_gauge_unread(self):
        self.assertEqual(OWNER._unread_gauges({h: "ok" for h in self.STATES}, "codex"), {"claude": "not-needed"})
        self.assertEqual(OWNER._unread_gauges({h: "ok" for h in self.STATES}, "claude"), {})

    def test_a_named_harness_that_is_limited_leaves_the_automatic_choice_its_gauges(self):
        # The named harness cannot be used, so the choice falls to the others and ranks on their headroom.
        states = {"claude": "limited(2026-12-01)", "codex": "ok", "opencode": "ok"}
        self.assertEqual(OWNER._unread_gauges(states, "claude"), {"claude": "limited"})
        self.assertEqual(OWNER._unread_gauges({**states, "claude": "ok", "codex": "limited"}, "codex"), {})

    def test_the_receipt_of_a_run_that_skipped_a_gauge_names_it(self):
        scores = {"claude": None, "codex": 50.0, "opencode": 80.0}
        sources = {"claude": "skipped:limited", "codex": "live", "opencode": "live"}
        lines = OWNER._audit("eligible", "codex", "configured-balanced", ["claude", "codex", "opencode"], None,
                             {"claude": "limited(2026-12-01)", "codex": "ok", "opencode": "ok"},
                             allocation={"strategy": "balanced", "window": 30, "usage_gate_used_percent": 85,
                                         "depth_affinity": {}, "depth_affinity_weight": 0.5,
                                         "usage_headroom_exponent": 1},
                             counts={"claude": 0, "codex": 0, "opencode": 0}, rejected=["claude"],
                             capacity=scores, capacity_sources=sources, capacity_freshness={})
        text = "\n".join(lines)
        self.assertIn("capacity_headroom.claude=unknown", text)
        self.assertIn("capacity_source.claude=skipped:limited", text)


class GaugeCacheChainTest(unittest.TestCase):
    """Two consecutive starts: the second reads the usage cache the first left behind.

    The gauge reads of codex and opencode write the shared cache that `usage_states` (`gauge_limits`) turns
    into the next start's limit judgment, so a start that leaves them unread changes the next start's choice.
    Real `usage_states`, `_unread_gauges`, `capacity_report` and `select`; only the two HTTP readers are fakes.
    """

    HOUR = 3600.0

    def setUp(self):
        from importlib import import_module
        self.addCleanup(mock.patch.stopall)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "usage"
        self.jobs = Path(self.tmp.name) / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": str(self.state), "AGENT_DISPATCH_JOBS": str(self.jobs),
                                     "HARNESS_CAPACITY_SCORES": "", "HOME": self.tmp.name,
                                     "CODEX_HOME": self.tmp.name}).start()
        self.cap = OWNER._capacity
        self.cap._fleet_collectors()
        self.cache = import_module("fleet.collectors.usage_cache")
        self.codex_calls = 0
        self.live = {}
        mock.patch.object(import_module("fleet.collectors.codex"), "_api_usage_detail", self._fake_codex).start()
        mock.patch.object(import_module("fleet.collectors.zen_go_usage"), "account_usage",
                          return_value={"error": "no-key"}).start()
        mock.patch.object(self.cap, "_claude_cache_score", return_value=(None, None)).start()
        mock.patch.object(self.cap, "_claude_capacity_reading", return_value=(None, None)).start()
        import dispatch_capacity_evidence
        self.dce = dispatch_capacity_evidence

    def _fake_codex(self):
        self.codex_calls += 1
        return dict(self.live), None

    def _start(self, now, explicit=None):
        """What `dispatch-owner` does at one start: the usage states, then the gauges not ruled out by them."""
        states = self.dce.usage_states(self.jobs, now=now, recheck=False)
        report = self.cap.capacity_report(now=now, skip=OWNER._unread_gauges(states, explicit))
        return states, report

    def _pick(self, states, report, primary):
        policy = {"primary": primary, "relief": [], "last_resort": [], "promote_relief_below": 0}
        return self.cap.select(policy, states, {h: 0 for h in self.cap.HARNESSES}, primary, report["scores"],
                               strategy="balanced", usage_gate_used_percent=90)[0]

    def _limited_until_reset(self, now):
        return {"windows": [["5h", 100, now + 3 * self.HOUR], ["7d", 40, now + 5 * 86400]]}

    def test_a_recovery_the_cache_has_not_seen_is_seen_by_the_start_that_is_pinned_elsewhere(self):
        # The cache says codex is at 100% until a reset 3 h away; since then the account got credits and the
        # live endpoint says it is usable. A start that names claude must still read codex, or the next
        # start keeps reading `limited` for up to an hour.
        now = time.time()
        self.cache._write("codex", self._limited_until_reset(now), now - 120, now - 120)
        self.live = {**self._limited_until_reset(now), "credits": {"has_credits": True}}
        states, _ = self._start(now, explicit="claude")
        self.assertTrue(states["codex"].startswith("limited("), states)
        self.assertEqual(self.codex_calls, 1)
        states, report = self._start(now + 60)
        self.assertEqual(states["codex"], "ok", states)
        self.assertEqual(self._pick(states, report, ["codex"]), "codex")

    def test_a_limit_that_is_still_real_does_not_lapse_between_two_starts(self):
        # codex really is at 100% for 3 more hours, the cache was written 50 minutes ago by someone else, and
        # starts come every 30 minutes: the first start's read keeps the limit judgment alive for the second.
        now = time.time()
        self.cache._write("codex", {"windows": [["5h", 100, now + 3 * self.HOUR]]}, now - 3000, now - 3000)
        self.live = {"windows": [["5h", 100, now + 3 * self.HOUR]]}
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": "claude:0"}):
            states, report = self._start(now, explicit="claude")
            self.assertTrue(states["codex"].startswith("limited("), states)
            self.assertEqual(self._pick(states, report, ["codex"]), None)
            states, report = self._start(now + 1800)
        self.assertTrue(states["codex"].startswith("limited("), states)
        self.assertEqual(self._pick(states, report, ["codex"]), None)
        self.assertEqual(self._pick(states, report, ["codex", "claude"]), "claude")

    def test_owner_reads_the_cli_eligibility_without_a_usage_subprocess(self):
        now = time.time()
        self.cache._write("codex", self._limited_until_reset(now), now - 5, now - 5)
        row = (
            datetime.fromtimestamp(now - 300, timezone.utc).isoformat()
            + "\tdone\t/w\t/w\tfixture\tharness=opencode,note=dead-capacity,reset=unknown-reset\n"
        )
        self.jobs.write_text(row, encoding="utf-8")
        with mock.patch.dict(os.environ, {"UNKNOWN_WINDOW_MIN": "3"}):
            result = subprocess.run([str(ROOT / "utilities" / "usage-check.sh"),
                                     "--jobs", str(self.jobs)], text=True, capture_output=True, check=True)
            expected = dict(line.split() for line in result.stdout.splitlines()
                            if line.split()[0] in self.cap.HARNESSES)
            with mock.patch.object(OWNER.subprocess, "run", wraps=subprocess.run) as run:
                states = OWNER._usage(str(self.jobs))
            run.assert_not_called()

        self.assertEqual(states, expected)
        self.assertTrue(states["codex"].startswith("limited("))
        self.assertEqual(states["opencode"], "ok")  # the caller's shorter legacy window
        gauges = {"scores": {"claude": 60, "codex": 100, "opencode": 80}}
        self.assertEqual(self._pick(states, gauges, ["codex", "opencode", "claude"]), "opencode")

    def test_the_gauge_wiring_of_one_start_shows_in_its_receipt(self):
        # The start passes the unread gauges to `capacity_report`: a pinned, eligible harness leaves only the
        # read-only gauge (claude) unread; the two that refresh the shared cache are read.
        buf = io.StringIO()
        route = RouteOwnerPinTest._route(self, pin="codex")
        self.jobs.touch()
        binding = SimpleNamespace(route_file=str(route), route_id="rt-x", route_hash="sha256:x")
        self.live = self._limited_until_reset(time.time())
        self.live["windows"][0][1] = 20
        with mock.patch.object(OWNER.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             mock.patch.object(OWNER, "_usage", return_value={"claude": "ok", "codex": "ok", "opencode": "ok"}), \
             mock.patch.object(OWNER, "validate_owner_route_binding", return_value=binding), \
             mock.patch.object(OWNER, "export_owner_route_env", return_value=None), \
             mock.patch("artifact_producer.prepare_route_artifact_env", return_value={}), \
             mock.patch.dict(os.environ, _isolated_env({"AGENT_DISPATCH_JOBS": str(self.jobs),
                                                        "FLEET_USAGE_STATE_DIR": str(self.state),
                                                        "HARNESS_CAPACITY_SCORES": ""}), clear=True), \
             contextlib.redirect_stdout(buf):
            rc = OWNER.main(["--dry-run", "--route-evidence", str(route), "--prompt-text", "probe"])
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"(?m)^capacity_source\.claude=skipped:not-needed$")
        self.assertRegex(out, r"(?m)^capacity_source\.codex=live$")
        self.assertEqual(self.codex_calls, 1)


class FrameAlternativeSelectionTest(unittest.TestCase):
    def test_missing_first_attempt_is_pending_until_its_harness_is_recorded(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.touch()
            route = {"route_id": "rt-frame-pending", "route_hash": "sha256:pending"}
            self.assertIsNone(OWNER._first_frame_attempt(route, jobs)[0])
            jobs.write_text("now\topen\t/r\t/w\tframe\t"
                "route_id=rt-frame-pending,route_hash=sha256:pending,route_node=frame,"
                "worker_type=frame,attempt_id=att-first\n")
            self.assertIsNone(OWNER._first_frame_attempt(route, jobs)[0])
            jobs.write_text(jobs.read_text().rstrip() + ",harness=codex\n")
            self.assertEqual(OWNER._first_frame_attempt(route, jobs)[0]["harness"], "codex")

    def _frame_row(self, td, *, status, **extra):
        jobs = Path(td) / "jobs.log"
        meta = {"route_id": "rt-frame-bc45", "route_hash": "sha256:bc45", "route_node": "frame",
                "worker_type": "frame", "attempt_id": "att-first", "harness": "claude", **extra}
        jobs.write_text("now\t" + status + "\t/r\t/w\tframe\t"
                        + ",".join(f"{k}={v}" for k, v in meta.items()) + "\n")
        return {"route_id": "rt-frame-bc45", "route_hash": "sha256:bc45"}, jobs

    def test_terminal_first_frame_with_settled_cleanup_is_not_absent(self):
        """Hand-built shape of BC45: the first frame ended `dead-launch-exit-1` and was cleaned up."""
        with tempfile.TemporaryDirectory() as td:
            route, jobs = self._frame_row(td, status="done", note="dead-launch-exit-1", launch_started="1",
                                          failure_class="launch", cleanup_receipt_digest="sha256:cleanup")
            first = OWNER._first_frame_attempt(route, jobs)[0]
            self.assertEqual((first["attempt_id"], first["harness"]), ("att-first", "claude"))

    def test_terminal_first_frame_with_unsettled_cleanup_stays_pending(self):
        with tempfile.TemporaryDirectory() as td:
            route, jobs = self._frame_row(td, status="done", note="dead-launch-exit-1", launch_started="1",
                                          failure_class="launch")
            self.assertIsNone(OWNER._first_frame_attempt(route, jobs)[0])

    def choose(self, first, selected, *, ranks=None, scores=None, band="primary",
               strategy="capacity-aware", gate=90):
        ranks = ranks if ranks is not None else {"primary": ["claude", "codex"], "relief": [],
                                                  "last_resort": []}
        scores = scores or {"claude": 80, "codex": 80, "opencode": 80}
        return OWNER._frame_alternative_tiebreak(
            first, selected, band, ranks, scores,
            strategy=strategy, usage_gate_used_percent=gate)

    def test_frame_alternative_excludes_the_first_harness_in_both_directions(self):
        for first, other in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(first=first):
                self.assertEqual(self.choose(first, first), other)

    def test_single_supported_harness_keeps_selection(self):
        self.assertEqual(self.choose("codex", "codex", ranks={
            "primary": ["codex"], "relief": [], "last_resort": []}), "codex")

    def test_limited_other_harness_does_not_fake_diversity(self):
        # A limited harness is not ranked eligible by the first selection at all.
        self.assertEqual(self.choose("codex", "codex", ranks={
            "primary": ["codex"], "relief": [], "last_resort": []}), "codex")

    def test_explicit_same_harness_is_preserved(self):
        # The call site never reaches the tie-break for an explicit or pinned choice; a
        # selection that already differs from the first leg is left alone as well.
        self.assertEqual(self.choose("claude", "codex"), "codex")
        self.assertEqual(self.choose("claude", "claude", ranks=None, band=None), "claude")

    def test_a_gated_other_harness_does_not_fake_diversity_under_balanced(self):
        ranks = {"primary": ["claude", "codex"], "relief": [], "last_resort": []}
        gated = self.choose("claude", "claude", ranks=ranks, strategy="balanced",
                            scores={"claude": 94, "codex": 0})
        self.assertEqual(gated, "claude")
        ungated = self.choose("claude", "claude", ranks=ranks, strategy="balanced",
                              scores={"claude": 94, "codex": 60})
        self.assertEqual(ungated, "codex")

    def test_a_different_quality_band_is_not_a_tie(self):
        ranks = {"primary": ["claude"], "relief": ["opencode"], "last_resort": []}
        self.assertEqual(self.choose("claude", "claude", ranks=ranks, strategy="balanced",
                                     scores={"claude": 94, "opencode": 80}), "claude")

    def test_the_first_leg_family_listed_ahead_in_its_band_is_never_its_own_alternative(self):
        ranks = {"primary": ["codex", "claude", "opencode"], "relief": [], "last_resort": []}
        self.assertEqual(self.choose("codex", "codex", ranks=ranks), "claude")

    def test_a_non_balanced_strategy_skips_the_gate_judgment(self):
        ranks = {"primary": ["claude", "codex"], "relief": [], "last_resort": []}
        for strategy in ("capacity-aware", "least-recent-attempts"):
            with self.subTest(strategy=strategy):
                self.assertEqual(self.choose("claude", "claude", ranks=ranks, strategy=strategy,
                                             scores={"claude": 94, "codex": 0}), "codex")

    def test_selector_places_frame_alternative_on_the_other_eligible_harness(self):
        import artifact_producer
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            route_file = base / "route.json"
            for first in ("claude", "codex"):
                other = "codex" if first == "claude" else "claude"
                route = {"route_id": "rt-frame-select", "route_hash": "sha256:frame-select",
                         "effective_intensity": "standard",
                         "dispatch_evidence": {"tuples": [
                             {"status": "supported", "child_harness": h}
                             for h in ("claude", "codex")]},
                         "nodes": [{"id": n, "model_profile": "deep"}
                                   for n in ("frame", "frame-alternative")]}
                route_file.write_text(json.dumps(route))
                jobs.write_text("2026-09-26\trunning\t/r\t/w\tframe\t"
                    f"route_id={route['route_id']},route_hash={route['route_hash']},"
                    f"route_node=frame,worker_type=frame,harness={first},attempt_id=att-first\n")
                policy = {"primary": ["claude", "codex"], "relief": [],
                          "last_resort": [], "promote_relief_below": 0}
                allocation = {"strategy": "capacity-aware", "window": 30,
                              "harness_order": ["claude", "codex", "opencode"]}
                values = {"--model-profile": "deep", "--worker-type": "frame",
                          "--route-node": "frame-alternative", "--worktree": str(base),
                          "--capability": "autopilot-code", "--capability-mode": "dev",
                          "--intensity": "standard"}
                scores = {first: 90, other: 80, "opencode": 0}
                binding = SimpleNamespace(route_file=str(route_file), route_id=route["route_id"],
                    route_hash=route["route_hash"], route_node="frame-alternative",
                    registry_digest="sha256:test", write_scope=str(base), completion_gate="test")
                with mock.patch.object(OWNER, "_parse", return_value=(None, values, ["--dry-run"], str(route_file), [])), \
                     mock.patch.object(OWNER, "_authoritative_jobs", return_value=str(jobs)), \
                     mock.patch.object(OWNER, "_sealed_owner_context", return_value={
                         "harnesses": {"claude", "codex"}, "policy": None,
                         "allocation": allocation}), \
                     mock.patch.object(OWNER, "_load_defaults", return_value=({"schema_version": 3, "harnesses": {"enabled": ["claude", "codex", "opencode"]}}, [])), \
                     mock.patch.object(OWNER._defaults, "query_profile_policy", return_value=policy), \
                     mock.patch.object(OWNER, "_usage", return_value={
                         "claude": "ok", "codex": "ok", "opencode": "ok"}), \
                     mock.patch.object(OWNER._allocation, "attempt_counts", return_value={
                         "claude": 0, "codex": 0, "opencode": 0}), \
                     mock.patch.object(OWNER._capacity, "capacity_report", return_value={
                         "scores": scores, "sources": {}}), \
                     mock.patch.object(OWNER, "derive_frame_route_binding", return_value=binding), \
                     mock.patch.object(artifact_producer, "prepare_route_artifact_env", return_value={}), \
                     mock.patch.object(OWNER.os, "access", return_value=True), \
                     mock.patch.object(OWNER, "select_launch_lifecycle", return_value="detached"), \
                     mock.patch.object(OWNER.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as launch, \
                     contextlib.redirect_stdout(io.StringIO()) as printed:
                    self.assertEqual(OWNER.main([]), 0)
                    with mock.patch.object(OWNER, "_parse", return_value=(
                            None, values, ["--start"], str(route_file), [])), \
                         mock.patch("dispatch_degradation.record_degradation") as record:
                        self.assertEqual(OWNER.main([]), 0)
                        record.assert_not_called()
                self.assertEqual(Path(launch.call_args.args[0][0]).parts[-3], other)
                # The first leg's harness led on usage; the alternative moved to the other harness.
                self.assertIn("allocation_reason=frame-other-harness\n", printed.getvalue())

    def test_single_harness_top_frame_pair_forwards_only_the_alternative_profile_hint(self):
        import artifact_producer
        from model_config import resolve_config
        from model_profile import resolve_profile_values
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs, route_file = base / "jobs.log", base / "route.json"
            config, _ = resolve_config("claude", source_root=ROOT)
            top_model = resolve_profile_values("claude", config, "top")["model"]
            route = {"route_id": "rt-frame-pair", "route_hash": "sha256:frame-pair",
                     "effective_intensity": "standard",
                     "dispatch_evidence": {"tuples": [{"status": "supported", "child_harness": "claude"}]},
                     "nodes": [{"id": name, "worker_type": "frame", "model_profile": "top"}
                               for name in ("frame", "frame-alternative")]}
            route_file.write_text(json.dumps(route))
            jobs.write_text("2026-10-24\trunning\t/r\t/w\tframe\t"
                f"route_id={route['route_id']},route_hash={route['route_hash']},route_node=frame,"
                f"worker_type=frame,harness=claude,model={top_model},attempt_id=att-first\n")
            policy = {"primary": ["claude"], "relief": [], "last_resort": [],
                      "promote_relief_below": 0}
            allocation = {"strategy": "capacity-aware", "window": 30,
                          "harness_order": ["claude"]}
            values = {"--model-profile": "top", "--worker-type": "frame",
                      "--route-node": "frame-alternative", "--worktree": str(base),
                      "--capability": "autopilot-code", "--capability-mode": "dev",
                      "--intensity": "standard"}
            binding = SimpleNamespace(route_file=str(route_file), route_id=route["route_id"],
                route_hash=route["route_hash"], route_node="frame-alternative",
                registry_digest="sha256:test", write_scope=str(base), completion_gate="test")
            out = io.StringIO()
            with mock.patch.object(OWNER, "_parse", return_value=(None, values, ["--start"], str(route_file), [])), \
                 mock.patch.object(OWNER, "_authoritative_jobs", return_value=str(jobs)), \
                 mock.patch.object(OWNER, "_sealed_owner_context", return_value={
                     "harnesses": {"claude"}, "policy": None, "allocation": allocation}), \
                 mock.patch.object(OWNER, "_load_defaults", return_value=({"schema_version": 3, "harnesses": {"enabled": ["claude", "codex", "opencode"]}}, [])), \
                 mock.patch.object(OWNER._defaults, "query_profile_policy", return_value=policy), \
                 mock.patch.object(OWNER, "_usage", return_value={"claude": "ok"}), \
                 mock.patch.object(OWNER._allocation, "attempt_counts", return_value={"claude": 0}), \
                 mock.patch.object(OWNER._capacity, "capacity_report", return_value={"scores": {"claude": 90}, "sources": {}}), \
                 mock.patch.object(OWNER, "derive_frame_route_binding", return_value=binding), \
                 mock.patch.object(artifact_producer, "prepare_route_artifact_env", return_value={}), \
                 mock.patch.object(OWNER.os, "access", return_value=True), \
                 mock.patch.object(OWNER, "select_launch_lifecycle", return_value="detached"), \
                 mock.patch.object(OWNER, "run_owner_wrapper", return_value=0) as launch, \
                 contextlib.redirect_stdout(out):
                self.assertEqual(OWNER.main([]), 0)
            argv = launch.call_args.args[0]
            self.assertEqual(values["--model-profile"], "top")
            self.assertIn("--pair-model-profile", argv)
            self.assertEqual(argv[argv.index("--pair-model-profile") + 1], "deep")
            owner_output = out.getvalue()
            self.assertIn("model_diversity_proposal=proposed", owner_output)
            self.assertIn("model_diversity_proposal_profile=deep", owner_output)
            self.assertNotRegex(owner_output, r"(?m)^model_diversity=")

    def test_unusable_configured_alternate_records_reason_only_after_successful_start(self):
        import artifact_producer
        for mode, launch_result, should_record in (
            ("start-success", 0, True), ("dry-run", 0, False), ("start-failure", 1, False),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                base = Path(td)
                jobs = base / "jobs.log"
                route_file = base / "route.json"
                route = {"route_id": "rt-frame-unusable", "route_hash": "sha256:frame-unusable",
                         "effective_intensity": "standard",
                         "dispatch_evidence": {"tuples": [
                             {"status": "supported", "child_harness": h}
                             for h in ("claude", "codex")]},
                         "nodes": [{"id": n, "model_profile": "deep"}
                                   for n in ("frame", "frame-alternative")]}
                route_file.write_text(json.dumps(route))
                jobs.write_text("2026-09-26\trunning\t/r\t/w\tframe\t"
                    f"route_id={route['route_id']},route_hash={route['route_hash']},"
                    "route_node=frame,worker_type=frame,harness=codex,attempt_id=att-first\n")
                policy = {"primary": ["claude", "codex"], "relief": [],
                          "last_resort": [], "promote_relief_below": 0}
                allocation = {"strategy": "capacity-aware", "window": 30,
                              "harness_order": ["claude", "codex", "opencode"]}
                values = {"--model-profile": "deep", "--worker-type": "frame",
                          "--route-node": "frame-alternative", "--worktree": str(base),
                          "--capability": "autopilot-code", "--capability-mode": "dev",
                          "--intensity": "standard"}
                binding = SimpleNamespace(route_file=str(route_file), route_id=route["route_id"],
                    route_hash=route["route_hash"], route_node="frame-alternative",
                    registry_digest="sha256:test", write_scope=str(base), completion_gate="test")
                forwarded = ["--dry-run"] if mode == "dry-run" else ["--start"]
                out = io.StringIO()
                with mock.patch.object(OWNER, "_parse", return_value=(None, values, forwarded, str(route_file), [])), \
                     mock.patch.object(OWNER, "_authoritative_jobs", return_value=str(jobs)), \
                     mock.patch.object(OWNER, "_sealed_owner_context", return_value={
                         "harnesses": {"claude", "codex"}, "policy": None, "allocation": allocation}), \
                     mock.patch.object(OWNER, "_load_defaults", return_value=({"schema_version": 3, "harnesses": {"enabled": ["claude", "codex", "opencode"]}}, [])), \
                     mock.patch.object(OWNER._defaults, "query_profile_policy", return_value=policy), \
                     mock.patch.object(OWNER, "_usage", return_value={
                         "claude": "limited(usage-gate)", "codex": "ok", "opencode": "ok"}), \
                     mock.patch.object(OWNER._allocation, "attempt_counts", return_value={
                         "claude": 0, "codex": 0, "opencode": 0}), \
                     mock.patch.object(OWNER._capacity, "capacity_report", return_value={
                         "scores": {"claude": 80.0, "codex": 70, "opencode": 0}, "sources": {},
                         "freshness": {"claude": {"raw_headroom": 10.0}}}), \
                     mock.patch.object(OWNER, "derive_frame_route_binding", return_value=binding), \
                     mock.patch.object(artifact_producer, "prepare_route_artifact_env", return_value={}), \
                     mock.patch.object(OWNER.os, "access", return_value=True), \
                     mock.patch.object(OWNER, "select_launch_lifecycle", return_value="detached"), \
                     mock.patch.object(OWNER, "run_owner_wrapper", return_value=launch_result) as launch, \
                     mock.patch.object(OWNER, "record_frame_launch_degradation") as record, \
                     contextlib.redirect_stdout(out):
                    self.assertEqual(OWNER.main([]), launch_result)
                lines = out.getvalue().splitlines()
                self.assertIn("reason=frame-other-harness-unusable", lines)
                self.assertIn("allocation_reason=only-one", lines)  # claude is held: codex is all there is
                self.assertIn("capacity_headroom.claude=80.0", lines)
                self.assertEqual([line for line in lines if line.startswith("capacity_raw_headroom.")],
                                 ["capacity_raw_headroom.claude=10.0"])
                self.assertEqual(Path(launch.call_args.args[0][0]).parts[-3], "codex")
                self.assertEqual(record.called, should_record)
                if should_record:
                    record.assert_called_once()
                    self.assertEqual(record.call_args.kwargs["reason"], "frame-other-harness-unusable")
                    self.assertEqual(record.call_args.kwargs["detail"], "band:primary,claude:ineligible")

class FrameTopDeclarationTest(unittest.TestCase):
    """Automatic frame-leg assignment chooses only harnesses whose runtime config declares `top`."""

    HARNESSES = ("claude", "codex", "opencode")

    def run_selector(self, *, declared, explicit=None, profile="top", scores=None,
                     owner_order=("claude", "opencode", "codex"), predecessor=None):
        import artifact_producer
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            route_file = base / "route.json"
            route = {"route_id": "rt-frame-top", "route_hash": "sha256:frame-top",
                     "effective_intensity": "standard",
                     "dispatch_evidence": {"tuples": [{"status": "supported", "child_harness": h}
                                                      for h in self.HARNESSES]},
                     "nodes": [{"id": n, "model_profile": profile} for n in ("frame", "frame-alternative")]}
            route_file.write_text(json.dumps(route))
            jobs.write_text("")
            policy = {"primary": list(self.HARNESSES), "relief": [], "last_resort": [],
                      "promote_relief_below": 0}
            allocation = {"strategy": "capacity-aware", "window": 30, "harness_order": list(self.HARNESSES)}
            if owner_order:
                allocation["owner_order"] = list(owner_order)
            values = {"--model-profile": profile, "--worker-type": "frame", "--route-node": "frame",
                      "--worktree": str(base), "--capability": "autopilot-code",
                      "--capability-mode": "dev", "--intensity": "standard"}
            if predecessor:
                values.update({"--automatic-retry-of": "att-fixture-old", "--attempt-id": "att-fixture-next"})
                import dispatch_replacement as replacement
                family = "0" * 64
                meta = {"harness": "codex", "attempt_id": "att-fixture-old", "attempt_schema_version": "2",
                        "replacement_family_id": family, "replacement_attempt_id": "att-fixture-next",
                        "note": "dead-runtime-error", "failure_class": "runtime", **predecessor}
                fields = ",".join(f"{key}={value}" for key, value in meta.items())
                jobs.write_text(f"2026-01-01T00:00:00Z\tdone\t/repo\t{base}\tframe\t{fields}\n")
                claim = replacement._record_path(jobs, family)
                claim.parent.mkdir(parents=True)
                claim.write_text(json.dumps({"original_attempt_id": "att-fixture-old",
                                             "replacement_attempt_id": "att-fixture-next",
                                             "proof": {"death_kind": "runtime"}}))
            binding = SimpleNamespace(route_file=str(route_file), route_id=route["route_id"],
                route_hash=route["route_hash"], route_node="frame", registry_digest="sha256:test",
                write_scope=str(base), completion_gate="test")
            scores = scores or {"claude": 90, "codex": 80, "opencode": 70}
            probe = mock.Mock(side_effect=lambda harness: harness in declared)
            out = io.StringIO()
            with mock.patch.object(OWNER, "_parse", return_value=(explicit, values, ["--start"], str(route_file), [])), \
                 mock.patch.object(OWNER, "_authoritative_jobs", return_value=str(jobs)), \
                 mock.patch.object(OWNER, "_sealed_owner_context", return_value={
                     "harnesses": set(self.HARNESSES), "policy": None, "allocation": allocation}), \
                 mock.patch.object(OWNER, "_load_defaults", return_value=({"schema_version": 3, "harnesses": {"enabled": ["claude", "codex", "opencode"]}}, [])), \
                 mock.patch.object(OWNER._defaults, "query_profile_policy", return_value=policy), \
                 mock.patch.object(OWNER, "_usage", return_value={h: "ok" for h in self.HARNESSES}), \
                 mock.patch.object(OWNER._allocation, "attempt_counts", return_value={h: 0 for h in self.HARNESSES}), \
                 mock.patch.object(OWNER._capacity, "capacity_report", return_value={"scores": scores, "sources": {}}), \
                 mock.patch.object(OWNER, "derive_frame_route_binding", return_value=binding), \
                 mock.patch.object(OWNER, "_declares_top", probe), \
                 mock.patch("model_profile.resolve_runtime_profile", return_value=({"model": "fixture-current"}, {})), \
                 mock.patch.object(artifact_producer, "prepare_route_artifact_env", return_value={}), \
                 mock.patch.object(OWNER.os, "access", return_value=True), \
                 mock.patch.object(OWNER, "select_launch_lifecycle", return_value="detached"), \
                 mock.patch.object(OWNER.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as launch, \
                 contextlib.redirect_stdout(out):
                code = OWNER.main([])
            return code, out.getvalue(), launch, probe

    def test_policy_refusal_changes_only_the_unchanged_harness_and_model(self):
        source = {"provider_failure_kind": "cyberPolicy", "model": "fixture-current"}
        rank = ("codex", "claude", "opencode")
        for predecessor, expected in (
            (source, "claude"),
            ({**source, "model": "fixture-different"}, "codex"),
            ({**source, "provider_failure_kind": "serverOverloaded"}, "codex"),
            ({**source, "provider_failure_kind": "usageLimitExceeded", "note": "dead-capacity",
              "failure_class": "capacity"}, "codex"),
        ):
            with self.subTest(predecessor=predecessor):
                code, out, launch, _probe = self.run_selector(
                    declared=set(rank), predecessor=predecessor, owner_order=rank)
                self.assertEqual(code, 0, out)
                self.assertEqual(Path(launch.call_args.args[0][0]).parts[-3], expected)
                # The receipt says why: the owner order puts codex first; with codex left out for its
                # refusal, claude over opencode takes the order and its usage left together.
                self.assertIn("allocation_reason=" + ("retry-without-refused+owner-order+more-usage-left"
                                                      if expected == "claude" else "owner-order") + "\n", out)

    def test_only_rejected_candidate_reports_why_it_cannot_be_replayed(self):
        code, out, launch, _probe = self.run_selector(
            declared={"codex"}, predecessor={"provider_failure_kind": "cyberPolicy", "model": "fixture-current"},
            owner_order=("codex", "claude", "opencode"))
        self.assertEqual(code, 65, out)
        launch.assert_not_called()
        self.assertIn("reason=provider-refusal-no-alternative", out)
        self.assertIn("same harness and model", out)

    def test_an_explicit_owner_whose_pair_was_refused_is_not_moved_to_another_harness(self):
        code, out, launch, _probe = self.run_selector(
            declared=set(self.HARNESSES), explicit="codex",
            predecessor={"provider_failure_kind": "cyberPolicy", "model": "fixture-current"})
        self.assertEqual(code, 65, out)
        launch.assert_not_called()
        self.assertIn("reason=provider-refusal-no-alternative", out)

    def test_a_harness_without_a_top_declaration_is_never_chosen_even_with_the_most_headroom(self):
        code, out, launch, _probe = self.run_selector(declared={"codex", "opencode"})
        self.assertEqual(code, 0, out)
        # `owner_order` is shared with frame legs (CONVENTIONS §2.1): of the two harnesses
        # that declare `top`, the configured order puts opencode ahead of codex's headroom.
        self.assertEqual(Path(launch.call_args.args[0][0]).parts[-3], "opencode")
        self.assertIn("top_undeclared=claude", out)

    def test_without_an_owner_order_the_declaring_harness_with_most_headroom_wins(self):
        code, out, launch, _probe = self.run_selector(declared={"codex", "opencode"}, owner_order=None)
        self.assertEqual(code, 0, out)
        self.assertEqual(Path(launch.call_args.args[0][0]).parts[-3], "codex")
        self.assertIn("top_undeclared=claude", out)

    def test_every_harness_declaring_top_keeps_the_capacity_choice(self):
        code, out, launch, _probe = self.run_selector(declared=set(self.HARNESSES))
        self.assertEqual(code, 0, out)
        self.assertEqual(Path(launch.call_args.args[0][0]).parts[-3], "claude")
        self.assertNotIn("top_undeclared", out)

    def test_no_declaring_harness_ends_as_frame_harness_unavailable_before_any_spawn(self):
        code, out, launch, _probe = self.run_selector(declared=set())
        self.assertEqual(code, 65, out)
        self.assertIn("reason=frame-harness-unavailable", out)
        self.assertIn("child_spawned=0", out)
        self.assertIn("top_undeclared=claude,codex,opencode", out)
        self.assertRegex(out, r"(?m)^hint=no candidate harness declares the top profile")
        launch.assert_not_called()

    def test_a_named_harness_keeps_the_wrappers_own_typed_diagnostic(self):
        code, out, launch, probe = self.run_selector(declared=set(), explicit="claude")
        self.assertEqual(code, 0, out)
        probe.assert_not_called()
        self.assertEqual(Path(launch.call_args.args[0][0]).parts[-3], "claude")
        self.assertNotIn("frame-harness-unavailable", out)

    def test_a_frame_leg_below_top_does_not_ask(self):
        code, out, launch, probe = self.run_selector(declared=set(), profile="deep")
        self.assertEqual(code, 0, out)
        probe.assert_not_called()
        self.assertEqual(Path(launch.call_args.args[0][0]).parts[-3], "claude")

    def test_the_shipped_configs_declare_top_and_opencode_keeps_its_collapse_record(self):
        import model_profile
        for adapter in self.HARNESSES:
            with self.subTest(adapter=adapter):
                shipped = ROOT / "adapters" / adapter / "config" / "models.conf"
                if adapter == "opencode":  # ships `top` off
                    with self.assertRaises(model_profile.ProfileNotSet):
                        resolve_profile(adapter, shipped, "top")
                    continue
                self.assertEqual(resolve_profile(adapter, shipped, "top")["profile"], "top")
        self.assertEqual(load_config(opencode_enabled_fixture.SHIPPED)["CFG_MODEL_PROFILE_GRANULARITY_TOP"],
                         "collapsed-top-to-balanced-deep")
        opencode = resolve_profile("opencode", opencode_enabled_fixture.use(self), "top")
        self.assertEqual((opencode["profile"], opencode["granularity"]), ("top", "collapsed-top-to-balanced-deep"))

    def test_a_config_without_a_top_declaration_is_what_the_filter_leaves_out(self):
        import model_profile
        with tempfile.TemporaryDirectory() as tmp:
            source = (ROOT / "adapters/codex/config/models.conf").read_text(encoding="utf-8")
            config = Path(tmp) / "models.conf"
            config.write_text("\n".join(line for line in source.splitlines()
                                        if not line.lstrip().startswith("CFG_MODEL_PROFILE_TOP")) + "\n",
                              encoding="utf-8")
            with self.assertRaises(model_profile.ModelProfileError) as refused:
                resolve_profile("codex", config, "top")
            self.assertEqual(refused.exception.reason, "profile-top-undeclared")
            with mock.patch.object(model_profile, "resolve_runtime_profile",
                                   side_effect=lambda adapter, profile: (resolve_profile(adapter, config, profile), None)):
                self.assertFalse(OWNER._declares_top("codex"))

    def test_the_declaration_is_read_from_the_selected_runtime_config(self):
        import model_profile
        missing = model_profile.ModelProfileError("not declared", "profile-top-undeclared")
        with mock.patch.object(model_profile, "resolve_runtime_profile", side_effect=missing) as resolve:
            self.assertFalse(OWNER._declares_top("codex"))
        resolve.assert_called_once_with("codex", "top")
        with mock.patch.object(model_profile, "resolve_runtime_profile", return_value=({"profile": "top"}, None)):
            self.assertTrue(OWNER._declares_top("opencode"))
        with mock.patch.object(model_profile, "resolve_runtime_profile", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                OWNER._declares_top("claude")


class DispatchOwnerTests(unittest.TestCase):
    def setUp(self):
        self.opencode_conf = opencode_enabled_fixture.use(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.jobs = self.home / "jobs.log"
        self.jobs.touch()
        (self.home / ".gitconfig").write_text(
            f"[safe]\n\tdirectory = {ROOT}\n", encoding="utf-8"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_native_quota_blocks_selection_and_preserves_sealed_candidates(self):
        import time
        import dispatch_capacity_evidence as quota
        runtime = self.home / "claude-home"
        runtime.mkdir()
        (runtime / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": "fixture-account", "organizationUuid": "fixture-org"}}))
        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(runtime)}
        now = int(time.time())
        log = self.home / "att-selector-quota.claude.jsonl"
        log.write_text(json.dumps({"type": "rate_limit_event", "session_id": "fixture",
            "rate_limit_info": {"status": "rejected", "rateLimitType": "seven_day", "resetsAt": now + 3600}}) + "\n" +
            json.dumps({"type": "result", "session_id": "fixture", "is_error": True, "api_error_status": 429}) + "\n")
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
        scope = quota.launch_scope("claude", env)
        self.jobs.write_text(f"{stamp}\tdone\t/r\t/w\tfailed\t"
            f"harness=claude,attempt_id=att-selector-quota,note=dead-launch-exit-1,log_file={log},"
            + ",".join(f"{k}={v}" for k,v in scope.items()) + "\n")
        before = self.jobs.read_bytes()
        result = self.run_owner(config=self.quality_config())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("\nadapter=codex\n", result.stdout)
        self.assertIn("eligibility.claude=limited(", result.stdout)
        self.assertEqual(before, self.jobs.read_bytes())
        # A Claude-only user policy stays unavailable; no quality-band widening.
        path = self.quality_config()
        policy = path.read_text().replace("enabled: [claude, codex, opencode]", "enabled: [claude]")
        policy = policy.replace("primary: [claude, codex]", "primary: [claude]").replace("[opencode]", "[]")
        path.write_text(policy)
        refused = self.run_owner(config=path)
        self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
        self.assertIn("child_spawned=0", refused.stdout)
        self.assertNotIn("\nadapter=codex\n", refused.stdout)

    def config(self, owners="claude"):
        path = self.home / "dispatch-defaults.yaml"
        path.write_text(
            "schema_version: 1\n"
            f"depth1_owner: [{owners}]\n"
            "opencode:\n  relief_only: true\n"
            "capabilities:\n",
            encoding="utf-8",
        )
        return path

    def balanced_config(self):
        path = self.home / "dispatch-defaults-v2.yaml"
        path.write_text(
            "schema_version: 2\n"
            "depth1_owner: [claude, codex, opencode]\n"
            "opencode:\n  relief_only: false\n"
            "allocation:\n"
            "  strategy: least-recent-attempts\n"
            "  window: 30\n"
            "capabilities:\n",
            encoding="utf-8",
        )
        return path

    def balanced_quality_config(self):
        path = self.home / "dispatch-defaults-balanced-quality.yaml"
        path.write_text(
            "schema_version: 3\n"
            "harnesses:\n  enabled: [claude, codex, opencode]\n"
            "profiles:\n"
            "  deep:\n    primary: [claude, codex]\n    relief: []\n    last_resort: [opencode]\n    promote_relief_below: 0\n"
            "  balanced-deep:\n    primary: [claude, codex]\n    relief: []\n    last_resort: [opencode]\n    promote_relief_below: 0\n"
            "  light:\n    primary: [claude, codex, opencode]\n    relief: []\n    last_resort: []\n    promote_relief_below: 0\n"
            "  mini:\n    primary: [claude, codex, opencode]\n    relief: []\n    last_resort: []\n    promote_relief_below: 0\n"
            "allocation:\n  strategy: balanced\n  window: 30\n  usage_gate_used_percent: 90\n"
            "capabilities:\n",
            encoding="utf-8",
        )
        return path

    def quality_config(self):
        path = self.home / "dispatch-defaults-v3.yaml"
        path.write_text(
            "schema_version: 3\n"
            "harnesses:\n  enabled: [claude, codex, opencode]\n"
            "profiles:\n"
            "  deep:\n    primary: [claude, codex]\n    relief: []\n"
            "    last_resort: [opencode]\n    promote_relief_below: 0\n"
            "  balanced-deep:\n    primary: [claude, codex]\n    relief: []\n"
            "    last_resort: [opencode]\n    promote_relief_below: 0\n"
            "  light:\n    primary: [claude, codex]\n    relief: [opencode]\n"
            "    last_resort: []\n    promote_relief_below: 35\n"
            "  mini:\n    primary: [claude, codex]\n    relief: [opencode]\n"
            "    last_resort: []\n    promote_relief_below: 35\n"
            "allocation:\n  strategy: capacity-aware\n  window: 30\n"
            "capabilities:\n",
            encoding="utf-8",
        )
        return path

    def run_owner(self, owners="claude", extra=(), config=None, *, model_profile="deep", env_extra=None):
        log_dir = self.home / "logs"
        args = [
            sys.executable, str(SELECTOR), "--dry-run", "--worktree", str(ROOT), "--slug", "owner-test",
            "--capability", "autopilot-code", "--capability-mode", "debug", "--qa", "standard",
            "--intensity", "standard", "--dispatch-depth", "1", "--worker-type", "owner",
            "--assigned-contract", "autopilot-code", "--owner", "autopilot-code",
            "--model-profile", model_profile, "--jobs", str(self.jobs), "--log-dir", str(log_dir),
            *extra,
        ]
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("AGENT_DISPATCH_")
            and not key.startswith("AGENT_OWNER_ROUTE_")
            and not key.startswith("AGENT_ROUTE_")
            and not key.startswith("AGENT_ARTIFACT_")
            # A registered worker inherits its own session markers; the selector
            # under test must see one unambiguous caller harness.
            and key not in ("CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID")
        }
        env.update({
            "AGENT_HOME": str(self.home / "agent-home"),
            "HOME": str(self.home),
            "DISPATCH_DEFAULTS_CONFIG": str(config or self.config(owners)),
            "CODEX_DISPATCH_MODEL": "interactive-inheritance-must-not-leak",
            "CODEX_DISPATCH_MODEL_PROFILE": "interactive-profile-must-not-leak",
            "CODEX_HOME": str(self.home / "codex-home"),
            "CLAUDE_CONFIG_DIR": str(self.home / "claude-home"),
            "HARNESS_CAPACITY_SCORES": "claude:80,codex:80,opencode:80",
            "AGENT_CODEX_MANAGED_GATEWAY": "0",
            "AGENT_CODEX_MANAGED_PARENT_RUNTIME": "",
            "AGENT_DISPATCH_JOBS": str(self.jobs),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": str(ROOT),
        })
        env.update(env_extra or {})
        return subprocess.run(args, text=True, capture_output=True, env=env)

    def base_argv(self, extra=(), jobs=None, log_dir=None):
        return [
            "--dry-run", "--worktree", str(ROOT), "--slug", "owner-test",
            "--capability", "autopilot-code", "--capability-mode", "debug", "--qa", "standard",
            "--intensity", "standard", "--dispatch-depth", "1", "--worker-type", "owner",
            "--assigned-contract", "autopilot-code", "--owner", "autopilot-code",
            "--model-profile", "deep", "--jobs", str(jobs or self.jobs),
            "--log-dir", str(log_dir or (self.home / "logs")),
            *extra,
        ]

    def base_env(self, config=None, owners="claude"):
        return {
            "AGENT_HOME": str(self.home / "agent-home"),
            "HOME": str(self.home),
            "DISPATCH_DEFAULTS_CONFIG": str(config or self.config(owners)),
            "CODEX_DISPATCH_MODEL": "interactive-inheritance-must-not-leak",
            "CODEX_DISPATCH_MODEL_PROFILE": "interactive-profile-must-not-leak",
            "CODEX_HOME": str(self.home / "codex-home"),
            "CLAUDE_CONFIG_DIR": str(self.home / "claude-home"),
            "HARNESS_CAPACITY_SCORES": "claude:80,codex:80,opencode:80",
            "AGENT_CODEX_MANAGED_GATEWAY": "0",
            "AGENT_CODEX_MANAGED_PARENT_RUNTIME": "",
            "AGENT_DISPATCH_JOBS": str(self.jobs),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": str(ROOT),
        }

    def _load_selector_module(self):
        spec = importlib.util.spec_from_file_location(
            f"dispatch_owner_under_test_{id(self)}", SELECTOR
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _snapshot_side_effects(self):
        jobs_hash = hashlib.sha256(self.jobs.read_bytes()).hexdigest() if self.jobs.exists() else None
        watched = [self.home / "agent-home", self.home / "logs"]
        files = set()
        for base in watched:
            if base.exists():
                files.update(str(p.relative_to(self.home)) for p in base.rglob("*") if p.is_file())
        return jobs_hash, files

    def run_owner_in_process(self, argv, env_overrides):
        """Invoke main() in-process with a sentinel that fails loudly if the
        wrapper subprocess (adapters/*/bin/dispatch-headless.py) is ever
        invoked -- a stronger proof than the selector's own printed
        `child_spawned=0` claim."""

        module = self._load_selector_module()
        wrapper_calls = []
        real_run = module.subprocess.run

        def sentinel(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and "dispatch-headless.py" in str(cmd[0]):
                wrapper_calls.append(cmd)
                raise AssertionError(f"wrapper invoked unexpectedly: {cmd}")
            return real_run(cmd, *args, **kwargs)

        module.subprocess.run = sentinel
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env_overrides, clear=False):
            with contextlib.redirect_stdout(stdout):
                rc = module.main(argv)
        return rc, stdout.getvalue(), wrapper_calls

    def assert_model_map(self, result, adapter):
        conf = (self.opencode_conf if adapter == "opencode"
                else ROOT / "adapters" / adapter / "config" / "models.conf")
        expected = resolve_profile(adapter, conf, "deep")
        restricted = load_config(conf).get("CFG_MAIN_SESSION_ONLY_MODELS", "").split()
        if adapter == "claude" and expected["model"] in restricted:
            # Only a config that declares the deep model main-session-only is a
            # typed pre-launch refusal; the shipped default (2026-09-08) declares none.
            self.assertEqual(result.returncode, 64, result.stdout + result.stderr)
            self.assertIn("reason=headless-main-session-only-model", result.stdout)
            self.assertIn("child_spawned=0", result.stdout)
            return
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"adapter={adapter}", result.stdout)
        self.assertIn(f"model={expected['model']}", result.stdout)
        budget_key = "reasoning" if expected["budget_kind"] == "effort" and adapter == "codex" else expected["budget_kind"]
        self.assertIn(f"{budget_key}={expected['budget']}", result.stdout)

    @unittest.skipUnless(CLAUDE_CLI, NEEDS_CLAUDE_CLI)
    def test_configured_claude_selects_claude_wrapper_and_adapter_model_config(self):
        self.assert_model_map(self.run_owner(), "claude")

    def test_configured_codex_selects_codex_wrapper_and_adapter_model_config(self):
        self.assert_model_map(self.run_owner("codex"), "codex")

    @unittest.skipUnless(CLAUDE_CLI, NEEDS_CLAUDE_CLI)
    def test_each_adapter_derives_model_and_budget_from_its_models_conf(self):
        for adapter in ("claude", "codex"):
            with self.subTest(adapter=adapter):
                self.assert_model_map(self.run_owner(adapter), adapter)

    def test_no_cross_harness_model_alias_leakage(self):
        result = self.run_owner("codex")
        self.assert_model_map(result, "codex")
        self.assertNotIn("interactive-inheritance", result.stdout)

    @unittest.skipUnless(CLAUDE_CLI, NEEDS_CLAUDE_CLI)
    def test_schema_v2_balances_repeated_owner_attempts_across_three_harnesses(self):
        config = self.balanced_config()
        selected = []
        for index in range(6):
            result = self.run_owner(config=config, model_profile="balanced-deep")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            match = next(
                line.split("=", 1)[1]
                for line in result.stdout.splitlines()
                if line.startswith("adapter=")
            )
            selected.append(match)
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(
                    f"2026-08-09T00:00:{index:02d}Z\tdone\t/repo\t/wt\towner\t"
                    "attempt_schema_version=2,registered_worker=1,"
                    f"attempt_id=att-balanced-{index:04d},harness={match}\n"
                )
            self.assertIn("allocation_strategy=least-recent-attempts", result.stdout)
            self.assertIn("allocation_window=30", result.stdout)
        self.assertEqual(
            selected,
            ["claude", "codex", "opencode", "claude", "codex", "opencode"],
        )

    @unittest.skipUnless(CLAUDE_CLI, NEEDS_CLAUDE_CLI)
    def test_balanced_recent_count_rotation_is_even_across_three_harnesses(self):
        config = self.balanced_quality_config()
        selected = []
        for index in range(3):
            result = self.run_owner(config=config, model_profile="light")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            selected.append(next(line.split("=", 1)[1] for line in result.stdout.splitlines()
                                 if line.startswith("adapter=")))
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(f"2026-08-09T00:00:{index:02d}Z\tdone\t/repo\t/wt\towner\t"
                             f"attempt_schema_version=2,registered_worker=1,attempt_id=att-r{index},"
                             f"harness={selected[-1]},model_profile=light\n")
        self.assertEqual(selected, ["claude", "codex", "opencode"])
        self.assertIn("allocation_strategy=balanced", result.stdout)

    def test_balanced_owner_prefers_an_ungated_last_resort_over_a_gated_primary(self):
        # B-1: the balanced usage gate is a cross-band partition, so a gated
        # primary must not win over an ungated last_resort.
        result = self.run_owner(
            config=self.balanced_quality_config(),
            model_profile="deep",
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:5,codex:5,opencode:80"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("adapter=opencode", result.stdout)
        self.assertIn("quality_band=last_resort", result.stdout)

    def test_automatic_choice_passes_over_a_harness_whose_shipped_profile_is_off(self):
        # The shipped OpenCode table has `deep` off: a gated primary still beats an OpenCode that cannot run
        # it. Codex/OpenCode only, so the dry run needs no Claude CLI.
        config = self.balanced_quality_config()
        config.write_text(config.read_text().replace("claude, ", ""), encoding="utf-8")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "shipped-default")}):
            result = self.run_owner(config=config, model_profile="deep",
                                    env_extra={"HARNESS_CAPACITY_SCORES": "codex:5,opencode:80"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("\nadapter=codex\n", result.stdout)
        self.assertIn("eligibility.opencode=limited(profile-not-set)", result.stdout)

    def test_the_shipped_table_still_runs_a_deep_owner_where_only_opencode_is_connected(self):
        # 2026-12-27: with no other harness to take it, an off tier runs on balanced-deep and says so.
        config = self.balanced_quality_config()
        for enabled, returncode, expected in (("[opencode]", 0, "profile_granularity=collapsed-deep-to-balanced-deep"),
                                              ("[codex, opencode]", 65, "profile-not-set")):
            config.write_text(re.sub(r"enabled: \[.*\]", "enabled: " + enabled, self.balanced_quality_config().read_text()), encoding="utf-8")
            for extra in ((), ("--adapter", "opencode")) if returncode == 0 else (("--adapter", "opencode"),):
                with self.subTest(enabled=enabled, extra=extra), \
                     mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "shipped-default")}):
                    result = self.run_owner(config=config, model_profile="deep", extra=extra)
                    self.assertEqual(result.returncode, returncode, result.stdout + result.stderr)
                    self.assertIn(expected, result.stdout + result.stderr)

    def test_a_dropped_allocation_cell_reads_as_its_default_and_the_receipt_names_it(self):
        # PR #1937 review R5: an unsealed owner read a mistyped `owner_order` as no
        # preference with no warning. The cell alone is dropped (a healthy sibling
        # still steers the choice) and the receipt says which one. Codex/OpenCode
        # only, so the dry run needs no Claude CLI.
        path = self.home / "dispatch-defaults-drop.yaml"
        text = ("schema_version: 3\nharnesses:\n  enabled: [codex, opencode]\nprofiles:\n"
                + "".join(f"  {name}:\n    primary: [codex, opencode]\n    relief: []\n    last_resort: []\n"
                          "    promote_relief_below: 0\n" for name in ("deep", "balanced-deep", "light", "mini"))
                + "allocation:\n  strategy: balanced\n  window: 30\n  usage_gate_used_percent: 90\n")

        def run(extra):
            path.write_text(text + extra + "capabilities:\n", encoding="utf-8")
            result = self.run_owner(config=path, model_profile="deep")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            lines = result.stdout.splitlines()
            adapter = next(line.split("=", 1)[1] for line in lines if line.startswith("adapter="))
            return adapter, [line for line in lines if line.startswith("warning=")], lines

        self.assertEqual(run("")[:2], ("codex", []))
        self.assertEqual(run("  owner_order: [opencode, codex]\n")[:2], ("opencode", []))
        adapter, warnings, _lines = run("  owner_order: [opencdoe, codex]\n")
        self.assertEqual(adapter, "codex")
        self.assertEqual(warnings, ["warning=dispatch-defaults:allocation.owner_order ignored: "
                                    "allocation.owner_order must be a list of distinct known harnesses"])
        adapter, warnings, lines = run("  owner_order: [opencode, codex]\n  depth_affinity_weight: 1.2\n")
        self.assertEqual(adapter, "opencode")
        self.assertIn("depth_affinity_weight=0.5", lines)
        self.assertEqual(warnings, ["warning=dispatch-defaults:allocation.depth_affinity_weight ignored: "
                                    "allocation.depth_affinity_weight must be a number from 0.0 to 1.0"])

    def test_explicit_target_still_beats_the_usage_gate(self):
        result = self.run_owner(
            "claude", ("--adapter", "codex"),
            config=self.balanced_quality_config(),
            model_profile="deep",
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:5,codex:5,opencode:80"},
        )
        self.assert_model_map(result, "codex")
        self.assertIn("quality_band=explicit", result.stdout)

    def test_explicit_opencode_with_no_model_fails_without_switching_harness(self):
        runtime = self.home / "opencode-config"
        path = runtime / "agent-config/models.conf"
        path.parent.mkdir(parents=True)
        bundled = ROOT / "adapters/opencode/config/models.conf"
        source = re.sub(r"^CFG_MODEL_PROFILE_DEEP=.*$", "CFG_MODEL_PROFILE_DEEP=off",
                        bundled.read_text(), flags=re.MULTILINE)
        path.write_text(source)
        result = self.run_owner(
            extra=("--adapter", "opencode"), model_profile="deep",
            config=self.balanced_quality_config(),
            env_extra={"HEARTING_MODEL_CONFIG_HOME": str(runtime)},
        )
        self.assertEqual(result.returncode, 65, result.stdout + result.stderr)
        self.assertIn("reason=profile-not-set:opencode profile 'deep' has no model set", result.stdout)
        self.assertIn("child_spawned=0", result.stdout)

    def test_explicit_target_receipt_warns_on_exhausted_or_unknown_headroom(self):
        # 2026-09-16: an explicit codex owner died on its first turn (backend
        # 503) behind `capacity_headroom.codex=unknown`; the explicit choice still
        # wins, but the receipt must say the gauge could not vouch for it.
        exhausted = self.run_owner(
            "claude", ("--adapter", "codex"),
            config=self.balanced_quality_config(),
            model_profile="deep",
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:50,codex:0,opencode:80"},
        )
        self.assert_model_map(exhausted, "codex")
        self.assertIn("capacity_warning.codex=headroom-exhausted", exhausted.stdout)
        self.assertIn("capacity_source.codex=manual", exhausted.stdout)
        unknown = self.run_owner(
            "claude", ("--adapter", "codex"),
            config=self.balanced_quality_config(),
            model_profile="deep",
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:50,opencode:80"},
        )
        self.assert_model_map(unknown, "codex")
        self.assertIn("capacity_warning.codex=headroom-unknown", unknown.stdout)
        healthy = self.run_owner(
            "claude", ("--adapter", "codex"),
            config=self.balanced_quality_config(),
            model_profile="deep",
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:50,codex:60,opencode:80"},
        )
        self.assert_model_map(healthy, "codex")
        self.assertNotIn("capacity_warning.", healthy.stdout)

    def test_balanced_owner_uses_global_headroom_when_all_candidates_are_gated(self):
        result = self.run_owner(
            config=self.balanced_quality_config(),
            model_profile="deep",
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:4,codex:1,opencode:9"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("adapter=opencode", result.stdout)
        self.assertIn("quality_band=last_resort", result.stdout)

    @unittest.skipUnless(CLAUDE_CLI, NEEDS_CLAUDE_CLI)
    def test_opencode_is_light_peer_but_deep_last_resort(self):
        config = self.balanced_quality_config()
        light = self.run_owner(config=config, model_profile="light")
        self.assertEqual(light.returncode, 0, light.stdout + light.stderr)
        self.assertIn("adapter=claude", light.stdout)
        # Both judgment profiles use the primary peer band; use the delegated-eligible one.
        deep = self.run_owner(config=config, model_profile="balanced-deep")
        self.assertEqual(deep.returncode, 0, deep.stdout + deep.stderr)
        self.assertIn("quality_band=primary", deep.stdout)
        self.assertNotIn("adapter=opencode", deep.stdout)

    def test_schema_v3_capacity_orders_quality_peers_but_not_opencode(self):
        result = self.run_owner(
            config=self.quality_config(),
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:40,codex:80,opencode:100"},
        )
        self.assert_model_map(result, "codex")
        self.assertIn("quality_band=primary", result.stdout)
        self.assertIn("capacity_headroom.opencode=100.0", result.stdout)

    def test_schema_v3_light_promotes_opencode_only_below_threshold(self):
        result = self.run_owner(
            config=self.quality_config(),
            model_profile="light",
            env_extra={
                "HARNESS_CAPACITY_SCORES": "claude:20,codex:30,opencode:90"
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("adapter=opencode", result.stdout)
        self.assertIn("quality_band=relief", result.stdout)
        self.assertIn("relief_promoted=1", result.stdout)

    def test_schema_v3_light_keeps_primary_when_headroom_is_healthy(self):
        result = self.run_owner(
            config=self.quality_config(),
            model_profile="light",
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:20,codex:80"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("adapter=codex", result.stdout)
        self.assertIn("quality_band=primary", result.stdout)
        self.assertIn("relief_promoted=0", result.stdout)

    def test_caller_runtime_is_distinct_from_selected_owner_adapter(self):
        module = self._load_selector_module()
        self.assertEqual(
            module._caller_harness({"CODEX_THREAD_ID": "thread-codex"}),
            "codex",
        )
        self.assertEqual(
            module._caller_harness(
                {
                    "AGENT_DISPATCH_CALLER_HARNESS": "claude",
                    "CODEX_THREAD_ID": "stale-codex-value",
                }
            ),
            "claude",
        )

    def test_ambiguous_caller_runtime_fails_closed(self):
        module = self._load_selector_module()
        with self.assertRaises(module.OwnerError) as raised:
            module._caller_harness(
                {
                    "CODEX_THREAD_ID": "thread-codex",
                    "CLAUDE_CODE_SESSION_ID": "session-claude",
                }
            )
        self.assertEqual(str(raised.exception), "caller-harness-ambiguous")

    def test_explicit_adapter_beats_config(self):
        result = self.run_owner("claude", ("--adapter", "codex"))
        self.assert_model_map(result, "codex")
        self.assertIn("selection_source=explicit", result.stdout)

    def test_depth_one_affinity_and_new_fields_are_auditable(self):
        config = self.balanced_quality_config()
        text = config.read_text(encoding="utf-8").replace(
            "usage_gate_used_percent: 90", "usage_gate_used_percent: 90\n  depth_affinity:\n    owner: claude\n    worker: codex\n  depth_affinity_weight: 0.65\n  usage_headroom_exponent: 2")
        config.write_text(text, encoding="utf-8")
        result = self.run_owner(config=config)
        self.assertIn("depth_affinity=owner:claude,worker:codex", result.stdout)
        self.assertIn("depth_affinity_weight=0.65", result.stdout)
        self.assertIn("usage_headroom_exponent=2", result.stdout)

    def test_explicit_adapter_beats_depth_affinity(self):
        config = self.balanced_quality_config()
        text = config.read_text(encoding="utf-8").replace(
            "usage_gate_used_percent: 90", "usage_gate_used_percent: 90\n  depth_affinity:\n    owner: claude\n    worker: codex\n  depth_affinity_weight: 0.65\n  usage_headroom_exponent: 2")
        config.write_text(text, encoding="utf-8")
        result = self.run_owner(config=config, extra=("--adapter", "codex"))
        self.assertIn("adapter=codex", result.stdout)
        self.assertIn("selection_source=explicit", result.stdout)

    def test_explicit_opencode_relief_path_is_authorized(self):
        # SD-66 relief-only: opencode is never a configured/default candidate,
        # but an explicit --adapter opencode is a documented relief path and
        # must clear the authorization gate (OPERATIONS §5.10 quick/relief).
        result = self.run_owner("claude", ("--adapter", "opencode"))
        self.assert_model_map(result, "opencode")
        self.assertIn("selection_source=explicit", result.stdout)
        self.assertIn("eligibility.opencode=", result.stdout)

    def test_opencode_never_selected_without_explicit_adapter(self):
        # Relief-only also means: with every configured candidate limited,
        # the unsealed last resort still never lands on opencode by itself.
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.jobs.write_text(
            "\n".join(
                f"{stamp}\tdone\trepo\t{ROOT}\tx\tnote=dead-session-limit,harness={h}"
                for h in ("claude", "codex")
            ) + "\n", encoding="utf-8",
        )
        result = self.run_owner()
        self.assertNotIn("adapter=opencode", result.stdout)

    def _v4_config(self, deep_last_resort="[]", *, enabled="claude, codex, opencode", weights="", version=4):
        path = self.home / f"dispatch-defaults-v{version}.yaml"
        path.write_text(
            f"schema_version: {version}\n"
            f"harnesses:\n  enabled: [{enabled}]\n"
            "profiles:\n"
            f"  deep:\n    primary: [claude, codex]\n    relief: []\n    last_resort: {deep_last_resort}\n    promote_relief_below: 0\n"
            "  balanced-deep:\n    primary: [claude, codex]\n    relief: []\n    last_resort: []\n    promote_relief_below: 0\n"
            "  light:\n    primary: [claude, codex, opencode]\n    relief: []\n    last_resort: []\n    promote_relief_below: 0\n"
            "  mini:\n    primary: [claude, codex, opencode]\n    relief: []\n    last_resort: []\n    promote_relief_below: 0\n"
            "allocation:\n  strategy: balanced\n  window: 30\n  usage_gate_used_percent: 85\n"
            f"{weights}"
            "capabilities:\n",
            encoding="utf-8",
        )
        return path

    def test_schema_v4_live_config_selects_through_capacity_not_the_legacy_loop(self):
        # 2026-09-30 behaviour change, pinned in one place. A live schema-4
        # config (no sealed policy, e.g. a frame launched from an older route)
        # used to fall into the legacy loop: first configured harness with a
        # positive gauge, so exhausted claude/codex (5% headroom) still won and
        # an ungauged opencode could never be chosen. It now takes the same
        # capacity selection as schema 3: the usage gate demotes the
        # near-exhausted primaries and the ungated opencode leads.
        result = self.run_owner(
            config=self._v4_config(), model_profile="light",
            env_extra={"HARNESS_CAPACITY_SCORES": "claude:5,codex:5"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("adapter=opencode", result.stdout)
        self.assertIn("selection_source=configured-balanced", result.stdout)
        # With healthy gauges nothing changes for the ordinary case: the first
        # configured peer still leads at equal headroom.
        healthy = self.run_owner(config=self._v4_config(), model_profile="light")
        self.assertIn("adapter=claude", healthy.stdout)

    def test_light_uses_its_own_recent_attempts_and_equal_base_shares(self):
        # Prove only the resume capability that a Claude dry run probes.
        cli = self.home / "bin" / "claude"
        cli.parent.mkdir()
        cli.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if sys.argv[1:] != ['--help']:\n"
            "    raise SystemExit(2)\n"
            "print('--resume --session-id ' + 'x' * 20000 + 'update|upgrade')\n",
            encoding="utf-8",
        )
        cli.chmod(0o755)
        config = self._v4_config(weights=(
            "  depth_affinity:\n    owner: claude\n"
            "  depth_affinity_weight: 0.85\n"
            "  harness_weights:\n    codex: 0.5\n    opencode: 0.2\n"
        ))
        history = [("balanced", "opencode")] * 30 + [
            ("light", "claude"), ("light", "codex"),
        ]
        self.jobs.write_text("".join(
            f"2026-11-30T00:00:00Z\tdone\t/r\t/w\tx{i}\t"
            "attempt_schema_version=2,registered_worker=1,"
            f"attempt_id=att-{i:012d},model_profile={profile},harness={adapter}\n"
            for i, (profile, adapter) in enumerate(history)
        ), encoding="utf-8")
        available = {
            "PATH": str(cli.parent) + os.pathsep + os.environ.get("PATH", ""),
            "HARNESS_CAPACITY_SCORES": "claude:90,codex:90,opencode:90",
        }
        light = self.run_owner(config=config, model_profile="light", env_extra=available)
        self.assertEqual(light.returncode, 0, light.stdout + light.stderr)
        self.assertIn("\nadapter=opencode\n", light.stdout)
        self.assertIn("attempt_count.opencode=0", light.stdout)
        self.assertIn("attempt_count.claude=1", light.stdout)
        low = self.run_owner(config=config, model_profile="light", env_extra={
            **available,
            "HARNESS_CAPACITY_SCORES": "claude:90,codex:90,opencode:0",
        })
        self.assertEqual(low.returncode, 0, low.stdout + low.stderr)
        self.assertIn("\nadapter=claude\n", low.stdout)
        explicit = self.run_owner(config=config, model_profile="light",
                                  env_extra=available, extra=("--adapter", "codex"))
        self.assertEqual(explicit.returncode, 0, explicit.stdout + explicit.stderr)
        self.assertIn("selection_source=explicit", explicit.stdout)
        self.assertIn("\nadapter=codex\n", explicit.stdout)
        normal = self.run_owner(config=config, model_profile="balanced", env_extra=available)
        self.assertEqual(normal.returncode, 0, normal.stdout + normal.stderr)
        self.assertIn("\nadapter=claude\n", normal.stdout)
        self.assertIn("attempt_count.opencode=30", normal.stdout)
        self.assertIn("attempt_count.claude=0", normal.stdout)

    def test_harness_weights_reach_the_live_owner_selection(self):
        # opencode is declared first so equal headroom would pick it; the
        # configured low weight moves it behind the peers.
        order = "opencode, claude, codex"
        weighted = self.run_owner(
            config=self._v4_config(enabled=order, weights="  harness_weights:\n    opencode: 0.3\n"),
            model_profile="balanced")
        self.assertIn("adapter=claude", weighted.stdout)
        unweighted = self.run_owner(config=self._v4_config(enabled=order), model_profile="balanced")
        self.assertIn("adapter=opencode", unweighted.stdout)

    def test_explicit_adapter_outside_the_profile_bands_is_followed_when_enabled(self):
        # deep does not list opencode: a recommendation for automatic selection,
        # not a wall against a harness the user named (`--owner opencode`).
        config = self._v4_config(version=3)
        result = self.run_owner(config=config, extra=("--adapter", "opencode"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("adapter=opencode", result.stdout)
        self.assertIn("selection_source=explicit", result.stdout)
        self.assertIn("explicit_policy=outside-profile-bands", result.stdout)
        # A disabled harness stays refused.
        disabled = self.run_owner(
            config=self._v4_config(enabled="claude, codex", version=3), extra=("--adapter", "opencode"))
        self.assertNotEqual(disabled.returncode, 0)
        self.assertIn("reason=explicit-adapter-disabled-by-user-policy", disabled.stdout)

    def test_limited_configured_candidate_demotes_with_auditable_reason(self):
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.jobs.write_text(f"{stamp}\tdone\trepo\t{ROOT}\tx\tnote=dead-session-limit,harness=claude\n", encoding="utf-8")
        result = self.run_owner()
        self.assert_model_map(result, "codex")
        self.assertIn("selection_source=eligibility-fallback", result.stdout)
        self.assertIn("fallback.1=codex:configured-candidates-ineligible", result.stdout)
        self.assertIn("rejected.1=claude:usage-limited", result.stdout)

    def test_unknown_capacity_never_selects_an_automatic_recovery(self):
        self.jobs.unlink()
        result = self.run_owner(env_extra={"HARNESS_CAPACITY_SCORES": ""})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("eligibility.claude=unknown", result.stdout)
        self.assertIn("capacity_headroom.claude=unknown", result.stdout)
        self.assertIn("reason=no-eligible-candidate", result.stdout)
        self.assertIn("child_spawned=0", result.stdout)

    @unittest.skipUnless(CLAUDE_CLI, NEEDS_CLAUDE_CLI)
    def test_explicit_adapter_can_override_unknown_capacity(self):
        self.jobs.unlink()
        result = self.run_owner(
            extra=("--adapter", "claude"),
            env_extra={"HARNESS_CAPACITY_SCORES": ""},
        )
        self.assert_model_map(result, "claude")
        self.assertIn("eligibility.claude=unknown", result.stdout)
        self.assertIn("selection_source=explicit", result.stdout)

    def test_route_user_disabled_harness_rejects_explicit_override_before_wrapper(self):
        route = self.home / "user-disabled-route.json"
        route.write_text(
            json.dumps({
                "effective_intensity": "standard",
                "dispatch_evidence": {"tuples": [
                    {
                        "parent_harness": "claude",
                        "status": "unsupported",
                        "failure_scope": "runtime-global",
                        "failure_class": "user-disabled",
                    },
                    {"parent_harness": "codex", "status": "supported"},
                ]},
            }),
            encoding="utf-8",
        )
        rc, stdout, calls = self.run_owner_in_process(
            self.base_argv(
                extra=("--route-evidence", str(route), "--adapter", "claude")
            ),
            self.base_env(config=self.quality_config()),
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("reason=explicit-adapter-outside-route-evidence", stdout)
        self.assertIn("child_spawned=0", stdout)
        self.assertEqual(calls, [])

    def test_malformed_yaml_fails_before_materialization(self):
        config = self.home / "bad.yaml"
        config.write_text("depth1_owner: [claude\n", encoding="utf-8")
        before = self._snapshot_side_effects()
        rc, stdout, calls = self.run_owner_in_process(
            self.base_argv(), self.base_env(config=config)
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("child_spawned=0", stdout)
        self.assertNotIn("check=ok", stdout)
        self.assertEqual(calls, [])
        self.assertEqual(self._snapshot_side_effects(), before)

    def test_empty_owner_list_fails_before_materialization(self):
        before = self._snapshot_side_effects()
        rc, stdout, calls = self.run_owner_in_process(
            self.base_argv(), self.base_env(config=self.config(""))
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("child_spawned=0", stdout)
        self.assertNotIn("check=ok", stdout)
        self.assertEqual(calls, [])
        self.assertEqual(self._snapshot_side_effects(), before)

    def test_unknown_owner_harness_fails_before_materialization(self):
        before = self._snapshot_side_effects()
        rc, stdout, calls = self.run_owner_in_process(
            self.base_argv(), self.base_env(config=self.config("opencode"))
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("child_spawned=0", stdout)
        self.assertNotIn("check=ok", stdout)
        self.assertEqual(calls, [])
        self.assertEqual(self._snapshot_side_effects(), before)

    def test_forbidden_concrete_or_runtime_policy_selection_fails_before_materialization(self):
        for option in (
            ("--model", "not-a-portable-profile"),
            ("--inherit-model-settings",),
            ("--completion-delivery", "poll"),
            ("--allow-unmanaged-parent-poll",),
        ):
            with self.subTest(option=option):
                before = self._snapshot_side_effects()
                rc, stdout, calls = self.run_owner_in_process(
                    self.base_argv(extra=option), self.base_env()
                )
                self.assertNotEqual(rc, 0)
                self.assertIn("forbidden-flag", stdout)
                self.assertNotIn("check=ok", stdout)
                self.assertEqual(calls, [])
                self.assertEqual(self._snapshot_side_effects(), before)

    def test_managed_parent_rejects_explicit_split_registry_before_usage_or_wrapper(self):
        canonical = self.home / "canonical" / "jobs.log"
        canonical.parent.mkdir()
        canonical.touch()
        before = self._snapshot_side_effects()
        rc, stdout, calls = self.run_owner_in_process(
            self.base_argv(),
            {
                **self.base_env(),
                "AGENT_CODEX_MANAGED_GATEWAY": "1",
                "AGENT_CODEX_MANAGED_PARENT_RUNTIME": "codex",
                "AGENT_DISPATCH_JOBS": str(canonical),
            },
        )
        self.assertEqual(rc, 65)
        self.assertIn("reason=managed-parent-registry-immutable", stdout)
        self.assertIn("child_spawned=0", stdout)
        self.assertEqual(calls, [])
        self.assertEqual(self._snapshot_side_effects(), before)

    def test_managed_parent_accepts_realpath_alias_of_canonical_registry(self):
        canonical = self.home / "canonical" / "jobs.log"
        canonical.parent.mkdir()
        canonical.touch()
        alias = self.home / "jobs-alias.log"
        alias.symlink_to(canonical)
        selected = OWNER._authoritative_jobs(
            {"--jobs": str(alias)},
            {
                "AGENT_CODEX_MANAGED_GATEWAY": "1",
                "AGENT_CODEX_MANAGED_PARENT_RUNTIME": "codex",
                "AGENT_DISPATCH_JOBS": str(canonical),
            },
        )
        self.assertEqual(selected, str(canonical))

    def test_interactive_claude_parent_may_not_start_into_another_registry(self):
        # rewake review R3 M1: the parent's asyncRewake hook trusts one registry;
        # an explicit --jobs elsewhere is refused before spawn, typed and hinted.
        canonical = self.home / "canonical" / "jobs.log"
        canonical.parent.mkdir(exist_ok=True)
        canonical.touch()
        other = self.home / "elsewhere.log"
        other.touch()
        claude = {"AGENT_DISPATCH_CALLER_HARNESS": "claude", "AGENT_DISPATCH_JOBS": str(canonical)}
        self.assertEqual(OWNER._authoritative_jobs({"--jobs": str(canonical)}, claude), str(canonical))
        self.assertEqual(OWNER._authoritative_jobs({}, claude), str(canonical))
        with self.assertRaises(OWNER.OwnerError) as refused:
            OWNER._authoritative_jobs({"--jobs": str(other)}, claude)
        self.assertEqual(str(refused.exception), "explicit-jobs-outside-parent-registry")
        self.assertIn("AGENT_DISPATCH_JOBS", OWNER.hint_for("explicit-jobs-outside-parent-registry"))
        # no inherited registry: only the installed canonical one is accepted
        with mock.patch.object(OWNER, "_canonical_jobs", return_value=str(canonical)):
            self.assertEqual(OWNER._authoritative_jobs({"--jobs": str(canonical)},
                                                       {"AGENT_DISPATCH_CALLER_HARNESS": "claude"}), str(canonical))
            with self.assertRaises(OWNER.OwnerError):
                OWNER._authoritative_jobs({"--jobs": str(other)}, {"AGENT_DISPATCH_CALLER_HARNESS": "claude"})
        # an unmanaged codex caller keeps the previous behaviour
        self.assertEqual(OWNER._authoritative_jobs({"--jobs": str(other)},
                                                   {"AGENT_DISPATCH_CALLER_HARNESS": "codex"}), str(other))

    def test_an_unusable_inherited_registry_refuses_the_claude_launch_before_spawn(self):
        # rewake review R4 M1: the hook trusts nothing when AGENT_DISPATCH_JOBS is
        # set but unusable (symlink, empty, absent, not regular), so the selector
        # refuses the same states -- whether or not an explicit --jobs names the
        # symlink's real file.
        canonical = self.home / "canonical" / "jobs.log"
        canonical.parent.mkdir(exist_ok=True)
        canonical.touch()
        alias = self.home / "alias.log"
        alias.symlink_to(canonical)
        for label, inherited, explicit in (
            ("symlink + realpath explicit", str(alias), str(canonical)),
            ("symlink, no explicit", str(alias), ""),
            ("empty, no explicit", "", ""),
            ("absent file", str(self.home / "absent.log"), ""),
            ("directory", str(self.home), str(self.home)),
        ):
            values = {"--jobs": explicit} if explicit else {}
            env = {"AGENT_DISPATCH_CALLER_HARNESS": "claude", "AGENT_DISPATCH_JOBS": inherited}
            with self.subTest(label=label), self.assertRaises(OWNER.OwnerError) as refused:
                OWNER._authoritative_jobs(values, env)
            self.assertEqual(str(refused.exception), "inherited-registry-unusable")
        self.assertIn("AGENT_DISPATCH_JOBS", OWNER.hint_for("inherited-registry-unusable"))
        self.assertIn("SESSION", OWNER.hint_for("inherited-registry-unusable"))  # R5 m1: a per-command change cannot help
        # top review M2: with no inherited variable, a canonical path that exists
        # as a symlink is refused too; an absent canonical file (first run) is not
        link_canonical = self.home / "canonical-link.log"
        link_canonical.symlink_to(canonical)
        with mock.patch.object(OWNER, "_canonical_jobs", return_value=str(link_canonical)):
            with self.assertRaises(OWNER.OwnerError) as refused:
                OWNER._authoritative_jobs({}, {"AGENT_DISPATCH_CALLER_HARNESS": "claude"})
            self.assertEqual(str(refused.exception), "canonical-registry-unusable")
        with mock.patch.object(OWNER, "_canonical_jobs", return_value=str(self.home / "not-yet" / "jobs.log")):
            self.assertEqual(OWNER._authoritative_jobs({}, {"AGENT_DISPATCH_CALLER_HARNESS": "claude"}), "")
        self.assertIn("symlink", OWNER.hint_for("canonical-registry-unusable"))
        # the same symlink is fine for an unmanaged codex caller, and a managed codex
        # parent still accepts its realpath alias
        self.assertEqual(OWNER._authoritative_jobs({}, {"AGENT_DISPATCH_CALLER_HARNESS": "codex",
                                                        "AGENT_DISPATCH_JOBS": str(alias)}), str(alias))

    def test_no_eligible_candidate_fails_without_wrapper_or_process(self):
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.jobs.write_text(
            "\n".join(
                f"{stamp}\tdone\trepo\t{ROOT}\tx\tnote=dead-session-limit,harness={h}"
                for h in ("claude", "codex")
            ) + "\n", encoding="utf-8"
        )
        before = self._snapshot_side_effects()
        rc, stdout, calls = self.run_owner_in_process(self.base_argv(), self.base_env())
        self.assertNotEqual(rc, 0)
        self.assertIn("reason=no-eligible-candidate", stdout)
        self.assertIn("child_spawned=0", stdout)
        self.assertNotIn("check=ok", stdout)
        self.assertEqual(calls, [])
        self.assertEqual(self._snapshot_side_effects(), before)

    def test_no_eligible_candidate_audit_includes_tap_freshness(self):
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.jobs.write_text(
            "\n".join(
                f"{stamp}\tdone\trepo\t{ROOT}\tx\tnote=dead-session-limit,harness={h}"
                for h in ("claude", "codex")
            ) + "\n", encoding="utf-8"
        )
        freshness = {
            "claude": {
                "basis": "file-mtime", "age_seconds": 12.0,
                "stale_after_seconds": 3600, "observation_time": "unknown",
            }
        }
        report = {
            "scores": {"claude": 42.0, "codex": 80.0, "opencode": 80.0},
            "sources": {"claude": "taps"},
            "freshness": freshness,
        }
        real_run = OWNER.subprocess.run
        wrapper_calls = []

        def reject_wrapper(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and "dispatch-headless.py" in str(cmd[0]):
                wrapper_calls.append(cmd)
                raise AssertionError(f"wrapper invoked unexpectedly: {cmd}")
            return real_run(cmd, *args, **kwargs)

        output = io.StringIO()
        env = self.base_env()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with mock.patch.object(OWNER._capacity, "capacity_report", return_value=report), \
             mock.patch.object(OWNER.subprocess, "run", side_effect=reject_wrapper), \
             mock.patch.dict(os.environ, env, clear=True), \
             contextlib.redirect_stdout(output):
            rc = OWNER.main(self.base_argv())

        stdout = output.getvalue()
        self.assertEqual(rc, 65, stdout)
        self.assertIn("status=unavailable", stdout)
        self.assertIn("eligibility.claude=limited", stdout)
        self.assertIn("eligibility.codex=limited", stdout)
        self.assertIn("capacity_headroom.claude=42.0", stdout)
        self.assertIn("capacity_source.claude=taps", stdout)
        self.assertIn(
            "capacity_freshness.claude=basis:file-mtime;age-seconds:12.0;"
            "stale-after-seconds:3600;observation-time:unknown",
            stdout,
        )
        self.assertIn("reason=no-eligible-candidate", stdout)
        self.assertIn("actual quota from capacity_raw_headroom.* when shown", stdout)
        self.assertIn("child_spawned=0", stdout)
        self.assertEqual(wrapper_calls, [])


class RouteEvidenceOwnerHarnessTest(unittest.TestCase):
    """--route-evidence binds the adapter cascade to the probed harnesses.

    Without it, a usage-limited configured owner falls through to another
    harness and every dispatch-depth-2 launch then fails
    `dispatch-evidence-parent-runtime-mismatch` -- the 2026-08-04 incident with
    the harness field substituted for the transport field.
    """

    def _route(self, payload):
        path = Path(tempfile.mkdtemp()) / "route.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def test_standard_route_reports_its_sealed_parent_harnesses(self):
        path = self._route({"effective_intensity": "standard", "dispatch_evidence": {"tuples": [
            {"parent_harness": "claude", "status": "supported"},
            {"parent_harness": "codex", "status": "unsupported"},
        ]}})
        self.assertEqual(OWNER._sealed_owner_harnesses(path), {"claude"})

    def test_standard_route_exposes_sealed_owner_policy(self):
        policy = {"primary": ["claude", "codex"], "relief": ["opencode"],
                  "last_resort": [], "promote_relief_below": 35}
        path = self._route({"effective_intensity": "standard",
                            "owner_harness_policy": policy,
                            "dispatch_allocation": {"strategy": "capacity-aware", "window": 30,
                                                    "harness_order": ["claude", "codex", "opencode"]},
                            "dispatch_evidence": {"tuples": [
                                {"parent_harness": "claude", "status": "supported"},
                                {"parent_harness": "codex", "status": "supported"},
                            ]}})
        context = OWNER._sealed_owner_context(path)
        self.assertEqual(context["policy"], policy)
        self.assertEqual(context["allocation"]["strategy"], "capacity-aware")

    def test_worktree_local_unsupported_never_selects_an_owner_fallback(self):
        path = self._route({"effective_intensity": "standard", "dispatch_evidence": {"tuples": [
            {"parent_harness": "codex", "status": "unsupported",
             "failure_scope": "exact-worktree", "retry_on_isolated_worktree": 1},
            {"parent_harness": "claude", "status": "supported"},
        ]}})
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._sealed_owner_harnesses(path)
        self.assertEqual(
            str(caught.exception),
            "route-evidence-exact-worktree-reprobe-required",
        )

    def test_user_disabled_harness_is_not_an_automatic_or_explicit_fallback(self):
        path = self._route({
            "effective_intensity": "standard",
            "dispatch_evidence": {"tuples": [
                {
                    "parent_harness": "claude",
                    "status": "unsupported",
                    "failure_scope": "runtime-global",
                    "failure_class": "user-disabled",
                },
                {"parent_harness": "codex", "status": "supported"},
            ]},
        })
        self.assertEqual(OWNER._sealed_owner_harnesses(path), {"codex"})

    def test_quick_route_uses_its_registered_headless_candidates(self):
        # quick seals no depth-2 tuples; reading `dispatch_evidence` here would
        # report "no supported owner harness" for a perfectly valid route.
        path = self._route({"effective_intensity": "quick", "dispatch_evidence": None,
                            "registered_headless_candidates": [
                                {"harness": "codex", "status": "supported"},
                                {"harness": "claude", "status": "unsupported"}]})
        self.assertEqual(OWNER._sealed_owner_harnesses(path), {"codex"})

    def test_standard_frame_selects_child_harness_without_owner_policy(self):
        path = self._route({"effective_intensity": "standard",
                            "dispatch_evidence": {"tuples": [
                                {"parent_harness": "claude", "child_harness": "codex",
                                 "status": "supported"}]},
                            "owner_harness_policy": {"primary": ["claude"]}})
        context = OWNER._sealed_owner_context(path, worker_type="frame")
        # A frame leg is eligible on the harness its owner may use (parent) and on the one its
        # own launch was checked for (child): `route_authority.depth1_supported_harnesses`.
        self.assertEqual(context["harnesses"], {"claude", "codex"})
        self.assertIsNone(context["policy"])

    def _frame_route(self, node_policy="unset", **override):
        frame = {"id": "frame", "unit": "plan/frame", "dispatch_depth": 1, "worker_type": "frame",
                 "model_profile": "deep", "role": "deep maker"}
        if node_policy != "unset":
            frame["harness_policy"] = node_policy
        payload = {"effective_intensity": "standard",
                   "dispatch_evidence": {"tuples": [
                       {"parent_harness": "claude", "child_harness": "claude", "status": "supported"},
                       {"parent_harness": "claude", "child_harness": "opencode", "status": "supported"}]},
                   "dispatch_allocation": {"strategy": "balanced", "window": 30,
                                           "harness_order": ["claude", "codex", "opencode"]},
                   "nodes": [frame]}
        payload.update(override)
        return self._route(payload)

    def test_frame_reads_the_policy_sealed_on_its_own_node(self):
        policy = {"primary": ["opencode"], "relief": [], "last_resort": [], "promote_relief_below": 0}
        context = OWNER._sealed_owner_context(
            self._frame_route(policy), worker_type="frame", route_node="frame")
        self.assertEqual(context["policy"], policy)
        self.assertEqual(context["harnesses"], {"claude", "opencode"})
        # An older route seals none: the live policy keeps being read.
        old = OWNER._sealed_owner_context(self._frame_route(), worker_type="frame", route_node="frame")
        self.assertIsNone(old["policy"])
        # An unknown node id is not another node's policy.
        other = OWNER._sealed_owner_context(
            self._frame_route(policy), worker_type="frame", route_node="frame-alternative")
        self.assertIsNone(other["policy"])
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._sealed_owner_context(
                self._frame_route({"primary": "opencode"}), worker_type="frame", route_node="frame")
        self.assertEqual(str(caught.exception), "route-evidence-owner-policy-malformed")

    def test_standard_package_owner_uses_registered_headless_candidates(self):
        path = self._route({"effective_intensity": "standard", "dispatch_evidence": None,
                            "registered_headless_candidates": [
                                {"harness": "codex", "status": "supported"},
                                {"harness": "claude", "status": "unsupported"}]})
        self.assertEqual(OWNER._sealed_owner_harnesses(path), {"codex"})

    def test_direct_route_has_no_owner_to_bind(self):
        path = self._route({"effective_intensity": "direct", "dispatch_evidence": None})
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._sealed_owner_harnesses(path)
        self.assertEqual(str(caught.exception), "route-evidence-direct-route-has-no-owner")

    def test_owner_route_env_is_exported_for_every_intensity(self):
        """quick used to skip these, leaving its owner to guess the route file path."""
        binding = SimpleNamespace(
            route_file="/w/.agent_reports/.runtime/routes/rt-abc123.json",
            route_id="rt-abc123", route_hash="sha256:abc123",
        )
        env = OWNER.export_owner_route_env({}, binding)
        self.assertEqual(env["AGENT_OWNER_ROUTE_FILE"], binding.route_file)
        self.assertEqual(env["AGENT_OWNER_ROUTE_ID"], binding.route_id)
        self.assertEqual(env["AGENT_OWNER_ROUTE_HASH"], binding.route_hash)

    def test_a_one_shot_owner_forwards_the_route_but_must_not_also_export_the_env(self):
        """Both signals at once is what the adapters refuse.

        The adapters read "env binding present" as "this is a standard+ owner"
        and raise `owner-route-binding-tuple-invalid` if a route file argument
        comes with it, so an owner that makes the work itself must pick exactly one
        channel. v2.109.2 set both and every quick owner died at launch. The owner is
        read from the route's nodes, so the middle cell (`solo·standard`, an owner that
        also starts a review) takes the same channel as quick; a team conductor takes the
        other. The behaviour is observed, not the source text.
        """
        from unittest import mock
        from contextlib import redirect_stdout
        owner = {"id": "one-shot", "unit": "_kernel/owner", "dispatch_depth": 1}
        review = {"id": "impl-review", "unit": "qa/code-review", "dispatch_depth": 2}
        routes = {
            "quick": ({"effective_intensity": "quick", "nodes": [owner]}, "quick", True),
            "middle cell": ({"effective_intensity": "standard", "nodes": [review, owner]}, "standard", True),
            "team conductor": ({"effective_intensity": "standard",
                                "nodes": [{"id": "plan", "unit": "code/plan", "dispatch_depth": 2},
                                          {"id": "report", "unit": "_kernel/owner", "dispatch_depth": 1,
                                           "terminal": True}],
                                "dispatch_evidence": {"tuples": [{"parent_harness": "codex", "child_harness": "codex",
                                                                  "status": "supported"}]}}, "standard", False),
        }
        for label, (extra, intensity, by_argument) in routes.items():
            with self.subTest(label):
                path = Path(tempfile.mkdtemp()) / "route.json"
                path.write_text(json.dumps({
                    "slug": "probe", "capability": "autopilot-code", "capability_mode": "audit", "cwd": str(ROOT),
                    "owner_model_profile": "balanced-deep",
                    "registered_headless_candidates": [{"harness": "codex", "status": "supported"}],
                    "owner_harness_policy": {"primary": ["codex"], "relief": [], "last_resort": [],
                                             "promote_relief_below": 0},
                    "dispatch_allocation": {"strategy": "balanced", "window": 30, "harness_order": ["codex"],
                                            "usage_gate_used_percent": 90},
                    **extra}), encoding="utf-8")
                jobs = path.parent / "jobs.log"; jobs.touch()
                binding = SimpleNamespace(route_file=str(path), route_id="rt-x", route_hash="sha256:x",
                                          route_node="one-shot", registry_digest="sha256:r",
                                          write_scope="source-scoped", completion_gate="quick-complete")
                launches = []
                derive = mock.Mock(return_value=binding)
                validate = mock.Mock(return_value=binding)
                with mock.patch.object(OWNER.subprocess, "run",
                                       side_effect=lambda cmd, **kw: (launches.append((cmd, kw.get("env") or {})),
                                                                      SimpleNamespace(returncode=0))[1]), \
                     mock.patch.object(OWNER, "_usage", return_value={"claude": "ok", "codex": "ok", "opencode": "ok"}), \
                     mock.patch.object(OWNER._capacity, "capacity_scores",
                                       return_value={"claude": 80.0, "codex": 80.0, "opencode": 80.0}), \
                     mock.patch.object(OWNER, "derive_quick_owner_binding", derive), \
                     mock.patch.object(OWNER, "validate_owner_route_binding", validate), \
                     mock.patch("artifact_producer.prepare_route_artifact_env", return_value={}), \
                     mock.patch.dict(os.environ, _isolated_env({"AGENT_DISPATCH_JOBS": str(jobs)}), clear=True), \
                     redirect_stdout(io.StringIO()) as out:
                    rc = OWNER.main(["--dry-run", "--route-evidence", str(path), "--intensity", intensity,
                                     "--model-profile", "balanced-deep", "--prompt-text", "probe"])
                self.assertEqual(rc, 0, out.getvalue())
                (cmd, env), = launches
                # exactly one channel carries the route: the argument for an owner that makes the work, the env for the rest
                self.assertEqual("--route-file" in cmd, by_argument)
                self.assertEqual(derive.called, by_argument)
                self.assertEqual(validate.called, not by_argument)
                self.assertEqual("AGENT_OWNER_ROUTE_FILE" in env, not by_argument)

    def test_selector_only_option_never_reaches_the_wrapper(self):
        _, _, forwarded, evidence, _ = OWNER._parse([
            "--route-evidence", "/tmp/r.json", "--worktree", "/w", "--slug", "s",
            "--capability", "autopilot-code", "--capability-mode", "dev", "--qa", "standard",
            "--intensity", "standard", "--dispatch-depth", "1", "--worker-type", "owner",
            "--assigned-contract", "autopilot-code", "--owner", "autopilot-code",
            "--model-profile", "deep", "--dry-run"])
        self.assertEqual(evidence, "/tmp/r.json")
        self.assertNotIn("--route-evidence", forwarded)
        self.assertNotIn("/tmp/r.json", forwarded)



class RegisteredReviewerLaunchTest(unittest.TestCase):
    """SD-OPEN-40: a depth-1 independent reviewer may be a review worker.

    Before this, `dispatch-owner.py` refused every tuple but
    `--dispatch-depth 1 --worker-type owner`, and stage dispatch only launches a
    review worker that is bound to a route node. An ad-hoc independent review --
    the kind a session runs on its own branch -- therefore had exactly one
    reachable shape: `worker_type=owner`. That is the self-declaration
    SD-OPEN-41(b)'s marker gate has to downgrade, so the degraded path was the
    only path, and "degraded" would have described normal practice rather than
    an exception.
    """

    _BASE = [
        "--worktree", "/w", "--slug", "s", "--capability", "autopilot-code",
        "--capability-mode", "dev", "--qa", "standard", "--intensity", "standard",
        "--dispatch-depth", "1", "--assigned-contract", "autopilot-code",
        "--owner", "autopilot-code", "--model-profile", "deep", "--dry-run",
    ]

    def _parse(self, *extra):
        return OWNER._parse([*self._BASE, *extra])

    def test_action_start_is_the_same_request_as_start(self):
        base = [*(arg for arg in self._BASE if arg != "--dry-run"), "--worker-type", "review", "--unit", "qa/code-review"]
        for spelling in (["--action", "start"], ["--action=start"]):
            with self.subTest(spelling=spelling):
                _, _, forwarded, _, _ = OWNER._parse([*base, *spelling])
                self.assertIn("--start", forwarded)
                self.assertNotIn("--action", forwarded)
        with self.assertRaises(OWNER.OwnerError):
            OWNER._parse([*base, "--action", "launch"])

    def test_a_review_tuple_launches_when_it_names_a_catalog_unit(self):
        _, values, forwarded, _, _ = self._parse(
            "--worker-type", "review", "--unit", "qa/code-review")
        self.assertEqual(values["--worker-type"], "review")
        # The unit has to reach the wrapper: it is what selects the persona the
        # reviewer reads, and it is the field the completion gate later checks.
        self.assertIn("--unit", forwarded)
        self.assertIn("qa/code-review", forwarded)

    def test_a_frame_launch_needs_all_four_artifact_scope_variables(self):
        # OPERATIONS §5.10b used to ask depth-0, in prose, to export all four
        # before every frame launch. The launch checks it now: any subset is
        # refused at the caller, naming exactly what is missing.
        four = {name: "/fixture/" + name.lower() for name in OWNER._FRAME_ARTIFACT_ENV}
        for dropped in OWNER._FRAME_ARTIFACT_ENV:
            with self.subTest(dropped=dropped), mock.patch.dict(os.environ, four):
                del os.environ[dropped]
                with self.assertRaises(OWNER.OwnerError) as caught:
                    self._parse("--worker-type", "frame", "--unit", "plan/frame")
                self.assertEqual(str(caught.exception), "frame-artifact-scope-missing:" + dropped)
        with mock.patch.dict(os.environ, four):
            _, values, _, _, _ = self._parse("--worker-type", "frame", "--unit", "plan/frame")
        self.assertEqual(values["--worker-type"], "frame")
        # owner and review launches are untouched by the frame-only check
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in OWNER._FRAME_ARTIFACT_ENV:
                os.environ.pop(name, None)
            self._parse("--worker-type", "review", "--unit", "qa/code-review")

    def test_a_review_tuple_without_a_unit_is_refused(self):
        # `worker_type=review` with no unit reaches the mode contract as
        # `missing-dispatch-worker-mode` after the process is already
        # committed; refusing here keeps the failure at the caller.
        with self.assertRaises(OWNER.OwnerError) as caught:
            self._parse("--worker-type", "review")
        self.assertIn("review-worker-unit-required", str(caught.exception))

    def test_a_review_worker_may_not_borrow_the_owner_unit(self):
        for unit, expected in (
            ("_kernel/owner", "review-worker-unit-reserved"),
            ("_kernel/resource", "review-worker-unit-reserved"),
            ("Not A Unit", "invalid-review-worker-unit"),
        ):
            with self.subTest(unit):
                with self.assertRaises(OWNER.OwnerError) as caught:
                    self._parse("--worker-type", "review", "--unit", unit)
                self.assertIn(expected, str(caught.exception))

    def test_a_route_bound_review_node_is_not_launched_from_here(self):
        # One node, one launch path. Stage dispatch owns a review node with its
        # binding; accepting route evidence here would let two paths claim it.
        with self.assertRaises(OWNER.OwnerError) as caught:
            self._parse("--worker-type", "review", "--unit", "qa/code-review",
                        "--route-evidence", "/tmp/r.json")
        self.assertIn("review-worker-route-evidence-unsupported", str(caught.exception))

    def test_every_other_worker_type_is_still_refused(self):
        for worker_type in ("stage", "support", "conductor", ""):
            with self.subTest(worker_type):
                with self.assertRaises(OWNER.OwnerError) as caught:
                    self._parse("--worker-type", worker_type or "-",
                                "--unit", "qa/code-review")
                self.assertIn("owner-tuple-required", str(caught.exception))

    def test_the_owner_tuple_is_unchanged(self):
        _, values, _, _, _ = self._parse("--worker-type", "owner")
        self.assertEqual(values["--worker-type"], "owner")
        with self.assertRaises(OWNER.OwnerError) as caught:
            self._parse("--worker-type", "owner", "--unit", "qa/code-review")
        self.assertIn("invalid-owner-unit", str(caught.exception))
        # depth is still pinned for both types
        for worker_type, unit in (("owner", None), ("review", "qa/code-review")):
            with self.subTest(worker_type):
                extra = ["--worker-type", worker_type]
                if unit:
                    extra += ["--unit", unit]
                argv = [a for a in self._BASE]
                argv[argv.index("--dispatch-depth") + 1] = "2"
                with self.assertRaises(OWNER.OwnerError) as caught:
                    OWNER._parse([*argv, *extra])
                self.assertIn("owner-tuple-required", str(caught.exception))

    def test_a_unit_must_be_in_the_catalog_not_merely_shaped_like_one(self):
        # Round 1 (10b): the comment says "catalog persona" while the regex
        # accepted any lowercase pair, so `foo/bar` passed.
        with self.assertRaises(OWNER.OwnerError) as caught:
            self._parse("--worker-type", "review", "--unit", "foo/bar")
        self.assertIn("unknown-review-worker-unit", str(caught.exception))
        # and a real one still passes
        _, values, _, _, _ = self._parse(
            "--worker-type", "review", "--unit", "qa/code-review")
        self.assertEqual(values["--unit"], "qa/code-review")

    def test_an_equal_form_flag_reaches_the_wrapper_exactly_once(self):
        # Round 1 (10): the equal-form branch appended and then fell through to
        # the unconditional append, so every `--flag=value` was forwarded twice.
        # Pre-existing for `_REQUIRED`, and this branch widened it to `--unit`.
        # Harmless while all three wrappers parse these as plain `store`, and one
        # `action="append"` away from not being. Nothing pinned `forwarded`.
        argv = [
            "--worktree=/w", "--slug=s", "--capability=autopilot-code",
            "--capability-mode=dev", "--qa=standard", "--intensity=standard",
            "--dispatch-depth=1", "--worker-type=review",
            "--unit=qa/code-review", "--assigned-contract=autopilot-code",
            "--owner=autopilot-code", "--model-profile=deep", "--dry-run",
        ]
        _, _, forwarded, _, _ = OWNER._parse(argv)
        flags = [a.split("=", 1)[0] for a in forwarded if a.startswith("--")]
        duplicates = sorted({f for f in flags if flags.count(f) > 1})
        self.assertEqual(duplicates, [], f"forwarded twice: {duplicates}")
        for arg in argv:
            self.assertIn(arg, forwarded)

    def test_the_split_form_is_unchanged_by_that_fix(self):
        # The split form already `continue`d; the fix must not disturb it.
        # Count FLAGS, not tokens: distinct split-form flags legitimately share
        # a value (`--capability` and `--assigned-contract` are both
        # `autopilot-code`, `--qa` and `--intensity` both `standard`), so a
        # token-level uniqueness assertion fails on correct output.
        _, values, forwarded, _, _ = self._parse(
            "--worker-type", "review", "--unit", "qa/code-review")
        self.assertEqual(values["--worker-type"], "review")
        flags = [a.split("=", 1)[0] for a in forwarded if a.startswith("--")]
        duplicates = sorted({f for f in flags if flags.count(f) > 1})
        self.assertEqual(duplicates, [], f"forwarded twice: {duplicates}")



class RouteDerivedOwnerTupleTest(unittest.TestCase):
    """--route-evidence fills the owner tuple the route already states.

    Measured 2026-09-09 (surface-reduction cycle, priority 4): launching one
    review owner took a 14-flag command whose values were all readable from
    the sealed route, and the selector refused 32 times in one session for
    argument mistakes it could have resolved itself. A full explicit tuple is
    still parsed as before; only a gap opens the route.
    """

    def _route(self, **override):
        payload = {
            "effective_intensity": "quick", "slug": "review-r1", "capability": "autopilot-code",
            "capability_mode": "audit", "cwd": "/w/tree", "owner_model_profile": "balanced-deep",
            "registered_headless_candidates": [{"harness": "codex", "status": "supported"}],
        }
        payload.update(override)
        path = Path(tempfile.mkdtemp()) / "route.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def test_prompt_only_launch_derives_the_whole_owner_tuple(self):
        path = self._route()
        _, values, forwarded, evidence, derived = OWNER._parse(
            ["--start", "--route-evidence", path, "--prompt-file", "/p.md"])
        self.assertEqual(evidence, path)
        self.assertEqual(values["--worktree"], "/w/tree")
        self.assertEqual(values["--slug"], "review-r1")
        self.assertEqual(values["--capability"], "autopilot-code")
        self.assertEqual(values["--capability-mode"], "audit")
        self.assertEqual(values["--intensity"], "quick")
        self.assertEqual(values["--model-profile"], "balanced-deep")
        self.assertEqual(values["--dispatch-depth"], "1")
        self.assertEqual(values["--worker-type"], "owner")
        self.assertEqual(values["--owner"], "autopilot-code")
        self.assertEqual(values["--assigned-contract"], "autopilot-code")
        self.assertEqual(sorted(derived), sorted(list(OWNER._ROUTE_FIELDS) + ["--assigned-contract", "--dispatch-depth", "--owner", "--worker-type"]))
        # every derived value reaches the wrapper as a real flag pair
        for flag in derived:
            self.assertIn(flag, forwarded)
            self.assertEqual(forwarded[forwarded.index(flag) + 1], values[flag])
        self.assertNotIn("--route-evidence", forwarded)
        self.assertNotIn("--qa", values)  # the wrapper derives it from --intensity

    def test_explicit_flags_win_and_are_not_re_forwarded(self):
        path = self._route()
        _, values, forwarded, _, derived = OWNER._parse(
            ["--start", "--route-evidence", path, "--slug", "my-name", "--model-profile", "deep", "--prompt-file", "/p.md"])
        self.assertEqual(values["--slug"], "my-name")
        self.assertEqual(values["--model-profile"], "deep")
        self.assertNotIn("--slug", derived)
        self.assertNotIn("--model-profile", derived)
        self.assertEqual(forwarded.count("--slug"), 1)
        self.assertEqual(forwarded.count("--model-profile"), 1)

    def test_a_sealed_field_that_contradicts_the_route_is_refused_typed(self):
        path = self._route()
        for flag, wrong in (("--capability", "autopilot-research"), ("--capability-mode", "dev"),
                            ("--intensity", "standard"), ("--worktree", "/elsewhere")):
            with self.subTest(flag=flag):
                with self.assertRaises(OWNER.OwnerError) as caught:
                    OWNER._parse(["--start", "--route-evidence", path, flag, wrong, "--prompt-file", "/p.md"])
                self.assertEqual(str(caught.exception), f"route-evidence-arg-mismatch:{flag}")

    def test_the_same_worktree_spelled_differently_is_not_a_mismatch(self):
        path = self._route()
        _, values, _, _, _ = OWNER._parse(
            ["--start", "--route-evidence", path, "--worktree", "/w/./tree/", "--prompt-file", "/p.md"])
        self.assertEqual(values["--worktree"], "/w/./tree/")

    def test_a_full_explicit_tuple_never_opens_the_route_file(self):
        # Compatibility: the pure-parse callers pass a path that does not exist.
        base = RegisteredReviewerLaunchTest._BASE
        _, values, _, evidence, derived = OWNER._parse(
            [*base, "--worker-type", "owner", "--route-evidence", "/nonexistent/route.json"])
        self.assertEqual(evidence, "/nonexistent/route.json")
        self.assertEqual(derived, [])
        self.assertEqual(values["--qa"], "standard")

    def test_a_direct_route_cannot_launch_an_owner(self):
        path = self._route(effective_intensity="direct")
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._parse(["--start", "--route-evidence", path, "--prompt-file", "/p.md"])
        self.assertEqual(str(caught.exception), "route-evidence-direct-route-has-no-owner")

    def test_a_route_lacking_a_field_still_reports_exactly_that_gap(self):
        path = self._route(owner_model_profile=None)
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._parse(["--start", "--route-evidence", path, "--prompt-file", "/p.md"])
        self.assertEqual(str(caught.exception), "missing-required:--model-profile")

    def test_an_unreadable_route_is_typed_not_a_traceback(self):
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._parse(["--start", "--route-evidence", "/nonexistent/route.json", "--prompt-file", "/p.md"])
        self.assertTrue(str(caught.exception).startswith("route-evidence-unreadable:"))

    def test_a_review_worker_does_not_borrow_the_owner_tuple_from_a_route(self):
        path = self._route()
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._parse(["--start", "--route-evidence", path, "--worker-type", "review",
                          "--unit", "qa/code-review", "--prompt-file", "/p.md"])
        # nothing was derived: the very first refusal is the plain missing list
        self.assertTrue(str(caught.exception).startswith("missing-required:"))

    def test_without_route_evidence_the_full_tuple_is_still_required(self):
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._parse(["--start", "--prompt-file", "/p.md"])
        self.assertTrue(str(caught.exception).startswith("missing-required:"))
        # `--qa` is not a user-facing axis (CONVENTIONS §1.1): it is derived
        # from `--intensity` via resolve_qa, never listed as missing.
        self.assertNotIn("--qa", str(caught.exception))

    def test_qa_not_required_without_route_evidence(self):
        # Not forwarded: the wrapper derives the identical value from the
        # --intensity already in `forwarded` (resolve_qa is the single SoT).
        _, values, forwarded, _, _ = OWNER._parse(
            ["--dry-run", "--worktree", "/w", "--slug", "s", "--capability", "autopilot-code",
             "--capability-mode", "dev", "--intensity", "thorough", "--dispatch-depth", "1",
             "--worker-type", "owner", "--owner", "autopilot-code",
             "--assigned-contract", "autopilot-code", "--model-profile", "balanced-deep"])
        self.assertEqual(values["--qa"], "thorough")
        self.assertNotIn("--qa", forwarded)

    def test_explicit_qa_mismatch_refused(self):
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._parse(
                ["--dry-run", "--worktree", "/w", "--slug", "s", "--capability", "autopilot-code",
                 "--capability-mode", "dev", "--qa", "standard", "--intensity", "quick",
                 "--dispatch-depth", "1", "--worker-type", "owner", "--owner", "autopilot-code",
                 "--assigned-contract", "autopilot-code", "--model-profile", "balanced-deep"])
        self.assertEqual(str(caught.exception), "qa-intensity-mismatch explicit=standard derived=quick")


class FrameModelRoleHandoffTest(unittest.TestCase):
    _route = RouteDerivedOwnerTupleTest._route

    def setUp(self):
        opencode_enabled_fixture.use(self)
        self.env = mock.patch.dict(os.environ, {
            name: "/fixture/" + name.lower() for name in OWNER._FRAME_ARTIFACT_ENV
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _args(self, node="frame", **overrides):
        path = self._route(nodes=[{"id": node, "role": "deep maker", "model_profile": "deep"}], **overrides)
        return ["--dry-run", "--route-evidence", path, "--route-node", node,
                "--worker-type", "frame", "--unit", "plan/frame", "--prompt-text", "probe"]

    def test_route_node_alone_supplies_frame_identity_without_copied_environment(self):
        path = self._route(nodes=[{"id": "frame", "role": "deep maker", "model_profile": "light",
                                 "unit": "plan/frame", "dispatch_depth": 1, "worker_type": "frame",
                                 "launch_authority": "depth-0"}])
        with mock.patch.dict(os.environ, {}, clear=True):
            _, values, forwarded, _, _ = OWNER._parse([
                "--start", "--route-evidence", path, "--route-node", "frame", "--prompt-text", "probe"])
        self.assertEqual(values["--worker-type"], "frame")
        self.assertEqual(values["--unit"], "plan/frame")
        self.assertEqual(values["--dispatch-depth"], "1")
        for harness in ("codex", "claude", "opencode"):
            spec = importlib.util.spec_from_file_location("frame_identity_" + harness,
                ROOT / "adapters" / harness / "bin" / "dispatch-headless.py")
            adapter = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = adapter
            spec.loader.exec_module(adapter)
            args = adapter.parser().parse_args(forwarded)
            self.assertEqual(args.worker_type, "frame")
            self.assertEqual(args.dispatch_depth, 1)
            self.assertEqual(adapter.resolve_model_settings(args)["profile"], "light")

    def test_a_lookup_unit_leg_is_launched_as_support_only_from_its_route_node(self):
        # G1: `general/explore` is a `support` unit; the one leg of its unit route starts at depth 1 through the
        # same selector, on the three harnesses. Route-free (or without its node) a support tuple stays refused.
        path = self._route(nodes=[{"id": "unit", "role": "fast tool worker", "model_profile": "light",
                                 "unit": "general/explore", "dispatch_depth": 1, "worker_type": "support",
                                 "launch_authority": "depth-0"}])
        with mock.patch.dict(os.environ, {}, clear=True):
            _, values, forwarded, _, _ = OWNER._parse([
                "--start", "--route-evidence", path, "--route-node", "unit", "--prompt-text", "probe"])
            for argv in (["--start", "--worker-type", "support", "--unit", "general/explore", "--dispatch-depth", "1",
                          "--route-evidence", path],
                         ["--start", "--worker-type", "support", "--unit", "general/explore", "--dispatch-depth", "1",
                          "--route-node", "unit"]):
                with self.assertRaises(OWNER.OwnerError, msg=argv):
                    OWNER._parse([*argv, "--prompt-text", "probe"])
        self.assertEqual((values["--worker-type"], values["--unit"], values["--dispatch-depth"]),
                         ("support", "general/explore", "1"))
        for harness in ("codex", "claude", "opencode"):
            with self.subTest(harness=harness):
                spec = importlib.util.spec_from_file_location("lookup_leg_" + harness,
                    ROOT / "adapters" / harness / "bin" / "dispatch-headless.py")
                adapter = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = adapter
                spec.loader.exec_module(adapter)
                args = adapter.parser().parse_args(forwarded)
                self.assertEqual((args.worker_type, args.dispatch_depth), ("support", 1))
                self.assertEqual(adapter.resolve_model_settings(args)["profile"], "light")

    def test_a_route_leg_never_inherits_its_callers_route_environment(self):
        # A unit route opened from inside an owner: the caller's route variables are in the selector's
        # environment, and the wrapper reads them as "this is an owner bundle" and refuses any other start. The
        # frame, review and lookup (`support`) legs all start without them; the owner's own start keeps them.
        import artifact_producer
        parent = {"AGENT_OWNER_ROUTE_FILE": "/parent/owner-route.json", "AGENT_OWNER_ROUTE_ID": "rt-parent",
                  "AGENT_OWNER_ROUTE_HASH": "sha256:parent", "AGENT_ROUTE_FILE": "/parent/route.json",
                  "AGENT_ROUTE_ID": "rt-parent", "AGENT_ROUTE_NODE": "one-shot"}
        for worker_type, unit in (("frame", "plan/frame"), ("review", "qa/code-review"),
                                  ("support", "general/explore")):
            with self.subTest(worker_type=worker_type):
                path = self._route(nodes=[{"id": "unit", "role": "fast tool worker", "model_profile": "light",
                                         "unit": unit, "dispatch_depth": 1, "worker_type": worker_type,
                                         "launch_authority": "depth-0"}])
                jobs = Path(path).parent / "jobs.log"
                jobs.touch()
                binding = SimpleNamespace(route_file=path, route_id="rt-x", route_hash="sha256:x",
                                          route_node="unit", registry_digest="sha256:test",
                                          write_scope=str(Path(path).parent), completion_gate="test")
                harnesses = ("claude", "codex", "opencode")
                with mock.patch.object(OWNER, "_load_defaults", return_value=({
                         "schema_version": 3, "harnesses": {"enabled": list(harnesses)}}, [])), \
                     mock.patch.object(OWNER._defaults, "query_profile_policy", return_value={
                         "primary": list(harnesses), "relief": [], "last_resort": [], "promote_relief_below": 0}), \
                     mock.patch.object(OWNER, "_usage", return_value={h: "ok" for h in harnesses}), \
                     mock.patch.object(OWNER._allocation, "attempt_counts", return_value={h: 0 for h in harnesses}), \
                     mock.patch.object(OWNER._capacity, "capacity_report", return_value={
                         "scores": {h: 80.0 for h in harnesses}, "sources": {h: "test" for h in harnesses}}), \
                     mock.patch.object(OWNER, "derive_frame_route_binding", return_value=binding), \
                     mock.patch.object(artifact_producer, "prepare_route_artifact_env", return_value={}), \
                     mock.patch.object(OWNER, "select_launch_lifecycle", return_value="detached"), \
                     mock.patch.object(OWNER, "run_owner_wrapper", return_value=0) as wrapper, \
                     mock.patch.dict(os.environ, _isolated_env({"AGENT_DISPATCH_JOBS": str(jobs), **parent}),
                                     clear=True), \
                     contextlib.redirect_stdout(io.StringIO()) as out:
                    rc = OWNER.main(["--start", "--route-evidence", path, "--route-node", "unit",
                                     "--prompt-text", "probe"])
                self.assertEqual(rc, 0, out.getvalue())
                env = wrapper.call_args.args[1]
                self.assertEqual({key for key in parent if key in env}, set(), env)

    def test_actual_adapter_parsers_and_resolvers_consume_the_selected_node_role(self):
        for node in ("frame", "frame-alternative"):
            _, values, forwarded, _, _ = OWNER._parse(self._args(node))
            self.assertEqual(values["--model-profile"], "deep")
            for harness in ("codex", "claude", "opencode"):
                with self.subTest(node=node, harness=harness):
                    path = ROOT / "adapters" / harness / "bin" / "dispatch-headless.py"
                    spec = importlib.util.spec_from_file_location("frame_role_" + harness, path)
                    adapter = importlib.util.module_from_spec(spec)
                    sys.modules[spec.name] = adapter
                    spec.loader.exec_module(adapter)
                    args = adapter.parser().parse_args(forwarded)
                    # No fake role/profile resolver: use the adapter's actual profile selection.
                    settings = adapter.resolve_model_settings(args)
                    self.assertEqual(settings["role"], "deep maker")
                    self.assertEqual(settings["profile"], "deep")
                    args.model_role = None
                    with self.assertRaises(adapter.ModelSelectionError) as caught:
                        adapter.resolve_model_settings(args)
                    self.assertEqual(caught.exception.reason, "model-profile-role-required")

    def test_explicit_complete_tuple_still_gets_the_sealed_role(self):
        args = self._args() + ["--worktree", "/w/tree", "--slug", "s", "--capability", "autopilot-code",
            "--capability-mode", "audit", "--intensity", "quick",
            "--dispatch-depth", "1", "--assigned-contract", "autopilot-code",
            "--owner", "autopilot-code", "--model-profile", "deep"]
        _, values, forwarded, _, _ = OWNER._parse(args)
        self.assertEqual(values["--model-role"], "deep maker")
        self.assertEqual(forwarded.count("--model-role"), 1)

    def test_caller_cannot_replace_either_sealed_model_axis(self):
        for flag, value in (("--model-role", "fast reviewer"), ("--model-profile", "light")):
            with self.subTest(flag=flag), self.assertRaises(OWNER.OwnerError) as caught:
                OWNER._parse(self._args() + [flag, value])
            self.assertEqual(str(caught.exception), "route-evidence-arg-mismatch:" + flag)

    def test_a_missing_sealed_role_cannot_be_supplied_by_the_caller(self):
        path = self._route(nodes=[{"id": "frame", "model_profile": "deep"}])
        with self.assertRaises(OWNER.OwnerError) as caught:
            OWNER._parse(["--dry-run", "--route-evidence", path, "--route-node", "frame",
                          "--worker-type", "frame", "--unit", "plan/frame", "--model-role", "deep maker"])
        self.assertEqual(str(caught.exception), "route-node-model-setting-missing:--model-role")


class RefusalHintTest(unittest.TestCase):
    """Every typed refusal that has a known next step prints it as `hint=`."""

    def _run(self, argv):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_")}
        proc = subprocess.run([sys.executable, str(SELECTOR), *argv], text=True,
                              capture_output=True, env=env, check=False)
        return proc.returncode, proc.stdout

    def test_missing_required_prints_the_short_and_long_forms(self):
        rc, out = self._run(["--start", "--prompt-file", "/p.md"])
        self.assertEqual(rc, 65)
        self.assertIn("reason=missing-required:", out)
        self.assertRegex(out, r"(?m)^hint=with --route-evidence <route\.json> pass only --prompt-file")
        self.assertIn("child_spawned=0", out)
        # the hint follows the receipt so existing consumers see the same prefix
        self.assertLess(out.index("child_spawned=0"), out.index("hint="))

    def test_direct_route_hint_names_the_shapes_that_have_an_owner(self):
        path = Path(tempfile.mkdtemp()) / "route.json"
        path.write_text(json.dumps({"effective_intensity": "direct"}), encoding="utf-8")
        rc, out = self._run(["--start", "--route-evidence", str(path), "--prompt-file", "/p.md"])
        self.assertEqual(rc, 65)
        self.assertIn("reason=route-evidence-direct-route-has-no-owner", out)
        self.assertIn("hint=a direct route runs inline; compose --shape solo", out)

    def test_a_route_sealed_for_an_excluded_harness_names_the_policy(self):
        # 2026-09-10: a route sealed for a harness the user's policy omits was
        # refused `no-eligible-route-evidence-candidate`, whose hint blames a
        # usage limit, gating, or capacity -- while the same receipt printed
        # `eligibility.<harness>=ok`. Name the real reason instead.
        route = {
            "effective_intensity": "quick", "slug": "policy-excluded",
            "capability": "autopilot-code", "capability_mode": "audit",
            "cwd": "/w/tree", "owner_model_profile": "balanced-deep",
            "owner_harness_policy": {"primary": ["claude"], "relief": [],
                                     "last_resort": [], "promote_relief_below": 0},
            "dispatch_allocation": {"strategy": "balanced", "window": 30,
                                    "harness_order": ["claude", "codex", "opencode"]},
            "registered_headless_candidates": [{"harness": "opencode", "status": "supported"}],
        }
        path = Path(tempfile.mkdtemp()) / "route.json"
        path.write_text(json.dumps(route), encoding="utf-8")
        rc, out = self._run(["--start", "--route-evidence", str(path), "--prompt-file", "/p.md"])
        self.assertEqual(rc, 65)
        self.assertIn("reason=route-evidence-candidates-outside-policy", out)
        self.assertIn("configured_candidates=\n", out + "\n")     # nothing was a candidate
        self.assertRegex(out, r"(?m)^hint=the route sealed no harness this user's policy admits")
        self.assertIn("enables claude for this model profile", out)  # the substitution ran
        self.assertNotIn("<policy-harnesses>", out)
        self.assertIn("child_spawned=0", out)
        # a route sealed for a harness the policy *does* admit keeps the old
        # verdict when that harness is merely unusable
        route["registered_headless_candidates"] = [{"harness": "claude", "status": "supported"}]
        path.write_text(json.dumps(route), encoding="utf-8")
        rc2, out2 = self._run(["--start", "--route-evidence", str(path), "--prompt-file", "/p.md"])
        self.assertNotIn("route-evidence-candidates-outside-policy", out2)

    def test_every_hint_key_is_a_reason_the_selector_can_emit(self):
        # Astra final review m2: searching the whole source was a tautology,
        # because the keys appear in the _HINTS table itself. Search only the
        # code outside that table.
        src = Path(SELECTOR).read_text(encoding="utf-8")
        head, _, rest = src.partition("_HINTS = {")
        _, _, tail = rest.partition("\n}\n")
        code = head + tail
        for key in OWNER._HINTS:
            self.assertIn(key, code, key)

    def test_the_long_form_hint_lists_every_required_flag(self):
        # Astra final review M1: the hint omitted --qa, so a caller who typed
        # exactly what it said was refused again with the same hint.
        hint = OWNER.hint_for("missing-required:--qa")
        for flag in sorted(OWNER._REQUIRED):
            self.assertIn(flag, hint, flag)
        _, values, _, _, derived = OWNER._parse(
            ["--dry-run", "--worktree", "/w", "--slug", "s", "--capability", "autopilot-code",
             "--capability-mode", "dev", "--intensity", "quick", "--dispatch-depth", "1",
             "--worker-type", "owner", "--owner", "autopilot-code", "--assigned-contract", "autopilot-code",
             "--model-profile", "balanced-deep"])
        self.assertEqual(values["--qa"], "quick")
        self.assertEqual(derived, [])

    def test_unknown_reason_prints_no_hint_line(self):
        self.assertEqual(OWNER.hint_for("something-new"), "")
        self.assertTrue(OWNER.hint_for("missing-required:--qa"))


def _isolated_env(extra):
    """The parent runtime's session markers must not reach the selector under
    test: with both Claude and Codex markers inherited it refuses
    `caller-harness-ambiguous` (Astra final review m1)."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AGENT_DISPATCH_", "AGENT_OWNER_ROUTE_", "AGENT_ROUTE_", "CODEX_DISPATCH_", "CLAUDE_DISPATCH_"))
           and k not in ("CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")}
    env.update(extra)
    return env


class RouteDefaultsReceiptTest(unittest.TestCase):
    """The launch receipt names the flags the route supplied, before the wrapper runs."""

    def _quick_route(self):
        path = Path(tempfile.mkdtemp()) / "route.json"
        path.write_text(json.dumps({
            "effective_intensity": "quick", "slug": "probe", "capability": "autopilot-code",
            "capability_mode": "audit", "cwd": str(ROOT), "owner_model_profile": "balanced-deep",
            "registered_headless_candidates": [{"harness": "codex", "status": "supported"}],
            "owner_harness_policy": {"primary": ["codex"], "relief": [], "last_resort": [], "promote_relief_below": 0},
            "dispatch_allocation": {"strategy": "balanced", "window": 30, "harness_order": ["codex"],
                                    "usage_gate_used_percent": 90},
        }), encoding="utf-8")
        return path

    def test_receipt_prints_route_defaults_and_forwards_them_to_the_wrapper(self):
        from unittest import mock
        from contextlib import redirect_stdout
        path = self._quick_route()
        jobs = path.parent / "jobs.log"; jobs.touch()
        calls = []
        binding = SimpleNamespace(route_file=str(path), route_id="rt-x", route_hash="sha256:x",
                                  route_node="one-shot", registry_digest="sha256:r",
                                  write_scope="source-scoped", completion_gate="quick-complete")
        buf = io.StringIO()
        with mock.patch.object(OWNER.subprocess, "run", side_effect=lambda cmd, **kw: (calls.append(cmd), SimpleNamespace(returncode=0))[1]), \
             mock.patch.object(OWNER, "_usage", return_value={"claude": "ok", "codex": "ok", "opencode": "ok"}), \
             mock.patch.object(OWNER._capacity, "capacity_scores", return_value={"claude": 80.0, "codex": 80.0, "opencode": 80.0}), \
             mock.patch.object(OWNER, "derive_quick_owner_binding", return_value=binding), \
             mock.patch("artifact_producer.prepare_route_artifact_env", return_value={}), \
             mock.patch.dict(os.environ, _isolated_env({"AGENT_DISPATCH_JOBS": str(jobs)}), clear=True), \
             redirect_stdout(buf):
            rc = OWNER.main(["--dry-run", "--route-evidence", str(path), "--prompt-text", "probe"])
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"(?m)^route_defaults=--worktree,--slug,--capability,--capability-mode,--intensity,--model-profile,--dispatch-depth,--worker-type,--owner,--assigned-contract$")
        self.assertLess(out.index("status=eligible"), out.index("route_defaults="))
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertTrue(str(cmd[0]).endswith("adapters/codex/bin/dispatch-headless.py"))
        for flag, value in (("--worktree", str(ROOT)), ("--slug", "probe"), ("--capability", "autopilot-code"),
                            ("--capability-mode", "audit"), ("--intensity", "quick"), ("--model-profile", "balanced-deep"),
                            ("--dispatch-depth", "1"), ("--worker-type", "owner"), ("--owner", "autopilot-code"),
                            ("--assigned-contract", "autopilot-code"), ("--route-file", str(path))):
            self.assertIn(flag, cmd, flag)
            self.assertEqual(cmd[cmd.index(flag) + 1], value, flag)
        self.assertNotIn("--qa", cmd)
        self.assertNotIn("--route-evidence", cmd)

    def test_owner_preparation_held_by_the_admission_lock_is_a_typed_error_not_a_traceback(self):
        from unittest import mock
        from contextlib import redirect_stdout
        import artifact_admission
        path = self._quick_route()
        raw = json.loads(path.read_text())
        raw["artifact_root"] = str(path.parent)
        path.write_text(json.dumps(raw))
        jobs = path.parent / "jobs.log"; jobs.touch()
        binding = SimpleNamespace(route_file=str(path), route_id="rt-x", route_hash="sha256:x",
                                  route_node="one-shot", registry_digest="sha256:r",
                                  write_scope="source-scoped", completion_gate="quick-complete")
        calls = []
        buf = io.StringIO()
        with mock.patch.object(OWNER.subprocess, "run", side_effect=lambda cmd, **kw: calls.append(cmd)), \
             mock.patch.object(OWNER, "_usage", return_value={"claude": "ok", "codex": "ok", "opencode": "ok"}), \
             mock.patch.object(OWNER._capacity, "capacity_scores", return_value={"claude": 80.0, "codex": 80.0, "opencode": 80.0}), \
             mock.patch.object(OWNER, "derive_quick_owner_binding", return_value=binding), \
             split_patch("artifact_producer.load_route", return_value={"capability": "autopilot-code",
                                                                      "effective_intensity": "quick"}), \
             mock.patch("artifact_producer.begin", side_effect=artifact_admission.AdmissionBusy("busy")), \
             mock.patch("artifact_producer.OWNER_LAUNCH_ADMISSION_WAIT_SECONDS", 0.0, create=True), \
             mock.patch.dict(os.environ, _isolated_env({"AGENT_DISPATCH_JOBS": str(jobs)}), clear=True), \
             redirect_stdout(buf):
            rc = OWNER.main(["--start", "--route-evidence", str(path), "--prompt-text", "probe"])
        out = buf.getvalue()
        self.assertEqual(rc, 65, out)
        self.assertRegex(out, r"(?m)^reason=admission-busy:.*run start again later")
        self.assertIn("child_spawned=0", out)
        self.assertEqual(calls, [])

    def test_receipt_says_none_when_the_caller_spelled_out_the_tuple(self):
        from unittest import mock
        from contextlib import redirect_stdout
        path = self._quick_route()
        jobs = path.parent / "jobs.log"; jobs.touch()
        binding = SimpleNamespace(route_file=str(path), route_id="rt-x", route_hash="sha256:x",
                                  route_node="one-shot", registry_digest="sha256:r",
                                  write_scope="source-scoped", completion_gate="quick-complete")
        buf = io.StringIO()
        with mock.patch.object(OWNER.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             mock.patch.object(OWNER, "_usage", return_value={"claude": "ok", "codex": "ok", "opencode": "ok"}), \
             mock.patch.object(OWNER._capacity, "capacity_scores", return_value={"claude": 80.0, "codex": 80.0, "opencode": 80.0}), \
             mock.patch.object(OWNER, "derive_quick_owner_binding", return_value=binding), \
             mock.patch("artifact_producer.prepare_route_artifact_env", return_value={}), \
             mock.patch.dict(os.environ, _isolated_env({"AGENT_DISPATCH_JOBS": str(jobs)}), clear=True), \
             redirect_stdout(buf):
            rc = OWNER.main(["--dry-run", "--route-evidence", str(path), "--worktree", str(ROOT), "--slug", "probe",
                             "--capability", "autopilot-code", "--capability-mode", "audit",
                             "--intensity", "quick", "--dispatch-depth", "1", "--worker-type", "owner",
                             "--owner", "autopilot-code", "--assigned-contract", "autopilot-code",
                             "--model-profile", "balanced-deep", "--prompt-text", "probe"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertRegex(buf.getvalue(), r"(?m)^route_defaults=none$")


class OwnerAllocationRouteChainTest(unittest.TestCase):
    """Compose, seal, allocate, and launch from one real staged-route fixture."""

    HARNESSES = ("claude", "codex", "opencode")

    def test_caller_independent_allocation_and_owner_order_comparison(self):
        import importlib.util

        route_spec = importlib.util.spec_from_file_location(
            "allocation_route_under_test", ROOT / "utilities" / "capability-route.py")
        ROUTE = importlib.util.module_from_spec(route_spec)
        route_spec.loader.exec_module(ROUTE)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            config = base / "dispatch-defaults.yaml"
            config_text = ("schema_version: 4\nharnesses:\n  enabled: [claude, codex, opencode]\n"
                "profiles:\n" + "".join(f"  {profile}:\n    primary: [claude, codex]\n"
                    "    relief: [opencode]\n    last_resort: []\n    promote_relief_below: 0\n"
                    for profile in ("deep", "balanced-deep", "balanced", "light", "mini"))
                + "allocation:\n  strategy: balanced\n  window: 30\n  usage_gate_used_percent: 90\n"
                # A team route's owner leans to Claude by kind (`kind_harness_lean`); this
                # fixture compares the recent-attempt allocation alone, so it drops that lean.
                + "  depth_affinity:\n    supervise: none\n")
            config.write_text(config_text, encoding="utf-8")

            # Attempts are valid registered rows so the production allocator
            # sees deterministic recent-use counts: Claude=2, Codex=0, OpenCode=4.
            def write_counts(counts):
                rows = []
                for harness, count in counts.items():
                    for index in range(count):
                        rows.append("2026-10-14\tdone\t/r\t/w\towner\t"
                                    f"harness={harness},attempt_id=att-{harness}-{index},"
                                    "attempt_schema_version=2,registered_worker=1")
                jobs.write_text("\n".join(rows) + "\n", encoding="utf-8")
            binding = SimpleNamespace(route_file="route.json", route_id="rt-chain",
                route_hash="sha256:chain", route_node="owner", registry_digest="sha256:registry",
                write_scope="source-scoped", completion_gate="standard-complete")

            # Replace the probes after the eligibility module executes: its own
            # definitions would otherwise overwrite them, and the route would
            # then depend on real harness CLIs being on PATH.
            module_from_spec = importlib.util.module_from_spec
            def fixture_module(spec):
                module = module_from_spec(spec)
                if spec.name == "hearting_nested_dispatch_eligibility":
                    exec_module = spec.loader.exec_module
                    def exec_with_fixture_probes(target):
                        exec_module(target)
                        target.command_check = lambda child, worktree: ("supported", "fixture-command", "")
                        target.prospective_owner_registry_check = lambda args: (True, "")
                    spec.loader.exec_module = exec_with_fixture_probes
                return module

            cases = (("claude", "codex", {"claude": 2, "codex": 0, "opencode": 4}),
                     ("codex", "claude", {"claude": 0, "codex": 2, "opencode": 4}),
                     ("opencode", "codex", {"claude": 2, "codex": 0, "opencode": 4}))
            for caller, expected, counts in cases:
                with self.subTest(caller=caller):
                    write_counts(counts)
                    with mock.patch.dict(os.environ, _isolated_env({
                            "AGENT_DISPATCH_JOBS": str(jobs),
                            "DISPATCH_DEFAULTS_CONFIG": str(config),
                            "AGENT_DISPATCH_CALLER_HARNESS": caller}), clear=True), \
                         mock.patch.object(importlib.util, "module_from_spec", side_effect=fixture_module), \
                         patch_split(ROUTE, "_compose_default_children", return_value=self.HARNESSES):
                        route = ROUTE.compose_route(capability="autopilot-code", capability_mode="dev",
                            shape="staged", graph="execute,test,report", slug="chain-" + caller,
                            cwd=ROOT, artifact_root=base, jobs=jobs, children=list(self.HARNESSES),
                            parent_harness=caller, dispatch_evidence=None, unassigned=True)
                    route_path = base / f"{caller}-route.json"
                    route_path.write_text(json.dumps(route), encoding="utf-8")
                    tuples = route["dispatch_evidence"]["tuples"]
                    self.assertEqual(set(self.HARNESSES), {row["parent_harness"] for row in tuples
                        if row["status"] == "supported"})
                    output, calls = self._select(route_path, jobs, config, binding, caller)
                    self.assertRegex(output, rf"(?m)^adapter={expected}$")
                    self.assertTrue(calls[0][0].endswith(f"adapters/{expected}/bin/dispatch-headless.py"))
                    self.assertNotEqual(expected, caller)

            # Sealed owner_order intentionally reorders within its band; removing
            # it returns to the same recent-attempt allocation result.
            write_counts({"claude": 2, "codex": 0, "opencode": 4})
            route_path = base / "d3-route.json"
            with mock.patch.dict(os.environ, _isolated_env({
                    "AGENT_DISPATCH_JOBS": str(jobs), "DISPATCH_DEFAULTS_CONFIG": str(config)}), clear=True), \
                 mock.patch.object(importlib.util, "module_from_spec", side_effect=fixture_module), \
                 patch_split(ROUTE, "_compose_default_children", return_value=self.HARNESSES):
                route = ROUTE.compose_route(capability="autopilot-code", capability_mode="dev",
                    shape="staged", graph="execute,test,report", slug="chain-d3", cwd=ROOT,
                    artifact_root=base, jobs=jobs, children=list(self.HARNESSES), parent_harness="opencode",
                    dispatch_evidence=None, unassigned=True)
            route_path.write_text(json.dumps(route), encoding="utf-8")
            normal, _ = self._select(route_path, jobs, config, binding, "opencode")
            doc = json.loads(route_path.read_text())
            doc["dispatch_allocation"]["owner_order"] = ["claude", "opencode", "codex"]
            route_path.write_text(json.dumps(doc), encoding="utf-8")
            ordered, _ = self._select(route_path, jobs, config, binding, "opencode")
            self.assertRegex(normal, r"(?m)^adapter=codex$")
            self.assertRegex(ordered, r"(?m)^adapter=claude$")

    def _select(self, route_path, jobs, config, binding, caller):
        out = io.StringIO()
        with mock.patch.object(OWNER, "run_owner_wrapper", return_value=0) as launch, \
             mock.patch.object(OWNER, "_usage", return_value={h: "ok" for h in self.HARNESSES}), \
             mock.patch.object(OWNER._capacity, "capacity_report", return_value={
                 "scores": {"claude": 80.0, "codex": 80.0, "opencode": 80.0}, "sources": {}}), \
             mock.patch.object(OWNER, "validate_owner_route_binding", return_value=binding), \
             mock.patch.object(OWNER, "export_owner_route_env", return_value=None), \
             mock.patch("artifact_producer.prepare_route_artifact_env", return_value={}), \
             mock.patch.dict(os.environ, _isolated_env({
                 "AGENT_DISPATCH_JOBS": str(jobs), "DISPATCH_DEFAULTS_CONFIG": str(config),
                 "AGENT_DISPATCH_CALLER_HARNESS": caller}), clear=True), \
             contextlib.redirect_stdout(out):
            rc = OWNER.main(["--dry-run", "--route-evidence", str(route_path), "--prompt-text", "fixture"])
        self.assertEqual(rc, 0, out.getvalue())
        return out.getvalue(), [call.args[0] for call in launch.call_args_list]



class TopProfileOwnerTupleTest(unittest.TestCase):
    """Field-level refusal only; the accepted path is exercised on a real
    compiled route in utilities/profile_demand.test.py (review R1 M2)."""

    def _route(self, **override):
        payload = {
            "effective_intensity": "quick", "slug": "review-top", "capability": "autopilot-code",
            "capability_mode": "audit", "cwd": "/w/tree", "owner_model_profile": "top",
            "registered_headless_candidates": [{"harness": "codex", "status": "supported"}],
        }
        payload.update(override)
        path = Path(tempfile.mkdtemp()) / "route.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def test_top_reaches_the_wrapper_only_as_the_routes_derivation(self):
        # top review B1: the flag is never the door
        _, values, forwarded, _, derived = OWNER._parse(
            ["--start", "--route-evidence", self._route(), "--prompt-file", "/p.md"])
        self.assertEqual(values["--model-profile"], "top")
        self.assertIn("--model-profile", derived)
        for argv in (["--start", "--route-evidence", self._route(), "--model-profile", "top", "--prompt-file", "/p.md"],
                     ["--start", "--worktree", "/w", "--slug", "s", "--capability", "autopilot-code",
                      "--capability-mode", "audit", "--qa", "standard", "--intensity", "standard",
                      "--dispatch-depth", "1", "--worker-type", "owner", "--owner", "autopilot-code",
                      "--assigned-contract", "autopilot-code", "--model-profile", "top", "--prompt-file", "/p.md"]):
            with self.subTest(argv=argv[:4]), self.assertRaises(OWNER.OwnerError) as refused:
                OWNER._parse(argv)
            self.assertEqual(str(refused.exception), "profile-top-route-required")
        self.assertIn("--route-evidence", OWNER.hint_for("profile-top-route-required"))

    def test_an_unknown_profile_is_still_refused_and_the_hint_names_top(self):
        with self.assertRaises(OWNER.OwnerError) as refused:
            OWNER._parse(["--start", "--route-evidence", self._route(owner_model_profile="summit"),
                          "--prompt-file", "/p.md"])
        self.assertEqual(str(refused.exception), "invalid-model-profile")
        self.assertIn("top", OWNER.hint_for("invalid-model-profile"))


class RouteOwnerPinTest(unittest.TestCase):
    """A sealed owner pin beats an explicit `--adapter` while its harness is usable.

    The unpinned / unsealed / limited cases are the contrast: they keep today's result,
    so "always the pin", "always the flag" and "ignore availability" each fail one of them."""

    def _route(self, pin=None, sealed=("claude", "codex"), model=None):
        path = Path(tempfile.mkdtemp()) / "route.json"
        doc = {"effective_intensity": "standard", "slug": "probe", "capability": "autopilot-code",
               "capability_mode": "dev", "cwd": str(ROOT), "owner_model_profile": "deep",
               "dispatch_evidence": {"tuples": [{"parent_harness": h, "status": "supported"} for h in sealed]},
               "owner_harness_policy": {"primary": ["claude", "codex"], "relief": ["opencode"],
                                        "last_resort": [], "promote_relief_below": 0},
               "dispatch_allocation": {"strategy": "balanced", "window": 30,
                                       "harness_order": ["claude", "codex", "opencode"],
                                       "usage_gate_used_percent": 90}}
        if pin:
            doc["selection_pins"] = {"contract_version": 1, "owner": {"harness": pin, "model": model, "effort": None}}
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def _launch(self, path, adapter, usage=None, extra=(), scores=None, freshness=None):
        jobs = path.parent / "jobs.log"
        jobs.touch()
        calls = []
        binding = SimpleNamespace(route_file=str(path), route_id="rt-x", route_hash="sha256:x",
                                  route_node="unit", registry_digest="fixture", write_scope="fixture",
                                  completion_gate="unit-complete")
        buf = io.StringIO()
        capacity_report = {
            "scores": scores or {"claude": 3.0, "codex": 80.0, "opencode": 80.0},
            "sources": {"claude": "taps"} if freshness is not None else {},
        }
        if freshness is not None:
            capacity_report["freshness"] = freshness
        with mock.patch.object(OWNER.subprocess, "run",
                               side_effect=lambda cmd, **kw: (calls.append(cmd), SimpleNamespace(returncode=0))[1]), \
             mock.patch.object(OWNER, "_usage", side_effect=usage if callable(usage) else None,
                               return_value=usage or {"claude": "ok", "codex": "ok", "opencode": "ok"}) as usage_probe, \
             mock.patch.object(OWNER._capacity, "capacity_report",
                               return_value=capacity_report), \
             mock.patch.object(OWNER, "validate_owner_route_binding", return_value=binding), \
             mock.patch.object(OWNER, "derive_frame_route_binding", return_value=binding), \
             mock.patch.object(OWNER, "export_owner_route_env", return_value=None), \
             mock.patch("artifact_producer.prepare_route_artifact_env", return_value={}), \
             mock.patch.dict(os.environ, _isolated_env({"AGENT_DISPATCH_JOBS": str(jobs)}), clear=True), \
             contextlib.redirect_stdout(buf):
            argv = ["--dry-run", "--route-evidence", str(path), "--prompt-text", "probe", *extra]
            if adapter:
                argv += ["--adapter", adapter]
            rc = OWNER.main(argv)
        out = buf.getvalue()
        cmd = calls[0] if calls else []
        wrapper = Path(cmd[0]).parts[-3] if cmd else None
        flag = cmd[cmd.index("--explicit-adapter") + 1] if "--explicit-adapter" in cmd else None
        return SimpleNamespace(rc=rc, out=out, wrapper=wrapper, flag=flag, calls=calls,
                               usage_profile=usage_probe.call_args.args[1] if usage_probe.called else None,
                               usage_models=usage_probe.call_args.kwargs.get("models") if usage_probe.called else None)

    def test_capacity_wait_candidates_exclude_the_previously_refused_owner_pair(self):
        path = self._route(sealed=("claude", "codex"))
        self.addCleanup(shutil.rmtree, path.parent)
        previous = {"harness": "codex", "model": "fixture-model", "note": "dead-runtime-error",
                    "provider_failure_kind": "cyberPolicy"}
        limited = {"claude": "limited(2099-01-01T00:10:00Z)",
                   "codex": "limited(2099-01-01T00:00:00Z)", "opencode": "ok"}
        extra = ("--automatic-retry-of", "att-prior", "--attempt-id", "att-next")
        with mock.patch("dispatch_replacement.replacement_source", return_value=previous), \
             mock.patch("model_profile.resolve_runtime_profile", return_value=({"model": "fixture-model"}, {})):
            held = self._launch(path, None, usage=limited, extra=extra)
            self.assertEqual((held.rc, held.calls), (65, []), held.out)
            self.assertIn("reason=no-eligible-route-evidence-candidate\n", held.out)
            self.assertIn("configured_candidates=claude\n", held.out)
            ready = self._launch(path, None, usage=dict.fromkeys(limited, "ok"), extra=extra)
            self.assertEqual((ready.rc, ready.wrapper), (0, "claude"), ready.out)

    def test_owner_order_uses_sealed_policy_and_keeps_hard_limits_pins_and_candidates(self):
        scores = {"claude": 80, "opencode": 80, "codex": 90}
        for limited, expected in (((), "claude"), (("claude",), "opencode"),
                                  (("claude", "opencode"), "codex")):
            with self.subTest(limited=limited):
                path = self._route(sealed=("claude", "codex", "opencode"))
                doc = json.loads(path.read_text())
                doc["dispatch_allocation"]["owner_order"] = ["claude", "opencode", "codex"]
                doc["owner_harness_policy"].update(primary=["claude", "opencode", "codex"], relief=[])
                path.write_text(json.dumps(doc))
                got = self._launch(path, None, usage={h: "limited" if h in limited else "ok" for h in scores}, scores=scores)
                self.assertEqual((got.rc, got.wrapper), (0, expected), got.out)
                doc["selection_pins"] = {"contract_version": 1, "owner": {"harness": "codex"}}
                path.write_text(json.dumps(doc))
                pinned = self._launch(path, None, scores=scores)
                self.assertEqual((pinned.rc, pinned.wrapper), (0, "codex"), pinned.out)

        path = self._route()
        doc = json.loads(path.read_text())
        doc["dispatch_allocation"]["owner_order"] = ["opencode", "codex", "claude"]
        path.write_text(json.dumps(doc))
        got = self._launch(path, None, scores=scores)
        self.assertEqual((got.rc, got.wrapper), (0, "codex"), got.out)

    def test_a_sealed_allocation_still_wins_over_a_live_file_with_a_dropped_cell(self):
        # The live file's wrong `owner_order` is dropped on read (it used to stop
        # the owner with `defaults-invalid`); the route's sealed order still decides.
        scores = {"claude": 80, "opencode": 80, "codex": 90}
        path = self._route(sealed=("claude", "codex", "opencode"))
        doc = json.loads(path.read_text())
        doc["dispatch_allocation"]["owner_order"] = ["claude", "opencode", "codex"]
        doc["owner_harness_policy"].update(primary=["claude", "opencode", "codex"], relief=[])
        path.write_text(json.dumps(doc))
        live = path.parent / "dispatch-defaults.yaml"
        live.write_text((ROOT / "profiles" / "dispatch-defaults.yaml").read_text(encoding="utf-8").replace(
            "\n  window: 30\n", "\n  window: 30\n  owner_order: [codxe, claude]\n", 1), encoding="utf-8")
        with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(live)}):
            got = self._launch(path, None, scores=scores)
        self.assertEqual((got.rc, got.wrapper), (0, "claude"), got.out)
        lines = got.out.splitlines()
        self.assertIn("owner_order=claude,opencode,codex", lines)
        self.assertIn("warning=dispatch-defaults:allocation.owner_order ignored: "
                      "allocation.owner_order must be a list of distinct known harnesses", lines)

    def test_owner_pin_beats_an_explicit_adapter_and_records_it(self):
        # claude's headroom is 3 here: an automatic choice would have been codex
        got = self._launch(self._route(pin="claude"), "codex")
        self.assertEqual(got.wrapper, "claude", got.out)
        self.assertEqual(got.flag, "codex")
        self.assertRegex(got.out, r"(?m)^adapter=claude$")
        self.assertRegex(got.out, r"(?m)^selection_source=route-pin$")
        self.assertRegex(got.out, r"(?m)^explicit_adapter=codex$")

    def test_owner_pin_beats_an_explicit_adapter_outside_the_route_evidence(self):
        got = self._launch(self._route(pin="claude"), "opencode")
        self.assertEqual((got.wrapper, got.flag), ("claude", "opencode"), got.out)
        self.assertRegex(got.out, r"(?m)^selection_source=route-pin$")

    def test_requesting_the_pinned_owner_records_no_override(self):
        # what `work_start._start` actually does: the request is already the pin
        got = self._launch(
            self._route(pin="claude"), "claude",
            scores={"claude": 3.0, "codex": 80.0, "opencode": 80.0},
            freshness={"claude": {
                "basis": "file-mtime", "age_seconds": 12.0,
                "stale_after_seconds": 3600, "observation_time": "unknown",
            }},
        )
        self.assertEqual((got.wrapper, got.flag), ("claude", None), got.out)
        self.assertRegex(got.out, r"(?m)^selection_source=explicit$")
        self.assertRegex(got.out, r"(?m)^capacity_source\.claude=taps$")
        self.assertRegex(got.out, r"(?m)^capacity_warning\.claude=headroom-below-gate:3\.0<10\.0$")
        self.assertRegex(
            got.out,
            r"(?m)^capacity_freshness\.claude=basis:file-mtime;age-seconds:12\.0;"
            r"stale-after-seconds:3600;observation-time:unknown$",
        )

    def test_an_owner_pin_without_any_request_is_followed_and_records_no_request(self):
        got = self._launch(self._route(pin="claude"), None)
        self.assertEqual((got.wrapper, got.flag), ("claude", None), got.out)
        self.assertRegex(got.out, r"(?m)^selection_source=route-pin$")
        self.assertRegex(got.out, r"(?m)^explicit_adapter=none$")
        limited = self._launch(self._route(pin="claude"), None,
                               usage={"claude": "limited", "codex": "ok", "opencode": "ok"})
        self.assertNotEqual(limited.wrapper, "claude", limited.out)

    def test_a_limited_owner_pin_keeps_the_request(self):
        got = self._launch(self._route(pin="claude"), "codex",
                           usage={"claude": "limited", "codex": "ok", "opencode": "ok"})
        self.assertEqual((got.wrapper, got.flag), ("codex", None), got.out)
        self.assertRegex(got.out, r"(?m)^selection_source=explicit$")

    def test_a_limited_top_model_pin_does_not_choose_another_owner(self):
        model = "fable"
        path = self._route(pin="claude", model=model)
        self.addCleanup(shutil.rmtree, path.parent)
        ready = self._launch(path, "codex")
        self.assertEqual(ready.wrapper, "claude", ready.out)
        self.assertEqual(ready.usage_models, {"claude": model})
        limited = self._launch(path, "codex", usage={"claude": "limited", "codex": "ok", "opencode": "ok"})
        self.assertNotEqual(limited.rc, 0, limited.out)
        self.assertIn("reason=no-eligible-route-evidence-candidate", limited.out)
        self.assertEqual(limited.calls, [])

    def test_an_ordinary_unit_model_pin_keeps_harness_fallback(self):
        path = self._route()
        self.addCleanup(shutil.rmtree, path.parent)
        doc = json.loads(path.read_text())
        doc.update(capability="unit", capability_mode="default", effective_intensity="quick",
                   nodes=[{"id": "unit", "worker_type": "support", "unit": "general/explore",
                           "model_profile": "balanced", "role": "fast tool worker", "dispatch_depth": 1,
                           "launch_authority": "depth-0"}],
                   registered_headless_candidates=[{"harness": h, "status": "supported"}
                                                   for h in ("claude", "codex")],
                   selection_pins={"contract_version": 1, "worker": {
                       "harness": "claude", "model": "sonnet", "effort": None}})
        path.write_text(json.dumps(doc))
        args = ("--route-node", "unit")
        ready = self._launch(path, None, extra=args)
        self.assertEqual((ready.rc, ready.wrapper), (0, "claude"), ready.out)
        limited = {"claude": "limited", "codex": "ok", "opencode": "ok"}
        fallback = self._launch(path, None, usage=limited, extra=args)
        self.assertEqual((fallback.rc, fallback.wrapper), (0, "codex"), fallback.out)
        doc["selection_pins"]["worker"]["model"] = "fable"
        path.write_text(json.dumps(doc))
        held = self._launch(path, None, usage=limited, extra=args)
        self.assertEqual((held.rc, held.calls), (65, []), held.out)
        self.assertIn("reason=no-eligible-route-evidence-candidate", held.out)

    def test_an_unsealed_owner_pin_keeps_todays_refusal(self):
        got = self._launch(self._route(pin="opencode"), "opencode")
        self.assertNotEqual(got.rc, 0)
        self.assertIn("reason=explicit-adapter-outside-route-evidence", got.out)
        self.assertEqual(got.calls, [])

    def test_a_limited_pin_does_not_launder_a_request_outside_the_route_evidence(self):
        got = self._launch(self._route(pin="claude"), "opencode",
                           usage={"claude": "limited", "codex": "ok", "opencode": "ok"})
        self.assertNotEqual(got.rc, 0)
        self.assertIn("reason=explicit-adapter-outside-route-evidence", got.out)
        self.assertEqual(got.calls, [])

    def test_no_owner_pin_keeps_the_explicit_adapter(self):
        got = self._launch(self._route(), "codex")
        self.assertEqual((got.wrapper, got.flag), ("codex", None), got.out)
        self.assertRegex(got.out, r"(?m)^selection_source=explicit$")

    def test_no_owner_pin_keeps_the_refusal_of_a_request_outside_the_route_evidence(self):
        got = self._launch(self._route(), "opencode")
        self.assertNotEqual(got.rc, 0)
        self.assertIn("reason=explicit-adapter-outside-route-evidence", got.out)
        self.assertEqual(got.calls, [])

    def test_a_worker_or_frame_pin_does_not_steer_the_owner(self):
        path = self._route()
        doc = json.loads(path.read_text())
        doc["selection_pins"] = {"contract_version": 1, "worker": {"harness": "claude", "model": None, "effort": None},
                                 "frame": {"harness": "claude", "model": None, "effort": None}}
        path.write_text(json.dumps(doc))
        got = self._launch(path, "codex")
        self.assertEqual((got.wrapper, got.flag), ("codex", None), got.out)

    def test_the_caller_cannot_forge_the_override_record(self):
        got_args = ["--start", "--route-evidence", str(self._route(pin="claude")), "--prompt-file", "/p.md"]
        with self.assertRaises(OWNER.OwnerError) as refused:
            OWNER._parse(got_args + ["--explicit-adapter", "codex"])
        self.assertEqual(str(refused.exception), "forbidden-flag:--explicit-adapter")
        got = self._launch(self._route(pin="claude"), "codex", extra=("--explicit-adapter", "codex"))
        self.assertNotEqual(got.rc, 0)
        self.assertIn("forbidden-flag", got.out)
        self.assertEqual(got.calls, [])


def d5_defaults(directory, enabled=("claude", "opencode"), version=4):
    """Private policy for new-launch tests; never edits the user's defaults."""
    text = (ROOT / "profiles/dispatch-defaults.yaml").read_text()
    text = text.replace("schema_version: 4\n", f"schema_version: {version}\n")
    if version == 3:
        lines=[];skip=False
        for line in text.splitlines(keepends=True):
            if line and not line[0].isspace() and line[0] != "#" and ":" in line:
                skip=line.split(":",1)[0] in {"confirmation","steward","runtime","worker_account"}
            if not skip:lines.append(line)
        text="".join(lines)
    text = text.replace("  enabled: [claude, codex, opencode]", "  enabled: [" + ", ".join(enabled) + "]")
    path = Path(directory) / "d5-defaults.yaml"
    path.write_text(text)
    return path


def d5_public_route(directory, *, text="Continue approved work", owner=None, cwd=None, pin=None):
    """Real compose/verify/binding; only runtime probes are supplied fixture evidence."""
    import owner_route_binding as binding
    router=binding.ROUTE
    cwd=Path(cwd or ROOT).resolve()
    artifact=Path(directory)/"reports";artifact.mkdir(exist_ok=True)
    rows=[]
    for parent in ("claude","codex","opencode"):
        for child in ("claude","codex","opencode"):
            rows.append({"parent_harness":parent,"parent_transport":"headless",
                "parent_sandbox":router.WRAPPER_PARENT_SANDBOXES[parent][0],
                "child_harness":child,"launch_authority":"conductor","status":"supported",
                "probe_source":"d5-private-fixture","probe_time":"2026-10-28T00:00:00Z",
                "failure_class":"","checked_worktree":str(cwd),"failure_scope":"none",
                "codex_command":"ok" if child=="codex" else "not-applicable","retry_on_isolated_worktree":0})
    route=router.compose_route(capability="autopilot-code",capability_mode="dev",shape="staged",
        graph="plan,plan-check,execute,impl-review,test,report",slug="d5-public",cwd=cwd,artifact_root=artifact,
        spec_read="fixture",drift_verdict="fixture",unassigned=True,dispatch_evidence={"tuples":rows},
        work_request={"text":text,"owner_harness":owner},
        selection_pins={"owner": {"harness": pin, "model": None, "effort": None}} if pin else None)
    router.verify_route(route,cwd)
    path=Path(directory)/"public-route.json";path.write_text(json.dumps(route))
    return path,route


class D5LiveOwnerPolicyTest(unittest.TestCase):
    _route = RouteOwnerPinTest._route
    _launch = RouteOwnerPinTest._launch

    def setUp(self):
        opencode_enabled_fixture.use(self)

    def test_stale_policy_auto_and_fallback_never_revive_disabled_harness_v3_v4(self):
        with tempfile.TemporaryDirectory() as td:
            for version in (3, 4):
                config = d5_defaults(td, version=version)
                with self.subTest(version=version), mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(config)}):
                    path = self._route(sealed=("claude", "codex", "opencode"))
                    before = path.read_bytes()
                    got = self._launch(path, None, scores={"claude": 80, "codex": 99, "opencode": 70})
                    self.assertEqual((got.rc, got.wrapper, got.usage_profile), (0, "claude", "deep"), got.out)
                    self.assertIn("configured_candidates=claude,opencode", got.out)
                    self.assertEqual(before, path.read_bytes())
                    fallback = self._launch(path, None, usage={"claude": "limited", "opencode": "ok", "codex": "ok"})
                    self.assertEqual(fallback.wrapper, "opencode", fallback.out)
                    limited = self._launch(path, None, usage={"claude": "limited", "opencode": "limited", "codex": "ok"})
                    self.assertNotEqual(limited.rc, 0, limited.out)
                    self.assertEqual(limited.calls, [])
                    for pin in (None, "codex"):
                        continued = self._launch(self._route(pin=pin), "codex" if pin is None else None)
                        self.assertEqual(continued.wrapper, "codex", continued.out)
                        self.assertEqual(continued.out.count("policy_note=disabled-since-admission"), 1)

    def test_disabled_target_absent_at_admission_is_refused_despite_checked_tuple(self):
        with tempfile.TemporaryDirectory() as td:
            config = d5_defaults(td)
            with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(config)}):
                for pin in (None, "codex"):
                    path = self._route(pin=pin)
                    route = json.loads(path.read_text())
                    route["dispatch_allocation"]["harness_order"] = ["claude"]
                    route["owner_harness_policy"].update(primary=["claude"], relief=[], last_resort=[])
                    path.write_text(json.dumps(route))
                    got = self._launch(path, "codex" if pin is None else None)
                    self.assertEqual(got.calls, [])
                    self.assertIn("explicit-adapter-disabled-by-user-policy", got.out)

    def test_disabled_admitted_pin_still_yields_to_usage_limit(self):
        with tempfile.TemporaryDirectory() as td:
            config = d5_defaults(td)
            with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(config)}):
                got = self._launch(self._route(pin="codex"), None,
                                   usage={"codex": "limited", "claude": "ok", "opencode": "ok"})
            self.assertEqual(got.rc, 0, got.out)
            self.assertNotEqual(got.wrapper, "codex", got.out)

    def test_route_document_and_worker_frame_pin_do_not_suppress_model_provider_eligibility(self):
        with tempfile.TemporaryDirectory() as td:
            config = d5_defaults(td, enabled=("claude", "codex", "opencode"))
            with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(config)}):
                def states(_jobs, profile=None, **_kw):
                    return {"claude": "ok", "opencode": "ok", "codex": "limited(provider-model-unavailable)" if profile == "deep" else "ok"}
                for target in (None, "worker", "frame"):
                    path = self._route(sealed=("claude", "codex", "opencode"))
                    doc = json.loads(path.read_text())
                    if target:
                        doc["selection_pins"] = {"contract_version": 1, target: {"harness": "codex"}}
                    path.write_text(json.dumps(doc))
                    got = self._launch(path, None, usage=states, scores={"claude": 80, "codex": 99, "opencode": 70})
                    self.assertEqual((got.wrapper, got.usage_profile), ("claude", "deep"), got.out)
                for pin, explicit in (("claude", None), (None, "claude")):
                    got = self._launch(self._route(pin=pin), explicit, usage=states)
                    self.assertEqual((got.wrapper, got.usage_profile), ("claude", None), got.out)
                # Profile forwarding changes automatic behavior; exact enabled targets
                # still reach their wrapper's own provider/model diagnostics.
                exact = self._launch(self._route(), "codex", usage=states)
                self.assertEqual(exact.wrapper, "codex", exact.out)

    def test_usage_profile_and_recheck_reach_the_evidence_reader(self):
        states = {"claude": "ok", "codex": "ok", "opencode": "ok"}
        with mock.patch("dispatch_capacity_evidence.usage_states", return_value=states) as read, \
             mock.patch.dict(os.environ, {"UNKNOWN_WINDOW_MIN": "17"}):
            self.assertEqual(OWNER._usage("/fixture/jobs.log", "deep", recheck=True), states)
        read.assert_called_once_with("/fixture/jobs.log", profile="deep", unknown_window_min=17, recheck=True)

    def test_enabled_explicit_target_outside_original_pool_requires_checked_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            config = d5_defaults(td)
            with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(config)}):
                for checked in (True, False):
                    path = self._route(pin="opencode", sealed=("claude", "opencode") if checked else ("claude",))
                    doc = json.loads(path.read_text())
                    doc["dispatch_allocation"]["harness_order"] = ["claude"]
                    doc["owner_harness_policy"].update(primary=["claude"], relief=[])
                    path.write_text(json.dumps(doc)); before = path.read_bytes()
                    got = self._launch(path, "opencode")
                    self.assertEqual(got.wrapper, "opencode" if checked else None, got.out)
                    self.assertEqual(path.read_bytes(), before)

    def test_policy_changed_after_selection_only_stops_automatic_choice(self):
        with tempfile.TemporaryDirectory() as td:
            config = d5_defaults(td, enabled=("claude", "codex", "opencode"))
            def states(*args, **kwargs):
                d5_defaults(td)
                return {"claude": "ok", "codex": "ok", "opencode": "ok"}
            with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(config)}):
                exact = self._launch(self._route(), "codex", usage=states)
                self.assertEqual(exact.wrapper, "codex", exact.out)
                self.assertIn("policy_note=disabled-since-admission", exact.out)
                d5_defaults(td, enabled=("claude", "codex", "opencode"))
                got = self._launch(self._route(), None, usage=states,
                                   scores={"claude": 80, "codex": 99, "opencode": 70})
            self.assertEqual(got.calls, [])
            self.assertIn("explicit-adapter-disabled-by-user-policy", got.out)

    def test_legacy_config_preserves_sealed_candidates_beyond_declared_owner_order(self):
        with tempfile.TemporaryDirectory() as td:
            path=self._route()
            route=json.loads(path.read_text());route["dispatch_allocation"]["harness_order"]=["claude"]
            path.write_text(json.dumps(route))
            config=Path(td)/"legacy.yaml"
            for version in (1,2):
                config.write_text(f"schema_version: {version}\ndepth1_owner: [claude]\nopencode:\n  relief_only: {str(version == 1).lower()}\n"+
                    ("allocation:\n  strategy: least-recent-attempts\n  window: 30\n" if version==2 else "")+"capabilities:\n")
                with mock.patch.dict(os.environ,{"DISPATCH_DEFAULTS_CONFIG":str(config)}):
                    got=self._launch(path,None)
                self.assertEqual(got.wrapper,"codex",got.out)

class FrameAssignmentIncidentTest(unittest.TestCase):
    """The two frame-assignment incidents of 2026-10-31/11-01, replayed from their sealed data.

    rt-ad3fb: `--pin frame=opencode` was dropped because only the frame's own launch tuples
    (opencode child: all unsupported) were read, and the pair went to codex/claude.
    rt-c987: the second leg was pushed onto codex, whose headroom was 0 (credits only), because
    "another harness" was demanded before the usage gate."""

    FIXTURE = json.loads((ROOT / "utilities" / "fixtures" / "frame-assignment-incidents-1101.json")
                         .read_text(encoding="utf-8"))
    HARNESSES = ("claude", "codex", "opencode")

    def setUp(self):
        opencode_enabled_fixture.use(self)

    def _route(self, incident, *, pins="sealed"):
        data = json.loads(json.dumps(self.FIXTURE[incident]))
        doc = {k: data[k] for k in ("route_id", "capability", "capability_mode", "effective_intensity",
                                    "owner_model_profile", "selection", "dispatch_allocation",
                                    "owner_harness_policy", "dispatch_evidence")}
        # The recorded legs predate no seal worth keeping: a depth-0 leg carries its launch authority.
        doc.update(route_hash="sha256:" + incident, slug="probe", cwd=str(ROOT),
                   nodes=[{**node, "launch_authority": "depth-0"} for node in data["frame_nodes"]])
        if pins == "sealed":
            pins = data.get("selection_pins")
        if pins:
            doc["selection_pins"] = pins
        path = Path(tempfile.mkdtemp()) / "route.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path, doc

    def _first_leg_row(self, doc, harness, model, status="running", extra=""):
        return (f"2026-11-01\t{status}\t/r\t/w\tframe\t"
                f"route_id={doc['route_id']},route_hash={doc['route_hash']},route_node=frame,"
                f"worker_type=frame,harness={harness},model={model},attempt_id=att-first{extra}\n")

    def _launch(self, path, node, *, first=None, scores=None, states=None, usage_gate=None, first_row=None):
        """One real `dispatch-owner.py` frame launch (`--start`), with the wrapper, the live
        usage readers and the sealed-route hash binding replaced. The route evidence reader,
        the pin and eligibility judgments, the gate/band selection and `frame_harness_admission`
        are the real ones."""
        import artifact_producer
        doc = json.loads(path.read_text(encoding="utf-8"))
        jobs = path.parent / "jobs.log"
        jobs.write_text(self._first_leg_row(doc, *first, **(first_row or {})) if first else "", encoding="utf-8")
        binding = SimpleNamespace(route_file=str(path), route_id=doc["route_id"],
                                  route_hash=doc["route_hash"], route_node=node,
                                  registry_digest="sha256:test", write_scope=str(path.parent),
                                  completion_gate="test")
        scores = scores or {h: 80.0 for h in self.HARNESSES}
        states = states or {h: "ok" for h in self.HARNESSES}
        out = io.StringIO()
        with mock.patch.object(OWNER, "_load_defaults", return_value=({
                 "schema_version": 3, "harnesses": {"enabled": list(self.HARNESSES)}}, [])), \
             mock.patch.object(OWNER, "_usage", return_value=states), \
             mock.patch.object(OWNER._allocation, "attempt_counts", return_value={h: 0 for h in self.HARNESSES}), \
             mock.patch.object(OWNER._capacity, "capacity_report", return_value={
                 "scores": scores, "sources": {h: "test" for h in self.HARNESSES}}), \
             mock.patch.object(OWNER, "derive_frame_route_binding", return_value=binding), \
             mock.patch.object(OWNER, "_declares_top", return_value=True), \
             mock.patch.object(artifact_producer, "prepare_route_artifact_env", return_value={}) as prepare, \
             mock.patch.object(OWNER, "select_launch_lifecycle", return_value="detached"), \
             mock.patch.object(OWNER, "record_frame_launch_degradation",
                               wraps=OWNER.record_frame_launch_degradation) as record, \
             mock.patch.object(OWNER, "run_owner_wrapper", return_value=0) as wrapper, \
             mock.patch.dict(os.environ, _isolated_env({"AGENT_DISPATCH_JOBS": str(jobs)}), clear=True), \
             contextlib.redirect_stdout(out):
            rc = OWNER.main(["--worker-type", "frame", "--route-node", node, "--start",
                             "--route-evidence", str(path), "--prompt-text", "probe"])
        argv = wrapper.call_args.args[0] if wrapper.called else []
        return SimpleNamespace(
            rc=rc, out=out.getvalue(), argv=argv, record=record, prepare=prepare,
            wrapper=Path(argv[0]).parts[-3] if argv else None,
            source=(re.search(r"(?m)^selection_source=(.*)$", out.getvalue()) or [None, None])[1])

    # --- d1: rt-ad3fb ---------------------------------------------------------------------

    def test_the_sealed_evidence_admits_opencode_only_through_its_parent_rows(self):
        _, doc = self._route("rt_ad3fb")
        rows = doc["dispatch_evidence"]["tuples"]
        self.assertEqual({r["status"] for r in rows if r["child_harness"] == "opencode"}, {"unsupported"})
        self.assertEqual({r["status"] for r in rows
                          if r["parent_harness"] == "opencode" and r["child_harness"] != "opencode"},
                         {"supported"})
        import route_authority
        self.assertEqual(sorted(route_authority.depth1_supported_harnesses(doc, worker_type="frame")),
                         sorted(self.HARNESSES))

    def test_a_frame_pin_places_both_legs_on_the_pinned_harness_as_route_pin(self):
        path, doc = self._route("rt_ad3fb")
        first = self._launch(path, "frame")
        self.assertEqual((first.rc, first.wrapper, first.source), (0, "opencode", "route-pin"), first.out)
        self.assertNotIn("--explicit-adapter", first.argv)
        second = self._launch(path, "frame-alternative", first=("opencode", "muse-spark"))
        self.assertEqual((second.rc, second.wrapper, second.source), (0, "opencode", "route-pin"), second.out)
        # the pinned pair is the user's choice, not a degraded pair
        self.assertNotIn("frame-other-harness-unusable", second.out)
        self.assertNotIn("frame-single-available-harness", second.out)
        second.record.assert_not_called()
        # the real frame_harness_admission runs inside the launch and accepts the pair
        import dispatch_contract
        self.assertEqual(dispatch_contract.frame_harness_admission(
            doc, path.parent / "jobs.log", [], ["opencode", "opencode"], ["top", "top"]), [])

    def test_the_alternative_joins_a_live_first_legs_cycle_without_walking_the_root(self):
        """The first leg's preparation looked the root over for the cycle both legs share; the
        alternative of a live first leg does not walk it again, one of an ended first leg does."""
        path, _ = self._route("rt_ad3fb")
        first = self._launch(path, "frame")
        self.assertEqual(first.prepare.call_args.kwargs["sibling_looked"], False)
        for status, extra, looked in (("running", "", True), ("open", "", True),
                                      ("done", ",cleanup_receipt_digest=sha256:settled", False)):
            with self.subTest(first_leg=status):
                second = self._launch(path, "frame-alternative", first=("opencode", "muse-spark"),
                                      first_row={"status": status, "extra": extra})
                self.assertEqual(second.rc, 0, second.out)
                self.assertEqual(second.prepare.call_args.kwargs["sibling_looked"], looked)

    def test_an_owner_pin_alone_leaves_the_frame_to_the_automatic_selection(self):
        _, doc = self._route("rt_ad3fb")
        owner_only = {"contract_version": 1, "owner": doc["selection_pins"]["owner"]}
        path, _ = self._route("rt_ad3fb", pins=owner_only)
        got = self._launch(path, "frame", scores={"claude": 40.0, "codex": 70.0, "opencode": 95.0})
        self.assertEqual(got.rc, 0, got.out)
        self.assertEqual(got.source, "configured-balanced", got.out)
        self.assertNotEqual(got.source, "route-pin")
        # primary (codex, claude) outranks the relief band although opencode has the most headroom
        self.assertEqual(got.wrapper, "codex", got.out)

    def _field_route(self, incident, *, pins="sealed", field="code", row=None, flat=None):
        path, doc = self._route(incident, pins=pins)
        doc["field"] = field
        if row is not None:
            doc["dispatch_allocation"]["field_weights"] = row
        if flat is not None:
            doc["dispatch_allocation"]["harness_weights"] = flat
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def test_the_start_receipt_names_the_flat_weights_the_field_and_its_row(self):
        row = {"claude": 0.95, "codex": 0.85, "opencode": 1.0}
        path = self._field_route("rt_ad3fb", row=row, flat={"opencode": 0.4})
        got = self._launch(path, "frame")
        self.assertEqual(got.rc, 0, got.out)
        lines = got.out.splitlines()
        self.assertIn("harness_weights=opencode:0.4", lines)
        self.assertIn("field=code", lines)
        self.assertIn("field_weights=claude:0.95,codex:0.85,opencode:1.0", lines)
        # a route with no field and no row says so in the same three lines
        bare = self._route("rt_ad3fb")[0]
        out = self._launch(bare, "frame").out.splitlines()
        self.assertIn("field=-", out)
        self.assertIn("field_weights=none", out)
        self.assertTrue(any(line.startswith("harness_weights=") for line in out), out)

    def test_a_field_row_does_not_move_a_route_pin(self):
        # the sealed pin places the frame on opencode; a row that weighs hard against it changes nothing
        row = {"claude": 1.0, "codex": 1.0, "opencode": 0.05}
        path = self._field_route("rt_ad3fb", row=row)
        got = self._launch(path, "frame")
        self.assertEqual((got.rc, got.wrapper, got.source), (0, "opencode", "route-pin"), got.out)

    def test_a_field_row_cannot_lift_a_harness_over_the_usage_gate_or_a_band(self):
        # owner pin only: the frame falls to the automatic selection. Primary (codex, claude) outranks
        # the relief opencode, and a row that favours opencode cannot change that.
        _, doc = self._route("rt_ad3fb")
        owner_only = {"contract_version": 1, "owner": doc["selection_pins"]["owner"]}
        row = {"claude": 0.05, "codex": 0.05, "opencode": 1.0}
        path = self._field_route("rt_ad3fb", pins=owner_only, row=row)
        got = self._launch(path, "frame", scores={"claude": 40.0, "codex": 70.0, "opencode": 95.0})
        self.assertEqual((got.rc, got.source), (0, "configured-balanced"), got.out)
        self.assertIn(got.wrapper, {"claude", "codex"}, got.out)

    def test_a_frame_pin_on_a_limited_harness_gives_the_choice_back_to_the_selection(self):
        path, _ = self._route("rt_ad3fb")
        got = self._launch(path, "frame", states={"claude": "ok", "codex": "ok", "opencode": "limited(usage-gate)"})
        self.assertEqual(got.rc, 0, got.out)
        self.assertNotEqual(got.source, "route-pin")
        self.assertIn(got.wrapper, {"claude", "codex"})

    # --- d2: rt-c987 ----------------------------------------------------------------------

    def _c987(self, scores=None, **kw):
        path, doc = self._route("rt_c987")
        incident = self.FIXTURE["rt_c987"]["incident_state"]
        from model_config import resolve_config
        from model_profile import resolve_profile_values
        config, _ = resolve_config("claude", source_root=ROOT)
        first_model = resolve_profile_values("claude", config, "top")["model"]
        got = self._launch(path, "frame-alternative", first=("claude", first_model),
                           scores=scores or incident["scores"], states=incident["states"], **kw)
        return got, config, first_model

    def test_a_gated_credit_only_harness_is_not_the_second_leg_and_the_reason_is_recorded(self):
        from model_profile import pair_model_rotation
        got, config, first_model = self._c987()
        self.assertEqual((got.rc, got.wrapper), (0, "claude"), got.out)
        self.assertIn("reason=frame-other-harness-unusable", got.out)
        # opencode (80, ungated) is a different quality band (relief): not a tie-break candidate
        self.assertNotEqual(got.wrapper, "opencode")
        got.record.assert_called_once()
        self.assertEqual(got.record.call_args.kwargs["reason"], "frame-other-harness-unusable")
        self.assertEqual(got.record.call_args.kwargs["detail"], "band:primary,codex:gated,opencode:not-in-band")
        # the same harness runs the second leg on another model
        rotated = pair_model_rotation("claude", config, "top", first_model)
        self.assertIn("model_diversity_proposal=proposed", got.out)
        self.assertIn(f"model_diversity_proposal_profile={rotated['profile']}", got.out)
        self.assertEqual(got.argv[got.argv.index("--pair-model-profile") + 1], rotated["profile"])

    def test_an_ungated_harness_of_the_same_band_is_the_second_leg(self):
        got, _, _ = self._c987(scores={"claude": 94, "codex": 60, "opencode": 80})
        self.assertEqual((got.rc, got.wrapper), (0, "codex"), got.out)
        self.assertNotIn("frame-other-harness-unusable", got.out)
        got.record.assert_not_called()


    def test_frame_alternative_exclusions_reach_the_receipt_and_ledger(self):
        for band, headroom, state, exclusion in (
            ("last_resort", 23, "ok", "not-in-band"),
            ("primary", 23, "ok", None),
            ("primary", 15, "ok", "gated"),
            ("primary", 23, "limited(fixture-only)", "ineligible"),
        ):
            with self.subTest(band=band, headroom=headroom, state=state), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "route.json"
                policy = {"primary": ["claude"], "relief": [], "last_resort": [], "promote_relief_below": 0}
                policy[band].append("codex")
                route = {
                    "route_id": "rt-fixture-frame-alternative", "route_hash": "sha256:fixture",
                    "capability": "autopilot-code", "capability_mode": "dev", "effective_intensity": "standard",
                    "slug": "fixture", "cwd": td,
                    "dispatch_evidence": {"tuples": [
                        {"status": "supported", "child_harness": h} for h in ("claude", "codex")
                    ]},
                    "dispatch_allocation": {
                        "strategy": "balanced", "window": 30, "usage_gate_used_percent": 85,
                        "harness_order": ["claude", "codex"],
                    },
                    "nodes": [
                        {"id": name, "worker_type": "frame", "unit": "plan/frame", "dispatch_depth": 1,
                         "launch_authority": "depth-0", "model_profile": "top", "role": "plan/frame",
                         "harness_policy": policy}
                        for name in ("frame", "frame-alternative")
                    ],
                }
                path.write_text(json.dumps(route), encoding="utf-8")
                got = self._launch(path, "frame-alternative", first=("claude", "fixture-first-model"),
                                   scores={"claude": 94, "codex": headroom},
                                   states={"claude": "ok", "codex": state, "opencode": "unknown"})
                self.assertEqual((got.rc, got.wrapper), (0, "claude" if exclusion else "codex"), got.out)
                trace = next(line for line in got.out.splitlines() if line.startswith("trace.4="))
                ledger = Path(td) / "degradations" / f"{route['route_id']}.jsonl"
                if exclusion is None:
                    self.assertTrue(trace.endswith(";deviation_reason=none"), trace)
                    self.assertFalse(ledger.exists())
                    continue
                expected = f"band:primary,codex:{exclusion}"
                self.assertTrue(trace.endswith(f";deviation_reason=frame-other-harness-unusable;deviation_detail={expected}"),
                                trace)
                rows = [json.loads(line) for line in ledger.read_text().splitlines()]
                self.assertEqual([(row["reason"], row["detail"]) for row in rows],
                                 [("frame-other-harness-unusable", expected)])


if __name__ == "__main__":
    unittest.main()
