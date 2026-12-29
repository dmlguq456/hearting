#!/usr/bin/env python3
"""Direct inline finish: historical false closes, task scope and result commits."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
import unittest.mock
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402
import artifact_lifecycle  # noqa: E402
import artifact_producer  # noqa: E402
import dispatch_terminal_commit  # noqa: E402
import inline_finish  # noqa: E402
from inline_finish_fixture import CAP, InlineFinishFixture  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402


class PublicInlineFinishTest(InlineFinishFixture):
    def test_first_finish_consumes_same_route_historical_false_close(self):
        initial, created = CAP.close_route(self.route, self.route_file, allow_unproven=True, jobs=self.jobs)
        self.assertTrue(created)
        self.assertFalse(initial["terminal_gate_proven"])
        original = CAP.outcome_path(self.route_file).read_bytes()
        result = self.finish()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertTrue(receipt["inline_finish_id"])
        outcome = json.loads(CAP.outcome_path(self.route_file).read_text(encoding="utf-8"))
        self.assertTrue(outcome["terminal_gate_proven"])
        retained = list(self.route_file.parent.glob(
            f"{self.route_file.stem}.historical-false-*.outcome.json"))
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0].read_bytes(), original)

    def _historical_false_close(self):
        initial, created = CAP.close_route(self.route, self.route_file, allow_unproven=True, jobs=self.jobs)
        self.assertTrue(created)
        self.assertFalse(initial["terminal_gate_proven"])
        return CAP.outcome_path(self.route_file).read_bytes()

    def _assert_false_close_finish_resumes_once(self, fault):
        original = self._historical_false_close()
        crashed = self.finish(fault)
        self.assertNotEqual(crashed.returncode, 0)
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(json.loads(resumed.stdout)["replay"])
        outcome_path = CAP.outcome_path(self.route_file)
        self.assertTrue(json.loads(outcome_path.read_text(encoding="utf-8"))["terminal_gate_proven"])
        retained = list(self.route_file.parent.glob(f"{self.route_file.stem}.historical-false-*.outcome.json"))
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0].read_bytes(), original)
        settled = outcome_path.read_bytes()
        again = self.finish()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(outcome_path.read_bytes(), settled)
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "sealed")

    def test_historical_false_close_finish_resumes_after_marker_write_crash(self):
        self._assert_false_close_finish_resumes_once("after-marker-write")

    def test_historical_false_close_finish_resumes_after_close_write_crash(self):
        self._assert_false_close_finish_resumes_once("after-close-write")

    def test_historical_false_close_finish_resumes_after_manifest_crash(self):
        self._assert_false_close_finish_resumes_once("after-manifest")

    def test_historical_false_close_finish_rejects_another_intent_and_keeps_bytes(self):
        original = self._historical_false_close()
        self.assertNotEqual(self.finish("after-claim").returncode, 0)
        self.summary.write_text("a different intent\n", encoding="utf-8")
        other = self.finish()
        self.assertNotEqual(other.returncode, 0)
        self.assertIn("finish-intent-conflict", other.stderr)
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), original)
        self.assertEqual(list(self.route_file.parent.glob("*.historical-false-*")), [])
        self.summary.write_text("Finished the inline route.\n", encoding="utf-8")
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)

    def _inline_identity_false_close(self, **different):
        """A false close that carries this inline execution's own actual tuple, with no finish state left.

        The marker, intent id and binding are the ones a real first finish made (it is stopped right
        after its marker); the close is recorded while that gate reads unproven, as an earlier
        caller could have, and the finish state is then absent, so the next finish is a first one."""
        crashed = self.finish("after-marker")
        self.assertNotEqual(crashed.returncode, 0)
        state_path = self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        record = artifact_producer.route_cycle_for(self.root, self.route)
        identity = artifact_lifecycle.read_root_identity(self.root)
        campaign = artifact_producer.campaign_or_tombstone(self.root, record["campaign_id"])
        binding = {"kind": "inline_producer_binding_v1", "artifact_root_id": identity.artifact_root_id,
                   "campaign_key": campaign.get("key"), "campaign_id": record["campaign_id"],
                   "cycle_id": record["cycle_id"], "producer_id": record["producer_id"],
                   "route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
                   "cycle_record_digest": dispatch_terminal_commit.cycle_identity_digest(record),
                   "terminal_marker_digest": state["terminal_marker_digest"],
                   "evidence_sha256": state["intent"]["evidence_sha256"], "inline_finish_id": state["inline_finish_id"]}
        held = dict(inline_finish_id=state["inline_finish_id"], inline_commit=state["intent"]["commit"],
                    expected_terminal_marker_digest=state["terminal_marker_digest"],
                    expected_summary_digest=state["intent"]["summary_sha256"],
                    expected_producer_binding_digest=inline_finish._digest(
                        json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()))
        held.update(different)
        recorded_commit = held.pop("commit", state["intent"]["commit"])
        state_path.unlink()
        unproven = {"inline": {"passed": False, "reason": "completion-attempt-not-current"}}
        with patch_split(CAP, "terminal_gate_observation", return_value=unproven):
            outcome, created = CAP.close_route(
                self.route, self.route_file, recorded_commit, "an earlier caller's close",
                allow_unproven=True, jobs=self.jobs, **held)
        self.assertTrue(created)
        self.assertFalse(outcome["terminal_gate_proven"])
        self.assertEqual(outcome["inline_finish_id"], held["inline_finish_id"])
        return CAP.outcome_path(self.route_file).read_bytes(), state_path

    def test_first_inline_finish_consumes_a_historical_false_close_carrying_its_own_inline_tuple(self):
        original, state_path = self._inline_identity_false_close()
        result = self.finish()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        outcome = json.loads(CAP.outcome_path(self.route_file).read_text(encoding="utf-8"))
        self.assertTrue(outcome["terminal_gate_proven"])
        self.assertEqual(outcome["inline_finish_id"], receipt["inline_finish_id"])
        retained = list(self.route_file.parent.glob(f"{self.route_file.stem}.historical-false-*.outcome.json"))
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0].read_bytes(), original)
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "sealed")
        settled = CAP.outcome_path(self.route_file).read_bytes()
        again = self.finish()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertTrue(json.loads(again.stdout)["replay"])
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), settled)
        self.assertEqual(len(list(self.route_file.parent.glob("*.historical-false-*.outcome.json"))), 1)

    def _route_closed_false_finish(self):
        from types import SimpleNamespace
        original, state_path = self._inline_identity_false_close()
        args = SimpleNamespace(evidence=str(self.evidence), summary_file=str(self.summary), commit=None)
        unknown = {"inline": {"passed": False, "reason": "completion-attempt-not-current"}}

        def stop_after_close(point):
            if point == "after-close":
                raise inline_finish.InlineFinishError("fixture-after-close")

        with patch_split(CAP, "terminal_gate_observation", return_value=unknown), \
                unittest.mock.patch.object(inline_finish, "_fault", side_effect=stop_after_close):
            with self.assertRaisesRegex(inline_finish.InlineFinishError, "fixture-after-close"):
                inline_finish.finish(args, self.route, self.route_file, CAP)
        self.assertEqual(json.loads(state_path.read_text())["state"], "route-closed")
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), original)
        self.assertTrue(CAP.terminal_gate_proven(CAP.terminal_gate_observation(self.route, jobs=self.jobs)))
        return original, state_path

    def test_route_closed_false_finish_consumes_late_completion_and_replays_once(self):
        original, state_path = self._route_closed_false_finish()
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(json.loads(resumed.stdout)["replay"])
        outcome_path = CAP.outcome_path(self.route_file)
        settled = outcome_path.read_bytes()
        self.assertIs(json.loads(settled)["terminal_gate_proven"], True)
        self.assertEqual(json.loads(state_path.read_text())["state"], "finished")
        retained = list(self.route_file.parent.glob("*.historical-false-*.outcome.json"))
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0].read_bytes(), original)
        before = {path: path.read_bytes() for path in (state_path, outcome_path, self.cycle_dir / "manifest.json")}
        again = self.finish()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual(len(list(self.route_file.parent.glob("*.historical-false-*.outcome.json"))), 1)

    def test_route_closed_false_finish_resumes_after_close_publication_before_state_update(self):
        original, state_path = self._route_closed_false_finish()
        crashed = self.finish("after-close-write")
        self.assertNotEqual(crashed.returncode, 0)
        self.assertIn("fault-injected-after-close-write", crashed.stderr)
        self.assertEqual(json.loads(state_path.read_text())["state"], "node-completed")
        settled = CAP.outcome_path(self.route_file).read_bytes()
        self.assertIs(json.loads(settled)["terminal_gate_proven"], True)
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), settled)
        retained = list(self.route_file.parent.glob("*.historical-false-*.outcome.json"))
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0].read_bytes(), original)

    def test_route_closed_false_finish_refuses_foreign_intent_and_outcome_drift(self):
        original, state_path = self._route_closed_false_finish()
        original_state = state_path.read_bytes()
        self.summary.write_text("foreign intent\n", encoding="utf-8")
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-intent-conflict", refused.stderr)
        self.assertEqual(state_path.read_bytes(), original_state)
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), original)
        self.summary.write_text("Finished the inline route.\n", encoding="utf-8")
        outcome_path = CAP.outcome_path(self.route_file)
        outcome = json.loads(original)
        outcome["inline_finish_id"] = "f" * 64
        outcome_path.write_text(json.dumps(outcome, sort_keys=True) + "\n", encoding="utf-8")
        drifted = outcome_path.read_bytes()
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-outcome-drift", refused.stderr)
        self.assertEqual(outcome_path.read_bytes(), drifted)
        self.assertEqual(state_path.read_bytes(), original_state)
        self.assertEqual(list(self.route_file.parent.glob("*.historical-false-*")), [])

    def test_route_closed_false_finish_preserves_actual_cancelled_workflow(self):
        from workflow_state import WorkflowLedger
        original, state_path = self._route_closed_false_finish()
        ledger = WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        for state in ("READY", "RUNNING", "CANCELLED"):
            ledger.set_workflow_state(state, actor="fixture", evidence={"reason": "user stop"})
        journal, cache = ledger.journal_path.read_bytes(), ledger.state_path.read_bytes()
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("completion-terminal-gate-unproven", refused.stderr)
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), original)
        self.assertEqual(list(self.route_file.parent.glob("*.historical-false-*")), [])
        self.assertEqual(json.loads(state_path.read_text())["state"], "route-closed")
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "open")
        self.assertEqual(ledger.journal_path.read_bytes(), journal)
        self.assertEqual(ledger.state_path.read_bytes(), cache)

    def test_route_closed_false_finish_keeps_unknown_completion_unproven(self):
        from types import SimpleNamespace
        original, state_path = self._route_closed_false_finish()
        original_state = state_path.read_bytes()
        args = SimpleNamespace(evidence=str(self.evidence), summary_file=str(self.summary), commit=None)
        unknown = {"inline": {"passed": False, "reason": "completion-attempt-not-current"}}
        with patch_split(CAP, "terminal_gate_observation", return_value=unknown):
            with self.assertRaisesRegex(artifact_producer.ProducerError, "completion-terminal-gate-unproven"):
                inline_finish.finish(args, self.route, self.route_file, CAP)
        self.assertEqual(state_path.read_bytes(), original_state)
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), original)
        self.assertEqual(list(self.route_file.parent.glob("*.historical-false-*")), [])

    def test_first_inline_finish_with_its_own_inline_tuple_resumes_after_each_crash_once(self):
        original, state_path = self._inline_identity_false_close()
        for fault in ("after-claim", "after-close-write", "after-manifest"):
            crashed = self.finish(fault)
            self.assertNotEqual(crashed.returncode, 0, fault)
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        retained = list(self.route_file.parent.glob(f"{self.route_file.stem}.historical-false-*.outcome.json"))
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0].read_bytes(), original)
        self.assertTrue(json.loads(CAP.outcome_path(self.route_file).read_text(encoding="utf-8"))["terminal_gate_proven"])

    def test_first_inline_finish_refuses_a_false_close_whose_inline_tuple_is_not_its_own(self):
        for label, different in (("another intent", dict(inline_finish_id="0" * 64)),
                                 ("another summary", dict(expected_summary_digest="1" * 64)),
                                 ("another commit", dict(commit="2" * 40)),
                                 ("another marker", dict(expected_terminal_marker_digest="3" * 64)),
                                 ("another binding", dict(expected_producer_binding_digest="4" * 64))):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                original, state_path = self._inline_identity_false_close(**different)
                marker_file = CAP.completion_dir(self.route["route_id"]) / "inline.json"
                marker_before = marker_file.read_bytes()
                refused = self.finish()
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("finish-route-outcome-conflict", refused.stderr)
                self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), original)
                self.assertEqual(marker_file.read_bytes(), marker_before)
                self.assertFalse(state_path.exists())  # nothing was claimed
                self.assertEqual(list(self.route_file.parent.glob("*.historical-false-*")), [])

    def test_identity_bearing_historical_false_close_is_not_taken_over_by_a_first_inline_finish(self):
        # A false record that names a registered owner's tuple is that owner's: the inline
        # caller has no prior intent from which to supply the identity, so it is not consumed here.
        initial, created = CAP.close_route(self.route, self.route_file, allow_unproven=True, jobs=self.jobs,
                                           terminal_commit_id="c" * 40, expected_owner_attempt_id="att-registered-owner")
        self.assertTrue(created)
        original = CAP.outcome_path(self.route_file).read_bytes()
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-route-outcome-conflict", refused.stderr)
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), original)

    def test_synthetic_scope_finishes_with_unrelated_tracked_state_and_replays_without_git_changes(self):
        def git(*args, check=True):
            return subprocess.run(["git", "-C", str(self.repo), *args], check=check,
                                  capture_output=True)

        branch = git("branch", "--show-current").stdout.decode().strip()
        for name in ("staged file.txt", "unstaged file.txt", "rename source.txt"):
            (self.repo / name).write_bytes((name + " base\n").encode())
        git("add", "staged file.txt", "unstaged file.txt", "rename source.txt")
        git("commit", "-qm", "add tracked finish fixtures")

        git("checkout", "-qb", "finish-side")
        (self.repo / "side-only.txt").write_bytes(b"side\n")
        git("add", "side-only.txt")
        git("commit", "-qm", "side change")
        git("checkout", "-q", branch)
        (self.repo / "ours-only.txt").write_bytes(b"ours\n")
        git("add", "ours-only.txt")
        git("commit", "-qm", "ours change")
        merged = git("merge", "--no-commit", "--no-ff", "finish-side", check=False)
        self.assertEqual(merged.returncode, 0, merged.stderr.decode(errors="replace"))
        self.assertTrue((self.repo / ".git/MERGE_HEAD").is_file())

        (self.repo / "staged file.txt").write_bytes(b"staged edit\n")
        git("add", "staged file.txt")
        (self.repo / "unstaged file.txt").write_bytes(b"unstaged edit\n")
        git("mv", "rename source.txt", "renamed target.txt")

        def git_snapshot():
            names = ("README.md", "staged file.txt", "unstaged file.txt",
                     "renamed target.txt", "side-only.txt")
            operation = {name: (self.repo / ".git" / name).read_bytes()
                         for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE")
                         if (self.repo / ".git" / name).is_file()}
            return {
                "files": {name: (self.repo / name).read_bytes() for name in names if (self.repo / name).is_file()},
                "entries": git("ls-files", "--stage", "-z").stdout,
                "tree": git("write-tree").stdout,
                "status": git("status", "--porcelain=v1", "-z", "--untracked-files=no").stdout,
                "operation": operation,
            }

        before = git_snapshot()
        first = self.finish()
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        receipt = json.loads(first.stdout)
        observed = set(receipt["unscoped_tracked_dirt"])
        self.assertTrue({"staged file.txt", "unstaged file.txt",
                         "rename source.txt", "renamed target.txt", "side-only.txt"} <= observed)
        self.assertEqual(git_snapshot(), before)
        stored_before = json.loads(
            (self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").read_text())
        replay = self.finish()
        self.assertEqual(replay.returncode, 0, replay.stderr + replay.stdout)
        replay_receipt = json.loads(replay.stdout)
        self.assertTrue(replay_receipt["replay"])
        self.assertEqual(replay_receipt["unscoped_tracked_dirt"], receipt["unscoped_tracked_dirt"])
        self.assertEqual(git_snapshot(), before)
        stored_after = json.loads(
            (self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").read_text())
        self.assertEqual(stored_after, stored_before)

    def test_mixed_synthetic_and_concrete_file_directory_or_glob_scope_still_refuses(self):
        (self.repo / "README.md").write_text("dirty source\n", encoding="utf-8")
        nested = self.repo / "pkg" / "nested dir" / "tracked file.py"
        nested.parent.mkdir(parents=True)
        nested.write_text("base\n", encoding="utf-8")
        test_file = self.repo / "tests" / "unit" / "tracked file.py"
        test_file.parent.mkdir(parents=True)
        test_file.write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "pkg", "tests"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "add nested scope fixtures"], check=True)
        nested.write_text("dirty nested source\n", encoding="utf-8")
        test_file.write_text("dirty test source\n", encoding="utf-8")
        args = SimpleNamespace(evidence=str(self.evidence), summary_file=str(self.summary), commit=None)
        state_path = self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json"
        for concrete in ("README.md", "README.md/**", "READ*", "pkg/**", "p*/**", "tests/**"):
            with self.subTest(scope=concrete):
                scope = ["source-scoped", concrete]
                with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-scoped-tracked-dirt"):
                    inline_finish._unscoped_tracked_dirt(str(self.repo), scope)
                self.assertFalse(state_path.exists())

    def test_synthetic_scope_vocabulary_does_not_match_tracked_paths(self):
        (self.repo / "source").mkdir()
        (self.repo / "source/source.py").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "source/source.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "add source fixture"], check=True)
        (self.repo / "source/source.py").write_text("dirty\n", encoding="utf-8")
        for token in ("source-scoped", "source/**", "source-alternative/**", "target-artifact"):
            with self.subTest(token=token):
                self.assertEqual(inline_finish._unscoped_tracked_dirt(str(self.repo), [token]),
                                 ["source/source.py"])

    def test_porcelain_status_keeps_both_rename_paths_and_spaces_for_scope_checks(self):
        def git(*args, check=True):
            return subprocess.run(["git", "-C", str(self.repo), *args], check=check,
                                  capture_output=True)

        (self.repo / "old name.txt").write_bytes(b"rename bytes\n")
        git("add", "old name.txt")
        git("commit", "-qm", "add rename fixture")
        git("mv", "old name.txt", "new name.txt")
        observed = set(inline_finish._unscoped_tracked_dirt(str(self.repo), []))
        self.assertEqual(observed, {"old name.txt", "new name.txt"})
        for scope in ("old name.txt", "new name.txt"):
            with self.subTest(scope=scope):
                with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-scoped-tracked-dirt"):
                    inline_finish._unscoped_tracked_dirt(str(self.repo), ["source-scoped", scope])

    def test_read_only_status_disables_optional_index_refresh(self):
        result = subprocess.CompletedProcess([], 0, stdout=b"")
        with unittest.mock.patch.object(inline_finish.subprocess, "run", return_value=result) as run:
            self.assertEqual(inline_finish._unscoped_tracked_dirt(str(self.repo), []), [])
        self.assertEqual(run.call_args.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")

    def test_fresh_scope_judgment_rejects_concrete_dirt_added_after_the_first_scan(self):
        scope = ["source-scoped", "README.md"]
        self.assertEqual(inline_finish._unscoped_tracked_dirt(str(self.repo), scope), [])
        (self.repo / "README.md").write_text("raced scoped dirt\n", encoding="utf-8")
        with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-scoped-tracked-dirt"):
            inline_finish._unscoped_tracked_dirt(str(self.repo), scope)
        self.assertFalse((self.root / ".runtime/inline-finish/v1" /
                          self.route["route_id"] / "finish.json").exists())

    def test_locked_revalidation_rejects_recursive_glob_dirt_without_mutating_sealed_route(self):
        nested = self.repo / "pkg" / "locked dir" / "tracked file.py"
        nested.parent.mkdir(parents=True)
        nested.write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "pkg"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "add locked glob fixture"], check=True)
        route_bytes = self.route_file.read_bytes()
        original = inline_finish._unscoped_tracked_dirt
        calls = 0

        def introduce_scoped_dirt(cwd, scope):
            nonlocal calls
            calls += 1
            # Exercise the same shared judgement with a concrete recursive glob
            # while leaving the compiler-sealed route and its hash untouched.
            concrete_scope = [*scope, "p*/**"]
            if calls == 2:
                nested.write_text("raced scoped dirt\n", encoding="utf-8")
            return original(cwd, concrete_scope)

        args = SimpleNamespace(evidence=str(self.evidence), summary_file=str(self.summary), commit=None)
        with unittest.mock.patch.object(inline_finish, "_unscoped_tracked_dirt",
                                        side_effect=introduce_scoped_dirt):
            with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-scoped-tracked-dirt"):
                inline_finish.finish(args, self.route, self.route_file, CAP)
        self.assertEqual(calls, 2)
        self.assertEqual(self.route_file.read_bytes(), route_bytes)
        self.assertEqual(CAP.route_hash(json.loads(route_bytes)), self.route["route_hash"])
        self.assertFalse((self.root / ".runtime/inline-finish/v1" /
                          self.route["route_id"] / "finish.json").exists())

    def test_locked_revalidation_reports_unrelated_dirt_that_arrives_after_first_scan(self):
        args = SimpleNamespace(evidence=str(self.evidence), summary_file=str(self.summary), commit=None)
        original = inline_finish._unscoped_tracked_dirt
        calls = 0

        def introduce_unrelated_dirt(cwd, scope):
            nonlocal calls
            calls += 1
            if calls == 2:
                (self.repo / "README.md").write_text("raced unrelated dirt\n", encoding="utf-8")
            return original(cwd, scope)

        with unittest.mock.patch.object(inline_finish, "_unscoped_tracked_dirt",
                                        side_effect=introduce_unrelated_dirt):
            result = inline_finish.finish(args, self.route, self.route_file, CAP)
        self.assertEqual(calls, 2)
        self.assertEqual(result["unscoped_tracked_dirt"], ["README.md"])
        self.assertTrue(result["inline_finish_id"])

    def test_changed_result_commit_conflicts_with_existing_claim(self):
        self.assertNotEqual(self.finish("after-claim").returncode, 0)
        (self.repo / "README.md").write_text("later source result\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "later source result"], check=True)
        changed = self.finish()
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn("finish-intent-conflict", changed.stderr)

    def test_complete_and_close_are_fenced_while_finish_is_pending(self):
        self.assertNotEqual(self.finish("after-claim").returncode, 0)
        complete = subprocess.run([
            sys.executable, str(ROOT / "utilities/capability-route.py"), "complete",
            "--route", str(self.route_file), "--node", "inline", "--evidence", str(self.evidence),
        ], cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertNotEqual(complete.returncode, 0)
        self.assertIn("finish-in-progress", complete.stderr)
        close = subprocess.run([
            sys.executable, str(ROOT / "utilities/capability-route.py"), "close", "--route", str(self.route_file),
        ], cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertNotEqual(close.returncode, 0)
        self.assertIn("finish-in-progress", close.stderr)

    def test_public_foreign_finalize_cannot_seal_pending_finish(self):
        self.assertNotEqual(self.finish("after-close").returncode, 0)
        command = [sys.executable, str(ROOT / "utilities/artifact_producer.py"),
                   "finalize", "--artifact-root", str(self.root), "--cycle", self.cycle["cycle_id"]]
        foreign = subprocess.run(command, cwd=self.repo, env=self.env,
                                 capture_output=True, text=True)
        self.assertNotEqual(foreign.returncode, 0)
        self.assertIn("finish-in-progress", foreign.stdout + foreign.stderr, repr(foreign))
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "open")
        self.assertFalse((self.cycle_dir / "manifest.json").exists())

    def test_foreign_cycle_record_is_not_used_and_finish_opens_this_routes_cycle(self):
        record_path = artifact_producer.cycle_record_path(self.root, self.cycle["cycle_id"])
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["route_id"] = "rt-" + "f" * 16
        record_path.write_text(json.dumps(record), encoding="utf-8")
        foreign_bytes = record_path.read_bytes()
        foreign_evidence = self.evidence.read_bytes()
        finished = self.finish()
        self.assertEqual(finished.returncode, 0, finished.stderr + finished.stdout)
        # The other route's record is neither claimed nor rewritten.
        self.assertEqual(record_path.read_bytes(), foreign_bytes)
        self.assertEqual(json.loads(record_path.read_text())["route_id"], "rt-" + "f" * 16)
        self.assertEqual(json.loads(record_path.read_text()).get("state"), record.get("state"))
        state = json.loads((self.root / ".runtime/inline-finish/v1" /
                            self.route["route_id"] / "finish.json").read_text(encoding="utf-8"))
        self.assertNotEqual(state["intent"]["cycle_id"], self.cycle["cycle_id"])
        opened = artifact_producer.route_cycle_for(self.root, self.route)
        self.assertEqual(opened["cycle_id"], state["intent"]["cycle_id"])
        self.assertEqual(artifact_producer.read_cycle_record(self.root, opened["cycle_id"])["state"], "sealed")
        # The foreign cycle's own evidence is untouched; this route's finish
        # imported its bytes into the cycle it sealed.
        self.assertEqual(self.evidence.read_bytes(), foreign_evidence)
        opened_dir = artifact_producer.cycle_dir(
            self.root, opened["campaign_id"], opened["cycle_id"], opened)
        copy = opened_dir / "artifacts" / state["intent"]["evidence_path"]
        self.assertEqual(copy.read_bytes(), foreign_evidence)
        self.assertEqual(inline_finish._digest(copy.read_bytes()), state["intent"]["evidence_sha256"])

    def test_non_direct_route_and_foreign_owner_context_refuse_before_slot(self):
        import inline_finish
        from types import SimpleNamespace

        args = SimpleNamespace(evidence=str(self.evidence), summary_file=str(self.summary), commit=None)
        for intensity in ("quick", "standard"):
            with self.subTest(intensity=intensity):
                candidate = dict(self.route, effective_intensity=intensity)
                with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-route-not-direct"):
                    inline_finish.finish(args, candidate, self.route_file, CAP)
        env = self.env.copy()
        env["AGENT_DISPATCH_ATTEMPT_ID"] = unique_attempt_id("att-" + "f" * 48)
        env["AGENT_ROUTE_ID"] = "rt-" + "e" * 16
        foreign = subprocess.run(self.command, cwd=self.repo, env=env,
                                 capture_output=True, text=True)
        self.assertNotEqual(foreign.returncode, 0)
        self.assertIn("finish-registered-caller-ineligible", foreign.stderr)
        self.assertFalse((self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").exists())

    def test_explicit_commit_not_source_descendant_is_refused_before_intent(self):
        original_branch = subprocess.run(
            ["git", "-C", str(self.repo), "symbolic-ref", "--short", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip()
        (self.repo / "README.md").write_text("orphan branch\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-q", "--orphan", "unrelated"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "unrelated history"], check=True)
        unrelated = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                                   check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-q", original_branch], check=True)
        self.command.extend(["--commit", unrelated])
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-commit-not-source-descendant", refused.stderr)
        self.assertFalse((self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").exists())

    def _descendant_commit(self, branch=None):
        tree = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD^{tree}"],
                              check=True, capture_output=True, text=True).stdout.strip()
        commit = subprocess.run(["git", "-C", str(self.repo), "commit-tree", tree, "-p", "HEAD",
                                 "-m", "merged elsewhere"],
                                check=True, capture_output=True, text=True).stdout.strip()
        if branch:
            subprocess.run(["git", "-C", str(self.repo), "update-ref", branch, commit], check=True)
        return commit

    def test_a_result_merged_on_another_branch_finishes_without_moving_head(self):
        # A linked-worktree PR lands on the remote main while the shared checkout's HEAD stays put.
        commit = self._descendant_commit("refs/remotes/origin/main")
        self.command.extend(["--commit", commit])
        finished = self.finish()
        self.assertEqual(finished.returncode, 0, finished.stderr)

    def test_a_descendant_on_no_branch_is_refused(self):
        self.command.extend(["--commit", self._descendant_commit()])
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-commit-not-source-descendant", refused.stderr)

    def test_a_result_rebased_onto_a_moved_base_finishes(self):
        # Review asked for a rebase after the base under the route's branch moved: the sealed
        # source commit is rewritten off every branch while the work it started is the same.
        def git(*args):
            return subprocess.run(["git", "-C", str(self.repo), *args],
                                  check=True, capture_output=True, text=True).stdout.strip()
        source = self.route["source_commit"]
        branch = git("symbolic-ref", "--short", "HEAD")
        git("checkout", "-q", "-b", "moved-base", source + "~1")
        (self.repo / "UPSTREAM.md").write_text("the base moved on\n", encoding="utf-8")
        git("add", "UPSTREAM.md")
        git("commit", "-qm", "base moves on")
        git("checkout", "-q", branch)
        git("rebase", "-q", "--onto", "moved-base", source + "~1", branch)
        rebased = git("rev-parse", "HEAD")
        self.assertEqual(git("for-each-ref", "--contains", source, "refs/heads", "refs/remotes"), "")
        finished = self.finish()
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertEqual(json.loads(finished.stdout)["commit"], rebased)
        outcome = json.loads(CAP.outcome_path(self.route_file).read_text(encoding="utf-8"))
        self.assertTrue(outcome["terminal_gate_proven"])
        self.assertEqual(outcome["head_commit"], rebased)


if __name__ == "__main__":
    unittest.main()
