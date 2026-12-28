#!/usr/bin/env python3
"""Exercise post-verdict replies without a live model or installed state."""
from __future__ import annotations

import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(__file__), "../tools/run-tests.py"),
                            "--direct-run", sys.executable, *sys.orig_argv[1:]])

import itertools
import json
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from review_batch_revision_fixture import PRODUCER, ROOT, ROUTE, RevisionBatchFixture
from dispatch_completion_join import exact_attempt_row
import owner_route_binding
import review_dialogue as dialogue
import route_form
from unit_continue import SessionPlan, is_review_reply, review_reply_prompt

BLOCKER = "**x:1** — concurrent replay writes a second result after restore."
PEER_BLOCKER = "**x:2** — cancellation drops the restore lock."
PEER_FOLLOWUP = "**x:3** — retry reopens the cancelled result."
SUGGESTION = "**x:1** — rename this variable for readability."


class DialogueRuntime:
    """The fixture's fake provider, taught the dialogue's replies; and the owner's dialogue command."""

    def failure_snapshot(self, command, result):
        pass  # The isolated runner already captures fixture diagnostics.

    def tearDown(self):
        pass  # The fixture's registered cleanups run before its private tmp is retired.

    def fake_dialogue_runtime(self):
        # Match the registered standard Codex owner's existing network projection.
        # Every child provider command in this fixture is the local executable below.
        self.env["AGENT_NESTED_HEADLESS_NETWORK"] = "1"
        runtime = self.base / "bin/claude"
        body = runtime.read_text()
        body = body.replace("if '--help' in sys.argv:", """if sys.argv[1:]==['auth', 'status']:
    print(json.dumps({'loggedIn': True}))
    raise SystemExit(0)
if '--help' in sys.argv:""")
        body = body.replace("with trace.open('a') as handle:", """prompt=sys.stdin.read()
with trace.open('a') as handle:""")
        body = body.replace("'node':node}", "'node':node,'prompt':prompt}")
        body = body.replace("node['id']==os.environ.get('FIXTURE_FAIL_NODE')",
                            "node['id'] in os.environ.get('FIXTURE_FAIL_NODE', '').split(',')")
        body = body.replace("out.parent.mkdir(parents=True,exist_ok=True)", """
import re
reopened=re.search(r"Write this run's result to (.+?) instead, beside it", prompt)
if reopened and node['kind']=='review-worker':
    out=pathlib.Path(reopened.group(1))
out.parent.mkdir(parents=True,exist_ok=True)""")
        body = body.replace("out.write_text(f'Fixture independent review: {verdict}.\\n')", f"""
if node['id']=='execute':
    import subprocess
    pathlib.Path('x').write_text('replay writes a second result\\n')
    subprocess.run(['git','add','x'],check=True)
    subprocess.run(['git','commit','-qm','fixture implementation'],check=True)
if node['id']=='unit':
    assert 'Post-verdict review dialogue' in prompt
    out.write_text('Reproduction: concurrent replay. Correction scope: lock the result.\\n'
                   if 'original maker' in prompt else
                   'Remaining counterexample: cancellation before restore. Closure criteria: one result.\\n')
elif verdict=='FAIL':
    findings = [{BLOCKER!r}] if node['id']=='impl-review' else [{PEER_BLOCKER!r}, {PEER_FOLLOWUP!r}]
    out.write_text('## 🔴 Must-fix issues\\n\\n' + '\\n'.join(findings) + '\\n\\n## 🟡 Suggestions\\n' + {SUGGESTION!r} + '\\n')
else:
    out.write_text(f'Fixture result: {{verdict}}.\\n')
""")
        runtime.write_text(body)

    def dialogue_command(self, request, timeout="280"):
        return [sys.executable, str(ROOT / "utilities/stage-dispatch-fallback.py"),
                "--route", str(self.path), "--node", "impl-review", "--jobs", str(self.jobs),
                "--start", "--review-dialogue", str(request), "--foreground-timeout", timeout]

    def hold_replies(self):
        """The fake provider's dialogue replies wait while the hold file exists."""
        self.hold = self.base / "hold-replies"
        runtime = self.base / "bin/claude"
        body = runtime.read_text()
        self.assertEqual(body.count("if node['id']=='unit':"), 1)
        runtime.write_text(body.replace("if node['id']=='unit':", (
            "if node['id']=='unit':\n    import time\n"
            f"    while pathlib.Path({str(self.hold)!r}).exists(): time.sleep(0.2)")))
        self.hold.touch()

    def start_held(self, brief):
        """Start a dialogue call in the background; return once it holds the dialogue with a reply reserved."""
        request = self.base / "first.json"
        request.write_text(json.dumps(brief))
        first = subprocess.Popen(self.dialogue_command(request), env=self.env, text=True, start_new_session=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: first.poll() is None and first.kill())
        record = self.output / dialogue.DIRECTORY / "impl-review.json"
        limit = time.monotonic() + 90
        while time.monotonic() < limit and first.poll() is None:
            if record.exists() and json.loads(record.read_text()).get("turns"):
                return first, record
            time.sleep(0.2)
        first.kill()
        self.fail("the first call never reserved a reply: " + "".join(first.communicate()))

    def assert_waits(self, line):
        """Branch 2: what to wait for, then the same command again; never "do not send" or BLOCKED."""
        self.assertIn("run the same command", line.lower())
        for absent in ("did not open", "do not send it again", "BLOCKED"):
            self.assertNotIn(absent, line)

    def exchange(self, brief, *, timeout="280"):
        self.request_path.write_text(json.dumps(brief))
        command = self.dialogue_command(self.request_path, timeout)
        # Keep the fixture's retry and atomicity checks, with a longer wait for dialogue calls.
        for retry in range(3):
            before = self.atomic_state()
            out = subprocess.run(command, env=self.env, text=True, capture_output=True, timeout=400)
            if out.returncode:
                self.failure_snapshot(command, out)
            receipts = [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]
            refusal = receipts[-1] if receipts else {}
            reobserve = (out.returncode == 78 and refusal.get("reason") == "prior-attempt-unverifiable"
                         and str(refusal.get("detail", "")).endswith(":attempt-descendant-unverifiable"))
            if not reobserve or retry == 2:
                break
            self.assertEqual(self.atomic_state(), before)
            print("Public CLI atomic procfs refusal before re-observation: " +
                  json.dumps(refusal, sort_keys=True), file=sys.stderr)
            time.sleep(0.2)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        receipt = json.loads(out.stdout.splitlines()[-1])
        result = receipt["review_dialogue"]
        self.assertEqual(receipt["next"], dialogue.next_step(result))
        if result["state"] in {"answered", "partial"}:
            self.assertIn(result["report"], receipt["next"])
        self.last_next = receipt["next"]
        return result, json.loads(Path(result["report"]).read_text()) if "report" in result else None

    @staticmethod
    def issue(leg, finding):
        return {"attempt": leg["attempt_id"], "basis": "counterexample", "finding": finding,
                "evidence": "Two concurrent retries on source x produce one result locally."}


