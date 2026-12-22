#!/usr/bin/env python3
"""`correct` on a team route that closed PASS: the correction runs as a new route from `execute`.

The closed route here is a real one: compiled, begun, every stage completed with its own marker, closed and
sealed. Only the owner launch is replaced, so no model runs.
"""
import contextlib
import io
import json
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import artifact_identity  # noqa: E402
import artifact_producer as P  # noqa: E402
import start_receipt  # noqa: E402
import work_start as W  # noqa: E402
from review_source_subject import is_implementation_review, is_source_test, seal_attempt  # noqa: E402

R = W._route_module()
PARENT = "fixture-parent"
TEXT = "The README names the wrong flag: write --all, not --every."


class ClosedTeamCorrectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.repo, self.root = self.base / "repo", self.base / ".agent_reports"
        self.jobs = self.base / "dispatch" / "jobs.log"
        for path in (self.repo, self.root, self.jobs.parent, self.base / "state", self.base / "home"):
            path.mkdir(parents=True)
        self.jobs.write_text("")
        env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_")
               and key not in {"CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID"}}
        env.update(AGENT_HOME=str(HERE.parent), AGENT_DISPATCH_JOBS=str(self.jobs), HOME=str(self.base / "home"),
                   AGENT_ARTIFACT_CHECKPOINT="off", XDG_STATE_HOME=str(self.base / "state"), CODEX_THREAD_ID=PARENT,
                   AGENT_RESOURCE_RUN_INDEX=str(self.base / "resource-index.json"),
                   COMPUTE_HOSTS_CONFIG=str(self.base / "no-compute.yaml"))
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        for args in (["init", "-q"], ["config", "user.email", "fixture@example.com"], ["config", "user.name", "Fixture"]):
            self.git(*args)
        self.commit("first")
        ids = artifact_identity.IdAllocator()
        P.activate(self.root, repository_id=ids.allocate("repository"),
                   artifact_root_id=ids.allocate("artifact_root"), w7={"campaign_id": ids.allocate("campaign")})
        self.route, self.path = self.compose()
        self.cycle = self.finish(self.route, self.path, "first")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, text=True, capture_output=True).stdout

    def commit(self, text):
        (self.repo / "README").write_text(text + "\n")
        self.git("add", "README")
        self.git("commit", "-qm", text)

    def compose(self, **extra):
        tuples = [{"parent_harness": h, "child_harness": h, "parent_transport": "headless",
                   "parent_sandbox": R.WRAPPER_PARENT_SANDBOXES[h][0], "status": "supported",
                   "launch_authority": "conductor", "probe_source": "fixture", "probe_time": "2026-10-08T00:00:00Z",
                   "failure_class": "", "checked_worktree": str(self.repo), "failure_scope": "none",
                   "codex_command": "ok" if h == "codex" else "not-applicable",
                   "retry_on_isolated_worktree": 0} for h in ("claude", "codex", "opencode")]
        route = R.compose_route(
            capability="autopilot-code", capability_mode="dev", shape="staged",
            graph="plan,plan-check,execute,impl-review,test,report", cwd=self.repo,
            artifact_root=self.root, spec_read="fixture", parent_harness="codex",
            dispatch_evidence={"tuples": tuples, "native_subagent": []},
            work_request={"text": "Intent: name every flag in the README.\n\nWrite the flag list.",
                          "owner_harness": None}, **{"slug": "closed-team", "campaign_key": "flags", **extra})
        path = R.canonical_route_path(self.root, route["route_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(route))
        return route, path

    def row(self, attempt, status, **meta):
        values = {"attempt_schema_version": "2", "transport": "headless", "execution_surface": "registered-headless",
                  "registered_worker": "1", "fallback_hop": "same-harness-headless", "attempt_id": attempt, **meta}
        with self.jobs.open("a") as handle:
            handle.write("\t".join(["2026-12-22T00:00:00Z", status, str(self.repo), str(self.repo), attempt,
                                    ",".join(f"{key}={value}" for key, value in values.items())]) + "\n")

    def finish(self, route, path, tag, *, status="done", **owner):
        """Run `route` to its PASS close: its cycle, every stage's output and marker, the owner's row, the seal."""
        begun = P.begin(self.root, route_file=path, capability="autopilot-code", intensity="standard")
        output = Path(begun["cycle_dir"]) / "artifacts"
        for node in route["nodes"]:
            attempt = f"att-{tag}-{node['id']}"
            names = [name.replace("**", "log.md") for name in node["outputs"] if name != "source-diff"]
            for name in names:
                (output / name).parent.mkdir(parents=True, exist_ok=True)
                (output / name).write_text(f"{tag} {node['id']} {name}\n")
            meta = {"attempt_schema_version": 2, "dispatch_depth": 2, "transport": "headless",
                    "execution_surface": "registered-headless", "registered_worker": "1",
                    "fallback_hop": "same-harness-headless", "attempt_id": attempt, "route_id": route["route_id"],
                    "route_hash": route["route_hash"], "route_node": node["id"]}
            if node["id"] == "plan-check":
                import review_input
                bound = review_input.resolve_input(route, node, self.jobs, str(output / "plan.md"))
                meta[review_input.KEY] = review_input.seal_binding(self.jobs, meta, bound)
            if node.get("kind") == "review-worker" or is_implementation_review(route, node) or is_source_test(node):
                meta.update(seal_attempt(self.jobs, route, node, attempt, worktree=self.repo, attempt_metadata=meta))
            R._publish_completion_locked(route, node, node["id"], output / names[0], attempt_id=attempt,
                                         attempt_metadata=meta, jobs=self.jobs)
            self.row(attempt, "done", failure_class="pass", launch_started="1", note="completed-marker",
                     worker_type=node.get("worker_type") or "stage",
                     **{key: value for key, value in meta.items() if key not in ("attempt_id",) and key not in (
                         "attempt_schema_version", "transport", "execution_surface", "registered_worker", "fallback_hop")})
        self.row(f"att-{tag}-owner", status, dispatch_depth="1", worker_type="owner", unit="_kernel/owner",
                 parent_sid=PARENT, parent_harness="codex", harness="codex", owner_harness="codex",
                 launch_started="1", capability="autopilot-code", capability_mode="dev", intensity="standard",
                 artifact_root=str(self.root), owner_route_file=str(path), owner_route_id=route["route_id"],
                 owner_route_hash=route["route_hash"], **{"failure_class": "pass", **owner})
        R.close_route(route, path, summary=f"{tag} closed", jobs=self.jobs)
        self.assertIn(P.finalize(self.root, cycle_id=begun["cycle_id"])["status"], {"sealed", "already-sealed"})
        return begun

    def correct(self, text=TEXT, route=None, path=None, **kw):
        """`correct` as the CLI calls it, with the owner launch recorded instead of run."""
        self.launched = []

        def run(command, **_):
            self.launched.append(command)
            attempt, evidence = (command[command.index(flag) + 1] for flag in ("--attempt-id", "--route-evidence"))
            started = json.loads(Path(evidence).read_text())
            self.row(attempt, "open", dispatch_depth="1", worker_type="owner", unit="_kernel/owner", parent_sid=PARENT,
                     parent_harness="codex", harness="codex", owner_harness="codex", launch_claimed="1",
                     launch_started="1", capability="autopilot-code", capability_mode="dev", intensity="standard",
                     artifact_root=str(self.root), owner_route_file=evidence, owner_route_id=started["route_id"],
                     owner_route_hash=started["route_hash"], parent_completion_delivery="codex-managed-gateway")
            return subprocess.CompletedProcess(command, 0, f"attempt_id={attempt}\nworker_type=owner\nharness=codex\n", "")
        return W.correct_owner_route(route or self.route, path or self.path, self.jobs, text, run=run, **kw)

    def made(self):
        return [route for route in (json.loads(p.read_text()) for p in self.path.parent.glob("rt-*.json")
                                    if p.name.count(".") == 1) if route.get("source_route_id")]

    def earlier(self, route=None, cycle=None):
        """Every byte the closed route left: its markers, its closure and its whole cycle folder."""
        folders = (R.completion_dir((route or self.route)["route_id"], jobs=self.jobs),
                   Path((cycle or self.cycle)["cycle_dir"]))
        return {str(p): p.read_bytes() for folder in folders for p in folder.rglob("*") if p.is_file()
                and p.suffix != ".lock"} | {"outcome": self.path.with_suffix(".outcome.json").read_bytes()}

    def test_the_correction_runs_from_execute_and_keeps_the_plan_and_the_earlier_result(self):
        before = self.earlier()
        code, receipt = self.correct()
        self.assertEqual(code, 0, receipt)
        new, = self.made()
        self.assertEqual([node["id"] for node in new["nodes"]], ["execute", "impl-review", "test", "report"])
        self.assertEqual([row["node_id"] for row in new["reused_nodes"]], ["plan", "plan-check"])
        # The owner is started once, on the new route, by this session, with the text; execute gets the same text.
        self.assertEqual(len(self.launched), 1, receipt)
        self.assertIn(TEXT, self.launched[0][self.launched[0].index("--prompt-text") + 1])
        import work_intent
        import worker_bootstrap
        given = worker_bootstrap.released_task_prompt(types.SimpleNamespace(
            worker_type="stage", route_node="execute", route_id=new["route_id"], route_file=str(receipt["route_file"]),
            jobs=str(self.jobs)))
        self.assertIn(TEXT, given)
        self.assertIn(str(Path(self.cycle["cycle_dir"]) / "artifacts"), given)
        self.assertEqual(work_intent.route_intent(new)["intent"], work_intent.route_intent(self.route)["intent"])
        # The receipt and its one line name the new route.
        self.assertEqual((receipt["route_id"], receipt["continues_route_id"], receipt["duplicate"]),
                         (new["route_id"], self.route["route_id"], False))
        line = start_receipt.next_line(receipt)
        self.assertTrue(line.startswith("next: "), line)
        self.assertIn(new["route_id"], line)
        # It works in its own cycle, a child of the closed one, and passes on nothing the earlier route left.
        begun = P.begin(self.root, route_file=R.canonical_route_path(self.root, new["route_id"]),
                        capability="autopilot-code", intensity="standard")
        self.assertNotEqual(begun["cycle_id"], self.cycle["cycle_id"])
        self.assertEqual(begun["campaign_id"], self.cycle["campaign_id"])
        self.assertEqual(P.read_cycle_record(self.root, begun["cycle_id"])["parent_cycle_id"], self.cycle["cycle_id"])
        self.assertEqual(begun["env"]["AGENT_ARTIFACT_PARENT_OUTPUT_DIR"], str(Path(self.cycle["cycle_dir"]) / "artifacts"))
        import dispatch_terminal_commit
        self.assertEqual(list(dispatch_terminal_commit.owner_workflow_gaps(
            self.jobs, {"workflow_completion": "runtime-v1"}, new)), ["report"])
        self.assertEqual(self.earlier(), before)

    def test_the_same_text_makes_one_route_even_after_the_source_moved(self):
        self.correct()
        self.commit("the corrected README")   # the new owner's own commit: HEAD is no longer the first one's
        code, receipt = self.correct()
        self.assertEqual((code, receipt["duplicate"], self.launched), (0, True, []), receipt)
        self.assertEqual([route["route_id"] for route in self.made()], [receipt["route_id"]])

    def test_a_later_correction_continues_the_newest_route(self):
        self.correct()
        first, = self.made()
        self.assertEqual(W.corrected_as(self.route, TEXT)["route_id"], self.route["route_id"])
        self.assertEqual(W.corrected_as(self.route, "Another thing.")["route_id"], first["route_id"])
        # A text that lost the race for the closed route is not kept there for good: sent again, it follows.
        code, receipt = self.correct("Another thing.")
        self.assertEqual((code, receipt["reason"], self.launched), (69, "correct-route-corrected-meanwhile", []))
        self.assertEqual(W.corrected_as(self.route, "Another thing.")["route_id"], first["route_id"])
        path = R.canonical_route_path(self.root, first["route_id"])
        self.commit("the corrected README")
        self.jobs.write_text("".join(line for line in self.jobs.read_text().splitlines(True) if "\topen\t" not in line))
        cycle = self.finish(first, path, "second")
        self.assertNotEqual(cycle["cycle_dir"], self.cycle["cycle_dir"])
        before = self.earlier(first, cycle)
        code, receipt = self.correct("Another thing.", route=first, path=path)
        self.assertEqual((code, receipt["continues_route_id"]), (0, first["route_id"]), receipt)
        second = next(route for route in self.made() if route["route_id"] == receipt["route_id"])
        self.assertEqual([node["id"] for node in second["nodes"]], ["execute", "impl-review", "test", "report"])
        self.assertIn(TEXT, second["work_request"]["text"])
        self.assertTrue(second["work_request"]["text"].endswith("Another thing."))
        self.assertEqual(self.earlier(first, cycle), before)

    def test_a_correction_route_closed_before_it_ran_does_not_hold_the_closed_route(self):
        refused = lambda command, **_: subprocess.CompletedProcess(command, 65, "check=failed\nreason=fixture\n", "")
        code, receipt = W.correct_owner_route(self.route, self.path, self.jobs, TEXT, run=refused)
        self.assertEqual((code, receipt["state"]), (0, "needs-attention"), receipt)
        first, = self.made()
        self.assertEqual(W.corrected_as(self.route, "Another thing.")["route_id"], first["route_id"])
        R.close_route(first, R.canonical_route_path(self.root, first["route_id"]), summary="unused", jobs=self.jobs,
                      allow_unproven=True)
        self.assertEqual(W.corrected_as(self.route, "Another thing.")["route_id"], self.route["route_id"])
        code, receipt = self.correct("Another thing.")
        self.assertEqual((code, receipt["continues_route_id"], len(self.launched)), (0, self.route["route_id"], 1), receipt)
        self.assertNotEqual(receipt["route_id"], first["route_id"])

    def test_a_route_under_a_parent_cycle_and_one_resumed_after_execute_take_a_correction_too(self):
        parented, path = self.compose(slug="parented", parent_cycle_id=self.cycle["cycle_id"])
        cycle = self.finish(parented, path, "parented")
        code, receipt = self.correct(route=parented, path=path)
        self.assertEqual(code, 0, receipt)
        new = json.loads(Path(receipt["route_file"]).read_text())
        self.assertEqual(new["parent_cycle_id"], cycle["cycle_id"])
        # Resumed at `test`: the route the person knows has no execute of its own, its source does.
        resumed = R.build_continuation_route(self.route, resume_from_node="test", requested_boundary="test",
                                             reason="resumed", artifact_root=self.root)
        target = R.canonical_route_path(self.root, resumed["route_id"])
        R.publish_continuation_route(resumed, self.route, target)
        again = self.finish(resumed, target, "resumed")
        self.assertEqual(again["cycle_id"], self.cycle["cycle_id"])   # unfinished work goes on in the same cycle
        code, receipt = self.correct(route=resumed, path=target)
        self.assertEqual((code, receipt["continues_route_id"]), (0, resumed["route_id"]), receipt)
        new = json.loads(Path(receipt["route_file"]).read_text())
        self.assertEqual((new["source_route_id"], [node["id"] for node in new["nodes"]]),
                         (self.route["route_id"], ["execute", "impl-review", "test", "report"]))

    def cli(self, text, route=None):
        """`capability-route.py correct --route <closed route> --message-file <text>`; the start is recorded."""
        message = self.base / "message.md"
        message.write_text(text)
        out, err = io.StringIO(), io.StringIO()
        started = {"state": "running", "parent_next": "end-turn"}
        with mock.patch.object(sys, "argv", ["capability-route.py", "correct", "--route", str(self.path),
                                             "--message-file", str(message), "--jobs", str(self.jobs)]), \
                mock.patch.object(W, "start_work", side_effect=lambda route, path, jobs, **_: {
                    **started, "route_id": route["route_id"], "route_file": str(path)}) as start, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = R.main()
        return code, json.loads(out.getvalue().splitlines()[0]), err.getvalue(), start.call_count

    def test_the_command_names_the_new_route_and_sends_a_later_text_to_it(self):
        code, receipt, err, starts = self.cli(TEXT)
        new, = self.made()
        self.assertEqual((code or 0, receipt["route_id"], starts), (0, new["route_id"], 1), err)
        self.assertEqual(err.strip().splitlines()[-1], "next: end this turn; the runtime brings the result back to this "
                         f"session · the correction runs as new route {new['route_id']}")
        # Its owner is running: a further text on the closed route is that owner's input, never a second route.
        self.row("att-running-owner", "open", dispatch_depth="1", worker_type="owner", unit="_kernel/owner",
                 parent_sid=PARENT, parent_harness="codex", harness="codex", owner_harness="codex", launch_claimed="1",
                 owner_route_file=receipt["route_file"], owner_route_id=new["route_id"], owner_route_hash=new["route_hash"])
        code, receipt, err, starts = self.cli("Another thing.")
        self.assertIn(f"route_followed={new['route_id']} from={self.route['route_id']}", err)
        self.assertIn("owner_attempt_default=att-running-owner", err)
        self.assertEqual((len(self.made()), starts), (1, 0))

    def test_the_earlier_cycle_still_refreshes_and_seals_on_its_own(self):
        self.correct()
        new, = self.made()
        record = P.read_cycle_record(self.root, self.cycle["cycle_id"])
        self.assertTrue(P.cycle_route_admission(self.root, record, self.route, finalize=True).allow)
        self.assertEqual(P._finalize_route(self.root, record)["route_id"], self.route["route_id"])
        self.assertFalse(P.cycle_route_admission(self.root, record, new).allow)

    def test_another_session_a_stopped_route_and_a_plan_leg_are_refused(self):
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "another-session"}):
            code, receipt = self.correct()
        self.assertEqual((code, receipt["reason"]), (69, "work-parent-recovery-required"))
        lines = self.jobs.read_text()
        self.jobs.write_text(lines.replace("\tdone\t" + str(self.repo) + "\t" + str(self.repo) + "\tatt-first-owner\t",
                                           "\tcancelled\t" + str(self.repo) + "\t" + str(self.repo) + "\tatt-first-owner\t"))
        self.assertIsNone(self.correct())
        self.jobs.write_text(lines)
        code, receipt = self.correct(route={**self.route, "route_plan": {"index": 0}})
        self.assertEqual((code, receipt["reason"]), (69, "owner-continue-route-shape"))
        self.assertEqual((self.made(), self.launched), ([], []))

    def test_a_route_that_cannot_be_built_keeps_the_closed_one_and_says_why(self):
        self.repo.rename(self.base / "moved")
        code, receipt = self.correct()
        self.assertEqual((code, receipt["reason"]), (69, f"worktree-missing:{self.repo}"))
        (self.base / "moved").rename(self.repo)
        (R.completion_dir(self.route["route_id"], jobs=self.jobs) / "plan.json").write_text("{}")
        code, receipt = self.correct()
        self.assertEqual((code, receipt["state"]), (69, "not-admitted"))
        self.assertIn("continuation-source-node-unverified:plan", receipt["reason"])
        self.assertEqual((self.made(), self.launched), ([], []))


if __name__ == "__main__":
    unittest.main()
