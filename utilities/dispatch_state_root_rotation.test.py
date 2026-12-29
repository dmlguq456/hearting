#!/usr/bin/env python3
"""I-2 regression (assignment 검증요구 (a) / plan-check round-1 T4, frame §4):
a completion marker written under the canonical dispatch state root
(dirname of AGENT_DISPATCH_JOBS) must survive a release rotation that
physically deletes the old packaged AGENT_HOME (tools/install/distribution.py
_cleanup_releases), and every reader -- completion_marker_gate,
dispatch-registry.py, tools/fleet/route.py -- must still find the same
marker afterward. Before this cycle, the writer used
$AGENT_HOME/.dispatch/completion, which _cleanup_releases deletes wholesale
every second rotation.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "utilities"))


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ROUTE = _load("route_for_rotation_test", "utilities/capability-route.py")
REGISTRY = _load("dispatch_registry_for_rotation_test", "utilities/dispatch-registry.py")
FLEET_ROUTE = _load("fleet_route_for_rotation_test", "tools/fleet/route.py")
DISTRIBUTION = _load("distribution_for_rotation_test", "tools/install/distribution.py")
import dispatch_contract as DC  # noqa: E402


class DispatchStateRootRotationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

        # Fake runtime-state home: a stable location that survives rotation.
        self.runtime_jobs = self.base / "rt" / ".harness" / "dispatch" / "jobs.log"

        # Fake packaged release: this whole tree gets rmtree'd, simulating
        # tools/install/distribution.py _cleanup_releases dropping an old
        # release once a newer one has been kept.
        self.release = self.base / "releases" / "v1"
        (self.release / "core").mkdir(parents=True)
        (self.release / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")

        self.repo = self.base / "repo"
        self.repo.mkdir()
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "fixture@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Fixture"], check=True)
        (self.repo / "x").write_text("x", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "x"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "init"], check=True)

        self.artifact = self.base / ".agent_reports"
        self.artifact.mkdir()

        self._prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "CLAUDE_HOME")
        }
        os.environ["AGENT_HOME"] = str(self.release)
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.runtime_jobs)
        os.environ.pop("CLAUDE_HOME", None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temp.cleanup()

    def _compile_route(self):
        rows = [{
            "parent_harness": "codex", "parent_transport": "headless",
            "parent_sandbox": "workspace-write", "child_harness": "codex",
            "launch_authority": "conductor", "status": "supported",
            "probe_source": "rotation-fixture", "probe_time": "2026-08-12T00:00:00Z",
            "failure_class": "", "checked_worktree": str(self.repo.resolve()),
            "failure_scope": "none", "codex_command": "ok",
            "retry_on_isolated_worktree": 0,
        }]
        gate = {
            "spec_read": {"satisfied": True, "source": "fixture"},
            "drift_verdict": "within-spec", "workflow_mode": "tracked",
            "artifact_guard": {"satisfied": True, "source": "fixture"},
        }
        return ROUTE.compile_route(
            "autopilot-code", "dev", "strong", self.repo, self.artifact,
            signals=["shared-contract"], transport="headless", tracking="tracked",
            tracked_gate_evidence=gate,
            dispatch_evidence={"tuples": rows, "native_subagent": []},
        )

    def test_marker_survives_release_rotation_across_all_readers(self):
        route = self._compile_route()
        node = next(n for n in route["nodes"] if n["id"] == "plan")
        evidence = self.base / "plan.md"
        evidence.write_text("plan\n", encoding="utf-8")

        # complete_node() (not write_completion_marker() directly) is the real
        # entry point every wrapper uses -- it also publishes the exact-attempt
        # linkage sidecar that completion_marker_is_current()/the gate require.
        marker, _ = ROUTE.complete_node(
            route, node, "plan", evidence,
            attempt_id="att-rotation-fixture",
            explicit_attempt_metadata={
                "attempt_schema_version": 2,
                "dispatch_depth": 2,
                "transport": "headless",
                "execution_surface": "registered-headless",
                "registered_worker": True,
                "fallback_hop": "same-harness-headless",
            },
        )

        # State root is beside the runtime registry, never inside the release.
        state_root = DC.dispatch_state_root(self.runtime_jobs)
        canonical_path = state_root / "completion" / route["route_id"] / "plan.json"
        self.assertTrue(canonical_path.is_file())
        self.assertFalse(str(canonical_path).startswith(str(self.release)))

        # Simulate _cleanup_releases dropping the packaged root entirely.
        shutil.rmtree(self.release)
        self.assertFalse(self.release.exists())

        # Reader 1: dispatch_contract.completion_marker_gate (called with a
        # fabricated depends_on to force the marker lookup path).
        route_with_dep = dict(route)
        route_with_dep["nodes"] = [
            dict(n, depends_on=["plan"]) if n["id"] == "execute" else n
            for n in route["nodes"]
        ]
        route_file = self.base / "route.json"
        route_file.write_text(json.dumps(route_with_dep), encoding="utf-8")
        # completion_marker_gate must not raise completion-marker-missing for
        # the now-satisfied "plan" dependency of "execute".
        try:
            DC.completion_marker_gate(
                str(route_file), "execute", "start",
                self.release, self.runtime_jobs,
            )
        except DC.DispatchContractError as exc:
            self.assertNotEqual(
                exc.reason, "completion-marker-missing",
                f"reader 1 (completion_marker_gate) lost the marker after rotation: {exc.detail}",
            )

        # Reader 2: dispatch-registry.py's route_incomplete() -- the same
        # primitive Fleet's orphan classifier and preflight status use.
        fake_row = {
            "repo": str(self.repo), "worktree": str(self.repo), "slug": "owner",
            "meta": {
                "route_id": route["route_id"], "route_file": str(route_file),
                "attempt_id": "att-owner-fixture",
            },
        }
        incomplete, status = REGISTRY.route_incomplete(
            fake_row, self.release, rows=[fake_row], jobs=self.runtime_jobs,
        )
        self.assertEqual(status, "ok")
        self.assertNotIn("plan", incomplete)

        # Reader 3: tools/fleet/route.py gate_mark() -- the Fleet UI's own
        # completion-marker reader.
        passed = FLEET_ROUTE.gate_mark(route, "plan", home=str(self.release))
        self.assertIs(passed, True)

        # Read-fallback: an explicit legacy-relative candidate (no state root
        # override) must not find anything new post-rotation -- the writer
        # never wrote there -- proving the marker really lived at the new
        # root, not merely readable through a coincidence.
        legacy_marker = self.release / ".dispatch" / "completion" / route["route_id"] / "plan.json"
        self.assertFalse(legacy_marker.exists())


class IdempotentRepublishAcrossSpellingTest(unittest.TestCase):
    """Review P-1 (round-3 blocking): a republish of the same attempt from a
    process whose AGENT_HOME spells the same directory differently (pointer
    symlink vs resolved release) must be an idempotent no-op. Before the fix,
    _publish_completion_locked rebuilt the attempt sidecar in the current
    spelling and write_once's whole-byte comparison raised on every retry --
    the canonical recovery path (idempotent republish) was itself broken."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.release = self.base / "releases" / "v1"
        (self.release / "core").mkdir(parents=True)
        (self.release / "core" / "CORE.md").write_text("x\n", encoding="utf-8")
        self.current = self.base / "current"
        self.current.symlink_to(self.release)
        self.evidence = self.base / "evidence.md"
        self.evidence.write_text("evidence\n", encoding="utf-8")
        self.route = {
            "artifact_root": str(self.base / ".agent_reports"),
            "route_id": "rt-0000000000000001",
            "route_hash": "h" * 8,
            "registry_digest": "d" * 8,
        }
        self.node = {
            "completion_gate": "artifact",
            "dispatch_depth": 0,
            "execution_surface": "inline",
            "kind": "stage",
        }
        # SD-112 §13.33.2-(8) chain-3 supersession: the env-less fallback no
        # longer resolves relative to AGENT_HOME at all (pointer vs resolved
        # spelling is no longer part of its path derivation), so this
        # fixture must pin an isolated stable root instead of asserting
        # AGENT_HOME's own spelling ends up embedded in it -- and must not
        # touch the real developer HOME (C3) doing so.
        self.stable_home = self.base / "stable-home"
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ["HOME"] = str(self.stable_home)
        self.stable_completion = (
            self.stable_home / ".local" / "state" / "hearting" / "dispatch"
            / "completion" / "rt-0000000000000001"
        )

    def tearDown(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _publish(self, home):
        os.environ["AGENT_HOME"] = str(home)
        return ROUTE._publish_completion_locked(
            self.route, self.node, "plan", self.evidence,
            attempt_id="att-p1", attempt_metadata=None,
        )

    def test_republish_with_resolved_spelling_is_idempotent(self):
        self._publish(self.current)
        sidecars = list(
            self.stable_completion.glob("plan.att-*.attempt.json")
        )
        self.assertEqual(len(sidecars), 1)
        original_bytes = sidecars[0].read_bytes()
        recorded = json.loads(original_bytes)
        # Chain-3 no longer varies by AGENT_HOME spelling at all -- the
        # marker always lands under the one stable root.
        self.assertIn(str(self.stable_home), recorded["completion_marker"])

        # Same attempt, same files, AGENT_HOME now spelled as the resolved
        # release: must not raise, and must not rewrite the origin bytes.
        self._publish(self.release)
        self.assertEqual(sidecars[0].read_bytes(), original_bytes)


class FleetGateMarkSpellingFlipTest(unittest.TestCase):
    """Round-5 S-5 (non-blocking, regression added anyway): T-4 changed
    `tools/fleet/route.py`'s `gate_mark` self-ref comparison from a verbatim
    string check to `Path(...).resolve(strict=False)` identity, matching
    `agent_home_equivalent`. The fix itself is correct (owner/anchor both
    confirmed True/None -> True/True), but round-5 found no regression pins
    it -- reverting T-4 alone still left the existing rotation suite 3/3
    green, because that suite always calls `gate_mark` with the SAME home
    spelling the marker was written under. This test publishes under a
    symlinked (pointer-form) AGENT_HOME and reads with `home=` spelled as
    the resolved release, exercising the exact spelling-flip grid T-4
    fixed."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.release = self.base / "releases" / "v1"
        (self.release / "core").mkdir(parents=True)
        (self.release / "core" / "CORE.md").write_text("x\n", encoding="utf-8")
        self.current = self.base / "current"
        self.current.symlink_to(self.release)
        self.evidence = self.base / "evidence.md"
        self.evidence.write_text("evidence\n", encoding="utf-8")
        self.route = {
            "artifact_root": str(self.base / ".agent_reports"),
            "route_id": "rt-0000000000000002",
            "route_hash": "h" * 8,
            "registry_digest": "d" * 8,
            "schema_version": 2,
            "dispatch_contract_version": 3,
            "nodes": [{
                "id": "plan",
                "completion_gate": "artifact",
                "dispatch_depth": 0,
                "execution_surface": "inline",
                "kind": "stage",
            }],
        }
        self.node = self.route["nodes"][0]
        # SD-112 §13.33.2-(8) chain-3 supersession (see
        # IdempotentRepublishAcrossSpellingTest): the env-less fallback no
        # longer varies by AGENT_HOME spelling, so pin an isolated stable
        # root instead of the release tree, and never touch the real
        # developer HOME (C3) doing so.
        self.stable_home = self.base / "stable-home"
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ["HOME"] = str(self.stable_home)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_gate_mark_true_across_pointer_and_resolved_spelling(self):
        os.environ["AGENT_HOME"] = str(self.current)
        ROUTE._publish_completion_locked(
            self.route, self.node, "plan", self.evidence,
            attempt_id="att-gm1", attempt_metadata=None,
        )
        sidecar = (
            self.stable_home / ".local" / "state" / "hearting" / "dispatch"
            / "completion" / "rt-0000000000000002" / "plan.att-gm1.attempt.json"
        )
        self.assertTrue(sidecar.is_file())
        recorded = json.loads(sidecar.read_text())
        # Chain-3 no longer varies by AGENT_HOME spelling -- the marker
        # always lands under the one stable root, regardless of it.
        self.assertIn(str(self.stable_home), recorded["completion_marker"])

        # gate_mark is called with `home` spelled as the resolved release,
        # NOT the pointer form the marker was written under -- the
        # self-ref comparison inside gate_mark must resolve both sides,
        # not compare verbatim strings (that is what T-4 fixed).
        passed = FLEET_ROUTE.gate_mark(self.route, "plan", home=str(self.release))
        self.assertIs(passed, True)


class ReanchorImplementationParityTest(unittest.TestCase):
    """Round-5 S-6 (non-blocking, regression added anyway): two independent
    re-anchor implementations exist -- `utilities/capability-route.py`'s
    `_rewrite_migrated_attempt_links` (legacy-tree migration) and
    `tools/install/distribution.py`'s `_reanchor_succeeded_attempt_links`
    (release-rotation succession) -- because `tools/install/` intentionally
    does not import `utilities/` (T-1's boundary judgment, not reversed
    here). Round-5 found their serialization byte-identical but nothing
    enforcing that stays true (round-2 N-5 was exactly this drift). This
    pins byte-for-byte output parity across the shared, non-adversarial
    input domain both helpers actually see in production: a self-ref value
    nested under the old directory (ordinary re-anchor), a value carrying
    non-ASCII bytes, an unrelated key that must stay untouched, and a
    malformed sidecar that must be left byte-identical to its input. It does
    NOT assert parity on the round-5 S-1 prefix-collision grid --
    `_reanchor_succeeded_attempt_links` was deliberately hardened past
    `_rewrite_migrated_attempt_links` there because its call site's release
    names are attacker/operator-chosen strings, unlike the fixed-length
    `rt-<16hex>` route ids `_rewrite_migrated_attempt_links` only ever
    receives (review round-5 S-1 "참고" note) -- so intentional divergence
    on that one grid is correct, not drift."""

    def _run(self, fn, label, files, old, new):
        directory = old.parent / f"reanchor-run-{label}"
        directory.mkdir(parents=True)
        for name, payload in files.items():
            (directory / name).write_text(payload, encoding="utf-8")
        fn(directory, old, new)
        return {name: (directory / name).read_bytes() for name in files}

    def test_byte_identical_output_across_shared_grid(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        old = base / "old-dir"
        new = base / "new-dir"
        old.mkdir()

        ordinary = json.dumps({
            "schema_version": 2,
            "completion_marker": str(old / "plan.json"),
            "completion_marker_history": str(old / "plan.1.json"),
        }, indent=2, ensure_ascii=False) + "\n"
        unicode_value = json.dumps({
            "schema_version": 2,
            "completion_marker": str(old / "plan.json"),
            "completion_marker_history": str(old / "plan.1.json"),
            "evidence_path": "/tmp/이현대 evidence 日本語.md",
        }, indent=2, ensure_ascii=False) + "\n"
        unchanged_key = json.dumps({
            "schema_version": 2,
            "completion_marker": "/somewhere/else/plan.json",
            "completion_marker_history": "/somewhere/else/plan.1.json",
        }, indent=2, ensure_ascii=False) + "\n"
        malformed = "{not valid json"

        files = {
            "plan.att-ordinary.attempt.json": ordinary,
            "plan.att-unicode.attempt.json": unicode_value,
            "plan.att-unchanged.attempt.json": unchanged_key,
            "plan.att-malformed.attempt.json": malformed,
        }

        old_impl_output = self._run(
            lambda d, o, n: ROUTE._rewrite_migrated_attempt_links(d, o, n),
            "old", files, old, new,
        )
        new_impl_output = self._run(
            lambda d, o, n: DISTRIBUTION._reanchor_succeeded_attempt_links(d, o, n),
            "new", files, old, new,
        )

        self.assertEqual(set(old_impl_output), set(new_impl_output))
        for name in files:
            self.assertEqual(
                old_impl_output[name], new_impl_output[name],
                f"re-anchor output byte-diverged for {name}",
            )
        # Both must have actually rewritten the ordinary/unicode cases (a
        # trivially-passing no-op parity would not be evidence of anything).
        self.assertIn(str(new), old_impl_output["plan.att-ordinary.attempt.json"].decode())
        self.assertIn(str(new), new_impl_output["plan.att-ordinary.attempt.json"].decode())


class IdempotentRepublishAcrossRotationSuccessionTest(unittest.TestCase):
    """Review Q-1 (round-4 blocking): the spelling-only case above (P-1) does
    not cover the case the two-root fallback in
    utilities/capability-route.py:1494-1502 actually exists for -- a release
    rotation that physically deletes the directory the sidecar's self-ref
    recorded, with tools/install/distribution.py's `_succeed_dispatch_state`
    carrying the `.dispatch` tree forward into the new live release first.
    Before the fix, that carry-forward copied the sidecar byte-for-byte
    without re-anchoring its self-referential paths, so a same-attempt
    republish from the new release raised "immutable route already exists
    with different content" -- a regression this cycle's own succession
    behavior introduced (a pristine prune-without-succession republish
    succeeds)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HARNESS_DATA_ROOT", "HARNESS_STATE_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        os.environ["HARNESS_STATE_ROOT"] = str(self.base / "state")
        self.addCleanup(self._restore_env)

        self.release_a = DISTRIBUTION.data_root() / "releases" / "vA"
        self.release_b = DISTRIBUTION.data_root() / "releases" / "vB"
        for release in (self.release_a, self.release_b):
            (release / "core").mkdir(parents=True)
            (release / "core" / "CORE.md").write_text("x\n", encoding="utf-8")
        self.evidence = self.base / "evidence.md"
        self.evidence.write_text("evidence\n", encoding="utf-8")
        self.route = {
            "artifact_root": str(self.base / ".agent_reports"),
            "route_id": "rt-0000000000000003",
            "route_hash": "h" * 8,
            "registry_digest": "d" * 8,
        }
        self.node = {
            "completion_gate": "artifact",
            "dispatch_depth": 0,
            "execution_surface": "inline",
            "kind": "stage",
        }

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _publish(self, home):
        os.environ["AGENT_HOME"] = str(home)
        # SD-112 chain-3 supersession: the env-less fallback no longer
        # resolves under a specific release at all, so this fixture -- which
        # exercises _succeed_dispatch_state's release-embedded carry-forward
        # -- must pin the registry explicitly to keep landing there.
        os.environ["AGENT_DISPATCH_JOBS"] = str(Path(home) / ".dispatch" / "jobs.log")
        return ROUTE._publish_completion_locked(
            self.route, self.node, "plan", self.evidence,
            attempt_id="att-succ", attempt_metadata=None,
        )

    def test_republish_after_rotation_succession_is_idempotent(self):
        # 1. chain-(3) session publishes while `current` -> release A.
        self._publish(self.release_a)
        sidecar = (
            self.release_a / ".dispatch" / "completion" / "rt-0000000000000003"
            / "plan.att-succ.attempt.json"
        )
        self.assertTrue(sidecar.is_file())
        recorded_before = json.loads(sidecar.read_text())
        self.assertIn(str(self.release_a), recorded_before["completion_marker"])

        # 2. rotation retargets `current` -> release B; _succeed_dispatch_state
        # carries release A's `.dispatch` tree forward before A is deleted.
        current = DISTRIBUTION.current_path()
        current.parent.mkdir(parents=True, exist_ok=True)
        current.symlink_to(self.release_b)
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.release_a))

        migrated_sidecar = (
            self.release_b / ".dispatch" / "completion" / "rt-0000000000000003"
            / "plan.att-succ.attempt.json"
        )
        self.assertTrue(migrated_sidecar.is_file())
        migrated = json.loads(migrated_sidecar.read_text())
        # The carried-forward sidecar must record its NEW location, not the
        # stale release-A path it was copied from -- that is exactly what
        # write_once compares against on republish.
        self.assertIn(str(self.release_b), migrated["completion_marker"])
        self.assertNotIn(str(self.release_a), migrated["completion_marker"])

        shutil.rmtree(self.release_a)

        # 3. same attempt republishes from a chain-(3) session on release B
        # (e.g. a retry after a lost receipt) -- must be a no-op, not a hard
        # failure.
        try:
            self._publish(self.release_b)
        except ValueError as exc:
            self.fail(f"republish after rotation succession raised: {exc}")
        self.assertEqual(migrated_sidecar.read_text(), json.dumps(
            migrated, indent=2, ensure_ascii=False,
        ) + "\n")