class RouteDialogueTest(DialogueRuntime, RevisionBatchFixture):
    def inline_execute(self, attempt):
        # The first reviewed source belongs to a real producing-stage attempt.
        if attempt != "att-inline-execute-1":
            return super().inline_execute(attempt)

    def setUp(self):
        super().setUp()
        self.fake_dialogue_runtime()
        execute = self.run_cmd([sys.executable, str(ROOT / "utilities/stage-dispatch-fallback.py"),
                                "--route", str(self.path), "--node", "execute", "--jobs", str(self.jobs),
                                "--start", "--prompt-file", str(self.prompt)])
        self.maker = next(line.split("=", 1)[1] for line in execute.stdout.splitlines() if line.startswith("attempt_id="))
        self.run_cmd([sys.executable, str(ROOT / "utilities/dispatch_completion_join.py"), "--jobs", str(self.jobs),
                      "--parent-attempt-id", self.owner, "--timeout", "20", "--interval", "0.1",
                      "--recover-receiptless", "--attempt-id", self.maker])
        self.assertEqual(self.marker("execute")["attempt_id"], self.maker)
        self.env["FIXTURE_FAIL_NODE"] = ",".join(node["id"] for node in self.route["nodes"]
            if node["id"] == "impl-review" or node.get("parallel_anchor") == "impl-review")
        self.request_path = self.base / "dialogue.json"

    def blocking_group(self):
        first = self.launch()
        self.assertEqual(first["newly_started"], 2, first)
        self.settle(first)
        primary = next(leg for leg in first["legs"] if leg["node"] == "impl-review")
        peer = next(leg for leg in first["legs"] if leg != primary)
        for leg in (primary, peer):
            row = exact_attempt_row(self.jobs, leg["attempt_id"])
            self.assertEqual(row.metadata["note"], "completed-review-blocking")
        return first, primary, peer

    def test_first_reviewer_can_answer_with_another_blocking_reviewer(self):
        _, primary, peer = self.blocking_group()
        brief = {"issues": [self.issue(primary, BLOCKER)]}
        # While the group's other leg still runs, the dialogue waits for it; the same command then goes on.
        settled = exact_attempt_row(self.jobs, peer["attempt_id"]).status
        self.fixture_row(peer["attempt_id"], status="running")  # a seeded observation, not a live leg
        self.assertEqual(self.exchange(brief),
                         ({"state": "skipped", "reason": "independent-review-group-still-running"}, None))
        self.assert_waits(self.last_next)
        self.fixture_row(peer["attempt_id"], status=settled)
        result, report = self.exchange(brief)
        self.assertEqual(result["state"], "answered", (result, report))
        self.assertEqual(report["participants"]["reviewer"], primary["attempt_id"])
        answer = exact_attempt_row(self.jobs, report["answers"]["reviewer"]["attempt"])
        self.assertEqual(answer.metadata["continues_attempt_id"], primary["attempt_id"])

    def test_mixed_reviews_skip_and_second_reviewer_can_answer_before_correction(self):
        first, primary, peer = self.blocking_group()
        aid = peer["attempt_id"]
        exact = exact_attempt_row(self.jobs, aid)
        self.assertIn("review_artifact_sha256", exact.metadata)
        worker_inputs = [json.loads(line) for line in self.trace.read_text().splitlines()]
        first_prompt = next(item["prompt"] for item in worker_inputs if item["attempt"] == aid)
        self.assertNotIn("Post-verdict review dialogue", first_prompt)
        self.assertNotIn("Cancellation before restore", first_prompt)

        brief = {"issues": [self.issue(peer, PEER_BLOCKER), self.issue(peer, PEER_FOLLOWUP)]}
        mixed = {"issues": [self.issue(primary, BLOCKER), brief["issues"][0]]}
        before_registry = self.jobs.read_bytes()
        before_trace = self.trace.read_bytes()
        self.assertEqual(self.exchange(mixed), ({"state": "skipped", "reason": "dialogue-reviewer-ambiguous"}, None))
        self.assertEqual(self.jobs.read_bytes(), before_registry)
        self.assertEqual(self.trace.read_bytes(), before_trace)
        self.assertFalse((self.output / dialogue.DIRECTORY).exists())
        irrelevant = {"issues": [dict(brief["issues"][0], finding=SUGGESTION)]}
        self.assertEqual(self.exchange(irrelevant)[0]["state"], "skipped")
        forged = {"issues": [dict(brief["issues"][0], attempt=primary["attempt_id"])]}
        self.assertEqual(self.exchange(forged)[0]["state"], "skipped")
        before = self.historical_bytes()
        original_report = self.output / next(n for n in self.route["nodes"] if n["id"] == peer["node"])["outputs"][0]
        report_bytes = original_report.read_bytes()
        original_report.write_bytes(report_bytes + b"late replacement\n")
        self.assertEqual(self.exchange(brief)[0]["state"], "skipped")
        original_report.write_bytes(report_bytes)

        result, report = self.exchange(brief)
        self.assertEqual(result["state"], "answered", (result, report))
        self.assertEqual(report["participants"], {"maker": self.maker, "reviewer": aid})
        self.assertEqual([item["attempt"] for item in report["reviews"]], [aid])
        self.assertEqual([item["finding"] for item in report["findings"]], [PEER_BLOCKER, PEER_FOLLOWUP])
        self.assertEqual(report["reviews"][0]["sha256"], exact.metadata["review_artifact_sha256"])
        self.assertEqual(report["reviews"][0]["subject"], exact.metadata["review_subject_digest"])
        self.assertLessEqual(report["deadline"] - report["opened_at"], dialogue.SECONDS)
        self.assertEqual(set(report["answers"]), {"maker", "reviewer"})
        self.assertEqual(dialogue.read_display(self.route, ["impl-review"], time.time())["impl-review"]["replies"], 2)
        for role, answer in report["answers"].items():
            row = exact_attempt_row(self.jobs, answer["attempt"])
            self.assertEqual(row.metadata["continues_attempt_id"], report["participants"][role])
            self.assertEqual(row.metadata["worker_type"], "support")
        answer_id = report["answers"]["reviewer"]["attempt"]
        reply_inputs = [json.loads(line) for line in self.trace.read_text().splitlines()]
        reply_prompt = next(item["prompt"] for item in reply_inputs if item["attempt"] == answer_id)
        self.assertIn(PEER_BLOCKER, reply_prompt)
        self.assertNotIn(BLOCKER, reply_prompt)
        self.assertEqual(original_report.read_bytes(), report_bytes)
        original = exact_attempt_row(self.jobs, aid)
        self.assertEqual(original.raw, exact.raw)
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data, path)
        self.assertEqual(self.admission("impl-review").budget.verdict_rounds, 1)
        self.assertEqual(self.admission(peer["node"]).budget.verdict_rounds, 1)
        second, repeated = self.exchange(brief)
        self.assertEqual((result, report), (second, repeated))

        with mock.patch.dict(os.environ, self.env, clear=True):
            from worker_bootstrap import prior_round_context
            self.assertIn(result["report"], prior_round_context(self.route, "execute", self.jobs))
        self.env.pop("FIXTURE_FAIL_NODE")
        self.revise_execute(first, 2)
        (self.repo / "x").write_text("replay now has one result\n")
        closure = self.launch()
        self.assertEqual(closure["newly_started"], 2, closure)
        command = [sys.executable, str(ROOT / "utilities/dispatch_completion_join.py"), "--jobs", str(self.jobs),
                   "--parent-attempt-id", self.owner, "--timeout", "30", "--interval", "0.1", "--recover-receiptless"]
        for leg in closure["legs"]:
            command += ["--attempt-id", leg["attempt_id"]]
        self.run_cmd(command)
        self.assertEqual(original_report.read_bytes(), report_bytes)
        self.assertNotEqual(self.marker(peer["node"])["evidence"]["path"], str(original_report))
        for leg in (primary, peer):
            marker = self.marker(leg["node"])
            self.assertEqual(marker["review_independence"], "independent")
            self.assertEqual(marker["round_census"]["verdict_rounds"], 1)
        revised = [json.loads(line) for line in self.trace.read_text().splitlines()]
        revised_prompt = next(item["prompt"] for item in reversed(revised)
                              if item["node"]["id"] == peer["node"])
        self.assertNotIn("Post-verdict review dialogue", revised_prompt)
        self.assertNotIn("one result.", revised_prompt)


