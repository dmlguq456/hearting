#!/usr/bin/env python3
"""`correct` after PASS: a team starts again at execute and a reviewed solo starts with a fresh set of checks.

The closed route here is a real one: compiled, begun, every stage completed with its own marker, closed and
sealed. Only the owner launch is replaced, so no model runs.
"""
import contextlib
import io
import json
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import shlex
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
import dispatch_registry_archive as ARCHIVE  # noqa: E402
import dispatch_terminal_commit as TERMINAL  # noqa: E402
import start_receipt  # noqa: E402
import work_start as W  # noqa: E402
from review_source_subject import is_implementation_review, is_source_test, seal_attempt  # noqa: E402
from workflow_state import route_node  # noqa: E402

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

    def compose(self, *, brief="Intent: name every flag in the README.\n\nWrite the flag list.", **extra):
        harnesses = ("claude", "codex", "opencode")
        tuples = [{"parent_harness": h, "child_harness": h, "parent_transport": "headless",
                   "parent_sandbox": R.WRAPPER_PARENT_SANDBOXES[h][0], "status": "supported",
                   "launch_authority": "conductor", "probe_source": "fixture", "probe_time": "2026-10-08T00:00:00Z",
                   "failure_class": "", "checked_worktree": str(self.repo), "failure_scope": "none",
                   "codex_command": "ok" if h == "codex" else "not-applicable",
                   "retry_on_isolated_worktree": 0} for h in harnesses]
        candidates = [{"harness": h, "transport": "headless", "surface": "registered-headless", "status": "supported",
                       "probe_source": "fixture", "probe_time": "2026-10-08T00:00:00Z"} for h in harnesses]
        options = {"capability": "autopilot-code", "capability_mode": "dev", "shape": "staged",
                   "graph": "plan,plan-check,execute,impl-review,test,report", "parent_harness": "codex",
                   "slug": "closed-team", "campaign_key": "flags", **extra}
        route = R.compose_route(
            cwd=self.repo, artifact_root=self.root, spec_read="fixture",
            dispatch_evidence={"tuples": tuples, "native_subagent": []},
            registered_headless_evidence={"candidates": candidates},
            work_request={"text": brief, "owner_harness": None}, **options)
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
        begun = P.begin(self.root, route_file=path, capability=route["capability"], intensity=route["effective_intensity"])
        output = Path(begun["cycle_dir"]) / "artifacts"
        owner_node = {}
        for node in route["nodes"]:
            if R.owner_executed_terminal(node):
                report = output / "owner-report.md"
                report.write_text(f"{tag}: work complete\n")
                log = self.base / f"{tag}.jsonl"
                result = f"artifact: {report}\nverdict: PASS\nblocker: none"
                harness = owner.get("harness", "codex")
                events = ([{"type": "item.completed", "item": {"type": "agent_message", "text": result}},
                           {"type": "turn.completed"}] if harness == "codex" else
                          [{"type": "result", "subtype": "success", "runtime": harness, "result": result}])
                log.write_text("".join(json.dumps(event) + "\n" for event in events))
                owner_node = {"route_node": node["id"], "route_id": route["route_id"], "route_hash": route["route_hash"],
                              "log_file": str(log), "note": "completed-supervisor", "launch_outcome": "reaped-before-publish"}
                continue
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
            self.row(attempt, "done", failure_class="pass", launch_started="1", launch_outcome="reaped-before-publish",
                     note="completed-marker",
                     worker_type=node.get("worker_type") or "stage",
                     **{key: value for key, value in meta.items() if key not in ("attempt_id",) and key not in (
                         "attempt_schema_version", "transport", "execution_surface", "registered_worker", "fallback_hop")})
        self.row(f"att-{tag}-owner", status, dispatch_depth="1", worker_type="owner", unit="_kernel/owner",
                 parent_sid=PARENT, parent_harness="codex", launch_started="1",
                 capability=route["capability"], capability_mode=route["capability_mode"],
                 intensity=route["effective_intensity"], artifact_root=str(self.root), owner_route_file=str(path),
                 owner_route_id=route["route_id"], owner_route_hash=route["route_hash"],
                 **{"harness": "codex", "owner_harness": "codex", "failure_class": "pass", **owner_node, **owner})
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
                     owner_route_hash=started["route_hash"], parent_completion_delivery="codex-native-queue")
            return subprocess.CompletedProcess(command, 0, f"attempt_id={attempt}\nworker_type=owner\nharness=codex\n", "")
        return W.correct_owner_route(route or self.route, path or self.path, self.jobs, text, run=run, **kw)

    def made(self):
        return [route for route in (json.loads(p.read_text()) for p in self.path.parent.glob("rt-*.json")
                                    if p.name.count(".") == 1) if route.get("source_route_id")]

    def earlier(self, route=None, cycle=None):
        """Every byte the closed route left: its markers, its closure and its whole cycle folder."""
        route_id = (route or self.route)["route_id"]
        folders = (R.completion_dir(route_id, jobs=self.jobs),
                   Path((cycle or self.cycle)["cycle_dir"]))
        return {str(p): p.read_bytes() for folder in folders for p in folder.rglob("*") if p.is_file()
                and p.suffix != ".lock"} | {"outcome": R.outcome_path(R.canonical_route_path(self.root, route_id)).read_bytes()}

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

    def test_the_same_text_still_answers_with_its_route_after_the_work_folder_is_gone(self):
        self.correct()
        new, = self.made()
        self.repo.rename(self.base / "moved")
        code, receipt = self.correct()
        self.assertEqual((code, receipt["duplicate"], receipt["route_id"], self.launched),
                         (0, True, new["route_id"], []), receipt)
        self.assertEqual([route["route_id"] for route in self.made()], [new["route_id"]])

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

    def cli(self, text, given=None, *, command=None):
        """`capability-route.py correct --route <closed route> --message-file <text>` (no message when `text` is
        None); the start is recorded."""
        message = self.base / "message.md"
        message.write_text(text or "")
        out, err = io.StringIO(), io.StringIO()
        started = {"state": "running", "parent_next": "end-turn"}
        argv = command or ["capability-route.py", "correct", "--route", given or str(self.path), "--jobs", str(self.jobs)]
        if text is not None:
            argv = [*argv, "--message-file", str(message)]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(W, "start_work", side_effect=lambda route, path, jobs, **_: {
                    **started, "route_id": route["route_id"], "route_file": str(path)}) as start, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = R.main()
        return code, json.loads(out.getvalue().splitlines()[0]), err.getvalue(), start.call_count

    def test_reviewed_solo_notice_opens_a_new_cycle_and_requires_every_review_and_test(self):
        import goal_line
        import work_intent

        goal = self.root / "research/flags/inputs/GOAL-README.md"
        goal.parent.mkdir(parents=True)
        goal.write_text("# 목표 — 명령 설명 정리\n\n## 끝의 모습\n도움말과 README의 플래그가 일치한다.\n")
        brief = ("Intent: name every flag in the README.\n"
                 "Why: the examples should match the command.\n"
                 "Not doing: change the command's flags.\n\n"
                 f'User: "Keep the examples together."\n목표 글: {goal}\n')
        t = work_intent.ui_translator()
        for harness, intensity in (("claude", "standard"), ("codex", "strong"), ("opencode", "thorough")):
            with self.subTest(harness=harness, intensity=intensity):
                route, path = self.compose(brief=brief, shape="solo", graph=None, intensity=intensity, slug=f"solo-{harness}",
                                           selection_pins=R._parse_selection_pins([f"owner={harness}"], None))
                original_goal = work_intent.goal_line_of(route, t)
                self.assertTrue(original_goal)
                self.assertEqual(goal_line._read_route(str(path)), (str(goal),))
                cycle = self.finish(route, path, harness, harness=harness, owner_harness=harness)
                closure = R.outcome_path(path)
                self.assertTrue(json.loads(closure.read_text())["terminal_gate_proven"])
                original = self.earlier(route, cycle)
                request = types.SimpleNamespace(jobs=str(self.jobs), owner_attempt_id=f"att-{harness}-owner",
                                                route_file=str(path))
                command = TERMINAL._correction(request, route)
                self.assertTrue(command, "the completion notice must advertise a correction")
                self.assertEqual(R.resolve_route_argument(request.owner_attempt_id, self.jobs), path)
                R.verify_route(route)
                argv = shlex.split(command)[1:]
                code, receipt, err, starts = self.cli(TEXT, command=argv)
                self.assertEqual((code, starts), (0, 1), (receipt, err))
                target = Path(receipt["route_file"])
                new = json.loads(target.read_text())
                self.assertEqual(receipt["continues_route_id"], route["route_id"])
                self.assertNotEqual(new["route_id"], route["route_id"])
                for key in ("cwd", "capability", "capability_mode", "selection", "effective_intensity", "selection_pins"):
                    self.assertEqual(new[key], route[key], key)
                nodes = [node["id"] for node in route["nodes"]]
                self.assertEqual([node["id"] for node in new["nodes"]], nodes)
                self.assertEqual(new["reused_nodes"], [])
                self.assertEqual(new["parent_cycle_id"], cycle["cycle_id"])
                self.assertIn(str(Path(cycle["cycle_dir"]) / "artifacts"), new["work_request"]["text"])
                self.assertTrue(new["work_request"]["text"].endswith(TEXT))
                self.assertNotIn("plan and plan review", new["work_request"]["text"])
                self.assertEqual(set(TERMINAL.owner_workflow_gaps(self.jobs, {"workflow_completion": "runtime-v1"}, new)),
                                 set(nodes) - {"one-shot"})
                code, again, err, _ = self.cli(TEXT, command=argv)
                self.assertEqual((code, again["duplicate"], again["route_id"]), (0, True, new["route_id"]), err)
                self.assertEqual(len(W._corrections_of(route)), 1)
                self.commit(f"{harness}: corrected source")
                next_cycle = self.finish(new, target, f"{harness}-next", harness=harness, owner_harness=harness)
                self.assertTrue(json.loads(R.outcome_path(target).read_text())["terminal_gate_proven"])
                self.assertNotEqual(next_cycle["cycle_id"], cycle["cycle_id"])
                code, later, err, _ = self.cli("Update the example too.", command=argv)
                self.assertEqual((code, later["continues_route_id"]), (0, new["route_id"]), err)
                later_path = Path(later["route_file"])
                latest = json.loads(later_path.read_text())
                self.assertTrue(latest["work_request"]["text"].startswith(new["work_request"]["text"]))
                for continued, record in ((new, target), (latest, later_path)):
                    text = continued["work_request"]["text"]
                    self.assertTrue(text.startswith(brief), text)
                    self.assertEqual(text.count(brief), 1)
                    self.assertEqual(goal_line._read_route(str(record)), (str(goal),))
                    notice = work_intent.completion_summary(continued, None, route_file=record, t=t)
                    self.assertIn(original_goal, notice.splitlines())
                self.assertEqual(self.earlier(route, cycle), original)

    def test_reviewed_solo_remembers_why_a_missing_worktree_cannot_continue(self):
        route, path = self.compose(shape="solo", graph=None, intensity="standard", slug="solo-missing")
        self.finish(route, path, "missing")
        self.repo.rename(self.base / "moved")
        code, receipt = self.correct(route=route, path=path)
        self.assertEqual((code, receipt["reason"]), (69, f"worktree-missing:{self.repo}"), receipt)
        self.assertIn(W.WORK_FOLDER_GONE, receipt["next_step"])
        self.assertEqual(W._corrections_of(route), [])

    def qa_round(self, route, node, attempt, *, verdict=True):
        identity = {"route_id": route["route_id"], "route_hash": route["route_hash"], "route_node": node["id"]}
        binding = seal_attempt(self.jobs, route, node, attempt, worktree=self.repo)
        self.row(attempt, "done", dispatch_depth="2", worker_type=node.get("worker_type") or "stage",
                 note="completed-marker" if verdict else "dead-worker-blocked",
                 failure_class="pass" if verdict else "blocked", launch_started="1",
                 launch_outcome="reaped-before-publish", **identity, **binding)

    def open_correction(self, path, text):
        code, receipt, err, starts = self.cli(text, given=str(path))
        self.assertEqual((code, starts), (0, 1), (receipt, err))
        target = Path(receipt["route_file"])
        return json.loads(target.read_text()), target

    def test_first_unchanged_correction_starts_after_two_verdicts_in_the_closed_cycle(self):
        from review_input import _dispatch_node_module
        dispatch = _dispatch_node_module()
        route, path = self.compose(shape="solo", graph=None, intensity="standard", slug="solo-two-verdicts")
        self.qa_round(route, route_node(route, "impl-review"), "att-prior")
        self.finish(route, path, "two-verdicts")
        new, target = self.open_correction(path, "Update only the report.")
        node = route_node(new, "impl-review")

        argv = ["dispatch-node.py", "--route", str(target), "--node", node["id"],
                "--action", "dry-run", "--adapter", "codex", "--jobs", str(self.jobs),
                "--parent", "att-fixture-owner"]
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.object(dispatch, "run_launcher", return_value=0) as run, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ended:
            dispatch.main()
        self.assertEqual(ended.exception.code, 0, out.getvalue())
        run.assert_called_once()
        self.assertEqual(run.call_args.args[1], "dry-run")
        self.assertFalse((R.completion_dir(new["route_id"], jobs=self.jobs) / "impl-review.json").exists())

    def test_second_corrections_admit_fresh_review_and_test_rounds(self):
        from review_input import _dispatch_node_module
        dispatch = _dispatch_node_module()
        for shape, intensity, change in (("solo", "standard", False), ("solo", "strong", True),
                                          ("staged", "standard", False)):
            with self.subTest(shape=shape, intensity=intensity, changed_source=change):
                tag = f"{shape}-{intensity}-rounds"
                graph = None if shape == "solo" else "plan,plan-check,execute,impl-review,test,report"
                route, path = self.compose(shape=shape, graph=graph, intensity=intensity, slug=tag)
                self.finish(route, path, tag)
                first, first_path = self.open_correction(path, "Follow-up one.")
                if change:
                    self.commit("first corrected source")
                self.finish(first, first_path, tag + "-first")
                second, _ = self.open_correction(path, "Follow-up two.")
                if change:
                    self.commit("second corrected source")
                for node in second["nodes"]:
                    if node["id"] == "test" or node["id"].startswith("impl-review"):
                        with self.subTest(node=node["id"]):
                            admission = dispatch.admit_round(second, node, self.jobs, record_auto_revisions=False)
                            budget = admission.budget
                            self.assertEqual((budget.state, budget.verdict_rounds, budget.next_round),
                                             ("admit", 0, 1), budget)
                            if change and node["kind"] == "review-worker":
                                self.assertEqual(budget.round_kind, "delta-check")
                                rows = dispatch.prior_round_attempts(self.jobs, second["route_id"], node["id"], route=second)
                                prompt = dispatch.round_protocol_block(budget, rows, "review", node["id"], jobs=self.jobs,
                                                                       current_manifest=admission.source_subject_manifest)
                                self.assertIn("delta check", prompt)
                                self.assertIn("README", prompt)

    def test_resume_counts_rounds_in_the_same_correction_cycle(self):
        from review_input import _dispatch_node_module
        dispatch = _dispatch_node_module()
        route, path = self.compose(shape="solo", graph=None, intensity="standard", slug="solo-round-resume")
        self.finish(route, path, "before-resume")
        check = "impl-review"
        old_node = route_node(route, check)
        self.qa_round(route, old_node, "att-old-verdictless-1", verdict=False)
        self.qa_round(route, old_node, "att-old-verdictless-2", verdict=False)
        correction, _ = self.open_correction(path, "Follow-up with its own rounds.")
        node = route_node(correction, check)
        budget = dispatch.admit_round(correction, node, self.jobs, record_auto_revisions=False).budget
        self.assertEqual((budget.state, budget.verdictless_streak), ("admit", 0), budget)
        self.qa_round(correction, node, "att-new-first")
        self.qa_round(correction, node, "att-new-second")
        resumed = R.build_continuation_route(correction, resume_from_node=check, requested_boundary=check,
                                             reason="resume unfinished work", artifact_root=self.root)
        target = R.canonical_route_path(self.root, resumed["route_id"])
        R.publish_continuation_route(resumed, correction, target)
        for current in (correction, resumed):
            budget = dispatch.admit_round(current, route_node(current, check), self.jobs,
                                          record_auto_revisions=False).budget
            self.assertEqual((budget.state, budget.verdict_rounds, budget.cap), ("exhausted", 2, 2), budget)
        self.qa_round(correction, node, "att-new-verdictless-1", verdict=False)
        self.qa_round(resumed, route_node(resumed, check), "att-new-verdictless-2", verdict=False)
        budget = dispatch.admit_round(resumed, route_node(resumed, check), self.jobs,
                                      record_auto_revisions=False).budget
        self.assertEqual((budget.state, budget.verdictless_streak), ("verdictless-bound", 2), budget)

    def test_a_closed_route_without_execute_offers_a_compose_command_for_the_submitted_file(self):
        route, path = self.compose(graph="plan,plan-check,report", slug="no-execute")
        self.finish(route, path, "no-execute")
        code, receipt, err, starts = self.cli(TEXT, given=str(path))
        self.assertEqual((code, receipt["reason"], starts), (69, "owner-continue-route-shape", 0), receipt)
        self.assertIn("parent_next_command", receipt)
        command = receipt["parent_next_command"]
        argv = shlex.split(command)
        self.assertIn(command, err)
        self.assertEqual(argv[2], "compose")
        self.assertIn("--start", argv)
        for flag, value in (("--cwd", route["cwd"]), ("--capability", route["capability"]),
                            ("--intensity", route["effective_intensity"]), ("--shape", route["selection"]["shape"]),
                            ("--prompt-file", str(self.base / "message.md"))):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertEqual(Path(argv[argv.index("--prompt-file") + 1]).read_text(), TEXT)
        self.assertEqual(self.made(), [])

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

    def archive(self):
        """Every row moved to the registry archive, as weeks after the close; returns the archive's rows file."""
        ARCHIVE._archive(self.jobs.parent, self.jobs, self.jobs.read_text().splitlines(), 1)
        self.jobs.write_text("")
        segment, = (self.jobs.parent / "archive").glob("registry-*/rows.jsonl")
        return segment

    @contextlib.contextmanager
    def unreadable(self, segment):
        saved = segment.read_bytes()
        segment.unlink()
        segment.mkdir()                                  # reading it is an OSError
        yield
        segment.rmdir()
        segment.write_bytes(saved)

    def archive_reads(self):
        """Counts reads of the registry archive while the real one still runs."""
        return mock.patch.object(ARCHIVE, "archived_rows", wraps=ARCHIVE.archived_rows)

    def test_an_archived_closed_route_takes_a_correction_and_never_reads_as_without_an_owner(self):
        import unit_continue as UC
        code, receipt, _err, starts = self.cli(None)
        looked = (code, receipt, starts)
        segment = self.archive()
        with self.unreadable(segment):
            code, receipt = self.correct()
            self.assertEqual((code, receipt["reason"]), (69, "registry-archive-unreadable"), receipt)
            for given in (None, "att-first-owner"):      # the route, or the old owner's own id
                for text in (TEXT, None):
                    with self.subTest(given=given, text=text):
                        code, receipt, err, starts = self.cli(text, given)
                        self.assertEqual((code, receipt["state"], receipt["reason"], starts),
                                         (69, "not-admitted", "registry-archive-unreadable", 0), err)
        self.assertEqual((self.made(), self.launched, UC.entries(self.jobs, self.route["route_id"])), ([], [], []))
        for given in (None, "att-first-owner"):          # only a look: the same answer as before the move
            with self.subTest(given=given):
                self.jobs.write_text("")
                code, receipt, _err, starts = self.cli(None, given)
                self.assertEqual((code, receipt, starts), looked)
                self.assertEqual(W._rows(self.jobs)["att-first-owner"][0], "done")
        self.jobs.write_text("")
        code, receipt = self.correct()                   # the same command, once the archive reads again
        self.assertEqual((code, receipt["continues_route_id"], len(self.launched)), (0, self.route["route_id"], 1), receipt)

    def test_a_route_with_no_row_anywhere_still_has_no_owner_and_a_live_one_reads_no_archive(self):
        with self.archive_reads() as reads:
            self.cli(None)
            self.assertEqual(W.start_work(self.route, self.path, self.jobs)["state"], "completed")
            self.assertEqual(self.correct()[0], 0)
        reads.assert_not_called()
        self.jobs.write_text("")                         # no archive, no row
        self.assertIsNone(self.correct("Another thing."))
        with self.assertRaisesRegex(ValueError, "route-owner-unregistered"):
            self.cli(None)

    def test_a_start_of_an_archived_closed_route_answers_its_result_or_says_the_archive_is_unread(self):
        outcome = self.path.with_suffix(".outcome.json")
        outcome.write_text(json.dumps({**json.loads(outcome.read_text()), "terminal_owner_attempt_id": "att-first-owner"}))
        live = W.start_work(self.route, self.path, self.jobs)
        self.assertEqual(live["state"], "completed", live)
        segment = self.archive()
        with self.unreadable(segment):
            receipt = W.start_work(self.route, self.path, self.jobs)
        self.assertEqual((receipt["state"], receipt["reason"], receipt["next_action"]),
                         ("needs-attention", "registry-archive-unreadable", "same-command"), receipt)
        self.assertIn("Run the same command again", start_receipt.next_line(receipt))
        self.assertEqual(W.start_work(self.route, self.path, self.jobs), live)
        segment.unlink()
        self.jobs.write_text("")                         # the archive reads and has no such row: as before
        receipt = W.start_work(self.route, self.path, self.jobs)
        self.assertIn("closed-route-owner-missing", json.dumps(receipt))

    def test_a_review_taken_over_from_an_archived_route_goes_on_with_its_rounds(self):
        """The closed route's rows leave the registry while a continuation reviews: every reader of the review
        history answers as before the move, and none reads the archive while the rows are still live."""
        import base64
        import dispatch_contract
        import review_input
        import review_round_cap
        import review_source_subject
        import worker_bootstrap
        node_module = review_input._dispatch_node_module()
        resumed = R.build_continuation_route(self.route, resume_from_node="impl-review", requested_boundary="impl-review",
                                             reason="resumed", artifact_root=self.root)
        target = R.canonical_route_path(self.root, resumed["route_id"])
        R.publish_continuation_route(resumed, self.route, target)
        node = next(item for item in resumed["nodes"] if item["id"] == "impl-review")
        output = Path(self.cycle["cycle_dir"]) / "artifacts"
        report = output / node["outputs"][0]
        passed = self.jobs.read_text()
        blocked = "".join(
            line.replace("note=completed-marker", "note=completed-review-blocking")
                .replace("failure_class=pass", "failure_class=review-blocked").rstrip("\n")
            + f",review_artifact_b64={base64.urlsafe_b64encode(str(report).encode()).decode().rstrip('=')}"
              f",review_artifact_sha256={'0' * 64}\n"
            if "\tatt-first-impl-review\t" in line else line for line in passed.splitlines(True))
        self.jobs.write_text("")
        self.row("att-second-owner", "open", dispatch_depth="1", worker_type="owner", owner_route_id=resumed["route_id"])
        owner = self.jobs.read_text()

        def judged():
            worker_bootstrap._LINEAGE_CACHE.clear()
            rows = worker_bootstrap._lineage_rows(resumed, self.jobs)
            return {
                "history": {name: [(status, meta["attempt_id"]) for status, meta in found] for name, found in rows.items()},
                "round": node_module.admit_round(resumed, node, self.jobs, record_auto_revisions=False).budget,
                "part of the stage": node_module.subsession_purpose(self.jobs, resumed, node, "chain", "planned"),
                "after the last round": review_round_cap.recovery_fields(
                    "review-worker", route=resumed, node=node, jobs=self.jobs, route_file=target),
                "changed source": review_source_subject.source_epoch(   # from the rows alone: no marker beside them
                    resumed, node, "sha256:changed", self.base / "no-markers" / resumed["route_id"], jobs=self.jobs),
                "next report": dispatch_contract.reopened_output_path(resumed, node, self.jobs, output)}
        for name, rows in (("passed", passed), ("blocked", blocked)):
            with self.subTest(name):
                if name == "blocked":                    # a review that blocks leaves no completion marker
                    for marker in R.completion_dir(self.route["route_id"], jobs=self.jobs).glob("impl-review*.json"):
                        marker.unlink()
                self.jobs.write_text(rows + owner)
                with self.archive_reads() as reads:
                    live = judged()
                reads.assert_not_called()
                self.assertEqual(live["changed source"], 1)
                if name == "blocked":
                    self.assertEqual((live["round"].next_round, live["part of the stage"]), (2, "gap-retry"))
                    self.assertNotIn(live["next report"], (None, str(report)))
                else:
                    self.assertEqual(live["after the last round"]["subject_pass_attempt_ids"], "att-first-impl-review")
                self.jobs.write_text(rows)
                segment = self.archive()
                self.jobs.write_text(owner)
                self.assertEqual(judged(), live)
                segment.unlink()                         # no archived row either: refused, as before
                with self.assertRaisesRegex(ValueError, "reuse-evidence"):
                    judged()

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
        message = self.base / "plan leg correction.md"
        message.write_text(TEXT)
        code, receipt = self.correct(route={**self.route, "route_plan": {"index": 0}}, message_file=message)
        self.assertEqual((code, receipt["reason"]), (69, "owner-continue-route-shape"))
        argv = shlex.split(receipt["parent_next_command"])
        self.assertNotIn("--route-plan", argv)
        self.assertEqual(argv[argv.index("--prompt-file") + 1], str(message))
        self.assertEqual((self.made(), self.launched), ([], []))

    def test_a_route_that_cannot_be_built_keeps_the_closed_one_and_says_why(self):
        self.repo.rename(self.base / "moved")
        code, receipt = self.correct()
        self.assertEqual((code, receipt["reason"]), (69, f"worktree-missing:{self.repo}"))
        self.assertIn("as new work", receipt["next_step"])   # no retry that cannot succeed
        (self.base / "moved").rename(self.repo)
        (R.completion_dir(self.route["route_id"], jobs=self.jobs) / "plan.json").write_text("{}")
        code, receipt = self.correct()
        self.assertEqual((code, receipt["state"]), (69, "not-admitted"))
        self.assertIn("continuation-source-node-unverified:plan", receipt["reason"])
        self.assertEqual((self.made(), self.launched), ([], []))


if __name__ == "__main__":
    unittest.main()
