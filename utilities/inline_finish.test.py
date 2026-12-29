#!/usr/bin/env python3
"""Public CLI and forward-recovery tests for direct inline finish."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402
import artifact_producer  # noqa: E402
import inline_finish  # noqa: E402
from inline_finish_fixture import CAP, InlineFinishFixture  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402


class PendingForCycleTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="inline-finish-pending-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / ".runtime/inline-finish/v1"

    def slot(self, name, state="finished", cycle="cyc-current"):
        path = self.home / name / "finish.json"
        row = {"schema": "inline_finish_v1", "intent": {"cycle_id": cycle}, "state": state}
        if state is None:
            row.pop("state")
        inline_finish._atomic(path, row)
        return path, row

    def test_only_finished_slots_leave_no_pending_work_and_remain_readable(self):
        stored = [self.slot("rt-old-" + str(n)) for n in range(3)]
        before = {path: path.read_bytes() for path, _ in stored}
        self.assertIsNone(inline_finish.pending_for_cycle(self.root, "cyc-current"))
        for path, row in stored:
            self.assertEqual(inline_finish.pending_state(self.root, path.parent.name), row)
            self.assertEqual(path.read_bytes(), before[path])

    def test_one_unfinished_slot_is_selected_beside_finished_history(self):
        old, _ = self.slot("rt-old")
        current, row = self.slot("rt-continuation", "route-closed")
        before = {path: path.read_bytes() for path in (old, current)}
        self.assertEqual(inline_finish.pending_for_cycle(self.root, "cyc-current"), row)
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_two_unfinished_slots_still_refuse_ambiguity(self):
        self.slot("rt-old")
        self.slot("rt-current", "route-closed")
        self.slot("rt-competing", "claimed")
        with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-cycle-ambiguous"):
            inline_finish.pending_for_cycle(self.root, "cyc-current")

    def test_other_cycles_are_not_pending_for_this_cycle(self):
        self.slot("rt-foreign", "route-closed", "cyc-other")
        self.slot("rt-foreign-next", "claimed", "cyc-other")
        self.assertIsNone(inline_finish.pending_for_cycle(self.root, "cyc-current"))

    def test_unknown_and_missing_states_remain_pending(self):
        self.slot("rt-old")
        for state in ("future-state", None):
            with self.subTest(state=state):
                _, row = self.slot("rt-unknown", state)
                self.assertEqual(inline_finish.pending_for_cycle(self.root, "cyc-current"), row)
                with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-in-progress"):
                    inline_finish.assert_not_pending(self.root, "rt-unknown")

    def test_symlink_slots_and_route_directories_are_still_refused(self):
        path, _ = self.slot("rt-old")
        raw = path.read_bytes()
        outside = self.root / "outside.json"
        outside.write_bytes(raw)
        path.unlink(); path.symlink_to(outside)
        with self.assertRaises(inline_finish.InlineFinishError):
            inline_finish.pending_for_cycle(self.root, "cyc-current")
        self.assertEqual(outside.read_bytes(), raw)
        path.unlink(); path.write_bytes(raw)
        (self.home / "rt-link").symlink_to(path.parent, target_is_directory=True)
        with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-intent-unsafe"):
            inline_finish.pending_for_cycle(self.root, "cyc-current")

    def test_bad_json_or_schema_is_checked_before_finished_state_is_ignored(self):
        path, _ = self.slot("rt-old")
        for payload in (b"not-json", b'{"schema":"other","state":"finished","intent":{"cycle_id":"cyc-current"}}'):
            with self.subTest(payload=payload):
                path.write_bytes(payload)
                with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-intent-corrupt"):
                    inline_finish.pending_for_cycle(self.root, "cyc-current")


class ResultLocationLineTest(unittest.TestCase):
    """finish ends with one line naming where the change is, only when its start moved the work.

    The fixture follows real preparation: a bare origin whose `main` is ahead of the person's
    folder, which sits on another branch, and a worktree prepared from the fetched remote tip."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="result-location-")
        base = Path(os.path.realpath(self.temp.name))
        self.base = base
        self.env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(base)}
        origin, self.repo, writer = base / "origin.git", base / "repo", base / "writer"
        self.git(base, "init", "-q", "--bare", "-b", "main", str(origin))
        self.git(base, "clone", "-q", str(origin), str(self.repo))
        self.identity(self.repo)
        (self.repo / "greet.py").write_text("print('Helo')\n", encoding="utf-8")
        self.git(self.repo, "add", "greet.py")
        self.git(self.repo, "commit", "-qm", "base")
        self.git(self.repo, "push", "-q", "-u", "origin", "main")
        self.git(self.repo, "switch", "-q", "-c", "feature")          # the person is on another branch
        self.git(base, "clone", "-q", str(origin), str(writer))
        self.identity(writer)
        (writer / "upstream.txt").write_text("upstream\n", encoding="utf-8")
        self.git(writer, "add", "upstream.txt")
        self.git(writer, "commit", "-qm", "upstream moves on")         # origin/main is ahead of the folder
        self.git(writer, "push", "-q", "origin", "main")
        self.root = base / "reports"
        self.root.mkdir()
        with unittest.mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(base)}):
            made = CAP.prepare_isolated_worktree(self.repo, "greet", artifact_root=self.root,
                                                 preparation_key={"request": "fix the greeting"})
        self.assertEqual(made["state"], "created", made)
        self.wt = Path(made["path"])
        self.route = {"cwd": str(self.wt), "artifact_root": str(self.root),
                      "source_commit": self.git(self.wt, "rev-parse", "HEAD")}

    def tearDown(self):
        self.temp.cleanup()

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, env=self.env,
                              capture_output=True, text=True).stdout.strip()

    def identity(self, repo):
        self.git(repo, "config", "user.email", "test@example.com")
        self.git(repo, "config", "user.name", "Result Location Test")

    def line(self, route=None):
        with unittest.mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.base)}):
            return CAP._result_location_line(route or self.route)

    def fix(self, commit=False):
        (self.wt / "greet.py").write_text("print('Hello')\n", encoding="utf-8")
        if commit:
            self.identity(self.wt)
            self.git(self.wt, "commit", "-qam", "fix greeting")

    def test_untouched_prepared_worktree_says_nothing_though_the_folder_is_behind(self):
        # F1: the worktree starts at origin/main, which the person's folder does not hold.
        self.assertEqual(self.line(), "")

    def test_change_names_both_folders_and_its_commit_state(self):
        self.fix()
        line = self.line()
        self.assertEqual(line, f"result: the change is in {self.wt} (branch greet, not committed yet), "
                               f"not in {self.repo}")
        self.fix(commit=True)
        self.assertEqual(self.line(), f"result: the change is in {self.wt} (branch greet), not in {self.repo}")

    def test_no_merge_command_even_when_the_folder_holds_the_base(self):
        self.git(self.repo, "switch", "-q", "main")
        self.git(self.repo, "pull", "-q", "--ff-only")
        self.fix(commit=True)
        self.assertEqual(self.line(), f"result: the change is in {self.wt} (branch greet), not in {self.repo}")
        self.git(self.repo, "merge", "-q", "greet")
        self.assertEqual(self.line(), "")                              # already in the person's folder

    def upstream_moves(self):
        writer = self.base / "writer"
        (writer / "later.txt").write_text("later\n", encoding="utf-8")
        self.git(writer, "add", "later.txt")
        self.git(writer, "commit", "-qm", "upstream moves again")
        self.git(writer, "push", "-q", "origin", "main")
        self.git(self.wt, "fetch", "-q", "origin")

    def test_rebased_or_main_merged_worktree_gets_no_merge_command(self):
        # R1: after a rebase onto (or merge of) upstream, `git merge greet` would also carry the
        # upstream commits into the person's branch, so the line names the place only.
        self.git(self.repo, "switch", "-q", "main")
        self.git(self.repo, "pull", "-q", "--ff-only")                 # the folder holds the base only
        self.fix(commit=True)
        fix_only = self.git(self.wt, "rev-parse", "HEAD")
        self.upstream_moves()
        self.git(self.wt, "rebase", "-q", "origin/main")
        self.assertEqual(self.line(), f"result: the change is in {self.wt} (branch greet), not in {self.repo}")
        self.git(self.wt, "reset", "-q", "--hard", fix_only)          # back to the fix alone, then merge main
        self.git(self.wt, "merge", "-q", "--no-edit", "origin/main")
        self.assertEqual(self.git(self.wt, "rev-list", "--count", "HEAD", "--not", self.git(self.repo, "rev-parse", "HEAD")), "3")
        self.assertEqual(self.line(), f"result: the change is in {self.wt} (branch greet), not in {self.repo}")

    def test_folder_moved_to_another_branch_is_still_named_by_place(self):
        self.git(self.repo, "switch", "-q", "main")
        self.git(self.repo, "pull", "-q", "--ff-only")
        self.git(self.repo, "switch", "-q", "-c", "other")             # holds the base, different name
        self.fix()
        self.assertEqual(self.line(), f"result: the change is in {self.wt} (branch greet, not committed yet), "
                                      f"not in {self.repo}")

    def test_old_route_without_source_commit_says_nothing(self):
        self.fix(commit=True)
        old = {key: value for key, value in self.route.items() if key != "source_commit"}
        self.assertEqual(self.line(old), "")

    def test_detached_head_names_the_folder_only(self):
        self.fix(commit=True)
        self.git(self.wt, "switch", "-q", "--detach")
        self.assertEqual(self.line(), f"result: the change is in {self.wt} (detached HEAD), not in {self.repo}")

    def test_work_in_the_persons_own_folders_says_nothing(self):
        # F2: the primary itself, a linked worktree the person made, and an approved linked task.
        (self.repo / "greet.py").write_text("print('Hello')\n", encoding="utf-8")
        head = self.git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.line({**self.route, "cwd": str(self.repo), "source_commit": head}), "")
        mine = self.base / "repo-wt" / "mine"
        self.git(self.repo, "worktree", "add", "-q", "-b", "mine", str(mine))
        mine_route = {**self.route, "cwd": str(mine), "source_commit": self.git(mine, "rev-parse", "HEAD")}
        self.identity(mine)
        (mine / "greet.py").write_text("print('Hello')\n", encoding="utf-8")
        self.git(mine, "commit", "-qam", "my own fix")
        self.assertEqual(self.line(mine_route), "")
        with unittest.mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.base)}):
            approved = CAP.prepare_isolated_worktree(mine, "mine", artifact_root=self.root,
                                                     preparation_key={"request": "continue"},
                                                     explicitly_approved=True)
        self.assertEqual(approved["reason"], "approved-linked-task", approved)
        self.assertEqual(self.line(mine_route), "")
        # The approved record's base is this route's start, so only the exclusion keeps it quiet.
        approved_route = {**mine_route, "source_commit": self.git(mine, "rev-parse", "HEAD")}
        (mine / "greet.py").write_text("print('Hello again')\n", encoding="utf-8")
        self.assertEqual(self.line(approved_route), "")
        self.fix()
        self.assertEqual(self.line({**self.route, "cwd": str(self.base / "missing")}), "")

    def test_unversioned_route_runs_no_git(self):
        with patch_split(CAP, "_git", side_effect=AssertionError("git probed")):
            self.assertEqual(self.line({**self.route, "source_commit": "unversioned"}), "")