class MiddleCellDialogueTest(DialogueRuntime, RevisionBatchFixture):
    """The middle cell (`solo` at `standard`): one owner, launched on the route's `one-shot` node, makes the work
    and starts its one independent review. Its row carries the route by argument only: no launch binding and no
    attachment. The owner check is the real one; only the provider processes are the fixture's fake."""

    def setUp(self):
        super().setUp()  # its team route stays aside; this test composes its own middle cell
        self.fake_dialogue_runtime()
        tuples = [{"parent_harness": "codex", "parent_transport": "headless",
                   "parent_sandbox": "workspace-write", "child_harness": "claude",
                   "launch_authority": "conductor", "status": "supported",
                   "probe_source": "fixture", "probe_time": "2026-10-12T00:00:00Z",
                   "failure_class": "", "checked_worktree": str(self.repo),
                   "failure_scope": "none", "codex_command": "not-applicable",
                   "retry_on_isolated_worktree": 0}]
        candidates = {"candidates": [{"harness": harness, "transport": "headless",
                                      "surface": "registered-headless", "status": "supported",
                                      "probe_source": "fixture", "probe_time": "2026-10-12T00:00:00Z"}
                                     for harness in ("codex", "claude")]}
        self.art = self.base / ".agent_reports_cell"
        self.art.mkdir()
        for key in [key for key in self.env if key.startswith("AGENT_ARTIFACT_")]:
            self.env.pop(key)
        self.env.update(AGENT_ARTIFACT_ROOT=str(self.art), AGENT_ARTIFACT_CHECKPOINT="off",
                        AGENT_MODEL_GOVERNOR_ROOT=str(self.art / ".runtime/model-worker-governor"))
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.route = ROUTE.compose_route(
                capability="autopilot-code", capability_mode="dev", shape="solo", graph=None,
                intensity="standard", slug="middle-cell-dialogue", cwd=self.repo, artifact_root=self.art,
                spec_read="fixture", campaign_key="middle-cell-dialogue", parent_harness="codex",
                registered_headless_evidence=candidates, dispatch_evidence={"tuples": tuples},
                work_request={"text": "Lock the replayed result", "owner_harness": None})
        self.assertTrue(route_form.one_shot_review_route(self.route))
        self.assertEqual(route_form.one_shot_review_node_ids(self.route), ["impl-review"])
        self.path = self.art / ".runtime/routes" / (self.route["route_id"] + ".json")
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(self.route))
        # The owner as `dispatch-owner.py` registers a `one-shot` owner: its node tuple by argument, written on
        # its row by the wrapper, and no launch binding.
        with mock.patch.dict(os.environ, self.env, clear=True):
            bound = owner_route_binding.derive_quick_owner_binding(
                self.path, worktree=self.repo, capability="autopilot-code", capability_mode="dev",
                intensity="standard", harness="codex")
        owner = next(line for line in self.jobs.read_text().splitlines() if f"attempt_id={self.owner}," in line)
        fields = owner.split("\t")
        meta = {key: value for key, value in (item.split("=", 1) for item in fields[5].split(","))
                if not key.startswith("owner_route_")}
        meta.update(intensity="standard", capability_mode="dev", unit="_kernel/owner",
                    **{key: getattr(bound, key) for key in ("route_file", "route_id", "route_hash", "route_node",
                                                            "registry_digest", "write_scope", "completion_gate")})
        self.jobs.write_text("\t".join(fields[:5] + [",".join(f"{k}={v}" for k, v in meta.items())]) + "\n")
        with mock.patch.dict(os.environ, self.env, clear=True):
            issued = PRODUCER.begin(self.art, route_file=self.path, capability="autopilot-code",
                                    intensity="standard", require_cycle=True)
        self.route = json.loads(self.path.read_text())
        self.env.update(issued["env"])
        self.output = Path(issued["cycle_dir"]) / "artifacts"
        self.output.mkdir(parents=True, exist_ok=True)
        # The owner makes the work itself.
        (self.repo / "x").write_text("replay writes a second result\n")
        self.run_cmd(["git", "-C", str(self.repo), "commit", "-qam", "owner implementation"])
        self.env["FIXTURE_FAIL_NODE"] = "impl-review"
        self.request_path = self.base / "dialogue.json"

    def blocking_review(self):
        started = self.run_cmd([sys.executable, str(ROOT / "utilities/stage-dispatch-fallback.py"),
                                "--route", str(self.path), "--node", "impl-review", "--slug", "cell-review",
                                "--parent", self.owner_slug, "--jobs", str(self.jobs),
                                "--prompt-file", str(self.prompt), "--start"])
        aid = next(line.split("=", 1)[1] for line in started.stdout.splitlines() if line.startswith("attempt_id="))
        leg = {"attempt_id": aid, "node": "impl-review"}
        self.settle({"legs": [leg]})
        row = exact_attempt_row(self.jobs, aid)
        self.assertEqual((row.metadata["note"], row.metadata["parent_attempt_id"]),
                         ("completed-review-blocking", self.owner))
        self.assertTrue(row.metadata.get("review_artifact_sha256"))
        return leg

    def brief(self, leg):
        return {"issues": [self.issue(leg, BLOCKER)],
                "maker": {"reproduction": "Two concurrent replays after restore write two results.",
                          "correction_scope": "Hold one result lock across restore and replay."}}

    def test_the_one_shot_owner_opens_the_dialogue_and_gets_the_reviewers_answer(self):
        leg = self.blocking_review()
        owner = exact_attempt_row(self.jobs, self.owner).metadata
        self.assertFalse([key for key in owner if key.startswith("owner_route_")])
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(owner_route_binding.resolve_owner_route_lifecycle(self.jobs, owner_attempt_id=self.owner),
                             (None, "owner-route-binding-absent"))
        # The owner made the work, so it answers as the made side in its own request.
        missing, _ = self.exchange({"issues": [self.issue(leg, BLOCKER)]})
        self.assertEqual(missing, {"state": "skipped", "reason": "owner-maker-reply-missing"})
        self.assertIn("add `maker`", self.last_next)
        self.assertFalse((self.output / dialogue.DIRECTORY / "impl-review.json").exists())  # nothing reserved
        brief = self.brief(leg)
        # A second call while the first still waits for the reviewer is told to wait and send the same again.
        self.hold_replies()
        first, _ = self.start_held(brief)
        try:
            waiting, _ = self.exchange(brief)
        finally:
            self.hold.unlink()
        self.assertEqual(waiting, {"state": "skipped", "reason": "dialogue-already-running"})
        self.assert_waits(self.last_next)
        self.assertIn("already running this dialogue", self.last_next)
        out, err = first.communicate(timeout=300)
        self.assertEqual(first.returncode, 0, out + err)
        receipt = json.loads(out.splitlines()[-1])
        result = receipt["review_dialogue"]
        self.assertEqual(receipt["next"], dialogue.next_step(result))
        report = json.loads(Path(result["report"]).read_text())
        self.assertEqual(result["state"], "answered", (result, report))
        self.assertEqual(report["participants"], {"maker": self.owner, "reviewer": leg["attempt_id"]})
        self.assertEqual(report["answers"]["maker"]["origin"], self.owner)
        self.assertEqual(report["answers"]["maker"]["correction_scope"], brief["maker"]["correction_scope"])
        reply = exact_attempt_row(self.jobs, report["answers"]["reviewer"]["attempt"])
        self.assertEqual((reply.metadata["continues_attempt_id"], reply.metadata["worker_type"]),
                         (leg["attempt_id"], "support"))
        self.assertIn("Closure criteria", report["answers"]["reviewer"]["text"])
        # The same command again, as the waiting line said, gets those replies.
        self.assertEqual(self.exchange(brief), (result, report))
        self.assertEqual(self.last_next, f"Continue the existing correction. The replies are in {result['report']}.")

    def test_a_top_reviewers_model_is_refused_for_the_automatic_reply(self):
        from model_config import resolve_config
        from model_profile import resolve_declared_top

        leg = self.blocking_review()
        row = exact_attempt_row(self.jobs, leg["attempt_id"])
        harness = row.metadata["harness"]
        config, _ = resolve_config(harness, source_root=ROOT, environ=self.env)
        top = resolve_declared_top(harness, config)
        self.fixture_row(leg["attempt_id"], model=top["model"], effort=top["budget"])
        before = self.trace.read_bytes()
        result, report = self.exchange(self.brief(leg))
        self.assertEqual((result["state"], result["reason"]),
                         ("partial", "headless-main-session-only-model"), (result, report))
        self.assertEqual(set(report["answers"]), {"maker"})
        self.assertEqual(report["turns"]["reviewer"]["model"], top["model"])
        self.assertEqual(self.trace.read_bytes(), before)

    def test_a_call_cut_short_goes_on_when_its_first_request_is_sent_again(self):
        leg = self.blocking_review()
        brief = self.brief(leg)
        self.hold_replies()
        first, record = self.start_held(brief)
        os.killpg(first.pid, signal.SIGKILL)  # a tool call's time limit: nothing of the call cleans up
        first.communicate(timeout=60)
        self.hold.unlink()
        self.assertEqual(json.loads(record.read_text())["state"], "running")
        edited = dict(brief, maker=dict(brief["maker"], reproduction="Two replays write twice."))
        self.assertEqual(self.exchange(edited),
                         ({"state": "skipped", "reason": "another-dialogue-was-already-reserved"}, None))
        self.assert_waits(self.last_next)
        self.assertIn("first request file unchanged", self.last_next)
        result, report = self.exchange(brief)
        self.assertIn(result["state"], {"answered", "partial"}, (result, report))
        self.assertEqual(report["answers"]["maker"]["origin"], self.owner)
        self.assertIn(result["report"], self.last_next)