class RetryAfterFailedSuccessionStaysFailedTest(unittest.TestCase):
    """Review V-1 (round-6 codex blocking): the first `_succeed_dispatch_state`
    pass correctly returns False on a malformed sidecar and the caller retains
    the candidate. But a retry pass copies nothing (every destination already
    exists), so before the fix the re-anchor set -- derived only from the copy
    set -- was empty, the retry returned True, and `_cleanup_releases` could
    delete the candidate while the live copy was still malformed. A retry must
    stay False until the live copy is actually repaired, and must succeed (with
    a re-anchored live sidecar) once it is."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HARNESS_DATA_ROOT", "HARNESS_STATE_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        # An installed migration journal must not redirect this legacy fixture
        # into the real stable state root.
        os.environ["HARNESS_STATE_ROOT"] = str(self.base / "state")
        self.addCleanup(self._restore_env)
        self.release_a = DISTRIBUTION.data_root() / "releases" / "vA"
        self.release_b = DISTRIBUTION.data_root() / "releases" / "vB"
        for release in (self.release_a, self.release_b):
            (release / "core").mkdir(parents=True)
            (release / "core" / "CORE.md").write_text("x\n", encoding="utf-8")

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_retry_with_malformed_live_sidecar_stays_failed(self):
        stale_dir = self.release_a / ".dispatch" / "completion" / "rt-v1"
        stale_dir.mkdir(parents=True)
        (stale_dir / "plan.att-bad.attempt.json").write_text(
            "{not json", encoding="utf-8"
        )
        current = DISTRIBUTION.current_path()
        current.parent.mkdir(parents=True, exist_ok=True)
        current.symlink_to(self.release_b)

        # First pass: copy succeeds, re-anchor fails on the malformed JSON.
        self.assertFalse(DISTRIBUTION._succeed_dispatch_state(self.release_a))
        live = (
            self.release_b / ".dispatch" / "completion" / "rt-v1"
            / "plan.att-bad.attempt.json"
        )
        self.assertTrue(live.is_file())

        # Retry: nothing new to copy -- must STILL be False (V-1), so the
        # caller keeps the candidate instead of deleting it.
        self.assertFalse(DISTRIBUTION._succeed_dispatch_state(self.release_a))

        # Repair the live copy with a valid sidecar still recording the old
        # release. The malformed legacy source still blocks deletion.
        live.write_text(
            json.dumps(
                {
                    "completion_marker": str(stale_dir / "plan.json"),
                    "completion_marker_history": str(stale_dir / "plan.1.json"),
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertFalse(DISTRIBUTION._succeed_dispatch_state(self.release_a))
        source_sidecar = stale_dir / "plan.att-bad.attempt.json"
        source_sidecar.write_text(
            json.dumps(
                {
                    "completion_marker": str(stale_dir / "plan.json"),
                    "completion_marker_history": str(stale_dir / "plan.1.json"),
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.release_a))
        repaired = json.loads(live.read_text(encoding="utf-8"))
        self.assertIn(str(self.release_b), repaired["completion_marker"])
        self.assertNotIn(str(self.release_a), repaired["completion_marker"])


class PrefixCollisionRotationSuccessionTest(unittest.TestCase):
    """Round-5 S-1 (blocking): `IdempotentRepublishAcrossRotationSuccessionTest`
    above uses release names `vA`/`vB`, which are never string prefixes of
    each other, so it cannot see this grid. A plain tag progression
    (`v0.9` -> `v0.9.1`) makes the pruned candidate's name a literal string
    prefix of the live release's name. Before the fix,
    `_reanchor_succeeded_attempt_links`'s unbounded `startswith` rewrote a
    sidecar the *live* release published for itself (not anything carried
    forward from the candidate) into a nonexistent `v0.9.1.1` path, and
    `_succeed_dispatch_state` still returned True so the candidate -- the
    only place the correct sidecar bytes existed -- was deleted."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HARNESS_DATA_ROOT", "HARNESS_STATE_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        os.environ["HARNESS_STATE_ROOT"] = str(self.base / "state")
        self.addCleanup(self._restore_env)

        self.release_a = DISTRIBUTION.data_root() / "releases" / "v0.9"
        self.release_b = DISTRIBUTION.data_root() / "releases" / "v0.9.1"
        for release in (self.release_a, self.release_b):
            (release / "core").mkdir(parents=True)
            (release / "core" / "CORE.md").write_text("x\n", encoding="utf-8")
        self.evidence = self.base / "evidence.md"
        self.evidence.write_text("evidence\n", encoding="utf-8")
        self.route = {
            "artifact_root": str(self.base / ".agent_reports"),
            "route_id": "rt-0000000000000004",
            "route_hash": "h" * 8,
            "registry_digest": "d" * 8,
        }
        self.node = {
            "completion_gate": "artifact",
            "dispatch_depth": 0,
            "execution_surface": "inline",
            "kind": "stage",
        }

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _publish(self, home, node_id):
        os.environ["AGENT_HOME"] = str(home)
        # SD-112 chain-3 supersession: see IdempotentRepublishAcrossRotation
        # SuccessionTest -- pin the registry explicitly under `home`.
        os.environ["AGENT_DISPATCH_JOBS"] = str(Path(home) / ".dispatch" / "jobs.log")
        return ROUTE._publish_completion_locked(
            self.route, self.node, node_id, self.evidence,
            attempt_id=f"att-{node_id}", attempt_metadata=None,
        )

    def test_live_sidecar_survives_rotation_succession_with_prefix_collision(self):
        # 1. chain-(3) session publishes route rt-0000000000000004's "plan" node while
        # `current` -> v0.9 (about to be pruned).
        self._publish(self.release_a, "plan")

        # 2. rotation retargets `current` -> v0.9.1 (the live release, whose
        # name is a string extension of v0.9's).
        current = DISTRIBUTION.current_path()
        current.parent.mkdir(parents=True, exist_ok=True)
        current.symlink_to(self.release_b)

        # 3. the live release publishes rt-0000000000000004's "execute" node under its own
        # power -- this sidecar was never copied from v0.9 and must not be
        # touched by v0.9's carry-forward.
        self._publish(self.release_b, "execute")
        live_sidecar = (
            self.release_b / ".dispatch" / "completion" / "rt-0000000000000004"
            / "execute.att-execute.attempt.json"
        )
        self.assertTrue(live_sidecar.is_file())
        live_bytes_before = live_sidecar.read_bytes()

        # 4. prune v0.9; its .dispatch tree carries forward into v0.9.1.
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.release_a))

        # The live sidecar's bytes -- including its self-referential path --
        # must be byte-for-byte unchanged. A boundary-less prefix match
        # rewrites "v0.9.1/..." into the nonexistent "v0.9.1.1/...".
        self.assertTrue(live_sidecar.is_file())
        self.assertEqual(live_sidecar.read_bytes(), live_bytes_before)
        corrupted = (
            DISTRIBUTION.data_root() / "releases" / "v0.9.1.1"
        )
        self.assertFalse(corrupted.exists())

        # The carried-forward "plan" sidecar must still be re-anchored to
        # its new (real) location.
        migrated_sidecar = (
            self.release_b / ".dispatch" / "completion" / "rt-0000000000000004"
            / "plan.att-plan.attempt.json"
        )
        self.assertTrue(migrated_sidecar.is_file())
        migrated = json.loads(migrated_sidecar.read_text())
        # NOTE: plain assertNotIn(str(self.release_a), ...) would be a false
        # positive here -- "v0.9" is a literal substring of "v0.9.1", so any
        # correctly re-anchored "v0.9.1/..." path also "contains" the v0.9
        # release path as a string. Assert the path-boundary-safe way: the
        # marker must actually live under release_b, not merely mention it.
        self.assertEqual(
            Path(migrated["completion_marker"]).relative_to(self.release_b),
            Path(".dispatch/completion/rt-0000000000000004/plan.json"),
        )


