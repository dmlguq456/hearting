#!/usr/bin/env python3
"""The first leg of a framed route: its worktree, preparation failures, the failure table and what
a repeated start answers. The shared setup is in framed_start_fixture.py."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import copy
import io
import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from framed_start_fixture import (  # noqa: E402,F401
    CODE_STAGED, DIRECT, P, patch_split, R, ROUTE_LABELS, RP, SourceRepoStartBase, StartBase, T, W,
)


class LegWorktreeTest(StartBase):
    """A source-changing leg runs in its own worktree, prepared from the frame's checkout."""

    def test_an_existing_linked_worktree_is_used_for_validation_launch_and_replay(self):
        repo = self.root.parent / "source"
        worktree = self.root.parent / "source-wt" / "chosen folder"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "chosen", str(worktree)], check=True)
        dirty = worktree / "uncommitted.py"
        dirty.write_text("pending source\n", encoding="utf-8")
        chosen = {**CODE_STAGED, "cwd": str(worktree)}
        self.set_briefs(chosen, chosen)
        self.set_interview({"legs": [chosen]})
        probed = []

        def readiness(frame_route, jobs):
            probed.append(frame_route["cwd"])
            return {"tuples": [{**T.nested(parent, child), "checked_worktree": frame_route["cwd"]}
                               for parent in ("claude", "codex", "opencode")
                               for child in ("claude", "codex", "opencode")],
                    "candidates": T.registered_headless()["candidates"]}

        with mock.patch.object(R, "proposal_readiness", side_effect=readiness):
            result = self.settle()
            replay = self.settle()
        self.assertTrue(result["owner_started"], result)
        self.assertTrue(probed)
        self.assertEqual(set(probed), {str(worktree)})
        (leg_path,) = self.leg_routes()
        leg = json.loads(leg_path.read_text(encoding="utf-8"))
        self.assertEqual(leg["cwd"], str(worktree))
        self.assertEqual(R.verify_route(copy.deepcopy(leg), worktree)["cwd"], str(worktree))
        self.assertEqual(replay["route_id"], leg["route_id"])
        self.assertEqual(len(self.leg_calls), 1)
        command = self.leg_calls[0]
        self.assertEqual(Path(command[command.index("--route-evidence") + 1]), leg_path)
        self.assertEqual({row["checked_worktree"] for row in leg["dispatch_evidence"]["tuples"]}, {str(worktree)})
        self.assertEqual(dirty.read_text(encoding="utf-8"), "pending source\n")
        self.assertEqual(self.record()["decision"]["proposal"]["legs"][0]["cwd"], str(worktree))

    def start_leg_in_a_detached_worktree(self, leg_choice):
        repo = self.root.parent / "source"
        worktree = self.root.parent / "source-wt" / "exp-run"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(worktree)], check=True)
        chosen = {**leg_choice, "cwd": str(worktree)}
        self.set_briefs(chosen, chosen)
        self.set_interview({"legs": [chosen]})

        def readiness(frame_route, jobs):
            return {"tuples": [{**T.nested(parent, child), "checked_worktree": frame_route["cwd"]}
                               for parent in ("claude", "codex", "opencode")
                               for child in ("claude", "codex", "opencode")],
                    "candidates": T.registered_headless()["candidates"]}

        with mock.patch.object(R, "proposal_readiness", side_effect=readiness):
            result = self.settle()
        self.assertTrue(self.leg_routes(), result)
        (leg_path,) = self.leg_routes()
        self.assertEqual(json.loads(leg_path.read_text(encoding="utf-8"))["cwd"], str(worktree))
        branch = subprocess.run(["git", "-C", str(worktree), "branch", "--show-current"],
                                check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(branch, "exp-run")

    def test_a_source_leg_in_a_detached_linked_worktree_starts_on_a_new_branch(self):
        self.start_leg_in_a_detached_worktree(CODE_STAGED)

    def test_a_no_source_leg_in_a_detached_linked_worktree_starts_on_a_new_branch(self):
        self.start_leg_in_a_detached_worktree(
            {"capability": "autopilot-research", "mode": "technology", "shape": "direct", "why": "a lookup"})

    def test_a_later_leg_uses_its_own_folder_and_relative_paths_use_the_original_frame(self):
        one, two = self.root.parent / "one", self.root.parent / "two"
        one.mkdir()
        two.mkdir()
        relative = os.path.relpath(two, self.route["cwd"])
        first, second = {**DIRECT, "cwd": str(one)}, {**DIRECT, "cwd": relative}
        self.set_briefs([first, second], [first, second])
        self.set_interview({"legs": [first, second]})
        self.assertEqual(self.settle()["state"], "inline")
        (first_path,) = self.leg_routes()
        first_route = json.loads(first_path.read_text(encoding="utf-8"))
        cycle = self.finish_leg(first_route, first_path)
        projected = RP.project_next_leg(first_route, cycle)
        argv = shlex.split(projected["compose_command"])
        self.assertEqual(argv[argv.index("--cwd") + 1], str(two))
        result = W.start_work(first_route, first_path, self.jobs, run=self.fake_run)
        second_route = json.loads(Path(result["route_file"]).read_text(encoding="utf-8"))
        self.assertEqual(second_route["cwd"], str(two))
        self.assertEqual(second_route["route_plan"]["index"], 1)

    def test_the_first_source_changing_leg_is_sealed_in_the_prepared_worktree_with_its_own_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp) / "repo-wt" / "framed"
            subprocess.run(["git", "init", "-q", str(worktree)], check=True)
            probed = []

            def readiness(frame_route, jobs):
                probed.append(frame_route["cwd"])
                row = {**T.nested("claude", "codex"), "checked_worktree": str(Path(frame_route["cwd"]).resolve())}
                return {"tuples": [row], "candidates": T.registered_headless()["candidates"]}
            prepared = {"state": "created", "path": str(worktree), "cwd": str(worktree), "branch": "framed",
                        "base": "origin/main"}
            self.set_briefs(CODE_STAGED, CODE_STAGED)
            self.set_interview({"legs": [CODE_STAGED]})
            with mock.patch.object(R, "proposal_readiness", side_effect=readiness), \
                    mock.patch.object(R, "_isolates_worktree", return_value=True), \
                    mock.patch.object(R, "prepare_isolated_worktree", return_value=prepared) as prepare:
                result = self.settle()
            self.assertTrue(result["owner_started"], result)
            (leg_path,) = self.leg_routes()
            leg = json.loads(leg_path.read_text(encoding="utf-8"))
            self.assertEqual(leg["cwd"], str(worktree))
            prepare.assert_called_once_with(
                self.route["cwd"], self.route["slug"], artifact_root=self.route["artifact_root"],
                preparation_key=R._route_plan_preparation_key(
                    RP.read_route_plan(f"{self.record_path()}#0", self.root)), explicitly_approved=False)
            self.assertIn(str(worktree), probed)                 # the worktree was probed, not the frame's checkout