class OneShotOwnerCheckTest(unittest.TestCase):
    """The smallest form of the 12-17 incident: the dialogue's owner check against a `one-shot` owner row."""

    def test_the_owner_check_accepts_the_one_shot_owner_its_row_binds(self):
        owner = "att-one-shot-owner"
        with TemporaryDirectory() as name:
            root = Path(name).resolve()
            route = {"route_id": "rt-0123456789abcdef", "route_hash": "sha256:" + "1" * 64, "cwd": str(root),
                     "capability": "autopilot-code", "nodes": [
                         {"id": "impl-review", "kind": "review-worker", "unit": "qa/code-review",
                          "worker_type": "review", "dispatch_depth": 2, "completion_gate": "code-impl-review"},
                         {"id": "one-shot", "unit": "_kernel/owner", "worker_type": "owner", "dispatch_depth": 1,
                          "depends_on": ["impl-review"], "terminal": True}]}
            route_file = root / "route.json"
            route_file.write_text(json.dumps(route))
            jobs = root / "jobs.log"
            meta = {"attempt_id": owner, "attempt_schema_version": "2", "worker_type": "owner",
                    "unit": "_kernel/owner", "dispatch_depth": "1", "registered_worker": "1",
                    "route_file": str(route_file), "route_id": route["route_id"],
                    "route_hash": route["route_hash"], "route_node": "one-shot"}
            jobs.write_text("\t".join(("2026-12-17T00:48:00Z", "running", str(root), str(root), "owner",
                                       ",".join(f"{k}={v}" for k, v in meta.items()))) + "\n")
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": owner, "AGENT_DISPATCH_JOBS": str(jobs)}):
                self.assertEqual(dialogue._current_owner(route, route_file, jobs, owner).attempt_id, owner)
                # Another route of the same worktree is still not this owner's.
                with self.assertRaisesRegex(dialogue.Unavailable, "dialogue-owner-mismatch"):
                    dialogue._current_owner(route, root / "other-route.json", jobs, owner)