class SymlinkedDataRootRotationSuccessionTest(unittest.TestCase):
    """Round-5 S-3: the review claimed `_succeed_dispatch_state` compares an
    unresolved `candidate` path against a resolved `live_release` path, and
    that a symlinked data root makes the two prefixes silently mismatch. A
    direct reproduction here refutes that: a chain-(3) writer records its
    self-ref path in AGENT_HOME's literal (pointer-form) spelling
    (dispatch_contract.resolve_agent_home's "stored/compared state paths
    must keep pointer form"), and `candidate` carries that exact same
    spelling family, so `_relative_to_release`'s literal match already
    succeeds without resolving `candidate` -- resolving it, as the review's
    suggested fix proposed, actually breaks the match instead (verified by
    reverting to that approach and watching this test fail). This test
    pins the correct, verified behavior: re-anchoring still succeeds
    through a symlinked data root, and a later republish through the
    symlinked (pointer-form) AGENT_HOME spelling is idempotent against the
    resolved spelling the carry-forward wrote, because the idempotent-
    republish check (P-1) compares by resolved identity."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        real_root = self.base / "real_data"
        real_root.mkdir()
        link_root = self.base / "link_data"
        link_root.symlink_to(real_root)

        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HARNESS_DATA_ROOT", "HARNESS_STATE_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ["HARNESS_DATA_ROOT"] = str(link_root)
        os.environ["HARNESS_STATE_ROOT"] = str(self.base / "state")
        self.addCleanup(self._restore_env)

        self.release_a = DISTRIBUTION.data_root() / "releases" / "vA"
        self.release_b = DISTRIBUTION.data_root() / "releases" / "vB"
        for release in (self.release_a, self.release_b):
            (release / "core").mkdir(parents=True)
            (release / "core" / "CORE.md").write_text("x\n", encoding="utf-8")
        self.evidence = self.base / "evidence.md"
        self.evidence.write_text("evidence\n", encoding="utf-8")
        self.route = {
            "artifact_root": str(self.base / ".agent_reports"),
            "route_id": "rt-0000000000000005",
            "route_hash": "h" * 8,
            "registry_digest": "d" * 8,
        }
        self.node = {
            "completion_gate": "artifact",
            "dispatch_depth": 0,
            "execution_surface": "inline",
            "kind": "stage",
        }

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _publish(self, home):
        os.environ["AGENT_HOME"] = str(home)
        # SD-112 chain-3 supersession: see IdempotentRepublishAcrossRotation
        # SuccessionTest -- pin the registry explicitly under `home`.
        os.environ["AGENT_DISPATCH_JOBS"] = str(Path(home) / ".dispatch" / "jobs.log")
        return ROUTE._publish_completion_locked(
            self.route, self.node, "plan", self.evidence,
            attempt_id="att-symroot", attempt_metadata=None,
        )

    def test_republish_after_succession_through_symlinked_data_root(self):
        self._publish(self.release_a)
        sidecar = (
            self.release_a / ".dispatch" / "completion" / "rt-0000000000000005"
            / "plan.att-symroot.attempt.json"
        )
        self.assertTrue(sidecar.is_file())

        current = DISTRIBUTION.current_path()
        current.parent.mkdir(parents=True, exist_ok=True)
        current.symlink_to(self.release_b)
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.release_a))

        migrated_sidecar = (
            self.release_b / ".dispatch" / "completion" / "rt-0000000000000005"
            / "plan.att-symroot.attempt.json"
        )
        self.assertTrue(migrated_sidecar.is_file())
        migrated = json.loads(migrated_sidecar.read_text())
        # `new_release` (the copy target) is the resolved live release, so
        # the re-anchored value is the resolved spelling, not the symlinked
        # `link_data` pointer form -- readers compare by resolved identity
        # (agent_home_equivalent), so this is the correct outcome, not a
        # literal-spelling match against release_b's unresolved path.
        resolved_marker = Path(migrated["completion_marker"]).resolve(strict=False)
        self.assertEqual(
            resolved_marker,
            (self.release_b.resolve(strict=False) / ".dispatch" / "completion"
             / "rt-0000000000000005" / "plan.json"),
        )

        shutil.rmtree(self.release_a)
        try:
            self._publish(self.release_b)
        except ValueError as exc:
            self.fail(f"republish after rotation succession raised: {exc}")


def _row(ts, state, attempt_id, extra=""):
    """plan.md §3 Phase3 Step3.1 helper: a minimal 6-field registry row."""
    return (
        f"{ts}\t{state}\t/r\t/w\t{attempt_id}\t"
        f"attempt_schema_version=2,registered_worker=1,attempt_id={attempt_id},"
        f"harness=claude{extra}"
    )


class RotationRegistryCarryFidelityTest(unittest.TestCase):
    """plan.md §3 Phase3 Step3.1 (i)+(ii): before this cycle's fix,
    `_succeed_dispatch_state` copied `jobs.log` byte-for-byte -- either
    skipping a live registry outright (carrying nothing forward) or, absent
    a live registry, clobbering nothing but also gaining nothing from a
    later stale-side write. (i) pins that a live terminal row survives
    succession untouched even when the stale side still has that attempt
    open. (ii) reproduces the actual observed defect: a session kept
    writing to the *stale* registry after a first succession pass had
    already frozen a snapshot of it, and a second succession pass could not
    see that later write -- because the destination-exists byte copy makes
    every row after the first succession invisible to every succession
    after it."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in (
                "AGENT_HOME", "AGENT_DISPATCH_JOBS", "HARNESS_DATA_ROOT",
                "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT",
            )
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        os.environ["HOME"] = str(self.base / "stable-home")
        self.addCleanup(self._restore_env)

        self.old_release = DISTRIBUTION.data_root() / "releases" / "old"
        self.new_release = DISTRIBUTION.data_root() / "releases" / "new"
        for release in (self.old_release, self.new_release):
            (release / "core").mkdir(parents=True)
            (release / "core" / "CORE.md").write_text("x\n", encoding="utf-8")
        current = DISTRIBUTION.current_path()
        current.parent.mkdir(parents=True, exist_ok=True)
        current.symlink_to(self.new_release)

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_succession_never_reverts_terminal_attempt(self):
        live_jobs = self.new_release / ".dispatch" / "jobs.log"
        live_jobs.parent.mkdir(parents=True, exist_ok=True)
        live_row = _row(
            "2026-08-23T00:00:00Z", "done", "att-X",
            ",note=completed-marker,completion_marker=/tmp/m.json",
        )
        live_jobs.write_text(live_row + "\n", encoding="utf-8")

        stale_jobs = self.old_release / ".dispatch" / "jobs.log"
        stale_jobs.parent.mkdir(parents=True, exist_ok=True)
        stale_open = _row("2026-08-22T00:00:00Z", "open", "att-X")
        stale_q = _row("2026-08-22T00:00:01Z", "done", "att-Q")
        stale_jobs.write_text(stale_open + "\n" + stale_q + "\n", encoding="utf-8")

        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.old_release))

        lines = live_jobs.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, [live_row, stale_q])
        self.assertEqual(lines[0].split("\t")[1], "done")
        self.assertIn("note=completed-marker", lines[0])
        self.assertIn("completion_marker=/tmp/m.json", lines[0])

        before = live_jobs.read_text(encoding="utf-8")
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.old_release))
        self.assertEqual(live_jobs.read_text(encoding="utf-8"), before)

    def test_rotation_carry_recovers_late_close_and_late_rows(self):
        stale_jobs = self.old_release / ".dispatch" / "jobs.log"
        stale_jobs.parent.mkdir(parents=True, exist_ok=True)
        row_y = _row(
            "2026-08-22T00:00:00Z", "open", "att-Y",
            ",dispatch_depth=2,transport=headless,"
            "execution_surface=registered-headless,fallback_hop=same-harness-headless",
        )
        row_z = _row("2026-08-22T00:00:01Z", "done", "att-Z")
        stale_jobs.write_text(row_y + "\n" + row_z + "\n", encoding="utf-8")

        live_jobs = self.new_release / ".dispatch" / "jobs.log"
        self.assertFalse(live_jobs.is_file())

        # 1st succession -- live is created with both stale rows.
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.old_release))
        self.assertTrue(live_jobs.is_file())
        self.assertEqual(len(live_jobs.read_text(encoding="utf-8").splitlines()), 2)

        # A session that froze `current` before rotation kept writing to the
        # now-stale registry afterward: it closes att-Y and registers a
        # brand-new att-W that no succession pass has ever seen.
        DC.close_attempt_row(
            stale_jobs, "att-Y", "completed-marker",
            evidence={
                "reconcile_reason": "test", "detected_by": "test", "failure_class": "pass",
            },
        )
        row_w = _row("2026-08-22T00:00:02Z", "done", "att-W")
        with stale_jobs.open("a", encoding="utf-8") as handle:
            handle.write(row_w + "\n")

        # 2nd succession -- the next rotation or prune pass's own
        # fail-closed safety net (core/OPERATIONS.md §5.10).
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.old_release))

        lines = live_jobs.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        att_y_lines = [line for line in lines if "attempt_id=att-Y" in line]
        self.assertEqual(len(att_y_lines), 1)
        self.assertEqual(att_y_lines[0].split("\t")[1], "done")
        self.assertEqual(len([line for line in lines if "attempt_id=att-W" in line]), 1)
        self.assertEqual(len([line for line in lines if "attempt_id=att-Z" in line]), 1)

        before = live_jobs.read_text(encoding="utf-8")
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(self.old_release))
        self.assertEqual(live_jobs.read_text(encoding="utf-8"), before)


