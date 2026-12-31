#!/usr/bin/env python3
"""A review whose verdict the runtime cannot read is no PASS, and the same reviewer's FAIL is the result."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
from pathlib import Path
import subprocess
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import dispatch_attempt_policy as P
import dispatch_completion_join as J
import dispatch_contract as D
import dispatch_supervision as SUP
import review_round_cap as ROUND
import codex_dispatch_terminal as T
from codex_dispatch_terminal import artifact_declared_verdict, inspect_terminal_attempt

spec = importlib.util.spec_from_file_location("verdict_record_fixture", ROOT / "utilities/dispatch_completion_marker.test.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
R = fixture.ROUTE
AID, OWNER = "att-verdict-review", "att-verdict-owner"
SID = "11111111-2222-3333-4444-555555555555"
REFUSED = "completion-evidence-verdict-not-pass"
FAILING_REPORTS = {
    "heading, value on the same line": "## 평결: FAIL\n\n막는 문제 2건\n",
    "heading, value two lines below": "## 📋 Code Review Results\n\n**Verdict** 🔴 2 issues (2 major)\n\n## 평결\n\nFAIL. 이전 차단 3건\n",
    "verdict tokens only": "## 📋 Code Review Results\n\n**Verdict** 🔴 2 issues (2 major)\n",
    "bold line, no heading": "**평결: FAIL**\n",
    "table cell": "| 평결 | FAIL |\n|---|---|\n",
    "other Korean label": "## 판정: FAIL\n",
    "closed review verdict": "최종 판정: 수정 후 병합 — head 0483a5553\n",
    "Korean value": "## 평결: 불합격\n",
    "emoji before the value": "## Verdict: 🔴 FAIL\n",
    "dash instead of colon": "## 평결 — FAIL\n",
    "numbered heading": "## 1. 평결: FAIL\n",
    "heading past the first 4096 characters": "가" * 4100 + "\n## 평결: FAIL\n",
}

OTHER = "att-10b87ef4a034afe017f5540d7f77244a681162540e0741d0"
LONG = "### 🟢 What is already solid\n\n" + "- checked line by line\n" * 250
# How real reports keep an earlier round beside this one; {old} is that round's verdict, {new} this one's.
STACKED_REPORTS = {
    "the next round written below": (
        "## 📋 Code Review Results\n\n## Verdict: {old}\n\n**Verdict** {old_token}\n\n### 🔴 Must-fix issues\n\n" + LONG +
        "\n## Round 2 — closure review after correction 1 (commit `6db1a545a`)\n\n### Round 1 🔴 확인\n\n"
        "- closed\n\n## Verdict: {new}\n\n**Verdict** {new_token} — round 1의 🔴 1건\n"),
    "every round numbered, verdicts at the end of a long round": (
        "## 📋 Plan Review Results (round 1)\n\n" + LONG + "\n### Round 2 대비 (참고)\n\n### Verdict: {old}\n\n"
        "## 📋 Plan Review Results — 2회차\n\n" + LONG + "\n## round 1 🔴 상태\n\n### Verdict: {new}\n"),
    "the latest round written on top": (
        "## 📋 Code Review Results — R9 scoped continuation\n\n### Prior 🔴 finding disposition\n\n## Verdict: {new}\n\n"
        "## Historical R8 review — original {old} preserved\n\n## 📋 Code Review Results\n\n## Verdict: {old}\n"),
    "the section says which attempt wrote it": (
        "## 📋 Code Review Results\n\n**Attempt**: `" + OTHER + "`\n\n" + LONG + "\n### Verdict: {old}\n\n"
        "## Independent review: corrected source `5e5109ac3`\n\n**Attempt**: `{aid}`\n\n### 🔴 Must-fix issues\n\n"
        "### Verdict: {new}\n"),
    "the section heading names the attempt, latest on top": (
        "## {aid}\n\n## Verdict: {new}\n\n## " + OTHER + "\n\n## Verdict: {old}\n"),
}
# A FAIL heading stays the verdict, whatever else the report says of its items or of the round before.
FAILED_REPORTS = {
    "an item that passes": "## Verdict: FAIL\n\n## 항목 2\n\n- 판정: 통과\n",
    "a table of items": "## Verdict: FAIL\n\n## 볼 것\n\n| 판정 | 통과 |\n|---|---|\n",
    "a suggestion": "## Verdict: FAIL\n\n## 🟡 Suggested\n\n- 판정: 🟡 (non-blocking)\n",
    "the check of the round before": (
        "Final verdict: changes requested — head 0483a5553\n\n## 📋 Code Review Results\n\n## Verdict: FAIL\n\n"
        "## 2회차 🔴 종결 확인\n\n- 1건 open\n"),
    "numbered item sections": "## Verdict: FAIL\n\n## 4회차 항목 닫힘\n\n판정: 통과\n\n## 2차 🔴 대조\n\n**판정**: ✅\n",
    "a round title under the heading": "## Verdict: FAIL\n\n## 📋 Code Review Results (2회차 · 닫힘 확인)\n\n🔴 1건 open\n",
    "a BLOCKED round": "## Verdict: BLOCKED\n\n## Round 2 findings\n\n**Verdict** ✅ No issues\n",
    "the heading quoted from a fixture": "```\n## Verdict: FAIL\n```\n\n## Verdict: PASS\n",
}
# Reports of a passing round whose place among the rounds, or whose verdict, the runtime cannot read.
# {body} puts the older FAIL heading inside the opening 4 KB or past it.
UNREAD_ROUNDS = {
    "sections without a round or an attempt": (
        "## 📋 Code Review Results\n\n{body}## Verdict: FAIL\n\n# Independent implementation review — source ca01bdf4\n\n## Verdict: PASS\n"),
    "the latest round has no heading the runtime reads": (
        "## 📋 Code Review Results\n\n{body}## Verdict: FAIL\n\n## Round 2\n\n**Verdict** ✅ No issues\n"),
    "the latest round points at another file": (
        "## 📋 Code Review Results (round 1)\n\n{body}## Verdict: FAIL\n\n## Round 2 (closure check)\n\n"
        "See round_2.md — prior 🔴 closed. Verdict: ✅ No issues\n"),
    **{f"{name}, {line}": text.replace("{line}", line) for line in ("Final verdict: mergeable", "최종 판정: 병합 가능") for name, text in {
        "a closed verdict in a new section": (
            "## 📋 Code Review Results\n\n{body}## Verdict: FAIL\n\n## Re-check after correction\n\n**{line}** — head 0483a5553\n"),
        "a closed verdict on the first line": (
            "{line} — head 0483a5553\n\n## Closure check\n\n{body}## Earlier review\n\n## Verdict: FAIL\n"),
        "a closed verdict in this attempt's section": (
            "## Re-check\n\nAttempt: `{aid}`\n\n{line} — head 0483a5553\n\n{body}## Earlier review\n\n## Verdict: FAIL\n"),
    }.items()},
}


def stacked(text, old, new, aid):
    token = {"FAIL": "🔴 1 issue (1 major)", "PASS": "✅ No issues"}
    return (text.replace("{old_token}", token[old]).replace("{new_token}", token[new])
            .replace("{old}", old).replace("{new}", new).replace("{aid}", aid))


class ReviewVerdictRecordTest(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CompletionMarkerTest()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        patch = mock.patch.dict(os.environ, {**self.f.base_env(), "AGENT_DISPATCH_JOBS": str(self.f.jobs)}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.route = self.f.compile_route(intensity="standard")
        self.path = self.f.write_route(self.route)
        self.node = next(n for n in self.route["nodes"] if n["id"] == "plan-check")
        self.dir = R.completion_dir(self.route["route_id"])
        self.assertTrue(self.dir.is_relative_to(self.f.base), self.dir)
        (self.f.artifact / "reviews").mkdir()
        self.report = self.f.artifact / "reviews/review.md"
        owner = {"attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
                 "execution_surface": "registered-headless", "registered_worker": "1",
                 "fallback_hop": "same-harness-headless", "attempt_id": OWNER, "worker_type": "owner",
                 "parent_sid": SID, "parent_harness": "codex",
                 "parent_completion_delivery": sorted(SUP.pending_delivery.RECIPIENT_KINDS)[0],
                 "owner_route_id": self.route["route_id"], "owner_route_hash": self.route["route_hash"],
                 "owner_route_file": str(self.path)}
        self.f.jobs.write_text("\t".join(["2026-12-22T00:00:00Z", "open", str(self.f.repo), str(self.f.repo), "owner",
                                          ",".join(f"{key}={value}" for key, value in owner.items())]) + "\n")

    def row(self, aid=AID, verdict="FAIL", extra="", node_id="plan-check"):
        """A registered review whose process has ended and whose log holds its own final handoff."""
        log = self.f.base / f"{aid}.jsonl"
        text = (f"artifact: {self.report}\nverdict: {verdict}\n"
                f"blocker: {'none' if verdict == 'PASS' else 'D4 and D5 are open'}")
        log.write_text("\n".join(json.dumps(event) for event in [
            {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            {"type": "turn.completed"}]) + "\n")
        start = str(int(float(Path("/proc/uptime").read_text().split()[0]) * os.sysconf("SC_CLK_TCK")))
        namespace = D.process_namespace_identity(os.getpid())
        self.f.write_row("open", aid, aid, (
            f"worker_type=review,harness=codex,parent_attempt_id={OWNER},parent_sid={SID}"
            f",artifact_root={self.f.artifact},route_file={self.path},log_file={log},pid=99999999,pid_start={start}"
            f",pgid=99999999,pid_ns={namespace},pid_observer_ns={namespace}{extra}"), node_id=node_id)

    def complete(self, aid=AID):
        return R.complete_node(self.route, self.node, "plan-check", self.report, self.f.jobs, aid)[0]

    def meta(self, aid=AID):
        for line in self.f.jobs.read_text().splitlines():
            metadata = D.parse_registry_metadata(line.split("\t")[5])
            if metadata.get("attempt_id") == aid:
                return metadata

    def late(self, aid=AID):
        """The join reads the reviewer's final handoff after its row was completed."""
        return J._reconcile_late_terminal_conflict(J.exact_attempt_row(self.f.jobs, aid), jobs=self.f.jobs)

    def gate(self):
        marker = json.loads((self.dir / "plan-check.json").read_text())
        return marker, D.completion_attempt_readiness(self.route, self.node, marker, self.f.jobs)

    def preview(self):
        out = subprocess.run([sys.executable, "-B", str(ROOT / "utilities/dispatch-registry.py"),
                              "resolve-terminal-conflict", "--jobs", str(self.f.jobs), "--attempt", AID],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return json.loads(out.stdout.split("\n", 1)[1])

    def notice(self):
        value = SUP.materialize(self.f.jobs, {AID}, reason="terminal-evidence-conflict")[0]
        return SUP.render_text(value["receipt"])

    def next_round_passes(self):
        self.report = self.f.artifact / "reviews/round2.md"
        self.report.write_text("## Verdict: PASS\n")
        self.row("att-verdict-round2", "PASS")
        self.complete("att-verdict-round2")
        marker, ready = self.gate()
        self.assertEqual((marker["attempt_id"], ready.state), ("att-verdict-round2", "ready"), ready)
        return marker

    def test_no_shape_of_a_failing_report_completes_the_review(self):
        for index, (name, text) in enumerate(FAILING_REPORTS.items()):
            with self.subTest(name):
                aid = f"att-shape-{index}"
                self.report = self.f.artifact / f"reviews/review-{index}.md"
                self.report.write_text(text)
                self.row(aid)
                before = self.f.jobs.read_bytes()
                with self.assertRaisesRegex(ValueError, "^" + REFUSED) as refused:
                    self.complete(aid)
                self.assertEqual(self.f.jobs.read_bytes(), before)
                self.assertFalse((self.dir / "plan-check.json").exists())
                if artifact_declared_verdict(self.report, aid) == "unstated":
                    self.assertIn("`## Verdict: PASS` or `## Verdict: FAIL`", str(refused.exception))

    def test_the_refusal_is_typed_for_the_join_and_its_heading_is_one_the_runtime_reads(self):
        self.report.write_text(FAILING_REPORTS["verdict tokens only"])
        self.row()
        out = subprocess.run([sys.executable, "-B", str(ROOT / "utilities/capability-route.py"), "complete",
                              "--route", str(self.path), "--node", "plan-check", "--evidence", str(self.report),
                              "--jobs", str(self.f.jobs), "--attempt-id", AID],
                             capture_output=True, text=True, timeout=60)
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(J._refusal_word(out.stderr), ":" + REFUSED, out.stderr)
        for verdict in ("PASS", "FAIL"):
            self.assertIn(f"`## Verdict: {verdict}`", out.stderr)
            self.report.write_text(f"## 📋 Code Review Results\n\n## Verdict: {verdict}\n")
            self.assertEqual(artifact_declared_verdict(self.report), verdict)

    def test_failed_implementation_review_preserves_the_reason_and_leaves_the_stage_open(self):
        self.report.write_text("## Verdict: FAIL\n")
        self.row(node_id="impl-review")
        before = self.f.jobs.read_bytes()
        out = subprocess.run([sys.executable, "-B", str(ROOT / "utilities/capability-route.py"), "complete",
                              "--route", str(self.path), "--node", "impl-review", "--evidence", str(self.report),
                              "--jobs", str(self.f.jobs), "--attempt-id", AID],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 64)
        self.assertEqual(J._refusal_word(out.stderr), ":" + REFUSED, out.stderr)
        self.assertIn("verdict: FAIL", out.stderr)
        self.assertEqual(before, self.f.jobs.read_bytes())
        self.assertFalse((self.dir / "impl-review.json").exists())

    def test_a_review_that_has_not_handed_off_yet_is_not_a_pass(self):
        self.report.write_text("**Verdict** ✅ No issues\n")
        self.row(verdict="PASS")
        log = self.f.base / f"{AID}.jsonl"
        handoff = log.read_text()
        log.write_text(json.dumps({"type": "turn.started"}) + "\n")
        with self.assertRaisesRegex(ValueError, "^" + REFUSED):
            self.complete()
        log.write_text(handoff)  # the same review completes once its own PASS is there
        self.assertEqual(self.complete()["attempt_id"], AID)

    def handoff(self, aid):
        return inspect_terminal_attempt(self.meta(aid)["log_file"], worktree=self.f.repo,
                                        artifact_root_metadata=self.f.artifact, worker_type="review",
                                        artifact_binding=self.meta(aid))

    def test_the_verdict_of_a_report_that_keeps_earlier_rounds_is_this_rounds(self):
        for index, (name, text) in enumerate(STACKED_REPORTS.items()):
            with self.subTest(name, latest="PASS"):
                aid = f"att-kept-pass-{index}"
                self.report = self.f.artifact / f"reviews/kept-pass-{index}.md"
                self.report.write_text(stacked(text, "FAIL", "PASS", aid))
                self.row(aid, "PASS")
                self.assertEqual(artifact_declared_verdict(self.report, aid), "PASS")
                self.assertEqual(self.handoff(aid)["verdict"], "PASS")
                log = self.f.base / f"{aid}.jsonl"
                ended = log.read_text()
                log.write_text(json.dumps({"type": "turn.started"}) + "\n")   # its own call, before its handoff
                self.complete(aid)
                log.write_text(ended)
                marker, ready = self.gate()
                self.assertEqual((marker["attempt_id"], ready.state), (aid, "ready"), ready)
                self.assertEqual(D.gate_currency(self.route, self.node, self.dir / "plan-check.json",
                                                 jobs=self.f.jobs).state, "current")
        accepted = (self.dir / "plan-check.json").read_bytes()
        for index, (name, text) in enumerate(STACKED_REPORTS.items()):
            with self.subTest(name, latest="FAIL"):
                aid = f"att-kept-fail-{index}"
                self.report = self.f.artifact / f"reviews/kept-fail-{index}.md"
                self.report.write_text(stacked(text, "PASS", "FAIL", aid))
                self.row(aid, "PASS")   # even a PASS handoff does not pass over the round's own FAIL
                self.assertEqual(artifact_declared_verdict(self.report, aid), "FAIL")
                self.assertEqual(self.handoff(aid)["verdict"], "FAIL")
                with self.assertRaisesRegex(ValueError, "^" + REFUSED + "$"):
                    self.complete(aid)
                self.assertEqual((self.dir / "plan-check.json").read_bytes(), accepted)

    def complete_refused(self, aid, reason="$"):
        with self.assertRaisesRegex(ValueError, "^" + REFUSED + reason):
            self.complete(aid)
        self.assertFalse((self.dir / "plan-check.json").exists())

    def test_a_fail_heading_stands_whatever_else_the_report_says(self):
        for index, (name, text) in enumerate(FAILED_REPORTS.items()):
            with self.subTest(name):
                self.report = self.f.artifact / f"reviews/failed-{index}.md"
                self.report.write_text(text)
                opening = T._ARTIFACT_VERDICT_RE.search(text).group(1)
                aid = f"att-failed-{index}"
                self.assertEqual((artifact_declared_verdict(self.report), artifact_declared_verdict(self.report, aid)),
                                 (opening, opening))
                self.row(aid, "PASS")
                self.complete_refused(aid)   # a registered review, even with a PASS handoff
                self.row(aid + "-owner", "PASS")
                self.f.jobs.write_text(self.f.jobs.read_text().replace("worker_type=review", "worker_type=owner"))
                self.complete_refused(aid + "-owner")   # and the review an owner completes itself

    def test_a_round_that_cannot_be_told_keeps_the_opening_verdict(self):
        for index, (name, text) in enumerate(UNREAD_ROUNDS.items()):
            with self.subTest(name, older="in the opening"):
                aid = f"att-unread-opening-{index}"
                self.report = self.f.artifact / f"reviews/unread-opening-{index}.md"
                self.report.write_text(text.replace("{body}", "").replace("{aid}", aid))
                self.row(aid, "PASS")
                self.assertEqual((artifact_declared_verdict(self.report), artifact_declared_verdict(self.report, aid)), ("FAIL", "FAIL"))
                self.complete_refused(aid)

    def test_a_round_past_the_opening_that_cannot_be_told_is_unread_and_its_handoff_decides(self):
        for index, (name, text) in enumerate(UNREAD_ROUNDS.items()):
            with self.subTest(name):
                self.setUp()
                failed, passed = f"att-unread-fail-{index}", f"att-unread-pass-{index}"
                self.report.write_text(text.replace("{body}", LONG + "\n").replace("{aid}", failed))
                self.row(failed, "FAIL")
                self.assertEqual((artifact_declared_verdict(self.report), artifact_declared_verdict(self.report, failed)), ("unstated", "unstated"))
                self.complete_refused(failed, ".*under this round's own `## Round N` heading")
                self.assertTrue(J.settle_finished_attempt(self.f.jobs, J.exact_attempt_row(self.f.jobs, failed))["closed"])
                self.report = self.f.artifact / "reviews/unread-pass.md"
                self.report.write_text(text.replace("{body}", LONG + "\n").replace("{aid}", passed))
                self.row(passed, "PASS")
                self.assertEqual(self.handoff(passed)["verdict"], "PASS")
                self.complete(passed)
                marker, ready = self.gate()
                self.assertEqual((marker["attempt_id"], ready.state), (passed, "ready"), ready)

    def test_every_closed_review_verdict_tells_that_an_older_heading_is_not_the_last_word(self):
        for kind, line in T._AUDIT_VERDICT_FORMS:
            older = "FAIL" if kind == "merge" else "PASS"
            for name, text in (("above", f"## Verdict: {older}\n\n## Re-check\n\n{line} — head 0483a5553\n"),
                               ("below", f"{line} — head 0483a5553\n\n## Earlier review\n\n## Verdict: {older}\n")):
                with self.subTest(line, older=name):
                    self.report.write_text("## Review\n\n" + LONG + "\n" + text)
                    self.assertEqual(artifact_declared_verdict(self.report, AID), "unstated")
                    self.report.write_text(text)   # in the opening a FAIL stands, and a PASS is no longer read as one
                    self.assertEqual(artifact_declared_verdict(self.report, AID), "FAIL" if older == "FAIL" else "unstated")
                    self.assertEqual(artifact_declared_verdict(self.report), older)

    def test_a_pass_the_gates_would_not_read_is_not_accepted(self):
        # Only the attempt id tells the order here, and the gates read the report without it.
        self.report.write_text(f"## {OTHER}\n\n## Verdict: FAIL\n\n## {AID}\n\n## Verdict: PASS\n")
        self.row(verdict="PASS")
        self.assertEqual((artifact_declared_verdict(self.report), artifact_declared_verdict(self.report, AID)), ("FAIL", "FAIL"))
        self.complete_refused(AID)

    def test_a_large_report_is_read_at_once(self):
        line = "2026-12-22 12:00:00 test output line number with some ordinary text ok\n"
        for name, text in (
            ("a closed code block", "```\n" + line * 6000 + "```\n"), ("an unclosed code block", "```\n" + line * 6000),
            ("blank lines", "\n" * 20000), ("a heading of spaces", "#" + " " * 20000 + "\n"),
            ("a verdict of spaces", "## Verdict:" + " " * 20000 + "x\n"),
            ("many rounds", "".join(f"## Notes\n\n## Verdict: {v}\n\n" for v in ("PASS", "FAIL") * 1500)),
        ):
            for opening, other in (("PASS", "FAIL"), ("FAIL", "PASS")):   # they differ, so every step of the reading runs
                with self.subTest(name, opening=opening):
                    self.report.write_text(f"## Results\n\n## Verdict: {opening}\n\n**Verdict**: {other}\n\n{text}")
                    took = []
                    for _ in range(3):
                        started = time.perf_counter()
                        artifact_declared_verdict(self.report, AID)
                        took.append(time.perf_counter() - started)
                    self.assertLess(min(took), 0.2)

    def test_the_order_of_rounds_is_read_only_where_the_report_tells_it(self):
        for name, text, attempt, expected in (
            ("an unnumbered section after round 2", "## Round 2\n## Verdict: FAIL\n## 📋 Code Review Results\n## Verdict: PASS\n", "", "FAIL"),
            ("one round stated twice, differently", "## Round 2\n## Verdict: FAIL\n## Round 2\n## Verdict: PASS\n", "", "FAIL"),
            ("this attempt's verdict in another form", f"## Round 2 — {OTHER}\n**Verdict** ✅ No issues\n## Round 1\n## Verdict: FAIL\n", OTHER, "FAIL"),
            ("this attempt named by its short id", "## att-10b87ef4\n## Verdict: PASS\n## att-99999999\n## Verdict: FAIL\n", OTHER, "PASS"),
            ("a finding id is no round", "## Results\n### R7 finding\n## Verdict: FAIL\n## Round 2\n## Verdict: PASS\n", "", "PASS"),
            ("a pass under a mere note about the next round", "## Results\n## Verdict: FAIL\n### Round 2 대비\n## Verdict: PASS\n", "", "FAIL"),
            ("a note about the next round", "## Results (round 1)\n## Verdict: FAIL\n### Round 2 대비\n", "", "FAIL"),
            ("the state of the prior round", "## Results (round 2)\n## Verdict: PASS\n## round 1 🔴 상태\n", "", "PASS"),
        ):
            with self.subTest(name):
                self.report.write_text(text)
                self.assertEqual(artifact_declared_verdict(self.report, attempt), expected)

    def test_a_quoted_heading_is_not_the_reports_verdict(self):
        self.report.write_text("## 📋 Code Review Results\n\n## Verdict: PASS\n\n### Reproduction\n\n"
                               "```markdown\n## Round 2\n\n## Verdict: FAIL\n```\n")
        self.assertEqual(artifact_declared_verdict(self.report, AID), "PASS")
        self.assertEqual(artifact_declared_verdict(self.report), "PASS")

    def test_a_review_the_owner_completed_itself_keeps_its_own_rules(self):
        self.report.write_text("**Verdict** ✅ No issues\n")
        self.row(verdict="FAIL")
        self.f.jobs.write_text(self.f.jobs.read_text().replace("worker_type=review", "worker_type=owner"))
        marker = self.complete()
        self.assertEqual((marker["reviewer_kind"], marker["review_independence"]), ("owner-inline", "degraded"))

    def test_passing_reviews_complete_with_a_heading_or_with_their_handoff(self):
        self.report.write_text("## Verdict: PASS\n")
        self.row()
        self.assertEqual(self.complete()["attempt_id"], AID)
        self.report = self.f.artifact / "reviews/settled.md"
        self.report.write_text("**Verdict** ✅ No issues\n")
        self.row("att-verdict-settled", "PASS")
        self.complete("att-verdict-settled")
        marker, ready = self.gate()
        self.assertEqual((marker["attempt_id"], ready.state), ("att-verdict-settled", "ready"), ready)
        receipt = {"children": [{"attempt_id": "att-verdict-settled"}]}
        self.assertIn("--node execute", "\n".join(J._next_ready_start_lines(receipt, str(self.f.jobs))))
        self.report.write_text("**Verdict** ✅ No issues\n")  # a replay of a committed completion stays idempotent
        self.assertEqual(self.complete("att-verdict-settled"), marker)

    def test_a_corrected_report_is_refused_and_the_next_round_is_current(self):
        self.report.write_text(FAILING_REPORTS["heading, value two lines below"])
        self.row()
        for text in (None, FAILING_REPORTS["heading, value on the same line"]):
            if text:
                self.report.write_text(text)
            with self.assertRaisesRegex(ValueError, "^" + REFUSED):
                self.complete()
        self.assertTrue(J.settle_finished_attempt(self.f.jobs, J.exact_attempt_row(self.f.jobs, AID))["closed"])
        self.assertEqual(P.committed_outcome("done", self.meta()), "review-blocked")
        self.assertNotIn("apply_command", self.preview())
        self.assertEqual(self.next_round_passes()["sequence"], 1)

    def test_a_pass_followed_by_the_same_reviewers_fail_is_the_fail(self):
        for name, final_report in (("the report was corrected", "## Verdict: FAIL\n"), ("the report still says PASS", None)):
            with self.subTest(name):
                self.setUp()
                self.report.write_text("## Verdict: PASS\n")
                self.row()
                first = self.complete()
                if final_report:
                    self.report.write_text(final_report)
                self.assertIsNone(self.late())
                metadata = self.meta()
                self.assertEqual({key: metadata.get(key) for key in (
                    "note", "failure_class", "prior_terminal_note", "prior_failure_class", "terminal_conflict")},
                    {"note": "completed-review-blocking", "failure_class": "fail",
                     "prior_terminal_note": "completed-marker", "prior_failure_class": "pass", "terminal_conflict": None})
                self.assertEqual(P.committed_outcome("done", metadata), "review-blocked")
                self.assertFalse(P.verdict_pass(metadata))
                self.assertEqual(json.loads((self.dir / f"plan-check.{first['sequence']}.json").read_text()), first)
                self.assertNotEqual(self.gate()[1].state, "ready")
                for exact in (False, True):
                    self.assertFalse(R._marker_identity_row(
                        self.route, self.node, "plan-check", self.node["completion_gate"],
                        jobs=self.f.jobs, exact_terminal=exact)["passed"])
                receipt = {"children": [{"attempt_id": AID}]}
                self.assertNotIn("--node execute", "\n".join(J._next_ready_start_lines(receipt, str(self.f.jobs))))
                row = self.f.jobs.read_text()
                self.assertIsNone(self.late())  # read again, the result does not change
                self.assertEqual(self.f.jobs.read_text(), row)
                self.assertNotIn("apply_command", self.preview())
                self.assertEqual(self.next_round_passes()["sequence"], first["sequence"] + 1)

    def test_a_pass_already_used_keeps_the_conflict_and_tells_the_parent(self):
        dependent = next(n["id"] for n in self.route["nodes"] if "plan-check" in (n.get("depends_on") or ()))

        def sealed_for_a_parent_session():
            self.f.jobs.write_text(self.f.jobs.read_text().replace(f"attempt_id={AID},", f"attempt_id={AID},delivery_intent=1,", 1))

        def dependent_started():
            self.f.write_row("open", "next", "att-verdict-next", f"route_file={self.path}", node_id=dependent)

        def dependent_finished_inline():
            (self.dir / f"{dependent}.json").write_text("{}")

        def owner_ended():
            self.f.jobs.write_text(self.f.jobs.read_text().replace("\topen\t", "\tdone\t", 1))

        def route_closed():
            self.path.with_name(self.path.stem + ".outcome.json").write_text("{}")

        for use in (sealed_for_a_parent_session, dependent_started, dependent_finished_inline, owner_ended, route_closed):
            with self.subTest(use.__name__):
                self.setUp()
                self.report.write_text("## Verdict: PASS\n")
                self.row()
                self.complete()
                use()
                self.report.write_text("## Verdict: FAIL\n")
                self.assertEqual(self.late(), "terminal-evidence-conflict")
                metadata = self.meta()
                self.assertEqual((metadata["note"], metadata["conflicting_terminal_note"]),
                                 ("completed-marker", "completed-review-blocking"))
                self.assertEqual(self.gate()[1].reason, "terminal-evidence-conflict")
                # The recommendation and the preview agree, and what it recommends can be started.
                self.assertNotIn("apply_command", self.preview())
                text = self.notice()
                self.assertIn("If the preview prints an apply_command and the committed result holds, run it", text)
                self.assertIn("If it prints none, the recorded PASS does not stand and a new review of that node decides.", text)
                self.assertEqual(ROUND.round_budget(self.route, self.node, [("done", metadata)]).state, "admit")
                if use is dependent_started:
                    self.next_round_passes()

    def test_other_open_conflicts_still_hold_the_round_and_an_owner_closed_row_is_kept(self):
        self.report.write_text("## Verdict: PASS\n")
        self.row()
        self.complete()
        D.reconcile_attempt_terminal(self.f.jobs, AID, "dead-worker-blocked", evidence={
            "failure_class": "blocked", "classifier_source": "completion-join-late-terminal-v1"})
        self.assertEqual(ROUND.round_budget(self.route, self.node, [("done", self.meta())]).state, "blocked-unsettled")
        self.setUp()
        self.report.write_text("## Verdict: PASS\n")
        self.row()
        self.complete()
        self.f.jobs.write_text(self.f.jobs.read_text().replace(
            "note=completed-marker", "note=completed-marker,review_gate_closure=owner-closure", 1))
        self.late()
        self.assertEqual(self.meta()["note"], "completed-marker")


if __name__ == "__main__":
    unittest.main()