class NextStepTest(unittest.TestCase):
    """The line after a dialogue result says why (a), which branch that is (b) and what to do (c). Branches:
    1, fixing the request or the command opens it; 2, the same command again goes on once something ends;
    3, sending it again cannot help. A closed route only says so; an unlisted reason makes no claim."""

    FINAL = ["owner-route-default-outside-owner", "owner-route-jobs-unreadable", "maker-no-answer",
             "reviewer-model-unavailable", "reviewer-answer-missing", "maker-reply-did-not-register",
             *[reason for reason in dialogue.RUNTIME_REASONS if reason != dialogue.CLOSED_REASON]]
    NO_RESEND = "so do not send it again"

    @staticmethod
    def line(reason, state="skipped"):
        return dialogue.next_step({"state": state, "reason": reason, "report": "/r/impl-review.json"})

    def test_each_reason_is_in_exactly_one_branch(self):
        tables = (dialogue.REQUEST_REASONS, dialogue.COMMAND_REASONS, dialogue.RESEND_REASONS,
                  dialogue.RUNTIME_REASONS)
        for one, other in itertools.combinations(tables, 2):
            self.assertFalse(set(one) & set(other))
        self.assertEqual(set(dialogue.RESEND_REASONS), {
            "dialogue-already-running", "independent-review-group-still-running",
            "independent-review-group-not-settled", "another-dialogue-was-already-reserved"})
        self.assertIn("deadline", dialogue.RUNTIME_REASONS)  # it ends an opened dialogue, whose record stays

    def test_branch_1_names_what_to_fix_in_the_request_or_the_command(self):
        for subject, table, again in (
                ("request", dialogue.REQUEST_REASONS, "Fix it and run the same command again"),
                ("command", dialogue.COMMAND_REASONS, "Fix it and run it again")):
            for reason, (why, fix) in table.items():
                with self.subTest(reason=reason):
                    line = self.line(reason)
                    self.assertIn(f"did not open because of the {subject}: {why}.", line)
                    self.assertIn(f"It opens once you {fix}.", line)
                    self.assertIn(again + ", or continue the existing correction as it is.", line)
                    for absent in (reason, self.NO_RESEND, "BLOCKED"):
                        self.assertNotIn(absent, line)
        self.assertIn("with `--start` and that review's `--node`",
                      self.line("dialogue-needs-implementation-review-start"))

    def test_branch_2_says_what_to_wait_for_and_to_send_the_same_command_again(self):
        for reason, (why, then) in dialogue.RESEND_REASONS.items():
            with self.subTest(reason=reason):
                line = self.line(reason)
                self.assertEqual(line, f"{why[0].upper()}{why[1:]}. {then}.")
                self.assertIn("run the same command", line.lower())
                for absent in (reason, "did not open", self.NO_RESEND, "BLOCKED"):
                    self.assertNotIn(absent, line)
        self.assertIn("already running this dialogue and keeps its result", self.line("dialogue-already-running"))
        self.assertIn("once every leg has its verdict", self.line("independent-review-group-not-settled"))
        self.assertIn("first request file unchanged", self.line("another-dialogue-was-already-reserved"))

    def test_branch_3_says_sending_again_cannot_help_and_how_to_settle_a_conflict(self):
        # A cut-off dialogue is branch 3 whatever stopped it: `run` returns its ended record to every later call.
        cases = [("skipped", reason) for reason in self.FINAL] + [
            ("interrupted", reason) for reason in
            (*self.FINAL, *dialogue.REQUEST_REASONS, *dialogue.RESEND_REASONS, "launch-refused:capacity")]
        for state, reason in cases:
            head = "did not open: " if state == "skipped" else "was cut off: "
            with self.subTest(state=state, reason=reason):
                line = self.line(reason, state)
                cause = line.split(head, 1)[1].split(". ", 1)[0]
                self.assertTrue(cause and "unexpected" not in cause, line)
                self.assertIn(self.NO_RESEND + ". Continue the existing correction as the review found.", line)
                self.assertIn("record the conflict and the side you chose in your correction report", line)
                self.assertIn("put that choice on the blocker line and end BLOCKED.", line)
                self.assertNotIn("run the same command", line)
                if reason != "launch-refused:capacity":
                    self.assertNotIn(reason, line)
        self.assertIn("cut off: the dialogue's time limit ran out. Sending it again cannot reopen it",
                      self.line("deadline", "interrupted"))

    def test_a_closed_or_cancelled_route_only_says_so(self):
        closed = "this route is closed or cancelled, or this owner is being stopped."
        self.assertEqual(self.line(dialogue.CLOSED_REASON), "The dialogue did not open: " + closed)
        self.assertEqual(self.line(dialogue.CLOSED_REASON, "interrupted"), "The dialogue was cut off: " + closed)
        self.assertEqual(self.line(dialogue.CLOSED_REASON, "partial"),
                         "The dialogue was cut off: " + closed + " The replies it got are in /r/impl-review.json.")

    def test_an_unlisted_reason_is_named_by_its_code_with_no_claim_about_sending_again(self):
        cases = {"launch-refused:capacity": "`launch-refused:capacity`"}
        for text in ("[Errno 11] Resource temporarily unavailable", "'route_id'", "Expecting value: line 1", ""):
            cases[text] = "an unexpected runtime error (see `reason`)"
        for reason, cause in cases.items():
            with self.subTest(reason=reason):
                line = self.line(reason)
                self.assertTrue(line.startswith(f"The dialogue did not open: {cause}. Continue the existing "
                                                "correction as the review found."), line)
                self.assertIn("end BLOCKED.", line)
                for absent in (self.NO_RESEND, "not caused by the request", "run the same command"):
                    self.assertNotIn(absent, line)
                if reason and cause.startswith("an unexpected"):
                    self.assertNotIn(reason, line)

    def test_replies_point_at_their_report(self):
        report = "/cycle/artifacts/_internal/review-dialogue/impl-review.json"
        self.assertEqual(dialogue.next_step({"state": "answered", "reason": "both-replied", "report": report}),
                         f"Continue the existing correction. The replies are in {report}.")
        partial = dialogue.next_step({"state": "partial", "reason": "deadline", "report": report})
        self.assertTrue(partial.startswith(f"Continue the existing correction. The replies are in {report}."))
        self.assertIn("Not every reply is complete (the dialogue's time limit ran out)", partial)
        empty = dialogue.next_step({"state": "partial", "reason": "dialogue-needs-specific-evidence", "report": report})
        self.assertIn("Not every reply is complete (a reply was empty or too long to use)", empty)

    def test_an_unreadable_brief_and_a_held_dialogue_are_named(self):
        with TemporaryDirectory() as name:
            root = Path(name).resolve()
            brief = root / "brief.json"
            brief.write_text("not json")
            args = SimpleNamespace(action="start", jobs=root / "jobs.log", route=root / "route.json",
                                   parent_attempt_id="owner", review_dialogue=brief, foreground_timeout=480)
            node = {"id": "impl-review", "kind": "review-worker", "completion_gate": "code-impl-review"}
            route = {"route_id": "review-route", "route_hash": "hash", "capability": "autopilot-code",
                     "artifact_root": str(root)}
            env = {"AGENT_ARTIFACT_OUTPUT_DIR": str(root), "AGENT_ARTIFACT_CYCLE_ID": "cycle"}
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(dialogue, "_current_owner", return_value=SimpleNamespace(attempt_id="owner")), \
                 mock.patch.object(dialogue.artifact_producer, "prepare_route_artifact_env", return_value=env), \
                 mock.patch.object(dialogue.artifact_producer, "read_cycle_record", return_value={"state": "open"}), \
                 mock.patch.object(dialogue.artifact_producer, "require_cycle_output"):
                with self.assertRaisesRegex(dialogue.Unavailable, "^dialogue-brief-invalid$"):
                    dialogue.run(args, route, node)
                brief.write_text(json.dumps({"issues": [{"attempt": "reviewed"}]}))
                held = dialogue._path(root, "impl-review")
                with dialogue._lock(held), self.assertRaisesRegex(dialogue.Unavailable, "^dialogue-already-running$"):
                    dialogue.run(args, route, node)