class RegistryRepairStaleRowTest(unittest.TestCase):
    """plan.md §3 Phase3 Step3.2 (iii): `repair-stale-row` must close
    exactly the shape of stale row the real registry showed (plan §2.4) --
    marker-backed positive, marker-missing, axis-skew, and
    route-identity-absent negatives -- and must be a strict no-op once a
    row is already terminal or has already been repaired."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        (self.home / "core").mkdir(parents=True)
        (self.home / "core" / "CORE.md").write_text("x\n", encoding="utf-8")
        self.jobs = self.home / ".dispatch" / "jobs.log"
        self.jobs.parent.mkdir(parents=True, exist_ok=True)
        self.prior_env = {
            key: os.environ.get(key)
            for key in (
                "AGENT_HOME", "AGENT_DISPATCH_JOBS",
                "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT",
            )
        }
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ["HOME"] = str(self.base / "stable-home")
        os.environ["AGENT_HOME"] = str(self.home)
        # SD-112 chain-3 supersession: the env-less fallback no longer
        # resolves under `self.home` at all, so pin the registry explicitly
        # to the location this fixture already prepared (`self.jobs`) and
        # passes to `dispatch-registry.py --jobs` -- never touch the real
        # developer HOME (C3) via the old checkout-relative fallback.
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _publish(self, route_id, node_id, attempt_id, dispatch_depth=2):
        evidence = self.base / f"evidence-{attempt_id}.md"
        evidence.write_text("evidence\n", encoding="utf-8")
        route = {"artifact_root": str(self.base / ".agent_reports"), "route_id": route_id, "route_hash": "h" * 8, "registry_digest": "d" * 8}
        node = {
            "completion_gate": "artifact",
            "dispatch_depth": dispatch_depth,
            "execution_surface": "registered-headless",
            "kind": "stage",
        }
        attempt_metadata = {
            "attempt_schema_version": 2,
            "dispatch_depth": dispatch_depth,
            "transport": "headless",
            "execution_surface": "registered-headless",
            "registered_worker": True,
            "fallback_hop": "same-harness-headless",
        }
        ROUTE._publish_completion_locked(
            route, node, node_id, evidence,
            attempt_id=attempt_id, attempt_metadata=attempt_metadata,
        )

    def _row(self, state, attempt_id, extra=""):
        return _row("2026-08-23T00:00:00Z", state, attempt_id, extra)

    def _run(self, attempt_id, *, apply=False):
        argv = [
            "dispatch-registry.py", "repair-stale-row",
            "--jobs", str(self.jobs), "--attempt", attempt_id,
            "--agent-home", str(self.home),
        ]
        if apply:
            argv.append("--apply")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = REGISTRY.main(argv)
        return code, buffer.getvalue()

    def test_positive_marker_backed_repair(self):
        self._publish("rt-0000000000000006", "frame", "att-good")
        row = self._row(
            "open", "att-good",
            ",route_id=rt-0000000000000006,route_node=frame,dispatch_depth=2,transport=headless,"
            "execution_surface=registered-headless,fallback_hop=same-harness-headless,"
            "route_hash=hhhhhhhh,registry_digest=dddddddd,completion_gate=artifact",
        )
        self.jobs.write_text(row + "\n", encoding="utf-8")

        before = self.jobs.read_text(encoding="utf-8")
        code, out = self._run("att-good")
        self.assertEqual(code, 0)
        self.assertIn("would-repair", out)
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), before)

        code, out = self._run("att-good", apply=True)
        self.assertEqual(code, 0)
        self.assertIn('"repaired"', out)
        after = self.jobs.read_text(encoding="utf-8")
        self.assertNotEqual(after, before)
        self.assertTrue(after.startswith("2026-08-23T00:00:00Z\tdone\t"))
        self.assertIn("note=completed-marker", after)
        self.assertIn("reconcile_reason=rotation-carry-stale-open", after)
        self.assertIn("detected_by=registry-repair", after)

    def test_negative_marker_missing(self):
        row = self._row(
            "open", "att-nomarker",
            ",route_id=rt-0000000000000007,route_node=frame,dispatch_depth=2,transport=headless,"
            "execution_surface=registered-headless,fallback_hop=same-harness-headless",
        )
        self.jobs.write_text(row + "\n", encoding="utf-8")
        before = self.jobs.read_text(encoding="utf-8")
        code, out = self._run("att-nomarker")
        self.assertEqual(code, 65)
        self.assertIn("refused:marker-missing", out)
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), before)
        self.assertFalse((self.jobs.parent / "repair" / "registry-repair.jsonl").exists())

    def test_negative_axis_skew(self):
        self._publish("rt-0000000000000008", "frame", "att-skew", dispatch_depth=2)
        row = self._row(
            "open", "att-skew",
            ",route_id=rt-0000000000000008,route_node=frame,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,fallback_hop=same-harness-headless,"
            "route_hash=hhhhhhhh,registry_digest=dddddddd,completion_gate=artifact",
        )
        self.jobs.write_text(row + "\n", encoding="utf-8")
        before = self.jobs.read_text(encoding="utf-8")
        code, out = self._run("att-skew")
        self.assertEqual(code, 65)
        self.assertIn("refused:axis-skew", out)
        self.assertIn('"dispatch_depth"', out)
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), before)

        # No mitigation flag exists for axis skew -- `--apply` alone must
        # not close this row either.
        code, out = self._run("att-skew", apply=True)
        self.assertEqual(code, 65)
        self.assertIn("refused:axis-skew", out)
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), before)

    def test_negative_route_identity_absent(self):
        row = self._row("open", "att-owner", ",owner_route_id=rt-owner")
        self.jobs.write_text(row + "\n", encoding="utf-8")
        before = self.jobs.read_text(encoding="utf-8")
        code, out = self._run("att-owner")
        self.assertEqual(code, 65)
        self.assertIn("refused:row-route-identity-absent", out)
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), before)

    def test_already_terminal_is_a_no_op(self):
        row = self._row("done", "att-done")
        self.jobs.write_text(row + "\n", encoding="utf-8")
        before = self.jobs.read_text(encoding="utf-8")
        code, out = self._run("att-done")
        self.assertEqual(code, 0)
        self.assertIn("already-terminal", out)
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), before)

    def test_repeat_apply_is_idempotent(self):
        self._publish("rt-0000000000000009", "frame", "att-idem")
        row = self._row(
            "open", "att-idem",
            ",route_id=rt-0000000000000009,route_node=frame,dispatch_depth=2,transport=headless,"
            "execution_surface=registered-headless,fallback_hop=same-harness-headless,"
            "route_hash=hhhhhhhh,registry_digest=dddddddd,completion_gate=artifact",
        )
        self.jobs.write_text(row + "\n", encoding="utf-8")
        code, _ = self._run("att-idem", apply=True)
        self.assertEqual(code, 0)
        after_first = self.jobs.read_text(encoding="utf-8")

        code, out = self._run("att-idem", apply=True)
        self.assertEqual(code, 0)
        self.assertIn("already-terminal", out)
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), after_first)


class RegistryRowIdentityParityTest(unittest.TestCase):
    """plan.md §3 Phase3 Step3.3: `DISTRIBUTION._registry_row_identity` is a
    hand-written stdlib mirror of `DC._row_identity`
    (utilities/dispatch_contract.py). A silent drift between the two would
    let the registry-carry merge (Phase 1) disagree with every other
    reader/writer of these rows about what "the same attempt" means."""

    GRID = [
        ["t", "open", "/r", "/w", "s", "attempt_id=att-1,harness=claude"],
        ["t", "open", "/r", "/w", "s", "route_id=rt-1,route_node=frame,parent=att-owner"],
        ["t", "open", "/r", "/w", "s", "harness=claude,registered_worker=1"],
        ["t", "open", "/r", "/w", "s"],
        ["t", "open", "/r", "/w", "s", "attempt_id=att-1", "extra"],
        ["t", "open", "/r", "/w", "s", "attempt_id=att=weird"],
        ["t", "open", "/r", "/w", "s", ""],
        ["t", "open", "/r", "/w", "s", "attempt_id=att-first,attempt_id=att-second"],
        ["t", "open", "/r", "/w", "s", "attempt_id="],
    ]

    def test_identity_parity_across_grid(self):
        for fields in self.GRID:
            with self.subTest(fields=fields):
                self.assertEqual(
                    DISTRIBUTION._registry_row_identity(fields),
                    DC._row_identity(fields),
                )


class StableStateRootParityTest(unittest.TestCase):
    """SD-112 decision 6: `tools/install/distribution.py`'s standalone
    `stable_state_root()` mirror must resolve to the exact same absolute
    path as `utilities/dispatch_contract.py`'s runtime helper for the same
    env matrix -- the installer cannot import `utilities/` (bootstrap
    constraint), so the two copies are bound together by this fixture
    instead of a shared import."""

    def _matrix(self, base):
        return [
            {"HOME": str(base / "home1")},
            {"HOME": str(base / "home2"), "XDG_STATE_HOME": str(base / "xdg2")},
            {
                "HOME": str(base / "home3"),
                "XDG_STATE_HOME": str(base / "xdg3"),
                "HARNESS_STATE_ROOT": str(base / "hsr3"),
            },
            {"HOME": str(base / "home4"), "HARNESS_STATE_ROOT": str(base / "hsr4")},
        ]

    def test_installer_mirror_matches_runtime_helper_across_env_matrix(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for env in self._matrix(base):
                with self.subTest(env=env):
                    self.assertEqual(
                        DISTRIBUTION.stable_state_root(env),
                        DC.stable_state_root(env),
                    )

    def test_installer_mirror_empty_environ_never_touches_live_home(self):
        with self.assertRaises(DISTRIBUTION.DistributionError):
            DISTRIBUTION.stable_state_root({})
        with self.assertRaises(DC.DispatchContractError):
            DC.stable_state_root({})


class MigrationAliasWriterReaderParityTest(unittest.TestCase):
    """SD-112 §13.33.2-(3)/(4): the record the installer writes at M4 must be
    one the runtime's alias reader actually accepts.

    The two sides live in different modules that cannot import each other, so
    nothing but this fixture stops them from drifting. They did drift once:
    the writer emitted bare hex digests while the reader's contract is the
    repository-wide `sha256:<64 hex>` spelling -- invisible for as long as the
    reader only checked that the field was non-empty.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT", "HARNESS_DATA_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ["HOME"] = str(self.base / "stable-home")
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _migrate_one_release(self):
        release = DISTRIBUTION.data_root() / "releases" / "v-alias-parity"
        (release / "core").mkdir(parents=True)
        (release / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        legacy_dispatch = release / ".dispatch"
        legacy_dispatch.mkdir(parents=True)
        (legacy_dispatch / "jobs.log").write_text(
            "2026-08-01T00:00:00Z\tdone\t/r\t/w\tatt-alias\t"
            "attempt_schema_version=2,registered_worker=1,attempt_id=att-alias,"
            "harness=claude\n",
            encoding="utf-8",
        )
        result = DISTRIBUTION.run_dispatch_state_migration(
            legacy_dispatch, environ=os.environ
        )
        self.assertEqual(result["status"], "completed")
        return legacy_dispatch / "jobs.log"

    def test_installer_written_record_is_accepted_by_the_runtime_reader(self):
        legacy_jobs = self._migrate_one_release()
        stable_root = DC.stable_state_root(os.environ)
        record = DC.resolve_completed_alias(stable_root, legacy_jobs)
        self.assertIsNotNone(
            record,
            "the M4 record the installer just wrote must pass the runtime's "
            "own structural validation",
        )
        self.assertTrue(DC._alias_record_valid(record))
        for value in (
            record["legacy_jobs_identity"]["content_digest"],
            record["stable_jobs_identity"]["content_digest"],
            record["source_digest"],
            record["target_digest"],
        ):
            self.assertTrue(DC._alias_digest_well_formed(value), value)

    def test_pruned_source_resolves_through_the_written_record(self):
        legacy_jobs = self._migrate_one_release()
        shutil.rmtree(legacy_jobs.parent)
        resolution = DC.resolve_dangling_registry(legacy_jobs, environ=os.environ)
        self.assertEqual(resolution.status, "aliased")
        self.assertEqual(
            resolution.jobs_path, DC.stable_state_root(os.environ) / "jobs.log"
        )


class RestoredFromAnotherHostTest(unittest.TestCase):
    """`session recovery restore` unpacks a source host's dispatch root elsewhere; its sealed records keep the
    source's absolute paths, and each names the same place in the restored root."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(os.path.realpath(tmp.name))
        self.source = base / "home" / "state" / "hearting" / "dispatch"       # also this host's own live root
        self.restored = base / "restored" / "hearting" / "dispatch"
        for root in (self.source, self.restored):
            root.mkdir(parents=True)
            (root / "jobs.log").touch()
        self.mark({"jobs": str(self.source / "jobs.log")})

    def mark(self, *sources):
        (self.restored / DC.RECOVERED_FILENAME).write_text(json.dumps({"sources": list(sources)}))

    def test_a_source_path_names_the_same_place_in_the_restored_root_only(self):
        link = Path("completion") / "rt-1" / "plan.json"
        self.assertTrue(DC.agent_home_equivalent(self.source / link, self.restored / link))
        self.assertTrue(DC.agent_home_equivalent(self.restored / link, self.source / link))
        self.assertFalse(DC.agent_home_equivalent(self.source / "completion/rt-2/plan.json", self.restored / link))
        self.assertTrue(DC.same_registry(str(self.source / "jobs.log"), self.restored / "jobs.log"))
        self.assertFalse(DC.same_registry(str(self.restored / "jobs.log"), self.source / "jobs.log"))
        self.assertFalse(DC.same_registry(None, self.restored / "jobs.log"))
        self.mark({"jobs": "/first/dispatch/jobs.log"}, {"jobs": str(self.source / "jobs.log")})     # moved twice
        self.assertTrue(DC.same_registry("/first/dispatch/jobs.log", self.restored / "jobs.log"))
        # destructive-ok: reason=an ordinary dispatch root carries no such record; boundary=one fixture file under this test's temp root
        (self.restored / DC.RECOVERED_FILENAME).unlink()
        self.assertFalse(DC.agent_home_equivalent(self.source / link, self.restored / link))

    def test_a_sealed_source_registry_resolves_to_the_restored_one_not_to_this_hosts_own(self):
        sealed = self.source / "jobs.log"
        env = {"XDG_STATE_HOME": str(self.restored.parents[1])}
        self.assertEqual(DC.resolve_dangling_registry(sealed, environ=env)[:2], ("aliased", self.restored / "jobs.log"))
        own = {"XDG_STATE_HOME": str(self.source.parents[1])}
        self.assertEqual(DC.resolve_dangling_registry(sealed, environ=own)[:2], ("exact", sealed))


class MigrationAliasRecordValidationTest(unittest.TestCase):
    """SD-112 §13.33.2-(3): `completed` plus a filled-in field is not a
    digest check. Each case below is a record that is *structurally complete*
    in the old sense and must still be refused."""

    def _record(self, **overrides):
        record = {
            "record_version": DC.MIGRATION_ALIAS_RECORD_VERSION,
            "status": "completed",
            "legacy_jobs_identity": {
                "path": "/legacy/.dispatch/jobs.log",
                "content_digest": "sha256:" + "a" * 64,
            },
            "stable_jobs_identity": {
                "path": "/stable/hearting/dispatch/jobs.log",
                "content_digest": "sha256:" + "b" * 64,
            },
            "source_digest": "sha256:" + "c" * 64,
            "target_digest": "sha256:" + "d" * 64,
        }
        record.update(overrides)
        return record

    def test_well_formed_record_is_accepted(self):
        self.assertTrue(DC._alias_record_valid(self._record()))
        self.assertTrue(
            DC._alias_record_valid(
                self._record(route_hash="sha256:" + "e" * 64)
            )
        )

    def test_non_digest_content_digest_is_refused(self):
        for bad in ("x", "sha256:", "sha256:" + "a" * 63, "a" * 64, "SHA256:" + "a" * 64,
                    "sha256:" + "A" * 64, 1, None):
            with self.subTest(bad=bad):
                record = self._record()
                record["stable_jobs_identity"]["content_digest"] = bad
                self.assertFalse(DC._alias_record_valid(record))

    def test_non_digest_tree_digest_is_refused(self):
        for field in ("source_digest", "target_digest"):
            with self.subTest(field=field):
                self.assertFalse(DC._alias_record_valid(self._record(**{field: "x"})))

    def test_relative_or_empty_identity_path_is_refused(self):
        for bad in ("relative/jobs.log", "", None, 7):
            with self.subTest(bad=bad):
                record = self._record()
                record["legacy_jobs_identity"]["path"] = bad
                self.assertFalse(DC._alias_record_valid(record))

    def test_present_but_malformed_route_hash_is_refused(self):
        # Absent is allowed (verified only when present); garbage is not --
        # otherwise a forgery opts out of the extra check for free.
        self.assertFalse(DC._alias_record_valid(self._record(route_hash="nope")))


class MigrationM0ToM4PromotionTest(unittest.TestCase):
    """SD-112 M0-M4 + B-1/B-13b: a full migration run promotes a
    release-embedded `.dispatch` tree into the stable root, and the stable
    registry's `jobs.log` identity (path, device, inode, ctime) survives
    two subsequent rotations that have nothing new to carry -- the
    cycle-2 gate for SD-111."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT", "HARNESS_DATA_ROOT")
        }
        self.stable_home = self.base / "stable-home"
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ["HOME"] = str(self.stable_home)
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _make_release(self, name, ts):
        rel = DISTRIBUTION.data_root() / "releases" / name
        (rel / "core").mkdir(parents=True)
        (rel / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        os.utime(rel, (ts, ts))
        return rel

    def _stable_jobs_observation(self, label, stable_jobs):
        st = stable_jobs.stat()
        return {
            "label": label,
            "jobs_path": str(stable_jobs),
            "st_dev": st.st_dev,
            "st_ino": st.st_ino,
            "st_ctime_ns": st.st_ctime_ns,
        }

    def test_b1_stable_jobs_identity_survives_three_rotations(self):
        import time

        future = time.time() + 60_000_000
        v1 = self._make_release("v-b1-1", future)

        (v1 / ".dispatch").mkdir(parents=True)
        (v1 / ".dispatch" / "jobs.log").write_text(
            "2026-08-01T00:00:00Z\tdone\t/r\t/w\tatt-b1\t"
            "attempt_schema_version=2,registered_worker=1,attempt_id=att-b1,"
            "harness=claude\n",
            encoding="utf-8",
        )
        DISTRIBUTION.current_path().parent.mkdir(parents=True, exist_ok=True)
        DISTRIBUTION.current_path().symlink_to(v1)

        result = DISTRIBUTION.run_dispatch_state_migration(
            v1 / ".dispatch", environ=os.environ
        )
        self.assertEqual(result["status"], "completed")
        self.assertTrue(DISTRIBUTION._dispatch_migration_promoted(os.environ))

        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        stable_jobs = stable_root / "jobs.log"
        observations = [self._stable_jobs_observation("v1_post_migration", stable_jobs)]

        v2 = self._make_release("v-b1-2", future + 1)
        DISTRIBUTION.current_path().unlink()
        DISTRIBUTION.current_path().symlink_to(v2)
        DISTRIBUTION._cleanup_releases(keep=set())
        # Retention floor: only 2 candidates exist (v1, v2) -- neither is
        # pruned yet, and B-13b's "no new delta" claim needs a call that has
        # nothing left to carry.
        self.assertTrue(v1.exists())
        observations.append(self._stable_jobs_observation("v2_post_rotation", stable_jobs))

        v3 = self._make_release("v-b1-3", future + 2)
        DISTRIBUTION.current_path().unlink()
        DISTRIBUTION.current_path().symlink_to(v3)
        DISTRIBUTION._cleanup_releases(keep=set())
        self.assertFalse(v1.exists(), "v1 should be pruned once retention floor moves past it")
        observations.append(self._stable_jobs_observation("v3_post_rotation", stable_jobs))

        path_same = len({o["jobs_path"] for o in observations}) == 1
        device_inode_same = len({(o["st_dev"], o["st_ino"]) for o in observations}) == 1
        no_recreation = len({o["st_ctime_ns"] for o in observations}) == 1
        stable_text = stable_jobs.read_text(encoding="utf-8")
        stable_lines = [line for line in stable_text.splitlines() if line.strip()]
        owner_terminal = len(stable_lines) == 1 and stable_lines[0].split("\t")[1] == "done"
        stable_digest_preserved = len(stable_lines) == 1

        grade = {
            "result": "pass" if all(
                [path_same, device_inode_same, no_recreation, owner_terminal, stable_digest_preserved]
            ) else "fail",
            "conditions": {
                "path_same": path_same,
                "device_inode_same": device_inode_same,
                "no_recreation": no_recreation,
                "owner_terminal": owner_terminal,
                "stable_digest_preserved": stable_digest_preserved,
            },
        }
        self.assertEqual(grade["result"], "pass", grade)

        # B-13b: promoted _succeed_dispatch_state carries no new delta across
        # the two rotations above -- active-release `.dispatch` never grew.
        self.assertFalse((v2 / ".dispatch" / "jobs.log").exists())
        self.assertFalse((v3 / ".dispatch" / "jobs.log").exists())


class MigrationIdempotencyAndAbortTest(unittest.TestCase):
    """SD-112 B-9/B-11: a copy/verify fault aborts the migration (no
    promotion, no partial canonical file, legacy source unharmed), and a
    second run against the same, unchanged source is a true no-op."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "release" / ".dispatch"
        self.source.mkdir(parents=True)
        (self.source / "jobs.log").write_text(
            "2026-08-01T00:00:00Z\tdone\t/r\t/w\tatt-x\t"
            "attempt_schema_version=2,registered_worker=1,attempt_id=att-x,"
            "harness=claude\n",
            encoding="utf-8",
        )
        (self.source / "logs").mkdir()
        (self.source / "logs" / "note.txt").write_text("hello\n", encoding="utf-8")
        self.env = {"HOME": str(self.base / "home")}

    def test_idempotent_rerun_copies_nothing_and_stays_completed(self):
        first = DISTRIBUTION.run_dispatch_state_migration(self.source, environ=self.env)
        self.assertEqual(first["status"], "completed")
        stable_root = DISTRIBUTION.stable_state_root(self.env)
        note = stable_root / "logs" / "note.txt"
        before_stat = note.stat()

        second = DISTRIBUTION.run_dispatch_state_migration(self.source, environ=self.env)
        self.assertEqual(second["status"], "already-completed")
        after_stat = note.stat()
        self.assertEqual(before_stat.st_ino, after_stat.st_ino)
        self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)

        journal = DISTRIBUTION._read_migration_journal(stable_root)
        completed = [r for r in journal if r.get("status") == "completed"]
        self.assertEqual(len(completed), 1)

    def test_copy_fault_aborts_without_promotion_or_partial_file(self):
        # Sabotage the copy destination the same way the existing T-2
        # rotation fixture does: pre-create the target file's parent as a
        # plain file so mkdir(parents=True) raises inside the copy loop.
        env = {"HOME": str(self.base / "home-fault")}
        stable_root = DISTRIBUTION.stable_state_root(env)
        stable_root.mkdir(parents=True)
        os.chmod(stable_root, 0o700)
        (stable_root / "logs").write_text("not a directory\n", encoding="utf-8")

        result = DISTRIBUTION.run_dispatch_state_migration(self.source, environ=env)
        self.assertEqual(result["status"], "aborted")
        self.assertFalse(DISTRIBUTION._dispatch_migration_promoted(env))

        journal = DISTRIBUTION._read_migration_journal(stable_root)
        statuses = [r.get("status") for r in journal]
        self.assertIn("aborted", statuses)
        self.assertNotIn("completed", statuses)

        # No partial canonical registry -- the additive copy loop never
        # reaches jobs.log's own merge step's aftermath being mistaken for
        # a completed file; the legacy source itself must be untouched.
        self.assertTrue((self.source / "jobs.log").is_file())
        self.assertIn("att-x", (self.source / "jobs.log").read_text(encoding="utf-8"))


class StableRegistrySnapshotAndDeletionPreconditionTest(unittest.TestCase):
    """SD-112 §13.33.2-(5)/decision 2: the stable registry's third
    reference-registry source and the post-promotion deletion precondition.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.env = {"HOME": str(self.base / "home")}
        self.stable_root = DISTRIBUTION.stable_state_root(self.env)

    def _row(self, status, attempt_id, launch_home=None):
        pipe = f"attempt_id={attempt_id},harness=claude"
        if launch_home is not None:
            pipe += f",launch_home={launch_home}"
        return f"2026-08-01T00:00:00Z\t{status}\t/r\t/w\t{attempt_id}\t{pipe}"

    def test_missing_stable_registry_is_an_empty_snapshot(self):
        self.assertEqual(DISTRIBUTION._stable_registry_snapshot(self.env), [])

    def test_unreadable_malformed_stable_registry_raises_typed_refusal(self):
        self.stable_root.mkdir(parents=True)
        (self.stable_root / "jobs.log").write_text("not\tenough\tfields\n", encoding="utf-8")
        with self.assertRaises(DISTRIBUTION.DistributionError) as ctx:
            DISTRIBUTION._stable_registry_snapshot(self.env)
        self.assertIn("registry-unreadable", str(ctx.exception))

    def test_duplicate_and_conflicting_rows_normalize_per_decision_2(self):
        self.stable_root.mkdir(parents=True)
        candidate = self.base / "candidate-release"
        candidate.mkdir()
        byte_identical = self._row("open", "att-dup", str(candidate))
        open_then_done = [
            self._row("open", "att-term", str(candidate)),
            self._row("done", "att-term", str(candidate)),
        ]
        conflicting_open = [
            self._row("open", "att-conflict", str(candidate)),
            self._row("open", "att-conflict", str(self.base / "other-release")),
        ]
        (self.stable_root / "jobs.log").write_text(
            "\n".join(
                [byte_identical, byte_identical] + open_then_done + conflicting_open
            )
            + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(DISTRIBUTION.DistributionError):
            DISTRIBUTION._stable_registry_snapshot(self.env)

        # Isolate the two normalization rules that do NOT involve a
        # conflict, without the conflicting rows above short-circuiting them.
        (self.stable_root / "jobs.log").write_text(
            "\n".join([byte_identical, byte_identical] + open_then_done) + "\n",
            encoding="utf-8",
        )
        snapshot = DISTRIBUTION._stable_registry_snapshot(self.env)
        attempt_ids = {entry["fields"][4] for entry in snapshot}
        # att-dup collapses to one open row; att-term's terminal `done` row
        # wins over its earlier `open` row and is excluded from the open set.
        self.assertEqual(attempt_ids, {"att-dup"})

    def test_stable_open_row_with_launch_home_blocks_candidate_deletion(self):
        self.stable_root.mkdir(parents=True)
        candidate = self.base / "candidate-release"
        candidate.mkdir()
        (self.stable_root / "jobs.log").write_text(
            self._row("open", "att-live", str(candidate)) + "\n", encoding="utf-8"
        )
        snapshot = DISTRIBUTION._stable_registry_snapshot(self.env)
        in_use, why = DISTRIBUTION._release_in_use(candidate, snapshot)
        self.assertTrue(in_use)
        self.assertIn("open-attempt:att-live", why)

    def test_stable_open_row_without_launch_home_does_not_retain(self):
        self.stable_root.mkdir(parents=True)
        candidate = self.base / "candidate-release"
        candidate.mkdir()
        (self.stable_root / "jobs.log").write_text(
            self._row("open", "att-unscoped") + "\n", encoding="utf-8"
        )
        snapshot = DISTRIBUTION._stable_registry_snapshot(self.env)
        in_use, _why = DISTRIBUTION._release_in_use(candidate, snapshot)
        self.assertFalse(in_use)

    def test_deletion_precondition_blocks_on_unreconciled_delta(self):
        candidate = self.base / "candidate-release"
        (candidate / ".dispatch" / "logs").mkdir(parents=True)
        (candidate / ".dispatch" / "logs" / "late-write.txt").write_text(
            "late\n", encoding="utf-8"
        )
        self.stable_root.mkdir(parents=True)
        (self.stable_root / "migration-journal.jsonl").write_text(
            json.dumps({
                "record_version": 1,
                "migration_id": "fixture",
                "status": "completed",
                "legacy_jobs_identity": {"path": "/nonexistent/jobs.log", "content_digest": "d"},
                "stable_jobs_identity": {"path": str(self.stable_root / "jobs.log"), "content_digest": "d"},
                "source_digest": "s",
                "target_digest": "t",
            }) + "\n",
            encoding="utf-8",
        )
        ok, reason = DISTRIBUTION._migration_deletion_precondition(candidate, self.env)
        self.assertFalse(ok)
        self.assertIn("dispatch-state-migration-blocked-live-attempt", reason)

    def test_deletion_precondition_passes_once_delta_reconciled(self):
        candidate = self.base / "candidate-release"
        (candidate / ".dispatch" / "logs").mkdir(parents=True)
        source_file = candidate / ".dispatch" / "logs" / "late-write.txt"
        source_file.write_text("late\n", encoding="utf-8")
        self.stable_root.mkdir(parents=True)
        target_file = self.stable_root / "logs" / "late-write.txt"
        target_file.parent.mkdir(parents=True)
        target_file.write_text("late\n", encoding="utf-8")
        (self.stable_root / "migration-journal.jsonl").write_text(
            json.dumps({
                "record_version": 1,
                "migration_id": "fixture",
                "status": "completed",
                "legacy_jobs_identity": {"path": "/nonexistent/jobs.log", "content_digest": "d"},
                "stable_jobs_identity": {"path": str(self.stable_root / "jobs.log"), "content_digest": "d"},
                "source_digest": "s",
                "target_digest": "t",
            }) + "\n",
            encoding="utf-8",
        )
        ok, reason = DISTRIBUTION._migration_deletion_precondition(candidate, self.env)
        self.assertTrue(ok, reason)


class OpenAttemptSealedReleasePruneTest(unittest.TestCase):
    """SD-115 axis 4 (b), C47-11/C47-12: a route record's compile-time-
    resolved `launch_home` (`_open_route_launch_homes`/`_route_record_launch_home`)
    is the fourth reference source `_release_in_use` consults, so a release an
    open attempt sealed against survives prune even when the registry row that
    names it carries a mutable pointer (`current`) that has since moved on.

    All fixtures live under a per-test `HARNESS_DATA_ROOT`/`HOME`; the real
    `~/.local/share/hearting/releases` is never touched (plan.md R9).
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in (
                "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT", "HARNESS_DATA_ROOT",
                "AGENT_HOME", "AGENT_DISPATCH_JOBS",
            )
        }
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ.pop("AGENT_HOME", None)
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ["HOME"] = str(self.base / "home")
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        self.addCleanup(self._restore_env)

        self.releases_root = self.base / "data" / "releases"
        self.stable_root = DISTRIBUTION.stable_state_root(os.environ)
        self.artifact_root = self.base / "artifact"

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _make_release(self, name, mtime):
        path = self.releases_root / name
        (path / "core").mkdir(parents=True)
        (path / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def _seal_current(self, target):
        # `_retention_containment_precondition`'s non-promoted branch resolves
        # its surviving root through `current_path()` -- give it somewhere
        # real to land so an unrelated precondition never masks what this
        # test actually exercises (route-record protection).
        current = self.base / "data" / "current"
        current.symlink_to(target)
        return current

    def _write_registry_row(self, status, attempt_id, extra_pipe=""):
        pipe = f"attempt_id={attempt_id},harness=claude"
        if extra_pipe:
            pipe += "," + extra_pipe
        line = f"2026-09-03T00:00:00Z\t{status}\t/r\t/w\t{attempt_id}\t{pipe}\n"
        jobs = self.stable_root / "jobs.log"
        jobs.parent.mkdir(parents=True, exist_ok=True)
        with open(jobs, "a", encoding="utf-8") as fh:
            fh.write(line)

    # Route record filenames must be the canonical `rt-<16 hex>.json`: the
    # release-prune reader selects records by that shape, so a fixture id like
    # `rt-sealed1` is silently not a route record and the release these tests
    # assert must survive gets deleted. Ids below are sha256(name)[:16].
    def _write_route_record(self, route_id, launch_home_path, *, closed=False, corrupt=False, routes_dir=None):
        routes_dir = routes_dir or (self.artifact_root / ".runtime" / "routes")
        routes_dir.mkdir(parents=True, exist_ok=True)
        route_file = routes_dir / f"{route_id}.json"
        if corrupt:
            route_file.write_text("{not json", encoding="utf-8")
        else:
            route_file.write_text(
                json.dumps({
                    "route_id": route_id,
                    "launch_compatibility_tuple": {"launch_home": {"path": str(launch_home_path)}},
                }),
                encoding="utf-8",
            )
        if closed:
            (routes_dir / f"{route_id}.outcome.json").write_text("{}", encoding="utf-8")
        return route_file

    def test_open_owner_sealed_in_release_n_survives_rotation_to_n_plus_two(self):
        n = self._make_release("vN", 1000.0)
        n1 = self._make_release("vN+1", 2000.0)
        n2 = self._make_release("vN+2", 3000.0)
        self._seal_current(n2)
        self._write_registry_row("open", "att-sealed", f"artifact_root={self.artifact_root}")
        self._write_route_record("rt-95e2db8fa2b8e5f5", n)

        before = sorted(str(p) for p in n.rglob("*"))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            DISTRIBUTION._cleanup_releases(keep=set())
        after = sorted(str(p) for p in n.rglob("*"))

        self.assertTrue(n.is_dir())
        self.assertEqual(before, after)
        self.assertIn("open-route:rt-95e2db8fa2b8e5f5", stderr.getvalue())
        self.assertTrue(n1.is_dir())
        self.assertTrue(n2.is_dir())

    def test_changed_stable_reference_after_global_discovery_keeps_release(self):
        n = self._make_release("v-late-reference", 1000.0)
        self._make_release("v-late-reference-next", 2000.0)
        n2 = self._make_release("v-late-reference-current", 3000.0)
        self._seal_current(n2)
        real_boundary_paths = DISTRIBUTION._dispatch_cleanup_boundary_paths
        published = False

        def publish_reference(environ, extra_jobs_paths=(), legacy_registry_paths=None):
            nonlocal published
            if not published:
                self._write_registry_row("open", "att-late-reference", f"launch_home={n}")
                published = True
            return real_boundary_paths(environ, extra_jobs_paths, legacy_registry_paths)

        stderr = io.StringIO()
        with mock.patch.object(
            DISTRIBUTION, "_dispatch_cleanup_boundary_paths",
            side_effect=publish_reference,
        ), contextlib.redirect_stderr(stderr):
            DISTRIBUTION._cleanup_releases(keep=set())

        self.assertTrue(n.is_dir())
        self.assertIn("open-attempt:att-late-reference", stderr.getvalue())

    def test_new_route_after_global_discovery_is_refreshed_before_prune(self):
        n = self._make_release("v-late-route", 1000.0)
        self._make_release("v-late-route-next", 2000.0)
        n2 = self._make_release("v-late-route-current", 3000.0)
        self._seal_current(n2)
        real_boundary_paths = DISTRIBUTION._dispatch_cleanup_boundary_paths
        real_discovery = DISTRIBUTION._open_route_launch_homes
        discoveries = 0
        published = False

        def publish_route(environ, extra_jobs_paths=(), legacy_registry_paths=None):
            nonlocal published
            if not published:
                self._write_registry_row(
                    "open", "att-late-route", f"artifact_root={self.artifact_root}"
                )
                self._write_route_record("rt-95e2db8fa2b8e5f5", n)
                published = True
            return real_boundary_paths(environ, extra_jobs_paths, legacy_registry_paths)

        def count_discovery(environ, **kwargs):
            nonlocal discoveries
            discoveries += 1
            return real_discovery(environ, **kwargs)

        stderr = io.StringIO()
        with mock.patch.object(
            DISTRIBUTION, "_dispatch_cleanup_boundary_paths",
            side_effect=publish_route,
        ), mock.patch.object(
            DISTRIBUTION, "_open_route_launch_homes", side_effect=count_discovery,
        ), contextlib.redirect_stderr(stderr):
            DISTRIBUTION._cleanup_releases(keep=set())

        # One global discovery: the new artifact root and its route are read
        # while the candidate's writer boundary is held (`_settle_route_evidence`).
        self.assertEqual(discoveries, 1, "a new route is settled under the boundary, not rediscovered")
        self.assertTrue(n.is_dir())
        self.assertIn("open-route:rt-95e2db8fa2b8e5f5", stderr.getvalue())

    def test_unstable_route_scan_never_prunes_from_partial_inventory(self):
        # An unstable scan used to keep every release (three refreshes, then
        # `route-discovery-unstable`); on a busy host that was every update.
        # Now what it missed is read under each candidate's writer boundary:
        # routes published after the listing still protect their targets, and
        # only a release nothing names goes.
        releases = [self._make_release(f"v-unstable-{index}", 1000 + index)
                    for index in range(5)]
        self._seal_current(releases[-1])
        self._write_registry_row(
            "done", "att-unstable-index", f"artifact_root={self.artifact_root}"
        )
        (self.artifact_root / ".runtime" / "routes").mkdir(parents=True)
        real_discovery = DISTRIBUTION._open_route_launch_homes
        published_targets = [releases[4], releases[3], releases[2], releases[0]]
        discoveries = 0

        def publish_after_partial_scan(environ, *, inventory=None, **kwargs):
            nonlocal discoveries
            observed = real_discovery(environ, inventory=inventory, **kwargs)
            for index, target in enumerate(published_targets):
                route_id = "rt-" + hashlib.sha256(
                    f"unstable-{discoveries}-{index}".encode()
                ).hexdigest()[:16]
                self._write_route_record(route_id, target)
            discoveries += 1
            # Model the reader contract directly: it returns what it observed,
            # while declaring that the inventory changed during discovery.
            inventory["unstable"] = True
            inventory["fingerprints"]["unstable"] = True
            return observed

        stderr = io.StringIO()
        with mock.patch.object(
            DISTRIBUTION, "_open_route_launch_homes",
            side_effect=publish_after_partial_scan,
        ), contextlib.redirect_stderr(stderr):
            DISTRIBUTION._cleanup_releases(keep=set())

        self.assertEqual(discoveries, 1)
        self.assertNotIn("route-discovery-unstable", stderr.getvalue())
        self.assertTrue(releases[0].is_dir(), "a route the scan missed was ignored")
        self.assertTrue(releases[2].is_dir(), "a route the scan missed was ignored")
        self.assertFalse(releases[1].exists(), "a release nothing names was kept")

    def test_route_published_after_later_prune_protects_oldest_candidate(self):
        releases = [self._make_release(f"v-later-route-{index}", 1000 + index)
                    for index in range(5)]
        self._seal_current(releases[-1])
        self._write_registry_row(
            "done", "att-later-route-root", f"artifact_root={self.artifact_root}"
        )
        real_discovery = DISTRIBUTION._open_route_launch_homes
        real_cache_removal = DISTRIBUTION._remove_release_pycache
        discoveries = 0
        published = False
        route_id = "rt-" + hashlib.sha256(b"later-published-route").hexdigest()[:16]

        def count_discovery(environ, **kwargs):
            nonlocal discoveries
            discoveries += 1
            return real_discovery(environ, **kwargs)

        def publish_after_prune(release):
            nonlocal published
            result = real_cache_removal(release)
            if release == releases[2] and not published:
                self._write_route_record(route_id, releases[0])
                published = True
            return result

        with mock.patch.object(
            DISTRIBUTION, "_open_route_launch_homes", side_effect=count_discovery,
        ), mock.patch.object(
            DISTRIBUTION, "_remove_release_pycache", side_effect=publish_after_prune,
        ):
            DISTRIBUTION._cleanup_releases(keep=set())

        self.assertTrue(published)
        self.assertEqual(discoveries, 1, "a later publication is settled under the next boundary")
        self.assertFalse(releases[2].exists(), "the first eligible release should be reclaimed")
        self.assertTrue(releases[0].is_dir(), "the later route reference was ignored")

    def test_changed_existing_stable_reference_after_later_prune_is_refreshed(self):
        releases = [self._make_release(f"v-later-change-{index}", 1000 + index)
                    for index in range(5)]
        self._seal_current(releases[-1])
        self._write_registry_row(
            "open", "att-changed-reference",
            f"artifact_root={self.artifact_root},launch_home={releases[-1]}",
        )
        stable_jobs = self.stable_root / "jobs.log"
        real_discovery = DISTRIBUTION._open_route_launch_homes
        real_cache_removal = DISTRIBUTION._remove_release_pycache
        discoveries = 0
        changed = False

        def count_discovery(environ, **kwargs):
            nonlocal discoveries
            discoveries += 1
            return real_discovery(environ, **kwargs)

        def change_reference_after_prune(release):
            nonlocal changed
            result = real_cache_removal(release)
            if release == releases[2] and not changed:
                lines = stable_jobs.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 1)
                fields = lines[0].split("\t")
                pipe = [
                    f"launch_home={releases[0]}" if item.startswith("launch_home=") else item
                    for item in fields[5].split(",")
                ]
                fields[5] = ",".join(pipe)
                with DISTRIBUTION._registry_lock(stable_jobs):
                    DISTRIBUTION._atomic_registry_write(stable_jobs, ["\t".join(fields)])
                changed = True
            return result

        with mock.patch.object(
            DISTRIBUTION, "_open_route_launch_homes", side_effect=count_discovery,
        ), mock.patch.object(
            DISTRIBUTION, "_remove_release_pycache", side_effect=change_reference_after_prune,
        ):
            DISTRIBUTION._cleanup_releases(keep=set())

        self.assertTrue(changed)
        self.assertEqual(discoveries, 1, "an existing reference replaced later is read again under the boundary")
        self.assertFalse(releases[2].exists(), "the first eligible release should be reclaimed")
        self.assertTrue(releases[0].is_dir(), "the changed existing reference was ignored")

    def test_forced_prune_never_overrides_an_open_sealed_release(self):
        n = self._make_release("vN", 1000.0)
        self._make_release("vN+1", 2000.0)
        n2 = self._make_release("vN+2", 3000.0)
        self._seal_current(n2)
        self._write_registry_row("open", "att-sealed", f"artifact_root={self.artifact_root}")
        self._write_route_record("rt-6a04c8e64fb10fc0", n)

        DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)
        self.assertTrue(n.is_dir())

    def test_current_symlink_launch_home_row_is_protected_by_the_route_record(self):
        n = self._make_release("vN", 1000.0)
        self._make_release("vN+1", 2000.0)
        n2 = self._make_release("vN+2", 3000.0)
        current = self._seal_current(n2)
        # The registry row's launch_home is the mutable `current` pointer --
        # judged at prune time it resolves to n2, never n. Only the route
        # record (recorded with n already resolved) can protect n here.
        self._write_registry_row(
            "open", "att-current", f"artifact_root={self.artifact_root},launch_home={current}"
        )
        self._write_route_record("rt-6192da33bb716262", n)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            DISTRIBUTION._cleanup_releases(keep=set())

        self.assertTrue(n.is_dir())
        self.assertIn("open-route:rt-6192da33bb716262", stderr.getvalue())

    def test_route_record_alone_protects_the_release_with_no_registry_row(self):
        n = self._make_release("vN", 1000.0)
        self._make_release("vN+1", 2000.0)
        n2 = self._make_release("vN+2", 3000.0)
        self._seal_current(n2)
        # No jobs.log row for this attempt at all -- the owner-route-bindings
        # entry is the only surviving discovery path (plan.md §3: bindings
        # are published only for a registered depth-1 owner's first compile,
        # independent of any registry row).
        route_file = self._write_route_record("rt-binding-only", n)
        bindings_dir = self.stable_root / "owner-route-bindings"
        bindings_dir.mkdir(parents=True, exist_ok=True)
        (bindings_dir / "att-binding.json").write_text(
            json.dumps({"route_file": str(route_file)}), encoding="utf-8"
        )

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            DISTRIBUTION._cleanup_releases(keep=set())

        self.assertTrue(n.is_dir())
        self.assertIn("open-route:rt-binding-only", stderr.getvalue())

    def test_unreadable_binding_directory_with_no_registry_row_is_treated_as_in_use(self):
        # Review round 1 🔴1: registry-row-less discovery has exactly one
        # surviving path -- owner-route-bindings. A binding-directory
        # enumeration failure used to be swallowed to `binding_files=[]`
        # (a "normal empty scan"), so `_open_route_launch_homes` returned
        # `(empty, "")` and `_release_in_use` happily pruned n. This must
        # instead come back undecidable, per C47-12 (판정 불가 = in_use).
        n = self._make_release("vN", 1000.0)
        self._make_release("vN+1", 2000.0)
        n2 = self._make_release("vN+2", 3000.0)
        self._seal_current(n2)
        # No jobs.log row at all -- deliberately mirrors
        # test_route_record_alone_protects_the_release_with_no_registry_row.
        route_file = self._write_route_record("rt-binding-dir-unreadable", n)
        bindings_dir = self.stable_root / "owner-route-bindings"
        bindings_dir.mkdir(parents=True, exist_ok=True)
        (bindings_dir / "att-binding.json").write_text(
            json.dumps({"route_file": str(route_file)}), encoding="utf-8"
        )

        real_glob = Path.glob

        def _boom(self_path, pattern):
            if self_path == bindings_dir and pattern == "*.json":
                raise OSError("simulated unreadable bindings directory")
            return real_glob(self_path, pattern)

        with mock.patch.object(Path, "glob", _boom):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                DISTRIBUTION._cleanup_releases(keep=set())
        self.assertTrue(n.is_dir())
        self.assertIn(f"route-discovery-unreliable:{bindings_dir}", stderr.getvalue())

    def test_unreadable_route_discovery_is_treated_as_in_use(self):
        n = self._make_release("vN", 1000.0)
        self._make_release("vN+1", 2000.0)
        n2 = self._make_release("vN+2", 3000.0)
        self._seal_current(n2)
        self._write_registry_row("open", "att-x", f"artifact_root={self.artifact_root}")
        routes_dir = self.artifact_root / ".runtime" / "routes"
        routes_dir.mkdir(parents=True, exist_ok=True)

        # Deterministic injection (plan-review requirement): a chmod-based
        # unreadable directory is not guaranteed to reproduce under every
        # execution UID (e.g. root), so patch `os.scandir` itself to raise for
        # exactly this directory instead.
        real_scandir = os.scandir

        def _boom(path):
            if Path(path) == routes_dir:
                raise PermissionError("simulated unreadable directory")
            return real_scandir(path)

        with mock.patch.object(os, "scandir", _boom):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                DISTRIBUTION._cleanup_releases(keep=set())
        self.assertTrue(n.is_dir())
        self.assertIn("route-discovery-unreliable", stderr.getvalue())

        # Second undecidable shape: the scan cap itself, patched down to a
        # deterministically small value rather than materializing 20000 files.
        self._write_route_record("rt-7f60d4c7066dad2d", n)
        self._write_route_record("rt-af18a307bea64633", n)
        with mock.patch.object(DISTRIBUTION, "_ROUTE_SCAN_MAX_FILES", 1):
            stderr2 = io.StringIO()
            with contextlib.redirect_stderr(stderr2):
                DISTRIBUTION._cleanup_releases(keep=set())
        self.assertTrue(n.is_dir())
        self.assertIn("route-discovery-unreliable:scan-cap", stderr2.getvalue())

    def test_scan_cap_also_bounds_explicit_route_files_not_only_directory_glob(self):
        # Review round 1 🟡4: `_ROUTE_SCAN_MAX_FILES` used to apply only to
        # files discovered by globbing `.runtime/routes` -- an
        # `owner_route_file=`/binding-derived explicit path list was appended
        # to `candidates` afterward with no cap of its own, so a large
        # explicit list could walk around the bound entirely. Cap explicit
        # route files alone (no directory-glob candidates in this fixture) to
        # prove the bound now covers that source too.
        n = self._make_release("vN", 1000.0)
        self._make_release("vN+1", 2000.0)
        n2 = self._make_release("vN+2", 3000.0)
        self._seal_current(n2)
        self._write_registry_row("open", "att-x", f"artifact_root={self.artifact_root}")
        route_a = self._write_route_record(
            "rt-explicit-cap-a", n, routes_dir=self.stable_root / "explicit-routes-a",
        )
        route_b = self._write_route_record(
            "rt-explicit-cap-b", n, routes_dir=self.stable_root / "explicit-routes-b",
        )
        jobs = self.stable_root / "jobs.log"
        with open(jobs, "a", encoding="utf-8") as fh:
            fh.write(
                "2026-09-03T00:00:00Z\topen\t/r\t/w\tatt-explicit-a\t"
                f"attempt_id=att-explicit-a,harness=claude,artifact_root={self.artifact_root},"
                f"owner_route_file={route_a}\n"
            )
            fh.write(
                "2026-09-03T00:00:00Z\topen\t/r\t/w\tatt-explicit-b\t"
                f"attempt_id=att-explicit-b,harness=claude,artifact_root={self.artifact_root},"
                f"owner_route_file={route_b}\n"
            )

        with mock.patch.object(DISTRIBUTION, "_ROUTE_SCAN_MAX_FILES", 1):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                DISTRIBUTION._cleanup_releases(keep=set())
        self.assertTrue(n.is_dir())
        self.assertIn("route-discovery-unreliable:scan-cap", stderr.getvalue())

    def test_closed_route_record_never_blocks_prune(self):
        n = self._make_release("vN", 1000.0)
        self._make_release("vN+1", 2000.0)
        n2 = self._make_release("vN+2", 3000.0)
        self._seal_current(n2)
        self._write_registry_row("open", "att-x", f"artifact_root={self.artifact_root}")
        # A corrupt route record that is already CLOSED (.outcome.json
        # sibling present) must never block prune -- over-eager fail-closed
        # on hundreds of harmless closed records would be its own bug.
        self._write_route_record("rt-b68b0453889693d1", n, corrupt=True, closed=True)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            DISTRIBUTION._cleanup_releases(keep=set())

        self.assertFalse(n.is_dir())
        self.assertNotIn("route-discovery-unreliable", stderr.getvalue())
        self.assertNotIn("route-record-unparsable", stderr.getvalue())


class RouteRecordReaderParityTest(unittest.TestCase):
    """C47-13 parity: the installer-local reader (`_route_record_launch_home`)
    must read the exact same `launch_home` field the runtime writer
    (`capability-route.py`'s `launch_compatibility_tuple()`) actually
    produces -- the two modules cannot import each other (installer/`
    utilities/` boundary), so only a fixture that exercises both catches a
    field-name or nesting drift between them."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.release = self.base / "release"
        (self.release / "core").mkdir(parents=True)
        (self.release / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")

        self.repo = self.base / "repo"
        self.repo.mkdir()
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "fixture@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Fixture"], check=True)
        (self.repo / "x").write_text("x", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "x"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "init"], check=True)

        self.artifact = self.base / ".agent_reports"
        self.artifact.mkdir()

        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "CLAUDE_HOME")
        }
        os.environ["AGENT_HOME"] = str(self.release)
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.base / "rt" / ".harness" / "dispatch" / "jobs.log")
        os.environ.pop("CLAUDE_HOME", None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_installer_route_reader_matches_runtime_launch_tuple_field(self):
        rows = [{
            "parent_harness": "codex", "parent_transport": "headless",
            "parent_sandbox": "workspace-write", "child_harness": "codex",
            "launch_authority": "conductor", "status": "supported",
            "probe_source": "parity-fixture", "probe_time": "2026-09-03T00:00:00Z",
            "failure_class": "", "checked_worktree": str(self.repo.resolve()),
            "failure_scope": "none", "codex_command": "ok",
            "retry_on_isolated_worktree": 0,
        }]
        gate = {
            "spec_read": {"satisfied": True, "source": "fixture"},
            "drift_verdict": "within-spec", "workflow_mode": "tracked",
            "artifact_guard": {"satisfied": True, "source": "fixture"},
        }
        route = ROUTE.compile_route(
            "autopilot-code", "dev", "strong", self.repo, self.artifact,
            signals=["shared-contract"], transport="headless", tracking="tracked",
            tracked_gate_evidence=gate,
            dispatch_evidence={"tuples": rows, "native_subagent": []},
        )
        route_file = self.artifact / ".runtime" / "routes" / f"{route['route_id']}.json"
        route_file.parent.mkdir(parents=True, exist_ok=True)
        route_file.write_text(json.dumps(route), encoding="utf-8")

        expected = route["launch_compatibility_tuple"]["launch_home"]["path"]
        self.assertEqual(DISTRIBUTION._route_record_launch_home(route_file), expected)


class PostPromotionPruneAliasIntegrationTest(unittest.TestCase):
    """SD-112 B-3/B-14 rotation legs (installer side): after a real M0-M4
    promotion AND a real `_cleanup_releases` prune of the source release,
    the completed alias record must let both `capability-route.py`'s
    continuation resolver (`resolve_dangling_registry`, B-3) and Fleet's row
    reader (`_row_roots_for_registry`, B-14) reach the exact same stable
    canonical row -- one root, no duplicates, no stale reference to the
    now-deleted release."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT", "HARNESS_DATA_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ["HOME"] = str(self.base / "stable-home")
        os.environ["XDG_STATE_HOME"] = str(self.base / "stable-home" / ".local" / "state")
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_alias_reaches_one_stable_row_after_migration_and_prune(self):
        import time

        future = time.time() + 80_000_000
        v1 = DISTRIBUTION.data_root() / "releases" / "v-b3b14-1"
        (v1 / "core").mkdir(parents=True)
        (v1 / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        os.utime(v1, (future, future))

        legacy_jobs = v1 / ".dispatch" / "jobs.log"
        legacy_jobs.parent.mkdir(parents=True)
        legacy_jobs.write_text(
            "2026-08-01T00:00:00Z\tdone\t/r\t/w\tatt-b3b14\t"
            "attempt_schema_version=2,registered_worker=1,attempt_id=att-b3b14,"
            "route_id=rt-b3b14,harness=claude\n",
            encoding="utf-8",
        )
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        stable_root.parent.mkdir(parents=True, exist_ok=True)
        DISTRIBUTION._ensure_new_directory_mode(stable_root, 0o700)
        observation_values = (
            ("logs/dispatch-session-sweep.log", b"legacy sweep bytes\n", b"current sweep bytes\n"),
            ("logs/legacy-worker.heartbeat", b"legacy heartbeat bytes\n", b"current heartbeat bytes\n"),
            ("plugin-load.legacy-worker.mark", b"legacy plugin marker\n", b"current plugin marker\n"),
        )
        source_dispatch = v1 / ".dispatch"
        source_root_digest = hashlib.sha256(
            os.fsencode(str(source_dispatch.resolve()))
        ).hexdigest()
        observation_paths = []
        for relative_text, legacy_bytes, current_bytes in observation_values:
            relative = Path(relative_text)
            legacy_observation = source_dispatch / relative
            current_observation = stable_root / relative
            legacy_observation.parent.mkdir(parents=True, exist_ok=True)
            current_observation.parent.mkdir(parents=True, exist_ok=True)
            legacy_observation.write_bytes(legacy_bytes)
            current_observation.write_bytes(current_bytes)
            observation_archive = (
                stable_root.parent / "dispatch-observation-archive"
                / source_root_digest / relative
                / hashlib.sha256(legacy_bytes).hexdigest()
            )
            observation_paths.append(
                (legacy_observation, current_observation, observation_archive,
                 legacy_bytes, current_bytes)
            )
        completion_dir = v1 / ".dispatch" / "completion" / "rt-b3b14"
        completion_dir.mkdir(parents=True)
        (completion_dir / "plan.json").write_text(
            json.dumps({"schema_version": 2, "route_id": "rt-b3b14", "node_id": "plan"}),
            encoding="utf-8",
        )

        DISTRIBUTION.current_path().parent.mkdir(parents=True, exist_ok=True)
        DISTRIBUTION.current_path().symlink_to(v1)

        result = DISTRIBUTION.run_dispatch_state_migration(v1 / ".dispatch", environ=os.environ)
        self.assertEqual(result["status"], "completed")
        self.assertTrue((stable_root / "completion" / "rt-b3b14" / "plan.json").is_file())
        for _legacy, current_observation, observation_archive, legacy_bytes, current_bytes in observation_paths:
            self.assertEqual(current_observation.read_bytes(), current_bytes)
            self.assertEqual(observation_archive.read_bytes(), legacy_bytes)

        v2 = DISTRIBUTION.data_root() / "releases" / "v-b3b14-2"
        (v2 / "core").mkdir(parents=True)
        (v2 / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        os.utime(v2, (future + 1, future + 1))
        v3 = DISTRIBUTION.data_root() / "releases" / "v-b3b14-3"
        (v3 / "core").mkdir(parents=True)
        (v3 / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        os.utime(v3, (future + 2, future + 2))
        releases_root = Path(os.path.abspath(DISTRIBUTION.data_root() / "releases"))
        v1_cache = (stable_root.parent / "pycache").joinpath(
            *releases_root.parts[1:], v1.name
        )
        v1_cache.mkdir(parents=True)
        (v1_cache / "legacy.pyc").write_bytes(b"derived cache")
        DISTRIBUTION.current_path().unlink()
        DISTRIBUTION.current_path().symlink_to(v3)
        DISTRIBUTION._cleanup_releases(keep=set())
        self.assertFalse(v1.exists(), "v1 must actually be pruned for this to be a real B-3/B-14 test")
        self.assertFalse(v1_cache.exists(), "the pruned release's derived cache must also be removed")
        for _legacy, current_observation, observation_archive, legacy_bytes, current_bytes in observation_paths:
            self.assertEqual(current_observation.read_bytes(), current_bytes)
            self.assertEqual(observation_archive.read_bytes(), legacy_bytes)

        # B-3: capability-route's continuation resolver reaches the stable
        # row through the alias, not the now-deleted release path.
        resolution = DC.resolve_dangling_registry(legacy_jobs, environ=os.environ)
        self.assertEqual(resolution.status, "aliased")
        self.assertEqual(resolution.jobs_path, stable_root / "jobs.log")

        # B-14: Fleet's row reader collapses to exactly the alias target,
        # one root, not the stale candidate list.
        roots = FLEET_ROUTE._row_roots_for_registry(
            [str(legacy_jobs.parent)], str(legacy_jobs)
        )
        self.assertEqual(roots, [str(stable_root)])


class RetentionContainmentGateTest(unittest.TestCase):
    """SD-115 axis 1 (§13.34.3-(2)): a fourth, additive precondition on
    `_cleanup_releases`'s deletion of a candidate release --
    `attempt_ids(stable_after) superset-of attempt_ids(release_local_before)`
    must hold, proven via `_surviving_dispatch_root` (plan.md §4.4/R1),
    before `shutil.rmtree` runs."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.prior_env = {
            key: os.environ.get(key)
            for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT", "HARNESS_DATA_ROOT")
        }
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ["HOME"] = str(self.base / "home")
        os.environ["HARNESS_DATA_ROOT"] = str(self.base / "data")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _make_release(self, name, ts):
        rel = DISTRIBUTION.data_root() / "releases" / name
        (rel / "core").mkdir(parents=True)
        (rel / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        os.utime(rel, (ts, ts))
        return rel

    def _three_release_chain(self):
        import time

        future = time.time() + 60_000_000
        v1 = self._make_release("v-c1-1", future)
        v2 = self._make_release("v-c1-2", future + 1)
        v3 = self._make_release("v-c1-3", future + 2)
        (v1 / ".dispatch").mkdir(parents=True)
        (v1 / ".dispatch" / "jobs.log").write_text(
            _row("2026-08-01T00:00:00Z", "done", "att-c1"), encoding="utf-8"
        )
        DISTRIBUTION.current_path().parent.mkdir(parents=True, exist_ok=True)
        DISTRIBUTION.current_path().symlink_to(v3)
        return v1, v2, v3

    def _missing_attempt_proof(self, candidate):
        real_attempt_ids = DISTRIBUTION._release_attempt_ids

        def missing(dispatch_root):
            ids = real_attempt_ids(dispatch_root)
            if dispatch_root == candidate / ".dispatch":
                return ids | {"att-missing-from-surviving-root"}
            return ids

        return mock.patch.object(
            DISTRIBUTION, "_release_attempt_ids", side_effect=missing
        )

    def _descriptor_path(self, fd):
        try:
            return Path(os.path.realpath(os.readlink(f"/proc/self/fd/{fd}")))
        except OSError:
            return None

    def _cleanup_with_gap_before_delete(
        self, candidate, stable_root, minimum_rows, expected_rows=None, expected_cache=None
    ):
        import dispatch_registry_inventory as INV

        gap_path = stable_root / "inventory" / "gaps.jsonl"
        real_rmtree = DISTRIBUTION.shutil.rmtree
        deletion_evidence = []

        def inspect_before_removal(path, *args, **kwargs):
            if Path(path) == candidate:
                data = gap_path.read_bytes()
                self.assertTrue(data.endswith(b"\n"), "gap journal must end on a complete row")
                line_count = len(data.splitlines())
                self.assertGreaterEqual(line_count, minimum_rows)
                rows = INV.read_gaps(stable_root)
                if expected_rows is None:
                    self.assertEqual(len(rows), line_count)
                else:
                    self.assertEqual(len(rows), expected_rows)
                self.assertTrue(all(row["discovered_by"] == "forced-prune" for row in rows))
                self.assertTrue(all(row["recoverable"] is False for row in rows))
                if expected_cache is not None:
                    self.assertTrue(expected_cache.exists(), "derived cache must remain until source removal")
                deletion_evidence.append(data)
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(
            DISTRIBUTION.shutil, "rmtree", side_effect=inspect_before_removal
        ):
            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)
        self.assertEqual(len(deletion_evidence), 1, "source removal must follow a readable gap")
        if expected_cache is not None:
            self.assertFalse(expected_cache.exists(), "derived cache must follow source removal")
        return deletion_evidence[0]

    def test_containment_holds_after_carry_forward_and_prune_proceeds(self):
        v1, v2, v3 = self._three_release_chain()
        DISTRIBUTION._cleanup_releases(keep=set())
        self.assertFalse(v1.exists())
        carried = (v3 / ".dispatch" / "jobs.log").read_text(encoding="utf-8")
        self.assertIn("att-c1", carried)

    def test_broken_containment_refuses_with_zero_deleted_files(self):
        v1, v2, v3 = self._three_release_chain()
        real = DISTRIBUTION._release_attempt_ids

        def broken(dispatch_root):
            ids = real(dispatch_root)
            if dispatch_root == v1 / ".dispatch":
                return ids | {"att-missing-from-surviving-root"}
            return ids

        with mock.patch.object(DISTRIBUTION, "_release_attempt_ids", side_effect=broken):
            DISTRIBUTION._cleanup_releases(keep=set())
        self.assertTrue(v1.exists(), "broken containment must refuse the delete")

    def test_forced_prune_commits_gap_record_before_delete_and_refuses_when_commit_fails(self):
        v1, v2, v3 = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        real = DISTRIBUTION._release_attempt_ids

        def broken(dispatch_root):
            ids = real(dispatch_root)
            if dispatch_root == v1 / ".dispatch":
                return ids | {"att-missing-from-surviving-root"}
            return ids

        with mock.patch.object(DISTRIBUTION, "_release_attempt_ids", side_effect=broken):
            with mock.patch.object(DISTRIBUTION, "_commit_forced_prune_gap_record", return_value=False) as commit:
                DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)
            self.assertTrue(commit.called)
            self.assertTrue(v1.exists(), "a failed gap-record commit must refuse the delete")
            self.assertTrue(cache.exists(), "a failed gap-record commit must keep derived cache")

            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)
        self.assertFalse(v1.exists(), "a successful gap-record commit must allow the forced delete")
        self.assertFalse(cache.exists(), "derived cache follows successful source removal")
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        gaps = (stable_root / "inventory" / "gaps.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(gaps), 1)
        row = json.loads(gaps[0])
        self.assertEqual(row["discovered_by"], "forced-prune")
        self.assertFalse(row["recoverable"])

    def test_forced_prune_does_not_override_failed_sidecar_reanchor(self):
        v1, _, _ = self._three_release_chain()
        sidecar = (
            v1 / ".dispatch" / "completion" / "rt-force-reanchor"
            / "execute.att-force-reanchor.attempt.json"
        )
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text("{malformed sidecar\n", encoding="utf-8")
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")

        with mock.patch.object(
            DISTRIBUTION, "_commit_forced_prune_gap_record"
        ) as commit:
            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)

        commit.assert_not_called()
        self.assertTrue(v1.exists(), "failed sidecar re-anchor must refuse forced deletion")
        self.assertTrue(cache.exists(), "retained source must keep its derived cache")

    def test_forced_prune_does_not_override_unreadable_containment_registry(self):
        v1, _, _ = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        real_attempt_ids = DISTRIBUTION._release_attempt_ids

        def unreadable(dispatch_root):
            if dispatch_root == v1 / ".dispatch":
                return None
            return real_attempt_ids(dispatch_root)

        with mock.patch.object(
            DISTRIBUTION, "_release_attempt_ids", side_effect=unreadable
        ), mock.patch.object(
            DISTRIBUTION, "_commit_forced_prune_gap_record"
        ) as commit:
            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)

        commit.assert_not_called()
        self.assertTrue(v1.exists(), "unreadable containment proof must refuse forced deletion")
        self.assertTrue(cache.exists(), "retained source must keep its derived cache")

    def test_existing_three_preconditions_are_unchanged_and_ordered_before_containment(self):
        v1, v2, v3 = self._three_release_chain()
        with mock.patch.object(
            DISTRIBUTION, "_release_in_use", return_value=(True, "open-attempt:att-live")
        ) as in_use, mock.patch.object(
            DISTRIBUTION, "_retention_containment_precondition"
        ) as containment:
            DISTRIBUTION._cleanup_releases(keep=set())
        self.assertTrue(in_use.called)
        containment.assert_not_called()
        self.assertTrue(v1.exists())

    def test_surviving_root_matches_succeed_dispatch_state_branch_before_and_after_promotion(self):
        v1, v2, v3 = self._three_release_chain()
        env = dict(os.environ)
        non_promoted = DISTRIBUTION._surviving_dispatch_root(v1, env)
        self.assertEqual(non_promoted, v3 / ".dispatch")

        with mock.patch.object(DISTRIBUTION, "_dispatch_migration_promoted", return_value=True):
            promoted = DISTRIBUTION._surviving_dispatch_root(v1, env)
        self.assertEqual(promoted, DISTRIBUTION.stable_state_root(env))

        # `current` resolves to v3 itself here -- self is never a carry-forward
        # destination.
        self.assertIsNone(DISTRIBUTION._surviving_dispatch_root(v3, env))

        # C47-9 (impl-review round 1 R-2): `_succeed_dispatch_state` must
        # still return the base (3325bd7f) value for this exact branch even
        # though `_surviving_dispatch_root` now reports `None` here --
        # base's non-promoted `live_release == candidate` case returned
        # True, and the containment gate reading the same `None` as
        # `surviving-root-unresolved` must not change that.
        (v3 / ".dispatch").mkdir(parents=True, exist_ok=True)
        self.assertTrue(DISTRIBUTION._succeed_dispatch_state(v3))

    def test_installer_written_gap_row_is_readable_by_the_runtime_inventory_module(self):
        v1, v2, v3 = self._three_release_chain()
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        self.assertTrue(DISTRIBUTION._commit_forced_prune_gap_record(v1, os.environ, "test-reason"))
        sys.path.insert(0, str(ROOT / "utilities"))
        import dispatch_registry_inventory as INV

        gaps = INV.read_gaps(stable_root)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["discovered_by"], "forced-prune")
        self.assertFalse(gaps[0]["recoverable"])

    def test_forced_prune_gap_retries_positive_short_writes_before_removal(self):
        v1, _, _ = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        gap_path = stable_root / "inventory" / "gaps.jsonl"
        real_write = os.write
        target_writes = 0

        def short_write(fd, data):
            nonlocal target_writes
            if self._descriptor_path(fd) == gap_path:
                target_writes += 1
                return real_write(fd, data[: min(13, len(data))])
            return real_write(fd, data)

        with self._missing_attempt_proof(v1), mock.patch.object(
            DISTRIBUTION.os, "write", side_effect=short_write
        ):
            self._cleanup_with_gap_before_delete(v1, stable_root, minimum_rows=1)

        self.assertGreater(target_writes, 1, "positive short writes must be completed in a loop")
        self.assertFalse(v1.exists())
        self.assertFalse(cache.exists(), "derived cache follows source removal")

    def test_forced_prune_gap_partial_append_rolls_back_and_retry_preserves_prior_bytes(self):
        v1, v2, _ = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        gap_path = stable_root / "inventory" / "gaps.jsonl"
        self.assertTrue(
            DISTRIBUTION._commit_forced_prune_gap_record(v2, os.environ, "seed-existing-row")
        )
        original_bytes = gap_path.read_bytes()
        real_write = os.write
        target_writes = 0

        def interrupted_partial_write(fd, data):
            nonlocal target_writes
            if self._descriptor_path(fd) != gap_path:
                return real_write(fd, data)
            target_writes += 1
            if target_writes == 1:
                return real_write(fd, data[:17])
            if target_writes == 2:
                raise InterruptedError()
            return 0

        with self._missing_attempt_proof(v1), mock.patch.object(
            DISTRIBUTION.os, "write", side_effect=interrupted_partial_write
        ):
            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)

        self.assertEqual(target_writes, 3)
        self.assertTrue(v1.exists(), "a partial append must not authorize source deletion")
        self.assertTrue(cache.exists(), "failed gap append must retain derived cache")
        self.assertEqual(gap_path.read_bytes(), original_bytes, "rollback must preserve prior journal bytes")

        with self._missing_attempt_proof(v1):
            retry_bytes = self._cleanup_with_gap_before_delete(
                v1, stable_root, minimum_rows=2
            )
        self.assertTrue(retry_bytes.startswith(original_bytes))
        self.assertFalse(v1.exists())
        self.assertFalse(cache.exists())

    def test_forced_prune_gap_rollback_truncate_failure_is_framed_on_retry(self):
        v1, v2, _ = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        gap_path = stable_root / "inventory" / "gaps.jsonl"
        self.assertTrue(
            DISTRIBUTION._commit_forced_prune_gap_record(v2, os.environ, "seed-existing-row")
        )
        original_bytes = gap_path.read_bytes()
        real_write = os.write
        real_ftruncate = os.ftruncate
        target_writes = 0
        partial_suffix = bytearray()
        rollback_failed = False

        def interrupted_partial_write(fd, data):
            nonlocal target_writes
            if self._descriptor_path(fd) != gap_path:
                return real_write(fd, data)
            target_writes += 1
            if target_writes == 1:
                partial = data[:17]
                partial_suffix.extend(partial)
                return real_write(fd, partial)
            if target_writes == 2:
                raise InterruptedError()
            return 0

        def fail_rollback_truncate_once(fd, length):
            nonlocal rollback_failed
            if self._descriptor_path(fd) == gap_path and not rollback_failed:
                rollback_failed = True
                raise OSError("injected forced-prune rollback truncation failure")
            return real_ftruncate(fd, length)

        with self._missing_attempt_proof(v1), mock.patch.object(
            DISTRIBUTION.os, "write", side_effect=interrupted_partial_write
        ), mock.patch.object(
            DISTRIBUTION.os, "ftruncate", side_effect=fail_rollback_truncate_once
        ):
            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)

        self.assertEqual(target_writes, 3)
        self.assertTrue(rollback_failed, "the failure must leave the interrupted suffix for retry")
        self.assertEqual(gap_path.read_bytes(), original_bytes + bytes(partial_suffix))
        self.assertFalse(gap_path.read_bytes().endswith(b"\n"))
        self.assertTrue(v1.exists(), "failed rollback must retain the source release")
        self.assertTrue(cache.exists(), "failed rollback must retain the derived cache")

        with self._missing_attempt_proof(v1):
            retry_bytes = self._cleanup_with_gap_before_delete(
                v1, stable_root, minimum_rows=2, expected_rows=2, expected_cache=cache
            )
        self.assertTrue(retry_bytes.startswith(original_bytes + bytes(partial_suffix) + b"\n"))
        self.assertFalse(v1.exists())

    def test_forced_prune_gap_seeded_interrupted_tail_recovers_after_delimiter_write_failure(self):
        v1, v2, v3 = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        gap_path = stable_root / "inventory" / "gaps.jsonl"
        self.assertTrue(
            DISTRIBUTION._commit_forced_prune_gap_record(v2, os.environ, "seed-existing-row")
        )
        original_bytes = gap_path.read_bytes()
        self.assertTrue(
            DISTRIBUTION._commit_forced_prune_gap_record(v3, os.environ, "seed-interrupted-row")
        )
        complete_bytes = gap_path.read_bytes()
        interrupted_row = complete_bytes[len(original_bytes):]
        self.assertTrue(interrupted_row.endswith(b"\n"))
        seeded_tail = original_bytes + interrupted_row[:17]
        gap_path.write_bytes(seeded_tail)

        real_write = os.write
        recovery_write_failed = False

        def fail_delimiter_write_once(fd, data):
            nonlocal recovery_write_failed
            if self._descriptor_path(fd) == gap_path and not recovery_write_failed:
                recovery_write_failed = True
                self.assertTrue(data.startswith(b"\n"), "retry must first delimit the interrupted tail")
                raise OSError("injected gap-tail delimiter write failure")
            return real_write(fd, data)

        with self._missing_attempt_proof(v1), mock.patch.object(
            DISTRIBUTION.os, "write", side_effect=fail_delimiter_write_once
        ):
            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)

        self.assertTrue(recovery_write_failed)
        self.assertEqual(gap_path.read_bytes(), seeded_tail)
        self.assertTrue(v1.exists(), "failed tail recovery must retain the source release")
        self.assertTrue(cache.exists(), "failed tail recovery must retain the derived cache")

        with self._missing_attempt_proof(v1):
            retry_bytes = self._cleanup_with_gap_before_delete(
                v1, stable_root, minimum_rows=2, expected_rows=2, expected_cache=cache
            )
        self.assertTrue(retry_bytes.startswith(seeded_tail + b"\n"))
        self.assertFalse(v1.exists())

    def test_forced_prune_gap_valid_row_without_final_newline_stays_readable(self):
        v1, v2, _ = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        gap_path = stable_root / "inventory" / "gaps.jsonl"
        self.assertTrue(
            DISTRIBUTION._commit_forced_prune_gap_record(v2, os.environ, "seed-readable-row")
        )
        original_bytes = gap_path.read_bytes()
        self.assertTrue(original_bytes.endswith(b"\n"))
        unterminated_valid_row = original_bytes[:-1]
        gap_path.write_bytes(unterminated_valid_row)

        with self._missing_attempt_proof(v1):
            retry_bytes = self._cleanup_with_gap_before_delete(
                v1, stable_root, minimum_rows=2, expected_cache=cache
            )

        self.assertTrue(retry_bytes.startswith(unterminated_valid_row + b"\n"))
        self.assertGreaterEqual(len(retry_bytes.splitlines()), 2)
        self.assertFalse(v1.exists())

    def test_forced_prune_gap_file_sync_failure_retains_release_and_retries(self):
        v1, v2, _ = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        gap_path = stable_root / "inventory" / "gaps.jsonl"
        self.assertTrue(
            DISTRIBUTION._commit_forced_prune_gap_record(v2, os.environ, "seed-existing-row")
        )
        original_bytes = gap_path.read_bytes()
        seeded_tail = original_bytes + b'{"schema_version":'
        gap_path.write_bytes(seeded_tail)
        real_fsync = os.fsync
        failed = False

        def fail_gap_file_sync(fd):
            nonlocal failed
            if self._descriptor_path(fd) == gap_path and not failed:
                failed = True
                raise OSError("injected forced-prune gap file sync failure")
            return real_fsync(fd)

        with self._missing_attempt_proof(v1), mock.patch.object(
            DISTRIBUTION.os, "fsync", side_effect=fail_gap_file_sync
        ):
            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)

        self.assertTrue(failed, "the gap file must be synchronized before deletion")
        self.assertTrue(v1.exists())
        self.assertTrue(cache.exists())
        self.assertEqual(gap_path.read_bytes(), seeded_tail)

        with self._missing_attempt_proof(v1):
            retry_bytes = self._cleanup_with_gap_before_delete(
                v1, stable_root, minimum_rows=2, expected_rows=2, expected_cache=cache
            )
        self.assertTrue(retry_bytes.startswith(seeded_tail + b"\n"))
        self.assertFalse(v1.exists())
        self.assertFalse(cache.exists())

    def test_forced_prune_gap_directory_sync_failure_retains_release_and_retries(self):
        v1, _, _ = self._three_release_chain()
        cache = DISTRIBUTION._release_pycache_path(v1)
        self.assertIsNotNone(cache)
        cache.mkdir(parents=True)
        (cache / "derived.pyc").write_bytes(b"derived")
        stable_root = DISTRIBUTION.stable_state_root(os.environ)
        inventory_root = stable_root / "inventory"
        gap_path = inventory_root / "gaps.jsonl"
        self.assertFalse(inventory_root.exists(), "fixture must exercise first namespace creation")
        real_fsync = os.fsync
        failed = False

        def fail_inventory_directory_sync(fd):
            nonlocal failed
            if self._descriptor_path(fd) == inventory_root and not failed:
                failed = True
                raise OSError("injected forced-prune gap directory sync failure")
            return real_fsync(fd)

        with self._missing_attempt_proof(v1), mock.patch.object(
            DISTRIBUTION.os, "fsync", side_effect=fail_inventory_directory_sync
        ):
            DISTRIBUTION._cleanup_releases(keep=set(), force_prune_unproven=True)

        self.assertTrue(failed, "the new inventory namespace must be synchronized")
        self.assertTrue(v1.exists())
        self.assertTrue(cache.exists())
        self.assertEqual(gap_path.read_bytes(), b"", "failed directory sync must roll back the row")

        with self._missing_attempt_proof(v1):
            self._cleanup_with_gap_before_delete(v1, stable_root, minimum_rows=1)
        self.assertFalse(v1.exists())
        self.assertFalse(cache.exists())

    def _promote_candidate(self, candidate):
        result = DISTRIBUTION.run_dispatch_state_migration(
            candidate / ".dispatch", environ=os.environ
        )
        self.assertEqual(result["status"], "completed", result)

    def test_late_legacy_writer_is_carried_under_final_verification_removal_boundary(self):
        import subprocess
        import fcntl

        v1, v2, v3 = self._three_release_chain()
        (v2 / ".dispatch").mkdir()
        (v2 / ".dispatch" / "jobs.log").write_text(
            _row("2026-08-01T00:00:00Z", "done", "att-other-home",
                 f",launch_home={v3}") + "\n",
            encoding="utf-8",
        )
        source_jobs = v1 / ".dispatch" / "jobs.log"
        source_jobs.write_text(source_jobs.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self._promote_candidate(v1)
        candidate_jobs = source_jobs
        stable_jobs = DISTRIBUTION.stable_state_root(os.environ) / "jobs.log"
        other_legacy_jobs = v2 / ".dispatch" / "jobs.log"
        late_evidence = v1 / ".dispatch" / "completion" / "late-evidence.json"
        late_row = _row("2026-08-02T00:00:00Z", "done", "att-late-writer",
                        f",launch_home={v2}")
        writer_code = """
import fcntl, pathlib, sys
jobs, evidence, row = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
with open(str(jobs) + '.lock', 'a+b') as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    with jobs.open('a', encoding='utf-8') as registry:
        registry.write(row + '\\n')
        registry.flush()
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_bytes(b'late non-registry evidence\\n')
    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
"""
        writer_env = dict(os.environ)
        writer_env["AGENT_HOME"] = str(v2)
        writer_env["AGENT_DISPATCH_JOBS"] = str(candidate_jobs)
        real_routes = DISTRIBUTION._open_route_launch_homes
        route_discoveries = 0

        def discover_then_write(environ, **kwargs):
            nonlocal route_discoveries
            result = real_routes(environ, **kwargs)
            route_discoveries += 1
            if route_discoveries == 1:
                subprocess.run(
                    [sys.executable, "-c", writer_code, str(candidate_jobs),
                     str(late_evidence), late_row],
                    env=writer_env, check=True, capture_output=True, text=True,
                )
            return result

        def assert_lock_is_held(jobs):
            with open(str(jobs) + ".lock", "a+b") as probe:
                try:
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
                self.fail(f"writer admission lock was not held: {jobs}.lock")

        competitor_result = {}

        def competing_admission_probe():
            with open(str(stable_jobs) + ".lock", "a+b") as probe:
                try:
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    competitor_result["blocked"] = True
                else:
                    competitor_result["blocked"] = False
                    fcntl.flock(probe.fileno(), fcntl.LOCK_UN)

        real_precondition = DISTRIBUTION._migration_deletion_precondition
        real_rmtree = DISTRIBUTION.shutil.rmtree

        def verify_in_boundary(candidate, environ):
            if candidate == v1:
                for jobs in (candidate_jobs, stable_jobs, other_legacy_jobs):
                    assert_lock_is_held(jobs)
                competitor = threading.Thread(target=competing_admission_probe)
                competitor.start()
                competitor.join(timeout=5)
                self.assertFalse(competitor.is_alive(), "admission probe must not wait for the boundary")
                self.assertTrue(competitor_result.get("blocked"), "stable admission crossed the delete boundary")
            return real_precondition(candidate, environ)

        def remove_in_boundary(path, *args, **kwargs):
            if Path(path) == v1:
                for jobs in (candidate_jobs, stable_jobs, other_legacy_jobs):
                    assert_lock_is_held(jobs)
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(DISTRIBUTION, "_open_route_launch_homes",
                               side_effect=discover_then_write), \
             mock.patch.object(DISTRIBUTION, "_migration_deletion_precondition",
                               side_effect=verify_in_boundary), \
             mock.patch.object(DISTRIBUTION.shutil, "rmtree", side_effect=remove_in_boundary):
            DISTRIBUTION._cleanup_releases(keep=set())

        # The late writer and the carry-forward's own registry write are read
        # again under the boundary (`_settle_route_evidence`), not rediscovered.
        self.assertEqual(
            route_discoveries, 1,
            "cleanup must settle external publication and the monotonic carry-forward",
        )
        self.assertFalse(v1.exists())
        self.assertEqual(
            (DISTRIBUTION.stable_state_root(os.environ) / "completion" / "late-evidence.json").read_bytes(),
            b"late non-registry evidence\n",
        )
        carried_rows = stable_jobs.read_text(encoding="utf-8")
        self.assertIn("att-late-writer", carried_rows)

    def test_live_writer_on_legacy_jobs_path_with_other_launch_home_is_retained_then_retried(self):
        import subprocess

        v1, v2, v3 = self._three_release_chain()
        self._promote_candidate(v1)
        jobs = v1 / ".dispatch" / "jobs.log"
        child_env = dict(os.environ)
        child_env["AGENT_HOME"] = str(v2)
        child_env["AGENT_DISPATCH_JOBS"] = str(jobs)
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(30)"],
            cwd=v2, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            DISTRIBUTION._cleanup_releases(keep=set())
            self.assertTrue(v1.is_dir(), "the pinned legacy jobs path must keep the source release")
        finally:
            child.terminate()
            child.communicate(timeout=5)

        DISTRIBUTION._cleanup_releases(keep=set())
        self.assertFalse(v1.exists(), "unused source should prune on the normal retry after writer exit")

    def test_unknown_source_evidence_and_unreadable_stable_registry_keep_release(self):
        v1, v2, v3 = self._three_release_chain()
        self._promote_candidate(v1)
        outside = self.base / "outside-evidence.json"
        outside.write_bytes(b"outside\n")
        unknown = v1 / ".dispatch" / "completion" / "unknown.json"
        unknown.parent.mkdir(parents=True, exist_ok=True)
        unknown.symlink_to(outside)

        DISTRIBUTION._cleanup_releases(keep=set())
        self.assertTrue(v1.is_dir())
        self.assertEqual(outside.read_bytes(), b"outside\n")

        unknown.unlink()
        stable_jobs = DISTRIBUTION.stable_state_root(os.environ) / "jobs.log"
        stable_jobs.write_text("malformed registry row\n", encoding="utf-8")
        with self.assertRaises(DISTRIBUTION.DistributionError):
            DISTRIBUTION._cleanup_releases(keep=set())
        self.assertTrue(v1.is_dir(), "unreadable global reference evidence must retain source")


class ReviewSelfDispositionAliasTest(unittest.TestCase):
    def test_alias_replay_preserves_origin_link_spelling_and_bytes(self):
        spec=importlib.util.spec_from_file_location("disposition_alias_fixture",Path(__file__).with_name("capability_route.test.py"))
        fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
        f=fixture.HistoricalReviewSelfDispositionTest();f.setUp();self.addCleanup(f.doCleanups)
        f.historical_fixture(legacy=True)
        alias=f.base/"state-alias";alias.symlink_to(f.jobs.parent,target_is_directory=True)
        with mock.patch.dict(os.environ,{"AGENT_DISPATCH_JOBS":str(alias/"jobs.log")}):
            marker=f.replay()
            self.assertEqual(f.replay("writer"),marker)
            canonical=f.directory/f"{f.node['id']}.json"
            self.assertTrue(fixture.D.completion_marker_is_current(f.route,f.node,canonical))
        for path,before in f.preserved.items():self.assertEqual(path.read_bytes(),before)

if __name__ == "__main__":
    unittest.main()
