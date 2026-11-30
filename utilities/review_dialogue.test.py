#!/usr/bin/env python3
"""Exercise post-verdict replies without a live model or installed state."""
from __future__ import annotations

import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(__file__), "../tools/run-tests.py"),
                            "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from review_batch_revision_fixture import ROOT, RevisionBatchFixture
from dispatch_completion_join import exact_attempt_row
import review_dialogue as dialogue
from unit_continue import SessionPlan, is_review_reply, review_reply_prompt

BLOCKER = "**x:1** — concurrent replay writes a second result after restore."
PEER_BLOCKER = "**x:2** — cancellation drops the restore lock."
PEER_FOLLOWUP = "**x:3** — retry reopens the cancelled result."
SUGGESTION = "**x:1** — rename this variable for readability."


class RouteDialogueTest(RevisionBatchFixture):
    def failure_snapshot(self, command, result):
        pass  # The isolated runner already captures fixture diagnostics.

    def tearDown(self):
        pass  # The fixture's registered cleanups run before its private tmp is retired.

    def inline_execute(self, attempt):
        # The first reviewed source belongs to a real producing-stage attempt.
        if attempt != "att-inline-execute-1":
            return super().inline_execute(attempt)

    def setUp(self):
        super().setUp()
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

    def exchange(self, brief, *, timeout="280"):
        self.request_path.write_text(json.dumps(brief))
        command = [sys.executable, str(ROOT / "utilities/stage-dispatch-fallback.py"),
                   "--route", str(self.path), "--node", "impl-review", "--jobs", str(self.jobs),
                   "--start", "--review-dialogue", str(self.request_path), "--foreground-timeout", timeout]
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
        self.assertEqual(receipt["next"], "Continue the existing correction.")
        result = receipt["review_dialogue"]
        return result, json.loads(Path(result["report"]).read_text()) if "report" in result else None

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

    @staticmethod
    def issue(leg, finding):
        return {"attempt": leg["attempt_id"], "basis": "counterexample", "finding": finding,
                "evidence": "Two concurrent retries on source x produce one result locally."}

    def test_first_reviewer_can_answer_with_another_blocking_reviewer(self):
        _, primary, _ = self.blocking_group()
        result, report = self.exchange({"issues": [self.issue(primary, BLOCKER)]})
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