class AdvisoryBoundaryTest(unittest.TestCase):
    def test_blocker_quote_must_include_a_location_and_be_in_the_blocking_section(self):
        text = f"## 🔴 Must-fix issues\n{BLOCKER}\n## 🟡 Suggestions\n{SUGGESTION}\n"
        self.assertTrue(dialogue._blocking_quote(BLOCKER, text))
        self.assertFalse(dialogue._blocking_quote(SUGGESTION, text))
        self.assertFalse(dialogue._blocking_quote("replay writes a second result after restore.", text))

    def test_same_reply_prompt_for_fresh_or_resumed_sessions_and_three_actors(self):
        report = {"findings": [], "reviews": [{"report": "first.md"}], "prior_reviews": [],
                  "maker_evidence": {"path": "implementation.md"}, "answers": {"maker": {"text": "condition"}}}
        task = dialogue.reply_prompt(report, "reviewer")
        self.assertIn("Remaining counterexample".lower(), task)
        self.assertIn("condition", task)
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                resume = SessionPlan("resumed", "", "original-session", "")
                fresh = SessionPlan("fresh", "session-missing", "", "")
                self.assertTrue(review_reply_prompt(resume, task).endswith(task))
                self.assertTrue(review_reply_prompt(fresh, task).endswith(task))
                expected = {"caller": "owner", "origin": "independent", "harness": harness, "model": "fixture-model",
                            "route_id": "rt-advice", "route_hash": "hash"}
                reply = {"caller_attempt_id": "owner", "worker_type": "support", "capability": "unit",
                         "continues_attempt_id": "independent", "route_id": "rt-advice", "route_hash": "hash",
                         "harness": harness, "model": "fixture-model"}
                self.assertTrue(dialogue._validate_reply_row(SimpleNamespace(metadata=reply), expected))
                self.assertFalse(dialogue._validate_reply_row(
                    SimpleNamespace(metadata=dict(reply, worker_type="review")), expected))
                self.assertFalse(dialogue._validate_reply_row(
                    SimpleNamespace(metadata=dict(reply, continues_attempt_id="unrelated")), expected))

    def test_user_named_explore_unit_keeps_its_ordinary_continuation(self):
        args = SimpleNamespace(unit="general/explore", continues_attempt_id="original", jobs_path=Path("/synthetic/jobs"))
        route = {"slug": "review-reply-not-reserved", "route_id": "rt-unit", "cwd": "/synthetic/repo",
                 "artifact_root": "/synthetic/artifacts"}
        row = SimpleNamespace(raw="now\tdone\trepo\t/synthetic/repo\texplore\t",
                              metadata={"capability": "unit", "worker_type": "support", "route_id": "rt-unit"})
        with mock.patch("unit_ephemeral.is_scratch_root", return_value=True), \
             mock.patch("dispatch_completion_join.exact_attempt_row", return_value=row):
            self.assertFalse(is_review_reply(route, args))
            row.metadata.update(capability="autopilot-code", worker_type="review", route_id="rt-reviewed")
            self.assertTrue(is_review_reply(route, args))

    def test_recurrence_names_the_preceding_verdict_and_allows_a_moved_location(self):
        node = {"id": "impl-review", "kind": "review-worker", "completion_gate": "code-impl-review"}
        route = {"route_id": "current", "capability": "autopilot-code", "nodes": [node]}
        prior = dict(route, route_id="preceding")
        leads = [("done", {"attempt_id": aid, "route_id": generation, "note": "completed-review-blocking",
                           "worker_type": "review", "launch_started": "1"})
                 for aid, generation in (("previous-review", "preceding"), ("new-review", "current"))]
        owner = SimpleNamespace(attempt_id="maker")
        reviewer = SimpleNamespace(attempt_id="new-review", metadata={"route_node": node["id"]})
        current = {"attempt": "new-review", "subject": "changed", "epoch": "2", "node": node["id"]}
        old = {"attempt": "previous-review", "subject": "original", "epoch": "1", "node": node["id"]}
        moved = BLOCKER.replace("x:1", "x:11")
        request = {"issues": [{"attempt": "new-review", "finding": moved, "basis": "repeated-condition",
                               "previous_finding": BLOCKER, "evidence": "Concurrent replay still duplicates restore."}],
                   "maker": {"reproduction": "Replay concurrently after restore.", "correction_scope": "Result lock."}}
        with TemporaryDirectory() as name:
            jobs = Path(name) / "jobs.log"
            jobs.touch()
            with mock.patch("worker_bootstrap._lineage_rows", return_value={node["id"]: leads}), \
                    mock.patch.object(dialogue, "verified_route_lineage", return_value=[route, prior]), \
                    mock.patch.object(dialogue, "_maker", return_value=(owner, None)), \
                    mock.patch.object(dialogue, "_verdict", side_effect=[
                        (reviewer, current, f"## Blocking findings\n{moved}\n"),
                        (None, old, f"## Blocking findings\n{BLOCKER}\n")]) as checked:
                data = dialogue._collect(route, node, jobs, request, owner)
        self.assertEqual([call.args[3] for call in checked.call_args_list], ["new-review", "previous-review"])
        self.assertEqual(data["prior_reviews"], [old])
        self.assertEqual(data["findings"][0]["previous_attempt"], "previous-review")

    def test_partial_reply_and_deadline_leave_the_saved_answer_for_correction(self):
        node = {"id": "impl-review", "kind": "review-worker", "completion_gate": "code-impl-review"}
        route = {"route_id": "review-route", "route_hash": "hash", "capability": "autopilot-code"}
        owner = SimpleNamespace(attempt_id="owner", metadata={})
        proof = {"findings": [], "reviews": [], "prior_reviews": [], "maker_evidence": None, "direct": None,
                 "maker": SimpleNamespace(attempt_id="made"), "reviewer": SimpleNamespace(attempt_id="reviewed")}
        with TemporaryDirectory() as name:
            root = Path(name)
            route["artifact_root"] = str(root)
            brief = root / "brief.json"
            brief.write_text(json.dumps({"issues": [{"attempt": "reviewed"}]}))
            args = SimpleNamespace(action="start", jobs=root / "jobs.log", route=root / "route.json",
                                   parent_attempt_id="owner", review_dialogue=brief, foreground_timeout=480)
            env = {"AGENT_ARTIFACT_OUTPUT_DIR": str(root), "AGENT_ARTIFACT_CYCLE_ID": "cycle"}
            with mock.patch.dict(os.environ, env), mock.patch.object(dialogue, "_current_owner", return_value=owner), \
                 mock.patch.object(dialogue.artifact_producer, "prepare_route_artifact_env", return_value=env), \
                 mock.patch.object(dialogue.artifact_producer, "read_cycle_record", return_value={"state": "open"}), \
                 mock.patch.object(dialogue.artifact_producer, "require_cycle_output"), \
                 mock.patch.object(dialogue.route_parent_close, "intent", return_value=None), \
                 mock.patch.object(dialogue.route_parent_close, "row_requested", return_value=False), \
                 mock.patch("dispatch_owner_input.correction_after", return_value=False), \
                 mock.patch.object(dialogue, "_collect", return_value=proof), \
                 mock.patch.object(dialogue, "_reply", side_effect=[
                     {"status": "answered", "text": "Verified the reproduction."}, dialogue.Unavailable("deadline")]) as reply:
                first = dialogue.run(args, route, node)
                replay = dialogue.run(args, route, node)
                self.assertEqual(first, replay)
                self.assertEqual([call.args[4] for call in reply.call_args_list], ["maker", "reviewer"])
                report = json.loads(Path(first["report"]).read_text())
                self.assertEqual((report["state"], report["reason"]), ("partial", "deadline"))
                self.assertEqual(set(report["answers"]), {"maker"})


if __name__ == "__main__":
    unittest.main()
