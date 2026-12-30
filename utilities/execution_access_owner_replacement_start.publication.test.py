#!/usr/bin/env python3
"""Which publication rules a replacement owner gets, through real, isolated wrappers.

A dead owner whose worktree moved to another branch, continuation routes, and
starts that name another route's dead owner. Split from
execution_access_owner_replacement_start.test.py, which keeps the shared helpers,
so the two run on separate CI shards. Substitutions are the same as there.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

import route_identity
from owner_route_binding import current_owner_route
from work_start import capture_request_context

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


REPLACEMENT = load_module("owner_grant_replacement_start",
                          HERE / "execution_access_owner_replacement_start.test.py")


class OwnerGrantReplacementStartTest(REPLACEMENT.OwnerGrantReplacementFixture):
    # rt-65ac8ab53e797dd8: a worker moved the route's worktree to another branch at the same
    # commit, the owner died with the host, and every `start --route` was refused because the
    # launcher named the branch checked out now in the publication rules.
    def _dead_owner_on_a_moved_branch(self, adapter, *, start="task-route", moves_route=False):
        import dispatch_replacement as replacement

        def git(*args):
            subprocess.run(["git", "-C", str(self.worktree), *args], check=True)
        bare = self.root / "origin.git"
        if not bare.exists():
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            git("remote", "add", "origin", str(bare))
        git("checkout", "-q", "-B", start)
        output_dir = self.artifacts / "campaigns" / "fixture" / "cycle" / "artifacts"
        output_dir.mkdir(parents=True, exist_ok=True)
        self.env["AGENT_ARTIFACT_OUTPUT_DIR"] = str(output_dir)
        self.env["CLAUDE_SESSION_ID"] = "fixture-parent-session"
        self.worker.write_text(
            "import os,pathlib,sys,time\n"
            "marker=pathlib.Path(sys.argv[1]); release=pathlib.Path(sys.argv[2])\n"
            "import json\n"
            "pathlib.Path(sys.argv[1] + '.ctx').write_text("
            "os.environ.get('AGENT_OWNER_RUNTIME_PERMISSION_CONTEXT', ''))\n"
            "pathlib.Path(sys.argv[1] + '.env').write_text(json.dumps(dict(os.environ)))\n"
            "marker.write_text(str(os.getpid()))\n"
            "while not release.exists(): time.sleep(.01)\n")
        route = self.route(adapter, child_adapter=adapter)
        if moves_route:
            # A composed route keeps its request, and a moved owner's replacement works from it.
            with mock.patch.dict(os.environ, self.env, clear=True):
                record = dict(route[1], work_request=capture_request_context(
                    {"text": "fixture request", "owner_harness": adapter}, route[1]))
            record["route_hash"] = route_identity.route_hash(record)
            record["route_id"] = route_identity.route_id_from_hash(record["route_hash"])
            route = (route[0].with_name(record["route_id"] + ".json"), record)
            route[0].write_text(json.dumps(record))
        request = self.request(adapter + "-moved-branch")
        origin = unique_attempt_id(
            "att-" + hashlib.sha256((adapter + start).encode()).hexdigest()[:32])
        status, output = self.start(adapter, origin, request, route=route, capture_native=True)
        self.assertEqual(status, 0, output)
        if moves_route:
            # The live owner compiles a continuation and starts a stage of it: that is its move.
            owner_env = json.loads((self.root / (origin + ".started.env")).read_text())
            route = self._continuation(route, env=owner_env)
            stage = unique_attempt_id("att-" + hashlib.sha256((adapter + "-stage").encode()).hexdigest()[:32])
            with mock.patch.dict(self.env):
                del self.env["AGENT_ARTIFACT_OUTPUT_DIR"]  # the owner's publication folder, not a stage's cycle
                status, output = self.start(
                    adapter, stage, request, route=route, owner=origin, parent_adapter=adapter)
            self.assertEqual(status, 0, output)
            self._die(stage)
        self._die(origin)
        git("checkout", "-q", "-B", "task-moved")

        def resume(attempt, launches):
            def launch(command, *, env=None, **_kwargs):
                def option(name):
                    return command[command.index(name) + 1]
                launch_env = {**(env or {}), "AGENT_ARTIFACT_OUTPUT_DIR": str(output_dir)}
                result, text = self.start(
                    adapter, option("--attempt-id"), request, route=route,
                    automatic_retry_of=option("--automatic-retry-of"),
                    prompt_file=Path(option("--prompt-file")), runtime_env=launch_env,
                    slug=option("--slug"), capture_native=True)
                launches.append((option("--attempt-id"), result, text))
                return subprocess.CompletedProcess(command, result, text, "")
            with mock.patch.dict(os.environ, dict(self.env), clear=True):
                with mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None):
                    with mock.patch.object(replacement, "_reuse_snapshot", return_value={
                            "completed": [], "cycle_id": "cyc-fixture",
                            "producer_id": "prod-fixture", "gate_releases": []}):
                        return replacement.advance(self.jobs, attempt, run=launch, resume_capacity=True)
        return origin, route, resume

    def _continuation(self, route, *, env=None):
        """The route the official continuation command makes from ``route``'s first node on."""
        path, record = route
        done = subprocess.run(
            [sys.executable, str(ROOT / "utilities/capability-route.py"), "continuation",
             "--source-route", str(path), "--resume-from-node", record["nodes"][0]["id"],
             "--requested-boundary", record["nodes"][-1]["id"], "--reason", "fixture continuation"],
            cwd=self.worktree, env=env or self.env, text=True, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        made = next(line.split("=", 1)[1] for line in done.stderr.splitlines() if line.startswith("route_file="))
        return Path(made), json.loads(Path(made).read_text())

    def _turn_publications(self, adapter, attempt, route):
        """The publication rules this attempt's next supervised turn runs with."""
        from types import SimpleNamespace
        import dispatch_replacement as replacement
        supervisor = load_module("moved_branch_session_supervisor",
                                 ROOT / "utilities/claude-session-supervisor.py")
        turn = SimpleNamespace(runtime_harness=adapter, parent_attempt_id=attempt,
                               worktree=str(self.worktree), allowed_tool=[], permission_mode="")
        env = dict(self.env, AGENT_OWNER_ROUTE_FILE=str(route[0]), AGENT_OWNER_RUNTIME_PERMISSION_CONTEXT=(
            self.root / (attempt + ".started.ctx")).read_text())
        with mock.patch.dict(os.environ, env, clear=True):
            supervisor.refresh_owner_runtime_permissions(turn)
            if adapter == "claude":
                return self._publications({"claude": {"allowed_tools": turn.allowed_tool}})
            return self._publications(replacement._applied_permissions(SimpleNamespace(
                opencode_config_content=os.environ["OPENCODE_CONFIG_CONTENT"], worktree=str(self.worktree))))

    @staticmethod
    def _publications(applied):
        rules = [rule[len("Bash("):-1] for rule in (applied.get("claude") or {}).get("allowed_tools", ())]
        rules += list(((applied.get("opencode_permission") or {}).get("bash")) or {})
        return sorted(rule for rule in rules if rule.startswith(("git push", "gh pr")))

    def test_a_dead_owner_is_replaced_after_its_worktree_moved_to_another_branch(self):
        import dispatch_replacement as replacement
        for adapter in ("claude", "codex", "opencode"):
            with self.subTest(adapter=adapter):
                origin, route, resume = self._dead_owner_on_a_moved_branch(adapter)
                refused = []
                if adapter != "codex":  # a Codex seal is a sandbox grant and names no branch
                    # A launcher that reads only the checked-out branch is refused, every time.
                    with mock.patch.object(replacement, "sealed_publish_branch", return_value=None):
                        resume(origin, refused)
                    self.assertNotEqual(refused[0][1], 0, refused)
                    self.assertIn("replacement-input-tuple-mismatch", refused[0][2])
                    self.assertIn("axis=adapter-permission", refused[0][2])
                launches = []
                result = resume(origin, launches)
                self.assertEqual([status for _, status, _ in launches], [0], (result, launches))
                replaced = result["attempt_id"]
                # The refused candidate is resealed and started, not replayed or doubled.
                self.assertEqual({attempt for attempt, *_ in refused + launches}, {replaced})
                before, after = map(self._sealed_permissions, (origin, replaced))
                for key in ("claude", "opencode_permission", "commit_policy", "nested_headless_network"):
                    self.assertEqual(after.get(key), before.get(key), key)
                if adapter == "codex":
                    continue
                published = self._publications(after)
                self.assertIn("git push origin HEAD:refs/heads/task-route", published)
                self.assertFalse([rule for rule in published if "task-moved" in rule])
                # Each later turn of the replacement keeps the same rules.
                self.assertEqual(self._turn_publications(adapter, replaced, route), published)

    def test_a_replacement_owner_gains_no_publication_its_predecessor_never_had(self):
        for adapter in ("claude", "opencode"):
            with self.subTest(adapter=adapter):
                origin, route, resume = self._dead_owner_on_a_moved_branch(adapter, start="main")
                self.assertEqual(self._publications(self._sealed_permissions(origin)), [])
                launches = []
                result = resume(origin, launches)
                self.assertEqual([status for _, status, _ in launches], [0], (result, launches))
                self.assertEqual(self._publications(self._sealed_permissions(result["attempt_id"])), [])
                self.assertEqual(self._turn_publications(adapter, result["attempt_id"], route), [])

    def test_naming_another_routes_dead_owner_gives_no_publication_to_its_branch(self):
        # `--automatic-retry-of` is an ordinary launcher argument, so an owner of another route
        # can name any dead owner. Its rules stay on its own branch.
        first = self.worktree
        for adapter in ("claude", "opencode"):
            with self.subTest(adapter=adapter):
                self.worktree = first
                origin, _route, _resume = self._dead_owner_on_a_moved_branch(adapter, start="other-task")
                self.assertIn("git push origin HEAD:refs/heads/other-task",
                              self._publications(self._sealed_permissions(origin)))
                self.worktree = self.root / (adapter + "-second-worktree")
                subprocess.run(["git", "-C", str(first), "worktree", "add", "-q", "-B", "my-task-" + adapter,
                                str(self.worktree)], check=True)
                route = self.route(adapter)
                forged = unique_attempt_id("att-" + hashlib.sha256(("forged-" + adapter).encode()).hexdigest()[:32])
                status, output = self.start(adapter, forged, self.request(forged), route=route,
                                            automatic_retry_of=origin, capture_native=True)
                self.assertEqual(status, 0, output)
                published = self._publications(self._sealed_permissions(forged))
                self.assertIn("git push origin HEAD:refs/heads/my-task-" + adapter, published)
                self.assertFalse([rule for rule in published if "other-task" in rule])
                self.assertEqual(self._turn_publications(adapter, forged, route), published)

    def test_a_continuation_route_its_dead_owner_never_moved_to_gives_no_publication(self):
        # Anyone in the worktree can compile a continuation of another owner's route. That route
        # names the dead owner's route as its ancestor, but the owner never worked on it.
        for adapter in ("claude", "opencode"):
            with self.subTest(adapter=adapter):
                origin, route, _resume = self._dead_owner_on_a_moved_branch(adapter, start="other-task")
                claimed = self._continuation(route)
                self.assertEqual(claimed[1]["source_route_id"], route[1]["route_id"])
                current, _status = current_owner_route(self.jobs, owner_attempt_id=origin)
                self.assertEqual(current.route_id, route[1]["route_id"])
                forged = unique_attempt_id("att-" + hashlib.sha256(("claimed-" + adapter).encode()).hexdigest()[:32])
                status, output = self.start(adapter, forged, self.request(forged), route=claimed,
                                            automatic_retry_of=origin, capture_native=True)
                self.assertEqual(status, 0, output)
                published = self._publications(self._sealed_permissions(forged))
                self.assertIn("git push origin HEAD:refs/heads/task-moved", published)
                self.assertFalse([rule for rule in published if "other-task" in rule])
                self.assertEqual(self._turn_publications(adapter, forged, claimed), published)

    def test_an_owner_that_moved_to_a_continuation_route_is_replaced_with_its_branch(self):
        for adapter in ("claude", "opencode"):
            with self.subTest(adapter=adapter):
                origin, route, resume = self._dead_owner_on_a_moved_branch(adapter, moves_route=True)
                self.assertNotEqual(self.row(origin)[1]["owner_route_id"], route[1]["route_id"])
                launches = []
                result = resume(origin, launches)
                self.assertEqual([status for _, status, _ in launches], [0], (result, launches))
                replaced = result["attempt_id"]
                self.assertEqual(self.row(replaced)[1]["owner_route_id"], route[1]["route_id"])
                before, after = map(self._sealed_permissions, (origin, replaced))
                for key in ("claude", "opencode_permission"):
                    self.assertEqual(after.get(key), before.get(key), key)
                published = self._publications(after)
                self.assertIn("git push origin HEAD:refs/heads/task-route", published)
                self.assertEqual(self._turn_publications(adapter, replaced, route), published)

    def test_naming_another_routes_dead_claude_owner_carries_none_of_its_allow_list(self):
        # The release moved since that owner was sealed, which is when a list is carried at all.
        fixture = self._release_move_lineage(dies=True)
        first, origin = self.worktree, fixture["origin"]
        self.worktree = self.root / "second-worktree"
        subprocess.run(["git", "-C", str(first), "worktree", "add", "-q", "-b", "my-task",
                        str(self.worktree)], check=True)
        self.env["AGENT_HOME"] = str(fixture["vb"])
        forged = unique_attempt_id("att-" + hashlib.sha256(b"carried-foreign").hexdigest()[:32])
        with fixture["on_release"](fixture["vb"]):
            status, output = self.start("claude", forged, self.request(forged), route=self.route("claude"),
                                        automatic_retry_of=origin, capture_native=True)
        self.assertEqual(status, 0, output)
        rules = self._sealed_permissions(forged)["claude"]["allowed_tools"]
        self.assertEqual([rule for rule in rules if str(first) + "/" in rule], [])
        self.assertTrue([rule for rule in rules if rule.startswith("Edit(") and str(self.worktree) in rule], rules)
        self.assertIn("Bash(git push origin HEAD:refs/heads/my-task)", rules)
        context = json.loads((self.root / (forged + ".started.ctx")).read_text())
        self.assertNotIn("carried_allowed_tools", context)


if __name__ == "__main__":
    unittest.main()
