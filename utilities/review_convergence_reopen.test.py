#!/usr/bin/env python3
"""A solo review whose convergence ended opens again only on a correction the parent session sent (CONVENTIONS §1.1).

The route is really composed, the correction goes through the real owner input and replacement claim, and the
review start is the owner's own command (`stage-dispatch-fallback.py --start`); only the model launch is replaced.
The three ledgers are the verdict shapes of three real solo routes that ended unreviewed on 2026-12-29.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import base64
import contextlib
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


STAGE = _load("stage_dispatch_fallback_for_reopen", "stage_dispatch_fallback.test.py")
FORM = _load("route_form_for_reopen", "route_form.test.py")
F, R = STAGE.F, STAGE.R
import dispatch_completion_join as JOIN  # noqa: E402
import dispatch_contract as DC  # noqa: E402
import dispatch_owner_input as INPUT  # noqa: E402
import dispatch_replacement as REPLACEMENT  # noqa: E402
import review_convergence as CONV  # noqa: E402
import review_source_subject as SUBJECT  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402

setUpModule, tearDownModule = STAGE.setUpModule, STAGE.tearDownModule
PARENT = "fixture-parent"


def every(rnd, *numbers, status="closed"):
    return {(rnd, f"F{n}"): status for n in numbers}


# (what each verdict said of earlier findings, what it opened); a finding is (round, id)
SHAPES = {
    "repeat, three left": ([
        ({}, {"F1": "first", "F2": "first", "F3": "first"}),
        (every(0, 1, 2, 3), {"F4": "delta", "F5": "delta"}),
        (every(1, 4, 5, status="open"), {"F6": "delta"}),
        ({**every(1, 4, 5, status="open"), **every(2, 6)}, {"F7": "delta"}),
    ], [(1, "F4"), (1, "F5"), (3, "F7")]),
    "expansion, one left": ([
        ({}, {f"F{n}": "first" for n in range(1, 9)}),
        (every(0, *range(1, 9)), {"F9": "delta", "F10": "delta"}),
        ({**every(1, 9, 10), **every(0, 1, status="regressed")}, {"F11": "delta", "F12": "delta"}),
        ({**every(0, 1), **every(2, 11, 12)}, {"F13": "delta"}),
    ], [(3, "F13")]),
    "repeat, two left": ([
        ({}, {f"F{n}": "first" for n in range(1, 9)}),
        ({**every(0, 1, 2, 3, 4, 5, 6, 8), **every(0, 7, status="open")}, {"F9": "delta", "F10": "delta", "F11": "late"}),
        ({**every(0, 7, status="open"), **every(1, 9, 10, 11)}, {"F12": "delta", "F13": "delta"}),
        ({**every(0, 7, status="open"), **every(2, 12, 13)}, {"F14": "delta"}),
    ], [(0, "F7"), (3, "F14")]),
}


class Work:
    """One solo·standard route: its owners, its review verdicts and the source they judge."""

    def __init__(self, case):
        self.case = case
        self.base = STAGE.FallbackTest("test_cross_harness_direct_precedes_inline")
        self.base.setUp()
        case.addCleanup(self.base.tearDown)
        case.enterContext(self.base.dispatch_env(CODEX_THREAD_ID=PARENT, AGENT_DISPATCH_ATTEMPT_ID=""))
        for patch in (mock.patch.object(REPLACEMENT, "_reuse_snapshot", return_value={
                          "completed": [], "cycle_id": "cyc-fixture", "producer_id": "prod-fixture", "gate_releases": []}),
                      patch_split(DC, "attempt_process_quiescence", return_value=SimpleNamespace(
                          state="quiescent", reason="process-absent")),
                      mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None)):
            case.enterContext(patch)
        self.jobs, self.repo, self.art = self.base.jobs, self.base.repo, self.base.art
        self.jobs.write_text("")
        self.route = R.compose_route(
            capability="autopilot-code", capability_mode="dev", shape="solo", graph=None, slug="reopen-fixture",
            cwd=self.repo, artifact_root=self.art, spec_read="fixture", signals=["shared-contract"], unassigned=True,
            registered_headless_evidence=FORM.T.registered_headless(),
            dispatch_evidence={"tuples": [self.base.tuple(name, "supported") for name in ("codex", "claude")]},
            work_request={"text": "Change one thing", "owner_harness": None})
        self.path = self.base.art.parent / "route.json"
        self.path.write_text(json.dumps(self.route))
        self.review = next(node for node in self.route["nodes"] if node["id"] == "impl-review")
        self.rounds, self.commits, self.owner = [], 0, None
        self.new_owner("att-owner-one")

    def stamp(self):
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def write(self, meta, status="done"):
        """Append this attempt's row, or replace the one it has."""
        lines = [line for line in self.jobs.read_text().splitlines()
                 if not DC.row_has_attempt(line.split("\t")[5], meta["attempt_id"])]
        lines.append("\t".join((self.stamp(), status, str(self.repo), str(self.repo), meta["attempt_id"][:20],
                                ",".join(f"{key}={value}" for key, value in meta.items()))))
        self.jobs.write_text("\n".join(lines) + "\n")

    def meta(self, attempt, node, worker, depth):
        return {"attempt_schema_version": "2", "dispatch_depth": depth, "transport": "headless",
                "execution_surface": "registered-headless", "registered_worker": "1", "harness": "codex",
                "fallback_hop": "same-harness-headless", "attempt_id": attempt, "worker_type": worker,
                "route_id": self.route["route_id"], "route_hash": self.route["route_hash"], "route_node": node,
                "route_file": str(self.path), "artifact_root": str(self.art)}

    # -- owners
    def new_owner(self, attempt, claim=None):
        args = SimpleNamespace(attempt_id=attempt, jobs_path=self.jobs, worktree=str(self.repo),
                               route_id=self.route["route_id"], route_node="one-shot", launch_lifecycle="detached",
                               replacement_input_argv=["--start", "--attempt-id", attempt, "--prompt-text", "the task"])
        self.owner = {**self.meta(attempt, "one-shot", "owner", "1"), "parent_sid": PARENT, "launch_started": "1",
                      "launch_claimed": "1", "capability": "autopilot-code", "runtime_sandbox": "workspace-write",
                      **(claim or {}),
                      **DC.parse_registry_metadata(REPLACEMENT.seal_launch_input(args, "codex", "the task"))}
        self.write(self.owner, "open")
        INPUT.initialize_owner_input(self.jobs, attempt, "codex-next-turn")

    def end_owner(self, verdict="FAIL", **ended):
        report = self.art / f"{self.owner['attempt_id']}.md"
        report.write_text("what is left\n")
        log = self.art.parent / f"{self.owner['attempt_id']}.jsonl"
        log.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text":
            f"artifact: {report}\nverdict: {verdict}\nblocker: see the report"}}) + "\n" + json.dumps({"type": "turn.completed"}) + "\n")
        self.owner.update({"note": f"dead-worker-{verdict.lower()}", "failure_class": verdict.lower(),
                           "log_file": str(log), **ended})
        self.write(self.owner)
        return report

    def correct(self, text, **env):
        with mock.patch.dict(os.environ, env):
            kept = INPUT.submit(self.jobs, self.owner["attempt_id"], text)
        self.case.assertTrue(kept["retained"])

    def restart(self):
        """The runtime's own claim on the ended owner, and the row of the owner it launches."""
        record = REPLACEMENT.claim(self.jobs, self.owner["attempt_id"])
        prior = record["original_attempt_id"]
        self.new_owner(record["replacement_attempt_id"], {
            "automatic_retry_of": prior, "replacement_original_attempt_id": prior, "replacement_ordinal": "1",
            "replacement_family_id": record["family_id"], "replacement_claim_digest": REPLACEMENT._digest(record)})
        return record["proof"]["death_kind"]

    def corrected_restart(self, text="fix the cause, not the symptom"):
        self.correct(text)
        self.case.assertEqual(self.restart(), REPLACEMENT.CORRECTED)

    # -- the source and its reviews
    def change(self):
        self.commits += 1
        (self.repo / "x").write_text(f"source {self.commits}\n")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qam", f"source {self.commits}"], check=True)

    def qid(self, item):
        return CONV.qualify(self.rounds[item[0]], item[1])

    def verdict(self, prior=None, opened=None):
        """One finished review of the source as it is now: PASS when `opened` is None."""
        attempt = "att-" + hashlib.sha256(f"review-{len(self.rounds)}".encode()).hexdigest()[:40]
        meta = {**self.meta(attempt, "impl-review", "review", "2"), "parent_attempt_id": self.owner["attempt_id"],
                "launch_started": "1",
                **SUBJECT.seal_attempt(self.jobs, self.route, self.review, attempt, worktree=self.repo)}
        if opened is None:
            meta.update(note="completed-marker", failure_class="pass")
        else:
            report = self.art / f"{attempt}.md"
            report.write_text("🔴 blocked\n\n```review-ledger\n" + json.dumps({
                "prior": {self.qid(item): status for item, status in (prior or {}).items()},
                "findings": [{"id": name, "blocking": True, "origin": origin, "requirement": "Done",
                              "title": f"title of {name}"} for name, origin in opened.items()]}) + "\n```\n")
            meta.update(note="completed-review-blocking", failure_class="fail",
                        review_artifact_b64=base64.urlsafe_b64encode(str(report).encode()).decode().rstrip("="),
                        review_artifact_sha256=hashlib.sha256(report.read_bytes()).hexdigest())
        self.rounds.append(attempt)
        self.write(meta)

    def run_to_the_end(self, shape):
        """The real shape's four blocking verdicts, each on corrected source, all started by this owner."""
        rounds, left = SHAPES[shape]
        for prior, opened in rounds:
            self.case.assertEqual(self.budget().state, "admit")
            self.verdict(prior, opened)
            self.change()
        return [self.qid(item) for item in left]

    def budget(self):
        return F.DISPATCH_NODE.admit_round(self.route, self.review, self.jobs, record_auto_revisions=False).budget

    def start(self):
        """The owner's one start command for its review: (exit, its output, the launched review's round text)."""
        briefs = []

        def launch(_args, _command, **_policy):
            briefs.append(F.direct_env().get("AGENT_DISPATCH_RETRY_BRIEF", ""))
            return SimpleNamespace(returncode=0, stderr="",
                                   stdout="check=ok\nregistered=1\nstarted=1\nchild_spawned=1\n")
        os.environ.pop("AGENT_DISPATCH_RETRY_BRIEF", None)
        live = dict(self.owner, pid=str(self.base.owner.pid), pid_start=str(DC.process_start_ticks(self.base.owner.pid)))
        self.write(live, "open")
        before = self.jobs.read_bytes()
        argv = ["stage-dispatch-fallback.py", "--route", str(self.path), "--node", "impl-review", "--start",
                "--parent", live["attempt_id"][:20], "--jobs", str(self.jobs)]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": live["attempt_id"],
                                             "AGENT_DISPATCH_SELF_SLUG": live["attempt_id"][:20]}), \
                mock.patch.object(F, "run_wrapper", side_effect=launch), \
                mock.patch.object(F, "watch_launched_attempt", return_value=("observed", {})), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(output):
            code = F._dispatch(F.LAUNCH_TUPLE.ReportOnlyObservation())
        self.case.assertEqual(self.jobs.read_bytes(), before)
        return code, output.getvalue(), "".join(briefs)

    def notice(self, **options):
        receipt = {"job_registry": str(self.jobs), "children": [
            {"attempt_id": self.owner["attempt_id"], "required_action": "inspect-done-failure"}]}
        return JOIN.completion_followup_text(receipt, jobs=str(self.jobs), **options), receipt