class PublicInlineFinishTest(InlineFinishFixture):
    def test_finish_without_registry_environment_or_existing_default(self):
        self.env.pop("AGENT_DISPATCH_JOBS", None)
        self.env["XDG_STATE_HOME"] = str(self.base / "empty-state")
        receipt = self.finish()
        self.assertEqual(receipt.returncode, 0, receipt.stderr + receipt.stdout)
        self.assertFalse((self.base / "empty-state/hearting/dispatch/jobs.log").exists())

    def test_finish_discovers_an_existing_default_registry(self):
        self.env.pop("AGENT_DISPATCH_JOBS", None)
        self.env["XDG_STATE_HOME"] = str(self.base / "default-state")
        registry = self.base / "default-state/hearting/dispatch/jobs.log"
        registry.parent.mkdir(parents=True)
        registry.write_text("field\tfield\tfield\tfield\tfield\troute_id=" + self.route["route_id"] + "\n")
        receipt = self.finish()
        self.assertNotEqual(receipt.returncode, 0)
        self.assertIn("finish-registered-route-ineligible", receipt.stderr)

    def test_loose_evidence_stays_in_place_and_replays(self):
        loose = self.cycle_dir / "artifacts/code_change.md"
        self.evidence.rename(loose)
        self.command[self.command.index("--evidence") + 1] = str(loose)
        receipt = self.finish()
        self.assertEqual(receipt.returncode, 0, receipt.stderr + receipt.stdout)
        self.assertTrue(loose.is_file())
        self.assertFalse((self.cycle_dir / "artifacts/plans/code_change.md").exists())
        replay = self.finish()
        self.assertEqual(replay.returncode, 0, replay.stderr + replay.stdout)

    def test_public_compose_start_finish_cli_flow_and_campaign_seal(self):
        receipt = self.finish()
        self.assertEqual(receipt.returncode, 0, receipt.stderr)
        self.assertEqual(json.loads(receipt.stdout)["schema"], "finish_receipt_v1")
        self.assertEqual(self.route.get("campaign_key"), "inline-finish-test")
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "sealed")

    def test_depth_zero_public_finish_resolves_all_supported_harness_sessions(self):
        # Independent fixtures preserve the one-shot finish state for each
        # caller identity across the supported runtimes.
        for harness in ("codex", "claude", "opencode"):
            with self.subTest(harness=harness):
                fixture = PublicInlineFinishTest("test_public_finish_seals_and_exact_replay_returns_one_receipt")
                fixture.setUp()
                try:
                    result = fixture.finish_as(harness, "inline-finish-" + harness)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["schema"], "finish_receipt_v1")
                finally:
                    fixture.tearDown()

    def test_unassigned_and_parent_cycle_direct_routes_finish(self):
        # f7 2026-10-16: a route composed with `--unassigned` or `--parent-cycle` names no
        # campaign key of its own, and finish refused it as finish-campaign-key-mismatch.
        for name, arguments in (("unassigned", ("--unassigned",)),
                                ("parent-cycle", ("--parent-cycle", self.cycle["cycle_id"]))):
            with self.subTest(selection=name):
                fixture = type("Fixture", (PublicInlineFinishTest,), {"CAMPAIGN_ARGUMENTS": arguments})(
                    self._testMethodName)
                if name == "unassigned":
                    fixture.setUp()
                else:
                    self._compose_child(fixture)
                try:
                    self.assertIsNone(fixture.route.get("campaign_key"))
                    first = fixture.finish()
                    self.assertEqual(first.returncode, 0, first.stderr)
                    self.assertEqual(json.loads(first.stdout)["schema"], "finish_receipt_v1")
                    record = artifact_producer.read_cycle_record(fixture.root, fixture.cycle["cycle_id"])
                    self.assertEqual(record["state"], "sealed")
                    replay = fixture.finish()
                    self.assertEqual(replay.returncode, 0, replay.stderr)
                    self.assertTrue(json.loads(replay.stdout)["replay"])
                finally:
                    if name == "unassigned":
                        fixture.tearDown()

    def _compose_child(self, fixture):
        """Compose and start `fixture`'s direct route in this repository, artifact root and registry."""
        fixture.repo, fixture.root, fixture.env = self.repo, self.root, self.env.copy()
        prompt = self.base / "child-task.md"
        prompt.write_text("Finish a direct route that joins its parent cycle.\n", encoding="utf-8")
        capability_route = [sys.executable, str(ROOT / "utilities/capability-route.py")]
        composed = subprocess.run([
            *capability_route, "compose", "--slug", "inline-finish-child", *fixture.CAMPAIGN_ARGUMENTS,
            "--shape", "direct", "--capability", self.CAPABILITY, "--capability-mode", self.CAPABILITY_MODE,
            "--intensity", "direct", "--cwd", str(self.repo), "--artifact-root", str(self.root),
            "--tracking", "tracked", "--prompt-file", str(prompt),
            "--spec-read", "fixture", "--drift-verdict", "within-spec", "--artifact-guard", "fixture",
            "--owner", "codex", "--parent-harness", "codex"],
            cwd=self.repo, env=os.environ.copy(), capture_output=True, text=True)
        self.assertEqual(composed.returncode, 0, composed.stderr)
        fixture.route_file = Path(json.loads(composed.stdout)["route_file"])
        fixture.route = json.loads(fixture.route_file.read_text(encoding="utf-8"))
        # Parent/child v1 manifest compatibility uses the same historical
        # seal as the surrounding fixture, rather than a fresh journal route.
        fixture.route.pop("artifact_storage_contract_version", None)
        fixture.route["route_hash"] = CAP.route_hash(fixture.route)
        fixture.route["route_id"] = "rt-" + fixture.route["route_hash"].split(":", 1)[1][:16]
        old_path = fixture.route_file
        fixture.route_file = old_path.with_name(fixture.route["route_id"] + ".json")
        fixture.route_file.write_text(json.dumps(fixture.route))
        if old_path != fixture.route_file:
            old_path.unlink()
        started = subprocess.run([*capability_route, "start", "--route", str(fixture.route_file),
                                  "--jobs", str(self.jobs)],
                                 cwd=self.repo, env=os.environ.copy(), capture_output=True, text=True)
        self.assertEqual(started.returncode, 0, started.stderr)
        fixture.cycle = artifact_producer.route_cycle_for(self.root, fixture.route)
        self.assertIsNotNone(fixture.cycle, started.stdout + started.stderr)
        evidence = artifact_producer.cycle_dir(
            self.root, fixture.cycle["campaign_id"], fixture.cycle["cycle_id"], fixture.cycle) / "artifacts/documents/evidence.md"
        evidence.parent.mkdir(parents=True)
        evidence.write_bytes(b"child terminal evidence\n")
        fixture.command = [*capability_route, "finish", "--route", str(fixture.route_file),
                           "--evidence", str(evidence), "--summary-file", str(self.summary)]

    def test_public_finish_seals_and_exact_replay_returns_one_receipt(self):
        first = self.finish()
        self.assertEqual(first.returncode, 0, first.stderr)
        receipt = json.loads(first.stdout)
        self.assertEqual(receipt["schema"], "finish_receipt_v1")
        # The route ran in the person's own folder, so no result-location line.
        self.assertNotIn("result:", first.stderr)
        self.assertFalse(receipt["replay"])
        record = artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])
        self.assertEqual(record["state"], "sealed")
        document = json.loads((self.cycle_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(document["schema_version"], 2)
        replay = self.finish()
        self.assertEqual(replay.returncode, 0, replay.stderr)
        replay_receipt = json.loads(replay.stdout)
        self.assertTrue(replay_receipt["replay"])
        self.assertEqual(replay_receipt["inline_finish_id"], receipt["inline_finish_id"])

    def test_claimed_evidence_drift_refuses_then_exact_bytes_resume(self):
        crashed = self.finish("after-claim")
        self.assertNotEqual(crashed.returncode, 0)
        self.evidence.write_bytes(b"changed evidence\n")
        drift = self.finish()
        self.assertNotEqual(drift.returncode, 0)
        self.assertIn("finish-evidence-drift", drift.stderr)
        self.evidence.write_bytes(b"exact terminal evidence\n")
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "sealed")

    def test_manifest_commit_crash_recovers_same_exact_finish(self):
        crashed = self.finish("after-manifest")
        self.assertNotEqual(crashed.returncode, 0)
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(json.loads(resumed.stdout)["replay"])
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "sealed")

    def test_continuation_close_recovery_preserves_finished_history_and_current_close(self):
        first = self.finish()
        self.assertEqual(first.returncode, 0, first.stderr)
        original = self.route
        original_slot = self.root / ".runtime/inline-finish/v1" / original["route_id"] / "finish.json"
        old_paths = [original_slot, self.route_file, CAP.outcome_path(self.route_file),
                     CAP.completion_dir(original["route_id"], jobs=self.jobs) / "inline.json"]
        old_bytes = {path: path.read_bytes() for path in old_paths}
        self.assertEqual(json.loads(old_bytes[original_slot])["state"], "finished")
        continuation = CAP.build_continuation_route(
            original, resume_from_node="inline", requested_boundary="inline",
            reason="inline-finish-recovery-fixture", artifact_root=self.root)
        path = CAP.canonical_route_path(self.root, continuation["route_id"])
        CAP.publish_continuation_route(continuation, original, path)
        bound = CAP.bind_continuation_cycle(self.root, original, continuation)
        self.assertTrue(bound["bound"], bound)
        self.route, self.route_file = continuation, path
        self.command[self.command.index("--route") + 1] = str(path)
        self.assertEqual(artifact_producer.route_cycle_for(self.root, continuation)["cycle_id"], self.cycle["cycle_id"])
        crashed = self.finish("after-close")
        self.assertNotEqual(crashed.returncode, 0)
        self.assertNotIn("finish-cycle-ambiguous", crashed.stderr)
        current_slot = self.root / ".runtime/inline-finish/v1" / continuation["route_id"] / "finish.json"
        current = json.loads(current_slot.read_bytes())
        self.assertEqual(current["state"], "route-closed")
        self.assertEqual(inline_finish.pending_for_cycle(self.root, self.cycle["cycle_id"]), current)
        current_paths = [path, CAP.outcome_path(path),
                         CAP.completion_dir(continuation["route_id"], jobs=self.jobs) / "inline.json"]
        current_bytes = {item: item.read_bytes() for item in current_paths}
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(json.loads(resumed.stdout)["replay"])
        self.assertEqual(inline_finish.pending_state(self.root, continuation["route_id"])["state"], "finished")
        self.assertIsNone(inline_finish.pending_for_cycle(self.root, self.cycle["cycle_id"]))
        self.assertEqual({item: item.read_bytes() for item in old_bytes}, old_bytes)
        self.assertEqual({item: item.read_bytes() for item in current_bytes}, current_bytes)
        replay = self.finish()
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)["inline_finish_id"], json.loads(resumed.stdout)["inline_finish_id"])

    def test_marker_write_crash_recovers_the_same_exact_finish(self):
        crashed = self.finish("after-marker-write")
        self.assertNotEqual(crashed.returncode, 0)
        marker = CAP.completion_dir(self.route["route_id"]) / "inline.json"
        self.assertTrue(marker.is_file())
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(json.loads(resumed.stdout)["replay"])

    def test_concurrent_same_intent_finishes_one_cycle_and_reuses_receipt(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _n: self.finish(), (1, 2)))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        receipts = [json.loads(result.stdout) for result in (first, second)]
        self.assertEqual(receipts[0]["inline_finish_id"], receipts[1]["inline_finish_id"])
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "sealed")

    def test_outcome_write_crash_recovers_exact_close(self):
        crashed = self.finish("after-close-write")
        self.assertNotEqual(crashed.returncode, 0)
        self.assertTrue(self.route_file.with_name(self.route_file.stem + ".outcome.json").is_file())
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(json.loads(resumed.stdout)["replay"])

    def test_index_applied_crash_recovers_exact_seal(self):
        crashed = self.finish("after-index")
        self.assertNotEqual(crashed.returncode, 0)
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(json.loads(resumed.stdout)["replay"])

    def test_finished_receipt_write_crash_replays_without_second_seal(self):
        crashed = self.finish("after-receipt")
        self.assertNotEqual(crashed.returncode, 0)
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        receipt = json.loads(resumed.stdout)
        self.assertTrue(receipt["replay"])
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "sealed")

    def test_summary_or_evidence_path_change_conflicts_with_claim(self):
        self.assertNotEqual(self.finish("after-claim").returncode, 0)
        self.summary.write_text("different summary\n", encoding="utf-8")
        changed_summary = self.finish()
        self.assertNotEqual(changed_summary.returncode, 0)
        self.assertIn("finish-intent-conflict", changed_summary.stderr)
        alternate = self.cycle_dir / "artifacts/documents/alternate.md"
        alternate.write_bytes(self.evidence.read_bytes())
        index = self.command.index("--evidence") + 1
        old = self.command[index]
        self.command[index] = str(alternate)
        changed_path = self.finish()
        self.command[index] = old
        self.assertNotEqual(changed_path.returncode, 0)
        self.assertIn("finish-intent-conflict", changed_path.stderr)

    def test_ambiguous_cross_harness_session_is_refused_before_intent(self):
        env = self.env.copy()
        env.pop("AGENT_DISPATCH_CALLER_HARNESS", None)
        env.pop("AGENT_DISPATCH_CURRENT_HARNESS", None)
        env["CLAUDE_CODE_SESSION_ID"] = "competing-session"
        refused = subprocess.run(self.command, cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-caller-harness-ambiguous", refused.stderr)
        self.assertFalse((self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").exists())

    def test_finished_replay_rechecks_marker_evidence_binding(self):
        first = self.finish()
        self.assertEqual(first.returncode, 0, first.stderr)
        marker_file = CAP.completion_dir(self.route["route_id"]) / "inline.json"
        marker = json.loads(marker_file.read_text(encoding="utf-8"))
        marker["evidence"]["sha256"] = "0" * 64
        marker_file.write_text(json.dumps(marker, sort_keys=True), encoding="utf-8")
        replay = self.finish()
        self.assertNotEqual(replay.returncode, 0)
        self.assertIn("finish-marker-evidence-mismatch", replay.stderr)

    def test_finished_replay_refuses_missing_outcome_or_manifest(self):
        first = self.finish()
        self.assertEqual(first.returncode, 0, first.stderr)
        outcome = self.route_file.with_name(self.route_file.stem + ".outcome.json")
        original = outcome.read_bytes()
        outcome.unlink()
        missing_outcome = self.finish()
        self.assertNotEqual(missing_outcome.returncode, 0)
        self.assertIn("finish-outcome-missing-or-corrupt", missing_outcome.stderr)
        outcome.write_bytes(original)
        manifest = self.cycle_dir / "manifest.json"
        manifest.unlink()
        missing_manifest = self.finish()
        self.assertNotEqual(missing_manifest.returncode, 0)
        self.assertIn("already-sealed-mismatch", missing_manifest.stderr)

    def test_closed_and_sealed_replay_refuse_changed_prior_step(self):
        self.assertNotEqual(self.finish("after-close").returncode, 0)
        outcome = self.route_file.with_name(self.route_file.stem + ".outcome.json")
        row = json.loads(outcome.read_text(encoding="utf-8"))
        row["summary_digest"] = "0" * 64
        outcome.write_text(json.dumps(row), encoding="utf-8")
        closed_drift = self.finish()
        self.assertNotEqual(closed_drift.returncode, 0)
        self.assertIn("finish-outcome-drift", closed_drift.stderr)
        self.assertEqual(artifact_producer.read_cycle_record(self.root, self.cycle["cycle_id"])["state"], "open")

    def test_finished_replay_refuses_missing_exact_index(self):
        first = self.finish()
        self.assertEqual(first.returncode, 0, first.stderr)
        index = self.root / ".runtime/artifact-admission/v1/index.json"
        self.assertTrue(index.is_file())
        index.unlink()
        replay = self.finish()
        self.assertNotEqual(replay.returncode, 0)
        self.assertIn("already-sealed-mismatch", replay.stderr)

    def test_registered_route_is_refused_before_intent(self):
        metadata = "route_id=" + self.route["route_id"]
        self.jobs.write_text("field\tfield\tfield\tfield\tfield\t" + metadata + "\n", encoding="utf-8")
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-registered-route-ineligible", refused.stderr)
        self.assertFalse((self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").exists())

    def test_registered_caller_is_refused_before_intent(self):
        env = self.env.copy()
        env["AGENT_DISPATCH_ATTEMPT_ID"] = unique_attempt_id("att-" + "a"*48)
        refused = subprocess.run(self.command, cwd=self.repo, env=env,
                                 capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-registered-caller-ineligible", refused.stderr)

    def test_closed_route_still_refuses_before_finish_intent(self):
        outcome = self.route_file.with_name(self.route_file.stem + ".outcome.json")
        outcome.write_text("{}\n", encoding="utf-8")
        closed = self.finish()
        self.assertNotEqual(closed.returncode, 0)
        self.assertIn("finish-route-already-closed", closed.stderr)
        self.assertFalse((self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").exists())

    PR_URL = "https://github.com/example/repo/pull/1255"

    def _git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def _review_fix(self, text):
        (self.repo / "README.md").write_text(text, encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-qm", text.strip())
        return self._git("rev-parse", "HEAD")

    def _finished_with_pr(self, finish=None):
        self.command[self.command.index("--evidence") + 1] = self.PR_URL
        first = (finish or self.finish)()
        self.assertEqual(first.returncode, 0, first.stderr)
        return json.loads(first.stdout)

    def _slot(self):
        return self.root / ".runtime/inline-finish/v1" / self.route["route_id"]

    def test_the_receipt_says_how_code_work_stands_to_the_shared_spec(self):
        reference = self.root / "shared/spec/ref_1/reference.json"
        reference.parent.mkdir(parents=True)
        reference.write_text("{}\n", encoding="utf-8")
        self._review_fix("the work\n")
        self.assertTrue(self._finished_with_pr()["spec"].startswith("Spec: not confirmed"))
        # A later turn of the same route does not repeat that; what its summary says about the spec is carried.
        for text, spec in (("Fixed the review's point.\n", None),
                           ("- spec-significance: within-spec\n", 'Spec: not changed — the worker\'s words: "within-spec"')):
            self._review_fix(text)
            self.summary.write_text(text, encoding="utf-8")
            updated = self.finish()
            self.assertEqual(updated.returncode, 0, updated.stderr)
            self.assertEqual(json.loads(updated.stdout).get("spec"), spec)

    def test_review_fixes_on_the_finished_pr_branch_update_the_recorded_commit(self):
        # P10/HOOK2/P11/P4: the route was finished with the PR as evidence, review asked for fixes, the
        # fixes went to the same PR branch, and the same finish with the new head was refused.
        receipt = self._finished_with_pr()
        finished_at = receipt["commit"]
        state_before = json.loads((self._slot() / "finish.json").read_text(encoding="utf-8"))
        outcome_before = CAP.outcome_path(self.route_file).read_bytes()
        manifest_before = (self.cycle_dir / "manifest.json").read_bytes()
        fixed = self._review_fix("review fix\n")
        self.summary.write_text("Finished the inline route, with the review fixes.\n", encoding="utf-8")
        updated = self.finish()
        self.assertEqual(updated.returncode, 0, updated.stderr)
        result = json.loads(updated.stdout)
        self.assertEqual(result["commit"], fixed)
        self.assertEqual(result["inline_finish_id"], receipt["inline_finish_id"])
        self.assertEqual([row["commit"] for row in result["updates"]], [fixed])
        self.assertEqual(result["updates"][0]["previous_commit"], finished_at)
        # The finish itself stays as it was: its intent, receipt, close and seal.
        state = json.loads((self._slot() / "finish.json").read_text(encoding="utf-8"))
        for key in ("inline_finish_id", "intent", "receipt", "outcome_digest", "manifest_digest", "state"):
            self.assertEqual(state[key], state_before[key], key)
        self.assertEqual(CAP.outcome_path(self.route_file).read_bytes(), outcome_before)
        self.assertEqual((self.cycle_dir / "manifest.json").read_bytes(), manifest_before)
        update = state["updates"][0]
        self.assertEqual(update["session"], "inline-finish-test-session")
        self.assertEqual(update["summary_sha256"], inline_finish._digest(self.summary.read_bytes()))
        self.assertEqual(update["previous_summary_sha256"], state["intent"]["summary_sha256"])
        self.assertEqual((self._slot() / update["summary_file"]).read_bytes(), self.summary.read_bytes())
        # Asked again it replays what it recorded now, and a second round of fixes updates it again.
        replay = self.finish()
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)["commit"], fixed)
        self.assertEqual(len(json.loads((self._slot() / "finish.json").read_text())["updates"]), 1)
        again = self._review_fix("second review fix\n")
        second = self.finish()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual([row["commit"] for row in json.loads(second.stdout)["updates"]], [fixed, again])
        status = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "status",
                                 str(self.route_file)], cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(status.returncode, 0, status.stderr)
        row = json.loads(status.stdout)[0]
        self.assertEqual(row["head_commit"], again)
        self.assertEqual([item["commit"] for item in row["finish_updates"]], [fixed, again])
        self.assertEqual(json.loads(CAP.outcome_path(self.route_file).read_text())["head_commit"], finished_at)

    def test_a_finished_route_refuses_what_is_not_a_fast_forward_of_its_own_result(self):
        self._finished_with_pr()
        slot = self._slot() / "finish.json"
        outcome = CAP.outcome_path(self.route_file)
        held = (slot.read_bytes(), outcome.read_bytes())
        branch = self._git("symbolic-ref", "--short", "HEAD")
        finished_at = self._git("rev-parse", "HEAD")

        def refused(why, run=None):
            result = (run or self.finish)()
            self.assertNotEqual(result.returncode, 0, why)
            self.assertIn("finish-intent-conflict", result.stderr, why)
            self.assertEqual((slot.read_bytes(), outcome.read_bytes()), held, why)

        # Rebased or rewritten after the finish: shares the route's history, does not descend from it.
        self._git("checkout", "-q", "-b", "sibling", finished_at + "~1")
        sibling = self._review_fix("a sibling of the finished result\n")
        self._git("checkout", "-q", branch)
        self.command.extend(["--commit", sibling])
        refused("a head that does not descend from the finished result")
        self.command[-1] = self._review_fix("review fix\n")
        self.command[self.command.index("--evidence") + 1] = self.PR_URL.replace("1255", "1256")
        refused("another PR as evidence")
        self.command[self.command.index("--evidence") + 1] = self.PR_URL
        # Another session, of any runtime, does not move this session's finished route.
        refused("another session", lambda: self.finish_as("claude", "another-session"))
        updated = self.finish()
        self.assertEqual(updated.returncode, 0, updated.stderr)
        held = (slot.read_bytes(), outcome.read_bytes())
        self.command[-1] = finished_at
        refused("the head rewound to the finished commit")

    def test_each_runtime_updates_its_own_finished_route(self):
        for harness in ("codex", "claude", "opencode"):
            with self.subTest(harness=harness):
                fixture = PublicInlineFinishTest("test_review_fixes_on_the_finished_pr_branch_update_the_recorded_commit")
                fixture.setUp()
                try:
                    session = "inline-finish-" + harness
                    fixture._finished_with_pr(lambda: fixture.finish_as(harness, session))
                    fixed = fixture._review_fix("review fix\n")
                    other = "claude" if harness != "claude" else "opencode"
                    foreign = fixture.finish_as(other, "inline-finish-" + other)
                    self.assertNotEqual(foreign.returncode, 0)
                    self.assertIn("finish-intent-conflict", foreign.stderr)
                    updated = fixture.finish_as(harness, session)
                    self.assertEqual(updated.returncode, 0, updated.stderr)
                    self.assertEqual(json.loads(updated.stdout)["commit"], fixed)
                finally:
                    fixture.tearDown()

    def test_active_review_lease_is_refused_before_intent(self):
        lease_path = artifact_producer._review_lease_path(self.root, self.cycle["cycle_id"], "att-review")
        lease_path.parent.mkdir(parents=True, exist_ok=True)
        # A holder that cannot be observed still blocks the write, but it is reported as unobservable.
        lease_path.write_text("{}\n", encoding="utf-8")
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-review-lease-unobservable", refused.stderr)
        self.assertNotIn("finish-active-review-lease", refused.stderr)
        self.assertFalse((self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").exists())
        # A holder observed running (this process: exact pid, start and group) is reported live.
        now = time.time()
        lease_path.write_text(json.dumps({
            "deadline": artifact_producer._rfc3339(now + 300), "released_at": None, "pid": os.getpid(),
            "pid_start": artifact_producer.process_start_ticks(os.getpid()),
            "pgid": os.getpgid(os.getpid())}), encoding="utf-8")
        live = self.finish()
        self.assertNotEqual(live.returncode, 0)
        self.assertIn("finish-active-review-lease", live.stderr)
        lease_path.unlink()
        resumed = self.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)

    def test_symlink_evidence_is_refused_before_intent(self):
        outside = self.base / "outside.md"
        outside.write_text("outside evidence\n", encoding="utf-8")
        original = self.cycle_dir / "artifacts/documents/evidence-original.md"
        self.evidence.rename(original)
        self.evidence.symlink_to(outside)
        refused = self.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse((self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").exists())


if __name__ == "__main__":
    unittest.main()
