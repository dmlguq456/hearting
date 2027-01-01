#!/usr/bin/env python3
"""Review convergence (CONVENTIONS §1.1, stage-dispatch PRD 2026-12-16): the next check of corrected
content is admitted by what the lineage's findings did, never by a round count alone.

Real histories replayed offline through the shared admission (`route_authority.decide_continuation`)
with review reports that carry a `review-ledger` block:

* the deliverables plan's alternative review, revisions 20-30 (PASS at 20, eight findings at 21,
  repeats at 22-24, one new finding at each of 27-29, the side aggregate dropped at 30);
* Cairn's 12 -> 2 -> 0 solo correction that the old lineage count stopped at 2;
* unchanged content, alternating (regressed) findings and a real new defect;
* a partial restart (explicit continuation / different prompt / new owner) of one review leg;
* team and solo routes reaching the same decision.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import base64
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import review_convergence as CONV  # noqa: E402
import review_round_cap as CAP  # noqa: E402
import route_authority as AUTH  # noqa: E402
import worker_bootstrap as W  # noqa: E402


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


NODE = _load("dispatch_node_for_review_convergence", "dispatch-node.py")
BLOCKING, PASSING = "completed-review-blocking", "completed-marker"


def team_route(cap=2):
    """A team route's document review group (plan-check legs), as a sealed record would carry it."""
    return {"route_id": "rt-team", "effective_intensity": "strong", "capability": "autopilot-code",
            "continuation_budget": {"review_round_cap": cap},
            "nodes": [{"id": "plan-check", "kind": "review-worker", "unit": "qa/plan-review", "dispatch_depth": 2},
                      {"id": "plan-check-alternative", "kind": "review-worker", "unit": "qa/plan-review",
                       "dispatch_depth": 2}]}


def solo_route(cap=2):
    """The middle cell at `strong`: one owner, two review legs and the test (this route's own shape)."""
    leg = {"kind": "review-worker", "unit": "qa/code-review", "dispatch_depth": 2,
           "completion_gate": "code-impl-review", "worker_type": "review"}
    return {"route_id": "rt-solo", "effective_intensity": "strong", "capability": "autopilot-code",
            "continuation_budget": {"review_round_cap": cap},
            "nodes": [{"id": "impl-review", **leg}, {"id": "impl-review-alternative", **leg},
                      {"id": "test", "kind": "pipeline-stage", "unit": "qa/test", "dispatch_depth": 2},
                      {"id": "one-shot", "unit": "_kernel/owner", "dispatch_depth": 1}]}