class ReopenTest(unittest.TestCase):
    def refused(self, work, reason="review-round-budget-exhausted"):
        code, output, brief = work.start()
        self.assertEqual((code, brief), (65, ""), output)
        self.assertIn("reason=" + reason, output)
        self.assertIn("child_spawned=0", output)
        return output

    def ended(self, shape="repeat, three left", verdict="FAIL"):
        work = Work(self)
        left = work.run_to_the_end(shape)
        self.refused(work)
        report = work.end_owner(verdict)
        return work, left, report

    def test_a_parents_correction_gets_the_corrected_content_reviewed_again(self):
        for shape in SHAPES:
            with self.subTest(shape=shape):
                work, left, _report = self.ended(shape)
                work.corrected_restart()
                work.change()
                code, output, brief = work.start()
                self.assertEqual(code, 0, output)
                self.assertIn("child_spawned=1", output)
                listed = next(line for line in brief.splitlines() if "Open blocking findings to report on" in line)
                self.assertEqual([part.split("`")[1] for part in listed.split(": ", 1)[1].split(", ")], left)
                self.assertNotIn("open through", listed)
                self.assertIn("This is a correction round, not a fresh pass.", brief)
                self.assertIn("Delta since that review", brief)
                self.assertNotIn("independent first review", brief)
                self.assertNotIn("last independent check", brief)
                budget = work.budget()
                self.assertEqual((budget.state, budget.round_kind, budget.episode_verdicts, budget.cap),
                                 ("admit", "closure-check", 1, 2))

    def test_unchanged_content_starts_nothing_and_keeps_the_correction_for_the_change(self):
        work, _left, _report = self.ended()
        # back to the bytes the last verdict judged: what the owner did after it is undone
        subprocess.run(["git", "-C", str(work.repo), "reset", "-q", "--hard", "HEAD~1"], check=True)
        self.refused(work)
        work.end_owner()
        work.corrected_restart()
        output = self.refused(work, "review-subject-unchanged")
        self.assertIn("required_action=resolve-review-findings", output)
        work.change()
        self.assertEqual(work.start()[0], 0)

    def test_only_the_parents_correction_opens_it(self):
        def capacity(work):
            work.end_owner(note="dead-capacity", failure_class="capacity")
            with mock.patch("codex_dispatch_terminal.inspect_terminal_attempt",
                            return_value={"state": "absent", "failure_class": ""}):
                return work.restart()

        def automatic(work):
            work.end_owner("BLOCKED")
            return work.restart()

        def by_a_worker(work):
            work.end_owner()
            work.correct("open my review again", AGENT_DISPATCH_ATTEMPT_ID="att-some-worker")
            return work.restart()

        def by_another_session(work):
            work.end_owner()
            work.correct("open it", CODEX_THREAD_ID="another-session")
            return work.restart()

        for restart, kind in ((capacity, "capacity"), (automatic, REPLACEMENT.OBSERVED),
                              (by_a_worker, REPLACEMENT.CORRECTED), (by_another_session, REPLACEMENT.CORRECTED)):
            with self.subTest(restart=restart.__name__):
                work = Work(self)
                work.run_to_the_end("repeat, three left")
                self.assertEqual(restart(work), kind)
                work.change()
                output = self.refused(work)
                self.assertIn("a correction your parent session sends", output)
                # the parent's correction to that same owner's successor still opens it
                work.end_owner()
                work.corrected_restart()
                work.change()
                self.assertEqual(work.start()[0], 0)

    def test_a_correction_from_before_the_list_ended_opens_nothing(self):
        work = Work(self)
        rounds, _left = SHAPES["repeat, three left"]
        for prior, opened in rounds[:2]:
            work.verdict(prior, opened)
            work.change()
        work.end_owner()
        work.corrected_restart()
        for prior, opened in rounds[2:]:
            work.change()
            work.verdict(prior, opened)
        work.change()
        self.refused(work)
        # one sent to this owner before its last check started, never delivered, is not an answer to that check
        path = INPUT._path(work.jobs, work.owner["attempt_id"])
        work.end_owner()
        work.correct("sent early")
        value = json.loads(path.read_text())
        value["requests"][0]["events"][0]["time"] -= 3600
        path.write_text(json.dumps(value))
        self.assertEqual(work.restart(), REPLACEMENT.CORRECTED)
        work.change()
        self.refused(work)

    def test_one_correction_is_one_episode(self):
        work, left, _report = self.ended()
        work.corrected_restart()
        for verdict_number, state in enumerate(("cause-check", "terminal")):
            work.change()
            self.assertEqual(work.start()[0], 0)
            # nothing closed: a stall, then the one last check of this episode blocks too
            work.verdict(dict.fromkeys(SHAPES["repeat, three left"][1], "open"), {})
            work.change()
            self.assertEqual(work.budget().review_convergence.state, state, verdict_number)
        self.refused(work)
        work.end_owner()
        self.assertEqual([qid for conv in CONV.ended_for_owner(work.route, work.jobs, work.owner["attempt_id"])
                          for qid, _carried, _title in conv.open_findings], left)
        # the parent's next correction opens one more
        work.corrected_restart("take the other design")
        work.change()
        self.assertEqual(work.start()[0], 0)
        self.assertEqual(work.budget().episode_verdicts, 1)

    def test_a_pass_of_the_new_episode_ends_the_list(self):
        work, _left, _report = self.ended()
        work.corrected_restart()
        work.change()
        self.assertEqual(work.start()[0], 0)
        work.verdict()
        budget = work.budget()
        self.assertEqual((budget.review_convergence.open_list, budget.review_convergence.last_pass), (False, True))
        self.assertEqual(CONV.ended_for_owner(work.route, work.jobs, work.owner["attempt_id"]), [])
        evidence = work.art / "review-pass.md"
        evidence.write_text("independent PASS")
        meta = DC.parse_registry_metadata(work.jobs.read_text().splitlines()[-1].split("\t")[5])
        R._publish_completion_locked(work.route, work.review, "impl-review", evidence, jobs=work.jobs,
                                     attempt_id=work.rounds[-1], attempt_metadata=meta)
        from capability_route_close import owner_executed_terminal, owner_terminal_prerequisites
        owner = next(node for node in work.route["nodes"] if owner_executed_terminal(node))
        self.assertEqual(owner_terminal_prerequisites(work.route, owner, work.jobs), {})