class FirstLegPreparationFailureRetryTest(SourceRepoStartBase):
    """Preparation failures cross the real framed decision/first-leg boundary and retry in place."""

    def fail_then_retry(self, failure):
        before = self.primary_fingerprint()
        initial_attempts, initial_routes = len(self.registry_rows()), len(self.leg_routes())
        real = R._worktree_git
        injected = {"done": False}

        def fail_once(cwd, *args):
            is_target = (failure == "fetch" and args[:1] == ("fetch",)
                         or failure == "add" and args[:2] == ("worktree", "add"))
            if is_target and not injected["done"]:
                injected["done"] = True
                return subprocess.CompletedProcess(["git", *args], 128, "", f"injected {failure} failure")
            return real(cwd, *args)

        with patch_split(R, "_worktree_git", side_effect=fail_once):
            failed = self.settle()
        self.assertTrue(injected["done"])
        self.assertEqual(failed["reason"], "first-leg-preparation-failed", failed)
        self.assertEqual(self.primary_fingerprint(), before)
        self.assertEqual((len(self.leg_routes()), len(self.registry_rows()), len(self.leg_calls)),
                         (initial_routes, initial_attempts, 0))
        # The frame's own earlier probe remains in the primary; the failed source start adds no
        # first-leg probe there and no execution route can consume that evidence.
        self.assertEqual(self.probe_cwds, [str(self.primary.resolve())])
        decision = copy.deepcopy(self.record()["decision"])
        self.assertNotIn("snapshot", self.record().get("first_leg", {}))

        with mock.patch.object(W, "_recorded_interview", side_effect=AssertionError("same start re-interviewed")):
            retried = self.settle()
        self.assertTrue(retried["owner_started"], retried)
        self.assertEqual(self.record()["decision"], decision)
        self.assertEqual(self.primary_fingerprint(), before)
        self.assertEqual((len(self.leg_routes()), len(self.registry_rows()), len(self.leg_calls)),
                         (initial_routes + 1, initial_attempts + 1, 1))
        route_path, = self.leg_routes()
        route = json.loads(route_path.read_text(encoding="utf-8"))
        expected = self.primary.parent / "repo-wt" / self.route["slug"]
        self.assertEqual(route["cwd"], str(expected.resolve()))
        self.assertEqual(self.probe_cwds, [str(self.primary.resolve()), route["cwd"]])
        self.assertEqual({row["checked_worktree"] for row in route["dispatch_evidence"]["tuples"]},
                         {route["cwd"]})
        git = lambda *args: subprocess.run(
            ["git", "-C", route["cwd"], *args], check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(git("rev-parse", "HEAD"), self.remote_sha)
        records = list((self.root / ".runtime" / "worktree-preparation").glob("*.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text(encoding="utf-8"))["state"], "ready")

    def test_first_leg_fetch_failure_keeps_decision_and_same_start_retries_once(self):
        self.fail_then_retry("fetch")

    def test_first_leg_worktree_add_failure_keeps_decision_and_same_start_retries_once(self):
        self.fail_then_retry("add")

    def first_source_leg_and_projection(self):
        self.set_briefs([DIRECT, CODE_STAGED], [DIRECT, CODE_STAGED])
        self.set_interview({"legs": [DIRECT, CODE_STAGED]})
        first_start = self.settle()
        self.assertEqual(first_start["state"], "inline", first_start)
        first_path, = self.leg_routes()
        first = json.loads(first_path.read_text(encoding="utf-8"))
        cycle = self.finish_leg(first, first_path)
        projection = RP.project_next_leg(first, cycle)
        self.assertIsNotNone(projection)
        return first, first_path, projection

    def test_automatic_source_successor_reuses_first_leg_allocation(self):
        first, _, projection = self.first_source_leg_and_projection()
        linked = first["cwd"]
        argv = shlex.split(projection["compose_command"])
        self.assertEqual(argv[argv.index("--cwd") + 1], linked)
        real = R._worktree_git

        def no_new_fetch(cwd, *args):
            self.assertNotIn(args[:1], (("ls-remote",), ("fetch",)))
            return real(cwd, *args)

        from dispatch_notice_state import closed_outcome
        with patch_split(R, "_worktree_git", side_effect=no_new_fetch), \
                mock.patch.object(W, "_recorded_interview", side_effect=AssertionError("successor re-interviewed")):
            advanced = self.settle(closed=closed_outcome(Path(self.path), self.route))
        self.assertEqual(advanced["plan_advanced"]["leg"], 1)
        routes = [json.loads(path.read_text(encoding="utf-8")) for path in self.leg_routes()]
        second, = [route for route in routes if route["route_plan"]["index"] == 1]
        self.assertEqual(second["cwd"], linked)
        self.assertEqual({row["checked_worktree"] for row in second["dispatch_evidence"]["tuples"]}, {linked})
        records = list((self.root / ".runtime" / "worktree-preparation").glob("*.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text(encoding="utf-8"))["path"], linked)

    def test_printed_source_next_leg_command_keeps_preparation_and_canonical_root(self):
        first, _, projection = self.first_source_leg_and_projection()
        argv = shlex.split(projection["compose_command"])
        self.assertIn("--start", argv)
        self.assertEqual(argv[argv.index("--cwd") + 1], first["cwd"])
        cli_argv = ["capability-route.py", *argv[2:]]
        probed = []

        def readiness(cwd, jobs, parent_harness, children, **kwargs):
            final = str(Path(cwd).resolve())
            probed.append(final)
            row = {**T.nested(parent_harness, "codex"), "checked_worktree": final}
            return {"tuples": [row], "candidates": T.registered_headless()["candidates"]}

        starts = []

        def start(route, path, jobs):
            starts.append((route, Path(path)))
            return {"state": "running", "owner_attempt_id": "printed-next-leg", "owner_started": True,
                    "launches": [{"receipt": "registered=1 started=1 child_spawned=1"}]}

        real = R._worktree_git

        def no_new_fetch(cwd, *args):
            self.assertNotIn(args[:1], (("ls-remote",), ("fetch",)))
            return real(cwd, *args)

        with patch_split(R, "_compose_readiness", side_effect=readiness), \
                patch_split(R, "_worktree_git", side_effect=no_new_fetch), \
                mock.patch.object(W, "start_work", side_effect=start), mock.patch.object(sys, "argv", cli_argv):
            self.assertEqual(R.main(), 0)
        self.assertEqual(len(starts), 1)
        route, _ = starts[0]
        self.assertEqual(route["cwd"], first["cwd"])
        self.assertEqual(route["artifact_root"], str(self.root.resolve()))
        self.assertEqual(probed, [first["cwd"]])
        records = list((self.root / ".runtime" / "worktree-preparation").glob("*.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text(encoding="utf-8"))["path"], first["cwd"])


class ReportLegHostRunTest(SourceRepoStartBase):
    """The command printed for a leg with a detached run in the middle opens under `execution_scope: report`."""

    GRAPH = ["execute", "impl-review", "autopilot-lab:host-run", "test", "report"]
    NODES = ["execute", "impl-review", "autopilot-lab-host-run", "test", "report"]

    def setUp(self):
        super().setUp()
        legs = [DIRECT, {**CODE_STAGED, "graph": self.GRAPH, "why": "measure, then report"}]
        self.set_briefs(legs, legs)
        self.set_interview({"legs": legs, "execution_scope": "report"})
        self.assertEqual(self.settle()["state"], "inline")
        path, = self.leg_routes()
        first = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(first["entry_execution_scope"], "report")
        self.printed = shlex.split(RP.project_next_leg(first, self.finish_leg(first, path))["compose_command"])
        self.assertEqual(self.printed[self.printed.index("--graph") + 1], ",".join(self.GRAPH))
        self.assertNotIn("--execution-scope", self.printed)

    def run_command(self, argv):
        """`(exit code, stderr, sealed route or None)` of one compose command, its owner launch replaced."""
        started = []

        def start(route, path, jobs):
            started.append(route)
            return {"state": "running", "owner_attempt_id": "printed-next-leg", "owner_started": True,
                    "launches": [{"receipt": "registered=1 started=1 child_spawned=1"}]}

        out, err = io.StringIO(), io.StringIO()
        with patch_split(R, "_compose_readiness", side_effect=lambda cwd, *a, **kw: self.readiness({"cwd": cwd}, None)), \
                mock.patch.object(W, "start_work", side_effect=start), \
                mock.patch.object(sys, "argv", ["capability-route.py", *argv[2:]]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = R.main()
        return code, err.getvalue(), started[0] if started else None

    def assert_in_order(self, route):
        self.assertEqual([node["id"] for node in route["nodes"]], self.NODES)
        self.assertEqual([node["depends_on"] for node in route["nodes"]], [[], *([name] for name in self.NODES[:-1])])
        self.assertEqual(route["workflow_contract"]["terminal_nodes"], ["report"])
        self.assertEqual(route["nodes"][2]["continuation"], {"kind": "supervised"})
        R.verify_route(copy.deepcopy(route), Path(route["cwd"]))

    def test_the_same_graph_opens_without_the_route_plan(self):
        at = self.printed.index("--route-plan")
        code, err, route = self.run_command(self.printed[:at] + self.printed[at + 2:])
        self.assertEqual(code, 0, err)
        self.assertNotIn("route_plan", route)
        self.assert_in_order(route)

    def test_the_printed_command_opens_as_it_is(self):
        code, err, route = self.run_command(self.printed)
        self.assertEqual(code, 0, err)
        self.assertEqual((route["route_plan"]["index"], route["entry_execution_scope"]), (1, "report"))
        self.assert_in_order(route)

    def test_the_same_command_opens_for_the_complete_scope(self):
        code, err, route = self.run_command([*self.printed, "--execution-scope", "complete"])
        self.assertEqual(code, 0, err)
        self.assertEqual((route["route_plan"]["index"], route["entry_execution_scope"]), (1, "complete"))
        self.assert_in_order(route)

    def test_a_graph_that_really_ends_on_the_run_stays_refused(self):
        argv = list(self.printed)
        argv[argv.index("--graph") + 1] = "execute,impl-review,autopilot-lab:host-run"
        for scope in ([], ["--execution-scope", "complete"]):
            with self.subTest(scope=scope):
                with self.assertRaisesRegex(ValueError, "a detached resource run can never be the workflow terminal"):
                    self.run_command([*argv, *scope])


class FrameAllocationInheritanceTest(SourceRepoStartBase):
    """The frame's own start allocation is its first source leg's checkout: one fetch, one worktree."""

    def compose(self, **kwargs):
        if not hasattr(self, "frame_prepared"):
            self.frame_prepared = R.prepare_isolated_worktree(
                self.primary, "framed-fixture", artifact_root=self.root,
                preparation_key={"fixture": "framed-start"}, framed_start=True)
        cwd = self.frame_prepared["cwd"]
        kwargs["cwd"] = Path(cwd)
        kwargs["dispatch_evidence"] = {"tuples": [{**T.nested("claude", "codex"), "checked_worktree": cwd}]}
        return R._seal_framed_worktree(super(SourceRepoStartBase, self).compose(**kwargs), self.frame_prepared)

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def test_the_frame_reads_the_fetched_remote_default_and_its_first_source_leg_stays_there(self):
        expected = (self.primary.parent / "repo-wt" / "framed-fixture").resolve()
        self.assertEqual(self.frame_prepared["state"], "created")
        self.assertEqual((self.route["cwd"], self.route["source_commit"]), (str(expected), self.remote_sha))
        worktrees = self.git(self.primary, "worktree", "list", "--porcelain")
        real = R._worktree_git

        def no_new_allocation(cwd, *args):
            self.assertNotIn(args[:1], (("ls-remote",), ("fetch",)))
            self.assertNotEqual(args[:2], ("worktree", "add"))
            return real(cwd, *args)

        with patch_split(R, "_worktree_git", side_effect=no_new_allocation):
            result = self.settle()
        self.assertTrue(result["owner_started"], result)
        self.assertEqual(R.prepare_isolated_worktree.call_count, 0)
        leg_path, = self.leg_routes()
        leg = json.loads(leg_path.read_text(encoding="utf-8"))
        self.assertEqual((leg["cwd"], leg["source_commit"]), (str(expected), self.remote_sha))
        self.assertEqual((leg["framed_worktree"]["state"], leg["framed_worktree"]["from_route_id"]),
                         ("inherited", self.route["route_id"]))
        self.assertEqual(R.verify_route(copy.deepcopy(leg), expected)["cwd"], str(expected))
        self.assertEqual(self.git(expected, "branch", "--show-current"), "framed-fixture")
        self.assertEqual(self.git(self.primary, "worktree", "list", "--porcelain"), worktrees)
        self.assertEqual(self.primary_fingerprint(), self.primary_before)

    def test_only_the_frames_own_live_allocation_is_inherited(self):
        frame, cwd = self.route, self.route["cwd"]
        self.assertTrue(R._inherits_frame_worktree(frame, CODE_STAGED, 0, cwd))
        for changed in ({"reason": "approved-linked-task"}, {"state": "retained-linked"}, {"state": "failed"}):
            other = {**frame, "framed_worktree": {**frame["framed_worktree"], **changed}}
            self.assertFalse(R._inherits_frame_worktree(other, CODE_STAGED, 0, cwd), changed)
        self.assertFalse(R._inherits_frame_worktree(frame, {**CODE_STAGED, "cwd": cwd}, 0, cwd))
        self.assertFalse(R._inherits_frame_worktree(frame, CODE_STAGED, 1, cwd))
        self.assertFalse(R._inherits_frame_worktree(frame, CODE_STAGED, 0, str(self.primary)))
        self.assertFalse(R._inherits_frame_worktree({**frame, "framed_worktree": {}}, CODE_STAGED, 0, cwd))

    def test_an_allocation_moved_to_another_branch_is_not_taken_and_the_leg_prepares_as_before(self):
        self.git(self.route["cwd"], "switch", "-q", "-c", "elsewhere")
        result = self.settle()
        self.assertTrue(result["owner_started"], result)
        self.assertEqual(R.prepare_isolated_worktree.call_count, 1)
        leg_path, = self.leg_routes()
        leg = json.loads(leg_path.read_text(encoding="utf-8"))
        self.assertEqual(leg["cwd"], str((self.primary.parent / "repo-wt" / "framed-fixture-2").resolve()))
        self.assertNotIn("framed_worktree", leg)
        self.assertEqual(self.git(self.route["cwd"], "branch", "--show-current"), "elsewhere")


class FailureTableTest(StartBase):
    def test_manually_composed_first_leg_gets_guarded_frame_closure_commands_without_mutation(self):
        # Keep the real frame cycle open, as when a caller recovers the first leg
        # manually. The ordinary start would complete and seal it for us.
        custom_jobs = self.jobs.parent / "custom registry" / "jobs.log"
        custom_jobs.parent.mkdir()
        self.jobs.rename(custom_jobs)
        self.jobs = custom_jobs
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
        with mock.patch.object(W, "_route_cli", side_effect=RuntimeError("before-frame-complete")):
            with self.assertRaisesRegex(RuntimeError, "before-frame-complete"):
                self.settle()
        leg_path = self.leg_routes()[0]
        leg = json.loads(leg_path.read_text())
        record = self.record()
        record.pop("first_leg")
        self.record_path().write_bytes(RP.render(record))
        before = self.record_path().read_bytes()
        guidance = W._manual_frame_closure(leg, self.jobs)
        receipt = W.start_work(leg, leg_path, self.jobs, run=self.fake_run)
        self.assertEqual(receipt["frame_closure"], guidance)
        self.assertEqual(guidance["frame_route_id"], self.route["route_id"])
        self.assertEqual(self.record_path().read_bytes(), before)
        self.assertFalse(R.outcome_path(self.path).exists())
        cycle_id = record["decision"]["frame_route"]["cycle_id"]
        self.assertEqual(P.read_cycle_record(self.root, cycle_id)["state"], "open")
        self.assertEqual(len(guidance["commands"]), 3)
        import route_parent_close
        for command in guidance["commands"]:
            argv = shlex.split(command)
            command_env = {}
            if argv[0] == "env":
                argv.pop(0)
                while "=" in argv[0]:
                    key, value = argv.pop(0).split("=", 1)
                    command_env[key] = value
            stdout, stderr = io.StringIO(), io.StringIO()
            # A copied command must retain its nondefault registry even when
            # the shell points at another one. Execute the public parser and
            # command implementation, not EndingBase's permissive CLI double.
            ambient_jobs = self.jobs.parent / "other-jobs.log"
            ambient_jobs.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(ambient_jobs), **command_env}), \
                    mock.patch.object(sys, "argv", argv[1:]), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    code = P.main(argv[2:]) if Path(argv[1]).name == "artifact_producer.py" else R.main()
                except SystemExit as exc:
                    code = exc.code
                self.assertIn(code, (None, 0), f"{command}\n{stderr.getvalue()}")
                if argv[2] == "close":
                    self.assertEqual(route_parent_close.jobs_path(), self.jobs.resolve())
        self.assertTrue(self.outcome()["terminal_gate_proven"])
        self.assertEqual(P.read_cycle_record(self.root, cycle_id)["state"], "sealed")
        self.assertEqual(self.record_path().read_bytes(), before)
        self.assertEqual(len(self.leg_routes()), 1)
        self.assertFalse(R.outcome_path(leg_path).exists())
        self.assertIsNone(W._manual_frame_closure(leg, self.jobs))

    def test_a164_11_a_first_leg_compose_refusal_keeps_the_record_and_the_same_start_resumes(self):
        with mock.patch.object(R, "compile_first_leg", side_effect=ValueError("compose-graph-order:test-before-execute")):
            blocked = self.settle()
        self.assertEqual((blocked["state"], blocked["reason"]), ("needs-attention", "first-leg-compose-refused"), blocked)
        self.assertIn("compose-graph-order", blocked["detail"])
        self.assertNotIn("first_leg", self.record())
        self.assertEqual(self.record()["decision"]["selected"], ROUTE_LABELS[0])
        self.assertFalse(R.outcome_path(self.path).exists())          # the frame route stays open
        self.assertEqual((self.leg_routes(), self.registry_rows(), self.cli_calls), ([], [], []))
        resumed = self.settle()
        self.assertEqual(resumed["state"], "inline", resumed)
        self.assertEqual(len(self.leg_routes()), 1)
        self.assertEqual(self.cli_calls, ["complete", "close"])

    def test_a164_11_a_first_leg_that_waits_for_capacity_returns_its_own_receipt_and_the_frame_stays_open(self):
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})

        def refused(command, **kwargs):
            self.leg_calls.append(command)
            return subprocess.CompletedProcess(command, 75, "check=failed\nreason=model-worker-governor-denied\n"
                                               "child_spawned=0\nretryable=1\nrefusal=class-cap\n"
                                               "worker_class=owner\nretry_after_seconds=30\n", "")
        waiting = self.settle(run=refused)
        self.assertEqual((waiting["state"], waiting["reason"]), ("waiting-capacity", "launch-capacity-wait"), waiting)
        self.assertEqual(waiting["required_action"], "resume-after-capacity")
        self.assertEqual(waiting["route_id"], self.record()["first_leg"]["route"]["route_id"])   # the leg's own receipt
        self.assertNotIn("start_receipt", self.record()["first_leg"])
        self.assertFalse(R.outcome_path(self.path).exists())
        self.assertEqual((self.cli_calls, self.registry_rows()), ([], []))
        done = self.settle()
        self.assertEqual(done["state"], "running", done)
        self.assertEqual(len(self.leg_routes()), 1)
        self.assertEqual(len(self.registry_rows()), 1)
        self.assertEqual(self.cli_calls, ["complete", "close"])

    def test_a_launch_that_is_not_admitted_is_the_first_legs_own_needs_attention(self):
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        notice = io.StringIO()
        with contextlib.redirect_stderr(notice):
            result = self.settle(run=lambda command, **kw: subprocess.CompletedProcess(command, 65, "check=failed\nreason=x\n", ""))
        self.assertNotIn("[경로]", notice.getvalue())
        self.assertEqual(result["state"], "needs-attention", result)
        self.assertEqual(result["reason"], "owner-launch-not-admitted")
        self.assertFalse(R.outcome_path(self.path).exists())

    def test_two_starts_at_once_fix_one_decision_one_route_and_one_attempt(self):
        import threading
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        results, errors = [], []

        def run():
            try:
                results.append(self.settle())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual((len(self.leg_routes()), len(self.registry_rows()), len(self.leg_calls)), (1, 1, 1))
        self.assertEqual(self.cli_calls.count("complete"), 1)


class FirstLegStateReplayTest(StartBase):
    """Re-reading the frame route answers with the first leg's state now, never its old launch receipt (defect 4)."""

    SECOND = {"capability": "autopilot-code", "shape": "direct", "why": "then the second"}

    def replay(self):
        from dispatch_notice_state import closed_outcome
        return self.settle(closed=closed_outcome(Path(self.path), self.route))

    def leg(self):
        (leg_path,) = self.leg_routes()
        return json.loads(leg_path.read_text(encoding="utf-8")), leg_path

    def staged_leg(self, legs=(CODE_STAGED,)):
        self.set_briefs(list(legs), list(legs))
        self.set_interview({"legs": list(legs)})
        return self.settle()

    def end_owner_row(self):
        """The owner's registry row, as a finished attempt's row reads (schema 2, status done)."""
        row = self.jobs.read_text(encoding="utf-8").replace("\topen\t", "\tdone\t", 1)
        self.jobs.write_text(row.rstrip("\n") + ",attempt_schema_version=2\n", encoding="utf-8")

    def untouched(self, before):
        self.assertEqual((len(self.leg_routes()), len(self.registry_rows()), len(self.leg_calls), self.cli_calls),
                         before)
        self.assertEqual(self.record_path().read_bytes(), self.record_bytes)

    def snapshot(self):
        self.record_bytes = self.record_path().read_bytes()
        return (len(self.leg_routes()), len(self.registry_rows()), len(self.leg_calls), list(self.cli_calls))

    def test_a_finished_direct_leg_answers_completed_not_its_old_execute_inline_receipt(self):
        first = self.settle()
        self.assertEqual((first["state"], first["required_action"]), ("inline", "execute-inline"))
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        before = self.snapshot()
        for _ in range(2):
            again = self.replay()
            self.assertEqual((again["state"], again["required_action"]), ("completed", "advance-completed"), again)
            self.assertEqual(again["route_id"], route["route_id"])
            self.assertEqual(again["route_decision"]["frame_route_id"], self.route["route_id"])
            self.assertNotIn("task", again)
            self.assertNotIn("artifact_env", again)
            self.assertNotIn("next_leg", again)               # the only leg of its plan
        self.untouched(before)

    def started_leg(self, result):
        path = Path(result["plan_advanced"]["route_file"])
        return json.loads(path.read_text(encoding="utf-8")), path

    def cursor(self):
        path = RP.plan_cursor_path(self.root, self.route["route_id"])
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_a_finished_leg_starts_the_plans_next_leg_once(self):
        """Plan cursor: the person approved both legs, so the next one starts without another question."""
        self.set_briefs([DIRECT, self.SECOND], [DIRECT, self.SECOND])
        self.set_interview({"legs": [DIRECT, self.SECOND]})
        self.settle()
        route, leg_path = self.leg()
        cycle = self.finish_leg(route, leg_path)
        projected = RP.project_next_leg(route, cycle)
        self.assertNotIn("--pin", shlex.split(projected["compose_command"]))
        again = self.replay()
        self.assertEqual((again["state"], again["required_action"]), ("inline", "execute-inline"), again)
        self.assertEqual(again["plan_advanced"]["leg"], 1)
        second, second_path = self.started_leg(again)
        self.assertNotIn("selection_pins", second)
        self.assertEqual((again["route_id"], second["route_plan"]["index"]), (second["route_id"], 1))
        self.assertEqual(again["cwd"], second["cwd"])
        self.assertIn(second["cwd"], again["next_step"])
        # A planned direct leg uses the daily journal, preserving both the
        # request and exact predecessor without allocating another cycle.
        import artifact_journal
        self.assertEqual(again["artifact_env"]["AGENT_ARTIFACT_CYCLE_ID"], "")
        target = artifact_journal.target(self.root, second["route_id"])
        self.assertEqual(target["parent_cycle_id"], cycle)
        self.assertEqual(target["plan_reference"], second["route_plan"])
        self.assertEqual(target["request"]["cycle_id"], self.record()["decision"]["frame_route"]["cycle_id"])
        cycle_count = len(P.list_cycle_records(self.root))
        rows = self.cursor()
        self.assertEqual([(row["index"], row["route_id"], row["after_route_id"]) for row in rows],
                         [(1, second["route_id"], route["route_id"])])
        self.assertEqual(rows[0]["by"], {"session": "parent"})
        # The same resume line again: the frame answers for the leg already started, compiles nothing.
        before = len(self.leg_routes())
        replayed = self.replay()
        self.assertEqual((replayed["route_id"], replayed["state"]), (second["route_id"], "inline"), replayed)
        self.assertEqual((len(self.leg_routes()), len(self.cursor())), (before, 1))
        self.assertEqual(len(P.list_cycle_records(self.root)), cycle_count)
        self.assertEqual(artifact_journal.target(self.root, second["route_id"]), target)

    REVIEW = {**CODE_STAGED, "graph": ["plan", "execute", "impl-review", "test", "report"]}

    @staticmethod
    def pin(route, target, harness, source="fixture"):
        import route_authority
        route_authority.record_pin_change(
            route, target=target, pin={"harness": harness, "model": None, "effort": None},
            by={"harness": "claude", "session_id": "parent"}, source=source, tuples=[], candidates=[])

    @staticmethod
    def worker_pins(route):
        """The worker pin each kind of depth-2 launch reads on `route` (CONVENTIONS §2.1)."""
        import route_authority
        return {route_authority.sealed_pin_harness(route, worker_type=kind)
                for kind in ("stage", "review", "support", "test")}

    def finished_first(self, legs):
        self.set_briefs(legs, legs)
        self.set_interview({"legs": legs})
        self.settle()
        prior, path = self.leg()
        return prior, path, self.finish_leg(prior, path)

    def test_an_approved_next_leg_inherits_pins_by_target_and_reuses_the_decision(self):
        prior, path, cycle = self.finished_first([DIRECT, self.REVIEW])
        self.pin(self.route, "owner", "opencode")
        self.pin(self.route, "worker", "codex")
        self.pin(prior, "owner", "claude")
        decision_before = self.record_path().read_bytes()
        argv = shlex.split(RP.project_next_leg(prior, cycle)["compose_command"])
        self.assertEqual([argv[i + 1] for i, value in enumerate(argv) if value == "--pin"],
                         ["owner=claude", "worker=codex"])
        with mock.patch("human_wait_state.register_messages") as questions, \
                mock.patch("dispatch_contract.raise_preview_gate_for_node") as gate, \
                mock.patch.object(W, "join_selected_attempts", return_value={"state": "timeout", "children": []}):
            receipt = W.start_work(prior, path, self.jobs, run=self.fake_run)
            self.assertEqual(receipt["state"], "running", receipt)
            leg, leg_path = self.started_leg(receipt)
            import route_authority
            self.assertEqual(route_authority.sealed_pin_harness(leg, worker_type="owner"), "claude")
            self.assertEqual(self.worker_pins(leg), {"codex"})
            from model_profile import route_selection_pin
            for kind in ("stage", "review"):
                self.assertEqual(route_selection_pin(leg_path, worker_type=kind, adapter="codex")["status"],
                                 "harness-only")
            self.assertEqual(R.proposal_readiness.call_args.args[0]["selection_pins"]["worker"]["harness"], "codex")
            repeated = W.start_work(prior, path, self.jobs, run=self.fake_run)
            self.assertEqual(repeated["owner_attempt_id"], receipt["owner_attempt_id"])
        questions.assert_not_called()
        gate.assert_not_called()
        self.assertEqual(len(self.leg_calls), 1)
        self.assertEqual(self.record_path().read_bytes(), decision_before)
        self.assertEqual(len(self.cursor()), 1)

    def test_an_inherited_worker_pin_reaches_every_depth2_node_of_the_next_leg(self):
        # Pinned on the frame before the plan starts: both legs place every depth-2 node on it, as
        # the first leg always did; a pin given to the next leg itself is every depth-2 worker's too.
        legs = [CODE_STAGED, self.REVIEW]
        self.set_briefs(legs, legs)
        self.set_interview({"legs": legs})
        self.pin(self.route, "worker", "codex")
        self.settle()
        prior, path = self.leg()
        self.finish_leg(prior, path)
        leg, _leg_path = W._plan_leg(prior, self.jobs, 1)
        for route in (prior, leg):
            depth2 = [node for node in route["nodes"] if node.get("dispatch_depth") == 2]
            self.assertTrue(depth2)
            self.assertEqual({node["harness_affinity"] for node in depth2}, {"codex"})
            self.assertEqual(self.worker_pins(route), {"codex"})
        self.assertIn("impl-review", {node["id"] for node in leg["nodes"]})
        self.pin(leg, "worker", "opencode")
        self.assertEqual(self.worker_pins(leg), {"opencode"})

    def test_a_prepared_next_leg_follows_a_changed_inherited_pin_but_keeps_its_own(self):
        from concurrent.futures import ThreadPoolExecutor

        prior, _path, cycle = self.finished_first([DIRECT, self.REVIEW])
        self.pin(self.route, "worker", "claude")
        prepared, prepared_path = W._plan_leg(prior, self.jobs, 1)
        self.assertEqual(self.worker_pins(prepared), {"claude"})
        sealed = prepared_path.read_bytes()
        decision = self.record_path().read_bytes()
        with patch_split(R, "_pin_change_probe", return_value=([T.nested("claude", "codex")], [])) as probe:
            self.pin(self.route, "worker", "codex")              # the frame's pin changes
            with ThreadPoolExecutor(max_workers=2) as executor:
                again = list(executor.map(lambda _: W._plan_leg(prior, self.jobs, 1), range(2)))
            self.assertEqual(again, [(prepared, prepared_path), (prepared, prepared_path)])
            self.assertEqual((self.worker_pins(prepared), probe.call_count), ({"codex"}, 1))
            self.pin(prior, "worker", "opencode")                # then the leg before it
            W._plan_leg(prior, self.jobs, 1)
            self.assertEqual((self.worker_pins(prepared), probe.call_count), ({"opencode"}, 2))
            self.pin(prepared, "worker", "claude")               # a person moves the leg itself
            self.assertIn("--pin worker=opencode", RP.project_next_leg(prior, cycle)["compose_command"])
            W._plan_leg(prior, self.jobs, 1)
            self.assertEqual((self.worker_pins(prepared), probe.call_count), ({"claude"}, 2))
        self.assertEqual(self.leg_calls, [])
        self.assertEqual(len(self.cursor()), 1)
        self.assertEqual(prepared_path.read_bytes(), sealed)
        self.assertEqual(self.record_path().read_bytes(), decision)

    def test_a_started_next_leg_keeps_the_pin_it_started_with(self):
        import route_authority

        prior, path, _cycle = self.finished_first([DIRECT, self.REVIEW])
        self.pin(prior, "worker", "codex")
        with patch_split(R, "_pin_change_probe", return_value=([T.nested("claude", "codex")], [])) as probe, \
                mock.patch.object(W, "join_selected_attempts", return_value={"state": "timeout", "children": []}):
            started = W.start_work(prior, path, self.jobs, run=self.fake_run)
            self.assertEqual(started["state"], "running", started)
            leg, leg_path = self.started_leg(started)
            sealed = leg_path.read_bytes()
            self.pin(prior, "worker", "opencode")
            followed = W.start_work(prior, path, self.jobs, run=self.fake_run)
            self.assertEqual(followed["owner_attempt_id"], started["owner_attempt_id"])
            self.assertEqual(W._plan_leg(prior, self.jobs, 1)[1], leg_path)
        probe.assert_not_called()
        self.assertEqual(self.worker_pins(leg), {"codex"})
        self.assertEqual(route_authority.pin_changes(leg), [])
        self.assertEqual(leg_path.read_bytes(), sealed)
        self.assertEqual((len(self.leg_calls), len(self.cursor())), (1, 1))

    def test_the_next_legs_own_start_arms_its_resume_and_the_finished_leg_arms_none(self):
        self.set_briefs([DIRECT, self.SECOND], [DIRECT, self.SECOND])
        self.set_interview({"legs": [DIRECT, self.SECOND]})
        self.settle()
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        armed = []
        real = W._arm_capacity_resume
        with mock.patch.object(W, "_arm_capacity_resume",
                               side_effect=lambda result, path, jobs: armed.append(str(path)) or real(result, path, jobs)):
            again = W.start_work(route, leg_path, self.jobs)
        self.assertEqual(armed, [again["plan_advanced"]["route_file"]])

    def test_a_successor_session_continues_the_plan_on_the_same_resume_line(self):
        self.set_briefs([DIRECT, self.SECOND], [DIRECT, self.SECOND])
        self.set_interview({"legs": [DIRECT, self.SECOND]})
        self.settle()
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        with mock.patch.object(W, "default_parent_session_id", return_value="successor"):
            again = self.replay()
        self.assertEqual((again["state"], again["plan_advanced"]["leg"]), ("inline", 1), again)
        self.assertEqual(self.cursor()[0]["by"], {"session": "successor"})

    def test_a_three_leg_plan_runs_to_its_end_on_the_same_resume_line(self):
        third = {**self.SECOND, "why": "then the third"}
        self.set_briefs([DIRECT, self.SECOND, third], [DIRECT, self.SECOND, third])
        self.set_interview({"legs": [DIRECT, self.SECOND, third]})
        self.settle()
        current, path = self.leg()
        for expected in (1, 2):
            self.finish_leg(current, path)
            again = self.replay()
            self.assertEqual((again["state"], again["plan_advanced"]["leg"]), ("inline", expected), again)
            current, path = self.started_leg(again)
        self.finish_leg(current, path)
        before = self.snapshot()
        last = self.replay()
        self.assertEqual((last["state"], last["required_action"]), ("completed", "advance-completed"), last)
        self.assertEqual((last["route_id"], current["route_plan"]["index"]), (current["route_id"], 2))
        self.assertEqual(last["route_decision"]["frame_route_id"], self.route["route_id"])
        self.assertNotIn("next_leg", last)
        self.assertNotIn("plan_advanced", last)
        self.assertEqual([row["index"] for row in self.cursor()], [1, 2])
        self.untouched(before)

    def test_a_plan_approved_for_a_report_stops_after_its_leg_with_the_next_leg_as_information(self):
        self.set_briefs([DIRECT, self.SECOND], [DIRECT, self.SECOND])
        self.set_interview({"legs": [DIRECT, self.SECOND], "execution_scope": "report"})
        self.settle()
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        before = self.snapshot()
        again = self.replay()
        self.assertEqual((again["state"], again["next_leg"]["index"]), ("completed", 1), again)
        self.assertNotIn("plan_advanced", again)
        self.assertEqual(self.cursor(), [])
        self.untouched(before)

    def test_a_registered_next_leg_is_not_a_start_and_the_replay_starts_it_once(self):
        """Condition 3: a next-leg cursor row that was registered but never admitted is not a start."""
        staged_second = {**CODE_STAGED, "why": "then the staged second"}
        self.set_briefs([DIRECT, staged_second], [DIRECT, staged_second])
        self.set_interview({"legs": [DIRECT, staged_second]})
        self.settle()
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        refuse = lambda command, **kw: self.leg_calls.append(command) or subprocess.CompletedProcess(
            command, 65, "check=failed\nreason=x\n", "")
        with mock.patch.object(W, "join_selected_attempts", return_value={"state": "timeout", "children": []}):
            refused = W.start_work(route, leg_path, self.jobs, run=refuse)
            registered = self.cursor()
            self.assertEqual(len(registered), 1, "the next leg is registered")
            self.assertEqual(len(self.leg_calls), 1)
            self.assertNotIn(refused["state"], ("running", "inline", "completed"), refused)
            self.assertEqual(refused["state"], "needs-attention", refused)
            self.assertEqual(refused["plan_advanced"]["leg"], 1)
            self.assertEqual(self.registry_rows(), [], "nothing was admitted: no owner row exists")
            legs_before = len(self.leg_routes())
            again = W.start_work(route, leg_path, self.jobs, run=self.fake_run)
            self.assertEqual(again["state"], "running", again)
            self.assertEqual(again["plan_advanced"]["leg"], 1)
            self.assertEqual((again["route_id"], len(self.cursor()), len(self.leg_routes())),
                             (registered[0]["route_id"], 1, legs_before))
            self.assertEqual((len(self.registry_rows()), len(self.leg_calls)), (1, 2))
            repeated = W.start_work(route, leg_path, self.jobs, run=self.fake_run)
            self.assertEqual(repeated["owner_attempt_id"], again["owner_attempt_id"])
        self.assertEqual((len(self.cursor()), len(self.registry_rows()), len(self.leg_routes()),
                          len(self.leg_calls)), (1, 1, legs_before, 2))

    LATER = ["새로 저장한 기록의 출처 연결 집계"]
    REPORT_NONE = "## 검증\n- 가상 확인\n\n## 남은 것\n- 없음\n"

    def leg_summary(self, route, text=None, *, request=None):
        """The completion summary of a finished leg, as the terminal commit renders it (items read)."""
        import work_intent as WI
        report = self.root / "final_report.md"
        report.write_text(self.REPORT_NONE if text is None else text, encoding="utf-8")
        route = {**route, "work_request": {"text": request, "owner_harness": None}} if request else route
        return WI.completion_summary(route, report, leg_items=RP.route_leg_items(route, report))

    @staticmethod
    def line(summary, prefix):
        return next((row for row in summary.splitlines() if row.startswith(prefix)), "")

    def test_a_plan_that_leaves_a_requested_result_for_later_does_not_read_as_all_done(self):
        """Condition 1: the plan's first (only) leg succeeded, but a requested result sits outside it."""
        import worker_bootstrap as WB
        self.set_briefs([DIRECT], [DIRECT], later=self.LATER)
        self.set_interview({"legs": [DIRECT], "later": self.LATER})
        self.settle()
        route, leg_path = self.leg()
        self.assertEqual(self.record()["decision"]["proposal"]["later"], self.LATER)
        self.assertEqual(RP.leg_plan(route)["later"], self.LATER)
        self.finish_leg(route, leg_path)
        summary = self.leg_summary(route)
        self.assertIn("계획 밖에 남긴 결과 1건", self.line(summary, "결과:"))
        self.assertNotEqual(self.line(summary, "결과:"), "결과: 완료")
        self.assertIn("계획 밖: 새로 저장한 기록의 출처 연결 집계", self.line(summary, "미검증·남은 것"))
        self.assertNotIn("없음", self.line(summary, "미검증·남은 것"))
        self.assertIn("Outside this plan", WB.plan_leg_prompt(route))
        self.assertIn("no leg starts them", WB.plan_leg_prompt(route))
        before = self.snapshot()
        again = self.replay()
        self.assertEqual((again["state"], again["required_action"]), ("completed", "advance-completed"), again)
        self.assertNotIn("next_leg", again)                       # nothing outside the plan starts
        self.assertEqual(self.cursor(), [])
        self.untouched(before)

    def test_a_wide_request_without_later_reads_as_before_and_shows_only_the_asked_done(self):
        """The control of condition 1: no word guessing; only a plan's `later` or an items file changes the result."""
        self.set_briefs([DIRECT], [DIRECT])
        self.set_interview({"legs": [DIRECT]})
        self.settle()
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        plain = self.leg_summary(route)
        self.assertEqual(self.line(plain, "결과:"), "결과: 완료")
        self.assertNotIn("요청한 완료 기준", plain)
        wide = self.leg_summary(route, request="의도: 기존·신규 기록의 연결을 확인한다\n완료: 기존·신규 실측 둘 다\n\nBody")
        self.assertEqual(self.line(wide, "결과:"), "결과: 완료")
        self.assertIn("요청한 완료 기준: 기존·신규 실측 둘 다", wide)
        self.assertEqual(wide.splitlines().index("요청한 완료 기준: 기존·신규 실측 둘 다"), 2)
        self.assertIn("산출물:", wide)

    def test_a_report_plan_with_later_still_waits_and_names_the_outside_result(self):
        """Condition 5: report-only approval starts nothing, and `later` stays information beside `next_leg`."""
        self.set_briefs([DIRECT, self.SECOND], [DIRECT, self.SECOND], later=self.LATER)
        self.set_interview({"legs": [DIRECT, self.SECOND], "execution_scope": "report", "later": self.LATER})
        self.settle()
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        summary = self.leg_summary(route)
        self.assertIn("이 leg(1/2) 완료 — 다음 leg가 남음", self.line(summary, "결과:"))
        self.assertIn("계획 밖: 새로 저장한 기록의 출처 연결 집계", self.line(summary, "미검증·남은 것"))
        before = self.snapshot()
        again = self.replay()
        self.assertEqual((again["state"], again["next_leg"]["index"]), ("completed", 1), again)
        self.assertNotIn("plan_advanced", again)
        self.assertEqual(self.cursor(), [])
        self.untouched(before)

    def two_leg_last(self):
        """Leg two of a two-leg plan whose second leg has two `done_when` items, finished."""
        steps = [{**DIRECT, "done_when": ["한 결정 전달을 확인한다"]},
                 {**self.SECOND, "done_when": ["기존 기록을 집계한다", "새로 저장한 기록을 집계한다"]}]
        self.set_briefs(steps, steps)
        self.set_interview({"legs": steps})
        self.settle()
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        second = self.replay()
        last, last_path = self.started_leg(second)
        self.finish_leg(last, last_path)
        return last

    def write_items(self, route, items, **extra):
        sidecar = RP.leg_items_path(self.root / "final_report.md")
        sidecar.write_text(json.dumps({"schema": RP.LEG_ITEMS_SCHEMA, "route_id": route["route_id"], "items": items,
                                       **extra}), encoding="utf-8")

    def test_a_last_leg_with_an_unmet_or_missing_done_when_item_does_not_read_as_done(self):
        """Condition 6: the report says nothing remains, yet the leg's own items file says otherwise."""
        last = self.two_leg_last()
        met = lambda *ids: [{"id": i, "state": "met"} for i in ids]
        self.assertEqual(self.line(self.leg_summary(last), "결과:"), "결과: 완료")         # no items file: as before
        self.write_items(last, met("d1"))                                                     # d2 left out
        summary = self.leg_summary(last)
        self.assertEqual(self.line(summary, "결과:"), "결과: 끝남 — 확인 안 된 완료 조건 있음(아래)")
        self.assertIn("d2 확인 안 됨: 새로 저장한 기록을 집계한다", self.line(summary, "미검증·남은 것"))
        self.assertEqual(RP.read_leg_items(last, self.root / "final_report.md")["unmet"], ["d2"])   # the older reading
        self.write_items(last, [*met("d1"), {"id": "d2", "state": "unknown"}])
        self.assertIn("확인 안 된 완료 조건", self.line(self.leg_summary(last), "결과:"))
        self.write_items(last, [*met("d1"), {"id": "d2", "state": "unmet"}])
        summary = self.leg_summary(last)
        self.assertEqual(self.line(summary, "결과:"), "결과: 끝남 — 실패·못 한 것 있음(아래)")
        self.assertIn("d2 미충족: 새로 저장한 기록을 집계한다", self.line(summary, "미검증·남은 것"))
        self.write_items(last, met("d1", "d2"), route_id="rt-other")                          # another route's file
        self.assertEqual(self.line(self.leg_summary(last), "결과:"), "결과: 완료")
        self.write_items(last, met("d1", "d2"))
        self.assertEqual(self.line(self.leg_summary(last), "결과:"), "결과: 완료")

    def test_a_leg_composed_again_keeps_its_stages_intensity_pins_and_plan(self):
        self.staged_leg()
        route, _ = self.leg()
        argv = shlex.split(W._compose_again(route))
        self.assertEqual(argv[argv.index("--graph") + 1], "plan,execute,test,report")
        self.assertEqual(argv[argv.index("--intensity") + 1], route["effective_intensity"])
        self.assertTrue(argv[argv.index("--route-plan") + 1].endswith("route-decision.json#0"))
        for token in RP.pin_tokens(route.get("selection_pins")):
            self.assertIn(token, argv)

    def test_a_finished_staged_owner_leg_answers_completed(self):
        first = self.staged_leg()
        self.assertEqual(first["state"], "running")
        route, leg_path = self.leg()
        self.finish_leg(route, leg_path)
        before = self.snapshot()
        again = self.replay()
        self.assertEqual(again["state"], "completed", again)
        self.assertEqual(again["required_action"], "advance-completed")
        self.assertNotEqual(again.get("parent_next"), "end-turn")
        self.untouched(before)

    def test_a_staged_leg_whose_owner_still_runs_answers_running_without_a_second_launch(self):
        first = self.staged_leg()
        before = self.snapshot()
        again = self.replay()
        self.assertEqual(again["state"], "running", again)
        self.assertEqual(again["owner_attempt_id"], first["owner_attempt_id"])
        self.assertEqual(again["resume_command"], first["resume_command"])      # the leg's, not the frame's
        self.untouched(before)

    def test_a_staged_leg_whose_owner_died_is_reported_and_not_relaunched_by_the_replay(self):
        first = self.staged_leg()
        self.end_owner_row()
        before = self.snapshot()
        with mock.patch("dispatch_replacement.advance", side_effect=AssertionError("a replay never launches")), \
                mock.patch.object(W, "_launch_admitted", side_effect=AssertionError("a replay never launches")):
            again = self.replay()
        self.assertEqual(again["state"], "needs-attention", again)
        self.assertEqual(again["owner_attempt_id"], first["owner_attempt_id"])
        self.assertEqual(again["resume_command"], first["resume_command"])
        self.untouched(before)

    def test_a_staged_leg_parked_at_a_human_gate_answers_the_gate_not_running(self):
        first = self.staged_leg()
        parked = {"gate": "preview-disposition", "status": "blocked", "artifact": "/tmp/preview.md",
                  "route_file": str(self.leg()[1])}
        self.end_owner_row()
        before = self.snapshot()
        with mock.patch("dispatch_replacement.owner_parked_gate", return_value=parked):
            again = self.replay()
        self.assertEqual((again["state"], again["required_action"], again["gate"]),
                         ("waiting-human-gate", "answer-human-gate", "preview-disposition"), again)
        self.assertIn("release_command", again)
        self.untouched(before)

    def test_a_replay_of_an_exited_leg_owner_asks_the_approval_question_it_never_raised(self):
        # The frame route's own resume is a parent `start` too: an exited owner that never raised the gate
        # sealed on its own operation is asked about here as well, and still nothing launches or settles.
        first = self.staged_leg()
        self.end_owner_row()
        before = self.snapshot()
        parked = {"gate": "preview-disposition", "status": "blocked", "artifact": "/tmp/preview.md",
                  "route_file": str(self.leg()[1])}
        with mock.patch.object(W, "_raise_owner_entry_gate") as raised, \
                mock.patch("dispatch_replacement.owner_parked_gate",
                           side_effect=lambda *a, **k: parked if raised.called else None), \
                mock.patch("dispatch_replacement.advance", side_effect=AssertionError("a replay never launches")), \
                mock.patch.object(W, "_launch_admitted", side_effect=AssertionError("a replay never launches")):
            again = self.replay()
        raised.assert_called_once()
        self.assertEqual(raised.call_args.args[3], first["owner_attempt_id"])
        self.assertEqual((again["state"], again["required_action"], again["gate"]),
                         ("waiting-human-gate", "answer-human-gate", "preview-disposition"), again)
        self.assertEqual(again["resume_command"], first["resume_command"])
        self.untouched(before)

    def test_a_replay_of_a_leg_whose_owner_still_runs_asks_nothing(self):
        self.staged_leg()
        with mock.patch.object(W, "_raise_owner_entry_gate", side_effect=AssertionError("owner is live")):
            self.assertEqual(self.replay()["state"], "running")

    def test_an_inline_finish_still_pending_on_the_leg_is_reported_as_such(self):
        self.settle()
        route, _ = self.leg()
        state = self.root / ".runtime" / "inline-finish" / "v1" / route["route_id"] / "finish.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"schema": "inline_finish_v1", "state": "node-completed"}), encoding="utf-8")
        before = self.snapshot()
        again = self.replay()
        self.assertEqual((again["state"], again["reason"]), ("needs-attention", "finish-pending"), again)
        self.untouched(before)

    def test_a_direct_leg_that_is_still_to_be_done_keeps_answering_execute_inline(self):
        first = self.settle()
        before = self.snapshot()
        again = self.replay()
        self.assertEqual({k: v for k, v in again.items() if k != "route_decision"},
                         {k: v for k, v in first.items() if k != "route_decision"})
        self.untouched(before)

    def test_a_first_leg_that_is_not_the_one_the_record_binds_is_a_conflict_not_a_state(self):
        self.settle()
        route, leg_path = self.leg()
        forged = {**route, "cwd": str(self.root)}
        leg_path.write_text(json.dumps(forged, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.replay()


if __name__ == "__main__":
    unittest.main()