class Lineage:
    """Rows of one review leg with real report files (the ledger is read from the report)."""

    def __init__(self, root: Path, leg: str):
        self.root, self.leg, self.rows = root, leg, []

    def att(self, label):
        return "att-" + (label.encode().hex() + "0" * 16)[:16] + "x" * 32

    def qid(self, label, local):
        return CONV.qualify(self.att(label), local)

    def blocked(self, label, digest, *, prior=None, findings=(), ledger=True, **extra):
        attempt = self.att(label)
        path = self.root / f"{self.leg}-{label}.md"
        body = ["## 📋 Plan Review Results", "", "### 🔴 must-fix", ""]
        findings = [item if isinstance(item, dict) else  # a tuple is a ledger from before the two words
                    {"id": item[0], "blocking": True, "origin": item[1], "requirement": item[2] if len(item) > 2 else "",
                     "title": item[3] if len(item) > 3 else ""} for item in findings]
        body += [f"- **{item['id']}** {item['title']}" for item in findings]
        if ledger:
            data = {"prior": prior or {}, "findings": findings}
            body += ["", "```review-ledger", json.dumps(data, ensure_ascii=False), "```"]
        path.write_text("\n".join(body) + "\n", encoding="utf-8")
        encoded = base64.urlsafe_b64encode(str(path).encode()).decode().rstrip("=")
        # The terminal writers record the report reference with the bytes it ended with.
        self.rows.append(("done", {"attempt_id": attempt, "note": BLOCKING, "failure_class": "fail",
                                   "worker_type": "review", "review_subject_digest": digest,
                                   "review_artifact_b64": encoded,
                                   "review_artifact_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                   **extra}))
        return attempt

    def passed(self, label, digest, **extra):
        attempt = self.att(label)
        self.rows.append(("done", {"attempt_id": attempt, "note": PASSING, "failure_class": "pass",
                                   "worker_type": "review", "review_subject_digest": digest, **extra}))
        return attempt

    def dead(self, label, digest, **extra):
        self.rows.append(("done", {"attempt_id": self.att(label), "note": "dead-capacity",
                                   "failure_class": "capacity", "worker_type": "review",
                                   "review_subject_digest": digest, **extra}))


def decide(route, node_id, rows, digest, action="round"):
    node = next(n for n in route["nodes"] if n["id"] == node_id)
    return AUTH.decide_continuation(route, action=action, node=node, rows=list(rows),
                                    facts={"source_subject_digest": digest})


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class ReviewHandoffTest(Base):
    def test_interrupted_fixed_output_keeps_the_last_judged_bytes(self):
        from codex_dispatch_terminal import blocking_review_evidence
        for number, (name, raw) in enumerate((
                ("eval-verdict.json", b'{"verdict": "FAIL", "gap": "old"}'),
                ("verdict.yaml", b"verdict: FAIL\ngap: old\n"))):
            with self.subTest(name=name):
                jobs = self.root / "jobs.log"
                declared = self.root / name
                declared.write_bytes(raw)
                meta = {"attempt_id": f"att-report-{number}", "worker_type": "review", "note": BLOCKING,
                        **blocking_review_evidence({"artifact_path_b64": base64.urlsafe_b64encode(
                            str(declared).encode()).decode().rstrip("=")})}
                rows = [("done", meta)]
                def prior(*, launch=False):
                    msg = NODE.closure_materials(rows, "review", jobs=jobs, preserve=launch)
                    self.assertIn("Prior blocking review", msg)
                    return Path(msg.split(chr(96))[1])
                self.assertEqual(prior(), declared)
                self.assertEqual(list((self.root / "review-subjects").glob(f"att-report-{number}*")), [])
                saved = prior(launch=True)
                self.assertNotEqual(saved, declared)
                # The reviewer writes its result, then exits before recording a verdict.
                declared.write_bytes(b'{"verdict":"PASS"}')
                rows.append(("done", {"attempt_id": "att-crash", "note": "dead-capacity"}))
                self.assertEqual(prior().read_bytes(), raw)
                self.assertEqual(saved.read_bytes(), raw)
                self.assertEqual(declared.read_bytes(), b'{"verdict":"PASS"}')
                saved.write_bytes(b"changed")
                msg = NODE.closure_materials(rows, "review", jobs=jobs)
                self.assertNotIn(str(declared), msg)
                self.assertNotIn(str(saved), msg)
                self.assertIn("unverified", msg)
                rows.append(("done", {"attempt_id": "att-pass", "note": PASSING}))
                self.assertEqual(NODE.closure_materials(rows, "review", jobs=jobs), "")


class LedgerTest(Base):
    def test_last_fence_wins_and_malformed_entries_are_dropped(self):
        text = ("intro\n```review-ledger\n{\"prior\": {}, \"findings\": []}\n```\n"
                "quoted\n~~~review-ledger\n" + json.dumps({
                    "prior": {"abcd1234.F1": "closed", "abcd1234.F2": "maybe", "": "open", "x": 3},
                    "findings": [{"id": "F1", "blocking": True, "origin": "delta", "title": "t"},
                                 {"id": "", "blocking": True}, "junk",
                                 {"id": 2, "blocking": "yes", "origin": "other"}]}) + "\n~~~\n")
        ledger = CONV.parse_ledger(text)
        self.assertEqual(ledger["prior"], {"abcd1234.F1": "closed"})
        self.assertEqual([(f["id"], f["blocking"], f["origin"]) for f in ledger["findings"]],
                         [("F1", True, "delta"), ("2", False, "")])
        self.assertIsNone(CONV.parse_ledger("```review-ledger\nnot json\n```\n"))
        self.assertIsNone(CONV.parse_ledger("```review-ledger\n[1, 2]\n```\n"))
        self.assertIsNone(CONV.parse_ledger("no ledger here"))
        self.assertEqual(CONV.qualify("att-0123456789abcdef", "F3"), "01234567.F3")

    def test_the_ledger_is_read_from_the_report_the_row_names(self):
        lineage = Lineage(self.root, "leg")
        lineage.blocked("r1", "d1", findings=[("F1", "first")])
        self.assertEqual(CONV.read_ledger(lineage.rows[0][1])["findings"][0]["id"], "F1")
        self.assertIsNone(CONV.read_ledger({"review_artifact_b64": "bm90LWEtZmlsZQ"}))
        self.assertIsNone(CONV.read_ledger({}))
        # no recorded digest: the bytes cannot be bound to this verdict
        unbound = {k: v for k, v in lineage.rows[0][1].items() if k != "review_artifact_sha256"}
        self.assertIsNone(CONV.read_ledger(unbound))

    def test_an_overwritten_report_is_not_read_as_the_earlier_verdict(self):
        # A later round wrote the same report path: the earlier verdict's ledger is unproven, never the
        # later round's findings under its name (review-method independent review, alternative F1).
        leg = Lineage(self.root, "leg")
        leg.blocked("w1", "s1", findings=[(f"F{i}", "first") for i in range(1, 13)])
        q = lambda i: leg.qid("w1", f"F{i}")  # noqa: E731
        leg.blocked("w2", "s2", prior={**{q(i): "closed" for i in range(1, 11)}, q(11): "open", q(12): "open"})
        progressing = decide(team_route(), "plan-check", leg.rows, "s3").budget
        self.assertEqual((progressing.cause_check, progressing.convergence), (False, ""))
        first_report = CONV._decoded(leg.rows[0][1]["review_artifact_b64"])
        first_report.write_text("```review-ledger\n" + json.dumps({"prior": {}, "findings": [
            {"id": "F9", "blocking": True, "origin": "first"}]}) + "\n```\n", encoding="utf-8")
        overwritten = decide(team_route(), "plan-check", leg.rows, "s3").budget
        self.assertEqual((overwritten.cause_check, overwritten.convergence), (True, "unproven"))
        self.assertNotIn(leg.qid("w1", "F9"), [item[0] for item in overwritten.review_convergence.open_findings])


class AlternativePlanReviewReplay(Base):
    """The deliverables plan's alternative review (round_1.r20-r30, 2026-12-14)."""

    def history(self):
        alt = Lineage(self.root, "alt")
        q = alt.qid
        alt.blocked("r19", "rev19", findings=[("F1", "first", "plan 2.1", "Git 문서 원래 경로 검사")])
        alt.passed("r20", "rev20")
        alt.blocked("r21", "rev21", findings=[(f"F{i}", "late", "plan 2.x") for i in range(1, 9)])
        r21 = lambda i: q("r21", f"F{i}")  # noqa: E731
        alt.blocked("r22", "rev22", prior={r21(1): "closed", r21(5): "closed", **{r21(i): "open" for i in (2, 3, 4, 6, 7, 8)}})
        alt.blocked("r23", "rev23", prior={r21(2): "closed", r21(6): "closed", r21(7): "closed",
                                           **{r21(i): "open" for i in (3, 4, 8)}},
                    findings=[("G1", "delta", "plan 1.1, 2.3", "direct 새 문서의 수집")])
        alt.blocked("r24", "rev24", prior={r21(3): "closed", r21(4): "closed", r21(8): "open", q("r23", "G1"): "open"},
                    findings=[("H1", "delta", "plan 2.9", "Git 진단 공유 기한")])
        return alt

    def test_pass_then_change_is_a_delta_check_and_late_findings_are_tracked(self):
        alt = self.history()
        route = team_route()
        # old: round_kind "first" — an independent first review of revision 21 (eight findings followed)
        after_pass = decide(route, "plan-check-alternative", alt.rows[:2], "rev21").budget
        self.assertEqual((after_pass.state, after_pass.round_kind), ("admit", "delta-check"))
        prompt = NODE.round_protocol_block(after_pass, [(["t", s, "", "", "alt-r"], m) for s, m in alt.rows[:2]],
                                           "review", "plan-check-alternative")
        self.assertIn("This is a delta check, not a fresh audit", prompt)
        self.assertIn("is `late`", prompt)
        self.assertIn(alt.qid("r19", "F1"), prompt)   # closed earlier: named so a comeback is reported
        after_r21 = decide(route, "plan-check-alternative", alt.rows[:3], "rev22").budget
        self.assertEqual((after_r21.state, after_r21.round_kind, after_r21.cause_check), ("admit", "closure-check", False))
        self.assertEqual(dict(after_r21.review_convergence.tracking), {"late": 8, "reversals": 1})

    def test_repeated_open_findings_stall_then_end_after_one_last_check(self):
        alt = self.history()
        route = team_route()
        # r22 closed two of eight and left six open once: progress, the next check is admitted
        after_r22 = decide(route, "plan-check-alternative", alt.rows[:4], "rev23").budget
        self.assertEqual((after_r22.state, after_r22.cause_check, after_r22.convergence), ("admit", False, ""))
        # r23 closed three but F3, F4, F8 stayed open through two corrections: a stall (repeat)
        after_r23 = decide(route, "plan-check-alternative", alt.rows[:5], "rev24")
        self.assertEqual((after_r23.allowed, after_r23.budget.cause_check, after_r23.budget.convergence),
                         (True, True, "repeat"))
        text = CONV.owner_text(after_r23.budget.review_convergence)
        self.assertIn("still open after 2 corrections", text)
        self.assertIn("re-examine the cause, design or scope", text.lower())
        prompt = NODE.round_protocol_block(after_r23.budget, [(["t", s, "", "", "alt"], m) for s, m in alt.rows[:5]],
                                           "review", "plan-check-alternative")
        self.assertIn("This is the last independent check of this list", prompt)
        self.assertIn(alt.qid("r21", "F8"), prompt)
        # r24 (the last check) still blocks: no revision 25 round; the same content opens owner-closure
        ended = decide(route, "plan-check-alternative", alt.rows, "rev25")
        self.assertEqual((ended.allowed, ended.reason, ended.next_action),
                         (False, "review-round-budget-exhausted", "owner-report"))
        closure = decide(route, "plan-check-alternative", alt.rows, "rev24", action="owner-closure")
        self.assertEqual((closure.allowed, closure.budget.state), (True, "exhausted"))
        self.assertIn("Review convergence ended (repeat", CONV.owner_text(ended.budget.review_convergence))


class SideAggregateChainReplay(Base):
    """Revisions 26-30 as their own episode: every correction of the side aggregate opened a new finding
    (27, 28, 29). The PASS before r26 is synthetic (the real r25 blocked); under the new rule the real
    r21 episode already ends at r24 (AlternativePlanReviewReplay), so this isolates the chain mechanism."""

    def chain(self):
        leg = Lineage(self.root, "alt")
        leg.passed("r25p", "rev25")
        leg.blocked("r26", "rev26", findings=[("H1", "delta", "plan 2.9"), ("I1", "delta", "plan 2.3, 3.2")])
        leg.blocked("r27", "rev27", prior={leg.qid("r26", "H1"): "closed", leg.qid("r26", "I1"): "closed"},
                    findings=[("J1", "delta", "T5c 보조 합계", "정정 revision 0 vs 결속 1")])
        leg.blocked("r28", "rev28", prior={leg.qid("r27", "J1"): "closed"},
                    findings=[("K1", "delta", "T5c 보조 합계", "state 저장 실패 시 두 값")])
        return leg

    def test_a_second_correction_that_opens_new_blockers_is_expansion_and_gets_one_last_check(self):
        leg = self.chain()
        route = team_route()
        after_r27 = decide(route, "plan-check-alternative", leg.rows[:3], "rev28").budget
        self.assertEqual((after_r27.state, after_r27.cause_check), ("admit", False))  # first new blocker: progress
        after_r28 = decide(route, "plan-check-alternative", leg.rows, "rev29").budget
        self.assertEqual((after_r28.state, after_r28.cause_check, after_r28.convergence),
                         ("admit", True, "expansion"))
        # (a) revision 30 drops the side aggregate's completeness claim and the last check passes
        designed = list(leg.rows) + [("done", {"attempt_id": leg.att("r30"), "note": PASSING, "failure_class": "pass",
                                                "worker_type": "review", "review_subject_digest": "rev30"})]
        self.assertFalse(decide(route, "plan-check-alternative", designed, "rev31").budget.review_convergence.open_list)
        # (b) revision 29 patches again and the last check opens L1: the list ends, owner-closure is offered
        leg.blocked("r29", "rev29", prior={leg.qid("r28", "K1"): "closed"}, findings=[("L1", "delta", "T5c 보조 합계")])
        ended = decide(route, "plan-check-alternative", leg.rows, "rev30")
        self.assertEqual((ended.allowed, ended.budget.state), (False, "exhausted"))
        self.assertTrue(decide(route, "plan-check-alternative", leg.rows, "rev29", action="owner-closure").allowed)
        text = CONV.owner_text(ended.budget.review_convergence)
        self.assertIn("expansion", text)
        self.assertIn("the last check after the expansion stall still blocks", text)


class TwoWords(Base):
    """What blocks is decided by the finding's `when` and `then`, never by which model reviewed."""

    @staticmethod
    def ledger(*findings):
        return CONV.parse_ledger("```review-ledger\n" + json.dumps({"findings": list(findings)}) + "\n```\n")["findings"]

    def test_the_two_words_decide_blocking_whatever_the_report_wrote(self):
        blocks = {("usual", "lost"), ("usual", "wrong"), ("rare", "lost")}
        for when in ("usual", "rare", "made"):
            for then in ("lost", "wrong", "slow", "look", "rule"):
                for written in (True, False, None):
                    with self.subTest(when=when, then=then, written=written):
                        item = self.ledger({"id": "F1", "when": when, "then": then, "blocking": written})[0]
                        self.assertEqual((item["blocking"], item["when"], item["then"]),
                                         ((when, then) in blocks, when, then))

    def test_what_was_seen_is_kept_and_judges_nothing(self):
        for seen, kept in (("3 of 295 receipts", "3 of 295 receipts"), ("", ""), (None, "")):
            for when, blocks in (("usual", True), ("made", False)):
                with self.subTest(seen=seen, when=when):
                    item = self.ledger({"id": "F1", "when": when, "then": "wrong", "seen": seen})[0]
                    self.assertEqual((item["seen"], item["blocking"]), (kept, blocks))

    def test_a_ledger_without_both_words_reads_as_before(self):
        for words in ({}, {"when": "made"}, {"then": "look"}, {"when": "often", "then": "wrong"}, {"when": 1, "then": None}):
            for written, blocking in ((True, True), (False, False), ("true", False), (None, False)):
                with self.subTest(words=words, written=written):
                    item = self.ledger({"id": "F1", "requirement": "Done 1", "origin": "first", "title": "t",
                                        "blocking": written, **words})[0]
                    self.assertEqual((item["blocking"], item["origin"], item["title"]), (blocking, "first", "t"))

    def test_only_what_the_words_block_is_carried_to_the_next_check(self):
        leg = Lineage(self.root, "impl-review")
        leg.blocked("one", "A", findings=[
            {"id": "F1", "origin": "first", "when": "usual", "then": "wrong", "blocking": True, "title": "seen today"},
            {"id": "F2", "origin": "first", "when": "made", "then": "lost", "blocking": True, "title": "hand-edited"}])
        conv = decide(solo_route(), leg.leg, leg.rows, "B").budget.review_convergence
        self.assertEqual([(qid, title) for qid, _carried, title in conv.open_findings], [(leg.qid("one", "F1"), "seen today")])


class CairnReplay(Base):
    """Cairn's solo strong correction: 12 findings, 10 closed, the remaining 2 closed next."""

    def test_standard_review_continues_on_progress_but_never_restarts_the_same_failure(self):
        route = solo_route()
        route["effective_intensity"] = "standard"
        route["nodes"] = [route["nodes"][0], route["nodes"][-1]]
        leg = Lineage(self.root, "impl-review")
        leg.blocked("one", "A", findings=[("F1", "first"), ("F2", "first")])
        leg.blocked("two", "B", prior={leg.qid("one", "F1"): "closed", leg.qid("one", "F2"): "open"})
        self.assertFalse(decide(route, leg.leg, leg.rows, "B").allowed)
        third = decide(route, leg.leg, leg.rows, "C")
        self.assertTrue(third.allowed)
        self.assertFalse(third.budget.cause_check)
        prompt = NODE.round_protocol_block(third.budget,
            [(["t", status, "", "", "review"], meta) for status, meta in leg.rows], "review", leg.leg)
        self.assertIn("The stance says what closes a prior 🔴 and what makes a new one.", prompt)
        self.assertIn(leg.qid("one", "F2"), prompt)
        leg.passed("three", "C")
        self.assertEqual(decide(route, leg.leg, leg.rows, "D").budget.round_kind, "delta-check")

    def test_progress_is_verified_past_the_tier_count_and_ends_at_pass(self):
        for route in (solo_route(), team_route()):
            node_id = route["nodes"][0]["id"]
            with self.subTest(route=route["route_id"]):
                leg = Lineage(self.root, route["route_id"])
                leg.blocked("c1", "s1", findings=[(f"F{i}", "first", "로컬화") for i in range(1, 13)])
                q = lambda i: leg.qid("c1", f"F{i}")  # noqa: E731
                leg.blocked("c2", "s2", prior={**{q(i): "closed" for i in range(1, 11)}, q(11): "open", q(12): "open"})
                third = decide(route, node_id, leg.rows, "s3")
                # old (solo): exhausted at the lineage count 2 although 10 of 12 were closed
                self.assertEqual((third.allowed, third.budget.round_kind, third.budget.cause_check,
                                  third.budget.episode_verdicts), (True, "closure-check", False, 2))
                self.assertEqual([item[0] for item in third.budget.review_convergence.open_findings], [q(11), q(12)])
                leg.passed("c3", "s3")
                done = decide(route, node_id, leg.rows, "s3").budget
                self.assertFalse(done.review_convergence.open_list)
                self.assertTrue(done.review_convergence.last_pass)

    def test_the_owner_notice_follows_convergence_not_the_count(self):
        fields = {"kind": "review", "attempt": "att-c2", "artifact": "/c/r.md", "target": "", "source": True,
                  "command": "python3 start-group", "producer_command": "", "owner_fixes": True,
                  "closure_spent": False, "corrections": 1, "group": True}
        progressing = W.continuation_followup_text(fields)
        self.assertIn("start the closure check with the same command: python3 start-group", progressing)
        self.assertNotIn("Do not correct further", progressing)
        stalled = W.continuation_followup_text({**fields, "convergence": "Review convergence stalled (repeat: x)."})
        self.assertIn("Review convergence stalled (repeat: x).", stalled)
        self.assertIn("python3 start-group", stalled)
        ended = W.continuation_followup_text({**fields, "closure_spent": True,
                                              "convergence": "Review convergence ended (repeat: x)."})
        self.assertIn("Review convergence ended (repeat: x). Do not correct further.", ended)
        self.assertNotIn("allowed is spent", ended)
        self.assertNotIn("python3 start-group", ended)
        team = {"kind": "review", "attempt": "att-t", "artifact": "/c/t.md", "target": "/c/plan.md", "source": False,
                "command": "python3 start-plan-check", "producer_command": "", "closure_spent": True,
                "convergence": "Review convergence ended (expansion: y)."}
        text = W.continuation_followup_text(team)
        self.assertIn("Do not correct this list further", text)
        self.assertIn("owner-closure with a disposition for each finding", text)


class SameAlternatingAndNewDefect(Base):
    def test_unchanged_content_returns_the_same_fail_and_a_revert_is_not_a_correction(self):
        leg = Lineage(self.root, "leg")
        leg.blocked("a", "A", findings=[("F1", "first")])
        same = decide(team_route(), "plan-check", leg.rows, "A")
        self.assertEqual((same.allowed, same.reason), (False, "review-subject-unchanged"))
        leg.blocked("b", "B", prior={leg.qid("a", "F1"): "open"})
        back = decide(team_route(), "plan-check", leg.rows, "A")
        self.assertEqual((back.allowed, back.reason), (False, "review-subject-unchanged"))

    def test_a_finding_that_comes_back_stalls_and_a_second_comeback_ends(self):
        leg = Lineage(self.root, "leg")
        leg.blocked("b1", "s1", findings=[("B1", "first", "req")])
        leg.passed("b2", "s2")
        # another leg's correction undid it: the delta check reports the comeback
        leg.blocked("b3", "s3", prior={leg.qid("b1", "B1"): "regressed"})
        after = decide(team_route(), "plan-check", leg.rows, "s4").budget
        self.assertEqual((after.state, after.cause_check, after.convergence), ("admit", True, "alternation"))
        leg.passed("b4", "s4")
        leg.blocked("b5", "s5", prior={leg.qid("b1", "B1"): "regressed"})
        ended = decide(team_route(), "plan-check", leg.rows, "s6")
        self.assertEqual((ended.allowed, ended.budget.convergence), (False, "alternation"))
        self.assertIn("regressed twice", CONV.owner_text(ended.budget.review_convergence))

    def test_a_real_new_defect_is_preserved_and_checked(self):
        leg = Lineage(self.root, "leg")
        leg.blocked("n1", "s1", findings=[("F1", "first")])
        leg.blocked("n2", "s2", prior={leg.qid("n1", "F1"): "closed"},
                    findings=[("G1", "delta", "정확성", "교정이 만든 경계 오류")])
        after = decide(team_route(), "plan-check", leg.rows, "s3")
        self.assertEqual((after.allowed, after.budget.cause_check), (True, False))
        self.assertEqual([item[0] for item in after.budget.review_convergence.open_findings], [leg.qid("n2", "G1")])
        prompt = NODE.round_protocol_block(after.budget, [(["t", s, "", "", "leg"], m) for s, m in leg.rows],
                                           "review", "plan-check")
        self.assertIn(leg.qid("n2", "G1"), prompt)
        self.assertIn("(교정이 만든 경계 오류)", prompt)

    def test_a_prior_id_written_as_in_its_report_counts_when_it_names_one_finding(self):
        leg = Lineage(self.root, "leg")
        leg.blocked("i1", "s1", findings=[("F1", "first"), ("F2", "first")])
        leg.blocked("i2", "s2", prior={"F1": "closed", "F2": "open"})
        after = decide(team_route(), "plan-check", leg.rows, "s3").budget
        self.assertEqual((after.cause_check, after.convergence), (False, ""))
        self.assertEqual([item[0] for item in after.review_convergence.open_findings], [leg.qid("i1", "F2")])
        # two open findings share the local id: the short form names neither
        other = Lineage(self.root, "other")
        other.blocked("j1", "s1", findings=[("F1", "first")])
        other.blocked("j2", "s2", prior={other.qid("j1", "F1"): "open"}, findings=[("F1", "delta")])
        other.blocked("j3", "s3", prior={"F1": "closed"})
        self.assertEqual(decide(team_route(), "plan-check", other.rows, "s4").budget.convergence, "repeat")

    def test_a_report_without_ledger_is_unproven_not_progress(self):
        leg = Lineage(self.root, "leg")
        leg.blocked("u1", "s1", findings=[("F1", "first")])
        leg.blocked("u2", "s2", ledger=False)
        after = decide(team_route(), "plan-check", leg.rows, "s3").budget
        self.assertEqual((after.state, after.cause_check, after.convergence), ("admit", True, "unproven"))


class RevertToJudgedContent(Base):
    """Primary independent review F1: returning to bytes an earlier verdict judged follows convergence on
    team and solo alike (main: team first review / solo count exhaustion)."""

    def test_a_return_to_passed_bytes_is_the_open_lists_closure_check(self):
        for route, node_id in ((team_route(), "plan-check"), (solo_route(), "impl-review")):
            with self.subTest(route=route["route_id"]):
                leg = Lineage(self.root, "revert-a-" + route["route_id"])
                leg.passed("x", "X")
                leg.blocked("y", "Y", findings=[("D1", "delta", "req")])
                back = decide(route, node_id, leg.rows, "X")
                self.assertEqual((back.allowed, back.budget.state, back.budget.round_kind, back.budget.cause_check),
                                 (True, "admit", "closure-check", False))
                prompt = NODE.round_protocol_block(back.budget, [(["t", s, "", "", "leg"], m) for s, m in leg.rows],
                                                   "review", node_id)
                self.assertIn(leg.qid("y", "D1"), prompt)
                self.assertNotIn("independent first review", prompt)

    def test_a_return_to_blocked_bytes_returns_that_fail_on_team_and_solo(self):
        for route, node_id in ((team_route(), "plan-check"), (solo_route(), "impl-review")):
            with self.subTest(route=route["route_id"]):
                leg = Lineage(self.root, "revert-b-" + route["route_id"])
                leg.blocked("a", "A", findings=[("F1", "first"), ("F2", "first")])
                leg.blocked("b", "B", prior={leg.qid("a", "F1"): "closed", leg.qid("a", "F2"): "open"})
                back = decide(route, node_id, leg.rows, "A")
                self.assertEqual((back.allowed, back.reason, back.next_action),
                                 (False, "review-subject-unchanged", "correct-and-restart"))
                self.assertEqual(back.budget.review_convergence.state, "progressing")


class ParentCorrectionTest(Base):
    """An ended list opens again on a parent's correction for a solo review only; every other judgment is the same
    whether or not one exists. (The evidence behind the answer: `review_convergence_reopen.test.py`.)"""

    def histories(self):
        """(name, leg, source after it): one lineage of each kind the rules above tell apart."""
        first = Lineage(self.root, "first")
        first.blocked("f1", "s1", findings=[("F1", "first"), ("F2", "first")])
        progress = Lineage(self.root, "progress")
        progress.blocked("p1", "s1", findings=[("F1", "first"), ("F2", "first")])
        progress.blocked("p2", "s2", prior={progress.qid("p1", "F1"): "closed", progress.qid("p1", "F2"): "open"})
        stalled = Lineage(self.root, "stalled")
        stalled.blocked("t1", "s1", findings=[("F1", "first")])
        stalled.blocked("t2", "s2", prior={stalled.qid("t1", "F1"): "open"})
        passed = Lineage(self.root, "passed")
        passed.blocked("q1", "s1", findings=[("F1", "first")])
        passed.passed("q2", "s2")
        ended = Lineage(self.root, "ended")
        ended.blocked("e1", "s1", findings=[("F1", "first"), ("F2", "first")])
        ended.blocked("e2", "s2", prior={ended.qid("e1", "F1"): "open", ended.qid("e1", "F2"): "open"})
        ended.blocked("e3", "s3", prior={ended.qid("e1", "F1"): "open", ended.qid("e1", "F2"): "closed"})
        return {"first": first, "progress": progress, "stalled": stalled, "passed": passed, "ended": ended}

    def judge(self, route, leg, digest, answer, action="round"):
        with mock.patch("dispatch_replacement.parent_corrected", side_effect=answer) as asked:
            node = route["nodes"][0]
            got = AUTH.decide_continuation(route, action=action, node=node, rows=list(leg.rows),
                                           facts={"source_subject_digest": digest, "registry": self.root / "jobs.log"})
        return got, asked.call_count

    def test_only_an_ended_solo_list_asks_for_a_correction_and_changes_with_it(self):
        for route in (solo_route(), team_route()):
            for name, leg in self.histories().items():
                for digest in ("s1", "s2", "s3", "s4"):
                    with self.subTest(route=route["route_id"], history=name, digest=digest):
                        without = decide(route, route["nodes"][0]["id"], leg.rows, digest)
                        got, asked = self.judge(route, leg, digest, lambda *_: True)
                        if (route["route_id"], name) == ("rt-solo", "ended"):
                            self.assertEqual(asked, 1)
                            self.assertFalse(without.allowed)
                            self.assertEqual(got.budget.state, "admit" if digest == "s4" else "review-correction-required")
                            self.assertEqual(self.judge(route, leg, digest, lambda *_: False)[0], without)
                        else:
                            self.assertEqual((asked, got), (0, without))

    def test_a_team_owner_still_closes_its_ended_list_and_a_solo_owner_never_does(self):
        leg = self.histories()["ended"]
        closed, asked = self.judge(team_route(), leg, "s3", lambda *_: True, action="owner-closure")
        self.assertEqual((closed.allowed, closed.budget.state, asked), (True, "exhausted", 0))
        self.assertEqual(self.judge(solo_route(), leg, "s3", lambda *_: True, action="owner-closure")[0].reason,
                         "owner-closure-review-of-own-work")

    def test_a_finding_that_came_back_twice_does_not_end_the_new_episode_at_once(self):
        leg = Lineage(self.root, "twice")
        leg.blocked("w1", "s1", findings=[("F1", "first")])
        leg.passed("w2", "s2")
        leg.blocked("w3", "s3", prior={leg.qid("w1", "F1"): "regressed"})
        leg.passed("w4", "s4")
        leg.blocked("w5", "s5", prior={leg.qid("w1", "F1"): "regressed"})
        self.assertFalse(self.judge(solo_route(), leg, "s6", lambda *_: False)[0].allowed)
        opened = self.judge(solo_route(), leg, "s6", lambda *_: True)[0]
        self.assertEqual((opened.allowed, [item[0] for item in opened.budget.review_convergence.open_findings]),
                         (True, [leg.qid("w1", "F1")]))

    def test_the_refused_start_tells_a_solo_owner_who_can_open_it(self):
        leg = self.histories()["ended"]
        for route, told in ((solo_route(), True), (team_route(), False)):
            node = route["nodes"][0]
            ended = decide(route, node["id"], leg.rows, "s4")
            hint = CAP.recovery_fields("review-worker", ended.budget.state, route=route, node=node,
                                       jobs=self.root / "jobs.log", budget=ended.budget)["recovery_hint"]
            self.assertTrue(hint.startswith("Review convergence ended ("))
            self.assertEqual((f"Write the remaining findings (`{leg.qid('e1', 'F1')}`) in your report" in hint,
                              "a correction your parent session sends to this work does" in hint), (told, told))


class MixedGroupNotice(unittest.TestCase):
    """Primary independent review F2: a team group whose one leg ended keeps the other leg's correction."""

    def test_only_the_ended_leg_stops_and_is_disposed_first(self):
        ended = {"kind": "review", "attempt": "att-ended", "artifact": "/c/ended.md", "target": "/c/plan.md",
                 "source": False, "command": "python3 start-plan-check", "producer_command": "",
                 "closure_spent": True, "convergence": "Review convergence ended (repeat: e)."}
        going = {"kind": "review", "attempt": "att-going", "artifact": "/c/going.md", "target": "/c/plan.md",
                 "source": False, "command": "python3 start-plan-check", "producer_command": ""}
        text = W.continuation_followup_text([ended, going])
        self.assertIn("Review FAIL att-ended: Review convergence ended (repeat: e). Do not correct this list "
                      "further.", text)
        self.assertIn("owner-closure with a disposition for each finding in /c/ended.md on the content it judged", text)
        self.assertIn("Do that before correcting the findings of the other review, which still converges: "
                      "Review FAIL att-going: batch the findings in /c/going.md into one correction of /c/plan.md.",
                      text)
        self.assertNotIn("/c/going.md, ", text.split("Do that before")[0])
        alone = W.continuation_followup_text([ended, {**going, "attempt": "att-ended-2", "artifact": "/c/e2.md",
                                                      "closure_spent": True}])
        self.assertIn("Do not correct these lists further", alone)
        self.assertNotIn("batch the findings", alone)


class LedgerContractCoverage(unittest.TestCase):
    """Alternative independent review F2: every unit a review node runs is told to write the ledger,
    whatever its stance (research/fact-check has none)."""

    def test_every_review_worker_unit_in_the_registry_carries_the_ledger_contract(self):
        topologies = json.loads((HERE.parent / "capabilities" / "topologies.json").read_text(encoding="utf-8"))
        units = set()

        def walk(item):
            if isinstance(item, dict):
                if item.get("kind") == "review-worker" and item.get("unit"):
                    units.add(item["unit"])
                for value in item.values():
                    walk(value)
            elif isinstance(item, list):
                for value in item:
                    walk(value)
        walk(topologies)
        self.assertIn("research/fact-check", units)
        for unit in sorted(units):
            with self.subTest(unit=unit):
                text = W.render_worker_bootstrap(HERE.parent, "review", unit=unit)
                self.assertIn("Keep structured results", text)
                self.assertIn("```review-ledger", text)
                self.assertIn("`regressed`", text)


class RestartAndOwnerChange(Base):
    """6a15 independent review #1/#2 at the shared admission: how a leg restarted, or who owns the route
    now, does not change what its findings did."""

    def test_every_restart_branch_and_owner_reaches_the_same_admission_for_both_legs(self):
        variants = {
            "automatic restart, same prompt": {},
            "explicit continuation": {"continuation": "1", "continuation_route_id": "rt-solo"},
            "automatic restart, different prompt": {"prompt_sha256": "f" * 64},
            "replaced owner": {"parent_attempt_id": "att-owner-two", "replacement_family_id": "e" * 64,
                               "replacement_claim_digest": "d" * 64, "replacement_ordinal": "1"},
        }
        seen = set()
        for label, extra in variants.items():
            with self.subTest(label):
                primary = Lineage(self.root, "primary-" + str(len(seen)))
                alt = Lineage(self.root, "alt-" + str(len(seen)))
                primary.blocked("pA", "A", findings=[("F1", "first"), ("F2", "first")])
                alt.blocked("aA", "A", findings=[("X1", "first")])
                # B: the alternative passed (reused later as the peer PASS); the primary's first start died and
                # its restart blocked with progress
                alt.passed("aB", "B", reused="reused-successful-peer")
                primary.dead("pB-dead", "B")
                primary.blocked("pB", "B", prior={primary.qid("pA", "F1"): "closed", primary.qid("pA", "F2"): "open"},
                                **extra)
                route = solo_route()
                main = decide(route, "impl-review", primary.rows, "C").budget
                other = decide(route, "impl-review-alternative", alt.rows, "C").budget
                outcome = (main.state, main.round_kind, main.cause_check, other.state, other.round_kind)
                self.assertEqual(outcome, ("admit", "closure-check", False, "admit", "delta-check"))
                seen.add(outcome)
        self.assertEqual(len(seen), 1)

    def test_an_unreadable_unrelated_report_affects_only_its_own_judgment(self):
        leg = Lineage(self.root, "leg")
        leg.blocked("o1", "s1", findings=[("F1", "first"), ("F2", "first")])
        leg.blocked("o2", "s2", prior={leg.qid("o1", "F1"): "closed", leg.qid("o1", "F2"): "open"})
        baseline = decide(solo_route(), "impl-review", leg.rows, "s3").budget
        # a later, unrelated row names a report that is gone: it is not a verdict and changes nothing
        leg.rows.append(("done", {"attempt_id": leg.att("o3"), "note": "dead-worker-runtime-error",
                                  "failure_class": "runtime", "worker_type": "review",
                                  "review_artifact_b64": "L25vL3N1Y2gvZmlsZQ"}))
        again = decide(solo_route(), "impl-review", leg.rows, "s3").budget
        self.assertEqual((again.state, again.cause_check, again.round_kind),
                         (baseline.state, baseline.cause_check, baseline.round_kind))


class RefusedStartHint(Base):
    def test_a_refused_start_names_the_stall_and_the_end_with_their_evidence(self):
        leg = Lineage(self.root, "leg")
        for label, digest in (("h1", "s1"), ("h2", "s2")):
            leg.blocked(label, digest, ledger=False)
        route, node = team_route(), team_route()["nodes"][0]
        stalled = decide(route, "plan-check", leg.rows, "s2")
        fields = CAP.recovery_fields("review-worker", stalled.budget.state, route=route, node=node,
                                     jobs=self.root / "jobs.log", budget=stalled.budget)
        self.assertEqual((stalled.budget.state, fields["review_convergence"]), ("review-correction-required", "unproven"))
        self.assertTrue(fields["recovery_hint"].startswith("Review convergence stalled (unproven"))
        self.assertIn("last independent check", fields["recovery_hint"])
        leg.blocked("h3", "s3", ledger=False)
        ended = decide(route, "plan-check", leg.rows, "s3")
        fields = CAP.recovery_fields("review-worker", ended.budget.state, route=route, node=node,
                                     jobs=self.root / "jobs.log", budget=ended.budget)
        self.assertEqual(ended.budget.state, "exhausted")
        self.assertTrue(fields["recovery_hint"].startswith("Review convergence ended (unproven"))
        # a node the admission does not apply convergence to keeps its hint unchanged
        plain = CAP.recovery_fields("review-worker", "exhausted", route=route, node=node,
                                    jobs=self.root / "jobs.log", budget=CAP.round_budget(route, node, []))
        self.assertNotIn("review_convergence", plain)


class OwnerPromptText(unittest.TestCase):
    def test_the_solo_task_states_convergence_not_a_round_count_for_reviews(self):
        text = W._REVIEW_CONVERGENCE_RULE.format(subject="Each review", its="its", which="a review", test="")
        self.assertIn("keeps admitting closure checks of your corrected work while its checks show", text)
        self.assertIn("one last check", text)
        self.assertIn("no further check is admitted", text)
        self.assertNotIn("rounds in all", text)


if __name__ == "__main__":
    unittest.main()