def sent_followups(receipt, jobs):
    """Every wording a matcher that goes by the text accepts, the current one first (`COMPLETION_MATCH_VARIANTS`)."""
    import notice_text
    return JOIN.with_sent_wordings(JOIN.completion_followup_text(receipt, jobs=str(jobs), lang=lang, **options)
                                   for lang in notice_text.languages() for options in JOIN.COMPLETION_MATCH_VARIANTS)


class NoticeTest(unittest.TestCase):
    def test_an_owner_that_ended_on_the_ended_review_is_told_what_a_correction_does(self):
        for verdict in ("FAIL", "BLOCKED"):
            with self.subTest(verdict=verdict):
                work = Work(self)
                left = work.run_to_the_end("repeat, three left")
                report = work.end_owner(verdict)
                text, receipt = work.notice()
                self.assertIn(f"Owner {work.owner['attempt_id']} ended {verdict}: its independent review still blocks", text)
                self.assertIn(f"Read the owner's result at {report}.", text)
                self.assertIn("Findings still open: " + ", ".join(
                    f"`{qid}` (title of {qid.split('.')[1]})" for qid in left) + ".", text)
                self.assertIn("the corrected content then gets its independent review again.", text)
                from parent_next_directive import correction_command, resume_command
                self.assertIn(correction_command(work.owner["attempt_id"], work.jobs, agent_home=HERE.parent)
                              + " --message-file <fix file>", text)
                # a FAIL can also be accepted or stopped: the start handle its notice gave before is still there
                self.assertEqual(resume_command(work.path, work.jobs, agent_home=HERE.parent) in text, verdict == "FAIL")
                self.assertNotIn("ask the person only what they must decide", text)
                # what the previous release delivered for this same end stays recognizable, answered or not
                before = work.notice(legacy_refusal_tail=True)[0]
                self.assertEqual("ask the person only what they must decide" in before, verdict == "BLOCKED")
                owner = work.owner["attempt_id"]
                work.correct("fix it at the source")
                self.assertNotIn("Findings still open", work.notice()[0])
                variants = sent_followups(receipt, work.jobs)
                self.assertIn(text, variants)
                self.assertIn(before, variants)
                # ... and after the work went on: the notice is read as of that owner's own end
                work.restart()
                work.change()
                work.verdict()
                self.assertNotEqual(work.owner["attempt_id"], owner)
                self.assertIn(text, sent_followups(receipt, work.jobs))

    def test_every_other_end_keeps_its_notice(self):
        # a decision only the person can make: BLOCKED before the review ended, or on work a correction opened again
        work = Work(self)
        rounds, _left = SHAPES["repeat, three left"]
        work.verdict(*rounds[0])
        work.end_owner("BLOCKED")
        text = work.notice()[0]
        self.assertIn("Answer or unblock it; ask the person only what they must decide. Run:", text)
        self.assertEqual(text, work.notice(legacy_refusal_tail=True)[0])
        for verdict in ("BLOCKED", "FAIL"):
            work = Work(self)
            work.run_to_the_end("repeat, three left")
            work.end_owner()
            work.corrected_restart()
            work.end_owner(verdict)
            text = work.notice()[0]
            self.assertNotIn("Findings still open", text)
            self.assertEqual(text, work.notice(legacy_refusal_tail=True)[0])


if __name__ == "__main__":
    unittest.main()
